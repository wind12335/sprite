import asyncio
import concurrent.futures
import datetime
import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from sprite import housekeep, logutil
from sprite.flow.social import SocialReplier
from sprite.flow.watch import Watcher
from sprite.llm import LLM
from sprite.obsidian_sync import sync_to_obsidian


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.file = Path(self.temp.name) / "token_usage.json"
        self.patch = patch.object(logutil, "USAGE_FILE", self.file)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def test_legacy_imported_once_and_original_kept(self):
        original = json.dumps({"date": str(datetime.date.today()), "models": {
            "fake": {"calls": 3, "prompt_tokens": 50, "completion_tokens": 10}}})
        self.file.write_text(original)
        logutil.track_usage("fake", {"prompt_tokens": 5, "completion_tokens": 2})
        self.assertEqual(logutil.today_usage()["models"]["fake"]["calls"], 4)
        self.assertEqual(logutil.today_usage()["models"]["fake"]["prompt_tokens"], 55)
        self.assertEqual(self.file.read_text(), original)

    def test_threaded_updates_never_lose_counts(self):
        logutil.today_usage()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: logutil.track_usage("fake", {"prompt_tokens": 2, "completion_tokens": 3}), range(80)))
        self.assertEqual(logutil.today_usage()["models"]["fake"],
                         {"calls": 80, "prompt_tokens": 160, "completion_tokens": 240})

    def test_truncated_paid_completion_is_still_counted(self):
        response = Mock(status_code=200)
        response.json.return_value = {"usage": {"prompt_tokens": 11, "completion_tokens": 99},
                                      "choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}
        with patch("sprite.llm.requests.post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "截断"):
                LLM("https://example.test", "fake", "fake").chat([], retries=0)
        self.assertEqual(logutil.today_usage()["models"]["fake"]["completion_tokens"], 99)

    def test_old_day_does_not_count_today(self):
        self.file.write_text(json.dumps({"date": "2000-01-01", "models": {
            "fake": {"calls": 5, "prompt_tokens": 100, "completion_tokens": 10}}}))
        self.assertEqual(logutil.today_usage()["models"], {})
        with logutil._usage_db() as db:
            self.assertEqual(db.execute("SELECT calls FROM usage WHERE day='2000-01-01'").fetchone()[0], 5)


class WatchSafetyTests(unittest.IsolatedAsyncioTestCase):
    def make_watcher(self, dry_run=False):
        watcher = Watcher.__new__(Watcher)
        watcher.cfg = {"candidates_per_day": 10, "daily_token_budget": 0}
        watcher.mem = Mock()
        watcher.mem.quota_ok.return_value = True
        watcher.mem.is_seen.return_value = False
        watcher._candidates = AsyncMock(return_value=[{"bvid": "BV1xx411c7mD"}])
        watcher._process = AsyncMock()
        watcher.dry_run = dry_run
        return watcher

    async def test_failure_is_retryable_without_seen_marker(self):
        watcher = self.make_watcher()
        watcher._process.side_effect = RuntimeError("offline fake failure")
        with patch("sprite.flow.watch.asyncio.sleep", new=AsyncMock()):
            await watcher._scan()
        watcher.mem.mark_seen.assert_not_called()
        watcher.mem.bump.assert_called_once_with("candidates")

    async def test_success_marks_seen(self):
        watcher = self.make_watcher()
        with patch("sprite.flow.watch.asyncio.sleep", new=AsyncMock()):
            await watcher._scan()
        watcher.mem.mark_seen.assert_called_once()

    async def test_dry_run_does_not_consume_candidates_or_seen(self):
        watcher = self.make_watcher(True)
        with patch("sprite.flow.watch.asyncio.sleep", new=AsyncMock()):
            await watcher._scan()
        watcher.mem.mark_seen.assert_not_called()
        watcher.mem.bump.assert_not_called()

    async def test_budget_is_checked_before_model_or_subtitle_work(self):
        watcher = self.make_watcher()
        watcher.cfg["daily_token_budget"] = 100
        with patch("sprite.logutil.today_usage", return_value={"models": {"fake": {"prompt_tokens": 100}}}):
            await watcher._scan()
        watcher._process.assert_not_called()
        watcher.mem.bump.assert_not_called()

    async def test_closing_reply_cannot_bypass_daily_quota(self):
        bili, mem = Mock(), Mock()
        bili.video_comments = AsyncMock(return_value={"replies": [{"rpid": 20, "replies": [
            {"rpid": 21, "member": {"mid": 123, "uname": "tester"}, "content": {"message": "hello"}}
        ]}]})
        mem.is_seen.return_value = False
        mem.quota_ok.return_value = False
        replier = SocialReplier(bili, Mock(), mem, {}, {"per_user_per_thread": 2}, Mock(), Mock())
        replier._send_thread_reply = AsyncMock()
        await replier._handle_one_thread({"aid": 10, "rpid": 20, "replied": {"123": 1}})
        replier._send_thread_reply.assert_not_called()
        mem.bump.assert_not_called()


class HousekeepSafetyTests(unittest.TestCase):
    def test_running_qq_prevents_external_session_rewrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = root / "qq_sessions.json"
            original = json.dumps({"sessions": {"u123": [{"role": "user", "content": "old", "ts": 1}]}})
            sessions.write_text(original)
            with open(root / "qq.lock", "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(housekeep, "DATA_DIR", root), patch.object(housekeep, "SESSION_FILE", sessions):
                    self.assertEqual(housekeep.prune_sessions(1), (0, 0))
            self.assertEqual(sessions.read_text(), original)

    def test_empty_obsidian_path_never_writes_current_directory(self):
        with patch("sprite.config.load_config", return_value={"obsidian": {"sync": True, "vault_path": ""}}):
            self.assertIsNone(sync_to_obsidian(Path("does-not-exist.md")))


if __name__ == "__main__":
    unittest.main()
