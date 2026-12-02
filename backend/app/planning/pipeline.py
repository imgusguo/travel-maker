"""Fixed model, Web, grounding and verification stages for a single run."""
import asyncio
from datetime import timedelta

from app.domain.repair import repair
from app.domain.verify import verify, fingerprint
from app.execution.ledger import utcnow
from app.planning.context import ContextBuilder
from app.planning.contracts import DayDraft, NormalizedInput, Outline
from app.planning.grounding import Grounding, verify_outline
from app.planning.normalize import requirements
from app.planning.store import PlanningFailure


def blocking(report):
    return report.structure_status == 'FAIL' or report.fact_status == 'CONFLICT'


class Pipeline:
    def __init__(self, store, executor, principal, run_id, settings):
        self.store, self.executor = store, executor
        self.principal, self.run_id = principal, run_id
        self.builder = ContextBuilder(min(settings.context_token_budget,
                                          settings.model_context_window_tokens - executor.policy.max_output_tokens))
        self.origin = settings.data_mode
        self.preferences = {}
        self.candidates = []
        self.required = {}

    async def phase(self, stage):
        await asyncio.to_thread(self.store.stage, self.principal, self.run_id, stage)

    async def model(self, node, instruction, output_model, required=None, *, initializing=False):
        if 'model' not in self.ctx.allowed:
            raise PlanningFailure('UPSTREAM_ERROR')
        context = self.builder.build(node, instruction, self.executor.adapters['model'].model, output_model,
            self.required if required is None else {**self.required, **required},
            preferences=[(key, {key: value['value']}) for key, value in self.preferences.items()],
            messages=self.messages if initializing else [(self.message_id, self.raw_message), *self.messages],
            candidates=self.candidates, evidence=list(reversed(self.grounding.observations)),
            required_messages=[self.message_id] if initializing else [])
        await asyncio.to_thread(self.store.save_context, self.principal, self.run_id, context, self.preferences)
        if node == 'final_outline':
            await self.phase('PLANNING')
        result = await self.executor.model(self.ctx, context.prompt, output_model)
        if result.status != 'hit':
            code = {'INVALID_RESPONSE': 'INVALID_MODEL_OUTPUT', 'TIMEOUT': 'UPSTREAM_TIMEOUT'}.get(result.error.code)
            raise PlanningFailure(code or 'UPSTREAM_ERROR')
        return output_model.model_validate(result.candidate)

    async def run(self):
        payload, received_at, self.message_id, history, version = await asyncio.to_thread(
            self.store.begin, self.principal, self.run_id)
        self.ctx = await asyncio.to_thread(self.executor.bind, self.principal, self.run_id)
        self.grounding = Grounding(self.executor, self.ctx, self.origin)
        self.raw_message = {'role': 'user', 'content': payload['text']}
        self.messages = [(key, {'role': role, 'content': content}) for key, role, content in history]
        self.required = {'received_at': received_at.isoformat(), 'requirements_version': version}
        extracted = await self.model('normalize',
            '提取当前用户文字中的显式条件。只归一化文字已有的信息，缺失字段用 null。'
            '按 received_at 和杭州时区解析相对日期。日期有歧义、城市不支持或文字与面板冲突时提出补充问题。'
            '历史仅用于理解当前指代，不能把旧条件当成本次明确条件。',
            NormalizedInput, {'message': self.raw_message, 'panel': payload['requirements']}, initializing=True)
        await self.phase('READING_PREFERENCES')
        saved = await asyncio.to_thread(self.store.preferences, self.principal, self.run_id)
        req, self.preferences = requirements(extracted, payload['requirements'], saved)
        req_json = req.model_dump(mode='json')
        await asyncio.to_thread(self.store.save_requirements, self.principal, self.run_id, req_json, self.preferences)
        self.required['requirements'] = req_json

        await self.phase('RESEARCHING')
        candidate = await self.model('candidate_outline', '为每个旅行日提出候选地点名称和相邻交通方式。', Outline)
        self.candidates = outline_inputs(candidate)
        await self.grounding.research()
        await self.phase('GROUNDING')
        await self.grounding.check_outline(req, candidate)
        await self.phase('BUILDING_CONTEXT')
        outline = await self.model('final_outline', '综合候选与证据，为每一天选定地点和交通方式。保留必游点。', Outline)
        verify_outline(req, outline)
        self.candidates = outline_inputs(outline)
        drafts = []
        for day in outline.days:
            draft = await self.make_day(req, day)
            drafts.append(draft)
            await asyncio.to_thread(self.store.provisional_day, self.principal, self.run_id,
                                    day.day_index, draft.model_dump(mode='json'))

        plan, facts = await self.grounding.assemble(req, outline.title, drafts)
        await self.phase('CHECKING')
        checked_at = utcnow()
        report = verify(plan, facts, checked_at)
        if blocking(report):
            await self.phase('REPAIRING')
            repaired = repair(plan, facts, checked_at, max_rounds=2)
            plan, report = repaired.itinerary, repaired.after_report
            if repaired.rounds:
                drafts = drafts_from(plan)
                plan, facts = await self.grounding.assemble(req, outline.title, drafts)
                report = verify(plan, facts, utcnow())
            seen = {fingerprint(plan)}
            for _ in range(2):
                if not blocking(report):
                    break
                position = failing_day(report, len(drafts))
                revised = await self.make_day(req, outline.days[position], previous=drafts[position], report=report)
                drafts[position] = revised
                candidate_plan, facts = await self.grounding.assemble(req, outline.title, drafts)
                key = fingerprint(candidate_plan)
                candidate_report = verify(candidate_plan, facts, utcnow())
                if key in seen or not errors(candidate_report) < errors(report):
                    break
                seen.add(key)
                plan, report = candidate_plan, candidate_report
                await asyncio.to_thread(self.store.provisional_day, self.principal, self.run_id,
                                        position + 1, revised.model_dump(mode='json'))
            if blocking(report):
                raise PlanningFailure('INVALID_MODEL_OUTPUT')

        plan.cost_summary = report.cost_summary
        gaps = [f"{row['operation']}: {row['status']} ({row['error']})" if row.get('error') else
                f"{row['operation']}: {row['status']}" for row in self.grounding.outcomes if row['status'] != 'hit']
        if any(row and row.data.get('profile') == 'driving_estimate_not_taxi_dispatch'
               for row in self.grounding.routes.values()):
            gaps.append('出租车时长来自高德驾车估算。每人车费未知。')
        report.unverified_items = sorted(set([*report.unverified_items, *gaps]))[:100]
        await self.phase('SAVING')
        await asyncio.to_thread(self.store.publish, self.principal, self.run_id, plan, report,
            sorted(self.grounding.references, key=str), self.ctx.deadline)

    async def make_day(self, req, day, *, previous=None, report=None):
        date = req.start_date + timedelta(days=day.day_index - 1)
        selection = {'day_index': day.day_index, 'date': str(date), 'outline': day.model_dump(mode='json')}
        if previous is not None:
            selection['previous_day'] = previous.model_dump(mode='json')
            selection['issues'] = sorted(errors(report))[:12]
        return await self.model('repair_day' if previous else 'plan_day',
            '生成当天的地点与时间，connections 按相邻地点顺序给出，数量等于停靠点数量减一。'
            '交通方式必须在可选范围内。费用只能是每人分计的规划估算，缺失则为 null。'
            '避免把搜索摘要或模型猜测当成营业时间、票价或核验事实。',
            DayDraft, selection)


def drafts_from(plan):
    return [DayDraft.model_validate({
        'stops': [{**stop.model_dump(include={'label', 'kind', 'environment', 'start_at', 'end_at'}),
                   'costs': [cost.model_dump(include={'category', 'amount_minor'}) for cost in stop.costs]}
                  for stop in day.stops],
        'connections': [{'mode': leg.mode, 'estimate_minor': leg.costs[0].amount_minor if leg.costs else None}
                        for leg in day.route_legs],
    }) for day in plan.days]


def outline_inputs(outline):
    return [(day.day_index, day.model_dump(mode='json')) for day in outline.days]


def errors(report):
    return {f'{issue.rule_code} {path}' for issue in report.issues if issue.severity == 'ERROR' for path in issue.paths}


def failing_day(report, days):
    for issue in report.issues:
        if issue.severity == 'ERROR':
            for path in issue.paths:
                parts = path.split('/')
                if len(parts) > 2 and parts[1] == 'days' and parts[2].isdigit() and int(parts[2]) < days:
                    return int(parts[2])
    return 0
