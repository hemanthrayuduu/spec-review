"""What a process gives up when a stranger's PDF is opened in it, or next to it (security review, 2026-12-25).

A PDF parser can have a bug that nobody knows yet, and a file that uses it decides what its process does next. So such a
process is started without keys, it cannot look into the ones that have them, and it puts limits on itself that it cannot
lift again.
"""

import ctypes
import logging
import os
import resource
import struct
import sys
from collections.abc import Sequence
from typing import Any

from pydantic import SecretStr

from spec_review.config import REPO_ROOT, Settings

PLATFORM_KEYS = {"identity_header", "msi_secret"}  # Azure's own, for asking for tokens. Nothing here does
PR_SET_DUMPABLE, PR_SET_NO_NEW_PRIVS = 4, 38
MB = 1_000_000
# What any Python process reads: the system, Python, and this program.
SYSTEM = ("/usr", "/lib", "/lib64", "/bin", "/etc", "/dev", "/proc", "/sys", sys.base_prefix, sys.prefix, str(REPO_ROOT))
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446  # Landlock's system calls, the same on every processor
TO_READ = 1 << 0 | 1 << 2 | 1 << 3  # run a file, read one, list a folder
log = logging.getLogger("spec_review.api")


def hide_keys() -> None:
    """Once the settings are read: take the keys out of the environment, which every process started from here inherits."""
    keys = PLATFORM_KEYS | {name for name, field in Settings.model_fields.items() if isinstance(field.default, SecretStr)}
    for name in [name for name in os.environ if name.lower() in keys]:
        del os.environ[name]
    hide_memory()


def hide_memory() -> None:
    """Close this process's memory, and the environment it was started with, to other processes of the same user. On Linux
    they could read both under /proc."""
    if sys.platform == "linux" and ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "this process cannot hide its memory")


def limit_this_process(memory_mb: int, file_mb: int) -> None:
    """For good: no file larger than this, no process or thread of its own, and on Linux no more memory than this. Without the
    last, one file that unpacks to gigabytes ends the whole container, and every review in it."""
    limits = {resource.RLIMIT_FSIZE: file_mb * MB, resource.RLIMIT_NPROC: 0, resource.RLIMIT_CORE: 0}
    if sys.platform == "linux":  # elsewhere the system does not hold a process to it
        limits[resource.RLIMIT_DATA] = memory_mb * MB
    for limit, most in limits.items():
        resource.setrlimit(limit, (most, most))


def only_these_folders(read: Sequence[str], write: Sequence[str]) -> None:
    """For good: this process reads the system and these folders, writes only to the last ones, and sees no other file. Linux
    calls it Landlock (5.13 and newer): it needs no rights, and nothing lifts it again."""
    if sys.platform != "linux":
        return
    libc: Any = ctypes.CDLL(None, use_errno=True)

    def call(number: int, *args: Any) -> int:
        done = int(libc.syscall(ctypes.c_long(number), *args))
        if done < 0:
            raise OSError(ctypes.get_errno(), "this process cannot be kept to its folders")
        return done

    version = int(libc.syscall(ctypes.c_long(CREATE_RULESET), None, ctypes.c_size_t(0), ctypes.c_uint32(1)))
    if version < 1:
        log.warning("this kernel has no Landlock, so the process that opens an upload can reach the other files too")
        return
    everything = (1 << {1: 13, 2: 14}.get(version, 15)) - 1  # what this version can forbid; the first one knew 13 rights
    ruleset = call(CREATE_RULESET, ctypes.byref(ctypes.c_uint64(everything)), ctypes.c_size_t(8), ctypes.c_uint32(0))
    for folder, rights in [*((f, TO_READ) for f in (*SYSTEM, *read)), *((f, everything) for f in write)]:
        if os.path.exists(folder):
            at = os.open(folder, os.O_PATH | os.O_CLOEXEC)
            call(ADD_RULE, ctypes.c_long(ruleset), ctypes.c_long(1), struct.pack("=Qi", rights, at), ctypes.c_long(0))
            os.close(at)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "this process cannot give up its rights")
    call(RESTRICT_SELF, ctypes.c_long(ruleset), ctypes.c_long(0))
    os.close(ruleset)
