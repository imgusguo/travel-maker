"""Safe domain input failures, separate from a valid itinerary's rule report."""
from datetime import datetime, timedelta, timezone

from pydantic import TypeAdapter, ValidationError

from app.domain.contracts import Itinerary, TripRequirements, Timestamp
from app.domain.facts import Facts

HANGZHOU = timezone(timedelta(hours=8))


class InvalidRequest(ValueError):
    code = 'INVALID_REQUEST'

    def __init__(self, paths):
        self.details = [{'path': path, 'reason': 'Invalid domain input'} for path in sorted(set(paths))][:30]
        super().__init__('Invalid domain input')


def parse(model, value, prefix=''):
    try:
        # Validate again even when caller supplies a Pydantic instance; deep copy.
        return model.model_validate(value.model_dump() if isinstance(value, model) else value).model_copy(deep=True)
    except ValidationError as exc:
        paths = [prefix + '/' + '/'.join(str(x).replace('~', '~0').replace('/', '~1') for x in e['loc'])
                 for e in exc.errors()]
        raise InvalidRequest(paths) from None


def validate_requirements(value):
    r = parse(TripRequirements, value)
    errors = []
    last = r.start_date + timedelta(days=r.days - 1)
    if r.party.seniors > r.party.adults:
        errors.append('/party/seniors')
    if r.arrival_at >= r.departure_at:
        errors.extend(['/arrival_at', '/departure_at'])
    if r.arrival_at.astimezone(HANGZHOU).date() != r.start_date:
        errors.append('/arrival_at')
    if r.departure_at.astimezone(HANGZHOU).date() != last:
        errors.append('/departure_at')
    if errors:
        raise InvalidRequest(errors)
    return r


def party_size(requirements):
    r = validate_requirements(requirements)
    return r.party.adults + r.party.children


def inputs(itinerary, facts, checked_at):
    plan = parse(Itinerary, itinerary)
    try:
        validate_requirements(plan.requirements)
    except InvalidRequest as exc:
        raise InvalidRequest(['/requirements' + row['path'] for row in exc.details]) from None
    bundle = parse(Facts, facts, '/facts')
    keys = [x.evidence_id for x in bundle.evidence]
    if len(keys) != len(set(keys)):
        raise InvalidRequest(['/facts/evidence'])
    try:
        now = TypeAdapter(Timestamp).validate_python(checked_at)
    except ValidationError:
        raise InvalidRequest(['/checked_at']) from None
    return plan, bundle, now
