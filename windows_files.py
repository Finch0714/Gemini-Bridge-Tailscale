"""Handle-relative NTFS file operations for one explicitly selected directory."""

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fnmatch
from pathlib import Path
import re
import secrets
import struct


class FileError(ValueError):
    """An error safe to return to a remote caller."""


kernel = ct.WinDLL("kernel32", use_last_error=True)
ntdll = ct.WinDLL("ntdll")
READ = 0x80000000
WRITE = 0x40000000
DELETE = 0x00010000
SYNCHRONIZE = 0x00100000
READ_ATTRIBUTES = 0x80
DIRECTORY = 0x10
REPARSE_POINT = 0x400
SHARE_READ = 1
SHARE_WRITE = 2
OPEN_EXISTING = 3
OPEN_REPARSE_POINT = 0x00200000
BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE = ct.c_void_p(-1).value
FILE_DIRECTORY_FILE = 0x1
FILE_SYNCHRONOUS_IO_NONALERT = 0x20
FILE_OPEN = 1
FILE_CREATE = 2
FILE_RENAME_INFORMATION = 10
FILE_DISPOSITION_INFO = 4
FILE_FULL_DIRECTORY_INFO = 14
FILE_FULL_DIRECTORY_RESTART_INFO = 15
OBJ_CASE_INSENSITIVE = 0x40
OBJ_DONT_REPARSE = 0x1000
TEXT_LIMIT = 256 * 1024
COPY_LIMIT = 128 * 1024 * 1024
SCAN_LIMIT = 2000
SEARCH_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 24
STAGING_PREFIX = ".mcp-stage-"
RECYCLE_NAME = ".mcp-recycle"
IGNORE_NAME = ".mcpignore"
IGNORE_LIMIT = 64 * 1024
TRASH_ID = re.compile(r"[0-9a-f]{32}")
DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class FileInfo(ct.Structure):
    _fields_ = [
        ("attributes", wt.DWORD), ("created", wt.FILETIME),
        ("accessed", wt.FILETIME), ("modified", wt.FILETIME),
        ("volume", wt.DWORD), ("size_high", wt.DWORD), ("size_low", wt.DWORD),
        ("links", wt.DWORD), ("index_high", wt.DWORD), ("index_low", wt.DWORD),
    ]

    @property
    def size(self):
        return (self.size_high << 32) | self.size_low

    @property
    def identity(self):
        return self.volume, self.index_high, self.index_low

    @property
    def directory(self):
        return bool(self.attributes & DIRECTORY)


class UnicodeString(ct.Structure):
    _fields_ = [("length", wt.USHORT), ("maximum_length", wt.USHORT), ("buffer", wt.LPWSTR)]


class ObjectAttributes(ct.Structure):
    _fields_ = [("length", wt.ULONG), ("root", wt.HANDLE),
                ("name", ct.POINTER(UnicodeString)), ("flags", wt.ULONG),
                ("security_descriptor", wt.LPVOID), ("security_qos", wt.LPVOID)]


class RenameInfo(ct.Structure):
    _fields_ = [("replace", ct.c_ubyte), ("root", wt.HANDLE),
                ("length", wt.ULONG), ("filename", wt.WCHAR * 1)]


def bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


