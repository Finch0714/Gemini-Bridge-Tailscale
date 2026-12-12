"""Manage exact command auto-approval rules from the local Windows terminal."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes as ct
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys

from windows_files import (
    FileError, READ, WRITE, SharedFiles, absolute_directory, bind,
    canonical, checked, kernel, opened_at, private_state, read_text, relative_parts,
    require_file, stage_bytes, text_bytes, wt,
)

RULES_NAME = "command-rules.json"
LOCK_NAME = "command-rules.lock"
get_system_directory = bind(kernel, "GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)


@dataclass(frozen=True)
class Rule:
    root: str
    root_id: tuple[int, ...]
    cwd: str
    cwd_id: tuple[int, ...]
    argv: tuple[str, ...]
    executable_id: tuple[int, ...]

    @classmethod
    def from_json(cls, record):
        if not isinstance(record, dict) or set(record) != set(cls.__dataclass_fields__):
            raise FileError("Invalid command rule fields.")
        if not isinstance(record["root"], str) or not Path(record["root"]).is_absolute():
            raise FileError("Invalid rule share root.")
        if not isinstance(record["cwd"], str):
            raise FileError("Invalid rule working directory.")
        relative_parts(record["cwd"], directory=True)
        validate_argv(record["argv"])
        record["argv"] = tuple(record["argv"])
        for name in ("root_id", "cwd_id", "executable_id"):
            identity = record[name]
            if (not isinstance(identity, list) or len(identity) != 3
                    or any(type(value) is not int or not 0 <= value <= 0xffffffff for value in identity)):
                raise FileError("Invalid rule file identity.")
            record[name] = tuple(identity)
        return cls(**record)


def windows_system_path():
    buffer = ct.create_unicode_buffer(32768)
    if checked(get_system_directory(buffer, len(buffer))) >= len(buffer):
        raise FileError("Could not identify the Windows system directory.")
    return Path(buffer.value)


def validate_argv(argv):
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise FileError("Rules require an exact argv array of strings.")
    path = Path(argv[0])
    if path.parent != windows_system_path() or str(path) != argv[0]:
        raise FileError("Rules require the executable in the Windows system directory.")
    name = path.name.lower()
    args = tuple(argv[1:])
    if ((name == "hostname.exe" and not args)
            or (name == "whoami.exe" and args in {(), ("/user",), ("/groups",), ("/priv",)})):
        return
    raise FileError("Only the supported hostname.exe and whoami.exe invocations can be auto-approved.")


@contextmanager
def system_executable(files, argv):
    validate_argv(argv)
    path = Path(argv[0])
    with absolute_directory(path.parent) as system:
        if path.parent != system.path:
            raise FileError("Rules require the executable in the Windows system directory.")
        if files.ancestry[-1] in system.ancestry or system.ancestry[-2] in files.ancestry:
            raise FileError("Automatic commands require a share disjoint from the Windows directory.")
        # Windows services these executables through NTFS hard links to WinSxS.
        # The exception is restricted to these verified paths under protected System32.
        with opened_at(system.handle, path.name, system_file=True) as (handle, info):
            require_file(info)
            if canonical(handle) != path:
                raise FileError("The system executable has an unexpected path.")
            yield system.path, info.identity


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise FileError("Duplicate fields in command rules.")
    return fields


def load_rules(state):
    try:
        with opened_at(state, RULES_NAME) as (handle, info):
            require_file(info)
            data = json.loads(read_text(handle, info), object_pairs_hook=unique_fields)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as error:
        raise FileError("Invalid command rules file.") from error
    if (not isinstance(data, dict) or set(data) != {"version", "enabled", "rules"}
            or type(data["version"]) is not int or data["version"] != 1
            or type(data["enabled"]) is not bool or not isinstance(data["rules"], list)):
        raise FileError("Invalid command rules file.")
    rules = [Rule.from_json(record) for record in data["rules"]]
    if len({(rule.root, rule.root_id, rule.cwd, rule.argv) for rule in rules}) != len(rules):
        raise FileError("Duplicate exact command rules.")
    return data["enabled"], rules


def match_rule(state, files, cwd, cwd_id, argv):
    try:
        policy = load_rules(state)
    except (FileError, OSError):
        return None
    if policy is None or not policy[0]:
        return None
    for rule in policy[1]:
        if (rule.root, rule.root_id, rule.cwd, rule.cwd_id, rule.argv) == (
                str(files.root), files.ancestry[-1], cwd, cwd_id, argv):
            return rule
    return None


@contextmanager
def update_lock(state):
    with ExitStack() as stack:
        try:
            _, info = stack.enter_context(opened_at(state, LOCK_NAME, READ | WRITE, create=True))
        except FileExistsError:
            _, info = stack.enter_context(opened_at(state, LOCK_NAME, READ | WRITE))
        require_file(info)
        yield


def manage_rules(state, files, args):
    if args.action == "list":
        enabled, rules = load_rules(state) or (False, [])
        print(json.dumps({"enabled": enabled, "rules": [vars(rule) for rule in rules]}, indent=2))
        return
    with update_lock(state):
        policy = load_rules(state)
        enabled, rules = policy or (False, [])
        if args.action in {"enable", "disable"}:
            enabled = args.action == "enable"
        else:
            argv = tuple(args.argv)
            validate_argv(argv)
            relative_parts(args.cwd, directory=True)
            rules = [rule for rule in rules if (rule.root, rule.root_id, rule.cwd, rule.argv)
                     != (str(files.root), files.ancestry[-1], args.cwd, argv)]
            if args.action == "add":
                with files.command_directory(args.cwd) as (_, cwd_id), system_executable(files, argv) as (_, exe_id):
                    rules.append(Rule(str(files.root), files.ancestry[-1], args.cwd, cwd_id, argv, exe_id))
        record = {"version": 1, "enabled": enabled, "rules": [vars(rule) for rule in rules]}
        data = text_bytes(json.dumps(record, indent=2, ensure_ascii=True) + "\n")
        stage_bytes(state, RULES_NAME, policy is not None, [data])
    print(f"Automatic approval {'enabled' if enabled else 'disabled'}. Saved rules: {len(rules)}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Same shared root as the server")
    parser.add_argument("--state-dir", type=Path, help="Same private state directory as the server")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("enable", "disable", "list", "add", "remove"):
        command = actions.add_parser(action)
        if action in {"add", "remove"}:
            command.add_argument("--cwd", default=".", help="Exact spelling of the relative working directory")
            command.add_argument("argv", nargs=argparse.REMAINDER, help="Put the exact argv after --")
    args = parser.parse_args()
    if args.action in {"add", "remove"} and args.argv[:1] == ["--"]:
        args.argv.pop(0)
    try:
        state = args.state_dir or Path(os.environ["LOCALAPPDATA"]) / "GeminiTailscaleMCP"
        files = SharedFiles(args.root, writable=False)
        with private_state(state, files, create=args.action != "list") as directory:
            manage_rules(directory, files, args)
    except FileError as error:
        parser.exit(1, f"Command rules error. {error}\n")
    except (OSError, KeyError):
        parser.exit(1, "Command rules error. Check the root, private state directory, and concurrent updates.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
