"""Recompute positional cost items; never append placeholders to a snapshot."""
from app.domain.contracts import CostSummary


def summarize(plan, valid_legs):
    categories = set(plan.requirements.budget.included_categories)
    known = estimated = unknown = 0
    for i, day in enumerate(plan.days):
        items = [c for stop in day.stops for c in stop.costs]
        items.extend(c for j, leg in enumerate(day.route_legs) if (i, j) in valid_legs for c in leg.costs)
        if 'meals' in categories and not any(c.category == 'meals' for c in items):
            unknown += 1
        for cost in items:
            if cost.category not in categories:
                continue
            if cost.status == 'UNKNOWN':
                unknown += 1
            elif cost.status == 'KNOWN':
                known += cost.amount_minor
            else:
                estimated += cost.amount_minor
    return CostSummary(known_minor=known, estimated_minor=estimated, unknown_item_count=unknown,
                       currency='CNY', basis='PER_PERSON')
