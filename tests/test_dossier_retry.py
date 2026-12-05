"""逐段详细稿的格式容错：模型偶发吐坏 JSON 时重新生成一次，内容不降级，仍坏则如实失败。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sprite import paper_dossier as PD
from sprite.llm import ReplyTruncated
from sprite.paper_dossier import DossierCancelled, _answer, _segment_answer, build_dossier

GOOD = json.dumps({"markdown": "## 笔记\n完整内容", "unresolved": []}, ensure_ascii=False)


class _Seq:
    """按顺序吐出预设回复；记录调用次数。"""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def chat(self, messages, max_tokens=400, retries=2):
        self.calls += 1
        return self.replies[min(self.calls - 1, len(self.replies) - 1)]


class SegmentRetryTests(unittest.TestCase):
    def test_good_first_pass_makes_single_call(self):
        llm = _Seq(GOOD)
        self.assertEqual(_segment_answer(llm, [{"role": "user", "content": "x"}])["markdown"], "## 笔记\n完整内容")
        self.assertEqual(llm.calls, 1)

    def test_fenced_json_then_good_succeeds(self):
        fenced = "```json\n" + GOOD + "\n```"       # 代码围栏：json.loads 直接失败
        llm = _Seq(fenced, GOOD)
        out = _segment_answer(llm, [{"role": "user", "content": "x"}])
        self.assertEqual(llm.calls, 2)
        self.assertEqual(out["unresolved"], [])

    def test_wrong_shape_then_good_succeeds(self):
        wrong = json.dumps({"note": "x", "missing": True})   # 合法JSON但字段不对
        llm = _Seq(wrong, GOOD)
        self.assertEqual(_segment_answer(llm, [{"role": "user", "content": "x"}])["markdown"], "## 笔记\n完整内容")
        self.assertEqual(llm.calls, 2)

    def test_two_bad_outputs_fail_with_diagnostics(self):
        llm = _Seq("```json\n{broken", json.dumps({"a": 1}))
        with self.assertRaises(ValueError) as ctx:
            _segment_answer(llm, [{"role": "user", "content": "x"}])
        self.assertEqual(llm.calls, 2)                      # 恰好重试一次，不无限重试
        self.assertIn("已重试一次仍不合格", str(ctx.exception))
        self.assertIn("实际字段=['a']", str(ctx.exception))  # 第二次失败的结构诊断

    def test_retry_mentions_exact_schema(self):
        seen = []
        llm = _Seq("not json", GOOD)
        orig = llm.chat
        def spy(messages, **kw):
            seen.append(messages); return orig(messages, **kw)
        llm.chat = spy
        _segment_answer(llm, [{"role": "user", "content": "x"}])
        self.assertEqual(len(seen[1]), 2)                   # 重试 = 原消息 + 一条纠正指令
        self.assertIn('"markdown"', seen[1][-1]["content"])
        self.assertIn("代码围栏", seen[1][-1]["content"])

    def test_cancel_wins_over_retry(self):
        llm = _Seq("garbage", GOOD)
        with self.assertRaises(DossierCancelled):
            _segment_answer(llm, [{"role": "user", "content": "x"}], cancel=lambda: True)
        self.assertEqual(llm.calls, 1)                      # 取消后不再发起重试

    def test_transport_errors_are_not_retried_as_format(self):
        """网络/限流错误不是格式问题：不得被当成坏JSON而悄悄重新生成。"""
        class Boom:
            calls = 0
            def chat(self, messages, max_tokens=400, retries=2):
                self.calls += 1
                raise RuntimeError("GLM 请求失败（重试 0 次后）: HTTP 503")
        boom = Boom()
        with self.assertRaises(RuntimeError):
            _segment_answer(boom, [{"role": "user", "content": "x"}])
        self.assertEqual(boom.calls, 1)

    def test_truncated_reply_counts_as_too_long_and_is_regenerated_once(self):
        """写满 max_tokens 只可能是远超长度：当作"写得太长"带着原因重来一次，而不是让整篇失败。"""
        class Truncated:
            def __init__(self, *replies):
                self.replies, self.calls, self.seen = list(replies), 0, []
            def chat(self, messages, max_tokens=400, retries=2):
                self.calls += 1
                self.seen.append(messages)
                item = self.replies[min(self.calls - 1, len(self.replies) - 1)]
                if isinstance(item, BaseException):
                    raise item
                return item
        llm = Truncated(ReplyTruncated("GLM 回复被截断（length）"), GOOD)
        out = _segment_answer(llm, [{"role": "user", "content": "x"}])
        self.assertEqual(llm.calls, 2)
        self.assertEqual(out["markdown"], "## 笔记\n完整内容")
        feedback = llm.seen[1][-1]["content"]
        self.assertIn("截断", feedback)                       # 重试时说明原因
        self.assertNotIn("GLM", feedback)                     # 用中性措辞转述，不把底层报错原样塞给模型
        self.assertIn(str(PD.EVIDENCE_TARGET_CHARS), feedback)  # 让它重新瞄准提示词目标，而不是贴着上限写
        twice = Truncated(ReplyTruncated("GLM 回复被截断（length）"))
        with self.assertRaises(ValueError) as ctx:
            _segment_answer(twice, [{"role": "user", "content": "x"}])
        self.assertEqual(twice.calls, 2)
        self.assertIn("截断", str(ctx.exception))
        self.assertIn("已重试一次仍不合格", str(ctx.exception))

    def test_build_dossier_survives_one_flaky_segment(self):
        """端到端：某一段首次坏、重试好 → 整篇详细稿正常发布并通过对账校验。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "p.pdf"
            pdf.write_bytes(_minimal_pdf())          # 真PDF、真提取、真校验；不 mock 内部函数
            llm = _Flaky(good=GOOD, bad="```json\n{broken")
            result = build_dossier(pdf, root / "reports", llm)
            self.assertFalse(result["reused"])
            self.assertTrue(Path(result["path"]).is_file())
            self.assertEqual(llm.regenerated, 1)
            self.assertEqual(result["blockers"], [])  # 重试拿到的是合格笔记，不留下待核对项

class _Flaky:
    """第一段调用吐坏JSON，之后全好。"""
    def __init__(self, good, bad):
        self.good, self.bad, self.calls, self.regenerated = good, bad, 0, 0
    def chat(self, messages, max_tokens=400, retries=2):
        self.calls += 1
        if messages and messages[0].get("role") == "system" and "你是论文总结员" in messages[0]["content"]:
            return "# 总结\n\n" + "这是合成的全文总结内容，仅用于离线测试。" * 60
        if self.calls == 1:
            return self.bad
        if self.calls == 2:
            self.regenerated += 1
        return self.good


def _minimal_pdf():
    from test_task_cancel import _minimal_pdf as mk
    return mk()


class ShapeTests(unittest.TestCase):
    def test_shape_helper_does_not_leak_content(self):
        self.assertIn("代码围栏", PD._shape("```json\n秘密内容"))
        self.assertNotIn("秘密", PD._shape("```json\n秘密内容"))
        self.assertEqual(PD._shape(None), "非字符串")

    def test_answer_reports_actual_fields(self):
        with self.assertRaises(ValueError) as ctx:
            _answer(json.dumps({"foo": 1}))
        self.assertIn("实际字段=['foo']", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
