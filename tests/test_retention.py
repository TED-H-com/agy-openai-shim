import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agy"))
import retention  # noqa: E402

DAY = 86400


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "work"
        self.conv = {}
        for a in ("acct1", "acct2"):
            d = self.work / ".agy-pool" / a / retention.CONV_RELPATH
            d.mkdir(parents=True)
            self.conv[a] = d
        self.now = time.time()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("ANTIGRAVITY_CONVERSATION_RETENTION_DAYS", "ANTIGRAVITY_CONVERSATION_RETENTION_DRYRUN"):
            os.environ.pop(k, None)

    def mk(self, acct, name, age_days, size=100):
        p = self.conv[acct] / name
        p.write_bytes(b"x" * size)
        t = self.now - age_days * DAY
        os.utime(p, (t, t))
        return p

    def test_old_deleted_new_kept(self):
        old = self.mk("acct1", "old.db", 20, 100)
        new = self.mk("acct1", "new.db", 1)
        edge = self.mk("acct2", "edge.db", 13)
        r = retention.run_once(self.work, now=self.now)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(edge.exists())
        self.assertEqual((r["conversations"], r["files"], r["bytes"]), (1, 1, 100))
        self.assertEqual(r["accounts"]["acct1"]["bytes"], 100)
        self.assertEqual(r["accounts"]["acct2"]["files"], 0)

    def test_siblings_deleted_with_db(self):
        db = self.mk("acct1", "a.db", 30, 10)
        wal = self.mk("acct1", "a.db-wal", 30, 20)
        shm = self.mk("acct1", "a.db-shm", 29, 30)
        jr = self.mk("acct1", "a.db-journal", 40, 40)
        other = self.mk("acct1", "b.db-wal", 30, 5)  # orphan sibling: not touched
        r = retention.run_once(self.work, now=self.now)
        for p in (db, wal, shm, jr):
            self.assertFalse(p.exists(), p)
        self.assertTrue(other.exists())
        self.assertEqual((r["conversations"], r["files"], r["bytes"]), (1, 4, 100))

    def test_recent_wal_or_shm_prevents_deletion(self):
        db = self.mk("acct1", "a.db", 30)
        wal = self.mk("acct1", "a.db-wal", 0.01)
        db2 = self.mk("acct1", "b.db", 30)
        shm = self.mk("acct1", "b.db-shm", 2)
        r = retention.run_once(self.work, now=self.now)
        for p in (db, wal, db2, shm):
            self.assertTrue(p.exists(), p)
        self.assertEqual(r["files"], 0)
        self.assertEqual(r["skipped_recent"], 2)

    def test_open_file_prevents_deletion(self):
        db = self.mk("acct1", "a.db", 30)
        wal = self.mk("acct1", "a.db-wal", 30)  # old wal, but the wal is held open
        other = self.mk("acct1", "z.db", 30)
        with open(wal, "rb"):
            r = retention.run_once(self.work, now=self.now)
        self.assertTrue(db.exists() and wal.exists())
        self.assertFalse(other.exists())
        self.assertEqual(r["skipped_open"], 1)
        with open(db, "rb"):
            r = retention.run_once(self.work, now=self.now)
        self.assertTrue(db.exists() and wal.exists())
        retention.run_once(self.work, now=self.now)  # nothing open now
        self.assertFalse(db.exists() or wal.exists())

    def test_proc_unavailable_aborts_without_deleting(self):
        db = self.mk("acct1", "a.db", 30)
        with mock.patch.object(retention, "open_paths", return_value=None):
            r = retention.run_once(self.work, now=self.now)
        self.assertTrue(r.get("aborted"))
        self.assertTrue(db.exists())

    def test_disabled_when_zero_or_negative(self):
        db = self.mk("acct1", "a.db", 300)
        for v in ("0", "-5"):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_RETENTION_DAYS": v}):
                r = retention.run_once(self.work, now=self.now)
                self.assertFalse(r["enabled"])
                self.assertIsNone(retention.start_background(self.work))
            self.assertTrue(db.exists())

    def test_env_days_and_default(self):
        self.assertEqual(retention.retention_days(), 14)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_RETENTION_DAYS": "3"}):
            a = self.mk("acct1", "a.db", 5)
            b = self.mk("acct1", "b.db", 2)
            retention.run_once(self.work, now=self.now)
            self.assertFalse(a.exists())
            self.assertTrue(b.exists())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_RETENTION_DAYS": "junk"}):
            self.assertEqual(retention.retention_days(), 14)

    def test_dry_run_deletes_nothing(self):
        db = self.mk("acct1", "a.db", 30, 50)
        wal = self.mk("acct1", "a.db-wal", 30, 50)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_RETENTION_DRYRUN": "1"}):
            r = retention.run_once(self.work, now=self.now)
        self.assertTrue(r["dry_run"])
        self.assertTrue(db.exists() and wal.exists())
        self.assertEqual((r["conversations"], r["files"], r["bytes"]), (1, 2, 100))

    def test_nothing_outside_conversations_dir_touched(self):
        acct = self.work / ".agy-pool" / "acct1"
        outside = []
        for p in (acct / "old.db", acct / "home" / "old.db", acct / "home" / ".gemini" / "antigravity-cli" / "conversation_summaries.db",
                  self.work / "old.db", self.conv["acct1"] / "notes.txt", self.conv["acct1"] / "x.db.bak"):
            p.write_bytes(b"x")
            os.utime(p, (self.now - 99 * DAY,) * 2)
            outside.append(p)
        sub = self.conv["acct1"] / "sub"
        sub.mkdir()
        nested = sub / "n.db"
        nested.write_bytes(b"x")
        os.utime(nested, (self.now - 99 * DAY,) * 2)
        outside.append(nested)
        retention.run_once(self.work, now=self.now)
        for p in outside:
            self.assertTrue(p.exists(), p)

    def test_symlinks_not_followed(self):
        target = Path(self.tmp.name) / "precious.db"
        target.write_bytes(b"keep")
        os.utime(target, (self.now - 99 * DAY,) * 2)
        link = self.conv["acct1"] / "link.db"
        link.symlink_to(target)
        # a conversations dir that is a symlink out of the pool is ignored
        evil = Path(self.tmp.name) / "evil"
        evil.mkdir()
        victim = evil / "v.db"
        victim.write_bytes(b"keep")
        os.utime(victim, (self.now - 99 * DAY,) * 2)
        acct3 = self.work / ".agy-pool" / "acct3" / "home" / ".gemini" / "antigravity-cli"
        acct3.mkdir(parents=True)
        (acct3 / "conversations").symlink_to(evil)
        retention.run_once(self.work, now=self.now)
        self.assertTrue(link.is_symlink() and target.exists())
        self.assertTrue(victim.exists())

    def test_missing_pool_is_fine(self):
        r = retention.run_once(Path(self.tmp.name) / "nope", now=self.now)
        self.assertEqual(r["files"], 0)


if __name__ == "__main__":
    unittest.main()
