# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Validated, bounded process execution for repository automation.

The standard :mod:`subprocess` API deliberately accepts arbitrary argument
vectors.  Repository automation has a narrower contract: the executable is
explicitly allowlisted, every argument is length-bounded and NUL-free, output
captured in memory has a hard combined ceiling, and a timeout terminates the
whole process group rather than abandoning descendants.

Callers that redirect output to a file opt out of the in-memory ceiling for
that stream.  This is intentional: the file is then the bounded CI artifact or
operator-owned log, not an allocation controlled by child output.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import locale
import os
import platform
import shutil
import signal
import stat
import sys
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal, cast, overload

if sys.platform.startswith("linux") or sys.platform == "darwin":
    import fcntl

MAX_ARG_COUNT = 4096
MAX_ARG_BYTES = 65_536
MAX_ARGV_BYTES = 1_048_576
MAX_EXECUTABLE_LINK_HOPS = 40
MAX_EXECUTABLE_WALK_STEPS = 4096
MAX_DARWIN_ACL_ENTRIES = 128
_DARWIN_ACL_EXTENDED_DENY = 2
_DARWIN_ACL_TYPE_EXTENDED = 0x100
# Apple xnu bsd/sys/stat.h; fallback values verified in Python's stat documentation.
_DARWIN_REPLACEMENT_PROTECTION = (
    getattr(stat, "UF_IMMUTABLE", 0x00000002)
    | getattr(stat, "UF_APPEND", 0x00000004)
    | getattr(stat, "SF_IMMUTABLE", 0x00020000)
    | getattr(stat, "SF_APPEND", 0x00040000)
    | getattr(stat, "SF_NOUNLINK", 0x00100000)
    | getattr(stat, "SF_RESTRICTED", 0x00080000)
)
# Linux include/uapi/linux/fs.h: FS_IMMUTABLE_FL | FS_APPEND_FL.
_LINUX_REPLACEMENT_PROTECTION = 0x10 | 0x20
# uname -m spellings: arch/arm/kernel/setup.c appends the endianness letter;
# arm64 compat reports armv8l (arch/arm64/include/asm/compat.h).
_LINUX_GENERIC_IOCTL_MACHINES = frozenset(
    ("x86_64", "aarch64", "riscv64", "armv6l", "armv7l", "armv8l", "i686")
)
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_OUTPUT_BYTES = 4 * 1_048_576
TERMINATION_GRACE_SECONDS = 2.0
_MAX_CLEANUP_CANCELLATIONS = 16
WINDOWS_TREE_KILL_TIMEOUT_SECONDS = 30.0
# Longest bounded cleanup chain: taskkill wait, plus its kill wait, terminate, kill and pipe close.
_CLEANUP_DRAIN_SECONDS = WINDOWS_TREE_KILL_TIMEOUT_SECONDS + 4 * TERMINATION_GRACE_SECONDS
READ_CHUNK_BYTES = 65_536
_WINDOWS_CREATE_NEW_PROCESS_GROUP = 0x00000200
_WINDOWS_CREATE_SUSPENDED = 0x00000004  # winbase.h CREATE_SUSPENDED
_WINDOWS_PROCESS_TERMINATE = 0x0001  # winnt.h PROCESS_TERMINATE
_WINDOWS_PROCESS_SET_QUOTA = 0x0100  # winnt.h PROCESS_SET_QUOTA
_WINDOWS_THREAD_SUSPEND_RESUME = 0x0002  # winnt.h THREAD_SUSPEND_RESUME
_WINDOWS_TH32CS_SNAPTHREAD = 0x00000004  # tlhelp32.h TH32CS_SNAPTHREAD
_WINDOWS_RESUME_FAILED = 0xFFFFFFFF  # ResumeThread failure value, (DWORD)-1
_WINDOWS_INVALID_HANDLE = ctypes.c_void_p(-1).value  # winbase.h INVALID_HANDLE_VALUE
# Thread32Next steps per snapshot (HISS-02 loop bound); a host runs far fewer threads.
_WINDOWS_MAX_SNAPSHOT_THREADS = 1 << 20

Arg = str | os.PathLike[str]


class CommandValidationError(ValueError):
    """The requested command does not satisfy the execution contract."""


@dataclass(frozen=True)
class CommandResult:
    """Small immutable result returned by :func:`run`.

    Streams that were not captured are represented by an empty value of the
    selected text or binary type.  This keeps every successful result safe to
    inspect without weakening its type to ``None``.
    """

    argv: tuple[str, ...]
    returncode: int
    stdout: str | bytes
    stderr: str | bytes

    def check_returncode(self) -> None:
        """Raise :class:`CommandFailed` when the child did not succeed."""
        if self.returncode != 0:
            raise CommandFailed(self)


class TextCommandResult(CommandResult):
    """Result whose captured streams were decoded to text."""

    stdout: str
    stderr: str


class BinaryCommandResult(CommandResult):
    """Result whose captured streams remain bytes."""

    stdout: bytes
    stderr: bytes


class CommandFailed(RuntimeError):
    """A validated command ran and returned a non-zero status."""

    def __init__(self, result: CommandResult):
        self.result = result
        super().__init__(f"command exited {result.returncode}: {result.argv[0]}")


class CommandTimedOut(TimeoutError):
    """A command exceeded its wall-clock deadline and was terminated."""

    def __init__(
        self,
        argv: tuple[str, ...],
        timeout_seconds: float,
        stdout: str | bytes | None,
        stderr: str | bytes | None,
    ):
        self.argv = argv
        self.timeout_seconds = timeout_seconds
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(f"command timed out after {timeout_seconds:g}s: {argv[0]}")


class CommandOutputLimitExceeded(RuntimeError):
    """Captured output reached the configured in-memory ceiling."""

    def __init__(
        self,
        argv: tuple[str, ...],
        max_output_bytes: int,
        stdout: str | bytes | None,
        stderr: str | bytes | None,
    ):
        self.argv = argv
        self.max_output_bytes = max_output_bytes
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(f"command exceeded {max_output_bytes} captured bytes: {argv[0]}")


