"""Run with: python3 -m unittest discover tests"""
import importlib.machinery
import importlib.util
import pathlib
import socket
import subprocess
import sys
import threading
import types
import unittest
from unittest import mock

try:
    import redis  # noqa: F401
except ImportError:
    sys.modules["redis"] = types.SimpleNamespace(RedisError=type("RedisError", (Exception,), {}))

SCRIPT = pathlib.Path(__file__).parent.parent / "files" / "rolling-restart"
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("rolling_restart", str(SCRIPT))
rr = importlib.util.module_from_spec(importlib.util.spec_from_loader("rolling_restart", loader))
loader.exec_module(rr)

REFRESHED = "2026-12-26 03:41:41 -0800"
REFRESHED_EPOCH = 1798285301


class FakeRedis:
    def __init__(self, **data):
        self.data = data

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def eval(self, _script, _numkeys, key, token):
        if self.data.get(key) == token:
            del self.data[key]


class RunTest(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis(mgrep_dict_refresh_stamp=REFRESHED)
        self.lock_redis = FakeRedis()
        self.status = ("active", REFRESHED_EPOCH - 60)
        self.answering = {"localhost", "peer"}
        self.restarts = 0
        self.restart_error = None
        for name, fake in {
            "log": lambda msg: None,
            "service_status": lambda service: self.status,
            "mgrep_answers": lambda host, port: host in self.answering,
        }.items():
            self.patch(rr, name, fake)
        self.patch(rr.subprocess, "run", self.fake_restart)
        self.patch(rr.time, "sleep", lambda s: None)

    def patch(self, target, name, fake):
        patcher = mock.patch.object(target, name, fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_restart(self, cmd, **_kwargs):
        self.assertEqual(cmd, ["systemctl", "restart", "mgrep.service"])
        self.assertIn(rr.LOCK_KEY, self.lock_redis.data)
        self.restarts += 1
        if self.restart_error:
            raise self.restart_error
        self.status = ("active", REFRESHED_EPOCH + 60)

    def run_script(self, *argv):
        rr.run(self.redis, self.lock_redis, rr.parse_args(["-P", "peer", *argv]))

    def assert_result(self, restarts, locked=False):
        self.assertEqual(self.restarts, restarts)
        self.assertEqual(rr.LOCK_KEY in self.lock_redis.data, locked)
        self.assertNotIn(rr.LOCK_KEY, self.redis.data)

    def test_restarts_once_when_dictionary_is_newer(self):
        self.run_script()
        self.run_script()
        self.assert_result(restarts=1)

    def test_current_dictionary(self):
        self.status = ("active", REFRESHED_EPOCH + 1)
        self.run_script()
        self.assert_result(restarts=0)

    def test_force_restarts_with_current_dictionary(self):
        self.status = ("active", REFRESHED_EPOCH + 1)
        self.run_script("--force")
        self.assert_result(restarts=1)

    def test_old_restart_stamp_is_ignored(self):
        self.redis.data["last_mgrep_restart_stamp"] = "2025-09-09 03:45:01"
        self.run_script()
        self.assert_result(restarts=1)

    def test_no_refresh_stamp(self):
        self.redis.data.clear()
        self.run_script()
        self.assert_result(restarts=0)

    def test_starting_or_stopping_service_is_left_alone(self):
        for state in ("activating", "deactivating"):
            self.status = (state, REFRESHED_EPOCH - 60)
            self.run_script()
        self.assert_result(restarts=0)

    def test_stopped_service_is_started_after_a_dictionary_update(self):
        # How mgrep ends up when it couldn't load the previous dictionary
        self.status = ("inactive", REFRESHED_EPOCH - 60)
        self.answering = {"peer"}
        with self.assertRaisesRegex(rr.RestartError, "doesn't answer"):
            self.run_script()  # the fake mgrep never answers; it was started, though
        self.assert_result(restarts=1, locked=True)

    def test_stopped_service_is_left_alone_without_a_new_dictionary(self):
        self.status = ("inactive", REFRESHED_EPOCH + 1)
        self.run_script()
        self.assert_result(restarts=0)

    def test_service_never_started_since_boot(self):
        self.status = ("inactive", None)
        self.run_script()
        self.assert_result(restarts=1)

    def test_failed_service_is_restarted_even_with_current_dictionary(self):
        self.status = ("failed", REFRESHED_EPOCH + 1)
        self.run_script()
        self.assert_result(restarts=1)

    def test_lock_held_by_other_node(self):
        self.lock_redis.data[rr.LOCK_KEY] = "other"
        self.run_script()
        self.assert_result(restarts=0, locked=True)
        self.assertEqual(self.lock_redis.data[rr.LOCK_KEY], "other")

    def test_peer_down(self):
        self.answering = {"localhost"}
        self.run_script()
        self.run_script("--force")
        self.assert_result(restarts=0)

    def test_peer_down_but_local_mgrep_is_not_serving_either(self):
        self.answering = set()
        with self.assertRaisesRegex(rr.RestartError, "doesn't answer"):
            self.run_script()
        self.assert_result(restarts=1, locked=True)

    def test_peer_down_and_local_mgrep_slow(self):
        replies = iter([False, True])
        self.patch(rr, "mgrep_answers", lambda host, port: host == "localhost" and next(replies))
        self.run_script()
        self.assert_result(restarts=0)

    def test_failed_restart_keeps_lock(self):
        self.restart_error = subprocess.CalledProcessError(1, "systemctl", stderr="boom")
        with self.assertRaisesRegex(rr.RestartError, "boom"):
            self.run_script()
        self.assert_result(restarts=1, locked=True)

    def test_unreadable_refresh_stamp(self):
        self.redis.data["mgrep_dict_refresh_stamp"] = "2025-09-09 03:45:01"
        with self.assertRaisesRegex(rr.RestartError, "2025-09-09"):
            self.run_script()
        self.assert_result(restarts=0)


class HelpersTest(unittest.TestCase):
    def test_parse_stamp(self):
        self.assertEqual(rr.parse_stamp(REFRESHED), REFRESHED_EPOCH)
        self.assertEqual(rr.parse_stamp(str(REFRESHED_EPOCH)), REFRESHED_EPOCH)

    def test_service_status(self):
        for out, expected in {
            "ActiveState=active\nInactiveExitTimestamp=Sun 2026-12-27 03:21:55.500000 UTC\n":
                ("active", 1798341715.5),
            "ActiveState=inactive\nInactiveExitTimestamp=\n": ("inactive", None),
            "ActiveState=inactive\nInactiveExitTimestamp=n/a\n": ("inactive", None),  # systemd 249
        }.items():
            with mock.patch.object(rr.subprocess, "run", return_value=mock.Mock(stdout=out)):
                self.assertEqual(rr.service_status("mgrep.service"), expected)

    def answers(self, *chunks, hang=False):
        """mgrep_answers() against a server that sends these chunks, then closes or hangs"""
        done = threading.Event()
        with socket.create_server(("127.0.0.1", 0)) as server:
            def serve():
                conn, _ = server.accept()
                with conn:
                    conn.recv(100)
                    for chunk in chunks:
                        conn.sendall(chunk)
                    if hang:
                        done.wait(5)
            thread = threading.Thread(target=serve)
            thread.start()
            try:
                return rr.mgrep_answers("127.0.0.1", server.getsockname()[1], timeout=0.5)
            finally:
                done.set()
                thread.join()

    def test_mgrep_answers(self):
        self.assertTrue(self.answers(b"mgrep\n4\n\n"))
        self.assertTrue(self.answers(b"mgrep\n", b"4\n1\t1\t4\tINIT\n", b"\n", hang=True))
        self.assertFalse(self.answers(b"mgrep\n4\n"))
        self.assertFalse(self.answers(b"HTTP/1.1 400\r\n\n\n"))
        self.assertFalse(self.answers(hang=True))

    def test_mgrep_answers_nothing_listening(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        self.assertFalse(rr.mgrep_answers("127.0.0.1", port, timeout=0.5))


if __name__ == "__main__":
    unittest.main()
