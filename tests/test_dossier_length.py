"""论文输出长度约束：单页证据笔记 ≤350 字符，全文总结 1200～2000 字符。

这些上限是产品决策（"最多2000就够了，否则永远做不完"），用测试钉死，
并确认超限时是"重新生成"，而不是截断内容后凑数发布。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from sprite import paper_dossier as dossier
from sprite.paper_dossier import DossierCancelled, _answer, build_dossier

TEXT_LABEL = "本段完整提取文本（含分页符，以下仅为证据）：\n"
READABLE = "Synthetic research evidence with terms, equations and numerical results. " * 3
GOOD_SUMMARY = "# 总结\n\n" + "这是合成的全文总结内容，仅用于离线测试。" * 60   # 1204 字符


def _count(text):
    return len("".join(text.split()))


class CountTests(unittest.TestCase):
    def test_count_includes_letters_digits_symbols_not_whitespace(self):
        self.assertEqual(dossier._count("a b\n c"), 3)
        self.assertEqual(dossier._count(""), 0)
        self.assertEqual(dossier._count(None), 0)
        # 公式与英文也计数：不能用它们绕过汉字上限
        self.assertEqual(dossier._count("$\\alpha = W x + b$"), len("$\\alpha=Wx+b$"))


class AnswerLimitTests(unittest.TestCase):
    def test_answer_rejects_oversized_note(self):
        long_note = "字" * (dossier.EVIDENCE_MAX_CHARS + 1)
        with self.assertRaises(ValueError) as ctx:
            _answer(json.dumps({"markdown": long_note, "unresolved": []}), limit=dossier.EVIDENCE_MAX_CHARS)
        self.assertIn("超出长度上限", str(ctx.exception))

    def test_answer_accepts_note_at_limit(self):
        ok = "字" * dossier.EVIDENCE_MAX_CHARS
        self.assertEqual(_answer(json.dumps({"markdown": ok, "unresolved": []}),
                                 limit=dossier.EVIDENCE_MAX_CHARS)["markdown"], ok)

    def test_whitespace_padding_does_not_count(self):
        padded = "字" * 10 + " " * 5000
        _answer(json.dumps({"markdown": padded, "unresolved": []}), limit=50)  # 不抛


class Dossier:
    """离线夹具：合成 PDF 字节 + mock Poppler + 可编程假模型。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.pdf = self.root / "p.pdf"
        self.pdf.write_bytes(b"%PDF-synthetic")
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.text = READABLE + "\f"
        self.info = "Pages: 1\n"
        self.images = "page num type width height color comp bpc enc\n----------------------------\n"
        self.llm = Mock()
        self.evidence_calls, self.summary_calls = [], []
        self.llm.chat.side_effect = self._chat
        self._patchers = [
            unittest.mock.patch.object(dossier.subprocess, "run", side_effect=self._poppler),
            unittest.mock.patch("socket.socket.connect", side_effect=AssertionError("network forbidden")),
        ]
        for p in self._patchers:
            p.start()
            self.addCleanup(p.stop)

    def _poppler(self, command, **kwargs):
        import subprocess
        return subprocess.CompletedProcess(command, 0,
                                           {"pdfinfo": self.info, "pdftotext": self.text, "pdfimages": self.images}[command[0]], "")

    # 可编程假模型：子类/测试用例覆盖 evidence() 与 summary()
    def _chat(self, messages, **kwargs):
        if "你是论文总结员" in messages[0]["content"]:
            self.summary_calls.append((messages, kwargs))
            return self.summary(len(self.summary_calls))
        self.evidence_calls.append((messages, kwargs))
        return json.dumps(self.evidence(len(self.evidence_calls)), ensure_ascii=False)

    def evidence(self, n):
        return {"markdown": "证据笔记内容。" * 20, "unresolved": []}

    def summary(self, n):
        return GOOD_SUMMARY

    def build(self, **kw):
        return build_dossier(self.pdf, self.reports, self.llm, **kw)


import unittest.mock  # noqa: E402  (夹具基类内部使用)


