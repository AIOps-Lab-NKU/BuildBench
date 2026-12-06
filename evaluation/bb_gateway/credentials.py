"""Linux-only private credential files; never log their content."""
import getpass
import os
from pathlib import Path
import stat
import warnings

DEFAULT_KEY_FILE = Path.home() / '.config/buildbench/model-gateway/upstream-api-key'
MAX_KEY_BYTES = 8192


def validate_key(key):
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_BYTES:
        raise ValueError('Invalid API key input')
    if any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError('Invalid API key input')
    return key


def hidden_key():
    # Fail closed rather than falling back to visible terminal input.
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        key = getpass.getpass('API Key (hidden; paste here, then press Enter): ')
    return validate_key(key)


def _path(path):
    if os.name != 'posix':
        raise ValueError('Run on the Linux server')
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Use an absolute credential file path')
    return path


def _ancestors(path):
    # Refuse symlink traversal and writable-by-other-user directories.
    for directory in reversed(path.parents):
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o022:
            raise ValueError('Unsafe credential directory')
        if metadata.st_uid not in (0, os.geteuid()):
            raise ValueError('Unsafe credential directory owner')
    parent = path.parent.lstat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
        raise ValueError('Credential directory must be owned by you with mode 0700')


def prepare_location(path=DEFAULT_KEY_FILE):
    path = _path(path)
    # Make only missing components; do not chmod existing shared directories.
    for directory in reversed(path.parents):
        if not directory.exists() and not directory.is_symlink():
            directory.mkdir(mode=0o700)
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o022:
            raise ValueError('Unsafe credential directory')
        if metadata.st_uid not in (0, os.geteuid()):
            raise ValueError('Unsafe credential directory owner')
    _ancestors(path)
    if os.path.lexists(path):
        raise FileExistsError('Credential file already exists; refused to overwrite')
    return path


def save_key(key, path=DEFAULT_KEY_FILE):
    key = validate_key(key)
    path = prepare_location(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'wb', closefd=False) as handle:
            handle.write(key.encode('ascii'))
            handle.flush()
            os.fsync(descriptor)
    except BaseException:
        # Remove only the inode created by this invocation, never another file.
        current = path.lstat()
        created = os.fstat(descriptor)
        if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
            path.unlink()
        raise
    finally:
        os.close(descriptor)


def load_key(path):
    path = _path(path)
    _ancestors(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise ValueError('Unsafe credential file type or owner')
        if stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1:
            raise ValueError('Credential file requires mode 0600 and no hard links')
        if not 0 < metadata.st_size <= MAX_KEY_BYTES:
            raise ValueError('Invalid credential file size')
        with os.fdopen(descriptor, 'rb', closefd=False) as handle:
            data = handle.read(MAX_KEY_BYTES + 1)
        try:
            key = data.decode('ascii')
        except UnicodeError:
            raise ValueError('Invalid credential file encoding') from None
        return validate_key(key)
    finally:
        os.close(descriptor)
