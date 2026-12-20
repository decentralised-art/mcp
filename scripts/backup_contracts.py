#!/usr/bin/env python3
"""Offline, single-project MCP EVM snapshots. No default paths, wallet loading or RPC."""
from __future__ import annotations

import argparse
import hashlib
import fcntl
import json
import os
import re
import stat
from contextlib import contextmanager, ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

KINDS = ("pending", "proposals", "submitted", "approvals", "requests", "compiled", "compiler-inputs", "results")
VERSION = 1
MAX_RECORD = 128 * 1024 * 1024


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _scope(project: str) -> Path:
    _check(bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", project)), "Invalid project")
    return Path("contracts") if project == "local" else Path("contracts/projects") / project


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _directory(path: Path):
    # Traverse components with openat, never following an operator-supplied link.
    _check(path.is_absolute() and ".." not in path.parts, "Use absolute paths without traversal")
    with ExitStack() as stack:
        fd = None
        for part in path.parts:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _read(fd: int, name: str) -> bytes:
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
        info = os.fstat(f.fileno())
        _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected regular record with a single link")
        _check(info.st_size <= MAX_RECORD, "Oversized record")
        data = f.read(MAX_RECORD + 1)
        _check(len(data) == info.st_size, "Record changed during capture")
        return data


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _inventory(directory: Path, project: str, dest: Path | None = None, *, restoring=False) -> bytes:
    hashes, proposals, submitted, approvals = {}, {}, {}, set()
    with _directory(directory) as scope:
        entries = set(os.listdir(scope))
        for kind in KINDS:
            if kind not in entries:
                continue
            with _directory(directory / kind) as folder:
                for name in sorted(os.listdir(folder)):
                    ext = ".sig" if kind == "approvals" else ".json"
                    identity = name.removesuffix(ext)
                    _check(name.endswith(ext) and bool(re.fullmatch("[0-9a-f]{64}", identity)),
                           "Unexpected record name or active writer")
                    data = _read(folder, name)
                    sha = _digest(data)
                    if kind == "approvals":
                        _check(bool(re.fullmatch(rb"0x[0-9a-fA-F]{130}", data)), "Malformed approval evidence")
                        approvals.add(identity)
                    else:
                        value = json.loads(data)
                        _check(isinstance(value, dict), "Invalid JSON record")
                        if kind == "pending":
                            _check(set(value) == {"idempotency_key"} and
                                   bool(re.fullmatch("[0-9a-f]{32}", value["idempotency_key"])),
                                   "Invalid recovery key")
                        elif kind == "submitted":
                            _check(set(value) == {"id", "tx_hash"} and
                                   all(isinstance(v, str) and re.fullmatch(r"0x[a-fA-F0-9]{64}", v)
                                       for v in value.values()),
                                   "Invalid submission guard")
                            submitted[identity] = value["id"]
                        else:
                            _check(sha == identity, "Content-addressed record mismatch")
                            if kind == "proposals":
                                proposals[identity] = value["prepared"]["id"]
                    hashes[f"{kind}/{name}"] = sha
                    if dest is not None and not (restoring and kind == "approvals"):
                        _save(dest / kind / name, data)
    _check(bool(hashes), "No project records found")
    _check(approvals <= proposals.keys() and all(proposals.get(k) == v for k, v in submitted.items()),
           "Missing or inconsistent proposal for approval or submission")
    return json.dumps({"version": VERSION, "project": project, "files": hashes},
                      sort_keys=True, separators=(",", ":")).encode()


@contextmanager
def _new_output(source: Path, target: Path, name: str):
    _check(not target.is_relative_to(source) and not source.is_relative_to(target),
           "Keep snapshots and artifact roots separate")
    _check(target.name not in ("", ".", ".."), "Expected new target directory")
    with _directory(target.parent) as parent:
        # Atomic exclusive reservation. Even an empty existing directory is refused.
        os.mkdir(target.name, 0o700, dir_fd=parent)
        with TemporaryDirectory(dir=target, prefix=".incomplete-") as tmp:
            stage = Path(tmp) / name
            stage.mkdir(mode=0o700)
            yield stage
            for folder, _, _ in os.walk(stage, topdown=False):
                with _directory(Path(folder)) as fd:
                    os.fsync(fd)
            os.rename(stage, target / name)
            with _directory(target) as fd:
                os.fsync(fd)
            os.fsync(parent)


def backup(root: Path, snapshot: Path, project: str) -> str:
    source = root / _scope(project)
    with _new_output(root, snapshot, "snapshot") as stage:
        before = _inventory(source, project, stage)
        _check(before == _inventory(source, project), "Project changed during backup")
        _check(before == _inventory(stage, project), "Backup verification failed")
        _save(stage / "manifest.json", before)
    return _digest(before)


def verify(snapshot: Path, project: str, expected: str) -> bytes:
    _scope(project)
    source = snapshot / "snapshot"
    with _directory(source) as folder:
        manifest = _read(folder, "manifest.json")
    _check(_digest(manifest) == expected, "Snapshot fingerprint mismatch")
    _check(_inventory(source, project) == manifest, "Wrong project or damaged snapshot")
    return manifest


def restore(snapshot: Path, root: Path, project: str, expected: str) -> None:
    manifest = verify(snapshot, project, expected)
    with _new_output(snapshot, root, "contracts") as stage:
        target = stage / _scope(project).relative_to("contracts")
        copied = _inventory(snapshot / "snapshot", project, target, restoring=True)
        _check(copied == manifest, "Snapshot changed during restore")
        # No grants can come back to life after revocation or a lost send response.
        audit = json.loads(manifest)
        audit["files"] = {k: v for k, v in audit["files"].items() if not k.startswith("approvals/")}
        _check(json.loads(_inventory(target, project)) == audit, "Restored state failed verification")


@contextmanager
def latest_checkpoint(directory: Path, project: str):
    """The registry survives rollback of either a snapshot or an MCP root."""
    _scope(project)
    with _directory(directory) as fd:
        name = f"latest-{project}.json"
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        with os.fdopen(os.open(name + ".lock", flags, 0o600, dir_fd=fd), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                current = json.loads(_read(fd, name))
                _check(current["project"] == project, "Unexpected registry")
            except FileNotFoundError:
                current = {"project": project, "sequence": 0, "sha256": None}

            def publish(digest):
                data = json.dumps({"project": project, "sequence": current["sequence"] + 1,
                                   "sha256": digest}).encode()
                tmp = name + "." + os.urandom(12).hex()
                _save(directory / tmp, data)
                os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)

            yield current["sha256"], publish


def checkpointed(action, root, snapshot, project, registry, expected=None):
    for path in (root, snapshot):
        _check(not registry.is_relative_to(path) and not path.is_relative_to(registry),
               "Use a separate protected registry")
    with latest_checkpoint(registry, project) as (pinned, publish):
        if action == "backup":
            fingerprint = backup(root, snapshot, project)
            publish(fingerprint)
            return fingerprint
        _check(action == "restore" and pinned and expected == pinned, "Restore requires the latest snapshot")
        restore(snapshot, root, project, expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("backup", "verify", "restore"):
        command = commands.add_parser(action)
        command.add_argument("--project", required=True)
        command.add_argument("--snapshot", type=Path, required=True)
        if action != "verify":
            command.add_argument("--offline", action="store_true", required=True, help="Confirm writers stopped")
            command.add_argument("--root", type=Path, required=True)
            command.add_argument("--registry", type=Path, required=True)
        if action != "backup":
            command.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.action == "backup":
            print(checkpointed("backup", args.root, args.snapshot, args.project, args.registry))
        elif args.action == "verify":
            verify(args.snapshot, args.project, args.sha256)
            print("Verified")
        else:
            checkpointed("restore", args.root, args.snapshot, args.project, args.registry, args.sha256)
            print("Restored without active approvals. Reconcile all proposals before enabling signing.")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Operation failed ({type(exc).__name__}). Check the offline procedure in BACKUP.md.\n")


if __name__ == "__main__":
    main()