class LengthLimitTests(Dossier, unittest.TestCase):
    def test_defaults_are_the_product_decision(self):
        self.assertEqual(dossier.SUMMARY_MAX_CHARS, 2000)
        self.assertEqual(dossier.SUMMARY_MIN_CHARS, 1000)
        self.assertEqual(dossier.EVIDENCE_MAX_CHARS, 350)

    def test_evidence_budget_is_small_summary_budget_is_larger(self):
        self.build()
        ev_kw = self.evidence_calls[0][1]
        sm_kw = self.summary_calls[0][1]
        self.assertLessEqual(ev_kw["max_tokens"], 1200)      # 单页没有机会写几千字
        self.assertGreater(sm_kw["max_tokens"], ev_kw["max_tokens"])

    def test_oversized_evidence_is_regenerated_then_accepted(self):
        good = {"markdown": "证据笔记内容。" * 20, "unresolved": []}
        bad = {"markdown": "注水" * 400, "unresolved": []}
        states = iter([bad, good])
        self.evidence = lambda n: next(states)
        result = self.build()
        self.assertEqual(len(self.evidence_calls), 2)          # 恰好重新生成一次
        self.assertIn("350", self.evidence_calls[1][0][-1]["content"])   # 重试时告知具体上限
        report = Path(result["path"]).read_text(encoding="utf-8")
        self.assertNotIn("注水注水", report)
        self.assertIn(good["markdown"], report)
        self.assertFalse(result["reused"])

    def test_persistently_oversized_evidence_publishes_nothing(self):
        self.evidence = lambda n: {"markdown": "注水" * 400, "unresolved": []}
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn("超出长度上限", str(ctx.exception))
        self.assertIn("已重试一次仍不合格", str(ctx.exception))
        self.assertEqual(len(self.evidence_calls), 2)
        self.assertEqual(self.summary_calls, [])               # 没走到总结阶段
        self.assertEqual(list(self.reports.iterdir()), [])     # 什么都不发布
        self.assertTrue(self.pdf.exists())

    def test_oversized_summary_is_rewritten_not_truncated(self):
        states = iter(["# 太长的总结\n" + "内容" * 3000, GOOD_SUMMARY])
        self.summary = lambda n: next(states)
        result = self.build()
        self.assertEqual(len(self.summary_calls), 2)
        report = Path(result["path"]).read_text(encoding="utf-8")
        body = report.split("\n## 覆盖边界与待核对项", 1)[0]
        body = body.split("-->\n", 1)[1] if "-->\n" in body else body
        self.assertLessEqual(_count(body), dossier.SUMMARY_MAX_CHARS)
        self.assertIn(GOOD_SUMMARY.strip(), report)              # 发布的是重写后的合格版本
        self.assertNotIn("内容内容内容内容内容", report)          # 超长版本没有以截断形式混入

    def test_persistently_oversized_summary_publishes_nothing(self):
        self.summary = lambda n: "# 总结\n" + "内容" * 3000
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn("超过 2000 上限", str(ctx.exception))
        self.assertEqual(list(self.reports.iterdir()), [])
        self.assertEqual(len(self.summary_calls), 2)

    def test_too_short_summary_is_rejected(self):
        self.summary = lambda n: "# 总结\n\n太短了"
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn("不足 1000", str(ctx.exception))
        self.assertEqual(list(self.reports.iterdir()), [])

    def test_fenced_summary_is_unwrapped(self):
        self.summary = lambda n: "```markdown\n" + GOOD_SUMMARY + "\n```"
        result = self.build()
        self.assertNotIn("```", Path(result["path"]).read_text(encoding="utf-8").split("## 覆盖边界")[0])

    def test_cancel_during_summary_stage(self):
        """总结阶段同样响应取消：重试前检查，取消后不再调用模型、不发布。"""
        flag = {"on": False}
        def summary(n):
            flag["on"] = True                 # 首次总结返回超长内容，并在此之后请求取消
            return "# 总结\n" + "内容" * 3000
        self.summary = summary
        with self.assertRaises(DossierCancelled):
            self.build(cancel=lambda: flag["on"])
        self.assertEqual(len(self.summary_calls), 1)           # 没有发起第二次（重试）调用
        self.assertEqual(list(self.reports.iterdir()), [])

    def test_summary_receives_every_evidence_note(self):
        pages = [READABLE + "FACT_A\f", READABLE + "FACT_B\f", READABLE + "FACT_C\f"]
        self.text, self.info = "".join(pages), "Pages: 3\n"
        import re
        self.evidence = lambda n: {"markdown": "证据 " + re.findall(r"FACT_[A-Z]", self.text)[n - 1], "unresolved": []}
        self.build()
        given = self.summary_calls[0][0][-1]["content"]
        for tag in ("FACT_A", "FACT_B", "FACT_C"):
            self.assertIn(tag, given)
        self.assertIn("第 1 页证据", given)

    def test_real_output_stays_within_budget(self):
        """端到端：假模型按上限写，最终文档的总结段与每条证据段都在预算内。"""
        self.text = (READABLE + "\f") * 6
        self.info = "Pages: 6\n"
        self.evidence = lambda n: {"markdown": "字" * dossier.EVIDENCE_MAX_CHARS, "unresolved": []}
        result = self.build()
        report = Path(result["path"]).read_text(encoding="utf-8")
        segments = dossier._SEGMENT_PATTERN.findall(report)      # 与校验器同一套切分规则
        self.assertEqual(len(segments), 6)
        for _meta, note, _end in segments:
            self.assertEqual(_count(note), dossier.EVIDENCE_MAX_CHARS)   # 恰好等于上限，且未被截断
        # 正文（总结）在元数据注释之后、"覆盖边界"之前，必须落在总结预算内
        body = report.split("\n## 覆盖边界与待核对项", 1)[0]
        body = body.split("-->\n", 1)[1] if "-->\n" in body else body
        self.assertLessEqual(_count(body), dossier.SUMMARY_MAX_CHARS)


import re  # noqa: E402


if __name__ == "__main__":
    unittest.main()