class _CaptureOverflow(RuntimeError):
    """Internal signal from a stream reader to the process supervisor."""


@dataclass
class _CaptureBudget:
    limit: int
    used: int = 0

    def retain(self, chunk: bytes, destination: bytearray) -> None:
        remaining = self.limit - self.used
        if remaining > 0:
            kept = chunk[:remaining]
            destination.extend(kept)
            self.used += len(kept)
        if len(chunk) > remaining:
            raise _CaptureOverflow


@dataclass(frozen=True)
class _AllowedExecutables:
    names: frozenset[str]
    paths: frozenset[Path]


@dataclass(frozen=True)
class _RunSettings:
    """The per-call options that outlive the argument validation."""

    text: bool
    errors: str
    check: bool
    timeout_seconds: float
    max_output_bytes: int


@dataclass(frozen=True)
class _RunConfiguration:
    environment: dict[str, str]
    working_directory: str | None
    encoding: str
    payload: bytes | None
    capture_stdout: bool
    capture_stderr: bool
    process_kwargs: dict[str, Any]


def _stringify(value: Arg, *, label: str) -> str:
    try:
        text = os.fspath(value)
    except TypeError as exc:
        raise CommandValidationError(f"{label} must be a string or path") from exc
    if not isinstance(text, str):
        raise CommandValidationError(f"{label} must resolve to text, not bytes")
    if "\0" in text:
        raise CommandValidationError(f"{label} contains a NUL byte")
    encoded = os.fsencode(text)
    if len(encoded) > MAX_ARG_BYTES:
        raise CommandValidationError(f"{label} exceeds {MAX_ARG_BYTES} encoded bytes")
    return text


def _parse_allowed_executables(allowed: Collection[Arg]) -> _AllowedExecutables:
    if not allowed:
        raise CommandValidationError("allowed_executables must not be empty")
    allowed_names: set[str] = set()
    allowed_paths: set[Path] = set()
    for index, value in enumerate(allowed):
        token = _stringify(value, label=f"allowed executable {index}")
        candidate = Path(token).expanduser()
        if candidate.is_absolute():
            try:
                allowed_paths.add(candidate.resolve(strict=True))
            except OSError as exc:
                raise CommandValidationError(
                    f"allowlisted executable is unavailable: {token}"
                ) from exc
        elif len(candidate.parts) == 1:
            allowed_names.add(token)
        else:
            raise CommandValidationError(
                f"allowlisted executable must be bare or absolute: {token}"
            )
    return _AllowedExecutables(frozenset(allowed_names), frozenset(allowed_paths))


def _executable_links(launch: Path) -> tuple[Path, ...]:
    """Collect links in kernel traversal order, including links in target directories.

    POSIX callers preserve trusted links; platforms without getuid launch the resolved file.
    """
    pending = deque(launch.parts)
    directory = Path(launch.anchor)
    links: list[Path] = []
    for _ in range(MAX_EXECUTABLE_WALK_STEPS):
        if not pending:
            return tuple(links)
        component = pending.popleft()
        if component == launch.anchor:
            directory = Path(launch.anchor)
            continue
        if component == "..":
            directory = directory.parent
            continue
        candidate = directory / component
        try:
            metadata = candidate.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                links.append(candidate)
                if len(links) > MAX_EXECUTABLE_LINK_HOPS:
                    raise CommandValidationError(
                        f"executable exceeds MAX_EXECUTABLE_LINK_HOPS={MAX_EXECUTABLE_LINK_HOPS}"
                    )
                pending.extendleft(reversed(candidate.readlink().parts))
            else:
                directory = candidate
        except OSError as exc:
            raise CommandValidationError(f"executable is unavailable: {candidate}") from exc
    if pending:
        raise CommandValidationError(
            f"executable exceeds MAX_EXECUTABLE_WALK_STEPS={MAX_EXECUTABLE_WALK_STEPS}"
        )
    return tuple(links)


def _darwin_acl_library() -> ctypes.CDLL:
    """Declare the native extended-ACL interface before inspecting directory entries."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_link_np.argtypes = [ctypes.c_char_p, ctypes.c_int]
    libc.acl_get_link_np.restype = ctypes.c_void_p
    libc.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    libc.acl_get_entry.restype = ctypes.c_int
    libc.acl_get_tag_type.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    libc.acl_get_tag_type.restype = ctypes.c_int
    libc.acl_free.argtypes = [ctypes.c_void_p]
    libc.acl_free.restype = ctypes.c_int
    return libc


def _darwin_acl_entries_allow(libc: ctypes.CDLL, acl: int) -> bool:
    """Reject allow entries, unreadable tags and ACLs exceeding the native entry bound."""
    entry = ctypes.c_void_p()
    tag = ctypes.c_int()
    for index in range(MAX_DARWIN_ACL_ENTRIES + 1):
        ctypes.set_errno(0)
        status = libc.acl_get_entry(acl, 0 if index == 0 else -1, ctypes.byref(entry))
        if status != 0:
            return status != -1 or ctypes.get_errno() != errno.EINVAL
        if index == MAX_DARWIN_ACL_ENTRIES:
            return True
        if (
            libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0
            or tag.value != _DARWIN_ACL_EXTENDED_DENY
        ):
            return True
    return True


def _darwin_acl_allows_entries(path: Path) -> bool:
    """Fail closed unless a directory has no extended ACL or only readable deny entries."""
    try:
        libc = _darwin_acl_library()
    except (OSError, AttributeError):
        return True
    ctypes.set_errno(0)
    acl = libc.acl_get_link_np(os.fsencode(path), _DARWIN_ACL_TYPE_EXTENDED)
    if not acl:
        return ctypes.get_errno() != errno.ENOENT
    verdict = True
    try:
        verdict = _darwin_acl_entries_allow(libc, acl)
    finally:
        if libc.acl_free(acl) != 0:
            verdict = True
    return verdict


def _directory_allows_link_retargeting(directory: os.stat_result, path: Path) -> bool:
    """Reject macOS ACL grants and nonsticky group/other directory write permission."""
    if sys.platform == "darwin" and _darwin_acl_allows_entries(path):
        return True
    return not directory.st_mode & stat.S_ISVTX and bool(directory.st_mode & 0o022)


def _darwin_entry_protected(entry: Path) -> bool | None:
    """Read the entry's own unlink/rename protections; unreadable flags stay unknown."""
    try:
        flags = getattr(os.lstat(entry), "st_flags", None)  # BSD-only stat field
    except (OSError, AttributeError):
        return None
    return None if flags is None else bool(flags & _DARWIN_REPLACEMENT_PROTECTION)


