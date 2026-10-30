import hashlib
import secrets
from threading import BoundedSemaphore

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError, VerifyMismatchError, InvalidHashError, HashingError


class PasswordUnavailable(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class Passwords:
    def __init__(self):
        self.hasher = PasswordHasher(memory_cost=19456, time_cost=2, parallelism=1, type=Type.ID)
        self.slots = BoundedSemaphore(2)
        self.dummy = self.hash(secrets.token_urlsafe(32))

    def hash(self, password):
        with self.slots:
            try:
                return self.hasher.hash(password)
            except HashingError:
                raise PasswordUnavailable() from None

    def verify(self, encoded, password):
        with self.slots:
            try:
                return self.hasher.verify(encoded or self.dummy, password)
            except (VerifyMismatchError, InvalidHashError):
                return False
            except VerificationError:
                raise PasswordUnavailable() from None