create_file = bind(kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                   wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
close_handle = bind(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
file_info = bind(kernel, "GetFileInformationByHandle", wt.BOOL, wt.HANDLE, ct.POINTER(FileInfo))
file_info_ex = bind(kernel, "GetFileInformationByHandleEx", wt.BOOL, wt.HANDLE, ct.c_int,
                    wt.LPVOID, wt.DWORD)
final_path = bind(kernel, "GetFinalPathNameByHandleW", wt.DWORD, wt.HANDLE,
                  wt.LPWSTR, wt.DWORD, wt.DWORD)
set_info = bind(kernel, "SetFileInformationByHandle", wt.BOOL, wt.HANDLE, ct.c_int,
                wt.LPVOID, wt.DWORD)
drive_type = bind(kernel, "GetDriveTypeW", wt.UINT, wt.LPCWSTR)
volume_info = bind(kernel, "GetVolumeInformationW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR,
                   wt.DWORD, wt.LPVOID, wt.LPVOID, wt.LPVOID, wt.LPWSTR, wt.DWORD)
read_file = bind(kernel, "ReadFile", wt.BOOL, wt.HANDLE, wt.LPVOID, wt.DWORD,
                 ct.POINTER(wt.DWORD), wt.LPVOID)
write_file = bind(kernel, "WriteFile", wt.BOOL, wt.HANDLE, wt.LPCVOID, wt.DWORD,
                  ct.POINTER(wt.DWORD), wt.LPVOID)
flush_file = bind(kernel, "FlushFileBuffers", wt.BOOL, wt.HANDLE)
nt_create_file = bind(ntdll, "NtCreateFile", wt.LONG, ct.POINTER(wt.HANDLE), wt.DWORD,
                      ct.POINTER(ObjectAttributes), wt.LPVOID, wt.LPVOID, wt.ULONG,
                      wt.ULONG, wt.ULONG, wt.ULONG, wt.LPVOID, wt.ULONG)
nt_set_info = bind(ntdll, "NtSetInformationFile", wt.LONG, wt.HANDLE, wt.LPVOID,
                   wt.LPVOID, wt.ULONG, ct.c_int)
nt_to_win_error = bind(ntdll, "RtlNtStatusToDosError", wt.ULONG, wt.LONG)


def win_error(error):
    if error in (2, 3):
        raise FileNotFoundError("Item does not exist.")
    if error in (80, 183):
        raise FileExistsError("Destination already exists.")
    if error in (5, 32, 33):
        raise PermissionError("Access denied or item is in use.")
    raise ct.WinError(error)


def checked(result):
    if not result:
        win_error(ct.get_last_error())
    return result


def check_status(status):
    if status < 0:
        win_error(nt_to_win_error(status))


def safe_name(name):
    if (not name or name.endswith((".", " ")) or INVALID_NAME.search(name)
            or DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" "))
            or name.lower().startswith(STAGING_PREFIX) or name.lower() == RECYCLE_NAME):
        raise FileError("Invalid or reserved path component.")
    try:
        length = len(name.encode("utf-16-le")) // 2
    except UnicodeError:
        raise FileError("Invalid path component encoding.") from None
    if length > 255:
        raise FileError("Path component is too long.")


def relative_parts(name, *, directory=False):
    if directory and name == ".":
        return ()
    if not name or len(name) > 1024:
        raise FileError("Expected a path relative to the shared root.")
    parts = tuple(name.replace("\\", "/").split("/"))
    if len(parts) > MAX_DEPTH:
        raise FileError("Path has too many components.")
    for part in parts:
        safe_name(part)
    return parts


def canonical(handle):
    buffer = ct.create_unicode_buffer(2048)
    count = checked(final_path(handle, buffer, len(buffer), 0))
    if count >= len(buffer):
        buffer = ct.create_unicode_buffer(count + 1)
        count = checked(final_path(handle, buffer, len(buffer), 0))
    if count >= len(buffer) or not re.match(r"^\\\\\?\\[A-Za-z]:\\", buffer.value):
        raise FileError("Expected a local drive path.")
    return Path(buffer.value[4:])


def inspect_handle(handle, *, system_file=False):
    info = FileInfo()
    checked(file_info(handle, ct.byref(info)))
    if info.attributes & REPARSE_POINT:
        raise FileError("Reparse points are outside the shared scope.")
    if not system_file and not info.directory and info.links != 1:
        raise FileError("Files with multiple hard links are outside the shared scope.")
    return info


@contextmanager
def opened_at(parent, name, access=READ, *, directory=False, create=False, internal=False, system_file=False):
    if not internal:
        safe_name(name)
    # Resolve one component against the known directory object and inspect reparse
    # metadata before use. No checked ancestor is resolved again by pathname.
    name_bytes = len(name.encode("utf-16-le"))
    native_name = UnicodeString(name_bytes, name_bytes + 2, name)
    attributes = ObjectAttributes(ct.sizeof(ObjectAttributes), parent, ct.pointer(native_name),
                                  OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE)
    options = FILE_SYNCHRONOUS_IO_NONALERT | OPEN_REPARSE_POINT
    if directory:
        options |= FILE_DIRECTORY_FILE
    sharing = SHARE_READ | SHARE_WRITE if directory else SHARE_READ
    handle = wt.HANDLE()
    io_status = (ct.c_size_t * 2)()
    check_status(nt_create_file(ct.byref(handle), access | SYNCHRONIZE, ct.byref(attributes),
                                ct.byref(io_status), None, 0, sharing,
                                FILE_CREATE if create else FILE_OPEN, options, None, 0))
    try:
        info = inspect_handle(handle, system_file=system_file)
        if not internal:
            # Also reject short-name aliases of hidden staging files or reserved names.
            safe_name(canonical(handle).name)
        yield handle, info
    finally:
        close_handle(handle)


