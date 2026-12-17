"""RAG 分块测试：验证标题/分隔符递归、片长上限和原文完整性。

核心方法目录：ChunkingTests.setUp 加载真实 split_text，避免 Worker 入口依赖；
assert_chunks 检查非空切片、长度限制和直接拼接还原。
主要分组：标题层级与围栏、段落与中英文标点、长度兜底及参数校验。
本文件仅验证本地分块算法，不调用云端模型或索引。
"""

import importlib.util
from pathlib import Path
import random
import unittest


class ChunkingTests(unittest.TestCase):
    """覆盖递归边界、短段合并、无重叠还原和非法参数处理。"""
    def setUp(self):
        """按文件加载真实分块模块，不初始化 Worker 包或云服务。"""
        path = Path(__file__).resolve().parents[1] / "src/modules/rag/chunking.py"
        spec = importlib.util.spec_from_file_location("rag_chunking", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.split = module.split_text

    def assert_chunks(self, text, size=500):
        """无重叠切片可直接还原原文，且不存在空串或超长片。"""
        chunks = self.split(text, size)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(0 < len(chunk) <= size for chunk in chunks))
        return chunks

    def test_empty_and_exact_boundary(self):
        """500 字保留单片，501 字不重复前片尾部。"""
        for text in ("", " \n", "\r\n\t"):
            self.assertEqual(self.split(text), [])
        self.assertEqual(self.split("中" * 500), ["中" * 500])
        self.assertEqual(list(map(len, self.assert_chunks("中" * 501))), [500, 1])

    def test_heading_levels_precede_lower_level_boundaries(self):
        """每级标题优先于段落，标题与对应章节保留在一起。"""
        for level in range(1, 7):
            with self.subTest(level=level):
                prefix = "前言\n" if level == 1 else "#" * (level - 1) + " 上级\n"
                first = "#" * level + " 第一节\n" + "甲" * 30 + "\n\n"
                second = "#" * level + " 第二节\n" + "乙" * 30 + "\n"
                size = len(prefix + first) + 5
                self.assertEqual(self.assert_chunks(prefix + first + second, size),
                                 [prefix + first, second])

    def test_long_chapter_recurses_into_subheadings(self):
        """超长一级章节按二级标题继续拆分，前置标题与首个短节合并。"""
        first = "# 章节\n## 第一节\n" + "甲" * 30 + "\n"
        second = "## 第二节\n" + "乙" * 30 + "\n"
        self.assertEqual(self.assert_chunks(first + second, 60), [first, second])

    def test_short_sections_merge_without_repeating_headings(self):
        """同一层的相邻短章节可合并，不附加或重复父标题。"""
        sections = [f"# {title}\n正文。\n" for title in "甲乙丙丁"]
        size = len(sections[0]) * 2
        self.assertEqual(self.assert_chunks("".join(sections), size),
                         ["".join(sections[:2]), "".join(sections[2:])])

    def test_fenced_code_headings_are_ignored(self):
        """两类围栏内的 # 按普通代码行处理，闭合后恢复识别标题。"""
        for fence in ("```", "~~~~"):
            with self.subTest(fence=fence):
                first = fence + "python\n# 假标题\n" + "代码" * 4 + "\n"
                second = "内容" * 4 + "\n" + fence + "\n"
                third = "# 真标题\n" + "正文" * 4 + "\n"
                self.assertEqual(self.assert_chunks(first + second + third, len(first)),
                                 [first, second, third])

    def test_fence_state_survives_heading_recursion(self):
        """长围栏跨越切分点后，内部伪标题不会变成下一级标题。"""
        first = "# 真标题\n````\n正文\n## 假标题\n"
        second = "```\n## 仍是代码\n" + "文" * 8 + "\n"
        third = "````\n"
        last = "# 下一章\n" + "末" * 10
        size = len(first)
        self.assertEqual(self.assert_chunks(first + second + third + last, size),
                         [first, second, third, last])

    def test_invalid_atx_markers_are_not_headings(self):
        """缺少空格、超过六级或缩进四格的标记不作为标题边界。"""
        for line in ("#标签", "####### 标题", "    # 缩进"):
            with self.subTest(line=line):
                first = "前言\n" + line + "\n" + "甲" * 5 + "\n"
                second = "乙" * 10
                self.assertEqual(self.assert_chunks(first + second, len(first)),
                                 [first, second])

    def test_chinese_paragraph_preferred_to_sentence(self):
        """即使句末更接近长度上限，也先保留完整段落边界。"""
        first = "中" * 400 + "\n\n"
        text = first + "文" * 40 + "。" + "字" * 500
        self.assertEqual(self.assert_chunks(text)[0], first)

    def test_long_paragraph_recurses_into_sentences(self):
        """超长段落按句末递归，句内空白不会抢占句末优先级。"""
        first = "中" * 410 + "。"
        self.assertEqual(self.assert_chunks(first + "文" * 500)[0], first)
        self.assertEqual(self.assert_chunks("one two. three four! five six?", 18),
                         ["one two.", " three four!", " five six?"])

    def test_sentence_punctuation_and_closing_quotes_are_retained(self):
        """中英文句末、分号和省略号留在前片，紧随的引号一起保留。"""
        for punctuation in ("。", "！", "？", ".", "!", "?", ";", "；", "…", "？！”", ".\""):
            with self.subTest(punctuation=punctuation):
                first = "甲" * 8 + punctuation
                self.assertEqual(self.assert_chunks(first + "乙" * 14, 18),
                                 [first, "乙" * 14])

    def test_decimal_point_is_not_a_sentence_boundary(self):
        """小数点不提前切断数字，空白优先保留完整数值。"""
        self.assertEqual(self.assert_chunks("数值 12.34 后续内容", 9), ["数值 12.34 ", "后续内容"])

    def test_commas_then_whitespace_then_characters(self):
        """长句按逗号/顿号递归，长分句按空白，再兜底字符切分。"""
        for separator in ("，", ",", "、"):
            with self.subTest(separator=separator):
                first = "甲" * 8 + separator
                self.assertEqual(self.assert_chunks(first + "乙" * 9, 12), [first, "乙" * 9])
        self.assertEqual(self.assert_chunks("alpha beta gamma", 11), ["alpha beta ", "gamma"])
        self.assertEqual(self.assert_chunks("甲" * 25, 10), ["甲" * 10, "甲" * 10, "甲" * 5])

    def test_crlf_and_whitespace_are_preserved(self):
        """段落内的空白及 Windows 换行原样保留，不规范化正文。"""
        first = "  前言\r\n \t\r\n"
        second = "# 章节\r\n正文内容\t  "
        self.assertEqual(self.assert_chunks(first + second, len(second)), [first, second])
        first = "甲" * 8 + "\r\n \t\r\n"
        self.assertEqual(self.assert_chunks(first + "乙" * 20, 20), [first, "乙" * 20])

    def test_unicode_and_small_sizes_remain_lossless(self):
        """按 Python 字符计数，极小片长也能保留 emoji、组合字符及换行。"""
        text = "# 题\r\n中文👩🏽‍💻 e\u0301。\n\n正文\t终"
        for size in (1, 2, 7, 15):
            with self.subTest(size=size):
                self.assert_chunks(text, size)

    def test_varied_structures_remain_lossless(self):
        """混合结构与不同片长下均无内容丢失、重复或空片。"""
        rng = random.Random(42)
        parts = ("# 标题\n", "## 小节\n", "正文", "\n\n", "\r\n", "。", ",", " ",
                 "```\n", "~~~\n", "👩🏽‍💻", "\t", "12.34", "!\"")
        for _ in range(80):
            text = "正文" + "".join(rng.choice(parts) for _ in range(80))
            self.assert_chunks(text, rng.choice((1, 13, 50, 100, 500)))

    def test_ten_thousand_chars_stays_bounded(self):
        """典型万字纯文本和长句不超过业务的 32 片限制。"""
        for text in ("中" * 10_000, ("字" * 374 + "。") * 26 + "尾" * 250):
            self.assertLessEqual(len(self.assert_chunks(text)), 32)

    def test_invalid_sizes_and_text(self):
        """非正整数片长和非字符串输入明确拒绝。"""
        for size in (0, -1, 1.5, True, "500", None):
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.split("内容", size)
        for text in (None, 123, ["正文"]):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.split(text)
