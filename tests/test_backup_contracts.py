"""Disposable synthetic records only. Never read a configured wallet or home directory."""
import errno
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import backup_contracts as helper
from decentralised_art_mcp import contract_records as records


class OfflineBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.source = self.work / "source"
        self.snapshot = self.work / "copy"
        self.target = self.work / "new"
        scoped = patch.object(records, "project", return_value="sample")
        scoped.start()
        self.addCleanup(scoped.stop)
        self.proposal = {"prepared": {"id": "0x" + "12" * 32}, "intent": {"chain_id": 31337}}
        self.reference = {"id": self.proposal["prepared"]["id"], "tx_hash": "0x" + "34" * 32}
        with patch("decentralised_art_mcp.artifacts.artifact_root", return_value=self.source):
            self.identity, path = records.save("proposals", self.proposal)
            self.folder = Path(path).parents[1]
            self.assertTrue(records.claim(self.identity, self.reference))
            records.install_approval(self.identity, "0x" + "ef" * 65)
            for name in ("compiled", "compiler-inputs", "requests", "results"):
                records.save(name, {"synthetic": name})
        for name in ("accounts/key.json", "contracts/projects/other/results/other.json",
                     "contracts/projects/sample/unrelated/private.json"):
            file = self.source / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("out-of-scope fixture")

    def test_external_registry_prevents_replaying_a_valid_older_snapshot(self):
        registry = self.work / "registry"
        registry.mkdir(mode=0o700)
        older = helper.checkpointed("backup", self.source, self.snapshot, "sample", registry)
        with patch("decentralised_art_mcp.artifacts.artifact_root", return_value=self.source):
            records.save("requests", {"intent": "new durable intent"})
            records.begin_request("http://127.0.0.1:18787/chain/contracts", {"chain_id": 31337}, "a"*32)
        new_file = self.work / "new-copy"
        current = helper.checkpointed("backup", self.source, new_file, "sample", registry)
        self.assertNotEqual(current, older)
        with self.assertRaisesRegex(ValueError, "latest snapshot"):
            helper.checkpointed("restore", self.target, self.snapshot, "sample", registry, older)
        self.assertFalse(self.target.exists())
        helper.checkpointed("restore", self.target, new_file, "sample", registry, current)
        self.assertTrue(list((self.target / "contracts/projects/sample/pending").glob("*.json")))

    def snapshot_project(self):
        return helper.backup(self.source, self.snapshot, "sample")

    def test_roundtrip_preserves_no_resend_guard_but_never_restores_grants(self):
        sha = self.snapshot_project()
        manifest = json.loads(helper.verify(self.snapshot, "sample", sha))
        self.assertEqual(len(manifest["files"]), 7)
        self.assertIn(f"approvals/{self.identity}.sig", manifest["files"])
        for path in self.snapshot.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(b"out-of-scope fixture", path.read_bytes())
        helper.restore(self.snapshot, self.target, "sample", sha)
        with patch("decentralised_art_mcp.artifacts.artifact_root", return_value=self.target):
            self.assertEqual(records.load("proposals", self.identity), self.proposal)
            self.assertEqual(records.submitted(self.identity), self.reference)
            self.assertFalse(records.claim(self.identity, self.reference))
            self.assertFalse(records.approval_path(self.identity).exists())
        with self.assertRaises(FileExistsError):
            helper.restore(self.snapshot, self.target, "sample", sha)
        with self.assertRaises(FileExistsError):
            self.snapshot_project()

    def test_restore_refuses_existing_empty_or_active_root(self):
        sha = self.snapshot_project()
        self.target.mkdir()
        for target in (self.source, self.target):
            with self.assertRaises(FileExistsError):
                helper.restore(self.snapshot, target, "sample", sha)
        self.assertTrue((self.folder / "submitted" / f"{self.identity}.json").exists())

    def test_refuses_wrong_scope_hash_and_missing_guard(self):
        sha = self.snapshot_project()
        for project, expected in (("../sample", sha), ("other", sha), ("sample", "0" * 64)):
            with self.assertRaises(ValueError):
                helper.restore(self.snapshot, self.target, project, expected)
        (self.snapshot / "snapshot" / "submitted" / f"{self.identity}.json").unlink()
        with self.assertRaises(ValueError):
            helper.restore(self.snapshot, self.target, "sample", sha)
        self.assertFalse(self.target.exists())

    def test_no_follow_links_and_no_hardlinked_data(self):
        victim = self.source / "accounts/key.json"
        alias = self.folder / "results" / ("a" * 64 + ".json")
        alias.symlink_to(victim)
        with self.assertRaises(OSError):
            self.snapshot_project()
        self.assertFalse((self.snapshot / "snapshot").exists())
        alias.unlink()
        alias.hardlink_to(victim)
        with self.assertRaises(ValueError):
            helper.backup(self.source, self.work / "new-copy", "sample")
        sym = self.work / "alias"
        sym.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(OSError):
            helper.backup(sym, self.work / "another", "sample")

    def test_stopped_write_and_full_disk_never_publish_partial_state(self):
        sha = self.snapshot_project()
        save = helper._save
        def fail(path, data):
            save(path, data)
            raise OSError(errno.ENOSPC, "fixture")
        with patch.object(helper, "_save", side_effect=fail):
            with self.assertRaises(OSError):
                helper.restore(self.snapshot, self.target, "sample", sha)
        self.assertFalse((self.target / "contracts").exists())
        helper.restore(self.snapshot, self.work / "retry", "sample", sha)

    def test_moving_inputs_abort_snapshot(self):
        save = helper._save
        def changed(path, data):
            save(path, data)
            if path.parent.name == "results":
                body = b'{"changed":1}'
                (self.folder / "results" / (hashlib.sha256(body).hexdigest() + ".json")).write_bytes(body)
        with patch.object(helper, "_save", side_effect=changed):
            with self.assertRaises(ValueError):
                self.snapshot_project()
        self.assertFalse((self.snapshot / "snapshot").exists())

    def test_legacy_local_root(self):
        payload = b'{"legacy":true}'
        file = self.source / "contracts/compiled" / (hashlib.sha256(payload).hexdigest() + ".json")
        file.parent.mkdir()
        file.write_bytes(payload)
        sha = helper.backup(self.source, self.snapshot, "local")
        helper.restore(self.snapshot, self.target, "local", sha)
        self.assertEqual((self.target / file.relative_to(self.source)).read_bytes(), payload)
        self.assertFalse((self.target / "contracts/projects").exists())
