"""小红书内容提取器 - 基于 astrbot_plugin_parser 参考实现重写"""

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from astrbot.api import logger

# region 常量
XHS_REQUEST_TIMEOUT_SEC = 30.0
XHS_SHORT_LINK_PATTERN = (
    r"(?:https?://)?(?:www\.)?xhslink\.(?:com|cn)/[A-Za-z0-9._?%&+=/#@-]+"
)
_XHS_NOTE_PATH = r"/(?:explore|discovery/item|user/profile/[0-9a-zA-Z]+)/"
XHS_MESSAGE_PATTERN = (
    r"(?s).*(?:"
    + XHS_SHORT_LINK_PATTERN
    + rf"|(?:https?://)?(?:www\.)?xiaohongshu\.com{_XHS_NOTE_PATH}[0-9a-zA-Z]+)"
)

# User-Agent
_XHS_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_XHS_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/16.6 Mobile/15E148 Safari/604.1 Edg/132.0.0.0"
)
_XHS_DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# 通用 headers
_COMMON_HEADERS = {
    "User-Agent": _XHS_DESKTOP_UA,
}

# headers (用于短链接重定向)
XHS_HEADERS = {
    "User-Agent": _XHS_MOBILE_UA,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "origin": "https://www.xiaohongshu.com",
    "referer": "https://www.xiaohongshu.com/",
    "x-requested-with": "XMLHttpRequest",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}

# explore 页面 headers（完整浏览器导航头，降低触发风控验证的概率）
_EXPLORE_HEADERS = {
    "User-Agent": _XHS_DESKTOP_UA,
    "accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "referer": "https://www.xiaohongshu.com/",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
}


_SHORT_RE = re.compile(XHS_SHORT_LINK_PATTERN, re.IGNORECASE)
_NOTE_ID_RE = re.compile(rf"{_XHS_NOTE_PATH}(?P<id>[0-9a-zA-Z]+)", re.IGNORECASE)
_LONG_RE = re.compile(
    rf"(?:https?://)?(?:www\.)?xiaohongshu\.com{_XHS_NOTE_PATH}[0-9a-zA-Z]+[A-Za-z0-9._%?&+=/#@-]*",
    re.IGNORECASE,
)
# endregion


def extract_xhs_links(text: str) -> list[str]:
    """从文本中提取所有小红书链接"""
    links = []
    # 短链接
    for match in _SHORT_RE.finditer(text):
        url = match.group(0)
        if not url.startswith("http"):
            url = "https://" + url
        links.append(url)
    # 长链接
    for match in _LONG_RE.finditer(text):
        url = match.group(0)
        if not url.startswith("http"):
            url = "https://" + url
        if url not in links:
            links.append(url)
    return links


# region 数据类
@dataclass(slots=True)
class XiaohongshuResult:
    title: str | None
    author: str | None
    text: str | None
    image_urls: list[str]
    file_ids: list[str]  # 用于尝试下载原图
    video_url: str | None
    cover_url: str | None
    source_url: str
    note_id: str | None = None
    live_photo_urls: list[str] = field(default_factory=list)
    image_url_candidates: list[list[str]] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)
    live_photo_url_candidates: list[list[str]] = field(default_factory=list)


class XiaohongshuParseError(RuntimeError):
    pass


class XiaohongshuRetryableError(XiaohongshuParseError):
    """可重试的解析错误（网络抖动、临时服务异常等）"""

    pass


# endregion


