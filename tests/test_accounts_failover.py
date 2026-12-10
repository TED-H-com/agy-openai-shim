import http.client
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agy"))
import accounts  # noqa: E402


class FailoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"ANTIGRAVITY_POOL_STATE_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.accts = [accounts.Account(n, Path(self.tmp.name) / n) for n in ("acct1", "acct2", "acct3")]

    def cooldown_left(self, name):
        with accounts._locked_state() as st:
            return st["accounts"][name]["cooldown_until"] - __import__("time").time()

    def test_classify_connection_errors(self):
        for exc in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError("x"),
                    ConnectionAbortedError("x"), EOFError("x"),
                    http.client.RemoteDisconnected("Remote end closed connection without response"),
                    OSError("[Errno 32] Broken pipe"), RuntimeError("Connection reset by peer"),
                    "unexpected EOF while reading"):
            self.assertEqual(accounts.classify_error(exc), "connection", repr(exc))

    def test_classify_unchanged(self):
        self.assertEqual(accounts.classify_error("401 unauthenticated"), "auth")
        self.assertEqual(accounts.classify_error("model is not supported for model x"), "auth")
        self.assertEqual(accounts.classify_error("429 quota"), "quota")
        self.assertEqual(accounts.classify_error(accounts.AgyTransientError("x")), "transient")
        self.assertIsNone(accounts.classify_error(RuntimeError("something else broke")))
        self.assertIsNone(accounts.classify_error(ValueError("bad request")))

    def test_broken_pipe_cooldown_600_and_failover_order(self):
        a2 = self.accts[1]
        exc = BrokenPipeError(32, "Broken pipe")
        kind = accounts.classify_error(exc)
        accounts.mark_failure(a2, kind, exc)
        left = self.cooldown_left("acct2")
        self.assertTrue(590 < left <= 600, left)
        # acct2 is skipped for the next requests; remaining accounts still served
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_POOL_STRATEGY": "fill_first"}):
            order = accounts.acquire_order(self.accts)
        self.assertEqual([a.name for a in order], ["acct1", "acct3"])

    def test_connection_cooldown_env_override(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_POOL_CONNECTION_COOLDOWN": "60"}):
            accounts.mark_failure(self.accts[0], "connection", "Broken pipe")
        self.assertTrue(50 < self.cooldown_left("acct1") <= 60)

    def test_auth_still_3600(self):
        accounts.mark_failure(self.accts[2], "auth", "not eligible for antigravity")
        self.assertTrue(3590 < self.cooldown_left("acct3") <= 3600)

    def test_other_and_transient_no_cooldown(self):
        accounts.mark_failure(self.accts[0], None, "weird")
        accounts.mark_failure(self.accts[1], "transient", "Antigravity transient error: x")
        self.assertLessEqual(self.cooldown_left("acct1"), 0)
        self.assertLessEqual(self.cooldown_left("acct2"), 0)

    def test_complete_with_pool_fails_over_within_request(self):
        import client  # noqa: E402  (agy/client.py)
        calls = []

        def fake(self_, account, **kw):
            calls.append(account.name)
            if account.name == "acct2":
                raise BrokenPipeError(32, "Broken pipe")
            if account.name == "acct3":
                raise RuntimeError("not eligible for antigravity")
            return "ok"

        c = client.AntigravityClient.__new__(client.AntigravityClient)
        with mock.patch.object(client.AntigravityClient, "_complete_on_account", fake):
            res = c._complete_with_pool(
                [self.accts[1], self.accts[2], self.accts[0]],
                {"stream": False, "resolved_model": "m"})
        self.assertEqual(res, "ok")
        self.assertEqual(calls, ["acct2", "acct3", "acct1"])  # same request, no 502
        self.assertTrue(590 < self.cooldown_left("acct2") <= 600)
        self.assertTrue(3590 < self.cooldown_left("acct3") <= 3600)


if __name__ == "__main__":
    unittest.main()
