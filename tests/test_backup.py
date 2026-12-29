"""验证日常冷备只带一份一致的数据库副本。"""
import tarfile
from unittest import mock

from tests import fixtures
from tests.sizes import SmallTest
from labmon import backup, config, ephemeral, lease, service, store


class DatabaseArchiveTest(SmallTest):
    def test_make_filters_database_snapshots_and_live_sidecars(self):
        tmp = fixtures.isolated(self)
        root = store.db_path().parent
        store.append_events([{"t": 1, "kind": "config", "msg": "已提交"}])
        for suffix in ("-wal", "-shm"):
            self.assertTrue((root / (store.DB_NAME + suffix)).exists())
        for name in ("labmon.db.v1.bak", "labmon.db.bak", "labmon.db.stage", "sub/labmon.db-journal",
                     "labmon.db.tmp", "labmon.db.tmp123", "labmon.db.stage-1", "labmon.db.copy2",
                     "other.db-wal", "other.db-shm", "other.db.20261212.bak", "sub/other.db.bak", "sub/labmon.db.copy", "notes.bak"):
            path = root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"test")
        with mock.patch.dict(backup.DP.RUNNING, commit="test"):
            archive = backup.make(str(tmp))
        with tarfile.open(archive, "r:gz") as tf:
            self.assertCountEqual(tf.getnames(), ["manifest.json", "state/labmon.db", "state/notes.bak",
                                                  "state/sub/labmon.db-journal", "state/sub/other.db.bak", "state/sub/labmon.db.copy"])
            snapshot = tmp / store.DB_NAME
            snapshot.write_bytes(tf.extractfile("state/labmon.db").read())
        store.check_db_file(snapshot)
        self.assertEqual(store.stats(snapshot.parent)["rows"]["events"], 1)

    def test_database_prefix_in_user_state_survives_round_trip(self):
        tmp = fixtures.isolated(self)
        root = store.db_path().parent
        users = root / "overview/ephemeral/users"
        users.mkdir(parents=True, exist_ok=True)
        accounts = {"labmon.db.tmpuser": 100, "labmon.db.stage1": 200, "labmon.db.copy1": 300}
        for user, balance in accounts.items():
            ephemeral.save_colab(user, {"balance": balance})
        excluded = [root / "labmon.db.bak", root / "labmon.db.tmp"]
        for path in excluded:
            path.write_bytes(b"test")
        files = [users / "labmon.db.json", root / "labmon.db.jsonl", users / "labmon.db-test.json",
                 root / "labmon.db.tmpuser.json", root / "labmon.db.copy1.jsonl",
                 users / "labmon.db", users / "labmon.db.bak", users / "labmon.db.stage"]
        for path in files:
            path.write_bytes(b'{"ok":true}\n')
        expected = {path: path.read_bytes() for path in files}
        with mock.patch.dict(backup.DP.RUNNING, commit="test"):
            archive = backup.make(str(tmp))
        with tarfile.open(archive, "r:gz") as tf:
            for path in expected:
                self.assertIn(f"state/{path.relative_to(root).as_posix()}", tf.getnames())
            for path in excluded:
                self.assertNotIn(f"state/{path.name}", tf.getnames())
        with mock.patch.object(service, "installed", return_value=False):
            backup.restore(archive)
        for path, content in expected.items():
            self.assertEqual(path.read_bytes(), content)
        for user, balance in accounts.items():
            self.assertEqual(ephemeral.get_colab(user)["balance"], balance)
        for path in excluded:
            self.assertFalse(path.exists())

    def test_staging_prefix_does_not_hide_json_files(self):
        for prefix in ("labmon.db.tmpuser", "labmon.db.stage1", "labmon.db.copy1"):
            for suffix in (".json", ".jsonl"):
                self.assertFalse(store.is_db_file(prefix + suffix), prefix + suffix)

    def test_restore_filters_only_root_database_artifacts_in_old_archive(self):
        tmp = fixtures.isolated(self)
        root = store.db_path().parent
        archive = tmp / "old.tar.gz"
        source = tmp / "sample"
        source.write_bytes(b'{"t":1}')
        # 恢复后写主备记录会生成新的 labmon.db-wal，用其他库名检查旧附属文件未被复制。
        names = ("labmon.db.bak", "labmon.db.tmp", "other.db-wal")
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(source, "manifest.json")
            for name in names:
                tf.add(source, f"state/{name}")
                tf.add(source, f"state/sub/{name}")
        with mock.patch.object(service, "installed", return_value=False):
            backup.restore(archive)
        for name in names:
            self.assertFalse((root / name).exists())
            self.assertEqual((root / "sub" / name).read_bytes(), source.read_bytes())
            self.assertFalse(backup._is_root_db_file(f"sub\\{name}"))

    def test_snapshot_files_in_backup_and_old_archive(self):
        tmp = fixtures.isolated(self)
        root = store.db_path().parent
        private = ("overview/snapshot.owner.json", "overview/snapshot.lock", "overview/.snapshot.json.tmp",
                   "overview/.snapshot.owner.json.1234abcd.tmp", "overview/..snapshot.json.tmp.1234abcd.tmp")
        keep = ("overview/snapshot.json", "overview/removed_regs.json", "overview/notes.tmp",
                "sub/labmon.db.tmp", "sub/snapshot.owner.json", "overview/sub/snapshot.lock", "sub/.snapshot.json.tmp")
        old = tmp / "old.tar.gz"
        with tarfile.open(old, "w:gz") as tf:
            for name in private + keep:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"{}")
                tf.add(path, f"state/{name}")
            tf.add(root / "overview/snapshot.json", "manifest.json")
        with mock.patch.dict(backup.DP.RUNNING, commit="test"):
            archive = backup.make(str(tmp))
        with tarfile.open(archive, "r:gz") as tf:
            names = set(tf.getnames())
        with mock.patch.object(service, "installed", return_value=False):
            backup.restore(old)
        for name in private:
            self.assertNotIn(f"state/{name}", names)
            self.assertFalse((root / name).exists(), name)
        for name in keep:
            self.assertIn(f"state/{name}", names)
            self.assertEqual((root / name).read_bytes(), b"{}")

    def test_standby_refuses_pending_legacy_without_migrating_or_replacing_backup(self):
        tmp = fixtures.isolated(self, primary=False)
        root = store.db_path().parent
        dest = tmp / "archive.tar.gz"
        with mock.patch.dict(backup.DP.RUNNING, commit="test"):
            backup.make(dest)
        previous = dest.read_bytes()
        before = store.records_sig()
        for name in ("overview/events.jsonl", "overview/hostlog/h1.jsonl", "overview/usage/h1.jsonl",
                     "projects/p1/out/.labmon/history.jsonl"):
            with self.subTest(name=name):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'{"t":1}\n')
                with mock.patch.dict(backup.DP.RUNNING, commit="test"), self.assertRaisesRegex(config.ConfigError, "备用.*JSONL"):
                    backup.make(dest)
                self.assertEqual(path.read_bytes(), b'{"t":1}\n')
                self.assertEqual(list(path.parent.glob(path.name + "*")), [path])
                self.assertEqual(store.records_sig(), before)
                self.assertFalse(lease.primary())
                self.assertEqual(dest.read_bytes(), previous)
                self.assertFalse(dest.with_name(dest.name + ".tmp").exists())
                path.unlink()
