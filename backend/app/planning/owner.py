"""Process-lifetime lock for a single deployment's persistent local filesystem."""
import os
import re
from hashlib import sha256
from uuid import uuid4

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


def process_lock(directory, database):
    """Return a held file and its stable scope. Keep the inode across restarts."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = sha256(database.encode()).hexdigest() + '.lock'
    handle = (directory / name).open('a+b')
    try:
        handle.seek(0)
        if os.name == 'nt':
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scope = handle.read(33)
        if not scope:
            scope = uuid4().hex.encode('ascii')
            handle.write(scope)
            handle.flush()
            os.fsync(handle.fileno())
        if re.fullmatch(rb'[0-9a-f]{32}', scope) is None:
            raise ValueError('Invalid planning lock scope')
        return handle, scope.decode('ascii')
    except BaseException:
        handle.close()
        raise