@dataclass(frozen=True)
class LocalDirectory:
    handle: int
    path: Path
    ancestry: tuple


@contextmanager
def absolute_directory(path, *, create_leaf=False):
    path = Path(path)
    if not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
        raise FileError("Use an absolute path on a local NTFS drive.")
    fs_name = ct.create_unicode_buffer(32)
    if drive_type(path.anchor) != 3 or not volume_info(
            path.anchor, None, 0, None, None, None, fs_name, len(fs_name)) or fs_name.value != "NTFS":
        raise FileError("Use an absolute path on a local NTFS drive.")
    with ExitStack() as stack:
        handle = create_file(path.anchor, READ, SHARE_READ | SHARE_WRITE, None,
                             OPEN_EXISTING, OPEN_REPARSE_POINT | BACKUP_SEMANTICS, None)
        if handle == INVALID_HANDLE:
            win_error(ct.get_last_error())
        stack.callback(close_handle, handle)
        ancestry = [inspect_handle(handle).identity]
        for index, part in enumerate(path.parts[1:], 2):
            if create_leaf and index == len(path.parts):
                try:
                    with opened_at(handle, part, directory=True, create=True):
                        pass
                except FileExistsError:
                    pass
            handle, info = stack.enter_context(opened_at(handle, part, directory=True))
            ancestry.append(info.identity)
        yield LocalDirectory(handle, canonical(handle), tuple(ancestry))


@contextmanager
def private_state(state, files, *, create=False):
    safe_name(state.name)
    with absolute_directory(state.parent) as parent:
        target = parent.path / state.name
        if (target.is_relative_to(files.root) or files.root.is_relative_to(target)
                or files.ancestry[-1] in parent.ancestry):
            raise FileError("The state directory and shared root must be disjoint.")
        if create:
            try:
                with opened_at(parent.handle, state.name, directory=True, create=True):
                    pass
            except FileExistsError:
                pass
        with opened_at(parent.handle, state.name, directory=True) as (directory, info):
            if info.identity in files.ancestry:
                raise FileError("The state directory and shared root must be disjoint.")
            yield directory


def entries(handle):
    buffer = ct.create_string_buffer(64 * 1024)
    info_class = FILE_FULL_DIRECTORY_RESTART_INFO
    while file_info_ex(handle, info_class, buffer, len(buffer)):
        info_class = FILE_FULL_DIRECTORY_INFO
        offset = 0
        while True:
            next_offset = struct.unpack_from("<I", buffer, offset)[0]
            name_length = struct.unpack_from("<I", buffer, offset + 60)[0]
            name_start = offset + 68
            name = buffer[name_start:name_start + name_length].decode("utf-16-le", errors="surrogatepass")
            if name not in (".", ".."):
                yield name
            if not next_offset:
                break
            offset += next_offset
    if ct.get_last_error() not in (2, 18):
        win_error(ct.get_last_error())


def read_chunk(handle, length):
    buffer = ct.create_string_buffer(length)
    count = wt.DWORD()
    checked(read_file(handle, buffer, length, ct.byref(count), None))
    return buffer[:count.value]


def write_chunk(handle, data):
    if data:
        count = wt.DWORD()
        checked(write_file(handle, data, len(data), ct.byref(count), None))
        if count.value != len(data):
            raise OSError("Incomplete write.")


def rename(handle, parent, name, overwrite):
    encoded = name.encode("utf-16-le")
    offset = RenameInfo.filename.offset
    size = max(ct.sizeof(RenameInfo), offset + len(encoded))
    buffer = ct.create_string_buffer(size)
    info = RenameInfo.from_buffer(buffer)
    info.root = parent
    info.replace = overwrite
    info.length = len(encoded)
    ct.memmove(ct.addressof(buffer) + offset, encoded, len(encoded))
    io_status = (ct.c_size_t * 2)()
    check_status(nt_set_info(handle, ct.byref(io_status), buffer, size, FILE_RENAME_INFORMATION))


