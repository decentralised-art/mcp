"""Local content-addressed artifacts and pre-broadcast records for contracts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile

from .artifacts import resolve_artifact_path
from .errors import ValidationError


def project() -> str:
    label = os.getenv("DCN_EVM_PROJECT", "").strip() or "local"
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", label):
        raise ValidationError("Invalid host project name.")
    return label


def _path(kind: str, digest: str):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValidationError(f"Expected a local {kind} ID.")
    scope = project()
    directory = "contracts" if scope == "local" else f"contracts/projects/{scope}"
    return resolve_artifact_path(f"{directory}/{kind}/{digest}.json")


def approval_path(digest: str):
    return _path("approvals", digest).with_suffix(".sig")


def install_approval(digest: str, signature: str):
    path = approval_path(digest)
    if not _create(path, signature.encode("ascii")):
        raise ValidationError("Approval already exists. Revoke explicitly before replacing it.")


def _bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _create(path, data: bytes) -> bool:
    """Atomic no-clobber publication. A racing sender never broadcasts twice."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(file.name, path)
            if os.name == "posix":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(file.name)


def pending_path(base_url: str, intent: dict):
    # Identical requests share a durable key until the proposal is saved locally.
    return _path("pending", hashlib.sha256(_bytes({"base_url": base_url, "intent": intent})).hexdigest())


def begin_request(base_url: str, intent: dict, key: str):
    marker = pending_path(base_url, intent)
    _create(marker, _bytes({"idempotency_key": key}))
    return marker, json.loads(marker.read_bytes())["idempotency_key"]


def save(kind: str, value: dict) -> tuple[str, str]:
    data = _bytes(value)
    digest = hashlib.sha256(data).hexdigest()
    path = _path(kind, digest)
    if not _create(path, data) and path.read_bytes() != data:
        raise ValidationError("Corrupt local EVM artifact.")
    return digest, str(path)


def load(kind: str, digest: str) -> dict:
    try:
        data = _path(kind, digest).read_bytes()
    except OSError as exc:
        raise ValidationError(f"Missing local {kind} record.") from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValidationError(f"Local {kind} record has changed.")
    return json.loads(data)


def claim(proposal_id: str, tx: dict) -> bool:
    return _create(_path("submitted", proposal_id), _bytes(tx))


def release_nonce_gap(proposal_id: str, reference: dict) -> bool:
    """Only the sender rejected before relay may release its own matching claim."""
    path = _path("submitted", proposal_id)
    try:
        if path.read_bytes() != _bytes(reference):
            return False
        path.unlink()
    except OSError:
        return False
    return True


def submitted(proposal_id: str) -> dict | None:
    try:
        return json.loads(_path("submitted", proposal_id).read_bytes())
    except FileNotFoundError:
        return None
