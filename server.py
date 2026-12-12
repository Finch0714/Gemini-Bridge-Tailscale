"""Loopback Streamable HTTP MCP endpoint for Gemini and Tailscale."""

import argparse
from contextlib import ExitStack, contextmanager
from functools import wraps
import hmac
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, PlainTextResponse
import uvicorn

from command_runner import APPROVAL_ROUTE, OWNER_KEY_NAME, REQUEST_ID, CommandQueue, proof

from windows_files import (
    FileError, SharedFiles, opened_at, private_state, read_chunk, require_file, stage_bytes,
)


SECRET_NAME = "endpoint.key"
SHUTDOWN_ROUTE = "/local/shutdown"
KEY_FORMAT = re.compile(rb"[0-9a-f]{64}")
HOST_FORMAT = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net", re.ASCII)
BODY_LIMIT = 2 * 1024 * 1024
Limit = Annotated[int, Field(ge=1, le=100)]


@contextmanager
def endpoint_key(directory, name=SECRET_NAME):
    with ExitStack() as stack:
        try:
            handle, info = stack.enter_context(opened_at(directory, name))
        except FileNotFoundError:
            try:
                stage_bytes(directory, name, False, [secrets.token_hex(32).encode("ascii")])
            except FileExistsError:
                # A concurrent launch installed its key first.
                pass
            handle, info = stack.enter_context(opened_at(directory, name))
        require_file(info)
        key = read_chunk(handle, 65)
        if not KEY_FORMAT.fullmatch(key):
            raise FileError(f"Invalid {name}. Stop the server before removing that file to rotate it.")
        yield key


class SecretEndpoint:
    def __init__(self, app, key, host, port, commands=None, owner_key=None, shutdown_cb=None):
        self.app = app
        self.key = key
        self.path = b"/mcp/" + key
        local = f"127.0.0.1:{port}"
        self.local = local.encode()
        self.commands = commands
        self.owner_key = owner_key
        self.shutdown_cb = shutdown_cb
        self.hosts = {self.local}
        self.origins = {b"https://gemini.google.com", f"http://{local}".encode()}
        if host:
            self.hosts.update({host.encode(), f"{host}:443".encode()})
            self.origins.add(f"https://{host}".encode())

    @staticmethod
    async def reply(scope, receive, send, status, text):
        response = PlainTextResponse(text, status_code=status, headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)

    async def local_shutdown(self, scope, receive, send, path):
        method = scope["method"]
        headers = scope["headers"]
        hosts = [value for name, value in headers if name == b"host"]
        signatures = [value for name, value in headers if name == b"x-shutdown-proof"]
        message = method.encode() + b" " + path
        if (self.shutdown_cb is None or method != "POST"
                or hosts != [self.local] or scope["query_string"]
                or any(name == b"origin" for name, _ in headers)
                or len(signatures) != 1
                or not hmac.compare_digest(signatures[0], proof(self.key, message).encode())):
            await self.reply(scope, receive, send, 404, "Not found.")
            return
        self.shutdown_cb()
        response = JSONResponse({"ok": True, "status": "stopping"})
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Shutdown-Proof"] = proof(self.key, message + b"\n" + response.body)
        await response(scope, receive, send)

    async def local_approval(self, scope, receive, send, path):
        method = scope["method"]
        request_id = path.removeprefix(APPROVAL_ROUTE.encode()).decode("ascii", errors="replace")
        headers = scope["headers"]
        hosts = [value for name, value in headers if name == b"host"]
        signatures = [value for name, value in headers if name == b"x-command-proof"]
        message = method.encode() + b" " + path
        listing = method == "GET" and request_id == "list"
        if (self.owner_key is None or method not in {"GET", "POST", "DELETE"}
                or not (listing or REQUEST_ID.fullmatch(request_id))
                or hosts != [self.local] or scope["query_string"]
                or any(name == b"origin" for name, _ in headers)
                or len(signatures) != 1 or not hmac.compare_digest(signatures[0], proof(self.owner_key, message).encode())):
            await self.reply(scope, receive, send, 404, "Not found.")
            return

        try:
            if listing:
                result = await run_in_threadpool(self.commands.list_pending)
            else:
                action = {"GET": self.commands.review, "POST": self.commands.approve, "DELETE": self.commands.reject}
                result = await run_in_threadpool(action[method], request_id)
            response = JSONResponse(result)
        except FileError as error:
            response = JSONResponse({"error": str(error)}, status_code=400)
        except OSError:
            response = JSONResponse({"error": "Windows could not open the requested program."}, status_code=400)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Command-Proof"] = proof(self.owner_key, message + b"\n" + response.body)
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("raw_path", b"")
        if path == SHUTDOWN_ROUTE.encode():
            await self.local_shutdown(scope, receive, send, path)
            return
        if path.startswith(APPROVAL_ROUTE.encode()):
            await self.local_approval(scope, receive, send, path)
            return
        if not hmac.compare_digest(path, self.path) or scope["query_string"]:
            await self.reply(scope, receive, send, 404, "Not found.")
            return
        hosts = [value.lower() for name, value in scope["headers"] if name == b"host"]
        origins = [value for name, value in scope["headers"] if name == b"origin"]
        if len(hosts) != 1 or hosts[0] not in self.hosts:
            await self.reply(scope, receive, send, 421, "Invalid Host.")
            return
        if origins and (len(origins) != 1 or origins[0] not in self.origins):
            await self.reply(scope, receive, send, 403, "Invalid Origin.")
            return

        # Keep the transport application on a fixed path with no credential in its scope.
        clean_scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        if scope["method"] == "POST":
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > BODY_LIMIT:
                    await self.reply(clean_scope, receive, send, 413, "Request body too large.")
                    return
                if not message.get("more_body", False):
                    break
            original_receive = receive

            async def replay():
                nonlocal body
                if body is None:
                    return await original_receive()
                message = {"type": "http.request", "body": bytes(body), "more_body": False}
                body = None
                return message

            receive = replay

        async def no_store(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message["headers"], (b"cache-control", b"no-store")]}
            await send(message)

        await self.app(clean_scope, receive, no_store)


