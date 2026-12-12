"""Local approval queue and bounded execution for Windows development commands."""

from contextlib import contextmanager, ExitStack
import ctypes as ct
from dataclasses import dataclass
import hmac
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time

from command_rules import match_rule, system_executable
from windows_files import (
    FileError, READ_ATTRIBUTES, absolute_directory, bind, canonical, check_status, checked,
    close_handle, kernel, ntdll, opened_at, require_file, safe_name, wt,
)

OWNER_KEY_NAME = "command-approval.key"
APPROVAL_ROUTE = "/local/command-approval/"
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
REQUEST_TTL = 300
COMMAND_TIMEOUT = 30
OUTPUT_LIMIT = 64 * 1024
QUEUE_LIMIT = 8


def proof(key, payload):
    return hmac.digest(key, payload, "sha256").hex()


class BasicJobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", wt.DWORD),
        ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t),
        ("active_process_limit", wt.DWORD), ("affinity", ct.c_size_t),
        ("priority", wt.DWORD), ("scheduling", wt.DWORD),
    ]


class ExtendedJobLimits(ct.Structure):
    _fields_ = [
        ("basic", BasicJobLimits), ("io", ct.c_ulonglong * 6),
        ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
        ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t),
    ]


create_job = bind(kernel, "CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
set_job = bind(kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
assign_job = bind(kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
terminate_job = bind(kernel, "TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
resume_process = bind(ntdll, "NtResumeProcess", wt.LONG, wt.HANDLE)
current_process = bind(kernel, "GetCurrentProcess", wt.HANDLE)
advapi = ct.WinDLL("advapi32", use_last_error=True)
open_token = bind(advapi, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, ct.POINTER(wt.HANDLE))
get_token_info = bind(advapi, "GetTokenInformation", wt.BOOL, wt.HANDLE, ct.c_int,
                      wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD))


def require_non_elevated():
    token = wt.HANDLE()
    checked(open_token(current_process(), 0x0008, ct.byref(token)))  # TOKEN_QUERY
    try:
        elevated, size = wt.DWORD(), wt.DWORD()
        checked(get_token_info(token, 20, ct.byref(elevated), ct.sizeof(elevated), ct.byref(size)))  # TokenElevation
    finally:
        close_handle(token)
    if elevated.value:
        raise FileError("Commands require the MCP server to run without administrator elevation.")


class StreamCapture:
    def __init__(self, pipe):
        self.data = bytearray()
        self.truncated = False
        self.thread = threading.Thread(target=self.drain, args=(pipe,), daemon=True)
        self.thread.start()

    def drain(self, pipe):
        with pipe:
            try:
                while chunk := os.read(pipe.fileno(), 8192):
                    remaining = OUTPUT_LIMIT - len(self.data)
                    self.data.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        self.truncated = True
            except OSError:
                self.truncated = True

    def result(self):
        self.thread.join(1)
        return self.data.decode("utf-8", errors="replace"), self.truncated or self.thread.is_alive()


get_dll_directory = bind(kernel, "GetDllDirectoryW", wt.DWORD, wt.DWORD, wt.LPWSTR)
set_dll_directory = bind(kernel, "SetDllDirectoryW", wt.BOOL, wt.LPCWSTR)


@contextmanager
def launch_environment(system):
    if system is None:
        yield None
        return
    previous = ct.create_unicode_buffer(32768)
    ct.set_last_error(0)
    length = get_dll_directory(len(previous), previous)
    if length >= len(previous) or (not length and ct.get_last_error()):
        raise FileError("Could not read the current Windows DLL search directory.")
    # A child inherits the alternate DLL search order, which omits its working directory.
    # Give automatic launches only the Windows system paths in the environment.
    checked(set_dll_directory(str(system)))
    try:
        yield {"SystemRoot": str(system.parent), "WINDIR": str(system.parent), "PATH": str(system),
               "NoDefaultCurrentDirectoryInExePath": "1"}
    finally:
        checked(set_dll_directory(previous.value or None))


def run_bounded(argv, cwd, *, system=None):
    require_non_elevated()
    job = checked(create_job(None, None))
    process = None
    captures = {}
    try:
        limits = ExtendedJobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        checked(set_job(job, 9, ct.byref(limits), ct.sizeof(limits)))
        # A suspended primary thread gives the job control before any child code runs.
        with launch_environment(system) as env:
            process = subprocess.Popen(argv, executable=argv[0], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                                       creationflags=0x4 | subprocess.CREATE_NO_WINDOW)
        handle = int(process._handle)  # Windows Popen process handle, valid through wait().
        checked(assign_job(job, handle))
        for pipe in (process.stdout, process.stderr):
            captures[pipe] = StreamCapture(pipe)
        check_status(resume_process(handle))
        timed_out = False
        try:
            process.wait(timeout=COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
        checked(terminate_job(job, 1))
        process.wait(timeout=5)
        stdout_text, stdout_truncated = captures[process.stdout].result()
        stderr_text, stderr_truncated = captures[process.stderr].result()
        return {"status": "timed_out" if timed_out else "completed", "exit_code": process.returncode,
                "stdout": stdout_text, "stderr": stderr_text,
                "stdout_truncated": stdout_truncated, "stderr_truncated": stderr_truncated}
    finally:
        close_handle(job)
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            # Capture threads own their handles once started.
            for pipe in (process.stdout, process.stderr):
                if pipe not in captures:
                    pipe.close()


@contextmanager
def executable_file(path):
    with absolute_directory(path.parent) as parent:
        # Windows system/WinSxS executables legitimately have multiple hard links.
        with opened_at(parent.handle, path.name, READ_ATTRIBUTES, system_file=True) as (handle, info):
            require_file(info)
            resolved = canonical(handle)
            if resolved.suffix.lower() != ".exe":
                raise FileError("Choose a Windows .exe program.")
            yield resolved, info.identity


def executable_path(program):
    path = Path(program)
    if path.is_absolute():
        if not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
            raise FileError("Use an executable on a local Windows drive.")
        for part in path.parts[1:]:
            safe_name(part)
    elif path.name != program:
        raise FileError("Use an executable name on the server PATH or an absolute local executable path.")
    safe_name(path.name)
    if not path.suffix:
        path = path.with_suffix(".exe")
    if path.suffix.lower() != ".exe":
        raise FileError("Choose a Windows .exe program. Invoke script files through their interpreter.")
    return path


def resolve_executable(program):
    path = executable_path(program)
    if path.is_absolute():
        with executable_file(path) as resolved:
            return resolved
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            with executable_file(directory / path) as resolved:
                return resolved
        except (FileError, OSError):
            continue
    raise FileError("The program was not found on the server PATH. Try an absolute local .exe path.")


@dataclass(kw_only=True)
class ApprovalRequest:
    directory: Path
    expires: float = 0
    result: dict | None = None
    running: bool = False
    reviewed: bool = False


@dataclass(kw_only=True)
class CommandRequest(ApprovalRequest):
    argv: tuple[str, ...]
    cwd: str
    directory_id: tuple
    executable: tuple[Path, tuple] | None = None


@dataclass(kw_only=True)
class FileRequest(ApprovalRequest):
    kind: str
    arguments: dict[str, str]
    identity: tuple


class CommandQueue:
    def __init__(self, files, state=None, file_lock=None):
        self.file_lock = file_lock or threading.Lock()
        self.files = files
        self.state = state
        self.lock = threading.Lock()
        self.requests = {}

    def prune(self):
        now = time.monotonic()
        for request_id, request in list(self.requests.items()):
            if not request.running and request.expires <= now:
                del self.requests[request_id]

    def submit(self, argv, cwd):
        if not argv or not argv[0] or len(argv) > 64 or any("\0" in arg for arg in argv):
            raise FileError("Supply 1 to 64 arguments without NUL characters, starting with an executable.")
        try:
            length = len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2
        except UnicodeError:
            raise FileError("Arguments must be valid Unicode.") from None
        if length > 8000:
            raise FileError("The command line exceeds 8,000 UTF-16 code units.")
        executable_path(argv[0])
        require_non_elevated()
        argv = tuple(argv)
        with self.files.command_directory(cwd) as (directory, identity):
            rule = self.automatic_rule(cwd, identity, argv)
            request = CommandRequest(argv=argv, cwd=cwd, directory=directory, directory_id=identity)
        return self.enqueue(request, rule)

    def submit_trash(self, path):
        with self.files.trash_source(path) as (_, _, identity):
            request = FileRequest(kind="trash_file", directory=self.files.root,
                                  arguments={"path": path}, identity=identity)
        return self.enqueue(request)

    def submit_restore(self, trash_id, destination):
        with self.files.restore_source(trash_id, destination) as (_, _, identity):
            request = FileRequest(kind="restore_file", directory=self.files.root,
                                  arguments={"trash_id": trash_id, "destination": destination}, identity=identity)
        return self.enqueue(request)

    def enqueue(self, request, rule=None):
        with self.lock:
            self.prune()
            if sum(other.result is None for other in self.requests.values()) >= QUEUE_LIMIT:
                raise FileError("The local approval queue is full. Try again when requests expire or finish.")
            if len(self.requests) >= 2 * QUEUE_LIMIT:
                oldest = next(key for key, other in self.requests.items() if other.result is not None)
                del self.requests[oldest]
            request_id = secrets.token_hex(16)
            request.expires = time.monotonic() + REQUEST_TTL
            automatic = rule is not None and not any(other.running for other in self.requests.values())
            request.running = automatic
            self.requests[request_id] = request
        if automatic:
            worker = threading.Thread(target=self.execute, args=(request, rule), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                with self.lock:
                    request.running = False
            else:
                return {"request_id": request_id, "status": "running", "approval": "local_rule"}
        return {"request_id": request_id, "status": "pending_local_approval", "expires_in_seconds": REQUEST_TTL}

    def automatic_rule(self, cwd, identity, argv):
        if self.state is None:
            return None
        rule = match_rule(self.state, self.files, cwd, identity, argv)
        if rule is not None:
            try:
                with system_executable(self.files, argv) as (_, executable_id):
                    if executable_id == rule.executable_id:
                        return rule
            except (FileError, OSError):
                pass
        return None

    def find(self, request_id):
        self.prune()
        request = self.requests.get(request_id)
        if request is None:
            raise FileError("Unknown or expired command request.")
        return request

    def status(self, request_id):
        with self.lock:
            request = self.find(request_id)
            if request.result is not None:
                return request.result
            return {"status": "running" if request.running else "pending_local_approval"}

    def pending(self, request_id):
        request = self.find(request_id)
        if request.running or request.result is not None:
            raise FileError("This request is no longer pending.")
        return request

    def preview(self, request_id, request):
        details = {"request_id": request_id, "directory": str(request.directory),
                   "expires_in_seconds": max(0, int(request.expires - time.monotonic()))}
        if isinstance(request, FileRequest):
            details.update(kind=request.kind, **request.arguments)
        else:
            details.update(kind="run_command", requested_argv=request.argv)
            try:
                if request.executable is None:
                    request.executable = resolve_executable(request.argv[0])
            except (FileError, OSError) as error:
                details["error"] = str(error) if isinstance(error, FileError) else "Windows could not open the program."
                return details
            details["launch_argv"] = (str(request.executable[0]), *request.argv[1:])
        request.reviewed = True
        return details

    def list_pending(self):
        with self.lock:
            self.prune()
            return {"requests": [self.preview(key, request) for key, request in self.requests.items()
                                 if not request.running and request.result is None]}

    def review(self, request_id):
        with self.lock:
            request = self.pending(request_id)
            details = self.preview(request_id, request)
            if "error" in details:
                raise FileError(details["error"])
            if isinstance(request, CommandRequest):
                details["timeout_seconds"] = COMMAND_TIMEOUT
            return details

    def reject(self, request_id):
        with self.lock:
            request = self.pending(request_id)
            request.result = {"status": "rejected"}
            request.expires = time.monotonic() + REQUEST_TTL
            return request.result

    def approve(self, request_id):
        with self.lock:
            request = self.pending(request_id)
            if not request.reviewed:
                raise FileError("Review this request before approving it.")
            if any(other.running for other in self.requests.values()):
                raise FileError("Another approved operation is running. Review and try again shortly.")
            request.running = True
        return self.execute(request)

    def execute(self, request, rule=None):
        result = {"status": "failed", "error": "Windows could not start or contain the approved command."}
        try:
            if isinstance(request, FileRequest):
                result = {"status": "failed", "error": "Windows could not complete the approved file operation."}
                with self.file_lock:
                    if request.kind == "trash_file":
                        path = request.arguments["path"]
                        trash_id = self.files.trash(path, request.identity)
                        result = {"status": "completed", "trash_id": trash_id, "original_path": path}
                    elif request.kind == "restore_file":
                        self.files.restore(**request.arguments, expected=request.identity)
                        result = {"status": "completed", "path": request.arguments["destination"]}
                return result
            with ExitStack() as stack:
                directory = stack.enter_context(self.files.command_directory(request.cwd))
                if directory != (request.directory, request.directory_id):
                    raise FileError("The approved directory changed. Submit a new request.")
                if rule is None:
                    path, identity = request.executable
                    executable = stack.enter_context(executable_file(path))
                    if executable != (path, identity):
                        raise FileError("The approved executable changed. Submit a new request.")
                    result = run_bounded([str(path), *request.argv[1:]], str(directory[0]))
                else:
                    system, identity = stack.enter_context(system_executable(self.files, request.argv))
                    if identity != rule.executable_id:
                        raise FileError("The approved system executable changed. Submit a new request.")
                    result = run_bounded(request.argv, str(directory[0]), system=system)
        except FileError as error:
            result = {"status": "failed", "error": str(error)}
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                request.result = result
                request.running = False
                request.expires = time.monotonic() + REQUEST_TTL
        return result
