# ruff: noqa: E402
"""Unit tests for the Jmcomic (禁漫天堂) extractor and handler.

Run inside AstrBot container:
    cd /AstrBot
    python /AstrBot/data/plugins/social_parser/tests/test_jmcomic.py -v
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

for candidate in Path(__file__).resolve().parents:
    if (candidate / "data" / "plugins").exists():
        root_path = str(candidate)
        if root_path not in sys.path:
            sys.path.insert(0, root_path)
        break

from PIL import Image as PILImage

from astrbot.api.message_components import File, Image
from data.plugins.social_parser.core.jmcomic import (
    DEFAULT_HTML_DOMAINS,
    JM_MESSAGE_PATTERN,
    JmcomicChapter,
    JmcomicExtractor,
    JmcomicParseError,
    JmcomicPhotoDownload,
    JmcomicResult,
    build_jm_encrypted_pdf,
    build_jm_encrypted_zip,
    build_jm_pdf,
    build_jm_zip,
    extract_jm_links,
    extract_jm_plates,
    jm_plate_to_url,
    parse_jm_link,
    parse_publish_domains,
    sanitize_filename,
)
from data.plugins.social_parser.core.jmcomic import handler as jm_handler
from data.plugins.social_parser.core.jmcomic.handler import JmcomicMixin


class DummyEvent:
    def __init__(self, message_str: str = ""):
        self.message_str = message_str
        self._llm = False

    def should_call_llm(self, value: bool):
        self._llm = value

    def plain_result(self, text: str):
        return ("plain", text)

    def chain_result(self, chain):
        return ("chain", chain)


class FakeJmExtractor:
    def __init__(self, pages_per_chapter: int = 3, chapters: int = 1):
        self.pages_per_chapter = pages_per_chapter
        self.chapters = chapters

    def parse(self, url: str) -> JmcomicResult:
        chapters = [
            JmcomicChapter(
                photo_id=str(221544 + i),
                title=f"第{i + 1}话",
                index=i + 1,
            )
            for i in range(self.chapters)
        ]
        return JmcomicResult(
            source_url=url,
            kind="album",
            album_id="221544",
            photo_id=None,
            title="测试本子",
            author="作者A",
            tags=["标签1", "标签2"],
            chapters=chapters,
            client_impl="api",
        )

    def download_photo(
        self,
        photo_id: str,
        *,
        index: int,
        title: str,
        output_dir: Path,
        limit: int | None = None,
        preferred_impl: str | None = None,
    ) -> JmcomicPhotoDownload:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        total = self.pages_per_chapter
        count = total if limit is None else min(total, max(1, int(limit)))
        paths: list[Path] = []
        for i in range(1, count + 1):
            path = output_dir / f"{photo_id}_{i:05d}.jpg"
            PILImage.new("RGB", (60, 80), (i * 40 % 255, 10, 20)).save(path, "JPEG")
            paths.append(path)
        return JmcomicPhotoDownload(
            photo_id=photo_id,
            title=title,
            index=index,
            page_count=total,
            paths=paths,
            client_impl="api",
        )


class DummyJmPlugin(JmcomicMixin):
    def __init__(self, extractor: FakeJmExtractor | None = None):
        self.jm_enabled = True
        self.jm_send_mode = "PDF"
        self.jm_max_media = 60
        self.jm_max_chapters = 1
        self.jm_keep_files = True
        self.jm_pdf_password = ""
        self.jm_extractor = extractor or FakeJmExtractor()
        self.reaction_calls = []

    async def _send_reaction_emoji(self, event, source_tag):
        self.reaction_calls.append(source_tag)


class TestJmcomicExtractor(unittest.IsolatedAsyncioTestCase):
    def test_extract_jm_links_variants(self):
        text = (
            "看这个 https://18comic.vip/album/221544/?from=search 还有 "
            "jmcomic-zzz.org/photo/221544.html，以及 "
            "https://comic18j-bubu.com/album/12345 和 "
            "https://www.jmcomic-zzz.one/photo/67890/"
        )

        links = extract_jm_links(text)

        self.assertEqual(
            links,
            [
                "https://18comic.vip/album/221544/?from=search",
                "https://jmcomic-zzz.org/photo/221544.html",
                "https://comic18j-bubu.com/album/12345",
                "https://www.jmcomic-zzz.one/photo/67890/",
            ],
        )

    def test_extract_jm_links_ignores_non_target_urls(self):
        text = (
            "https://example.com/album/221544 "
            "https://cdn-msp.jmcomic-zzz.org/media/photos/221544/00001.webp "
            "https://18comic.vip/search?q=abc "
            "https://jmcomic-zzz.org/"
        )

        self.assertEqual(extract_jm_links(text), [])
        self.assertEqual(extract_jm_links(""), [])

    def test_message_pattern_matches_like_filter_regex(self):
        self.assertIsNotNone(
            re.search(
                JM_MESSAGE_PATTERN,
                "分享 https://18comic.vip/album/221544/ 给大家",
            )
        )
        self.assertIsNotNone(
            re.search(JM_MESSAGE_PATTERN, "JMCOMIC-ZZZ.ORG/photo/123")
        )
        self.assertIsNone(re.search(JM_MESSAGE_PATTERN, "普通聊天内容"))
        self.assertIsNone(
            re.search(JM_MESSAGE_PATTERN, "https://example.com/album/123")
        )

    def test_extract_jm_plates_and_message_pattern(self):
        self.assertEqual(extract_jm_plates("禁漫车： JM1498616"), ["1498616"])
        self.assertEqual(
            extract_jm_plates("jm1498616 和 JM 654321"), ["1498616", "654321"]
        )
        self.assertEqual(extract_jm_plates("JM\u3000654321"), ["654321"])
        self.assertEqual(extract_jm_plates("JM1498616 JM1498616"), ["1498616"])
        # 避免误伤普通文本
        self.assertEqual(extract_jm_plates("JM123 太短"), [])
        self.assertEqual(
            extract_jm_plates("ABCJM1498616 XYZ1498616 JM1498616X"), []
        )
        self.assertEqual(extract_jm_plates("普通聊天 1498616"), [])
        self.assertEqual(
            jm_plate_to_url("1498616"), "https://18comic.vip/album/1498616/"
        )

        for text in (
            "JM1498616",
            "禁漫车：JM1498616",
            "求 jm 1498616",
            "https://comic18j-fufi.com/album/1498616/",
        ):
            self.assertIsNotNone(re.search(JM_MESSAGE_PATTERN, text), text)
        for text in (
            "普通聊天内容",
            "JM123",
            "jM12345x",
            "https://example.com/album/123",
        ):
            self.assertIsNone(re.search(JM_MESSAGE_PATTERN, text), text)

    def test_parse_jm_link(self):
        self.assertEqual(
            parse_jm_link("https://18comic.vip/album/221544/?from=search"),
            ("album", "221544"),
        )
        self.assertEqual(
            parse_jm_link("https://jmcomic-zzz.org/photo/221544.html"),
            ("photo", "221544"),
        )
        with self.assertRaises(JmcomicParseError):
            parse_jm_link("https://18comic.vip/search?q=abc")
        with self.assertRaises(JmcomicParseError):
            parse_jm_link("https://example.com/album/221544")

    def test_sanitize_filename(self):
        self.assertEqual(
            sanitize_filename('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j"
        )
        self.assertEqual(sanitize_filename("   "), "jmcomic")
        self.assertEqual(len(sanitize_filename("x" * 100, max_length=20)), 20)

    def test_schema_metadata_and_requirements(self):
        plugin_dir = Path(__file__).resolve().parents[1]
        schema = json.loads(
            (plugin_dir / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertIn("禁漫天堂", schema["enable_platforms"]["options"])
        self.assertIn("禁漫天堂", schema["enable_platforms"]["default"])
        jm_items = schema["jm_settings"]["items"]
        self.assertEqual(jm_items["send_mode"]["default"], "PDF")
        self.assertEqual(jm_items["pdf_password"]["default"], "")
        self.assertEqual(jm_items["max_media"]["default"], 60)
        self.assertEqual(jm_items["max_chapters"]["default"], 1)
        self.assertEqual(jm_items["client_type"]["default"], "api")

        requirements = (plugin_dir / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("jmcomic", requirements)
        self.assertIn("pyzipper", requirements)
        self.assertIn("pypdf", requirements)

        metadata = (plugin_dir / "metadata.yaml").read_text(encoding="utf-8")
        self.assertRegex(metadata, r"version: \d+\.\d+\.\d+")
        self.assertIn("禁漫天堂", metadata)

    def test_client_order_and_domain_configuration(self):
        extractor = JmcomicExtractor()
        self.assertEqual(extractor._client_order(), ["api", "html"])
        self.assertEqual(extractor._client_order("html"), ["html", "api"])
        self.assertEqual(extractor._domain_list("api"), [])
        self.assertEqual(extractor._domain_list("html"), list(DEFAULT_HTML_DOMAINS))

        extractor.configure(
            proxy_url="http://127.0.0.1:7896",
            client_type="html",
            domain="https://foo.example.com/, bar.example.org ",
            cookies="AVS=abc; remember=def",
            retry_times=1,
            concurrency=99,
        )
        self.assertEqual(
            extractor._domain_list("api"),
            ["foo.example.com", "bar.example.org"],
        )
        self.assertEqual(extractor.concurrency, 8)

        captured = {}

        def fake_construct(option_dict):
            captured.update(option_dict)
            return "OPTION"

        with patch("jmcomic.JmOption.construct", side_effect=fake_construct):
            self.assertEqual(extractor._build_option("html"), "OPTION")

        self.assertFalse(captured["log"])
        client = captured["client"]
        self.assertEqual(client["impl"], "html")
        self.assertEqual(client["domain"], ["foo.example.com", "bar.example.org"])
        self.assertEqual(client["retry_times"], 1)
        meta = client["postman"]["meta_data"]
        self.assertEqual(
            meta["proxies"],
            {"http": "http://127.0.0.1:7896", "https": "http://127.0.0.1:7896"},
        )
        self.assertEqual(meta["cookies"], {"AVS": "abc", "remember": "def"})
        self.assertFalse(captured["download"]["cache"])
        self.assertTrue(captured["download"]["image"]["decode"])

    def test_parse_publish_domains(self):
        html = (
            '<div class="international"><span>https://18comic.vip</span></div>'
            '<div class="southeast_asia"><span>jmcomic-zzz.one</span>\n'
            "<span>jmcomic-zzz.org</span></div>"
            '<div class="china"><span>https://comic18j-fufi.com</span></div>'
            '<div class="first_line"><span>https://comic18j-bubu.com</span></div>'
            '<div class="second_line"><span>https://comic18j-kiki.com</span></div>'
            '<div class="app"><span>https://jm-uu.cc/ZNPJam</span> </div>'
            "<p>discord.gg/xxx t.me/xxx https://jmcomicvv.site/</p>"
        )
        self.assertEqual(
            parse_publish_domains(html),
            [
                "18comic.vip",
                "jmcomic-zzz.one",
                "jmcomic-zzz.org",
                "comic18j-fufi.com",
                "comic18j-bubu.com",
                "comic18j-kiki.com",
            ],
        )
        self.assertEqual(parse_publish_domains(""), [])
        # 页面结构变化时的兜底扫描
        fallback = (
            "<p>新地址 https://jmcomic-new.org 请收藏，"
            "下载APP https://jm-uu.cc/ZNPJam</p>"
        )
        self.assertEqual(parse_publish_domains(fallback), ["jmcomic-new.org"])

    def test_html_domains_merge_publish_order(self):
        extractor = JmcomicExtractor()
        self.assertEqual(extractor._domain_list("html"), list(DEFAULT_HTML_DOMAINS))
        extractor._publish_domains = [
            "18comic.vip",
            "jmcomic-zzz.one",
            "jmcomic-zzz.org",
            "comic18j-fufi.com",
            "jmcomic-new.org",
        ]
        domains = extractor._domain_list("html")
        # 发布页新域名优先，其次按内置可用性排序，最后是发布页未列出的旧域名
        self.assertEqual(domains[0], "jmcomic-new.org")
        self.assertEqual(
            domains[1:5],
            [
                "jmcomic-zzz.org",
                "jmcomic-zzz.one",
                "18comic.vip",
                "comic18j-fufi.com",
            ],
        )
        self.assertIn("comic18j-kiki.com", domains)
        self.assertEqual(len(domains), len(set(domains)))

    def test_parse_refreshes_publish_domains_and_retries(self):
        extractor = JmcomicExtractor()
        extractor.configure(proxy_url="")
        extractor._new_client = lambda impl: object()
        extractor._save_domain_cache = lambda: None
        extractor._fetch_publish_domains = lambda: [
            "18comic.vip",
            "jmcomic-new.org",
        ]
        calls = {"n": 0}

        def fake_parse_album(client, url, album_id, impl):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("blocked")
            return JmcomicResult(
                source_url=url,
                kind="album",
                album_id=album_id,
                photo_id=None,
                title="t",
                author="a",
                chapters=[JmcomicChapter("1", "c1", 1)],
                client_impl=impl,
            )

        extractor._parse_album = fake_parse_album
        result = extractor.parse("https://18comic.vip/album/1498616/")

        # 第一次两个客户端都失败 -> 拉取发布页 -> 重试成功
        self.assertEqual(calls["n"], 3)
        self.assertEqual(result.client_impl, "api")
        self.assertEqual(
            extractor._publish_domains, ["18comic.vip", "jmcomic-new.org"]
        )
        self.assertEqual(extractor._html_domains()[0], "jmcomic-new.org")

    def test_parse_raises_when_refresh_fails(self):
        extractor = JmcomicExtractor()
        extractor.configure(proxy_url="")
        extractor._new_client = lambda impl: object()
        extractor._save_domain_cache = lambda: None
        fetch_calls = {"n": 0}

        def fake_fetch():
            fetch_calls["n"] += 1
            return []

        extractor._fetch_publish_domains = fake_fetch

        def always_fail(client, url, album_id, impl):
            raise RuntimeError("blocked")

        extractor._parse_album = always_fail
        with self.assertRaises(JmcomicParseError) as ctx:
            extractor.parse("https://18comic.vip/album/1498616/")
        self.assertEqual(fetch_calls["n"], 1)
        self.assertIn("blocked", str(ctx.exception))

        # 冷却期内再次失败不会重复请求发布页
        with self.assertRaises(JmcomicParseError):
            extractor.parse("https://18comic.vip/album/1498616/")
        self.assertEqual(fetch_calls["n"], 1)

    def test_domain_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "domains.json"
            with patch.object(
                JmcomicExtractor, "_domain_cache_path", return_value=cache_path
            ):
                extractor = JmcomicExtractor()
                extractor.configure(proxy_url="")
                extractor._publish_domains = ["18comic.vip", "jmcomic-new.org"]
                extractor._publish_domains_source = "https://jmcomicvv.site/"
                extractor._publish_domains_fetched_at = time.time()
                extractor._save_domain_cache()

                self.assertTrue(cache_path.exists())
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    data["html"], ["18comic.vip", "jmcomic-new.org"]
                )

                reloaded = JmcomicExtractor()
                reloaded.configure(proxy_url="")
                self.assertEqual(
                    reloaded._publish_domains,
                    ["18comic.vip", "jmcomic-new.org"],
                )
                self.assertEqual(reloaded._html_domains()[0], "jmcomic-new.org")

                # 过期缓存不再加载
                data["fetched_at"] = time.time() - 10 * 24 * 3600
                cache_path.write_text(
                    json.dumps(data, ensure_ascii=False), encoding="utf-8"
                )
                stale = JmcomicExtractor()
                stale.configure(proxy_url="")
                self.assertEqual(stale._publish_domains, [])

    def test_build_zip_and_pdf_preserve_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            paths: list[Path] = []
            for i in range(1, 4):
                p = tmp / f"page_{i}.png"
                mode = ("RGB", "RGBA", "P")[i - 1]
                img = PILImage.new(mode, (60, 80), (i * 50, 20, 30))
                img.save(p)
                paths.append(p)

            zip_path = build_jm_zip(paths, tmp / "out.zip")
            with zipfile.ZipFile(zip_path) as zf:
                self.assertEqual(zf.namelist(), ["001.png", "002.png", "003.png"])

            pdf_path = build_jm_pdf(paths, tmp / "out.pdf")
            self.assertTrue(pdf_path.exists())
            self.assertGreater(pdf_path.stat().st_size, 0)
            try:
                import fitz

                with fitz.open(pdf_path) as doc:
                    self.assertEqual(doc.page_count, 3)
            except ImportError:
                self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))

            with self.assertRaises(JmcomicParseError):
                build_jm_zip([], tmp / "empty.zip")
            with self.assertRaises(JmcomicParseError):
                build_jm_pdf([], tmp / "empty.pdf")

    def test_build_summary(self):
        result = JmcomicResult(
            source_url="https://18comic.vip/album/221544/",
            kind="album",
            album_id="221544",
            photo_id=None,
            title="测试本子",
            author="作者A",
            tags=["标签1", "标签2"],
            chapters=[
                JmcomicChapter("221544", "第1话", 1),
                JmcomicChapter("221545", "第2话", 2),
            ],
            client_impl="api",
        )
        download = JmcomicPhotoDownload(
            photo_id="221544",
            title="第1话",
            index=1,
            page_count=40,
            paths=[Path("a.jpg")] * 10,
            failed_indexes=[3, 5],
            client_impl="api",
        )

        summary = JmcomicMixin._build_jmcomic_summary(
            result,
            downloads=[download],
            image_count=10,
            display_link="https://18comic.vip/album/221544/",
            plate="JM1498616",
            password="JM1498616",
        )

        self.assertIn("📚 禁漫天堂", summary)
        self.assertIn("作者：作者A", summary)
        self.assertIn("标题：测试本子", summary)
        self.assertIn("车牌：JM1498616", summary)
        self.assertIn("密码：JM1498616", summary)
        self.assertIn("章节：共 2 章，已解析 1 章", summary)
        self.assertIn("页数：10 页（失败 2 页，共 40 页，已按上限截断）", summary)
        self.assertIn("标签：标签1 / 标签2", summary)
        self.assertNotIn("链接：", summary)
        self.assertNotIn("http", summary)
        # 车牌 -> 密码 -> 页数 的先后顺序
        self.assertLess(summary.index("车牌："), summary.index("密码："))
        self.assertLess(summary.index("密码："), summary.index("页数："))

    def test_resolve_jm_password(self):
        result = JmcomicResult(
            source_url="https://18comic.vip/album/1498616/",
            kind="album",
            album_id="1498616",
            photo_id=None,
            title="t",
            author="a",
        )
        self.assertEqual(
            JmcomicMixin._resolve_jm_password("JM1498616", result, ""), "JM1498616"
        )
        # 没有车牌时按本子编号生成
        self.assertEqual(
            JmcomicMixin._resolve_jm_password(None, result, ""), "JM1498616"
        )
        self.assertEqual(
            JmcomicMixin._resolve_jm_password("1498616", result, ""), "JM1498616"
        )
        # 自定义密码优先
        self.assertEqual(
            JmcomicMixin._resolve_jm_password("JM1498616", result, "my-secret"),
            "my-secret",
        )
        # 配置为关闭时不加密
        for value in ("off", "OFF", "none", "关闭", "不加密"):
            self.assertEqual(
                JmcomicMixin._resolve_jm_password("JM1498616", result, value), ""
            )
        empty = JmcomicResult(
            source_url="", kind="album", album_id="", photo_id=None, title="", author=""
        )
        self.assertEqual(JmcomicMixin._resolve_jm_password(None, empty, ""), "")

    def test_build_jm_encrypted_zip(self):
        import pyzipper

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf = tmp / "demo.pdf"
            pdf.write_bytes(b"%PDF-1.4 demo content")
            zip_path = build_jm_encrypted_zip([pdf], tmp / "demo.zip", "JM1498616")
            self.assertEqual(zip_path, tmp / "demo.zip")
            self.assertTrue(zip_path.exists())

            with self.assertRaises(RuntimeError):
                with pyzipper.AESZipFile(zip_path) as zf:
                    zf.read("demo.pdf")

            with self.assertRaises(RuntimeError):
                with pyzipper.AESZipFile(zip_path) as zf:
                    zf.setpassword(b"wrong-password")
                    zf.read("demo.pdf")

            with pyzipper.AESZipFile(zip_path) as zf:
                zf.setpassword(b"JM1498616")
                self.assertEqual(zf.namelist(), ["demo.pdf"])
                self.assertTrue(zf.read("demo.pdf").startswith(b"%PDF"))

            with self.assertRaises(JmcomicParseError):
                build_jm_encrypted_zip([], tmp / "empty.zip", "JM1498616")
            with self.assertRaises(JmcomicParseError):
                build_jm_encrypted_zip([pdf], tmp / "nopwd.zip", "")

    def test_build_jm_encrypted_pdf(self):
        from pypdf import PasswordType, PdfReader

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            image = tmp / "page.png"
            PILImage.new("RGB", (60, 80), (200, 30, 40)).save(image)
            plain_pdf = build_jm_pdf([image], tmp / "plain.pdf")
            pdf_path = build_jm_encrypted_pdf(
                plain_pdf, tmp / "secret.pdf", "JM1498616"
            )
            self.assertEqual(pdf_path, tmp / "secret.pdf")
            self.assertTrue(pdf_path.exists())
            self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))

            reader = PdfReader(str(pdf_path))
            self.assertTrue(reader.is_encrypted)
            self.assertEqual(
                reader.decrypt("wrong-password"), PasswordType.NOT_DECRYPTED
            )
            self.assertGreater(
                int(reader.decrypt("JM1498616")), int(PasswordType.NOT_DECRYPTED)
            )
            self.assertEqual(len(reader.pages), 1)

            with self.assertRaises(JmcomicParseError):
                build_jm_encrypted_pdf(plain_pdf, tmp / "nopwd.pdf", "")

    async def test_process_jmcomic_pdf_flow_and_cleanup(self):
        event = DummyEvent("https://18comic.vip/album/221544/")
        plugin = DummyJmPlugin()

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/221544/"
                ):
                    results.append(result)

            self.assertEqual(plugin.reaction_calls, [""])
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0][0], "plain")
            self.assertIn("测试本子", results[0][1])
            # 链接解析没有车牌时，密码按本子编号生成 JM<album_id>
            self.assertIn("密码：JM221544", results[0][1])
            self.assertNotIn("车牌：", results[0][1])
            self.assertEqual(results[1][0], "chain")
            file_component = results[1][1][0]
            self.assertIsInstance(file_component, File)
            # 直接发送加密 PDF（不再套 ZIP）
            self.assertTrue(file_component.name.endswith(".pdf"))
            bundle_path = Path(file_component.file)
            self.assertTrue(bundle_path.exists())
            self.assertFalse(any(cache_root.rglob("*.zip")))
            self.assertFalse(any(cache_root.rglob("*.plain.pdf")))

            from pypdf import PasswordType, PdfReader

            reader = PdfReader(str(bundle_path))
            self.assertTrue(reader.is_encrypted)
            self.assertEqual(
                reader.decrypt("wrong-password"), PasswordType.NOT_DECRYPTED
            )
            self.assertGreater(
                int(reader.decrypt("JM221544")), int(PasswordType.NOT_DECRYPTED)
            )
            self.assertEqual(len(reader.pages), 3)

            # keep_files=True：保留缓存文件
            self.assertTrue(any(cache_root.iterdir()))

    async def test_process_jmcomic_pdf_password_modes(self):
        from pypdf import PasswordType, PdfReader

        event = DummyEvent("禁漫车： JM1498616")

        # 车牌触发：密码默认为车牌
        plugin = DummyJmPlugin()
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/1498616/", plate="JM1498616"
                ):
                    results.append(result)

            self.assertIn("车牌：JM1498616", results[0][1])
            self.assertIn("密码：JM1498616", results[0][1])
            pdf_path = Path(results[1][1][0].file)
            self.assertTrue(pdf_path.name.endswith(".pdf"))
            reader = PdfReader(str(pdf_path))
            self.assertTrue(reader.is_encrypted)
            self.assertEqual(
                reader.decrypt("wrong-password"), PasswordType.NOT_DECRYPTED
            )
            self.assertGreater(
                int(reader.decrypt("JM1498616")), int(PasswordType.NOT_DECRYPTED)
            )

        # 自定义密码
        plugin = DummyJmPlugin()
        plugin.jm_pdf_password = "my-secret"
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/1498616/", plate="JM1498616"
                ):
                    results.append(result)

            self.assertIn("密码：my-secret", results[0][1])
            pdf_path = Path(results[1][1][0].file)
            self.assertTrue(pdf_path.name.endswith(".pdf"))
            reader = PdfReader(str(pdf_path))
            self.assertTrue(reader.is_encrypted)
            self.assertGreater(
                int(reader.decrypt("my-secret")), int(PasswordType.NOT_DECRYPTED)
            )

        # 配置为 off：不加密，直接发送 PDF，摘要不显示密码
        plugin = DummyJmPlugin()
        plugin.jm_pdf_password = "off"
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/1498616/", plate="JM1498616"
                ):
                    results.append(result)

            self.assertNotIn("密码：", results[0][1])
            pdf_path = Path(results[1][1][0].file)
            self.assertTrue(pdf_path.name.endswith(".pdf"))
            reader = PdfReader(str(pdf_path))
            self.assertFalse(reader.is_encrypted)

    async def test_process_jmcomic_zip_truncates_and_cleans_up(self):
        event = DummyEvent("https://18comic.vip/album/221544/")
        plugin = DummyJmPlugin()
        plugin.jm_send_mode = "ZIP"
        plugin.jm_max_media = 2
        plugin.jm_keep_files = False

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/221544/"
                ):
                    results.append(result)

            self.assertEqual(len(results), 2)
            self.assertIn("页数：2 页（共 3 页，已按上限截断）", results[0][1])
            file_component = results[1][1][0]
            self.assertIsInstance(file_component, File)
            self.assertTrue(file_component.name.endswith(".zip"))
            # keep_files=False：发送完成后清理本次缓存目录
            self.assertFalse(cache_root.exists() and any(cache_root.iterdir()))

    async def test_process_jmcomic_image_mode_sends_one_message_per_page(self):
        event = DummyEvent("https://18comic.vip/album/221544/")
        plugin = DummyJmPlugin()
        plugin.jm_send_mode = "图片"

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_root = Path(tmpdir) / "jmcomic"
            with patch.object(
                jm_handler, "get_jmcomic_cache_path", return_value=cache_root
            ), patch.object(jm_handler.asyncio, "sleep", AsyncMock()):
                results = []
                async for result in plugin._process_jmcomic(
                    event, "https://18comic.vip/album/221544/"
                ):
                    results.append(result)

            self.assertEqual(len(results), 4)  # 摘要 + 3 张图片
            self.assertEqual(results[0][0], "plain")
            for item in results[1:]:
                self.assertEqual(item[0], "chain")
                self.assertIsInstance(item[1][0], Image)

    async def test_handle_jmcomic_entry_extracts_first_link(self):
        event = DummyEvent("看 https://jmcomic-zzz.org/photo/221544/")
        plugin = DummyJmPlugin()
        plugin._is_self_message = lambda e: False
        plugin._is_bot_muted = AsyncMock(return_value=False)
        plugin.handle_jmcomic = JmcomicMixin.handle_jmcomic.__get__(plugin, DummyJmPlugin)

        called = []

        async def fake_process(self, ev, link, *, plate=None):
            called.append((link, plate))
            yield ("ok", link)

        plugin._process_jmcomic = fake_process.__get__(plugin, DummyJmPlugin)
        results = []
        async for item in plugin.handle_jmcomic(event):
            results.append(item)

        self.assertEqual(
            called, [("https://jmcomic-zzz.org/photo/221544/", None)]
        )
        self.assertEqual(results, [("ok", "https://jmcomic-zzz.org/photo/221544/")])

    async def test_handle_jmcomic_entry_matches_plate(self):
        event = DummyEvent("禁漫车： JM1498616")
        plugin = DummyJmPlugin()
        plugin._is_self_message = lambda e: False
        plugin._is_bot_muted = AsyncMock(return_value=False)
        plugin.handle_jmcomic = JmcomicMixin.handle_jmcomic.__get__(plugin, DummyJmPlugin)

        called = []

        async def fake_process(self, ev, link, *, plate=None):
            called.append((link, plate))
            yield ("ok", link)

        plugin._process_jmcomic = fake_process.__get__(plugin, DummyJmPlugin)
        results = []
        async for item in plugin.handle_jmcomic(event):
            results.append(item)

        self.assertEqual(
            called, [("https://18comic.vip/album/1498616/", "JM1498616")]
        )
        self.assertEqual(results, [("ok", "https://18comic.vip/album/1498616/")])


if __name__ == "__main__":
    unittest.main()