def _linux_file_protected(entry: Path) -> bool | None:
    """Read Linux inode protections on machines using the generic ioctl encoding."""
    if platform.machine() not in _LINUX_GENERIC_IOCTL_MACHINES:
        return None
    # include/uapi/linux/fs.h: _IOR('f', 1, long); asm-generic/ioctl.h: _IOC_READ=2.
    size = ctypes.sizeof(ctypes.c_long)
    request = (2 << 30) | (size << 16) | (ord("f") << 8) | 1
    try:
        fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            try:
                flags = fcntl.ioctl(fd, request, bytes(size))
            except OSError as exc:
                if exc.errno in (errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
                    return False
                return None
        finally:
            os.close(fd)
    except OSError:
        return None
    if not isinstance(flags, bytes) or len(flags) != size:
        return None
    return bool(int.from_bytes(flags, sys.byteorder) & _LINUX_REPLACEMENT_PROTECTION)


def _executable_entry_protected(entry: Path, *, symlink: bool = False) -> bool | None:
    """Read replacement protection; Linux symlinks have no inode protection flags."""
    if sys.platform == "darwin":
        return _darwin_entry_protected(entry)
    return False if symlink else _linux_file_protected(entry)


def _executable_link_trusted(
    link: Path,
    resolved_directory: os.stat_result,
    trusted_owners: tuple[int, int],
    resolved_protected: bool | None,
) -> bool:
    """Check owners and rights, exempting shared directories with matching exposure."""
    try:
        owner = link.lstat().st_uid
        directory = link.parent.stat()
    except OSError:
        return False
    if owner not in trusted_owners or directory.st_uid not in trusted_owners:
        return False
    same_directory = (directory.st_dev, directory.st_ino) == (
        resolved_directory.st_dev,
        resolved_directory.st_ino,
    )
    if same_directory and (
        resolved_protected is False
        or (resolved_protected is True and _executable_entry_protected(link, symlink=True) is True)
    ):
        return True
    return not _directory_allows_link_retargeting(directory, link.parent)


def _executable_links_trusted(links: tuple[Path, ...], resolved: Path) -> bool:
    """Check every link's ownership, reading resolved-file protection once per launch."""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        return False
    try:
        resolved_directory = resolved.parent.stat()
    except OSError:
        return False
    trusted_owners = (0, os.getuid())
    resolved_protected = _executable_entry_protected(resolved) if links else None
    return all(
        _executable_link_trusted(link, resolved_directory, trusted_owners, resolved_protected)
        for link in links
    )


def _resolve_launch_file(launch: Path) -> tuple[Path, Path]:
    """Walk before strict resolution, then evaluate link trust against the resolved file."""
    links = _executable_links(launch) if hasattr(os, "getuid") else ()
    resolved = launch.resolve(strict=True)
    trusted = hasattr(os, "getuid") and _executable_links_trusted(links, resolved)
    return (launch if trusted else resolved), resolved


def _resolve_absolute_executable(
    executable: str,
    requested: Path,
    allowed: _AllowedExecutables,
    search_path: str,
) -> tuple[Path, Path]:
    """Select a launch path and require its resolved file to match the allowlist."""
    try:
        launch, resolved = _resolve_launch_file(requested)
    except OSError as exc:
        raise CommandValidationError(f"executable is unavailable: {executable}") from exc
    name_matches: set[Path] = set()
    for name in allowed.names:
        found = shutil.which(name, path=search_path)
        if found is not None:
            name_matches.add(Path(found).resolve(strict=True))
    if resolved not in allowed.paths and resolved not in name_matches:
        raise CommandValidationError(f"executable is not allowlisted: {resolved}")
    return launch, resolved


def _checked_executable(
    executable: str, allowed_values: Collection[Arg], search_path: str
) -> tuple[str, Path]:
    """Validate the resolved file and preserve trusted POSIX links for venv discovery.

    Untrusted chains and platforms without os.getuid launch the resolved file instead.
    """
    allowed = _parse_allowed_executables(allowed_values)

    requested = Path(executable).expanduser()
    if requested.is_absolute():
        launch, resolved = _resolve_absolute_executable(executable, requested, allowed, search_path)
    elif len(requested.parts) == 1:
        if executable not in allowed.names:
            raise CommandValidationError(f"executable name is not allowlisted: {executable}")
        found = shutil.which(executable, path=search_path)
        if found is None:
            raise CommandValidationError(f"executable is unavailable: {executable}")
        # Keep PATH links for trust validation before selecting the launch path.
        launch, resolved = _resolve_launch_file(Path(found).absolute())
    else:
        raise CommandValidationError(f"executable path must be absolute or bare: {executable}")

    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise CommandValidationError(f"executable is not a runnable file: {resolved}")
    return str(launch), resolved


def _resolve_allowed_executable(
    executable: str, allowed_values: Collection[Arg], search_path: str
) -> str:
    """Return the allowlisted executable file for callers that need its canonical path."""
    return str(_checked_executable(executable, allowed_values, search_path)[1])


def executable_argument(executable: Arg, root: Arg) -> str:
    """Return `executable` as `run()` accepts it, resolving a relative path against `root`.

    `run()` takes a bare name (looked up on PATH) or an absolute path and refuses
    a relative path with a directory part. A caller that reads a path such as
    `core/build/tools/vmaf` from an option or the environment passes it through
    here: a bare name stays as it is, an absolute path stays as it is, and any
    other non-absolute value is made absolute against `root`.
    The final name is kept, not resolved: `vmafx` is a symlink to `vmaf`, and
    the CLI picks its mode from the name it was started as.
    """
    text = _stringify(executable, label="executable")
    path = Path(text).expanduser()
    if path.is_absolute():
        return str(path)
    separators = {"/", os.sep, os.altsep or os.sep}
    if text not in (".", "..") and not any(sep in text for sep in separators):
        return text
    # absolute() + normpath(), not resolve(): the final symlink keeps its name.
    return os.path.normpath((Path(root) / path).absolute())


def resolve_executable(executable: Arg, root: Arg | None = None) -> str:
    """Return the absolute, runnable path `run()` would execute for `executable`.

    Resolves a bare name on PATH or a relative path against `root` (defaulting
    to the current working directory).

    Returns:
        The validated, absolute path to the runnable executable file.

    Raises:
        CommandValidationError: If the executable is missing, not a regular file,
            or not executable.
    """
    value = executable_argument(executable, root if root is not None else Path.cwd())
    return _resolve_allowed_executable(value, (value,), os.environ.get("PATH", os.defpath))


def _validated_argv(
    argv: Sequence[Arg], allowed_executables: Collection[Arg], search_path: str
) -> tuple[str, ...]:
    """Validate bounded arguments and select the trusted absolute launch path."""
    if not argv:
        raise CommandValidationError("argv must contain an executable")
    if len(argv) > MAX_ARG_COUNT:
        raise CommandValidationError(f"argv exceeds {MAX_ARG_COUNT} entries")
    values = tuple(_stringify(value, label=f"argv[{index}]") for index, value in enumerate(argv))
    if sum(len(os.fsencode(value)) + 1 for value in values) > MAX_ARGV_BYTES:
        raise CommandValidationError(f"argv exceeds {MAX_ARGV_BYTES} encoded bytes")
    executable = _checked_executable(values[0], allowed_executables, search_path)[0]
    return (executable, *values[1:])


def _validated_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    source = os.environ if environment is None else environment
    result: dict[str, str] = {}
    for key, value in source.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise CommandValidationError("environment keys and values must be strings")
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise CommandValidationError(f"invalid environment entry: {key!r}")
        result[key] = value
    return result


def _decode(data: bytes | None, *, text: bool, encoding: str, errors: str) -> str | bytes | None:
    if data is None or not text:
        return data
    return data.decode(encoding, errors)


def _working_directory(cwd: str | os.PathLike[str] | None) -> str | None:
    if cwd is None:
        return None
    try:
        directory = Path(cwd).expanduser().resolve(strict=True)
    except OSError as exc:
        raise CommandValidationError(f"working directory is unavailable: {cwd}") from exc
    if not directory.is_dir():
        raise CommandValidationError(f"working directory is not a directory: {directory}")
    return str(directory)


def _validate_run_options(
    *,
    input_data: str | bytes | None,
    capture_output: bool,
    stdout: IO[Any] | None,
    stderr: IO[Any] | None,
    stderr_to_stdout: bool,
    text: bool,
    timeout_seconds: float,
    max_output_bytes: int,
) -> None:
    if timeout_seconds <= 0:
        raise CommandValidationError("timeout_seconds must be positive")
    if max_output_bytes <= 0:
        raise CommandValidationError("max_output_bytes must be positive")
    if capture_output and (stdout is not None or stderr is not None):
        raise CommandValidationError("capture_output cannot be combined with stdout or stderr")
    if stderr_to_stdout and stderr is not None:
        raise CommandValidationError("stderr_to_stdout cannot be combined with stderr")
    if isinstance(input_data, str) and not text:
        raise CommandValidationError("string input_data requires text=True")
    if isinstance(input_data, bytes) and text:
        raise CommandValidationError("bytes input_data requires text=False")


def _prepare_run_configuration(
    *,
    cwd: str | os.PathLike[str] | None,
    environment: dict[str, str],
    input_data: str | bytes | None,
    capture_output: bool,
    stdout: IO[Any] | None,
    stderr: IO[Any] | None,
    stderr_to_stdout: bool,
    settings: _RunSettings,
    encoding: str | None,
) -> _RunConfiguration:
    _validate_run_options(
        input_data=input_data,
        capture_output=capture_output,
        stdout=stdout,
        stderr=stderr,
        stderr_to_stdout=stderr_to_stdout,
        text=settings.text,
        timeout_seconds=settings.timeout_seconds,
        max_output_bytes=settings.max_output_bytes,
    )
    errors = settings.errors
    selected_encoding = encoding or locale.getpreferredencoding(False)
    capture_stdout = capture_output
    capture_stderr = capture_output and not stderr_to_stdout
    stdout_target: Any = asyncio.subprocess.PIPE if capture_stdout else stdout
    if stderr_to_stdout:
        stderr_target: Any = asyncio.subprocess.STDOUT
    else:
        stderr_target = asyncio.subprocess.PIPE if capture_stderr else stderr
    payload = (
        input_data.encode(selected_encoding, errors) if isinstance(input_data, str) else input_data
    )
    process_kwargs: dict[str, Any] = {
        "cwd": _working_directory(cwd),
        "env": environment,
        "stdin": asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        "stdout": stdout_target,
        "stderr": stderr_target,
    }
    if os.name == "posix":
        process_kwargs["start_new_session"] = True
    elif os.name == "nt":
        process_kwargs["creationflags"] = (
            _WINDOWS_CREATE_NEW_PROCESS_GROUP | _WINDOWS_CREATE_SUSPENDED
        )
    return _RunConfiguration(
        environment=process_kwargs["env"],
        working_directory=process_kwargs["cwd"],
        encoding=selected_encoding,
        payload=payload,
        capture_stdout=capture_stdout,
        capture_stderr=capture_stderr,
        process_kwargs=process_kwargs,
    )


async def _read_bounded(
    reader: asyncio.StreamReader,
    destination: bytearray,
    budget: _CaptureBudget,
) -> None:
    while chunk := await reader.read(READ_CHUNK_BYTES):
        budget.retain(chunk, destination)


class _ThreadEntry32(ctypes.Structure):
    """THREADENTRY32 from tlhelp32.h."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


def _kernel32() -> ctypes.CDLL:
    """Load kernel32 with typed signatures for the job-object calls; Windows only."""
    if sys.platform != "win32":
        raise OSError(errno.ENOSYS, "Windows job objects require Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, flag = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    entry = ctypes.POINTER(_ThreadEntry32)
    signatures: dict[str, tuple[tuple[Any, ...], Any]] = {
        "CreateJobObjectW": ((ctypes.c_void_p, ctypes.c_wchar_p), handle),
        "OpenProcess": ((dword, flag, dword), handle),
        "AssignProcessToJobObject": ((handle, handle), flag),
        "TerminateJobObject": ((handle, ctypes.c_uint), flag),
        "CloseHandle": ((handle,), flag),
        "CreateToolhelp32Snapshot": ((dword, dword), handle),
        "Thread32First": ((handle, entry), flag),
        "Thread32Next": ((handle, entry), flag),
        "OpenThread": ((dword, flag, dword), handle),
        "ResumeThread": ((handle,), dword),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(kernel32, name)
        function.argtypes = argtypes
        function.restype = restype
    return kernel32


def _windows_error(call: str) -> OSError:
    """Wrap the calling thread's last Windows error with the name of the failed call."""
    if sys.platform != "win32":
        return OSError(errno.ENOSYS, f"{call} requires Windows")
    return ctypes.WinError(ctypes.get_last_error(), f"{call} failed")


def _close_handle(kernel32: ctypes.CDLL, handle: int) -> None:
    """Close one Windows handle, raising when the kernel refuses."""
    if not kernel32.CloseHandle(handle):
        raise _windows_error("CloseHandle")


def _resume_thread(kernel32: ctypes.CDLL, thread_id: int) -> None:
    """Resume one suspended thread by id."""
    thread = kernel32.OpenThread(_WINDOWS_THREAD_SUSPEND_RESUME, False, thread_id)
    if not thread:
        raise _windows_error("OpenThread")
    try:
        if kernel32.ResumeThread(thread) == _WINDOWS_RESUME_FAILED:
            raise _windows_error("ResumeThread")
    finally:
        _close_handle(kernel32, thread)


def _resume_process_threads(kernel32: ctypes.CDLL, pid: int) -> int:
    """Resume every thread `pid` owns and return how many; a child started suspended has one."""
    snapshot = kernel32.CreateToolhelp32Snapshot(_WINDOWS_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _WINDOWS_INVALID_HANDLE:
        raise _windows_error("CreateToolhelp32Snapshot")
    resumed = 0
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        more = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        for _ in range(_WINDOWS_MAX_SNAPSHOT_THREADS):
            if not more:
                break
            if entry.th32OwnerProcessID == pid:
                _resume_thread(kernel32, entry.th32ThreadID)
                resumed += 1
            more = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        _close_handle(kernel32, snapshot)
    return resumed


class _WindowsJob:
    """Own the job object that holds one Windows child and every descendant it starts."""

    def __init__(self, kernel32: ctypes.CDLL, handle: int) -> None:
        """Keep the loaded kernel32 and the open job handle."""
        self._kernel32 = kernel32
        self._handle: int | None = handle

    @classmethod
    def contain(cls, pid: int) -> _WindowsJob:
        """Assign the suspended child `pid` to a new job, then resume it.

        On any failure the job is terminated when the child already joined it, then closed. The raw
        handle is closed directly when the failure comes before the wrapper owns it.
        """
        kernel32 = _kernel32()
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise _windows_error("CreateJobObjectW")
        try:
            job = cls(kernel32, handle)
        except BaseException:
            with contextlib.suppress(OSError):
                _close_handle(kernel32, handle)
            raise
        assigned = False
        try:
            job._assign(pid)
            assigned = True
            if _resume_process_threads(kernel32, pid) == 0:
                raise OSError(errno.ESRCH, f"no thread found for suspended process {pid}")
        except BaseException:
            if assigned:
                job.terminate()
            with contextlib.suppress(OSError):
                job.close()
            raise
        return job

    def _assign(self, pid: int) -> None:
        """Put process `pid` in this job."""
        access = _WINDOWS_PROCESS_SET_QUOTA | _WINDOWS_PROCESS_TERMINATE
        process = self._kernel32.OpenProcess(access, False, pid)
        if not process:
            raise _windows_error("OpenProcess")
        try:
            if not self._kernel32.AssignProcessToJobObject(self._handle, process):
                raise _windows_error("AssignProcessToJobObject")
        finally:
            _close_handle(self._kernel32, process)

    def terminate_error(self) -> OSError | None:
        """End every process in the job and return the reason when that fails."""
        if self._handle is None:
            return OSError(errno.EBADF, "job object already closed")
        if self._kernel32.TerminateJobObject(self._handle, 1):
            return None
        return _windows_error("TerminateJobObject")

    def terminate(self) -> bool:
        """End every process in the job; False when the job is closed or the call fails."""
        return self.terminate_error() is None

    def close(self) -> None:
        """Release the job handle once; processes still in the job keep running."""
        handle, self._handle = self._handle, None
        if handle is not None:
            _close_handle(self._kernel32, handle)


class _ChildProcess(asyncio.SubprocessProtocol):
    """Keep the pipe transports available while retaining stream-based capture."""

    def __init__(self) -> None:
        """Prepare the stream adapters and subprocess lifecycle events."""
        self.transport: asyncio.SubprocessTransport
        self.stdin: asyncio.StreamWriter | None = None
        self.output: dict[int, asyncio.StreamReader] = {}
        self.streams: dict[int, asyncio.StreamReaderProtocol] = {}
        self.exited = asyncio.Event()
        self.closed = asyncio.Event()
        self.windows_job: _WindowsJob | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Attach stream adapters to the pipes the subprocess transport opened."""
        self.transport = cast(asyncio.SubprocessTransport, transport)
        loop = asyncio.get_running_loop()
        for fd in (0, 1, 2):
            pipe = self.transport.get_pipe_transport(fd)
            if pipe is None:
                continue
            reader = asyncio.StreamReader()
            stream = self.streams[fd] = asyncio.StreamReaderProtocol(reader)
            stream.connection_made(pipe)
            if fd == 0:
                self.stdin = asyncio.StreamWriter(
                    cast(asyncio.WriteTransport, pipe), stream, reader, loop
                )
            else:
                self.output[fd] = reader

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        """Feed the corresponding output reader, including its flow control."""
        self.streams[fd].data_received(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        """Deliver EOF or a pipe error to its stream adapter."""
        self.streams[fd].connection_lost(exc)

    def pause_writing(self) -> None:
        """Apply stdin backpressure to the writer's drain waiter."""
        self.streams[0].pause_writing()

    def resume_writing(self) -> None:
        """Allow the stdin writer to finish draining."""
        self.streams[0].resume_writing()

    def process_exited(self) -> None:
        """Record child exit independently of any inherited pipe ends."""
        self.exited.set()

    def connection_lost(self, exc: Exception | None) -> None:
        """Record completion after the child exits and all pipes disconnect."""
        self.closed.set()

    async def close(self, *, discard_input: bool) -> None:
        """Close pipes locally, even when an escaped descendant holds them open."""
        if discard_input and self.stdin is not None:
            pipe = self.stdin.transport
            # A graceful close would wait for an inherited read end to accept this buffer.
            if pipe.get_write_buffer_size():
                pipe.abort()
        self.transport.close()
        if discard_input:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.closed.wait(), timeout=TERMINATION_GRACE_SECONDS)


async def _contain_windows_child(process: _ChildProcess) -> None:
    """Hold the suspended Windows child in a new job, then let it run.

    On any failure kill the child, wait a bounded time for its exit and close its transport.
    """
    try:
        process.windows_job = _WindowsJob.contain(process.transport.get_pid())
    except BaseException:
        try:
            # The child may have exited; a kill OSError must not replace the containment error.
            with contextlib.suppress(OSError):
                process.transport.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.exited.wait(), timeout=TERMINATION_GRACE_SECONDS)
        finally:
            process.transport.close()
        raise


