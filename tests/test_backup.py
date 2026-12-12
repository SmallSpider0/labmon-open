"""验证日常冷备只带一份一致的数据库副本。"""
import tarfile
from unittest import mock

from tests import fixtures
from tests.sizes import SmallTest
from labmon import backup, config, lease, service, store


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
            self.assertCountEqual(tf.getnames(), ["manifest.json", "state/labmon.db", "state/notes.bak"])
            snapshot = tmp / store.DB_NAME
            snapshot.write_bytes(tf.extractfile("state/labmon.db").read())
        store.check_db_file(snapshot)
        self.assertEqual(store.stats(snapshot.parent)["rows"]["events"], 1)

    def test_database_prefix_in_user_state_survives_round_trip(self):
        tmp = fixtures.isolated(self)
        root = store.db_path().parent
        users = root / "overview/ephemeral/users"
        users.mkdir(parents=True)
        files = [users / "labmon.db.json", root / "labmon.db.jsonl", users / "labmon.db-test.json"]
        for path in files:
            path.write_bytes(b'{"ok":true}\n')
        with mock.patch.dict(backup.DP.RUNNING, commit="test"):
            archive = backup.make(str(tmp))
        with tarfile.open(archive, "r:gz") as tf:
            for path in files:
                self.assertIn(f"state/{path.relative_to(root).as_posix()}", tf.getnames())
        with mock.patch.object(service, "installed", return_value=False):
            backup.restore(archive)
        for path in files:
            self.assertEqual(path.read_bytes(), b'{"ok":true}\n')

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
