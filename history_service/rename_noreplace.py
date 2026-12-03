"""Descriptor-relative rename that never overwrites another entry."""

import ctypes
import errno
import os


def rename_noreplace_in(root: int, source: str, target: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    rename_noreplace = 1  # Linux RENAME_NOREPLACE
    if renameat2(root, os.fsencode(source), root, os.fsencode(target), rename_noreplace) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), source, target)