async def _write_input(writer: asyncio.StreamWriter, data: bytes) -> None:
    """Close child input after writing, tolerating a child that closes its pipe early."""
    try:
        writer.write(data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        writer.close()


async def _terminate_windows_process_tree(pid: int) -> bool:
    """Terminate the process tree rooted at `pid` on Windows using taskkill.

    Returns:
        True when taskkill exits with status 0; False when taskkill fails,
        times out, or is unavailable.
    """
    try:
        taskkill = resolve_executable("taskkill")
    except CommandValidationError:
        return False
    try:
        process = await asyncio.create_subprocess_exec(
            taskkill,
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        await asyncio.wait_for(process.wait(), timeout=WINDOWS_TREE_KILL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(asyncio.TimeoutError, OSError):
            await asyncio.wait_for(process.wait(), timeout=TERMINATION_GRACE_SECONDS)
        return False
    except OSError:
        return False
    return process.returncode == 0


def terminate_windows_process_tree(pid: int) -> bool:
    """Terminate the process tree rooted at `pid` on Windows using taskkill.

    Returns:
        True when taskkill exits with status 0; False when taskkill fails,
        times out, or is unavailable.

    Raises:
        CommandValidationError: When `pid` is not a positive integer.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise CommandValidationError(f"invalid process id: {pid!r}")
    return asyncio.run(_terminate_windows_process_tree(pid))


async def _reap_windows_child(process: _ChildProcess) -> None:
    """Terminate, then kill, the direct Windows child and wait for it to exit.

    An ``OSError`` other than ``ProcessLookupError`` from ``terminate()`` or ``kill()``, such as
    access denied, raises ``RuntimeError`` chained to it, so callers that handle ``RuntimeError``
    keep their own error.
    """
    transport = process.transport
    try:
        transport.terminate()
    except ProcessLookupError:
        return
    except OSError as exc:
        raise RuntimeError(f"unable to terminate timed-out process {transport.get_pid()}") from exc
    try:
        await asyncio.wait_for(process.exited.wait(), timeout=TERMINATION_GRACE_SECONDS)
        return
    except asyncio.TimeoutError:
        pass
    try:
        transport.kill()
    except ProcessLookupError:
        return
    except OSError as exc:
        raise RuntimeError(f"unable to kill timed-out process {transport.get_pid()}") from exc
    try:
        await asyncio.wait_for(process.exited.wait(), timeout=TERMINATION_GRACE_SECONDS)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"unable to reap timed-out process {transport.get_pid()}") from exc


async def _reap_after_job_failure(process: _ChildProcess, pid: int, job_error: OSError) -> None:
    """Reap the direct Windows child after the job could not be ended.

    When the reap fails too, the raised ``RuntimeError`` names both failures, keeps the job error
    as its cause and the reap error as its context.
    """
    try:
        await _reap_windows_child(process)
    except RuntimeError as reap_error:
        raise RuntimeError(f"unable to end the job of process {pid}; {reap_error}") from job_error


async def _terminate_windows_child(process: _ChildProcess) -> None:
    """End the Windows job, or the process tree without one, then reap the direct child.

    The job reaches descendants after the direct child exited; ``taskkill /T`` only finds a tree
    whose root still runs. A failed job termination raises ``RuntimeError`` chained to the Windows
    error: after the tree kill and reap while the leader still runs, and at once when the leader
    has exited, because a dead leader proves nothing about descendants.
    After a timeout or an output limit that error becomes the cause of the limit exception.
    When the fallback reap also fails, the raised error names the reap failure, keeps the job
    error as its cause and the reap error as its context.
    """
    transport = process.transport
    job = process.windows_job
    job_error = None if job is None else job.terminate_error()
    if job is not None and job_error is None:
        if transport.get_returncode() is None:
            await _reap_windows_child(process)
        return
    pid = transport.get_pid()
    if transport.get_returncode() is None:
        await _terminate_windows_process_tree(pid)
        if transport.get_returncode() is None:
            if job_error is None:
                await _reap_windows_child(process)
            else:
                await _reap_after_job_failure(process, pid, job_error)
    if job_error is not None:
        raise RuntimeError(f"unable to end the job of process {pid}") from job_error


async def _terminate_process_group(process: _ChildProcess) -> None:
    """End the child's process group on POSIX; on Windows end the job (the process tree when
    there is no job), then reap the direct child.
    """
    if os.name == "posix":
        await _terminate_posix_process_group(process)
        return
    await _terminate_windows_child(process)


def _posix_process_group_exists(group_id: int) -> bool:
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def signal_process_group(group_id: object, selected_signal: int) -> bool:
    """Signal one child's process group; refuse every target that is not one.

    ``killpg(1, sig)`` is ``kill(-1, sig)`` and reaches every process the user
    owns, ``killpg(0, sig)`` reaches the caller's own group, and a test double's
    pid can index to 1 (``operator.index(MagicMock().pid)``). Such a target
    raises :class:`ValueError` before anything is sent. Returns ``False`` when
    the group no longer exists.
    """
    if (
        not isinstance(group_id, int)
        or isinstance(group_id, bool)
        or group_id <= 1
        or group_id == os.getpgrp()
    ):
        raise ValueError(f"refusing to signal process group {group_id!r}")
    try:
        os.killpg(group_id, selected_signal)
    except ProcessLookupError:
        return False
    return True


async def _terminate_posix_process_group(process: _ChildProcess) -> None:
    """Terminate the whole session even when its original leader already exited."""
    pid = process.transport.get_pid()
    if not signal_process_group(pid, signal.SIGTERM):
        return

    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINATION_GRACE_SECONDS
    while _posix_process_group_exists(pid) and loop.time() < deadline:
        await asyncio.sleep(min(0.05, max(0.0, deadline - loop.time())))
    if _posix_process_group_exists(pid):
        signal_process_group(pid, signal.SIGKILL)
    if process.transport.get_returncode() is None:
        try:
            await asyncio.wait_for(process.exited.wait(), timeout=TERMINATION_GRACE_SECONDS)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"unable to reap timed-out process {pid}") from exc


async def _cleanup_process(
    process: _ChildProcess, tasks: Sequence[asyncio.Task[Any]], *, finished: bool
) -> None:
    """Stop unfinished I/O and terminate the process group before closing its pipes."""
    try:
        if not finished:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await _terminate_process_group(process)
    finally:
        await process.close(discard_input=not finished)


async def _drain_after_deferrals(process: _ChildProcess, future: asyncio.Future[None]) -> None:
    """Wait for ``future`` without sending a signal of its own.

    ``future`` owns any TERM-then-KILL escalation (the job on Windows) and the pipe close, and
    ends within ``_CLEANUP_DRAIN_SECONDS``. A signal sent here could reach a reused group id once
    termination returned. The wait is bounded by ``_CLEANUP_DRAIN_SECONDS`` only, so repeated
    cancellation cannot shorten it, and it never cancels ``future``. Raise ``RuntimeError`` when
    it is still pending; otherwise surface what the cleanup raised.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CLEANUP_DRAIN_SECONDS
    while not future.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({future}, timeout=remaining)
    if not future.done():
        pid = process.transport.get_pid()
        raise RuntimeError(f"unable to reap process {pid} after repeated cancellation")
    future.result()


async def _shield_deferring_cancellation(
    process: _ChildProcess, future: asyncio.Future[None]
) -> asyncio.CancelledError | None:
    """Await ``future`` while deferring repeated caller cancellation.

    Return the last recorded cancellation, or ``None``. When the deferrals run out it waits a
    bounded time for the future, which owns the termination, so the cancellation it returns never
    outruns the reap.
    """
    cancellation: asyncio.CancelledError | None = None
    for _ in range(_MAX_CLEANUP_CANCELLATIONS):
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError as exc:
            cancellation = exc
            if not future.done():
                continue
            future.result()
        break
    else:
        await _drain_after_deferrals(process, future)
    return cancellation


async def _await_cleanup(
    process: _ChildProcess, tasks: Sequence[asyncio.Task[Any]], *, finished: bool
) -> None:
    """Let cleanup run independently while deferring repeated caller cancellation.

    A cancellation also ends the process group of a finished run, so a descendant that left the
    captured pipes cannot outlive the cancelled call.
    """
    cleanup = asyncio.ensure_future(_cleanup_process(process, tasks, finished=finished))
    cancellation = await _shield_deferring_cancellation(process, cleanup)
    if cancellation is not None and finished:
        termination = asyncio.ensure_future(_terminate_process_group(process))
        await _shield_deferring_cancellation(process, termination)
    if cancellation is not None:
        raise cancellation


async def _cleanup_after_limit(
    process: _ChildProcess, tasks: Sequence[asyncio.Task[Any]], *, finished: bool, limited: bool
) -> RuntimeError | None:
    """Run the cleanup; return its ``RuntimeError`` when a timeout or output limit ended the run.

    The caller chains that error to the limit exception, so a failed job or reap neither replaces
    the timeout nor drops the partial output. Without a limit the error propagates.
    """
    try:
        await _await_cleanup(process, tasks, finished=finished)
    except RuntimeError as exc:
        if not limited:
            raise
        return exc
    return None


async def _supervise(
    process: _ChildProcess,
    configuration: _RunConfiguration,
    settings: _RunSettings,
) -> tuple[bytes | None, bytes | None, bool, bool, RuntimeError | None]:
    """Capture output and close the child transport on every exit path."""
    timeout_seconds = settings.timeout_seconds
    stdout_bytes = bytearray()
    stderr_bytes = bytearray()
    budget = _CaptureBudget(settings.max_output_bytes)
    tasks: list[asyncio.Task[Any]] = [asyncio.create_task(process.exited.wait())]
    if configuration.capture_stdout:
        tasks.append(asyncio.create_task(_read_bounded(process.output[1], stdout_bytes, budget)))
    if configuration.capture_stderr:
        tasks.append(asyncio.create_task(_read_bounded(process.output[2], stderr_bytes, budget)))
    if configuration.payload is not None:
        assert process.stdin is not None
        tasks.append(asyncio.create_task(_write_input(process.stdin, configuration.payload)))

    timed_out = False
    overflowed = False
    finished = False
    cleanup_error: RuntimeError | None = None
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout_seconds)
        finished = True
    except asyncio.TimeoutError:
        timed_out = True
    except _CaptureOverflow:
        overflowed = True
    finally:
        cleanup_error = await _cleanup_after_limit(
            process, tasks, finished=finished, limited=timed_out or overflowed
        )
    stdout = bytes(stdout_bytes) if configuration.capture_stdout else None
    stderr = bytes(stderr_bytes) if configuration.capture_stderr else None
    return stdout, stderr, timed_out, overflowed, cleanup_error


def _finalize_result(
    command: tuple[str, ...],
    returncode: int | None,
    configuration: _RunConfiguration,
    captured: tuple[bytes | None, bytes | None, bool, bool, RuntimeError | None],
    settings: _RunSettings,
) -> CommandResult:
    stdout, stderr, timed_out, overflowed, cleanup_error = captured
    text, errors, check = settings.text, settings.errors, settings.check
    timeout_seconds, max_output_bytes = settings.timeout_seconds, settings.max_output_bytes
    decoded_stdout = _decode(
        stdout,
        text=text,
        encoding=configuration.encoding,
        errors=errors,
    )
    decoded_stderr = _decode(
        stderr,
        text=text,
        encoding=configuration.encoding,
        errors=errors,
    )
    if timed_out:
        raise CommandTimedOut(
            command, timeout_seconds, decoded_stdout, decoded_stderr
        ) from cleanup_error
    if overflowed:
        raise CommandOutputLimitExceeded(
            command, max_output_bytes, decoded_stdout, decoded_stderr
        ) from cleanup_error
    assert returncode is not None
    result: CommandResult
    if text:
        assert decoded_stdout is None or isinstance(decoded_stdout, str)
        assert decoded_stderr is None or isinstance(decoded_stderr, str)
        result = TextCommandResult(
            command,
            returncode,
            decoded_stdout or "",
            decoded_stderr or "",
        )
    else:
        assert decoded_stdout is None or isinstance(decoded_stdout, bytes)
        assert decoded_stderr is None or isinstance(decoded_stderr, bytes)
        result = BinaryCommandResult(
            command,
            returncode,
            decoded_stdout or b"",
            decoded_stderr or b"",
        )
    if check:
        result.check_returncode()
    return result


async def _spawn(
    argv: tuple[Arg, ...], command: tuple[str, ...], configuration: _RunConfiguration
) -> _ChildProcess:
    """Start the child; on Windows hold it in a job object before it runs any code."""
    # Keep trusted launch links intact; untrusted chains launch the resolved file.
    # Preserve the caller's argv[0]: a multi-call program (the `vmafx` link to `vmaf`)
    # selects its mode from that name.
    _, process = await asyncio.get_running_loop().subprocess_exec(
        _ChildProcess,
        _stringify(argv[0], label="argv[0]"),
        *command[1:],
        executable=command[0],
        **configuration.process_kwargs,
    )
    if os.name == "nt":
        await _contain_windows_child(process)
    return process


@overload
async def run_async(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: Literal[True],
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> TextCommandResult: ...


@overload
async def run_async(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: Literal[False] = False,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> BinaryCommandResult: ...


@overload
async def run_async(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: bool,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> CommandResult: ...


async def run_async(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: bool = False,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> CommandResult:
    """Run one validated command without a shell.

    ``env=None`` copies the current environment; a supplied mapping replaces it
    exactly.  Standard input is closed unless ``input_data`` is provided.
    Captured stdout and stderr share ``max_output_bytes`` so a child cannot
    double the allocation by flooding both streams.
    """
    # Read the caller's sequence once: validation and launch both use this copy,
    # so a caller that changes its list meanwhile cannot swap the name launched.
    argv = tuple(argv)
    environment = _validated_environment(env)
    command = _validated_argv(argv, allowed_executables, environment.get("PATH", os.defpath))
    settings = _RunSettings(text, errors, check, timeout_seconds, max_output_bytes)
    configuration = _prepare_run_configuration(
        cwd=cwd,
        environment=environment,
        input_data=input_data,
        capture_output=capture_output,
        stdout=stdout,
        stderr=stderr,
        stderr_to_stdout=stderr_to_stdout,
        settings=settings,
        encoding=encoding,
    )
    process = await _spawn(argv, command, configuration)
    try:
        captured = await _supervise(process, configuration, settings)
    finally:
        if process.windows_job is not None:
            process.windows_job.close()
    return _finalize_result(
        command, process.transport.get_returncode(), configuration, captured, settings
    )


@overload
def run(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: Literal[True],
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> TextCommandResult: ...


@overload
def run(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: Literal[False] = False,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> BinaryCommandResult: ...


@overload
def run(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: bool,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> CommandResult: ...


def run(
    argv: Sequence[Arg],
    *,
    allowed_executables: Collection[Arg],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input_data: str | bytes | None = None,
    capture_output: bool = False,
    stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None,
    stderr_to_stdout: bool = False,
    text: bool = False,
    encoding: str | None = None,
    errors: str = "strict",
    check: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> CommandResult:
    """Synchronous entry point; async callers should await :func:`run_async`."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "safe_subprocess.run() cannot block an active event loop; await run_async()"
        )
    return asyncio.run(
        run_async(
            argv,
            allowed_executables=allowed_executables,
            cwd=cwd,
            env=env,
            input_data=input_data,
            capture_output=capture_output,
            stdout=stdout,
            stderr=stderr,
            stderr_to_stdout=stderr_to_stdout,
            text=text,
            encoding=encoding,
            errors=errors,
            check=check,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
        )
    )