class XiaohongshuExtractor:
    """小红书内容提取器"""

    def __init__(
        self,
        timeout: float = XHS_REQUEST_TIMEOUT_SEC,
    ):
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    async def parse(self, text_or_url: str) -> XiaohongshuResult:
        """解析小红书链接"""
        url = text_or_url.strip()
        if not url.startswith("http"):
            url = "https://" + url

        # 整个解析流程复用同一个 ClientSession：短链重定向、explore、discovery
        # 共享服务端下发的访客 Cookie，避免每次都像全新的可疑会话而触发验证码。
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            # 短链接需要先获取重定向目标
            if _SHORT_RE.search(url):
                url = await self._get_redirect_url(url, session)
                logger.debug("XHS short url resolved: %s", url)

            # 提取 note_id
            match = _NOTE_ID_RE.search(url)
            if not match:
                raise XiaohongshuParseError(f"无法从URL提取笔记ID: {url}")
            note_id = match.group("id")
            logger.debug("XHS note id: %s", note_id)

            # 构建 explore URL（比 discovery/item 更稳定）
            # 保留原始查询参数
            query_string = ""
            if "?" in url:
                query_string = "?" + url.split("?", 1)[1]
            explore_url = f"https://www.xiaohongshu.com/explore/{note_id}{query_string}"

            # 尝试 explore 页面解析
            explore_error: Exception | None = None
            try:
                return await self._parse_explore(explore_url, note_id, session)
            except XiaohongshuParseError as exc:
                explore_error = exc
                logger.debug("XHS explore parse failed (%s), trying discovery", exc)

            # 回退到 discovery 解析
            if "/discovery/item/" in url:
                return await self._parse_discovery(url, session)

            if explore_error is not None:
                raise explore_error
            raise XiaohongshuParseError("无法解析小红书内容")

    async def _get_redirect_url(
        self, url: str, session: aiohttp.ClientSession | None = None
    ) -> str:
        """获取短链接重定向目标（单次重定向）"""
        owns_session = session is None
        if session is None:
            session = aiohttp.ClientSession(timeout=self.timeout)
        try:
            async with session.get(
                url, headers=XHS_HEADERS, allow_redirects=False
            ) as resp:
                if resp.status in (429,) or resp.status >= 500:
                    raise XiaohongshuRetryableError(
                        f"短链接请求临时失败: {resp.status}"
                    )
                if resp.status >= 400:
                    raise XiaohongshuParseError(f"短链接请求失败: {resp.status}")
                location = resp.headers.get("Location", url)
                return location
        except asyncio.TimeoutError as e:
            timeout_sec = getattr(self.timeout, "total", None)
            timeout_label = (
                f"{timeout_sec:.0f}s"
                if isinstance(timeout_sec, (int, float))
                else "unknown"
            )
            raise XiaohongshuRetryableError(f"短链接跳转超时 ({timeout_label})") from e
        except aiohttp.ClientError as e:
            raise XiaohongshuRetryableError(f"短链接请求网络异常: {e}") from e
        finally:
            if owns_session:
                await session.close()

    @staticmethod
    def _xhs_is_antibot_url(url: str) -> bool:
        """判断最终 URL 是否被重定向到小红书登录 / 风控验证页。"""
        low = (url or "").lower()
        return any(
            token in low
            for token in (
                "/website-login",
                "/web-login",
                "/captcha",
                "verifytype=",
                "verifyuuid=",
            )
        )

    @staticmethod
    def _xhs_is_antibot_html(html: str) -> bool:
        """判断响应 HTML 是否为反爬验证 / 登录拦截页。"""
        if not html:
            return False
        if "window.__INITIAL_STATE__" in html:
            return False
        low = html.lower()
        return any(
            token in low
            for token in (
                "website-login",
                "web-login",
                "captcha",
                "verifytype",
                "verifyuuid",
                "安全验证",
                "滑块验证",
            )
        )

    def _raise_if_antibot(self, final_url: str, html: str) -> None:
        if self._xhs_is_antibot_url(final_url) or self._xhs_is_antibot_html(html):
            raise XiaohongshuRetryableError(
                "小红书触发风控验证（非内容删除），请稍后重试或降低解析频率"
            )

    async def _parse_explore(
        self,
        url: str,
        note_id: str,
        session: aiohttp.ClientSession | None = None,
    ) -> XiaohongshuResult:
        """解析 explore 页面"""
        owns_session = session is None
        if session is None:
            session = aiohttp.ClientSession(timeout=self.timeout)
        try:
            async with session.get(
                url, headers=_EXPLORE_HEADERS, allow_redirects=True
            ) as resp:
                logger.debug(
                    "XHS explore url: %s, status: %s", resp.url, resp.status
                )
                if resp.status in (429,) or resp.status >= 500:
                    raise XiaohongshuRetryableError(
                        f"explore 页面临时失败: {resp.status}"
                    )
                if resp.status != 200:
                    raise XiaohongshuParseError(f"页面请求失败: {resp.status}")
                final_url = str(resp.url)
                html = await resp.text()
        except asyncio.TimeoutError as e:
            timeout_sec = getattr(self.timeout, "total", None)
            timeout_label = (
                f"{timeout_sec:.0f}s"
                if isinstance(timeout_sec, (int, float))
                else "unknown"
            )
            raise XiaohongshuRetryableError(
                f"explore 页面请求超时 ({timeout_label})"
            ) from e
        except aiohttp.ClientError as e:
            raise XiaohongshuRetryableError(f"explore 页面网络异常: {e}") from e
        finally:
            if owns_session:
                await session.close()

        self._raise_if_antibot(final_url, html)
        json_obj = self._extract_initial_state(html)

        # 路径: ["note"]["noteDetailMap"][note_id]["note"]
        note_data = (
            json_obj.get("note", {})
            .get("noteDetailMap", {})
            .get(note_id, {})
            .get("note", {})
        )
        if not note_data:
            raise XiaohongshuParseError("无法找到笔记详情数据")

        return self._build_result_from_note(note_data, url)

    async def _parse_discovery(
        self, url: str, session: aiohttp.ClientSession | None = None
    ) -> XiaohongshuResult:
        """解析 discovery 页面"""
        owns_session = session is None
        if session is None:
            session = aiohttp.ClientSession(timeout=self.timeout)
        try:
            async with session.get(
                url, headers=_EXPLORE_HEADERS, allow_redirects=True
            ) as resp:
                logger.debug(
                    "XHS discovery url: %s, status: %s", resp.url, resp.status
                )
                if resp.status in (429,) or resp.status >= 500:
                    raise XiaohongshuRetryableError(
                        f"discovery 页面临时失败: {resp.status}"
                    )
                if resp.status != 200:
                    raise XiaohongshuParseError(f"页面请求失败: {resp.status}")
                final_url = str(resp.url)
                html = await resp.text()
        except asyncio.TimeoutError as e:
            timeout_sec = getattr(self.timeout, "total", None)
            timeout_label = (
                f"{timeout_sec:.0f}s"
                if isinstance(timeout_sec, (int, float))
                else "unknown"
            )
            raise XiaohongshuRetryableError(
                f"discovery 页面请求超时 ({timeout_label})"
            ) from e
        except aiohttp.ClientError as e:
            raise XiaohongshuRetryableError(f"discovery 页面网络异常: {e}") from e
        finally:
            if owns_session:
                await session.close()

        self._raise_if_antibot(final_url, html)
        json_obj = self._extract_initial_state(html)

        note_data_wrapper = json_obj.get("noteData")
        if not note_data_wrapper:
            raise XiaohongshuParseError("无法找到 noteData")

        preload_data = note_data_wrapper.get("normalNotePreloadData", {})
        note_data = note_data_wrapper.get("data", {}).get("noteData", {})
        if not note_data:
            raise XiaohongshuParseError("无法找到 noteData.data.noteData")

        return self._build_result_from_note(note_data, url, preload_data)

    @staticmethod
    def _extract_balanced_json(text: str) -> str | None:
        """从 text 起始处按括号配对截取第一个完整 JSON 对象 / 数组。

        不能直接用 ``(.*?)</script>``：页面数据里若出现提前的闭合标签或换行，
        会在中途截断，表现为 json.loads 在末尾报 Expecting value。
        """
        depth = 0
        start: int | None = None
        in_string = False
        escaped = False
        for index, ch in enumerate(text):
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch in "{[":
                if depth == 0:
                    start = index
                depth += 1
            elif ch in "}]":
                if depth > 0:
                    depth -= 1
                    if depth == 0 and start is not None:
                        return text[start : index + 1]
        return None

    @staticmethod
    def _sanitize_js_literals(text: str) -> str:
        """把 JSON 字符串外部出现的 JS 字面量替换为合法 JSON 值。

        只替换字符串外部的独立 token，避免误改正文内容里的 "undefined" 文本。
        """
        out: list[str] = []
        i = 0
        length = len(text)
        in_string = False
        escaped = False

        def find_matching_paren(start: int) -> int:
            depth = 0
            inner_string = False
            inner_escaped = False
            for index in range(start, length):
                ch = text[index]
                if inner_string:
                    if inner_escaped:
                        inner_escaped = False
                    elif ch == "\\":
                        inner_escaped = True
                    elif ch == '"':
                        inner_string = False
                    continue
                if ch == '"':
                    inner_string = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return index
            return -1

        replacements = {
            "undefined": "null",
            "void 0": "null",
            "NaN": "null",
            "Infinity": "null",
        }
        while i < length:
            ch = text[i]
            if in_string:
                out.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
                continue
            if text.startswith("new", i) and (
                i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_$")
            ):
                wrapper = re.match(r"new\s+(Set|Map)\s*\(", text[i:])
                if wrapper:
                    kind = wrapper.group(1)
                    open_index = i + wrapper.end() - 1
                    close_index = find_matching_paren(open_index)
                    if close_index != -1:
                        inner = text[open_index + 1 : close_index].strip()
                        sanitized_inner = XiaohongshuExtractor._sanitize_js_literals(
                            inner
                        )
                        if kind == "Set":
                            if not sanitized_inner:
                                out.append("[]")
                            elif sanitized_inner.startswith("["):
                                out.append(sanitized_inner)
                            else:
                                out.append("[" + sanitized_inner + "]")
                        else:
                            if sanitized_inner.startswith("{"):
                                out.append(sanitized_inner)
                            else:
                                out.append("{}")
                        i = close_index + 1
                        continue
            if ch == "-" and text.startswith("-Infinity", i):
                end = i + len("-Infinity")
                if end >= length or not (text[end].isalnum() or text[end] in "_$"):
                    out.append("null")
                    i = end
                    continue
            matched = False
            for token, replacement in replacements.items():
                if not text.startswith(token, i):
                    continue
                end = i + len(token)
                before_ok = i == 0 or not (
                    text[i - 1].isalnum() or text[i - 1] in "_$"
                )
                after_ok = end >= length or not (
                    text[end].isalnum() or text[end] in "_$"
                )
                if before_ok and after_ok:
                    out.append(replacement)
                    i = end
                    matched = True
                    break
            if matched:
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _extract_initial_state(self, html: str) -> dict[str, Any]:
        """从HTML中提取 __INITIAL_STATE__ JSON"""
        anchor = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
        json_str = ""
        if anchor:
            json_str = self._extract_balanced_json(html[anchor.end() :]) or ""

        if not json_str:
            # 兼容旧页面 / 结构略有差异的情况
            legacy = re.search(
                r"window\.__INITIAL_STATE__\s*=\s*(.*?)</script>",
                html,
                flags=re.DOTALL,
            )
            if legacy:
                json_str = legacy.group(1).strip().rstrip(";").strip()

        if not json_str:
            if self._xhs_is_antibot_html(html):
                raise XiaohongshuRetryableError(
                    "小红书触发风控验证（非内容删除），请稍后重试或降低解析频率"
                )
            raise XiaohongshuParseError(
                "未能获取小红书笔记数据（页面无 __INITIAL_STATE__，"
                "可能为链接失效或页面结构变更）"
            )

        sanitized = self._sanitize_js_literals(json_str)
        try:
            value, _end = json.JSONDecoder().raw_decode(sanitized)
            if not isinstance(value, dict):
                raise ValueError("INITIAL_STATE 不是 JSON 对象")
            return value
        except Exception as e:
            pos = getattr(e, "pos", None)
            snippet = ""
            if isinstance(pos, int):
                snippet = sanitized[max(0, pos - 80) : pos + 80]
            logger.debug(
                "XHS __INITIAL_STATE__ JSON 解析失败: %s, 片段: %r",
                e,
                snippet,
            )
            raise XiaohongshuParseError(f"JSON解析失败: {e}") from e

    def _build_result_from_note(
        self,
        note: dict[str, Any],
        source_url: str,
        preload: dict[str, Any] | None = None,
    ) -> XiaohongshuResult:
        """从笔记数据构建结果"""
        # 标题和描述
        title = note.get("title") or note.get("shareTitle") or ""
        desc = note.get("desc") or note.get("shareDesc") or ""

        # 作者
        user = note.get("user") or note.get("author") or {}
        author = user.get("nickname") or user.get("nickName") or user.get("name")

        # 图片列表 - 获取 URL 和 fileId
        image_list = note.get("imageList") or []
        image_urls = []
        image_url_candidates = []
        file_ids = []
        live_photo_urls = []
        live_photo_url_candidates = []
        for i, img in enumerate(image_list):
            if isinstance(img, dict):
                # 记录详细的图片数据以便排查旧版笔记
                logger.debug("XHS Image[%d] full data: %s", i, img)

                # 获取图片 URL
                img_url = self._get_original_image_url(img)
                if img_url:
                    image_urls.append(img_url)
                    image_url_candidates.append(self._extract_image_urls(img))
                    file_ids.append(self._get_file_id_from_image(img))
                live_photo_candidates = self._extract_stream_urls(img.get("stream"))
                if live_photo_candidates:
                    live_photo_urls.append(live_photo_candidates[0])
                    live_photo_url_candidates.append(live_photo_candidates)

        logger.debug("XHS Extracted file_ids: %s", file_ids)

        # 视频
        video_urls = self._extract_video_urls(note)
        video_url = video_urls[0] if video_urls else None

        # 封面（视频的第一帧或第一张图片）
        cover_url = None
        if preload:
            # preload 中的图片通常是无水印的
            preload_images = preload.get("imagesList") or []
            if preload_images and isinstance(preload_images[0], dict):
                cover_url = preload_images[0].get("urlSizeLarge") or preload_images[
                    0
                ].get("url")
        if not cover_url and image_urls:
            cover_url = image_urls[0]

        note_type = note.get("type", "")
        note_id = note.get("noteId") or note.get("id")

        logger.debug(
            "XHS 解析完成: type=%s, images=%d, live_photos=%d, video=%s",
            note_type,
            len(image_urls),
            len(live_photo_urls),
            "有" if video_url else "无",
        )

        return XiaohongshuResult(
            title=title if title else None,
            author=author,
            text=desc if desc else None,
            image_urls=image_urls,
            file_ids=file_ids,
            video_url=video_url,
            cover_url=cover_url,
            source_url=source_url,
            note_id=note_id,
            live_photo_urls=live_photo_urls,
            image_url_candidates=image_url_candidates,
            video_urls=video_urls,
            live_photo_url_candidates=live_photo_url_candidates,
        )

    def _extract_image_urls(self, img: dict[str, Any]) -> list[str]:
        candidates: list[str] = []
        for key in ("urlDefault", "url", "urlPre"):
            url = img.get(key)
            if not isinstance(url, str) or not url:
                continue
            clean_url = url.split("!", 1)[0]
            if clean_url not in candidates:
                candidates.append(clean_url)
        return candidates

    def _get_original_image_url(self, img: dict[str, Any]) -> str | None:
        """从图片对象获取最佳图片 URL

        优先级：
        1. urlDefault (高清，通常可用)
        2. url (普通)
        如果有 cookies，会在 handler 层尝试 ci.xiaohongshu.com 原图
        """
        # 优先使用 urlDefault（高清预览，通常可用）
        candidates = self._extract_image_urls(img)
        return candidates[0] if candidates else None

    def _get_file_id_from_image(self, img: dict[str, Any]) -> str | None:
        """从图片对象提取 fileId，用于构建原图 URL"""
        # 1. 尝试从字段获取
        file_id = img.get("fileId") or img.get("file_id") or img.get("traceId")

        # 2. 如果字段没有，从 urlDefault / url / urlPre 中提取
        if not file_id:
            for key in ("urlDefault", "url", "urlPre"):
                url = img.get(key)
                if isinstance(url, str) and url:
                    extracted = self._extract_file_id_from_url(url)
                    if extracted:
                        file_id = extracted
                        # logger.debug("XHS 从 URL %s 提取到 fileId: %s", key, file_id)
                        break

        if file_id and "!" in file_id:
            file_id = file_id.split("!", 1)[0]

        return file_id

    @staticmethod
    def _extract_file_id_from_url(url: str) -> str | None:
        """从 URL 中提取 fileId"""
        if not url:
            return None
        # 常见格式：
        # 1. .../spectrum/1040g0k...
        # 2. .../notes_pre_post/1040g0k...
        # 3. .../1040g0k... (直接文件名)

        # 匹配 spectrum 后的 id
        if "spectrum/" in url:
            match = re.search(r"spectrum/([a-zA-Z0-9]+)", url)
            if match:
                return match.group(1)

        # 匹配直接的文件名（通常是20位以上的字母数字组合）
        # 排除 !style, ? 等后缀
        base_name = url.split("?")[0].split("!")[0]
        base_name = base_name.split("/")[-1]

        if len(base_name) > 20 and re.match(r"^[a-zA-Z0-9]+$", base_name):
            return base_name

        return None

    def _extract_video_url(self, note: dict[str, Any]) -> str | None:
        """提取视频URL"""
        urls = self._extract_video_urls(note)
        return urls[0] if urls else None

    def _extract_video_urls(self, note: dict[str, Any]) -> list[str]:
        """按编码优先级提取视频及其备用 URL。"""
        if note.get("type") != "video":
            return []

        video = note.get("video")
        if not isinstance(video, dict):
            return []

        media = video.get("media")
        if not isinstance(media, dict):
            return []

        return self._extract_stream_urls(media.get("stream"), prefer_h265=True)

    @staticmethod
    def _extract_stream_url(stream: Any, *, prefer_h265: bool = False) -> str | None:
        urls = XiaohongshuExtractor._extract_stream_urls(
            stream, prefer_h265=prefer_h265
        )
        return urls[0] if urls else None

    @staticmethod
    def _extract_stream_urls(stream: Any, *, prefer_h265: bool = False) -> list[str]:
        if not isinstance(stream, dict):
            return []
        codecs = (
            ("h265", "h264", "av1", "h266")
            if prefer_h265
            else (
                "h264",
                "h265",
                "av1",
                "h266",
            )
        )
        candidates: list[str] = []
        for codec in codecs:
            codec_streams = stream.get(codec)
            if isinstance(codec_streams, list):
                for codec_stream in codec_streams:
                    if not isinstance(codec_stream, dict):
                        continue
                    urls = [codec_stream.get("masterUrl")]
                    backup_urls = codec_stream.get("backupUrls") or codec_stream.get(
                        "backupUrl"
                    )
                    if isinstance(backup_urls, str):
                        urls.append(backup_urls)
                    elif isinstance(backup_urls, list):
                        urls.extend(backup_urls)
                    for url in urls:
                        if isinstance(url, str) and url and url not in candidates:
                            candidates.append(url)
                            logger.debug("XHS video codec: %s", codec)

        return candidates


# 导出
__all__ = [
    "XHS_HEADERS",
    "XHS_MESSAGE_PATTERN",
    "XHS_REQUEST_TIMEOUT_SEC",
    "XHS_SHORT_LINK_PATTERN",
    "XiaohongshuExtractor",
    "XiaohongshuParseError",
    "XiaohongshuRetryableError",
    "XiaohongshuResult",
    "extract_xhs_links",
]
