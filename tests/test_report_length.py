"""视频解析报告的长度约束：≤2000 字符；超限重新生成一次而非截断；仍超限如实失败。

与论文线共用同一套字数口径（paper_dossier._count：非空白字符）。
"""
import unittest

from sprite.flow import watch
from sprite.flow.watch import (REPORT_ASK_MAX_CHARS, REPORT_MAX_CHARS, REPORT_MAX_TOKENS,
                               REPORT_TARGET_CHARS, DEEP_PROMPT)
from sprite.llm import ReplyTruncated


def _count(text):
    return len("".join((text or "").split()))


class _Replier:
    """按序返回预设回复的深析模型；预设项是异常时直接抛出。"""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def chat(self, messages, max_tokens=400, retries=2):
        self.calls += 1
        self.calls_args = getattr(self, "calls_args", []) + [(messages, max_tokens)]
        item = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item


def _watcher_with(llm):
    w = watch.Watcher.__new__(watch.Watcher)   # 只借用 _deep_report，不走完整初始化
    w.deep = llm
    w._related_notes = lambda item: ""
    return w


ITEM = {"title": "T", "author": "A", "pubdate": 0, "duration": 600, "bvid": "BV1x"}


class ReportLengthTests(unittest.TestCase):
    def test_limit_is_the_product_decision(self):
        self.assertEqual(REPORT_MAX_CHARS, 2000)
        self.assertLessEqual(REPORT_MAX_TOKENS, 4000)      # 不再给"写几千字"的 token 空间
        # 提示词目标/上限写低一些（真实模型校准），但强制上限始终是 2000
        self.assertLess(REPORT_TARGET_CHARS, REPORT_ASK_MAX_CHARS)
        self.assertLess(REPORT_ASK_MAX_CHARS, REPORT_MAX_CHARS)

    def test_prompt_states_the_hard_limit(self):
        # 数值来自真实模型校准：要求"1200～2000"时输出贴着 2000；讲清计数口径并写低目标后落在 1220～1612
        self.assertIn(f"不得超过 {REPORT_ASK_MAX_CHARS}", DEEP_PROMPT)
        self.assertIn(f"以 {REPORT_TARGET_CHARS} 个字符左右为目标", DEEP_PROMPT)
        self.assertIn("按字符数计", DEEP_PROMPT)
        self.assertIn("超过 1800 即为不合格", DEEP_PROMPT)
        self.assertIn("不要逐段复述字幕", DEEP_PROMPT)
        # 结构仍保留：核心创新原理 + 关键要点 + 值得看片段
        for section in ("核心原理", "关键要点", "值得看的片段", "一句话结论"):
            self.assertIn(section, DEEP_PROMPT)

    def test_in_budget_report_is_accepted_with_one_call(self):
        good = "# 《T》解析\n" + "内容" * 400            # 约 810 字符
        llm = _Replier(good)
        out = _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(out, good)
        self.assertEqual(llm.calls, 1)
        self.assertEqual(llm.calls_args[0][1], REPORT_MAX_TOKENS)

    def test_oversized_report_is_regenerated_then_accepted(self):
        bad = "# 报告\n" + "字" * (REPORT_MAX_CHARS + 500)
        good = "# 报告\n" + "内容" * 400
        llm = _Replier(bad, good)
        out = _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(llm.calls, 2)
        self.assertEqual(out, good)
        self.assertIn(str(REPORT_MAX_CHARS), llm.calls_args[1][0][-1]["content"])   # 重试时告知上限
        self.assertLessEqual(_count(out), REPORT_MAX_CHARS)

    def test_persistently_oversized_report_fails_instead_of_truncating(self):
        bad = "# 报告\n" + "字" * (REPORT_MAX_CHARS + 500)
        llm = _Replier(bad)
        with self.assertRaises(RuntimeError) as ctx:
            _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(llm.calls, 2)                          # 恰好重试一次
        self.assertIn("超出长度上限", str(ctx.exception))
        self.assertIn("已重试一次", str(ctx.exception))

    def test_empty_or_whitespace_report_is_rejected(self):
        llm = _Replier("   \n  ")
        with self.assertRaises(RuntimeError):
            _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(llm.calls, 2)

    def test_truncated_report_is_regenerated_then_accepted(self):
        """写满 token 上限只可能是远超 2000 字：按超长重写一次，而不是让这条视频直接失败。"""
        good = "# 《T》解析\n" + "内容" * 400
        llm = _Replier(ReplyTruncated("GLM 回复被截断（length）"), good)
        out = _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(llm.calls, 2)
        self.assertEqual(out, good)
        self.assertIn("截断", llm.calls_args[1][0][-1]["content"])      # 重写时告知原因

    def test_truncated_twice_fails_instead_of_publishing_a_cut_report(self):
        llm = _Replier(ReplyTruncated("GLM 回复被截断（length）"))
        with self.assertRaises(RuntimeError) as ctx:
            _watcher_with(llm)._deep_report(ITEM, "字幕")
        self.assertEqual(llm.calls, 2)                              # 恰好重写一次
        self.assertIn("截断", str(ctx.exception))
        self.assertIn("已重试一次", str(ctx.exception))

    def test_original_prompt_is_sent_unchanged_on_first_try(self):
        good = "# 报告\n" + "内容" * 400
        llm = _Replier(good)
        _watcher_with(llm)._deep_report(ITEM, "带时间戳的字幕正文")
        messages, _ = llm.calls_args[0]
        self.assertEqual(len(messages), 1)                     # 首次没有额外的纠正消息
        self.assertIn("带时间戳的字幕正文", messages[0]["content"])
        self.assertIn("https://www.bilibili.com/video/BV1x", messages[0]["content"])

    def test_count_is_shared_with_paper_pipeline(self):
        from sprite.paper_dossier import _count as paper_count
        for text in ("a b\n c", "字" * 10, "$x = y$", "", None):
            self.assertEqual(_count(text), paper_count(text))


if __name__ == "__main__":
    unittest.main()
