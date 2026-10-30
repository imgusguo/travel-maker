import json
from datetime import datetime

from sqlalchemy import BigInteger, DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator


class AwareTimestamp(TypeDecorator):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and (not isinstance(value, datetime) or value.utcoffset() is None):
            raise ValueError("Timezone-aware datetime required")
        return value


class IntegerAmount(TypeDecorator):
    impl = BigInteger
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("Nonnegative integer minor units or None required")
        return value


class Snapshot(TypeDecorator):
    impl = JSONB(none_as_null=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            if not isinstance(value, dict) or value.get("schema_version") != "p0.v1":
                raise ValueError("Versioned p0.v1 snapshot required")
            json.dumps(value, allow_nan=False)
        return value


def snapshot(payload):
    """Version storage snapshots without mutating API/fixture objects."""
    if "schema_version" in payload and payload["schema_version"] != "p0.v1":
        raise ValueError("Unsupported snapshot version")
    result = {"schema_version": "p0.v1", **payload}
    json.dumps(result, allow_nan=False)
    return result
