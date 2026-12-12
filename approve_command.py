"""Review and approve one exact MCP command or file operation from a local Windows terminal."""

import argparse
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import sys

from command_runner import APPROVAL_ROUTE, COMMAND_TIMEOUT, OWNER_KEY_NAME, REQUEST_ID, proof
from windows_files import FileError, absolute_directory, opened_at, read_chunk, require_file


def approval_key(state):
    with absolute_directory(state) as directory:
        with opened_at(directory.handle, OWNER_KEY_NAME) as (handle, info):
            require_file(info)
            key = read_chunk(handle, 65)
    if len(key) != 64 or any(byte not in b"0123456789abcdef" for byte in key):
        raise FileError("Invalid local command approval key.")
    return key


def local_request(port, key, request_id, method):
    path = APPROVAL_ROUTE + request_id
    message = f"{method} {path}".encode("ascii")
    connection = HTTPConnection("127.0.0.1", port, timeout=COMMAND_TIMEOUT + 12 if method == "POST" else 5)
    try:
        connection.request(method, path, headers={"Host": f"127.0.0.1:{port}",
                                                   "X-Command-Proof": proof(key, message)})
        response = connection.getresponse()
        body = response.read(1024 * 1024 + 1)
        signature = response.getheader("X-Command-Proof", "").encode("ascii", errors="replace")
        if len(body) > 1024 * 1024 or not hmac.compare_digest(
                signature, proof(key, message + b"\n" + body).encode("ascii")):
            raise FileError("Could not authenticate the local server response. Check the port and state directory.")
        result = json.loads(body)
        if response.status != 200:
            raise FileError(result["error"])
        return result
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request_id", help="The ID returned by run_command, trash_file or restore_file")
    parser.add_argument("--port", type=int, default=18765,
                        help="Server loopback port (default 18765, used by the native host)")
    parser.add_argument("--state-dir", type=Path, help="Same private state directory as the server")
    args = parser.parse_args()
    if not REQUEST_ID.fullmatch(args.request_id) or not 1 <= args.port <= 65535:
        parser.error("Enter the 32-character request ID and a valid port.")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Approval requires an interactive local Windows terminal.")

    try:
        state = args.state_dir or Path(os.environ["LOCALAPPDATA"]) / "GeminiTailscaleMCP"
        key = approval_key(state)
        preview = local_request(args.port, key, args.request_id, "GET")
        print(f"Approval request {args.request_id}")
        print(json.dumps(preview, indent=2, ensure_ascii=True))
        if input("Type APPROVE to perform this exact operation as the server's Windows user: ") != "APPROVE":
            print("Approval declined. The request will expire.")
            return 1
        result = local_request(args.port, key, args.request_id, "POST")
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 0 if result["status"] == "completed" and result.get("exit_code", 0) == 0 else 1
    except FileError as error:
        parser.exit(1, f"Approval error. {error}\n")
    except (OSError, HTTPException, KeyError, EOFError, ValueError):
        parser.exit(1, "Approval error. Check the local server, port, state directory, or request status.\n")
    except KeyboardInterrupt:
        parser.exit(1, "Approval interrupted. Check command_status if approval was already sent.\n")


if __name__ == "__main__":
    raise SystemExit(main())