def stage_bytes(parent, name, overwrite, chunks, *, check_target=None):
    staging = STAGING_PREFIX + secrets.token_hex(16)
    with opened_at(parent, staging, WRITE | DELETE | READ_ATTRIBUTES, create=True, internal=True) as (handle, _):
        published = False
        try:
            for chunk in chunks:
                write_chunk(handle, chunk)
            checked(flush_file(handle))
            if check_target is not None:
                check_target()
            rename(handle, parent, name, overwrite)
            published = True
        finally:
            if not published:
                delete = ct.c_ubyte(1)
                checked(set_info(handle, FILE_DISPOSITION_INFO, ct.byref(delete), ct.sizeof(delete)))


def require_file(info):
    if info.directory:
        raise FileError("Expected a regular file.")


def text_bytes(text):
    try:
        data = text.encode("utf-8")
    except UnicodeError:
        raise FileError("Text must be valid UTF-8.") from None
    if len(data) > TEXT_LIMIT or b"\0" in data:
        raise FileError("Text must be UTF-8 without NUL bytes and at most 256 KiB.")
    return data


def read_text(handle, info):
    if info.size > TEXT_LIMIT:
        raise FileError("Text file exceeds 256 KiB.")
    data = read_chunk(handle, TEXT_LIMIT + 1)
    if len(data) > TEXT_LIMIT or b"\0" in data:
        raise FileError("Expected a UTF-8 text file of at most 256 KiB.")
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise FileError("Expected UTF-8 text.") from None


def copy_chunks(handle):
    remaining = COPY_LIMIT
    while True:
        chunk = read_chunk(handle, min(1024 * 1024, remaining + 1))
        if not chunk:
            return
        remaining -= len(chunk)
        if remaining < 0:
            raise FileError("File exceeds the 128 MiB copy limit.")
        yield chunk


def parse_ignore_lines(text):
    rules = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        pattern = line.replace("\\", "/")
        dir_only = pattern.endswith("/")
        pattern = pattern.strip("/")
        if not pattern:
            continue
        rules.append((pattern.lower(), dir_only, "/" in pattern))
    return tuple(rules)


def is_ignored_path(parts, is_dir, rules):
    if not rules or not parts:
        return False
    lowered = tuple(part.lower() for part in parts)
    for idx in range(len(lowered)):
        prefix = lowered[:idx + 1]
        prefix_is_dir = True if idx < len(lowered) - 1 else is_dir
        name = prefix[-1]
        rel = "/".join(prefix)
        for pattern, dir_only, has_slash in rules:
            if dir_only and not prefix_is_dir:
                continue
            target = rel if has_slash else name
            if fnmatch.fnmatchcase(target, pattern):
                return True
    return False


