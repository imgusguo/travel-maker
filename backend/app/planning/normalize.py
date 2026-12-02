from datetime import datetime

from app.domain.validation import InvalidRequest, validate_requirements
from app.planning.store import PlanningFailure

REQUIRED = {'start_date': '出游开始日期', 'days': '出游天数', 'arrival_at': '抵达日期及时间',
            'departure_at': '离开日期及时间', 'party': '成人、儿童和老人数量', 'budget': '每人预算及包含项目'}
FIELDS = {**REQUIRED, 'lodging': '住宿', 'travel_modes': '可用交通方式', 'pace': '旅行节奏',
          'max_walk_minutes_per_day': '步行上限', 'dietary_restrictions': '饮食限制',
          'must_visit': '必游地点', 'accessibility_notes': '无障碍需求'}


def requirements(extracted, panel, preferences):
    data = extracted.model_dump(mode='json')
    questions = list(data.pop('questions'))
    # Null denotes an unspecified extracted condition at these two levels.
    # Nested objects such as lodging still need their required nullable fields.
    constraints = {key: value for key, value in data.pop('constraints').items() if value is not None}
    inferred = {key: value for key, value in data.items() if value is not None}
    merged = {**inferred, **panel}
    panel_constraints = panel.get('constraints', {})
    conflicts = [FIELDS[key] for extracted_values, panel_values in
                 ((inferred, panel), (constraints, panel_constraints))
                 for key, value in extracted_values.items()
                 if key in panel_values and disagrees(key, value, panel_values[key])]
    if conflicts:
        questions.append('文字需求与面板有冲突，请确认' + '、'.join(conflicts) + '。')
    missing = [label for key, label in REQUIRED.items() if key not in merged]
    if missing:
        questions.append('请补充' + '、'.join(missing) + '。')
    if questions:
        raise PlanningFailure('CLARIFICATION_REQUIRED', questions)

    applied = {}
    defaults = {'pace': 'BALANCED', 'max_walk_minutes_per_day': None,
                'dietary_restrictions': [], 'must_visit': [], 'accessibility_notes': []}
    indoor = constraints.pop('prefer_indoor', None)
    for key in defaults:
        if key not in constraints and key not in panel_constraints and key in preferences:
            applied[key] = preferences[key]
    if indoor is None and 'prefer_indoor' in preferences:
        applied['prefer_indoor'] = preferences['prefer_indoor']
    if indoor is not None:
        applied['prefer_indoor'] = {'value': indoor, 'source': 'CURRENT_REQUEST'}
    merged['constraints'] = {
        **defaults, **{key: entry['value'] for key, entry in applied.items() if key in defaults},
        **constraints, **panel_constraints,
    }
    merged.setdefault('lodging', None)
    merged.setdefault('travel_modes', ['walk', 'public_transit'])
    try:
        plan = validate_requirements(merged)
    except InvalidRequest:
        raise PlanningFailure('CLARIFICATION_REQUIRED', ['请核对日期、抵离时间及出行人数是否一致。']) from None
    return plan, applied


def disagrees(key, text, panel):
    if key in ('arrival_at', 'departure_at'):
        return datetime.fromisoformat(text) != datetime.fromisoformat(panel)
    if key == 'budget':
        return (text['amount_minor'] != panel['amount_minor'] or
                set(text['included_categories']) != set(panel['included_categories']))
    if isinstance(text, list) and isinstance(panel, list):
        return set(text) != set(panel)
    return text != panel
