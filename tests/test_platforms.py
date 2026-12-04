import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from sprite import platforms
from sprite.desktop import ApiError, DesktopService


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.state_patch = patch.object(platforms, "STATE_DIR", self.state)
        self.state_patch.start()
        real_scan = platforms.platform_processes
        self.scan_patch = patch.object(platforms, "platform_processes", side_effect=lambda: [
            p for p in real_scan() if Path(p["root"]).is_relative_to(self.base)])
        self.scan_patch.start()
        self.roots = [self.make_project("dev"), self.make_project("release")]
        self.managers = [platforms.PlatformManager(root, lambda: {"llm": {"api_key": "fixture"}}) for root in self.roots]
        self.owned = []

    def make_project(self, name):
        root = self.base / name
        (root / "sprite").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "sprite/config.py").touch()
        (root / "data/credential.json").write_text("{}")
        source = Path(__file__).resolve().parents[1]
        script = f'''import sys, signal
from pathlib import Path
sys.path.insert(0, {str(source)!r})
from sprite import platforms
platforms.STATE_DIR = Path({str(self.state)!r})
original_scan = platforms.platform_processes
platforms.platform_processes = lambda: [p for p in original_scan() if Path(p["root"]).is_relative_to(Path({str(self.base)!r}))]
root = Path(__file__).resolve().parent
if (root / "fail-before-ready").exists():
    raise SystemExit(3)
platform = platforms.command_platform(sys.argv[1])
try:
    handles = platforms.acquire_platform_locks(platform, root)
except platforms.AlreadyRunning:
    raise SystemExit(4)
if (root / "ignore-interrupt").exists():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
platforms.report_state(platform, "running", "Offline fixture running")
with (root / (platform + "-starts")).open("a") as output:
    output.write(str(__import__("os").getpid()) + "\\n")
try:
    while True:
        signal.pause()
except KeyboardInterrupt:
    platforms.report_state(platform, "stopped", "Offline fixture stopped")
finally:
    for handle in handles:
        handle.close()
'''
        (root / "main.py").write_text(script)
        return root

    def tearDown(self):
        children = self.owned + [child for m in self.managers for child, _ in m.children.values()]
        for child in children:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        self.scan_patch.stop()
        self.state_patch.stop()
        self.temp.cleanup()

    def row(self, platform="qq", manager=0):
        return next(r for r in self.managers[manager].status()["items"] if r["id"] == platform)

    def wait(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("fixture process state timed out")

    def test_concurrent_clicks_across_projects_start_one_process(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda i: self.managers[i % 2].start("qq"), range(20)))
        self.wait(lambda: self.row()["state"] == "running")
        self.assertEqual(len(self.row()["pids"]), 1)
        starts = sum(len((root / "qq-starts").read_text().splitlines()) for root in self.roots if (root / "qq-starts").exists())
        self.assertEqual(starts, 1)
        self.assertEqual(self.row()["pids"], self.row(manager=1)["pids"])

    def test_qq_and_bilibili_have_independent_single_instances(self):
        self.managers[0].start("qq")
        self.managers[0].start("bilibili", True)
        self.wait(lambda: self.row()["state"] == self.row("bilibili")["state"] == "running")
        self.assertNotEqual(self.row()["pids"], self.row("bilibili")["pids"])
        child = self.managers[0].children["bilibili"][0]
        self.assertEqual(child.args[-3:], ["watch", "--once", "--dry-run"])
        self.assertFalse(self.row()["can_start"])

    def test_live_bilibili_requires_explicit_dry_run_false(self):
        self.managers[0].start("bilibili", False)
        child = self.managers[0].children["bilibili"][0]
        self.assertEqual(child.args[-2:], ["watch", "--once"])
        self.assertNotIn("--dry-run", child.args)

    def test_external_cli_is_discovered_and_blocks_gui(self):
        child = subprocess.Popen([sys.executable, str(self.roots[1] / "main.py"), "qq"], cwd=self.roots[1],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.owned.append(child)
        self.wait(lambda: self.row()["state"] == "running")
        self.managers[0].start("qq")
        self.assertEqual(self.row()["pids"], [child.pid])
        self.assertEqual(self.managers[0].children, {})
        second = subprocess.run([sys.executable, str(self.roots[0] / "main.py"), "qq"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        self.assertEqual(second.returncode, 4)

    def test_second_backend_reuses_child_and_can_stop_verified_process(self):
        self.managers[0].start("qq")
        self.wait(lambda: self.row()["state"] == "running")
        pid = self.row()["pids"][0]
        self.managers[1].start("qq")
        self.assertEqual(self.row(manager=1)["pids"], [pid])
        self.managers[1].stop("qq")
        self.wait(lambda: not self.row()["running"])
        self.assertEqual(self.row()["state"], "stopped")

    def test_deleting_legacy_local_lock_does_not_allow_duplicate(self):
        self.managers[0].start("qq")
        self.wait(lambda: self.row()["state"] == "running")
        pid = self.row()["pids"][0]
        (self.roots[0] / "data/qq.lock").unlink()
        self.managers[1].start("qq")
        self.assertEqual(self.row()["pids"], [pid])

    def test_legacy_held_lock_blocks_start_without_killing(self):
        with (self.roots[0] / "data/qq.lock").open("w+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.managers[0].start("qq")
            self.assertTrue(self.row()["running"])
            self.assertFalse(self.row()["can_stop"])
            self.assertEqual(self.managers[0].children, {})

    def test_failure_before_runtime_state_is_reported(self):
        (self.roots[0] / "fail-before-ready").touch()
        self.managers[0].start("qq")
        self.wait(lambda: self.row()["state"] == "failed")
        self.assertTrue(self.row()["can_start"])

    def test_auth_failure_events_are_stable_and_survive_process_exit(self):
        identity = {"pid": 999999999, "started": "fixture", "platform": "qq", "root": str(self.roots[0])}
        platforms.report_state("qq", "auth_required", "fixture auth failure", identity=identity)
        event = self.row()["auth_event"]
        platforms.report_state("qq", "auth_required", "fixture auth failure", identity=identity)
        self.assertEqual(self.row()["auth_event"], event)
        self.assertFalse(self.row()["running"])
        platforms.report_state("qq", "running", "fixture", identity=identity)
        platforms.report_state("qq", "auth_required", "fixture auth failure", identity=identity)
        self.assertNotEqual(self.row()["auth_event"], event)

    def test_late_reap_cannot_overwrite_new_exited_auth_failure(self):
        old = {"pid": 999999997, "started": "old", "root": str(self.roots[0]), "platform": "qq", "launch_id": "old-launch"}
        new = {**old, "pid": 999999998, "started": "new", "launch_id": "new-launch"}
        child = Mock(pid=old["pid"])
        child.poll.return_value = 0
        self.managers[0].children["qq"] = (child, old)
        platforms.report_state("qq", "auth_required", "new auth failure", identity=new)
        event = platforms._read(self.state / "qq.json")["auth_event"]
        row = self.row()
        self.assertEqual(row["state"], "auth_required")
        self.assertEqual(row["auth_event"], event)
        self.assertEqual(platforms._read(self.state / "qq.json")["launch_id"], "new-launch")

    def test_legacy_ignored_interrupt_is_not_reported_as_stopping(self):
        (self.roots[0] / "ignore-interrupt").touch()
        self.managers[0].start("qq")
        self.wait(lambda: self.row()["state"] == "running")
        with self.assertRaisesRegex(platforms.PlatformError, "忽略中断信号"):
            self.managers[0].stop("qq")
        self.assertEqual(self.row()["state"], "running")

    def test_cli_restores_interrupt_handler_for_background_launches(self):
        import main
        previous = signal.getsignal(signal.SIGINT)
        observed = []
        def fake_qq(args):
            observed.append(signal.getsignal(signal.SIGINT))
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            with patch.object(main, "cmd_qq", fake_qq), patch.object(main, "acquire_lock"), \
                 patch.object(main, "report_state"), patch.object(main, "finish_platform"), \
                 patch.object(main, "install_timestamped_print"), patch("sys.argv", ["main.py", "qq"]):
                main.main()
            self.assertEqual(observed, [signal.default_int_handler])
        finally:
            signal.signal(signal.SIGINT, previous)

    def test_cli_exit_preserves_auth_failure_and_posting_commands_share_lock(self):
        platforms.report_state("qq", "auth_required", "fixture auth failure")
        event = self.row()["auth_event"]
        platforms.finish_platform("qq", "failed", "generic failure")
        self.assertEqual(self.row()["state"], "auth_required")
        self.assertEqual(self.row()["auth_event"], event)
        for command in ("watch", "social", "reply-loop", "dynamic", "video"):
            self.assertEqual(platforms.command_platform(command), "bilibili")
        self.assertEqual(platforms.command_platform("card", True), "bilibili")
        self.assertIsNone(platforms.command_platform("card", False))
        self.assertIsNone(platforms.command_platform("status"))

    def test_pid_identity_change_prevents_stop_signal(self):
        self.managers[0].start("qq")
        self.wait(lambda: self.row()["state"] == "running")
        identity = platforms.process_identity(self.row()["pids"][0])
        with patch.object(platforms, "platform_processes", return_value=[identity]), \
             patch.object(platforms, "process_identity", side_effect=[identity, {**identity, "started": "changed"}]), \
             patch.object(platforms.signal, "pidfd_send_signal") as send:
            with self.assertRaises(platforms.PlatformError):
                self.managers[0].stop("qq")
            send.assert_not_called()

    def test_existing_duplicate_processes_are_flagged_not_killed(self):
        running = [{"pid": 101, "started": "a", "root": str(self.roots[0]), "platform": "qq"},
                   {"pid": 102, "started": "b", "root": str(self.roots[1]), "platform": "qq"}]
        with patch.object(platforms, "platform_processes", return_value=running), patch.object(platforms.subprocess, "Popen") as spawn:
            self.assertEqual(self.row()["state"], "conflict")
            self.managers[0].start("qq")
            spawn.assert_not_called()
            with self.assertRaises(platforms.PlatformError):
                self.managers[0].stop("qq")

    def test_missing_configuration_and_unknown_platform_do_not_spawn(self):
        with patch.object(platforms.subprocess, "Popen") as spawn:
            with self.assertRaises(platforms.PlatformError):
                self.managers[0].start("shell")
            self.managers[0].config_reader = lambda: {"llm": {}}
            with self.assertRaises(platforms.PlatformError):
                self.managers[0].start("qq")
            self.managers[0].config_reader = lambda: {"llm": {"api_key": "fixture"}}
            (self.roots[0] / "data/credential.json").unlink()
            with self.assertRaises(platforms.PlatformError):
                self.managers[0].start("bilibili")
            spawn.assert_not_called()


class PlatformApiTests(unittest.TestCase):
    def test_only_confirmed_allowlisted_actions_reach_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = Mock()
            manager.status.return_value = {"items": []}
            service = DesktopService(directory, {"watch": {}, "llm": {}}, platform_manager=manager)
            try:
                self.assertEqual(service.route("GET", "/v1/platforms", {}, {}), {"items": []})
                for body in ({}, {"confirm": "true"}, {"confirm": True, "dry_run": "false"}):
                    with self.assertRaises(ApiError):
                        service.route("POST", "/v1/platforms/qq/start", {}, body)
                with self.assertRaises(ApiError):
                    service.route("POST", "/v1/platforms/shell/start", {}, {"confirm": True})
                manager.start.assert_not_called()
                service.route("POST", "/v1/platforms/bilibili/start", {}, {"confirm": True})
                manager.start.assert_called_once_with("bilibili", True)
                service.route("POST", "/v1/platforms/qq/stop", {}, {"confirm": True})
                manager.stop.assert_called_once_with("qq")
                manager.start.side_effect = platforms.PlatformError("fixture failure")
                with self.assertRaises(ApiError) as error:
                    service.route("POST", "/v1/platforms/qq/start", {}, {"confirm": True})
                self.assertEqual(error.exception.status, 409)
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
