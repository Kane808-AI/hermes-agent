"""Dormant artifact-only receiver. No SQLite, runtime, registry, provider or process imports."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import threading

from hermes_platform.private_artifacts import ArtifactUnavailable, directory, read_file


SOURCE = "hermes-tui-desktop-artifact-v1"
MAX_BYTES = 4096
_UUID = re.compile(r"[0-9a-f]{32}")
_ID = re.compile(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{6}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_FIELDS = {"request_id", "generation", "store", "workspace", "device", "inode", "build",
           "owner", "project", "entity", "created_at", "deadline"}
_PACKET = {"version", "kind", "source", "build", "request_id", "generation", "publication_id",
           "captured_at", "expires_at", "status", "candidate"}


def shape(raw, fields):
    return type(raw) is dict and all(type(k) is str for k in raw) and set(raw) == fields


def integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**53 - 1


def path_text(value):
    return (type(value) is str and value.startswith("/") and len(value) <= 512
            and str(PurePosixPath(value)) == value and ".." not in value.split("/")
            and all(32 <= ord(c) < 127 and c != "\\" for c in value))


def matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _context(raw):
    if (not shape(raw, _FIELDS) or not matches(_UUID, raw["request_id"])
            or not all(integer(raw[k], 1) for k in ("generation", "device", "inode"))
            or not all(matches(_TOKEN, raw[k]) for k in ("build", "owner", "project", "entity"))
            or not all(path_text(raw[k]) for k in ("store", "workspace"))
            or not raw["store"].endswith("/state.db")
            or not integer(raw["created_at"]) or not integer(raw["deadline"])
            or not 0 < raw["deadline"] - raw["created_at"] <= 120_000):
        raise ArtifactUnavailable("Host context rejected")
    return tuple(sorted(raw.items()))


def locations(context):
    data = dict(context)
    root = Path(data["store"]).parent / "desktop" / "metadata-artifacts" / "agent-os-ide-item75"
    return root, root / data["request_id"]


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ArtifactUnavailable("JSON rejected")
        out[key] = value
    return out


def decode(data):
    if len(data) > MAX_BYTES:
        raise ArtifactUnavailable("Packet too large")
    return json.loads(data, object_pairs_hook=_pairs)


@dataclass(frozen=True, slots=True)
class PublicationReceipt:
    """Trusted in-memory handoff only. Payloads cannot construct a matching authority seal."""

    seal: object
    context: tuple
    root_identity: tuple
    folder_identity: tuple
    file_identity: tuple
    length: int
    sha256: str
    publication_id: str
    expires_at: int


def _valid_packet(raw, context, receipt, now):
    if not shape(raw, _PACKET):
        return False
    expected = dict(context)
    if (raw["version"] != 1 or type(raw["version"]) is not int or raw["kind"] != "workspace-candidate"
            or raw["source"] != SOURCE or raw["build"] != expected["build"]
            or raw["request_id"] != expected["request_id"] or type(raw["generation"]) is not int
            or raw["generation"] != expected["generation"] or raw["publication_id"] != receipt.publication_id
            or not matches(_UUID, raw["publication_id"])):
        return False
    start, end = raw["captured_at"], raw["expires_at"]
    if (not integer(start) or not integer(end) or not expected["created_at"] <= start <= now < end
            or not 0 < end - start <= 30_000 or end > expected["deadline"] or end != receipt.expires_at):
        return False
    candidate = raw["candidate"]
    if raw["status"] != "selected" or not shape(candidate, {"session_id", "profile", "cwd", "store"}):
        return False
    store = candidate["store"]
    return (matches(_ID, candidate["session_id"]) and candidate["profile"] == "default"
            and candidate["cwd"] == expected["workspace"]
            and shape(store, {"path", "device", "inode", "store_id", "application_id"})
            and store["path"] == expected["store"] and matches(_UUID, store["store_id"])
            and all(type(store[k]) is int and store[k] == expected[k] for k in ("device", "inode"))
            and type(store["application_id"]) is int and 0 < store["application_id"] < 2**31)


class ArtifactReceiver:
    """An approved local host owns this cursor. Constructing it is an assertion, not authentication."""

    def __init__(self, context, *, clock, monotonic):
        self.context = _context(context)
        self.clock, self.monotonic = clock, monotonic
        self.lock = threading.RLock()
        self.seal = object()
        self.active = True
        self.consumed, self._accepted = False, None
        self.last_wall = self.last_mono = self.anchor_wall = self.anchor_mono = None

    def now(self):
        with self.lock:
            wall, mono = self.clock(), self.monotonic()
            if (not integer(wall) or not integer(mono)
                    or (self.last_wall is not None and (wall < self.last_wall or mono < self.last_mono))):
                self.active = False
                raise ArtifactUnavailable("Clock rejected")
            if self.anchor_wall is None:
                self.anchor_wall, self.anchor_mono = wall, mono
            self.last_wall, self.last_mono = wall, mono
            return max(wall, self.anchor_wall + mono - self.anchor_mono)

    def current(self, context):
        data = dict(context)
        return self.active and self.context is context and data["created_at"] <= self.now() < data["deadline"]

    def replace(self, context):
        with self.lock:
            replacement = _context(context)
            if (dict(replacement)["generation"] <= dict(self.context)["generation"]
                    or dict(replacement)["request_id"] == dict(self.context)["request_id"]):
                raise ArtifactUnavailable("Replacement rejected")
            self.context, self.seal, self.active = replacement, object(), True
            self.consumed, self._accepted = False, None

    def revoke(self):
        """Trusted host notification retires authority, including a cached result and old receipts."""
        with self.lock:
            self.active, self.consumed, self._accepted = False, True, None
            self.seal = object()

    def receive(self, receipt):
        unavailable = {"status": "unavailable", "candidate": None}
        with self.lock:
            self._accepted = None
            if (type(receipt) is not PublicationReceipt or receipt.seal is not self.seal
                    or receipt.context is not self.context or self.consumed):
                return unavailable
            try:
                if not self.current(receipt.context):
                    return unavailable
                self.consumed = True  # One read attempt, including a rejected/tampered artifact.
                root, folder = locations(receipt.context)
                with directory(root, private=True) as root_fd, directory(folder, private=True) as folder_fd:
                    import os
                    if ((os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino) != receipt.root_identity
                            or (os.fstat(folder_fd).st_dev, os.fstat(folder_fd).st_ino) != receipt.folder_identity):
                        return unavailable
                    data, identity = read_file(folder_fd, "result.json", folder / "result.json")
                    if (identity != receipt.file_identity or len(data) != receipt.length
                            or hashlib.sha256(data).hexdigest() != receipt.sha256):
                        return unavailable
                    packet = decode(data)
                    if not _valid_packet(packet, receipt.context, receipt, self.now()):
                        return unavailable
                self._accepted = packet, receipt
                return self.current_result()
            except (OSError, ValueError, TypeError, RecursionError):
                return unavailable

    def current_result(self):
        """Reproject before every display/selection. No file I/O and no renewal of capture validity."""
        unavailable = {"status": "unavailable", "candidate": None}
        with self.lock:
            if self._accepted is None:
                return unavailable
            packet, receipt = self._accepted
            try:
                if not self.current(receipt.context) or not _valid_packet(packet, self.context, receipt, self.now()):
                    self._accepted = None
                    return unavailable
            except (ValueError, TypeError, RuntimeError):
                self._accepted = None
                return unavailable
            candidate = packet["candidate"]
            copied = None if candidate is None else {**candidate, "store": dict(candidate["store"])}
            return {"status": packet["status"], "candidate": copied}
