"""Regression tests for portable session IDs and read-only legacy recovery."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workplace_thinker import WorkplaceMemoryEngine


class SessionStorageTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def engine(self, sid=None, *, load=True):
        return WorkplaceMemoryEngine(
            session_id=sid, use_docthinker_core=False, memory_root=str(self.root), load_existing=load
        )

    def save(self, sid):
        engine = self.engine(sid)
        engine.update_org_structure({"people": [{"name": "测试成员"}]})
        return engine.session_dir

    def test_chinese_sessions_stay_separate_after_reopening(self):
        first = self.save("项目甲")
        second = self.engine("项目乙")
        self.assertNotEqual(first, second.session_dir)
        self.assertFalse(second.get_org_structure()["people"])
        second.persist_memory_folder()
        self.assertFalse(self.engine("项目乙").get_org_structure()["people"])
        self.assertEqual(self.engine("项目甲").get_org_structure()["people"][0]["name"], "测试成员")

    def test_portable_keys_do_not_alias_safe_names_or_case(self):
        ids = ["a/b", "a_b", "a b", "A B", "a b ", "../", ".", "default_session", "x" * 500]
        ids.append(self.engine("a/b").session_dir.name)
        folders = [self.engine(sid).session_dir for sid in ids]
        self.assertTrue(all(p.parent == self.root and p.is_dir() for p in folders))
        self.assertEqual(len(ids), len({p.name.lower() for p in folders}))
        self.assertNotEqual(self.engine().session_id, self.engine().session_id)

    def test_matching_legacy_recovery_is_read_only_and_clear_wins(self):
        legacy = self.root / "default_session"
        self.save("项目甲").rename(legacy)
        original = (legacy / "memory.json").read_bytes()
        for other in ("项目乙", "default_session"):
            self.assertFalse(self.engine(other).get_org_structure()["people"])
        owner = self.engine("项目甲")
        self.assertTrue(owner.get_org_structure()["people"])
        self.assertEqual(WorkplaceMemoryEngine.disk_sessions(self.root), {"项目甲": legacy})
        owner.persist_memory_folder()
        self.assertEqual(WorkplaceMemoryEngine.disk_sessions(self.root), {"项目甲": owner.session_dir})
        self.engine("项目甲", load=False).persist_memory_folder()
        self.assertFalse(self.engine("项目甲").get_org_structure()["people"])
        self.assertEqual((legacy / "memory.json").read_bytes(), original)

    def test_interrupted_first_save_keeps_verified_legacy_export_readable(self):
        legacy = self.root / "default_session"
        self.save("项目甲").rename(legacy)
        owner = self.engine("项目甲")
        replace = Path.replace

        def fail_before_commit(source, target):
            if target.name == "memory.json":
                raise OSError("simulated write failure")
            return replace(source, target)

        with patch.object(Path, "replace", fail_before_commit), self.assertRaises(OSError):
            owner.persist_memory_folder()
        self.assertEqual(list(owner.session_dir.iterdir()), [])
        self.assertTrue(self.engine("项目甲").get_org_structure()["people"])
        self.assertFalse(self.engine("项目乙").get_org_structure()["people"])
        self.assertEqual(WorkplaceMemoryEngine.disk_sessions(self.root), {"项目甲": legacy})

    def test_interrupted_manifest_after_clear_does_not_restore_legacy_memory(self):
        self.save("项目甲").rename(self.root / "default_session")
        empty = self.engine("项目甲", load=False)
        replace = Path.replace

        def fail_manifest(source, target):
            if target.name == "manifest.json":
                raise OSError("simulated manifest failure")
            return replace(source, target)

        with patch.object(Path, "replace", fail_manifest), self.assertRaises(OSError):
            empty.persist_memory_folder()
        self.assertFalse(self.engine("项目甲").get_org_structure()["people"])
        self.assertEqual(WorkplaceMemoryEngine.disk_sessions(self.root), {"项目甲": empty.session_dir})

    def test_legacy_export_and_manifest_must_agree(self):
        legacy = self.root / "default_session"
        self.save("项目甲").rename(legacy)
        (legacy / "manifest.json").write_text(json.dumps({"session_id": "项目乙"}))
        for sid in ("项目甲", "项目乙"):
            self.assertFalse(self.engine(sid).get_org_structure()["people"])
        self.assertEqual(WorkplaceMemoryEngine.disk_sessions(self.root), {})
        (legacy / "manifest.json").unlink()
        self.assertTrue(self.engine("项目甲").get_org_structure()["people"])
        memory = legacy / "memory.json"
        data = json.loads(memory.read_text(encoding="utf-8"))
        del data["session_id"]
        memory.write_text(json.dumps(data))
        self.assertFalse(self.engine("项目甲").get_org_structure()["people"])

    def test_session_api_uses_original_id_and_deduplicates(self):
        try:
            from fastapi.testclient import TestClient
            from workplace_thinker.api import active_sessions, app, get_or_create_session
        except ImportError:
            self.skipTest("Optional API dependencies not installed")
        self.save("项目甲")
        with patch.dict(os.environ, WORKPLACE_THINKER_MEMORY_ROOT=str(self.root)), patch.dict(
            active_sessions, clear=True
        ):
            client = TestClient(app)
            for source in ("disk", "active"):
                if source == "active":
                    get_or_create_session("项目甲")
                response = client.get("/api/v1/memory/sessions")
                self.assertEqual(response.status_code, 200)
                rows = response.json()["sessions"]
                self.assertEqual([(r["session_id"], r["source"]) for r in rows], [("项目甲", source)])
