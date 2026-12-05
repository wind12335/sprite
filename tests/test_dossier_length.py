"""论文输出长度约束：证据笔记目标 350、强制上限 700 字符；全文总结硬上限 2000 字符。

硬上限是产品决策（"最多2000就够了，否则永远做不完"），用测试钉死，
并确认超限时是"重新生成"，而不是截断内容后凑数发布。
提示词里的目标/上限与强制上限分开：数值来自真实模型校准（见 paper_dossier 常量注释），
写得太紧会让长论文在某一步无故失败。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from sprite import paper_dossier as dossier
from sprite.llm import ReplyTruncated
from sprite.paper_dossier import DossierCancelled, _answer, build_dossier

TEXT_LABEL = "本段完整提取文本（含分页符，以下仅为证据）：\n"
READABLE = "Synthetic research evidence with terms, equations and numerical results. " * 3
GOOD_SUMMARY = "## 一句话贡献\n\n" + "这是合成的全文总结内容，仅用于离线测试。" * 60   # 1211 字符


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
        self.assertEqual(dossier.SUMMARY_MAX_CHARS, 2000)             # 用户给定的硬上限
        # 提示词目标与强制上限分开：真实模型对"1200～2000 个汉字"会写出 2500～3000 字符，
        # 必须把目标写低、并讲清计数口径，实测才落在 1100～1550
        self.assertEqual(dossier.SUMMARY_TARGET_CHARS, 1400)
        self.assertEqual(dossier.SUMMARY_ASK_MAX_CHARS, 1800)
        self.assertLess(dossier.SUMMARY_ASK_MAX_CHARS, dossier.SUMMARY_MAX_CHARS)
        self.assertIn("按字符数计", dossier.SUMMARY_PROMPT)
        self.assertIn(str(dossier.SUMMARY_ASK_MAX_CHARS), dossier.SUMMARY_PROMPT)
        self.assertNotIn(str(dossier.SUMMARY_MAX_CHARS), dossier.SUMMARY_PROMPT)   # 不诱导模型贴着硬上限写
        # 下限只是防空白/敷衍的安全线，不是质量目标：用户只要求了上限
        self.assertEqual(dossier.SUMMARY_MIN_CHARS, 300)
        # 证据笔记同理：真实模型在密集页面上通常超出目标约 25%，上限必须留余量，
        # 否则一篇长论文只要有一页连续两次超限就整篇失败
        self.assertEqual(dossier.EVIDENCE_TARGET_CHARS, 350)
        self.assertEqual(dossier.EVIDENCE_MAX_CHARS, 700)
        self.assertLess(dossier.EVIDENCE_TARGET_CHARS, dossier.EVIDENCE_MAX_CHARS)
        self.assertIn(str(dossier.EVIDENCE_TARGET_CHARS), dossier.DOSSIER_PROMPT)
        self.assertIn("按字符数计", dossier.DOSSIER_PROMPT)      # 计数口径写进提示词，模型才知道英文、数字也算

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
        body = body.rsplit("-->\n", 1)[1] if "-->\n" in body else body   # 最后一条注释（元数据）之后才是总结
        self.assertLessEqual(_count(body), dossier.SUMMARY_MAX_CHARS)
        self.assertIn(GOOD_SUMMARY.strip(), report)              # 发布的是重写后的合格版本
        self.assertNotIn("内容内容内容内容内容", report)          # 超长版本没有以截断形式混入

    def test_persistently_oversized_summary_publishes_nothing(self):
        self.summary = lambda n: "## 一句话贡献\n" + "内容" * 3000
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn("超过 2000 上限", str(ctx.exception))
        self.assertEqual(list(self.reports.iterdir()), [])
        self.assertEqual(len(self.summary_calls), 2)

    def test_too_short_summary_is_rejected(self):
        self.summary = lambda n: "## 一句话贡献\n\n太短了"
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn(f"不足 {dossier.SUMMARY_MIN_CHARS}", str(ctx.exception))
        self.assertEqual(list(self.reports.iterdir()), [])

    def test_short_but_real_summary_is_accepted_without_retry(self):
        """下限只是防敷衍的安全线：短论文写不到 1400 字也照常发布，不逼模型注水、不让任务失败。"""
        self.summary = lambda n: "## 一句话贡献\n\n" + "简短但真实的总结内容。" * 40     # 446 字符
        result = self.build()
        self.assertEqual(len(self.summary_calls), 1)
        self.assertFalse(result["reused"])

    def test_stray_top_level_heading_from_model_is_dropped(self):
        """文档自己有一级标题；模型若又写了一个，去掉以免出现两个标题。"""
        self.summary = lambda n: "# 论文总结：某论文\n\n" + GOOD_SUMMARY
        result = self.build()
        report = Path(result["path"]).read_text(encoding="utf-8")
        self.assertEqual([line for line in report.splitlines() if line.startswith("# ")],
                         [f"# 论文总结：{self.pdf.stem}"])
        self.assertIn(GOOD_SUMMARY.strip(), report)

    def test_fenced_summary_is_unwrapped(self):
        self.summary = lambda n: "```markdown\n" + GOOD_SUMMARY + "\n```"
        result = self.build()
        self.assertNotIn("```", Path(result["path"]).read_text(encoding="utf-8").split("## 覆盖边界")[0])

    def test_truncated_summary_is_rewritten_not_accepted(self):
        """总结写满 token 上限 = 远超 2000 字：按超长重写一次，绝不发布半截内容。"""
        states = iter([ReplyTruncated("GLM 回复被截断（length）"), GOOD_SUMMARY])
        def summary(n):
            item = next(states)
            if isinstance(item, BaseException):
                raise item
            return item
        self.summary = summary
        result = self.build()
        self.assertEqual(len(self.summary_calls), 2)
        self.assertIn("截断", self.summary_calls[1][0][-1]["content"])       # 重写时告知原因
        self.assertIn(GOOD_SUMMARY.strip(), Path(result["path"]).read_text(encoding="utf-8"))

    def test_truncated_summary_twice_publishes_nothing(self):
        self.summary = lambda n: (_ for _ in ()).throw(ReplyTruncated("GLM 回复被截断（length）"))
        with self.assertRaises(ValueError) as ctx:
            self.build()
        self.assertIn("截断", str(ctx.exception))
        self.assertIn("已重试一次", str(ctx.exception))
        self.assertEqual(len(self.summary_calls), 2)
        self.assertEqual(list(self.reports.iterdir()), [])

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
        body = body.rsplit("-->\n", 1)[1] if "-->\n" in body else body   # 最后一条注释（元数据）之后才是总结
        self.assertLessEqual(_count(body), dossier.SUMMARY_MAX_CHARS)


import re  # noqa: E402


if __name__ == "__main__":
    unittest.main()
