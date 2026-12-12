"""Windows Native Messaging entry point for the project-local MCP server."""

from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parent.parent
PYTHON = PROJECT / ".venv" / "Scripts" / "python.exe"
SERVER = PROJECT / "server.py"
PORT = 18765
PROXY = f"http://127.0.0.1:{PORT}"
SHUTDOWN_ROUTE = "/local/shutdown"
MAX_FRAME = 8192
APPROVAL_METHODS = {"approval_list": "GET", "approval_accept": "POST", "approval_reject": "DELETE"}
ACTIONS = {"status", "start", "stop", "copy_url", "funnel_on", "funnel_off", *APPROVAL_METHODS}
HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net", re.ASCII)
CONFLICT = "Port 18765 is in use by a listener this host cannot verify."
FUNNEL_CONFLICT = "An unrelated or foreground Tailscale Serve/Funnel configuration exists on port 443. Check Tailscale status before making changes."


class HostError(Exception):
    pass


def api(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


kernel = C.WinDLL("kernel32", use_last_error=True)
shell = C.WinDLL("shell32", use_last_error=True)
nt = C.WinDLL("ntdll", use_last_error=True)
ip = C.WinDLL("iphlpapi", use_last_error=True)
user = C.WinDLL("user32", use_last_error=True)
close_handle = api(kernel, "CloseHandle", W.BOOL, W.HANDLE)
wait = api(kernel, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
open_process = api(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
terminate = api(kernel, "TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
read_memory = api(kernel, "ReadProcessMemory", W.BOOL, W.HANDLE, C.c_void_p, C.c_void_p,
                  C.c_size_t, C.POINTER(C.c_size_t))
query_image_name = api(kernel, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD,
                       W.LPWSTR, C.POINTER(W.DWORD))
is_wow64 = api(kernel, "IsWow64Process", W.BOOL, W.HANDLE, C.POINTER(W.BOOL))
current_process = api(kernel, "GetCurrentProcess", W.HANDLE)
process_id = api(kernel, "GetProcessId", W.DWORD, W.HANDLE)
in_job = api(kernel, "IsProcessInJob", W.BOOL, W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))
query_process = api(nt, "NtQueryInformationProcess", W.LONG, W.HANDLE, W.ULONG,
                    C.c_void_p, W.ULONG, C.c_void_p)
argv_windows = api(shell, "CommandLineToArgvW", C.POINTER(W.LPWSTR), W.LPCWSTR, C.POINTER(C.c_int))
local_free = api(kernel, "LocalFree", W.HANDLE, W.HANDLE)
get_tcp_table = api(ip, "GetExtendedTcpTable", W.DWORD, C.c_void_p, C.POINTER(W.DWORD),
                    W.BOOL, W.ULONG, W.ULONG, W.ULONG)
create_mutex = api(kernel, "CreateMutexW", W.HANDLE, C.c_void_p, W.BOOL, W.LPCWSTR)
release_mutex = api(kernel, "ReleaseMutex", W.BOOL, W.HANDLE)


@contextmanager
def operation_lock():
    handle = create_mutex(None, False, r"Local\com.gemini_tailscale.mcp.18765")
    if not handle:
        raise C.WinError(C.get_last_error())
    try:
        if wait(handle, 20000) not in (0, 0x80):
            raise HostError("Another MCP operation is still in progress. Try again shortly.")
        try:
            yield
        finally:
            release_mutex(handle)
    finally:
        close_handle(handle)


def listeners():
    found = set()
    for family, row_size in ((socket.AF_INET, 24), (socket.AF_INET6, 56)):
        size = W.DWORD()
        table = None
        for _ in range(4):
            result = get_tcp_table(table, C.byref(size), False, family, 3, 0)
            if result == 0:
                break
            if result != 122 or size.value > 16 * 1024 * 1024:
                raise HostError("Windows could not inspect TCP listeners.")
            table = C.create_string_buffer(size.value)
        else:
            raise HostError("The TCP listener table changed repeatedly. Try again shortly.")
        count, = struct.unpack_from("<I", table)
        for offset in range(4, 4 + count * row_size, row_size):
            if family == socket.AF_INET:
                address = table[offset + 4:offset + 8]
                port, pid = offset + 8, offset + 20
            else:
                address = table[offset:offset + 16]
                port, pid = offset + 20, offset + 52
            if struct.unpack_from("!H", table, port)[0] == PORT:
                found.add((socket.inet_ntop(family, address), struct.unpack_from("<I", table, pid)[0]))
    return found


@contextmanager
def process_handle(pid, stopping=False):
    # VM_READ, QUERY_INFORMATION and SYNCHRONIZE; add TERMINATE only for stop.
    handle = open_process(0x100410 | int(stopping), False, pid)
    if not handle:
        raise HostError(CONFLICT)
    try:
        yield handle
    finally:
        close_handle(handle)


def read_remote(handle, address, size):
    data = C.create_string_buffer(size)
    read = C.c_size_t()
    if not read_memory(handle, address, data, size, C.byref(read)) or read.value != size:
        raise HostError(CONFLICT)
    return data.raw


def read_peb_unicode_string(handle, params, offset, wide):
    entry = read_remote(handle, params + offset, 16 if wide else 8)
    length, = struct.unpack_from("<H", entry)
    address, = struct.unpack_from("P", entry, 8 if wide else 4)
    if not address or not length or length % 2 or length > 65534:
        raise HostError(CONFLICT)
    return read_remote(handle, address, length).decode("utf-16-le")


def process_peb_params(handle):
    target_wow, self_wow = W.BOOL(), W.BOOL()
    if (not is_wow64(handle, C.byref(target_wow))
            or not is_wow64(current_process(), C.byref(self_wow))
            or target_wow.value != self_wow.value):
        raise HostError(CONFLICT)
    wide = C.sizeof(C.c_void_p) == 8
    info = (C.c_void_p * 6)()
    if query_process(handle, 0, info, C.sizeof(info), None) != 0 or not info[1]:
        raise HostError(CONFLICT)
    params, = struct.unpack("P", read_remote(handle, info[1] + (0x20 if wide else 0x10),
                                             C.sizeof(C.c_void_p)))
    if not params:
        raise HostError(CONFLICT)
    parent_pid = int(info[5] or 0)
    return params, wide, parent_pid


def process_image_path(handle):
    size = W.DWORD(2048)
    buffer = C.create_unicode_buffer(size.value)
    if not query_image_name(handle, 0, buffer, C.byref(size)):
        raise HostError(CONFLICT)
    return buffer.value


def process_directory(handle):
    params, wide, _ = process_peb_params(handle)
    return Path(read_peb_unicode_string(handle, params, 0x38 if wide else 0x24, wide))


def process_info(handle):
    """Inspect executable path, command line, and parent PID directly via Win32 APIs."""
    params, wide, parent_pid = process_peb_params(handle)
    executable = process_image_path(handle)
    cmdline = read_peb_unicode_string(handle, params, 0x70 if wide else 0x40, wide)
    return executable, cmdline, parent_pid


def command_line(value):
    if not isinstance(value, str) or not value:
        raise HostError(CONFLICT)
    count = C.c_int()
    args = argv_windows(value, C.byref(count))
    if not args:
        raise HostError(CONFLICT)
    try:
        return args[:count.value]
    finally:
        local_free(C.cast(args, W.HANDLE))


def run_cli(args, timeout=8):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW, check=False)


def same_path(a, b):
    return Path(a) == Path(b)


def directory_path(value):
    # Accept local drive paths only. Colons in components can address NTFS streams.
    if (not isinstance(value, str) or len(value) > 1024
            or not re.match(r"\A[A-Za-z]:[\\/]", value)
            or any(ord(c) < 32 or c in '<>:"|?*' for c in value[2:])):
        raise HostError("Use an absolute local Windows directory path.")
    return Path(value)


def hostname(value):
    if isinstance(value, str) and len(value) <= 253 and HOSTNAME.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class Server:
    root: Path
    write: bool
    public_host: str | None
    state: Path


def server_arguments(args, handle):
    args = iter(args[1:])
    script = next(args, "")
    while script in {"-B", "-E", "-s", "-u"}:
        script = next(args, "")
    if not script or script.startswith("-"):
        raise HostError(CONFLICT)
    path = Path(script)
    if not path.is_absolute():
        path = process_directory(handle) / path
    if not same_path(path.resolve(strict=True), SERVER):
        raise HostError(CONFLICT)

    options = {}
    for arg in args:
        name, separator, value = arg.partition("=")
        if name == "--ignore":
            _ = value if separator else next(args, "")
            continue
        if name in options or name not in {"--root", "--port", "--public-host", "--state-dir", "--write"}:
            raise HostError(CONFLICT)
        if name == "--write":
            if separator:
                raise HostError(CONFLICT)
            options[name] = True
        else:
            options[name] = value if separator else next(args, "")
    if options.get("--port") != str(PORT) or "--root" not in options:
        raise HostError(CONFLICT)
    public = options.get("--public-host", "").lower()
    if "--public-host" in options and not hostname(public):
        raise HostError(CONFLICT)
    state = options.get("--state-dir", str(Path(os.environ["LOCALAPPDATA"]) / "GeminiTailscaleMCP"))
    return Server(directory_path(options["--root"]), "--write" in options, hostname(public),
                  directory_path(state))


def verify_server(pid, handle):
    try:
        executable, cmdline, parent_pid = process_info(handle)
        args = command_line(cmdline)
        if not same_path(executable, args[0]):
            raise HostError(CONFLICT)
        if same_path(executable, PYTHON):
            return server_arguments(args, handle)

        # Windows venv launchers run their configured base Python as a child.
        cfg = (PYTHON.parents[1] / "pyvenv.cfg").read_text(encoding="utf-8")
        base = next(line.partition("=")[2].strip() for line in cfg.splitlines()
                    if line.partition("=")[0].strip().lower() == "executable")
        if not same_path(executable, base) or not parent_pid:
            raise HostError(CONFLICT)
        with process_handle(parent_pid) as parent_handle:
            parent_exe, parent_cmdline, _ = process_info(parent_handle)
            if not same_path(parent_exe, PYTHON):
                raise HostError(CONFLICT)
            parent_args = command_line(parent_cmdline)
            if not same_path(parent_args[0], PYTHON) or parent_args[1:] != args[1:]:
                raise HostError(CONFLICT)
            server = server_arguments(args, handle)
            if server_arguments(parent_args, parent_handle) != server or wait(parent_handle, 0) != 258:
                raise HostError(CONFLICT)
            return server
    except (HostError, OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
        raise HostError(CONFLICT) from None


@contextmanager
def running_server(stopping=False):
    found = listeners()
    if not found:
        yield None, None
        return
    if len(found) != 1:
        raise HostError(CONFLICT)
    address, pid = next(iter(found))
    if address != "127.0.0.1":
        raise HostError(CONFLICT)
    with process_handle(pid, stopping) as handle:
        server = verify_server(pid, handle)
        if listeners() != found or wait(handle, 0) != 258:
            raise HostError("The MCP listener changed during inspection. Try again shortly.")
        yield server, handle


def tailscale_path():
    for variable in ("ProgramW6432", "ProgramFiles"):
        if os.environ.get(variable):
            exe = Path(os.environ[variable]) / "Tailscale" / "tailscale.exe"
            if exe.is_file():
                return exe
    # Ignore the current directory when searching PATH.
    for part in os.get_exec_path():
        directory = Path(part.strip('"'))
        if directory.is_absolute():
            exe = directory / "tailscale.exe"
            if exe.is_file():
                return exe
    return None


def ts_json(exe, *args):
    result = run_cli([exe, *args, "--json"])
    if result.returncode:
        raise HostError("Tailscale status is unavailable. Check that Tailscale is running and signed in.")
    try:
        data = json.loads(result.stdout.decode("utf-8-sig"))
        if isinstance(data, dict):
            return data
        if data is None and args in {("serve", "status"), ("funnel", "status")}:
            return {}
    except ValueError:
        pass
    raise HostError("Tailscale returned an unrecognized status response.")


def ts_hostname(exe):
    data = ts_json(exe, "status")
    peer = data.get("Self")
    dns = peer.get("DNSName") if isinstance(peer, dict) else None
    if data.get("BackendState") == "Running" and isinstance(dns, str):
        return hostname(dns.rstrip(".").lower())
    return None


def port443_state(config, authority):
    """Inspect only port 443 '/' handler so unrelated Serve/Funnel ports can coexist."""
    foreground = config.get("Foreground")
    if isinstance(foreground, dict):
        for session in foreground.values():
            if not isinstance(session, dict):
                continue
            fg_tcp = session.get("TCP") or {}
            fg_web = session.get("Web") or {}
            if "443" in fg_tcp or (authority and authority in fg_web):
                return "conflict"

    tcp = config.get("TCP") or {}
    web = config.get("Web") or {}
    allow_funnel = config.get("AllowFunnel") or {}

    tcp443 = tcp.get("443")
    if tcp443 is not None and tcp443 != {"HTTPS": True}:
        return "conflict"

    if not authority:
        return "off" if tcp443 is None else "conflict"

    host_cfg = web.get(authority) or {}
    handlers = host_cfg.get("Handlers") or {}
    root_handler = handlers.get("/")

    if root_handler is None:
        return "off"
    if root_handler == {"Proxy": PROXY} and tcp443 == {"HTTPS": True} and allow_funnel.get(authority) is True:
        return "on"
    return "conflict"


def funnel_config(exe, name):
    # Check both Serve and Funnel for port 443 '/' without blocking unrelated ports.
    serve = ts_json(exe, "serve", "status")
    funnel = ts_json(exe, "funnel", "status")
    authority = f"{name}:443" if name else None
    states = (port443_state(serve, authority), port443_state(funnel, authority))
    if states == ("off", "off"):
        return False
    if name and states == ("on", "on"):
        return True
    raise HostError(FUNNEL_CONFLICT)


def start_server(request, exe):
    if "root" not in request:
        raise HostError("Choose an existing shared directory before starting the service.")
    root = directory_path(request["root"])
    writable = request.get("write", False)
    if not root.is_dir():
        raise HostError("The requested shared directory does not exist or is inaccessible.")
    public = ts_hostname(exe) if exe else None
    if exe:
        funnel_config(exe, public)
    args = [PYTHON, "-E", "-s", "-B", SERVER, "--root", root, "--port", str(PORT)]
    if public:
        args.extend(["--public-host", public])
    if writable:
        args.append("--write")
    if listeners():
        raise HostError(CONFLICT)

    # Use CREATE_NO_WINDOW + SW_HIDE so neither the venv launcher nor base python.exe pops up a console.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    job = W.BOOL()
    if not in_job(current_process(), None, C.byref(job)):
        raise C.WinError(C.get_last_error())
    if job.value:
        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    child = subprocess.Popen(args, cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=flags, startupinfo=startup)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if listeners():
            with running_server() as (server, _):
                if server and server.root == root and server.write == writable and server.public_host == public:
                    return server
            raise HostError("The MCP listener changed during startup. Check status.")
        if child.poll() is not None:
            raise HostError("MCP failed to start. Check the shared folder, Python environment and endpoint state.")
        time.sleep(0.1)
    raise HostError("MCP did not begin listening in time. Check status before retrying.")


def read_endpoint_key(server):
    # Use the server's reparse-safe file helpers without its create-if-missing key path.
    sys.path.insert(0, str(PROJECT))
    from windows_files import FileError, absolute_directory, opened_at, read_chunk, require_file

    try:
        with absolute_directory(server.state) as directory:
            with opened_at(directory.handle, "endpoint.key") as (handle, info):
                require_file(info)
                key = read_chunk(handle, 65)
        if not re.fullmatch(rb"[0-9a-f]{64}", key):
            raise HostError("The existing MCP endpoint key is invalid.")
        return key
    except (OSError, FileError):
        raise HostError("The existing MCP endpoint key could not be read.") from None


def request_graceful_shutdown(server):
    try:
        key = read_endpoint_key(server)
    except HostError:
        return False
    message = f"POST {SHUTDOWN_ROUTE}".encode("ascii")
    sig = hmac.digest(key, message, "sha256").hex()
    connection = HTTPConnection("127.0.0.1", PORT, timeout=3)
    try:
        connection.request("POST", SHUTDOWN_ROUTE, headers={
            "Host": f"127.0.0.1:{PORT}",
            "X-Shutdown-Proof": sig,
        })
        response = connection.getresponse()
        body = response.read(4096)
        reply_sig = response.getheader("X-Shutdown-Proof", "").encode("ascii", errors="replace")
        expected = hmac.digest(key, message + b"\n" + body, "sha256").hex().encode("ascii")
        return response.status == 200 and hmac.compare_digest(reply_sig, expected)
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def clipboard_server_url(server):
    key = read_endpoint_key(server)
    origin = f"https://{server.public_host}" if server.public_host else PROXY
    set_clipboard(origin + "/mcp/" + key.decode("ascii"))


def set_clipboard(text):
    create_window = api(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
                        W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU,
                        W.HINSTANCE, C.c_void_p)
    destroy_window = api(user, "DestroyWindow", W.BOOL, W.HWND)
    open_clipboard = api(user, "OpenClipboard", W.BOOL, W.HWND)
    close_clipboard = api(user, "CloseClipboard", W.BOOL)
    empty_clipboard = api(user, "EmptyClipboard", W.BOOL)
    set_data = api(user, "SetClipboardData", W.HANDLE, W.UINT, W.HANDLE)
    alloc = api(kernel, "GlobalAlloc", W.HANDLE, W.UINT, C.c_size_t)
    lock = api(kernel, "GlobalLock", C.c_void_p, W.HANDLE)
    unlock = api(kernel, "GlobalUnlock", W.BOOL, W.HANDLE)
    free = api(kernel, "GlobalFree", W.HANDLE, W.HANDLE)
    data = (text + "\0").encode("utf-16-le")
    memory = alloc(2, len(data))  # GMEM_MOVEABLE
    window = None
    try:
        pointer = lock(memory) if memory else None
        if not pointer:
            raise HostError("Could not prepare data for the Windows clipboard.")
        try:
            C.memmove(pointer, data, len(data))
        finally:
            unlock(memory)
        # A window is required as the clipboard owner when setting data.
        window = create_window(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
        if not window:
            raise HostError("Could not access the Windows clipboard in this session.")
        for _ in range(10):
            if open_clipboard(window):
                break
            time.sleep(0.05)
        else:
            raise HostError("The Windows clipboard is busy. Try again shortly.")
        try:
            if not empty_clipboard() or not set_data(13, memory):  # CF_UNICODETEXT
                raise HostError("Could not write to the Windows clipboard.")
            memory = None  # Windows owns the allocation after SetClipboardData succeeds.
        finally:
            close_clipboard()
    finally:
        if window:
            destroy_window(window)
        if memory:
            free(memory)


def change_funnel(exe, server, handle, enabled):
    if not exe:
        raise HostError("The Tailscale CLI could not be found.")
    name = ts_hostname(exe)
    if not name:
        raise HostError("Sign in to Tailscale and enable MagicDNS before managing Funnel.")
    if enabled and (not server or server.public_host != name):
        raise HostError("Start the MCP with this device's Tailscale hostname before enabling Funnel.")
    current = funnel_config(exe, name)
    if current == enabled:
        return current
    if enabled and (wait(handle, 0) != 258 or listeners() != {("127.0.0.1", process_id(handle))}):
        raise HostError("The MCP listener changed during Funnel setup. Check status before retrying.")
    args = ["funnel", "--bg", "--https=443", PROXY if enabled else "off"]
    try:
        run_cli([exe, *args], timeout=15)
    except subprocess.TimeoutExpired:
        # The daemon can apply a change even if the CLI stalls or disconnects.
        pass
    if funnel_config(exe, name) == enabled:
        return enabled
    command = f"tailscale {' '.join(args)}"
    raise HostError(f"Tailscale did not apply the change. Run {command} in PowerShell to complete any authorization or elevation prompt, then check status.")


def state_response(server, **details):
    response = {"ok": True, "running": server is not None, **details}
    if server:
        response.update(root=str(server.root), write=server.write)
    return response


def approval_response(server, request):
    if not server or not server.write:
        raise HostError("Approvals require a running write-enabled MCP server.")
    sys.path.insert(0, str(PROJECT))
    from approve_command import approval_key, local_request
    from windows_files import FileError

    action = request["action"]
    try:
        key = approval_key(server.state)
        result = local_request(PORT, key, request.get("request_id", "list"), APPROVAL_METHODS[action])
    except FileError as error:
        raise HostError(str(error)) from None
    if action == "approval_list":
        return {"ok": True, "requests": result["requests"]}
    # Command output stays available only through command_status and the local CLI.
    response = {"ok": True, "status": result["status"]}
    for field in ("exit_code", "error", "trash_id", "original_path", "path"):
        if field in result:
            response[field] = result[field]
    return response


def dispatch(request):
    action = request["action"]
    if action in APPROVAL_METHODS:
        with running_server() as (server, _):
            return approval_response(server, request)
    exe = tailscale_path()
    with operation_lock(), running_server(stopping=action == "stop") as (server, handle):
        if action == "status":
            if not exe:
                return state_response(server, message="The Tailscale CLI could not be found.")
            try:
                return state_response(server, funnel=funnel_config(exe, ts_hostname(exe)))
            except HostError as error:
                return state_response(server, message=str(error))
        if action == "start":
            if not server:
                return state_response(start_server(request, exe), message="MCP started.")
            if (("root" in request and directory_path(request["root"]) != server.root)
                    or ("write" in request and request["write"] != server.write)):
                raise HostError("MCP is already running with different settings. Stop it before changing settings.")
            return state_response(server, message="MCP is already running.")
        if action == "stop":
            if handle:
                graceful = server is not None and request_graceful_shutdown(server) and wait(handle, 4000) == 0
                if not graceful and (not terminate(handle, 0) or wait(handle, 5000) != 0):
                    raise HostError("Windows could not stop the MCP process.")
                if listeners():
                    raise HostError("MCP exited, but port 18765 still has a listener. Check status.")
            return state_response(None, message="MCP is stopped.")
        if action == "copy_url":
            if not server:
                raise HostError("Start the MCP before copying its URL.")
            clipboard_server_url(server)
            return state_response(server, message="MCP URL copied to the Windows clipboard.")
        enabled = change_funnel(exe, server, handle, action == "funnel_on")
        return state_response(server, funnel=enabled,
                              message="Funnel is enabled." if enabled else "Funnel is disabled.")


def unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate object key")
    return data


def read_request(stream):
    header = stream.read(4)
    if not header:
        return None
    if len(header) != 4:
        raise HostError("Incomplete native message header.")
    size, = struct.unpack("<I", header)
    if not 1 <= size <= MAX_FRAME:
        raise HostError("Invalid native message size.")
    payload = stream.read(size)
    if len(payload) != size:
        raise HostError("Incomplete native message body.")
    try:
        request = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise HostError("Invalid native message JSON.") from None
    if not isinstance(request, dict) or not isinstance(request.get("action"), str):
        raise HostError("A native message must include a supported action.")
    action = request["action"]
    if action not in ACTIONS:
        raise HostError("Unsupported native message action.")
    allowed = {"action", "root", "write"} if action == "start" else {"action"}
    if action in {"approval_accept", "approval_reject"}:
        allowed.add("request_id")
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
            raise HostError("Invalid approval request ID.")
    if request.keys() - allowed:
        raise HostError("Unexpected fields for this native message action.")
    if "root" in request:
        directory_path(request["root"])
    if "write" in request and type(request["write"]) is not bool:
        raise HostError("The write field must be a boolean.")
    return request


def main():
    # sendNativeMessage starts a new host for each request.
    try:
        request = read_request(sys.stdin.buffer)
        if request is None:
            return
        response = dispatch(request)
    except HostError as error:
        response = {"ok": False, "message": str(error)}
    except subprocess.TimeoutExpired:
        response = {"ok": False, "message": "A Windows or Tailscale operation timed out. Check status before retrying."}
    except Exception:
        # Never return child output, tracebacks, arguments or endpoint credentials.
        response = {"ok": False, "message": "The native host could not complete the operation. Check the local MCP and Tailscale setup."}
    payload = json.dumps(response, ensure_ascii=True).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(payload)) + payload)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
