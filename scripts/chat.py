#!/usr/bin/env python3
"""JSONL group chat CLI for the jsonl-groupchat skill.

The protocol is fully described in the package README and references/schema.md.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

VERSION = 1
EXIT_VALIDATION = 2
EXIT_CURSOR = 3
EXIT_STALE_ACK = 4
EXIT_INTEGRITY = 5
EXIT_LOCK_TIMEOUT = 6
EXIT_IO = 1

DEFAULT_SETTINGS = {
    "inline_max_bytes": 32768,
    "preview_bytes": 2048,
    "event_max_bytes": 262144,
    "segment_max_bytes": 4194304,
    "retain_recent_segments": 8,
    "read_default_limit": 50,
    "read_default_max_bytes": 262144,
}

READER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
SEGMENT_RE = re.compile(r"^(\d{8,})\.jsonl$")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
IDENTITIES_FILE = "identities.json"


class ChatError(Exception):
    def __init__(self, code: str, exit_code: int, message: str):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.message = message


def fail(code: str, exit_code: int, message: str) -> None:
    raise ChatError(code, exit_code, message)


def now_rfc3339() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def new_ulid() -> str:
    value = (int(time.time() * 1000) << 80) | int.from_bytes(secrets.token_bytes(10), "big")
    chars = []
    for _ in range(26):
        chars.append(CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def event_line_bytes(event: dict) -> bytes:
    return (jdump(event) + "\n").encode("utf-8")


def fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def replace_with_retry(src: Path, dst: Path) -> None:
    last = None
    for _ in range(50):
        try:
            os.replace(str(src), str(dst))
            return
        except OSError as exc:
            last = exc
            if getattr(exc, "winerror", None) in (5, 32):
                time.sleep(0.02)
                continue
            if isinstance(exc, PermissionError):
                time.sleep(0.02)
                continue
            raise
    if last is not None:
        raise last


def atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.parent / (".tmp-" + path.name + "-" + str(os.getpid()) + "-" + secrets.token_hex(4))
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(tmp, path)
        fsync_dir(path.parent)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj) -> None:
    atomic_write_bytes(path, (jdump(obj) + "\n").encode("utf-8"))


def create_empty_file(path: Path) -> None:
    with open(path, "wb") as handle:
        handle.flush()
        os.fsync(handle.fileno())
    fsync_dir(path.parent)


def load_json_file(path: Path, error_code: str, exit_code: int, label: str):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        fail(error_code, exit_code, label + " does not exist: " + str(path))
    except OSError as exc:
        raise
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(error_code, exit_code, label + " is not valid UTF-8 JSON: " + str(path) + ": " + str(exc))


class StateLock:
    def __init__(self, room: Path, timeout: float):
        self.path = room / "locks" / "state.lock"
        self.timeout = max(0.0, float(timeout))
        self.fd = None

    def _try_lock(self, fd: int) -> None:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        if msvcrt is None:
            fail("io_error", EXIT_IO, "no supported file locking module on this platform")
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o666)
        self.fd = fd
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._try_lock(fd)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    try:
                        os.close(fd)
                    finally:
                        self.fd = None
                    fail("lock_timeout", EXIT_LOCK_TIMEOUT, "timed out waiting for " + str(self.path) + " after " + str(self.timeout) + "s")
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        fd = self.fd
        self.fd = None
        if fd is None:
            return False
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(fd)
        return False


def validate_plain_name(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        fail("validation_error", EXIT_VALIDATION, label + " must be a non-empty string")
    if len(value.encode("utf-8")) > 256:
        fail("validation_error", EXIT_VALIDATION, label + " must be at most 256 UTF-8 bytes")
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            fail("validation_error", EXIT_VALIDATION, label + " must not contain control characters")
    return value


def validate_identity_id(value, label: str) -> str:
    if not isinstance(value, str) or not READER_RE.match(value):
        fail("validation_error", EXIT_VALIDATION, label + " must match ^[a-z0-9][a-z0-9._-]{0,127}$")
    return value


def validate_reader_id(value) -> str:
    return validate_identity_id(value, "reader id")


def validate_session(value, allow_room: bool) -> str:
    value = validate_plain_name(value, "session")
    if value == "@room" and not allow_room:
        fail("validation_error", EXIT_VALIDATION, "session @room is reserved for system events")
    return value


def parse_to(value):
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() == "":
        fail("validation_error", EXIT_VALIDATION, "--to must be a comma-separated list of participant ids or *")
    result = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            fail("validation_error", EXIT_VALIDATION, "--to contains an empty participant id")
        if item == "*":
            result.append(item)
        else:
            result.append(validate_plain_name(item, "participant in --to"))
    return result


def parse_json_object(raw, label: str):
    if raw is None:
        return None
    try:
        def reject_constant(token):
            raise ValueError("non-standard JSON constant: " + token)
        value = json.loads(raw, parse_constant=reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        fail("validation_error", EXIT_VALIDATION, label + " is not valid JSON: " + str(exc))
    if not isinstance(value, dict):
        fail("validation_error", EXIT_VALIDATION, label + " must be a JSON object")
    return value


def resolve_room(value: str) -> Path:
    room = Path(value).expanduser().resolve()
    return room


def load_room(room: Path) -> dict:
    path = room / "room.json"
    if not path.is_file():
        fail("validation_error", EXIT_VALIDATION, "room is not initialized: " + str(room))
    obj = load_json_file(path, "integrity_error", EXIT_INTEGRITY, "room.json")
    if not isinstance(obj, dict) or obj.get("version") != 1:
        fail("integrity_error", EXIT_INTEGRITY, "room.json version must be 1")
    if not isinstance(obj.get("room_id"), str) or not obj["room_id"]:
        fail("integrity_error", EXIT_INTEGRITY, "room.json has no valid room_id")
    settings = obj.get("settings")
    if not isinstance(settings, dict):
        fail("integrity_error", EXIT_INTEGRITY, "room.json has no settings object")
    for key, default in DEFAULT_SETTINGS.items():
        value = settings.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            fail("integrity_error", EXIT_INTEGRITY, "room.json setting " + key + " must be a positive integer")
        settings[key] = value
    if settings["segment_max_bytes"] < settings["event_max_bytes"]:
        fail("integrity_error", EXIT_INTEGRITY, "segment_max_bytes must be >= event_max_bytes")
    if settings["preview_bytes"] > settings["inline_max_bytes"]:
        fail("integrity_error", EXIT_INTEGRITY, "preview_bytes must be <= inline_max_bytes")
    return obj


def identities_path(room: Path) -> Path:
    return room / IDENTITIES_FILE


def validate_identities(registry: dict, room_obj: dict) -> dict:
    def bad(message: str) -> None:
        fail("integrity_error", EXIT_INTEGRITY, "identities.json " + message)

    if not isinstance(registry, dict) or registry.get("version") != 1:
        bad("version must be 1")
    if registry.get("room_id") != room_obj["room_id"]:
        bad("room_id does not match room.json")
    user = registry.get("user")
    if not isinstance(user, str) or not READER_RE.match(user):
        bad("user must be a valid participant id")
    agents = registry.get("agents")
    if not isinstance(agents, list):
        bad("agents must be a list")
    seen_agents = set()
    seen_readers = set()
    for agent_entry in agents:
        if not isinstance(agent_entry, dict):
            bad("agent entries must be objects")
        agent = agent_entry.get("agent")
        if not isinstance(agent, str) or not READER_RE.match(agent):
            bad("agent id is invalid")
        if agent == user:
            bad("agent id must differ from user id")
        if agent in seen_agents:
            bad("duplicate agent id: " + agent)
        seen_agents.add(agent)
        readers = agent_entry.get("readers")
        if not isinstance(readers, list) or not readers:
            bad("agent " + agent + " must have at least one reader")
        for reader_entry in readers:
            if not isinstance(reader_entry, dict):
                bad("reader entries must be objects")
            reader = reader_entry.get("reader")
            if not isinstance(reader, str) or not READER_RE.match(reader):
                bad("reader id is invalid")
            session = reader_entry.get("session")
            try:
                validate_session(session, False)
            except ChatError:
                bad("reader session is invalid")
            if reader in seen_readers:
                bad("duplicate reader id: " + reader)
            seen_readers.add(reader)
    return registry


def load_identities(room: Path, room_obj: dict):
    path = identities_path(room)
    if not path.is_file():
        return None
    obj = load_json_file(path, "integrity_error", EXIT_INTEGRITY, "identities.json")
    validate_identities(obj, room_obj)
    return obj


def require_identities(room: Path, room_obj: dict) -> dict:
    registry = load_identities(room, room_obj)
    if registry is None:
        fail("validation_error", EXIT_VALIDATION, "room has no identity registry; reinitialize with the current skill or create a new room")
    return registry


def write_identities(room: Path, registry: dict) -> None:
    atomic_write_json(identities_path(room), registry)


def find_agent_entry(registry: dict, agent: str):
    for entry in registry["agents"]:
        if entry.get("agent") == agent:
            return entry
    return None


def find_reader_entry(registry: dict, reader: str):
    for agent_entry in registry["agents"]:
        for reader_entry in agent_entry["readers"]:
            if reader_entry.get("reader") == reader:
                return agent_entry, reader_entry
    return None


def identity_summary(room: Path, registry: dict, agent: str, reader: str, session: str, created=None) -> dict:
    result = {
        "room_id": registry["room_id"],
        "path": str(room),
        "user": registry["user"],
        "identity": {"agent": agent, "reader": reader, "session": session},
    }
    if created is not None:
        result["created"] = created
    return result


def segment_path(room: Path, segment: int) -> Path:
    return room / "segments" / (str(segment).zfill(8) + ".jsonl")


def list_segments(room: Path) -> dict:
    directory = room / "segments"
    if not directory.is_dir():
        fail("integrity_error", EXIT_INTEGRITY, "segments directory does not exist: " + str(directory))
    found = {}
    for entry in directory.iterdir():
        if not entry.is_file():
            continue
        match = SEGMENT_RE.match(entry.name)
        if match:
            found[int(match.group(1))] = entry
    return found


def cursor_path(room: Path, reader: str) -> Path:
    return room / "cursors" / (reader + ".json")


def parse_event_line(raw: bytes) -> dict:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail("integrity_error", EXIT_INTEGRITY, "invalid event JSON line: " + str(exc))
    if not isinstance(obj, dict):
        fail("integrity_error", EXIT_INTEGRITY, "event line is not a JSON object")
    if obj.get("v") != 1:
        fail("integrity_error", EXIT_INTEGRITY, "unsupported event version: " + repr(obj.get("v")))
    return obj


def read_event_ending_at(path: Path, offset: int, max_line: int):
    if offset <= 0:
        fail("integrity_error", EXIT_INTEGRITY, "event offset must be positive: " + str(path))
    try:
        size = path.stat().st_size
    except OSError as exc:
        fail("integrity_error", EXIT_INTEGRITY, "cannot stat segment " + str(path) + ": " + str(exc))
    if offset > size:
        fail("integrity_error", EXIT_INTEGRITY, "event offset beyond segment: " + str(path) + " offset=" + str(offset))
    with open(path, "rb") as handle:
        handle.seek(offset - 1)
        if handle.read(1) != b"\n":
            fail("integrity_error", EXIT_INTEGRITY, "offset is not at an event boundary: " + str(path) + " offset=" + str(offset))
        current = offset - 1
        line_start = 0
        search_floor = max(0, offset - max_line - 1)
        while current > search_floor:
            step = min(4096, current - search_floor)
            handle.seek(current - step)
            chunk = handle.read(step)
            index = chunk.rfind(b"\n")
            if index >= 0:
                line_start = current - step + index + 1
                break
            current -= step
        if offset - line_start > max_line:
            fail("integrity_error", EXIT_INTEGRITY, "event line exceeds event_max_bytes at " + str(path))
        handle.seek(line_start)
        raw = handle.read(offset - line_start)
    if not raw.endswith(b"\n"):
        fail("integrity_error", EXIT_INTEGRITY, "event line is not newline terminated at " + str(path))
    return line_start, parse_event_line(raw)


def read_event_starting_at(path: Path, offset: int, limit: int, max_line: int):
    if offset < 0 or offset >= limit:
        fail("integrity_error", EXIT_INTEGRITY, "event offset out of committed range: " + str(path) + " offset=" + str(offset))
    with open(path, "rb") as handle:
        if offset > 0:
            handle.seek(offset - 1)
            if handle.read(1) != b"\n":
                fail("integrity_error", EXIT_INTEGRITY, "offset is not at an event boundary: " + str(path) + " offset=" + str(offset))
        handle.seek(offset)
        raw = handle.readline(min(max_line + 1, limit - offset))
    if len(raw) > max_line:
        fail("integrity_error", EXIT_INTEGRITY, "event line exceeds event_max_bytes at " + str(path))
    if not raw.endswith(b"\n"):
        fail("integrity_error", EXIT_INTEGRITY, "incomplete event line at " + str(path) + " offset=" + str(offset))
    return offset + len(raw), parse_event_line(raw)


def segment_limit(room: Path, commit: dict, segment: int) -> int:
    earliest = commit["earliest_segment"]
    active = commit["active_segment"]
    if segment < earliest or segment > active:
        fail("integrity_error", EXIT_INTEGRITY, "segment outside retained range: " + str(segment))
    path = segment_path(room, segment)
    if not path.is_file():
        fail("integrity_error", EXIT_INTEGRITY, "segment file is missing: " + str(path))
    if segment == active:
        limit = commit["offset"]
        if path.stat().st_size < limit:
            fail("integrity_error", EXIT_INTEGRITY, "active segment is shorter than commit offset: " + str(path))
        return limit
    return path.stat().st_size


def load_commit(room: Path, room_obj: dict, require_sealed: bool = True) -> dict:
    settings = room_obj["settings"]
    path = room / "commit.json"
    if not path.is_file():
        fail("integrity_error", EXIT_INTEGRITY, "commit.json does not exist: " + str(path))
    obj = load_json_file(path, "integrity_error", EXIT_INTEGRITY, "commit.json")
    if not isinstance(obj, dict):
        fail("integrity_error", EXIT_INTEGRITY, "commit.json must be a JSON object")
    if obj.get("room_id") != room_obj["room_id"]:
        fail("integrity_error", EXIT_INTEGRITY, "commit.json room_id does not match room.json")
    for key in ("earliest_segment", "active_segment", "offset", "seq"):
        if not isinstance(obj.get(key), int) or isinstance(obj.get(key), bool):
            fail("integrity_error", EXIT_INTEGRITY, "commit.json field " + key + " must be an integer")
    earliest = obj["earliest_segment"]
    active = obj["active_segment"]
    offset = obj["offset"]
    seq = obj["seq"]
    last_id = obj.get("last_event_id")
    if earliest < 1 or active < earliest:
        fail("integrity_error", EXIT_INTEGRITY, "commit.json has invalid segment range")
    if offset < 0 or seq < 0:
        fail("integrity_error", EXIT_INTEGRITY, "commit.json has negative offset or seq")
    if offset == 0:
        if seq != 0 or last_id is not None:
            fail("integrity_error", EXIT_INTEGRITY, "commit.json with offset 0 must have seq 0 and null last_event_id")
    else:
        if seq < 1 or not isinstance(last_id, str) or not last_id:
            fail("integrity_error", EXIT_INTEGRITY, "commit.json with positive offset must have seq and last_event_id")
    active_path = segment_path(room, active)
    if not active_path.is_file():
        fail("integrity_error", EXIT_INTEGRITY, "active segment is missing: " + str(active_path))
    if active_path.stat().st_size < offset:
        fail("integrity_error", EXIT_INTEGRITY, "active segment is shorter than commit offset")
    if offset > 0:
        _, last_event = read_event_ending_at(active_path, offset, settings["event_max_bytes"])
        if last_event.get("id") != last_id or last_event.get("seq") != seq:
            fail("integrity_error", EXIT_INTEGRITY, "commit.json last_event_id/seq does not match the active segment tail")
    if require_sealed:
        for segment in range(earliest, active):
            sealed_path = segment_path(room, segment)
            if not sealed_path.is_file():
                fail("integrity_error", EXIT_INTEGRITY, "sealed segment is missing: " + str(sealed_path))
            if sealed_path.stat().st_size > 0:
                with open(sealed_path, "rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        fail("integrity_error", EXIT_INTEGRITY, "sealed segment is not newline terminated: " + str(sealed_path))
    return obj


def load_cursor(room: Path, reader: str):
    path = cursor_path(room, reader)
    if not path.is_file():
        return None
    obj = load_json_file(path, "cursor_error", EXIT_CURSOR, "cursor file")
    if not isinstance(obj, dict):
        fail("cursor_error", EXIT_CURSOR, "cursor file must be a JSON object")
    return obj


def validate_cursor(room: Path, room_obj: dict, commit: dict, cursor: dict, reader: str) -> None:
    settings = room_obj["settings"]
    if cursor.get("room_id") != room_obj["room_id"]:
        fail("cursor_error", EXIT_CURSOR, "cursor room_id does not match room.json")
    if cursor.get("reader") != reader:
        fail("cursor_error", EXIT_CURSOR, "cursor reader field does not match filename")
    for key in ("segment", "offset", "seq"):
        if not isinstance(cursor.get(key), int) or isinstance(cursor.get(key), bool):
            fail("cursor_error", EXIT_CURSOR, "cursor field " + key + " must be an integer")
    segment = cursor["segment"]
    offset = cursor["offset"]
    if segment < commit["earliest_segment"] or segment > commit["active_segment"]:
        fail("cursor_error", EXIT_CURSOR, "cursor segment is outside the retained range: " + str(segment))
    limit = segment_limit(room, commit, segment)
    if offset < 0 or offset > limit:
        fail("cursor_error", EXIT_CURSOR, "cursor offset is outside the committed range")
    if offset > 0:
        path = segment_path(room, segment)
        _, event = read_event_ending_at(path, offset, settings["event_max_bytes"])
        if cursor.get("last_event_id") != event.get("id") or cursor.get("seq") != event.get("seq"):
            fail("cursor_error", EXIT_CURSOR, "cursor last_event_id/seq does not match the event ending at the cursor")
    else:
        if cursor.get("seq") != 0 or cursor.get("last_event_id") is not None:
            fail("cursor_error", EXIT_CURSOR, "cursor at offset 0 must have seq 0 and null last_event_id")


def write_cursor(room: Path, reader: str, room_obj: dict, segment: int, offset: int, seq: int, last_event_id) -> dict:
    obj = {
        "room_id": room_obj["room_id"],
        "reader": reader,
        "segment": segment,
        "offset": offset,
        "seq": seq,
        "last_event_id": last_event_id,
        "updated_at": now_rfc3339(),
    }
    atomic_write_json(cursor_path(room, reader), obj)
    return obj


def position_dict(segment: int, offset: int, seq: int, last_event_id) -> dict:
    return {"segment": segment, "offset": offset, "seq": seq, "last_event_id": last_event_id}


def resolve_start_position(room: Path, room_obj: dict, commit: dict, raw_start: str):
    settings = room_obj["settings"]
    if raw_start == "begin":
        return position_dict(commit["earliest_segment"], 0, 0, None)
    if raw_start == "end":
        segment = commit["active_segment"]
        offset = commit["offset"]
        if offset == 0:
            return position_dict(segment, 0, 0, None)
        return position_dict(segment, offset, commit["seq"], commit["last_event_id"])
    match = re.match(r"^(\d+):(\d+)$", raw_start)
    if not match:
        fail("validation_error", EXIT_VALIDATION, "--start must be begin, end, or <segment>:<offset>")
    segment = int(match.group(1))
    offset = int(match.group(2))
    if segment < commit["earliest_segment"] or segment > commit["active_segment"]:
        fail("validation_error", EXIT_VALIDATION, "--start segment is outside the retained range")
    limit = segment_limit(room, commit, segment)
    if offset < 0 or offset > limit:
        fail("validation_error", EXIT_VALIDATION, "--start offset is outside the committed range")
    if offset == 0:
        return position_dict(segment, 0, 0, None)
    path = segment_path(room, segment)
    _, event = read_event_ending_at(path, offset, settings["event_max_bytes"])
    return position_dict(segment, offset, event.get("seq"), event.get("id"))


def check_cursor_exists(room: Path, reader: str) -> bool:
    return cursor_path(room, reader).is_file()

def cleaned_orphan_segments(room: Path, active: int) -> None:
    for segment, path in list_segments(room).items():
        if segment > active:
            try:
                path.unlink()
            except OSError:
                pass

def validate_settings_values(settings: dict, error_code: str, exit_code: int) -> None:
    for key in DEFAULT_SETTINGS:
        value = settings.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            fail(error_code, exit_code, "setting " + key + " must be a positive integer")
    if settings["segment_max_bytes"] < settings["event_max_bytes"]:
        fail(error_code, exit_code, "segment_max_bytes must be >= event_max_bytes")
    if settings["preview_bytes"] > settings["inline_max_bytes"]:
        fail(error_code, exit_code, "preview_bytes must be <= inline_max_bytes")


def read_text_input(args, required: bool):
    if args.text is not None:
        return args.text
    if sys.stdin is None or sys.stdin.isatty():
        if required:
            fail("validation_error", EXIT_VALIDATION, "text is required; pass --text or pipe UTF-8 text to stdin")
        return None
    try:
        data = sys.stdin.buffer.read()
    except OSError as exc:
        fail("io_error", EXIT_IO, "failed to read stdin: " + str(exc))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail("validation_error", EXIT_VALIDATION, "stdin is not valid UTF-8: " + str(exc))


def read_args_input(args):
    if args.args_json is not None:
        return parse_json_object(args.args_json, "--args-json")
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        data = sys.stdin.buffer.read()
    except OSError as exc:
        fail("io_error", EXIT_IO, "failed to read stdin: " + str(exc))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail("validation_error", EXIT_VALIDATION, "stdin is not valid UTF-8: " + str(exc))
    if text.strip() == "":
        return None
    return parse_json_object(text, "tool args from stdin")


def require_nonempty(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        fail("validation_error", EXIT_VALIDATION, label + " must be a non-empty string")
    return value


def store_blob(room: Path, data: bytes, mime: str) -> dict:
    digest = hashlib.sha256(data).hexdigest()
    path = room / "blobs" / digest
    if not path.exists():
        atomic_write_bytes(path, data)
    return {"ref": "blobs/" + digest, "sha256": digest, "bytes": len(data), "mime": mime}


def prepare_text(room: Path, settings: dict, text: str, mime: str) -> dict:
    encoded = text.encode("utf-8")
    if len(encoded) <= settings["inline_max_bytes"]:
        return {"text": text}
    blob = store_blob(room, encoded, mime)
    preview = encoded[:settings["preview_bytes"]].decode("utf-8", errors="ignore")
    return {"text": preview, "text_bytes": len(encoded), "blob": blob}


def prepare_args(room: Path, settings: dict, args_obj) -> dict:
    if args_obj is None:
        return {}
    data = json.dumps(args_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) <= settings["inline_max_bytes"]:
        return {"args": args_obj}
    blob = store_blob(room, data, "application/json")
    return {"args_blob": blob}


def build_payload(room: Path, settings: dict, args) -> dict:
    event_type = args.event_type or "message"
    reader = validate_reader_id(args.reader)
    session = validate_session(args.session, allow_room=(event_type == "system"))
    participant = validate_plain_name(args.from_participant, "--from")
    payload = {"type": event_type, "session": session, "from": participant, "from_reader": reader}
    if args.idempotency_key is not None:
        if event_type != "message" or args.intent != "request":
            fail("validation_error", EXIT_VALIDATION, "--idempotency-key is valid only with --intent request")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.idempotency_key):
            fail("validation_error", EXIT_VALIDATION, "--idempotency-key must use 1-128 ASCII letters, digits, dots, underscores, colons or hyphens")
        payload["idempotency_key"] = args.idempotency_key
    meta = parse_json_object(args.meta_json, "--meta-json") if args.meta_json is not None else None
    if meta is not None:
        payload["meta"] = meta
    message_only = [
        ("intent", args.intent),
        ("to", args.to),
        ("target_reader", args.target_reader),
        ("reply_to", args.reply_to),
        ("text_format", args.text_format),
    ]
    if event_type == "message":
        for label, value in [("--call-id", args.call_id), ("--tool", args.tool), ("--args-json", args.args_json), ("--status", args.status), ("--duration-ms", args.duration_ms), ("--event", args.event), ("--data-json", args.data_json)]:
            if value is not None:
                fail("validation_error", EXIT_VALIDATION, label + " is not valid for message events")
        intent = args.intent or "context"
        to = parse_to(args.to)
        target_reader = validate_reader_id(args.target_reader) if args.target_reader is not None else None
        reply_to = require_nonempty(args.reply_to, "--reply-to") if args.reply_to is not None else None
        if target_reader is not None and intent != "request":
            fail("validation_error", EXIT_VALIDATION, "--target-reader is valid only with --intent request")
        if intent == "request":
            if to is not None and "*" in to:
                fail("validation_error", EXIT_VALIDATION, "request --to must not contain *; use --intent context for broadcasts")
            if target_reader is None and (to is None or len(to) == 0):
                fail("validation_error", EXIT_VALIDATION, "request needs --target-reader or at least one specific --to participant")
        if intent == "result" and reply_to is None:
            fail("validation_error", EXIT_VALIDATION, "result requires --reply-to <request-event-id>")
        if target_reader is not None:
            payload["target_reader"] = target_reader
        if to is not None:
            payload["to"] = to
        if reply_to is not None:
            payload["reply_to"] = reply_to
        payload["intent"] = intent
        text = read_text_input(args, required=True)
        text_format = args.text_format or "markdown"
        if text_format not in ("markdown", "plain"):
            fail("validation_error", EXIT_VALIDATION, "--text-format must be markdown or plain")
        payload["text_format"] = text_format
        payload.update(prepare_text(room, settings, text, "text/markdown" if text_format == "markdown" else "text/plain"))
        return payload
    for label, value in message_only:
        if value is not None:
            fail("validation_error", EXIT_VALIDATION, "--" + label.replace("_", "-") + " is valid only for message events")
    if event_type == "tool_call":
        call_id = require_nonempty(args.call_id, "--call-id")
        tool = require_nonempty(args.tool, "--tool")
        for label, value in [("--text", args.text), ("--status", args.status), ("--duration-ms", args.duration_ms), ("--event", args.event), ("--data-json", args.data_json)]:
            if value is not None:
                fail("validation_error", EXIT_VALIDATION, label + " is not valid for tool_call events")
        args_obj = read_args_input(args)
        payload["call_id"] = call_id
        payload["tool"] = tool
        payload.update(prepare_args(room, settings, args_obj))
        return payload
    if event_type == "tool_result":
        call_id = require_nonempty(args.call_id, "--call-id")
        tool = require_nonempty(args.tool, "--tool")
        if args.status is None:
            fail("validation_error", EXIT_VALIDATION, "tool_result requires --status")
        if args.args_json is not None or args.event is not None or args.data_json is not None:
            fail("validation_error", EXIT_VALIDATION, "--args-json, --event and --data-json are not valid for tool_result events")
        if args.duration_ms is not None and args.duration_ms < 0:
            fail("validation_error", EXIT_VALIDATION, "--duration-ms must be non-negative")
        payload["call_id"] = call_id
        payload["tool"] = tool
        payload["status"] = args.status
        if args.duration_ms is not None:
            payload["duration_ms"] = args.duration_ms
        text = read_text_input(args, required=True)
        payload.update(prepare_text(room, settings, text, "text/plain"))
        return payload
    if event_type == "system":
        event_name = require_nonempty(args.event, "--event")
        for label, value in [("--call-id", args.call_id), ("--tool", args.tool), ("--args-json", args.args_json), ("--status", args.status), ("--duration-ms", args.duration_ms)]:
            if value is not None:
                fail("validation_error", EXIT_VALIDATION, label + " is not valid for system events")
        data = parse_json_object(args.data_json, "--data-json") if args.data_json is not None else None
        if data is not None:
            payload["data"] = data
        payload["event"] = event_name
        text = read_text_input(args, required=False)
        if text is not None:
            payload["text"] = text
        return payload
    fail("validation_error", EXIT_VALIDATION, "unsupported event type: " + str(event_type))


def marker_path(room: Path, room_id: str, from_reader: str, intent: str, key: str) -> Path:
    material = room_id.encode("utf-8") + b"\x00" + from_reader.encode("utf-8") + b"\x00" + key.encode("utf-8")
    digest = hashlib.sha256(material).hexdigest()
    return room / "state" / (intent + "s") / (digest + ".json")


def find_committed_event(room: Path, room_obj: dict, commit: dict, from_reader: str, intent: str, key_field: str, key: str):
    path = marker_path(room, room_obj["room_id"], from_reader, intent, key)
    if not path.is_file():
        return None
    marker = load_json_file(path, "integrity_error", EXIT_INTEGRITY, intent + " marker")
    if not isinstance(marker, dict):
        fail("integrity_error", EXIT_INTEGRITY, intent + " marker is not a JSON object")
    if marker.get("room_id") != room_obj["room_id"] or marker.get("from_reader") != from_reader or marker.get(key_field) != key:
        fail("integrity_error", EXIT_INTEGRITY, intent + " marker key mismatch: " + str(path))
    event_id = marker.get("event_id")
    segment = marker.get("segment")
    offset = marker.get("offset")
    if not isinstance(event_id, str) or not event_id or type(segment) is not int or segment < 1 or type(offset) is not int or offset < 0:
        fail("integrity_error", EXIT_INTEGRITY, intent + " marker has invalid fields")
    if not commit["earliest_segment"] <= segment <= commit["active_segment"]:
        return None
    seg_path = segment_path(room, segment)
    limit = segment_limit(room, commit, segment)
    if offset > limit:
        fail("integrity_error", EXIT_INTEGRITY, intent + " marker offset is outside the committed segment")
    if offset == limit:
        return None
    end, event = read_event_starting_at(seg_path, offset, limit, room_obj["settings"]["event_max_bytes"])
    if event.get("id") != event_id:
        return None
    if not (event.get("type") == "message" and event.get("intent") == intent and event.get("from_reader") == from_reader and event.get(key_field) == key):
        fail("integrity_error", EXIT_INTEGRITY, intent + " marker points to a non-matching event")
    position = {"event_id": event_id, "seq": event["seq"], "start": {"segment": segment, "offset": offset}, "end": {"segment": segment, "offset": end}}
    return position, event


def write_event_marker(room: Path, room_obj: dict, event: dict, key_field: str, segment: int, offset: int) -> None:
    path = marker_path(room, room_obj["room_id"], event["from_reader"], event["intent"], event[key_field])
    marker = {
        "room_id": room_obj["room_id"],
        "from_reader": event["from_reader"],
        key_field: event[key_field],
        "event_id": event["id"],
        "segment": segment,
        "offset": offset,
    }
    path.parent.mkdir(exist_ok=True)
    atomic_write_json(path, marker)


def is_line_boundary(path: Path, offset: int) -> bool:
    if offset < 0:
        return False
    if offset == 0:
        return True
    try:
        with open(path, "rb") as handle:
            handle.seek(offset - 1)
            return handle.read(1) == b"\n"
    except OSError:
        return False


def compute_retained_earliest(room: Path, room_obj: dict, old_commit: dict, new_active: int, new_offset: int) -> int:
    settings = room_obj["settings"]
    cursor_dir = room / "cursors"
    if not cursor_dir.is_dir():
        return None
    cursor_files = sorted(cursor_dir.glob("*.json"))
    min_cursor_segment = None
    for path in cursor_files:
        reader = path.stem
        if not READER_RE.match(reader):
            return None
        try:
            cursor = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(cursor, dict):
            return None
        if cursor.get("room_id") != room_obj["room_id"] or cursor.get("reader") != reader:
            return None
        segment = cursor.get("segment")
        offset = cursor.get("offset")
        if not isinstance(segment, int) or isinstance(segment, bool) or not isinstance(offset, int) or isinstance(offset, bool):
            return None
        if segment < old_commit["earliest_segment"] or segment > new_active:
            return None
        if segment == new_active:
            limit = new_offset
            seg_path = segment_path(room, segment)
        else:
            seg_path = segment_path(room, segment)
            if not seg_path.is_file():
                return None
            limit = seg_path.stat().st_size
        if offset < 0 or offset > limit:
            return None
        if offset > 0 and not is_line_boundary(seg_path, offset):
            return None
        if min_cursor_segment is None or segment < min_cursor_segment:
            min_cursor_segment = segment
    window_start = max(1, new_active - settings["retain_recent_segments"] + 1)
    if min_cursor_segment is None:
        target = window_start
    else:
        target = min(window_start, min_cursor_segment)
    return max(old_commit["earliest_segment"], target)


def cleanup_old_artifacts(room: Path, earliest: int) -> list:
    warnings = []
    changed_dirs = set()

    def remove(path):
        try:
            path.unlink()
            changed_dirs.add(path.parent)
        except FileNotFoundError:
            pass
        except OSError as exc:
            warnings.append("cleanup failed: " + str(path) + ": " + str(exc))

    for segment, path in list_segments(room).items():
        if segment < earliest:
            remove(path)
    for name in ("results", "requests"):
        for path in (room / "state" / name).glob("*.json"):
            try:
                marker = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                warnings.append("cleanup failed: " + str(path) + ": " + str(exc))
                continue
            segment = marker.get("segment") if isinstance(marker, dict) else None
            if type(segment) is int and 1 <= segment < earliest:
                remove(path)
    for directory in changed_dirs:
        fsync_dir(directory)
    return warnings


def do_post_locked(room: Path, room_obj: dict, commit: dict, payload: dict) -> dict:
    settings = room_obj["settings"]
    cleaned_orphan_segments(room, commit["active_segment"])
    active_path = segment_path(room, commit["active_segment"])
    if active_path.stat().st_size > commit["offset"]:
        with open(active_path, "r+b") as handle:
            handle.truncate(commit["offset"])
            handle.flush()
            os.fsync(handle.fileno())
    key_field = None
    if payload.get("intent") == "result":
        key_field = "reply_to"
    elif "idempotency_key" in payload:
        key_field = "idempotency_key"
    if key_field is not None:
        existing = find_committed_event(room, room_obj, commit, payload["from_reader"], payload["intent"], key_field, payload[key_field])
        if existing is not None:
            position, saved_event = existing
            if key_field == "idempotency_key":
                saved_payload = {key: value for key, value in saved_event.items() if key not in ("v", "seq", "id", "ts")}
                if json.dumps(saved_payload, sort_keys=True) != json.dumps(payload, sort_keys=True):
                    fail("validation_error", EXIT_VALIDATION, "--idempotency-key is already used for a different request")
            return {**position, "duplicate": True}
    event_id = new_ulid()
    seq = commit["seq"] + 1
    event = {"v": 1, "seq": seq, "id": event_id, "ts": now_rfc3339()}
    event.update(payload)
    line = event_line_bytes(event)
    if len(line) > settings["event_max_bytes"]:
        fail("validation_error", EXIT_VALIDATION, "serialized event exceeds event_max_bytes: " + str(len(line)))
    active = commit["active_segment"]
    offset = commit["offset"]
    rotated = False
    if offset > 0 and offset + len(line) > settings["segment_max_bytes"]:
        rotated = True
        active = commit["active_segment"] + 1
        offset = 0
        create_empty_file(segment_path(room, active))
    if key_field is not None:
        write_event_marker(room, room_obj, event, key_field, active, offset)
    target_path = segment_path(room, active)
    if target_path.stat().st_size != offset:
        fail("integrity_error", EXIT_INTEGRITY, "target segment size does not match the append offset: " + str(target_path))
    with open(target_path, "r+b") as handle:
        handle.seek(offset)
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    new_offset = offset + len(line)
    new_earliest = commit["earliest_segment"]
    if rotated:
        computed = compute_retained_earliest(room, room_obj, commit, active, new_offset)
        if computed is not None:
            new_earliest = computed
    new_commit = {
        "room_id": room_obj["room_id"],
        "earliest_segment": new_earliest,
        "active_segment": active,
        "offset": new_offset,
        "seq": seq,
        "last_event_id": event_id,
        "updated_at": now_rfc3339(),
    }
    atomic_write_json(room / "commit.json", new_commit)
    warnings = []
    if rotated:
        try:
            warnings = cleanup_old_artifacts(room, new_earliest)
        except OSError as exc:
            warnings.append("cleanup failed: " + str(exc))
    result = {
        "event_id": event_id,
        "seq": seq,
        "start": {"segment": active, "offset": offset},
        "end": {"segment": active, "offset": new_offset},
        "duplicate": False,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def command_init(args) -> dict:
    room = resolve_room(args.room)
    if room.exists() and not room.is_dir():
        fail("validation_error", EXIT_VALIDATION, "room path exists and is not a directory: " + str(room))
    agent = validate_identity_id(args.agent, "agent id")
    reader = validate_identity_id(args.reader if args.reader is not None else agent, "reader id")
    session = validate_session(args.session if args.session is not None else reader, False)
    user = validate_identity_id(args.user if args.user is not None else "user", "user id")
    if agent == user:
        fail("validation_error", EXIT_VALIDATION, "agent id must differ from user id")
    settings = dict(DEFAULT_SETTINGS)
    for key in DEFAULT_SETTINGS:
        value = getattr(args, key, None)
        if value is not None:
            settings[key] = value
    validate_settings_values(settings, "validation_error", EXIT_VALIDATION)
    with StateLock(room, args.lock_timeout):
        if (room / "room.json").exists() or (room / "commit.json").exists() or identities_path(room).exists():
            fail("validation_error", EXIT_VALIDATION, "room is already initialized; use join to register an agent: " + str(room))
        if any((room / "segments").glob("*.jsonl")):
            fail("validation_error", EXIT_VALIDATION, "room segments directory already contains data: " + str(room))
        for directory in ("segments", "cursors", "state/results", "state/requests", "blobs"):
            (room / directory).mkdir(parents=True, exist_ok=True)
        room_obj = {
            "version": 1,
            "room_id": new_ulid(),
            "created_at": now_rfc3339(),
            "name": args.name if args.name is not None else "",
            "settings": settings,
        }
        create_empty_file(segment_path(room, 1))
        commit = {
            "room_id": room_obj["room_id"],
            "earliest_segment": 1,
            "active_segment": 1,
            "offset": 0,
            "seq": 0,
            "last_event_id": None,
            "updated_at": now_rfc3339(),
        }
        registry = {
            "version": 1,
            "room_id": room_obj["room_id"],
            "user": user,
            "agents": [
                {
                    "agent": agent,
                    "readers": [{"reader": reader, "session": session}],
                }
            ],
        }
        atomic_write_json(room / "commit.json", commit)
        write_identities(room, registry)
        atomic_write_json(room / "room.json", room_obj)
    return identity_summary(room, registry, agent, reader, session)


def command_join(args) -> dict:
    room = resolve_room(args.room)
    agent = validate_identity_id(args.agent, "agent id")
    requested_reader = validate_reader_id(args.reader) if args.reader is not None else None
    requested_session = validate_session(args.session, False) if args.session is not None else None
    load_room(room)
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        registry = require_identities(room, room_obj)
        if agent == registry["user"]:
            fail("validation_error", EXIT_VALIDATION, "agent id must differ from user id")
        agent_entry = find_agent_entry(registry, agent)
        if requested_reader is None:
            if agent_entry is None:
                reader = agent
            elif len(agent_entry["readers"]) == 1:
                reader = agent_entry["readers"][0]["reader"]
            else:
                names = ", ".join(entry["reader"] for entry in agent_entry["readers"])
                fail("validation_error", EXIT_VALIDATION, "agent has multiple readers; specify --reader (registered: " + names + ")")
        else:
            reader = requested_reader
        existing = find_reader_entry(registry, reader)
        if existing is not None:
            owner, reader_entry = existing
            if owner["agent"] != agent:
                fail("validation_error", EXIT_VALIDATION, "reader " + reader + " is already registered to agent " + owner["agent"])
            if requested_session is not None and requested_session != reader_entry["session"]:
                fail("validation_error", EXIT_VALIDATION, "reader " + reader + " is already registered with session " + reader_entry["session"])
            session = reader_entry["session"]
            created = False
        else:
            session = requested_session if requested_session is not None else reader
            if agent_entry is None:
                agent_entry = {"agent": agent, "readers": []}
                registry["agents"].append(agent_entry)
            agent_entry["readers"].append({"reader": reader, "session": session})
            validate_identities(registry, room_obj)
            write_identities(room, registry)
            created = True
    return identity_summary(room, registry, agent, reader, session, created=created)


def command_identity_list(args) -> dict:
    room = resolve_room(args.room)
    load_room(room)
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        registry = require_identities(room, room_obj)
    return registry


def command_post(args) -> dict:
    room = resolve_room(args.room)
    room_obj = load_room(room)
    payload = build_payload(room, room_obj["settings"], args)
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        commit = load_commit(room, room_obj, require_sealed=True)
        result = do_post_locked(room, room_obj, commit, payload)
    return result


def command_result_get(args) -> dict:
    room = resolve_room(args.room)
    reader = validate_reader_id(args.reader)
    reply_to = require_nonempty(args.reply_to, "--reply-to")
    load_room(room)
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        commit = load_commit(room, room_obj, require_sealed=False)
        found = find_committed_event(room, room_obj, commit, reader, "result", "reply_to", reply_to)
    if found is None:
        return {"status": "absent"}
    position, _ = found
    return {"status": "committed", **position}


def position_matches(left: dict, right: dict) -> bool:
    return left.get("segment") == right.get("segment") and left.get("offset") == right.get("offset")


def validate_token_position(room: Path, room_obj: dict, commit: dict, position: dict) -> None:
    segment = position["segment"]
    offset = position["offset"]
    if segment < commit["earliest_segment"] or segment > commit["active_segment"]:
        fail("stale_ack", EXIT_STALE_ACK, "token position segment is outside the retained range")
    limit = segment_limit(room, commit, segment)
    if offset <= 0 or offset > limit:
        fail("stale_ack", EXIT_STALE_ACK, "token end offset is outside the committed range")
    path = segment_path(room, segment)
    _, event = read_event_ending_at(path, offset, room_obj["settings"]["event_max_bytes"])
    if event.get("seq") != position.get("seq") or event.get("id") != position.get("last_event_id"):
        fail("stale_ack", EXIT_STALE_ACK, "token end event does not match the committed log")


def decode_ack_token(token: str) -> dict:
    if not isinstance(token, str) or not token:
        fail("stale_ack", EXIT_STALE_ACK, "ack token is empty")
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeEncodeError, UnicodeDecodeError, json.JSONDecodeError):
        fail("stale_ack", EXIT_STALE_ACK, "ack token is not valid")
    if not isinstance(obj, dict) or obj.get("v") != 1:
        fail("stale_ack", EXIT_STALE_ACK, "ack token has an unsupported format")
    if not isinstance(obj.get("room_id"), str) or not isinstance(obj.get("reader"), str):
        fail("stale_ack", EXIT_STALE_ACK, "ack token has invalid room or reader fields")
    for key in ("base", "end"):
        pos = obj.get(key)
        if not isinstance(pos, dict):
            fail("stale_ack", EXIT_STALE_ACK, "ack token is missing " + key + " position")
        for field in ("segment", "offset", "seq"):
            if not isinstance(pos.get(field), int) or isinstance(pos.get(field), bool) or pos.get(field) < 0:
                fail("stale_ack", EXIT_STALE_ACK, "ack token " + key + " " + field + " is invalid")
        if "last_event_id" not in pos:
            fail("stale_ack", EXIT_STALE_ACK, "ack token " + key + " is missing last_event_id")
        if pos.get("last_event_id") is not None and not isinstance(pos.get("last_event_id"), str):
            fail("stale_ack", EXIT_STALE_ACK, "ack token " + key + " last_event_id is invalid")
    return obj


def command_read(args) -> dict:
    room = resolve_room(args.room)
    validate_reader_id(args.reader)
    limit = args.limit
    max_bytes = args.max_bytes
    if limit is not None and limit <= 0:
        fail("validation_error", EXIT_VALIDATION, "--limit must be positive")
    if max_bytes is not None and max_bytes <= 0:
        fail("validation_error", EXIT_VALIDATION, "--max-bytes must be positive")
    if args.start is not None:
        load_room(room)
        with StateLock(room, args.lock_timeout):
            room_obj = load_room(room)
            commit = load_commit(room, room_obj, require_sealed=True)
            if check_cursor_exists(room, args.reader):
                fail("cursor_error", EXIT_CURSOR, "reader already has a cursor; --start is only allowed on first initialization")
            start = resolve_start_position(room, room_obj, commit, args.start)
            write_cursor(room, args.reader, room_obj, start["segment"], start["offset"], start["seq"], start["last_event_id"])
    room_obj = load_room(room)
    settings = room_obj["settings"]
    cursor = load_cursor(room, args.reader)
    if cursor is None:
        fail("cursor_error", EXIT_CURSOR, "reader has no cursor; first read requires --start begin|end|<segment>:<offset>")
    commit = load_commit(room, room_obj, require_sealed=False)
    validate_cursor(room, room_obj, commit, cursor, args.reader)
    limit = args.limit if args.limit is not None else settings["read_default_limit"]
    max_bytes = args.max_bytes if args.max_bytes is not None else settings["read_default_max_bytes"]
    events = []
    total_bytes = 0
    segment = cursor["segment"]
    offset = cursor["offset"]
    start_position = position_dict(segment, offset, cursor["seq"], cursor["last_event_id"])
    end_position = dict(start_position)
    stop = False
    while not stop and segment <= commit["active_segment"]:
        if segment < commit["earliest_segment"]:
            fail("integrity_error", EXIT_INTEGRITY, "cursor segment is outside the retained range")
        path = segment_path(room, segment)
        if segment == commit["active_segment"]:
            segment_end = commit["offset"]
            if path.stat().st_size < segment_end:
                fail("integrity_error", EXIT_INTEGRITY, "active segment is shorter than commit offset")
        else:
            if not path.is_file():
                fail("integrity_error", EXIT_INTEGRITY, "segment file is missing: " + str(path))
            segment_end = path.stat().st_size
        if offset > segment_end:
            fail("integrity_error", EXIT_INTEGRITY, "cursor offset is beyond the segment end")
        if offset == segment_end:
            if segment < commit["active_segment"]:
                segment += 1
                offset = 0
                continue
            break
        with open(path, "rb") as handle:
            handle.seek(offset)
            while offset < segment_end:
                line_start = offset
                raw = handle.readline(min(settings["event_max_bytes"] + 1, segment_end - offset))
                if not raw:
                    fail("integrity_error", EXIT_INTEGRITY, "unexpected end of segment " + str(path))
                line_end = line_start + len(raw)
                if len(raw) > settings["event_max_bytes"]:
                    fail("integrity_error", EXIT_INTEGRITY, "event line exceeds event_max_bytes")
                if not raw.endswith(b"\n"):
                    fail("integrity_error", EXIT_INTEGRITY, "incomplete event line in committed log")
                event = parse_event_line(raw)
                if events and (len(events) >= limit or total_bytes + len(raw) > max_bytes):
                    stop = True
                    break
                events.append(event)
                total_bytes += len(raw)
                offset = line_end
                end_position = position_dict(segment, offset, event.get("seq"), event.get("id"))
                if len(events) >= limit:
                    stop = True
                    break
        if stop:
            break
        if offset == segment_end and segment < commit["active_segment"]:
            segment += 1
            offset = 0
            continue
        if segment == commit["active_segment"]:
            break
    if events:
        has_more = has_more_committed(room, room_obj, commit, end_position["segment"], end_position["offset"])
        token = encode_ack_token({
            "v": 1,
            "room_id": room_obj["room_id"],
            "reader": args.reader,
            "base": start_position,
            "end": end_position,
        })
    else:
        has_more = False
        token = None
    return {
        "room_id": room_obj["room_id"],
        "reader": args.reader,
        "batch": {"start": start_position, "end": end_position, "has_more": has_more},
        "events": events,
        "ack_token": token,
    }


def encode_ack_token(obj: dict) -> str:
    raw = jdump(obj).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def has_more_committed(room: Path, room_obj: dict, commit: dict, segment: int, offset: int) -> bool:
    if segment < commit["earliest_segment"] or segment > commit["active_segment"]:
        fail("integrity_error", EXIT_INTEGRITY, "position segment is outside the retained range")
    if segment == commit["active_segment"]:
        return offset < commit["offset"]
    path = segment_path(room, segment)
    if not path.is_file():
        fail("integrity_error", EXIT_INTEGRITY, "segment file is missing: " + str(path))
    if offset < path.stat().st_size:
        return True
    for later in range(segment + 1, commit["active_segment"] + 1):
        later_path = segment_path(room, later)
        if later == commit["active_segment"]:
            limit = commit["offset"]
        else:
            if not later_path.is_file():
                fail("integrity_error", EXIT_INTEGRITY, "segment file is missing: " + str(later_path))
            limit = later_path.stat().st_size
        if limit > 0:
            return True
    return False


def command_ack(args) -> dict:
    room = resolve_room(args.room)
    validate_reader_id(args.reader)
    token = decode_ack_token(args.token)
    if token["room_id"] != load_room(room)["room_id"]:
        fail("stale_ack", EXIT_STALE_ACK, "ack token room_id does not match this room")
    if token["reader"] != args.reader:
        fail("stale_ack", EXIT_STALE_ACK, "ack token reader does not match --reader")
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        commit = load_commit(room, room_obj, require_sealed=True)
        cursor = load_cursor(room, args.reader)
        if cursor is None:
            fail("cursor_error", EXIT_CURSOR, "reader has no cursor")
        validate_cursor(room, room_obj, commit, cursor, args.reader)
        current = position_dict(cursor["segment"], cursor["offset"], cursor["seq"], cursor["last_event_id"])
        base = token["base"]
        end = token["end"]
        current_pos = (current["segment"], current["offset"])
        base_pos = (base["segment"], base["offset"])
        end_pos = (end["segment"], end["offset"])
        if current_pos == end_pos:
            validate_token_position(room, room_obj, commit, end)
            return {"room_id": room_obj["room_id"], "reader": args.reader, "position": current, "already_committed": True}
        if current_pos != base_pos:
            fail("stale_ack", EXIT_STALE_ACK, "ack token base does not match the current cursor")
        if current["seq"] != base["seq"] or current["last_event_id"] != base["last_event_id"]:
            fail("stale_ack", EXIT_STALE_ACK, "ack token base metadata does not match the current cursor")
        if end_pos <= base_pos:
            fail("stale_ack", EXIT_STALE_ACK, "ack token end position is not after its base position")
        validate_token_position(room, room_obj, commit, end)
        write_cursor(room, args.reader, room_obj, end["segment"], end["offset"], end["seq"], end["last_event_id"])
        return {"room_id": room_obj["room_id"], "reader": args.reader, "position": end, "already_committed": False}


def command_tail(args) -> dict:
    room = resolve_room(args.room)
    if args.session is not None:
        validate_plain_name(args.session, "--session")
    if args.limit is None or args.limit <= 0:
        fail("validation_error", EXIT_VALIDATION, "--limit must be positive")
    load_room(room)
    with StateLock(room, args.lock_timeout):
        room_obj = load_room(room)
        commit = load_commit(room, room_obj, require_sealed=True)
        settings = room_obj["settings"]
        matches = []
        has_earlier = False
        for segment in range(commit["active_segment"], commit["earliest_segment"] - 1, -1):
            path = segment_path(room, segment)
            if segment == commit["active_segment"]:
                limit_offset = commit["offset"]
                if path.stat().st_size < limit_offset:
                    fail("integrity_error", EXIT_INTEGRITY, "active segment is shorter than commit offset")
            else:
                if not path.is_file():
                    fail("integrity_error", EXIT_INTEGRITY, "segment file is missing: " + str(path))
                limit_offset = path.stat().st_size
            if limit_offset <= 0:
                continue
            with open(path, "rb") as handle:
                data = handle.read(limit_offset)
            if len(data) != limit_offset:
                fail("integrity_error", EXIT_INTEGRITY, "segment is shorter than its committed range: " + str(path))
            records = []
            start = 0
            while start < len(data):
                end = data.find(b"\n", start)
                if end < 0:
                    fail("integrity_error", EXIT_INTEGRITY, "unterminated event line in segment " + str(path))
                records.append((start, end + 1))
                start = end + 1
            for line_start, line_end in reversed(records):
                event = parse_event_line(data[line_start:line_end])
                if args.session is not None and event.get("session") != args.session:
                    continue
                if args.intent is not None and not (event.get("type") == "message" and event.get("intent") == args.intent):
                    continue
                matches.append((segment, line_start, line_end, event))
                if len(matches) > args.limit:
                    has_earlier = True
                    break
            if has_earlier:
                break
        selected = list(reversed(matches[:args.limit]))
        events = []
        for segment, line_start, line_end, event in selected:
            events.append({
                "start": {"segment": segment, "offset": line_start},
                "end": {"segment": segment, "offset": line_end},
                "event": event,
            })
        return {"room_id": room_obj["room_id"], "events": events, "has_earlier": has_earlier}


def command_blob(args) -> None:
    room = resolve_room(args.room)
    load_room(room)
    if not re.match(r"^blobs/[0-9a-f]{64}$", args.ref):
        fail("validation_error", EXIT_VALIDATION, "--ref must be blobs/<64 lowercase hex digits>")
    path = room / args.ref
    if not path.is_file():
        fail("integrity_error", EXIT_INTEGRITY, "blob does not exist: " + str(path))
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()


class CliParser(argparse.ArgumentParser):
    def error(self, message):
        raise ChatError("validation_error", EXIT_VALIDATION, message)


def build_parser():
    parser = CliParser(prog="chat.py", description="JSONL group chat room tool (segments, cursors, ack, result dedupe, identities).")
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init", help="create a room and register the initial agent and user")
    init_parser.add_argument("--room", required=True, help="room directory")
    init_parser.add_argument("--name", help="optional room name")
    init_parser.add_argument("--agent", required=True, help="initial agent id; also its participant id")
    init_parser.add_argument("--reader", help="initial reader id; defaults to agent id")
    init_parser.add_argument("--session", help="initial session label; defaults to reader id")
    init_parser.add_argument("--user", default="user", help="user participant id; defaults to user")
    init_parser.add_argument("--lock-timeout", type=float, default=30.0)
    for key in DEFAULT_SETTINGS:
        init_parser.add_argument("--" + key.replace("_", "-"), dest=key, type=int, default=None, help="override room setting " + key)
    join_parser = subparsers.add_parser("join", help="register an agent and reader in an existing room")
    join_parser.add_argument("--room", required=True)
    join_parser.add_argument("--agent", required=True, help="agent id; also its participant id")
    join_parser.add_argument("--reader", help="reader id; defaults to agent id or the agent's only reader")
    join_parser.add_argument("--session", help="session label; defaults to reader id")
    join_parser.add_argument("--lock-timeout", type=float, default=30.0)
    post_parser = subparsers.add_parser("post", help="append an event")
    post_parser.add_argument("--room", required=True)
    post_parser.add_argument("--reader", required=True, help="producer reader id; stored as from_reader")
    post_parser.add_argument("--session", required=True, help="session label; @room only allowed for system events")
    post_parser.add_argument("--from", dest="from_participant", required=True, help="speaking participant id")
    post_parser.add_argument("--type", dest="event_type", default="message", choices=("message", "tool_call", "tool_result", "system"))
    post_parser.add_argument("--intent", choices=("context", "request", "result"), help="message intent; default context")
    post_parser.add_argument("--to", help="comma-separated participant ids; * allowed except on request")
    post_parser.add_argument("--target-reader", help="request-only exact executor reader id")
    post_parser.add_argument("--idempotency-key", help="request-only stable dispatch key scoped to the producer reader and room")
    post_parser.add_argument("--reply-to", help="related event id; required for result")
    post_parser.add_argument("--text", help="UTF-8 text; if omitted and stdin is not a TTY, read stdin")
    post_parser.add_argument("--text-format", choices=("markdown", "plain"), help="message text format; default markdown")
    post_parser.add_argument("--call-id", help="tool call correlation id")
    post_parser.add_argument("--tool", help="tool name")
    post_parser.add_argument("--args-json", help="tool_call args as a JSON object; if omitted and stdin is not a TTY, read stdin")
    post_parser.add_argument("--status", choices=("ok", "error", "timeout", "cancelled"), help="tool_result status")
    post_parser.add_argument("--duration-ms", type=int, help="tool_result duration in milliseconds")
    post_parser.add_argument("--event", help="system event name")
    post_parser.add_argument("--data-json", help="system event data as a JSON object")
    post_parser.add_argument("--meta-json", help="optional meta JSON object")
    post_parser.add_argument("--lock-timeout", type=float, default=30.0)
    read_parser = subparsers.add_parser("read", help="read a batch without advancing the cursor")
    read_parser.add_argument("--room", required=True)
    read_parser.add_argument("--reader", required=True)
    read_parser.add_argument("--start", help="begin|end|<segment>:<offset>; only on first initialization")
    read_parser.add_argument("--limit", type=int)
    read_parser.add_argument("--max-bytes", type=int)
    read_parser.add_argument("--lock-timeout", type=float, default=30.0)
    ack_parser = subparsers.add_parser("ack", help="commit a read batch cursor with its ack token")
    ack_parser.add_argument("--room", required=True)
    ack_parser.add_argument("--reader", required=True)
    ack_parser.add_argument("--token", required=True)
    ack_parser.add_argument("--lock-timeout", type=float, default=30.0)
    tail_parser = subparsers.add_parser("tail", help="view the last committed events without a cursor")
    tail_parser.add_argument("--room", required=True)
    tail_parser.add_argument("--limit", type=int, default=20)
    tail_parser.add_argument("--session")
    tail_parser.add_argument("--intent", choices=("context", "request", "result"))
    tail_parser.add_argument("--lock-timeout", type=float, default=30.0)
    result_parser = subparsers.add_parser("result", help="look up a committed result without changing a cursor")
    result_parser.add_argument("result_action", choices=("get",))
    result_parser.add_argument("--room", required=True)
    result_parser.add_argument("--reader", required=True, help="reader that would write the result")
    result_parser.add_argument("--reply-to", required=True, help="request event id")
    result_parser.add_argument("--lock-timeout", type=float, default=30.0)
    identity_parser = subparsers.add_parser("identity", help="inspect registered room identities")
    identity_parser.add_argument("identity_action", choices=("list",))
    identity_parser.add_argument("--room", required=True)
    identity_parser.add_argument("--lock-timeout", type=float, default=30.0)
    blob_parser = subparsers.add_parser("blob", help="read a referenced blob object")
    blob_parser.add_argument("--room", required=True)
    blob_parser.add_argument("blob_action", choices=("get",))
    blob_parser.add_argument("--ref", required=True)
    return parser


def emit_json(obj) -> None:
    sys.stdout.buffer.write((jdump(obj) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def emit_error(code: str, message: str) -> None:
    try:
        sys.stderr.buffer.write((jdump({"error": {"code": code, "message": message}}) + "\n").encode("utf-8"))
        sys.stderr.buffer.flush()
    except OSError:
        pass


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "init":
            result = command_init(args)
        elif args.command == "join":
            result = command_join(args)
        elif args.command == "post":
            result = command_post(args)
        elif args.command == "read":
            result = command_read(args)
        elif args.command == "ack":
            result = command_ack(args)
        elif args.command == "tail":
            result = command_tail(args)
        elif args.command == "result":
            result = command_result_get(args)
        elif args.command == "identity":
            result = command_identity_list(args)
        elif args.command == "blob":
            command_blob(args)
            return 0
        else:
            fail("validation_error", EXIT_VALIDATION, "unknown command")
        emit_json(result)
        return 0
    except ChatError as exc:
        emit_error(exc.code, exc.message)
        return exc.exit_code
    except BrokenPipeError:
        return 1
    except OSError as exc:
        if os.environ.get("JSONL_GROUPCHAT_DEBUG"):
            traceback.print_exc()
        emit_error("io_error", str(exc))
        return EXIT_IO
    except Exception as exc:
        if os.environ.get("JSONL_GROUPCHAT_DEBUG"):
            traceback.print_exc()
        emit_error("internal_error", str(exc))
        return EXIT_IO


if __name__ == "__main__":
    sys.exit(main())
