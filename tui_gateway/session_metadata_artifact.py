"""Dormant opt-in producer publication. No arming, runtime registration, listener or DB open."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import uuid

from hermes_platform.private_artifacts import (
    ArtifactUnavailable, check_private, descriptor_path, directory, source_identity,
)
from tui_gateway.session_metadata_artifact_reader import (
    ArtifactReceiver, MAX_BYTES, PublicationReceipt, SOURCE, _context, decode, locations,
)


def _identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def _stamp(fd):
    info = check_private(fd)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _absent(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ArtifactUnavailable("Publication already exists")


def _source(context):
    from hermes_constants import _get_platform_default_hermes_home
    data = dict(context)
    if (os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
            or Path(data["store"]) != _get_platform_default_hermes_home() / "state.db"):
        raise ArtifactUnavailable("Source rejected")
    source_identity(data["store"], data["device"], data["inode"])
    with directory(data["workspace"]):
        pass


class _Claim:
    def __init__(self, receiver, fd, root_identity, folder_identity):
        self.receiver, self.context, self.fd = receiver, receiver.context, fd
        self.root_identity, self.folder_identity = root_identity, folder_identity
        self.stamp, self.used, self.receipt = _stamp(fd), False, None
        self.request_taken = False

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            os.close(fd)

    def capture_request(self):
        from hermes_state_session_metadata import CaptureRequest
        with self.receiver.lock:
            if self.used or self.request_taken or self.fd is None or not self.receiver.current(self.context):
                return None
            self.request_taken = True
            data = dict(self.context)
            return CaptureRequest(data["workspace"], data["deadline"], self._capture_now,
                                  data["store"], (data["device"], data["inode"]), data["request_id"], data["generation"])

    def _capture_now(self):
        with self.receiver.lock:
            if not self.receiver.current(self.context):
                raise ArtifactUnavailable("Capture retired")
            return self.receiver.now()

    def _check(self, root_fd, folder_fd):
        if (self.fd is None or _stamp(self.fd) != self.stamp
                or _identity(root_fd) != self.root_identity or _identity(folder_fd) != self.folder_identity):
            raise ArtifactUnavailable("Claim replaced")
        info = os.stat("claimed.json", dir_fd=folder_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != self.stamp[:2]:
            raise ArtifactUnavailable("Claim replaced")
        if not self.receiver.current(self.context):
            raise ArtifactUnavailable("Claim expired")
        _source(self.context)

    def _packet(self, captured, publication_id):
        from hermes_state_session_metadata import CapturedMetadata
        if type(captured) is not CapturedMetadata:
            raise ArtifactUnavailable("Capture unavailable")
        data = dict(self.context)
        if (not self.request_taken or captured.request_id != data["request_id"]
                or captured.generation != data["generation"] or captured.store != data["store"]
                or captured.identity != (data["device"], data["inode"])):
            raise ArtifactUnavailable("Capture request mismatch")
        now = self.receiver.now()
        if not data["created_at"] <= captured.observed_at <= now < captured.expires_at <= data["deadline"]:
            raise ArtifactUnavailable("Capture expired")
        session_id, profile, cwd = captured.candidate
        if cwd != data["workspace"] or profile != "default":
            raise ArtifactUnavailable("Capture scope rejected")
        candidate = {"session_id": session_id, "profile": profile, "cwd": cwd,
                     "store": {"path": data["store"], "device": data["device"], "inode": data["inode"],
                               "store_id": captured.store_id, "application_id": captured.application_id}}
        packet = {"version": 1, "kind": "workspace-candidate", "source": SOURCE, "build": data["build"],
                  "request_id": data["request_id"], "generation": data["generation"],
                  "publication_id": publication_id, "captured_at": captured.observed_at,
                  "expires_at": captured.expires_at, "status": "selected",
                  "candidate": candidate}
        encoded = json.dumps(packet, separators=(",", ":"), ensure_ascii=True).encode()
        if len(encoded) > MAX_BYTES:
            raise ArtifactUnavailable("Output cap exceeded")
        return encoded

    def publish(self, captured):
        with self.receiver.lock:
            if self.used:
                return None
            self.used = True
            try:
                publication = uuid.uuid4().hex
                payload = self._packet(captured, publication)
                root, folder = locations(self.context)
                with directory(root, private=True) as root_fd, directory(folder, private=True) as folder_fd:
                    self._check(root_fd, folder_fd)
                    _absent(folder_fd, "result.json")
                    name = ".result-" + publication
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=folder_fd)
                    try:
                        check_private(fd)
                        with os.fdopen(fd, "wb", closefd=False) as stream:
                            stream.write(payload)
                            stream.flush()
                            os.fsync(fd)
                        file_identity = _identity(fd)
                    finally:
                        os.close(fd)
                    self._check(root_fd, folder_fd)
                    _absent(folder_fd, "result.json")
                    os.rename(name, "result.json", src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
                    os.fsync(folder_fd)  # Strict: errors prevent receipt issuance, even with a visible result.
                    self._check(root_fd, folder_fd)
                    if self.receiver.now() >= captured.expires_at:
                        raise ArtifactUnavailable("Capture expired during publication")
                self.close()  # No receipt until file/directory checks AND descriptor close have succeeded.
                self.receipt = PublicationReceipt(self.receiver.seal, self.context, self.root_identity,
                                                  self.folder_identity, file_identity, len(payload),
                                                  hashlib.sha256(payload).hexdigest(), publication, captured.expires_at)
                return self.receipt
            except (OSError, ValueError, TypeError, RuntimeError, OverflowError, AttributeError):
                return None


def _claim(receiver):
    import fcntl
    if type(receiver) is not ArtifactReceiver or not receiver.current(receiver.context):
        raise ArtifactUnavailable("Host unavailable")
    _source(receiver.context)
    root, folder = locations(receiver.context)
    fd, complete = None, False
    try:
        with directory(root, private=True) as root_fd, directory(folder, private=True) as folder_fd:
            _absent(folder_fd, "claimed.json")
            _absent(folder_fd, "result.json")
            fd = os.open("grant.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder_fd)
            before = _stamp(fd)
            if before[2] > MAX_BYTES or descriptor_path(fd) != str(folder / "grant.json"):
                raise ArtifactUnavailable("Grant rejected")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            payload = os.read(fd, MAX_BYTES + 1)
            if _context(decode(payload)) != receiver.context or _stamp(fd) != before:
                raise ArtifactUnavailable("Grant changed")
            linked = os.stat("grant.json", dir_fd=folder_fd, follow_symlinks=False)
            if (linked.st_dev, linked.st_ino) != before[:2]:
                raise ArtifactUnavailable("Grant changed")
            os.rename("grant.json", "claimed.json", src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
            attempt = _Claim(receiver, fd, _identity(root_fd), _identity(folder_fd))
        complete = True
        return attempt
    finally:
        if not complete and fd is not None:
            os.close(fd)


@contextmanager
def claim(receiver):
    """Only an explicitly supplied approved host can request a claim. Never scans or creates a grant."""
    if type(receiver) is not ArtifactReceiver:
        yield None
        return
    try:
        with receiver.lock:
            attempt = _claim(receiver)
    except (OSError, ValueError, TypeError, RecursionError, AttributeError):
        yield None
        return
    try:
        yield attempt
    finally:
        try:
            attempt.close()
        except OSError:
            attempt.receipt = None  # Export cleanup cannot turn committed persistence into a failed operation.


def producer_row_writer(db, attempt):
    """Opt-in gateway seam. Ordinary producer arguments go straight to its existing writer, never the exporter."""
    def write(session_id, source, **kwargs):
        request = None
        if type(attempt) is _Claim and source in ("tui", "desktop") and kwargs.get("profile_name") == "default":
            try:
                request = attempt.capture_request()
            except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
                request = None  # Export setup has no authority to fail ordinary persistence.
        if request is None:
            return db.create_session(session_id, source, **kwargs)
        captured = db._create_session_with_metadata(session_id, source, metadata_request=request, **kwargs)
        attempt.publish(captured)
        return session_id
    return write
