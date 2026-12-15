"""Local acceptance profile, encrypted for the current Windows user."""
import ctypes as c
from ctypes import wintypes as w
import os
import tempfile

from ..profile import MAX_ARCHIVE, _is_reparse_point
from ..protocol import AgentError
from .windows_runner import local_data_root

MAX_FILE = 4 * ((MAX_ARCHIVE + 2) // 3) + 4096


class DataBlob(c.Structure):
    _fields_ = [('size', w.DWORD), ('data', c.POINTER(c.c_ubyte))]


def protect(data, *, decrypt=False):
    crypt = c.WinDLL('crypt32', use_last_error=True)
    kernel = c.WinDLL('kernel32', use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    blob_pointer = c.POINTER(DataBlob)
    operation.argtypes = [blob_pointer, c.c_void_p, blob_pointer, c.c_void_p, c.c_void_p, w.DWORD, blob_pointer]
    operation.restype = w.BOOL
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    buffer = (c.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), buffer)
    output = DataBlob()
    if not operation(c.byref(source), None, None, None, None, 1, c.byref(output)):
        raise AgentError('BOSS_LOCAL_PROFILE_CRYPTO_FAILED')
    try:
        if not 0 < output.size <= MAX_FILE:
            raise AgentError('DESKTOP_PROFILE_TOO_LARGE')
        return c.string_at(output.data, output.size)
    finally:
        if decrypt:
            c.memset(output.data, 0, output.size)
        kernel.LocalFree(output.data)


def archive_path():
    path = local_data_root() / 'profile.dpapi'
    if _is_reparse_point(path):
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    return path


def save_archive(archive, *, replace=False, target=None):
    path = archive_path() if target is None else target
    if _is_reparse_point(path):
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='profile-', suffix='.tmp', delete=False) as output:
        pending = path.parent / os.path.basename(output.name)
        try:
            output.write(protect(archive.encode('ascii')))
            output.flush()
            os.fsync(output.fileno())
            output.close()
            (os.replace if replace else os.rename)(pending, path)
        finally:
            output.close()
            pending.unlink(missing_ok=True)
    return path


def load_archive():
    try:
        with archive_path().open('rb') as source:
            data = source.read(MAX_FILE + 1)
        if not 0 < len(data) <= MAX_FILE:
            raise AgentError('DESKTOP_PROFILE_TOO_LARGE')
        return protect(data, decrypt=True).decode('ascii')
    except (OSError, UnicodeError):
        raise AgentError('BOSS_LOCAL_PROFILE_READ_FAILED') from None
