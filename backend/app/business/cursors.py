import base64
import binascii
import hashlib
import hmac
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, StrictInt

from app.health import StrictModel
from app.persistence.database import PersistenceError


def invalid_cursor():
    return PersistenceError('INVALID_REQUEST', 422, 'Invalid history cursor')


class CursorData(StrictModel):
    v: StrictInt
    kind: Literal['threads', 'trips', 'revisions']
    resource_id: UUID | None
    created_at: AwareDatetime
    record_id: UUID


class Cursors:
    def __init__(self, secret):
        self._key = bytes.fromhex(secret.get_secret_value())

    def _mac(self, owner, raw):
        # Owner binding is in the MAC context, never an exposed cursor field.
        context = b'travel-maker:history:v1:' + str(owner).encode('ascii') + b':'
        return hmac.new(self._key, context+raw, hashlib.sha256).hexdigest()

    def encode(self, owner, kind, position, resource_id=None):
        if position is None:
            return None
        when, record_id = position
        raw = CursorData(v=1, kind=kind, resource_id=resource_id,
            created_at=when, record_id=record_id).model_dump_json().encode('utf-8')
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')+'.'+self._mac(owner, raw)

    def decode(self, token, owner, kind, resource_id=None):
        if token is None:
            return None
        try:
            encoded, signature = token.split('.')
            raw = base64.b64decode(encoded+'='*(-len(encoded)%4), altchars=b'-_', validate=True)
            if base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii') != encoded:
                raise ValueError()
            if not hmac.compare_digest(signature, self._mac(owner, raw)):
                raise ValueError()
            data = CursorData.model_validate_json(raw)
            if data.v != 1 or data.kind != kind or data.resource_id != resource_id:
                raise ValueError()
            return data.created_at, data.record_id
        except (ValueError, TypeError, binascii.Error):
            raise invalid_cursor() from None
