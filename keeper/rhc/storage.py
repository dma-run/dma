"""Local state and single-writer locks."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile

from .rpc import require


def encode_json(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, allow_nan=False, ensure_ascii=True).encode()


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items), "duplicate_field")
    return obj


def json_integer(text):
    require(text != "-0", "invalid_integer")
    return int(text)


def read_json(path):
    return json.loads(Path(path).read_bytes(), object_pairs_hook=unique, parse_int=json_integer)


def atomic(path, value, *, verify=None, durable=True):
    path = Path(path)
    require(not path.is_symlink(), "invalid_path")
    data = encode_json(value).replace(b"<", b"\\u003c").replace(b">", b"\\u003e").replace(b"&", b"\\u0026")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data + b"\n")
            tmp.flush()
            if verify:
                verify(read_json(name))
            if durable:
                os.fsync(tmp.fileno())
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)
    if durable:
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def private(path, directory=False):
    mode = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(mode.st_mode) and mode.st_uid == os.getuid() and not mode.st_mode & 0o077, "unsafe_permissions")


@contextmanager
def locked(directory, name="writer"):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(directory, True)
    fd = os.open(directory / (name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield directory
    finally:
        os.close(fd)