def build_app(files, key, host, port, owner_key=None, state=None, shutdown_cb=None):
    mcp = FastMCP(
        "Gemini Tailscale Files",
        instructions="Paths are relative to the Windows share. Use '.' to list or search its root.",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        # The outer ASGI endpoint validates the exact proxy and loopback authorities.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=[f"127.0.0.1:{port}", *([host, f"{host}:443"] if host else [])],
            allowed_origins=["https://gemini.google.com", f"http://127.0.0.1:{port}",
                             *([f"https://{host}"] if host else [])]),
    )
    file_lock = threading.Lock()

    def file_tool(*, read_only, open_world=False):
        def register(function):
            @wraps(function)
            def run(*args, **kwargs):
                with file_lock:
                    try:
                        return function(*args, **kwargs)
                    except FileError:
                        raise
                    except FileNotFoundError:
                        raise FileError("Item or parent directory does not exist.") from None
                    except FileExistsError:
                        raise FileError("Destination already exists.") from None
                    except PermissionError:
                        raise FileError("Access denied or item is in use.") from None
                    except OSError:
                        raise FileError("Windows could not complete the file operation.") from None

            mcp.add_tool(run, annotations=ToolAnnotations(
                readOnlyHint=read_only, destructiveHint=not read_only, openWorldHint=open_world,
            ))
            return run
        return register

    @file_tool(read_only=True)
    def list_directory(path: str = ".", limit: Limit = 100) -> dict[str, Any]:
        """List immediate files and directories, with sizes for files."""
        return files.list(path, limit)

    @file_tool(read_only=True)
    def read_text(path: str) -> dict[str, Any]:
        """Read one UTF-8 text file of at most 256 KiB."""
        return {"text": files.read(path)}

    @file_tool(read_only=True)
    def search_text(query: str, path: str = ".", limit: Limit = 50) -> dict[str, Any]:
        """Search UTF-8 files recursively for a case-sensitive literal on one line."""
        return files.search(path, query, limit)

    @file_tool(read_only=True)
    def stat_path(path: str = ".") -> dict[str, Any]:
        """Report whether a shared path is a file or directory, and the size of a file."""
        return files.stat(path)

    commands = CommandQueue(files, state, file_lock) if files.writable and owner_key is not None else None
    if commands is not None:
        @file_tool(read_only=False)
        def trash_file(path: str) -> dict[str, Any]:
            """Request local approval to recycle a file. Poll command_status with request_id for trash_id."""
            return commands.submit_trash(path)

        @file_tool(read_only=False)
        def restore_file(trash_id: str, destination: str) -> dict[str, Any]:
            """Request local approval to restore without overwriting. Poll command_status with request_id."""
            return commands.submit_restore(trash_id, destination)

    if files.writable:
        @file_tool(read_only=False)
        def write_text(path: str, text: str, overwrite: bool = False) -> dict[str, Any]:
            """Create a UTF-8 text file, or explicitly overwrite it. Its parent must exist."""
            files.write(path, text, overwrite)
            return {"path": path}

        @file_tool(read_only=False)
        def edit_text(path: str, old_text: str, new_text: str) -> dict[str, Any]:
            """Atomically replace one exact, unique occurrence of old_text in a UTF-8 file."""
            files.edit(path, old_text, new_text)
            return {"path": path}

        @file_tool(read_only=False)
        def make_directory(path: str) -> dict[str, Any]:
            """Create one directory under an existing parent."""
            files.mkdir(path)
            return {"path": path}

        @file_tool(read_only=False)
        def copy_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
            """Copy a file's unnamed data stream, including binary files up to 128 MiB."""
            files.transfer(source, destination, overwrite, move=False)
            return {"path": destination}

        @file_tool(read_only=False)
        def move_file(source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
            """Move or rename a regular file in the share. Destination parent must exist."""
            files.transfer(source, destination, overwrite, move=True)
            return {"path": destination}

    if commands is not None:
        @file_tool(read_only=False, open_world=True)
        def run_command(argv: list[str], cwd: str = ".") -> dict[str, Any]:
            """Submit a development command for local Windows approval.

            Give the request_id to the owner for approve_command.py when approval is pending.
            Exact rules configured by the owner can start execution automatically. Use command_status for results.
            The executable must be a Windows .exe, with arguments as separate strings and cwd relative to the share.
            """
            return commands.submit(argv, cwd)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        def command_status(request_id: str) -> dict[str, Any]:
            """Read approval status, command output, trash_id and original_path, or restored path."""
            if not REQUEST_ID.fullmatch(request_id):
                raise FileError("Invalid command request ID.")
            return commands.status(request_id)

    return SecretEndpoint(mcp.streamable_http_app(), key, host, port, commands,
                          owner_key if commands is not None else None, shutdown_cb=shutdown_cb)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="Absolute path to an existing shared NTFS directory")
    parser.add_argument("--write", action="store_true", help="Enable mutating file tools")
    parser.add_argument("--port", type=int, default=8765, help="Loopback port (default 8765)")
    parser.add_argument("--public-host", type=str.lower, help="Tailscale HTTPS hostname, without scheme or port")
    parser.add_argument("--state-dir", type=Path, help="Private state directory, default %%LOCALAPPDATA%%\\GeminiTailscaleMCP")
    parser.add_argument("--ignore", action="append", default=[], help="Ignore pattern (repeatable, same syntax as .mcpignore)")
    parser.add_argument("--copy-url", action="store_true", help="Copy the connection URL to the Windows clipboard and exit")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.public_host and (len(args.public_host) > 253 or not HOST_FORMAT.fullmatch(args.public_host)):
        parser.error("--public-host must be a Tailscale hostname ending in .ts.net")

    # Disable third-party diagnostics as well as access logging. Some include request data.
    logging.disable(logging.CRITICAL)
    try:
        state = args.state_dir or Path(os.environ["LOCALAPPDATA"]) / "GeminiTailscaleMCP"
        files = SharedFiles(args.root, args.write, ignore_patterns=args.ignore)
        with ExitStack() as stack:
            directory = stack.enter_context(private_state(state, files, create=True))
            key = stack.enter_context(endpoint_key(directory))
            if args.copy_url:
                origin = f"https://{args.public_host}" if args.public_host else f"http://127.0.0.1:{args.port}"
                clip = Path(os.environ["SystemRoot"]) / "System32" / "clip.exe"
                subprocess.run([str(clip)], input=origin.encode("ascii") + b"/mcp/" + key, check=True)
                print("Connection URL copied to the Windows clipboard.")
                return 0

            owner_key = stack.enter_context(endpoint_key(directory, OWNER_KEY_NAME)) if args.write else None
            server_ref = {}

            def request_shutdown():
                server_instance = server_ref.get("server")
                if server_instance is not None:
                    server_instance.should_exit = True

            app = build_app(files, key, args.public_host, args.port, owner_key, directory,
                            shutdown_cb=request_shutdown)
            mode = "write enabled" if args.write else "read-only"
            print(f"MCP listening on loopback port {args.port} ({mode}).", flush=True)
            config = uvicorn.Config(app, host="127.0.0.1", port=args.port, access_log=False,
                                    log_config=None, proxy_headers=False, ws="none", limit_concurrency=32)
            server = uvicorn.Server(config)
            server_ref["server"] = server
            server.run()
    except FileError as error:
        parser.exit(1, f"Startup error. {error}\n")
    except (OSError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "Startup error. Check the local root, state directory, or clipboard access.\n")
    except SystemExit:
        parser.exit(1, "MCP failed to start. Check whether the loopback port is in use.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
