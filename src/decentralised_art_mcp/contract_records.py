"""Local content-addressed artifacts and pre-broadcast records for contracts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile

from .artifacts import resolve_artifact_path
from .errors import ValidationError


def _path(kind: str, digest: str):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValidationError(f"Expected a local {kind} ID.")
    return resolve_artifact_path(f"contracts/{kind}/{digest}.json")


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
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(file.name)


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
