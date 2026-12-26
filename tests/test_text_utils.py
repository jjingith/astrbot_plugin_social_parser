"""Tests for strip_links: 解析文案一律不含链接。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

for candidate in Path(__file__).resolve().parents:
    if (candidate / "data" / "plugins").exists():
        root_path = str(candidate)
        if root_path not in sys.path:
            sys.path.insert(0, root_path)
        break

from data.plugins.social_parser.core.common.text_utils import strip_links


class TestStripLinks(unittest.TestCase):
    def test_removes_scheme_urls(self):
        text = "看这个 https://x.com/user/status/123?s=61 还有 http://b23.tv/abc。"
        self.assertEqual(strip_links(text), "看这个  还有 。".replace("  ", " "))

    def test_keeps_chinese_punctuation_boundary(self):
        text = "内容:https://t.co/abc123，很好看"
        self.assertEqual(strip_links(text), "内容:，很好看")

    def test_removes_bare_domain_with_path(self):
        text = "去 xhslink.com/o/8WFx0H6csYR 看看"
        self.assertEqual(strip_links(text), "去  看看".replace("  ", " "))

    def test_removes_www_domain(self):
        text = "参考 www.xiaohongshu.com/explore/demo 或 www.example.com"
        self.assertEqual(strip_links(text), "参考  或".replace("  ", " "))

    def test_no_links_in_full_summary(self):
        summary = (
            "🍠 小红书\n作者：甲\n标题：测试\n"
            "正文：详见 https://example.com/a?x=1 和 t.co/xyz\n"
            "媒体：图片 1 张"
        )
        cleaned = strip_links(summary)
        self.assertNotIn("http", cleaned)
        self.assertNotIn("t.co", cleaned)
        self.assertIn("🍠 小红书", cleaned)
        self.assertIn("正文：详见 和", cleaned)
        self.assertIn("媒体：图片 1 张", cleaned)

    def test_preserves_versions_and_filenames(self):
        text = "v4.1.2 插件已加载，cookies/pixiv/cookies.txt 正常"
        self.assertEqual(strip_links(text), text)

    def test_empty_and_none(self):
        self.assertEqual(strip_links(""), "")
        self.assertIsNone(strip_links(None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