class SharedFiles:
    def __init__(self, root, writable, ignore_patterns=()):
        with absolute_directory(root) as directory:
            if directory.path == Path(directory.path.anchor) or len(directory.ancestry) < 2:
                raise FileError("Choose a dedicated directory below the drive root.")
            self.root = directory.path
            self.ancestry = directory.ancestry
        self.writable = writable
        self.cli_ignore = parse_ignore_lines("\n".join(ignore_patterns))

    def load_ignore(self, root_handle):
        file_rules = ()
        try:
            with opened_at(root_handle, IGNORE_NAME, internal=True) as (handle, info):
                if not info.directory and info.size <= IGNORE_LIMIT:
                    data = read_chunk(handle, IGNORE_LIMIT + 1)
                    if len(data) <= IGNORE_LIMIT and b"\0" not in data:
                        file_rules = parse_ignore_lines(data.decode("utf-8"))
        except (FileNotFoundError, FileError, UnicodeError, OSError):
            pass
        if not file_rules:
            return self.cli_ignore
        if not self.cli_ignore:
            return file_rules
        return self.cli_ignore + file_rules

    @staticmethod
    def ensure_allowed(parts, rules, *, is_dir=False, write=False):
        if write and len(parts) == 1 and parts[0].lower() == IGNORE_NAME:
            raise FileError("Cannot modify .mcpignore remotely.")
        if is_ignored_path(parts, is_dir, rules):
            raise FileError("Path is excluded by ignore rules.")

    @contextmanager
    def parents(self, *paths, write=False, is_dir=False):
        if write and not self.writable:
            raise FileError("The share is read-only.")
        with absolute_directory(self.root) as root, ExitStack() as stack:
            if root.ancestry != self.ancestry:
                raise FileError("The shared root changed. Restart the server locally.")
            rules = self.load_ignore(root.handle)
            targets = []
            for parts in paths:
                if parts:
                    self.ensure_allowed(parts, rules, is_dir=is_dir, write=write)
                parent = root.handle
                for part in parts[:-1]:
                    parent, _ = stack.enter_context(opened_at(parent, part, directory=True))
                targets.append((parent, parts[-1] if parts else None))
            yield targets

    @contextmanager
    def directory(self, parts):
        with self.parents(parts, is_dir=True) as ((parent, name),):
            if name is None:
                yield parent
            else:
                with opened_at(parent, name, directory=True) as (handle, _):
                    yield handle

    def read(self, name):
        with self.parents(relative_parts(name)) as (target,), opened_at(*target) as (handle, info):
            require_file(info)
            return read_text(handle, info)

    @staticmethod
    def check_destination(target, overwrite, *, source_identity=None):
        try:
            with opened_at(*target, READ_ATTRIBUTES) as (_, info):
                require_file(info)
                if info.identity == source_identity:
                    raise FileError("Source and destination are the same file.")
                if not overwrite:
                    raise FileError("Destination exists. Overwrite must be explicit.")
        except FileNotFoundError:
            return False
        return True

    def write(self, name, text, overwrite):
        with self.parents(relative_parts(name), write=True) as (target,):
            existing = self.check_destination(target, overwrite)
            stage_bytes(*target, existing, [text_bytes(text)],
                        check_target=lambda: self.check_destination(target, overwrite))

    def edit(self, name, old_text, new_text):
        if not old_text:
            raise FileError("old_text must be nonempty.")
        text_bytes(old_text)
        text_bytes(new_text)
        with self.parents(relative_parts(name), write=True) as (target,):
            with opened_at(*target) as (handle, info):
                require_file(info)
                text = read_text(handle, info)
            if text.count(old_text) != 1 or text.find(old_text) != text.rfind(old_text):
                raise FileError("old_text must occur exactly once.")
            data = text_bytes(text.replace(old_text, new_text, 1))

            def unchanged():
                with opened_at(*target) as (handle, current):
                    require_file(current)
                    if current.identity != info.identity or read_text(handle, current) != text:
                        raise FileError("File changed during the edit.")

            stage_bytes(*target, True, [data], check_target=unchanged)

    def mkdir(self, name):
        with self.parents(relative_parts(name), write=True, is_dir=True) as (target,):
            with opened_at(*target, directory=True, create=True):
                pass

    def transfer(self, source, destination, overwrite, *, move):
        access = READ_ATTRIBUTES | DELETE if move else READ
        with self.parents(relative_parts(source), relative_parts(destination), write=True) as targets:
            source_target, target = targets
            with opened_at(*source_target, access) as (handle, info):
                require_file(info)

                def check_target():
                    return self.check_destination(target, overwrite, source_identity=info.identity)

                existing = check_target()
                if move:
                    rename(handle, *target, existing)
                    return
                if info.size > COPY_LIMIT:
                    raise FileError("File exceeds the 128 MiB copy limit.")
                stage_bytes(*target, existing, copy_chunks(handle), check_target=check_target)

    @contextmanager
    def recycle(self, root, *, create=False):
        if create:
            try:
                with opened_at(root, RECYCLE_NAME, directory=True, create=True, internal=True):
                    pass
            except FileExistsError:
                pass
        with opened_at(root, RECYCLE_NAME, directory=True, internal=True) as (handle, _):
            if canonical(handle).name.lower() != RECYCLE_NAME:
                raise FileError("The recycle directory resolves to an unexpected name.")
            yield handle

    @contextmanager
    def trash_source(self, name):
        with self.parents(relative_parts(name), (), write=True) as (source, (root, _)):
            with opened_at(*source, READ_ATTRIBUTES | DELETE) as (handle, info):
                require_file(info)
                yield handle, root, info.identity

    def trash(self, name, expected):
        with self.trash_source(name) as (handle, root, identity):
            if identity != expected:
                raise FileError("The file changed. Submit a new request.")
            with self.recycle(root, create=True) as recycle:
                trash_id = secrets.token_hex(16)
                rename(handle, recycle, trash_id, False)
                return trash_id

    @contextmanager
    def restore_source(self, trash_id, destination):
        if not TRASH_ID.fullmatch(trash_id):
            raise FileError("Invalid trash ID.")
        with self.parents(relative_parts(destination), (), write=True) as (target, (root, _)):
            with self.recycle(root) as recycle:
                with opened_at(recycle, trash_id, READ_ATTRIBUTES | DELETE) as (handle, info):
                    require_file(info)
                    self.check_destination(target, False)
                    yield handle, target, (info.identity, inspect_handle(target[0]).identity)

    def restore(self, trash_id, destination, expected):
        with self.restore_source(trash_id, destination) as (handle, target, identity):
            if identity != expected:
                raise FileError("The recycled file or destination directory changed. Submit a new request.")
            rename(handle, *target, False)

    @contextmanager
    def command_directory(self, name):
        with self.directory(relative_parts(name, directory=True)) as handle:
            yield canonical(handle), inspect_handle(handle).identity

    def stat(self, name):
        parts = relative_parts(name, directory=True)
        if not parts:
            with self.directory(parts):
                return {"kind": "directory"}
        with self.parents(parts) as (target,), opened_at(*target, READ_ATTRIBUTES) as (_, info):
            if info.directory:
                with absolute_directory(self.root) as root:
                    rules = self.load_ignore(root.handle)
                self.ensure_allowed(parts, rules, is_dir=True)
                return {"kind": "directory"}
            return {"kind": "file", "bytes": info.size}

    def list(self, name, limit):
        results = []
        parts = relative_parts(name, directory=True)
        with absolute_directory(self.root) as root_dir:
            rules = self.load_ignore(root_dir.handle)
        with self.directory(parts) as root:
            for index, child in enumerate(entries(root)):
                if index >= SCAN_LIMIT or len(results) == limit:
                    return {"entries": results, "truncated": True}
                try:
                    with opened_at(root, child) as (_, info):
                        if is_ignored_path((*parts, child), info.directory, rules):
                            continue
                        entry = {"name": child, "kind": "directory"}
                        if not info.directory:
                            entry.update(kind="file", bytes=info.size)
                        results.append(entry)
                except (FileError, OSError):
                    continue
        return {"entries": results, "truncated": False}

    def search(self, name, query, limit):
        if not query or len(query) > 256 or "\n" in query or "\r" in query:
            raise FileError("Enter a single-line search term of 1 to 256 characters.")
        matches = []
        scanned = bytes_read = 0
        truncated = False
        with absolute_directory(self.root) as root_dir:
            rules = self.load_ignore(root_dir.handle)

        def walk(directory, parts):
            nonlocal scanned, bytes_read, truncated
            for child in entries(directory):
                if scanned == SCAN_LIMIT or bytes_read >= SEARCH_BYTES:
                    return False
                scanned += 1
                child_parts = (*parts, child)
                path = "/".join(child_parts)
                if len(path) > 1024:
                    truncated = True
                    continue
                try:
                    with opened_at(directory, child) as (handle, info):
                        if is_ignored_path(child_parts, info.directory, rules):
                            continue
                        if info.directory:
                            if len(child_parts) < MAX_DEPTH:
                                if not walk(handle, child_parts):
                                    return False
                            else:
                                truncated = True
                            continue
                        if not info.size or info.size > TEXT_LIMIT:
                            continue
                        if bytes_read + info.size > SEARCH_BYTES:
                            return False
                        bytes_read += info.size
                        for line_number, line in enumerate(read_text(handle, info).split("\n"), 1):
                            index = line.find(query)
                            if index >= 0:
                                preview = line[max(0, index - 80):index + 320].rstrip("\r")
                                matches.append({"path": path, "line": line_number, "preview": preview})
                                if len(matches) == limit:
                                    return False
                except (FileError, OSError):
                    continue
            return True

        parts = relative_parts(name, directory=True)
        with self.directory(parts) as root:
            completed = walk(root, parts)
        return {"matches": matches, "truncated": truncated or not completed, "entries_scanned": scanned}
