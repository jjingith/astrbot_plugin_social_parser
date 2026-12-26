"""本项目自有的解析逻辑（X/YouTube/Instagram/TikTok/微博/Pixiv），以 Mixin 形式并入 link_resolver 架构。"""

import asyncio
import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests
import urllib3
from yt_dlp import YoutubeDL

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File, Image, Video

from ..common.media_flip import flip_media_vertical_sync
from ..common.text_utils import strip_links

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_PLUGIN_ROOT = Path(__file__).resolve().parents[2]


class SocialYtdlpMixin:
    @staticmethod
    def _sp_coerce_text(value: object) -> str:
        """把各平台返回的正文统一为字符串。

        fxtwitter 新版会把 tweet.text 置空、把正文放进 tweet.raw_text 对象：
        ``{"text": "..."}``。若不归一化，后续 ``text[:30]`` 会抛
        ``KeyError: slice(...)``，``text.strip()`` 会抛 ``AttributeError``。
        """
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for key in ("text", "raw_text", "full_text", "display_text", "content"):
                inner = value.get(key)
                if isinstance(inner, str) and inner.strip():
                    return inner
                if isinstance(inner, dict):
                    nested = inner.get("text")
                    if isinstance(nested, str) and nested.strip():
                        return nested
            return ""
        if isinstance(value, (list, tuple)):
            parts = [
                part
                for part in (SocialYtdlpMixin._sp_coerce_text(item) for item in value)
                if part
            ]
            return "\n".join(parts)
        return str(value)

    def _sp_setup(self) -> None:
        self.config = self.config or {}
        self.social_pattern = re.compile(
            r"(?:https?://)?(?:[a-zA-Z0-9\-]+\.)?(?:"
            r"youtube\.com|youtu\.be|"
            r"x\.com|twitter\.com|"
            r"instagram\.com|"
            r"weibo\.com|weibo\.cn|t\.cn|"
            r"tiktok\.com|"
            r"artstation\.com|"
            r"pixiv\.net|pixiv\.me|"
            r"douyin\.com|iesdouyin\.com"
            r")",
            re.IGNORECASE,
        )
        # 抖音链接由 link_resolver 解析，本插件继承其正则用于识别后跳过
        self.douyin_pattern = re.compile(
            r"(?:https?://)?(?:[a-zA-Z0-9\-]+\.)?(?:"
            r"douyin\.com|iesdouyin\.com"
            r")",
            re.IGNORECASE,
        )
        # 代理地址可在插件配置中修改，留空表示不使用代理
        self.proxy_url = str(
            self.config.get("proxy_url", "http://127.0.0.1:7896")
        ).strip()
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
        self.ffmpeg_exe = self._detect_ffmpeg()
        self.max_video_size_mb = 300
        # 配置面板写入的 Cookie 文件映射（平台 -> 数据目录下的文件路径），
        # 由 main.py 的 _refresh_config() 填充；未配置时为插件目录下的默认路径。
        self._sp_configured_cookies = {}
        # Instagram 可选第三方解析中转地址，由 main.py 的 _refresh_config() 填充。
        self.ig_mirror_url = ""
        # 是否启用 yt-dlp 免 Cookie 直连（Instagram 解析第一优先入口），
        # 由 main.py 的 _refresh_config() 填充；此处给一个安全的默认值。
        self.ig_use_ytdlp = True
        logger.info(
            f"[social_parser] v4.2.3 插件已加载 | FFmpeg 路径:"
            f" {self.ffmpeg_exe or '未找到'} | 代理: {self.proxy_url or '未启用'}"
            f" | IG-yt-dlp免Cookie: {self.ig_use_ytdlp}"
        )

    def _detect_ffmpeg(self) -> str:
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            return system_ffmpeg
        custom_paths = [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\ffmpeg\ffmpeg.exe",
            "/usr/bin/ffmpeg",
            "/usr/local/bin/ffmpeg",
        ]
        for p in custom_paths:
            if os.path.exists(p):
                return p
        return "ffmpeg"

    @staticmethod
    def _sp_yt_extractor_args(client: str | None = None) -> dict:
        """构造 YouTube 的 extractor_args。

        ``default`` / 空值表示不指定 player_client，由 yt-dlp 按当前站点情况
        自动挑选可用客户端。2026-12 起 Android 客户端对部分视频不再返回
        可用格式，硬编码它会导致 ``Requested format is not available``。
        """
        value = str(client or "default").strip()
        if not value or value == "default":
            return {}
        return {"youtube": {"player_client": [value]}}

    def _sp_resolve_cookie_path(self, platform: str) -> str:
        """解析该平台要使用的 Cookie 文件路径。

        优先使用配置面板写入数据目录的 Cookie 文件，未配置或文件不存在时，
        回退到插件目录下的 cookies/<平台>/cookies.txt。
        """
        configured = getattr(self, "_sp_configured_cookies", None) or {}
        path = configured.get(platform)
        if path and Path(path).is_file():
            return str(path)
        return str(_PLUGIN_ROOT / "cookies" / platform / "cookies.txt")

    async def handle_social_links(
        self,
        event: AstrMessageEvent,
        override_url: str | None = None,
    ):
        if override_url:
            # 来自 JSON 卡片等场景的链接不在消息文本里，由调用方直接指定
            url = override_url
        else:
            message_str = getattr(event, "message_str", "") or ""
            if not self.social_pattern.search(message_str):
                return

            urls = re.findall(r"https?://[^\s]+", message_str)
            if not urls:
                return

            # 抖音链接交由 link_resolver 解析，这里过滤掉避免重复处理与报错
            urls = [u for u in urls if not self.douyin_pattern.search(u)]
            if not urls:
                logger.debug("[social_parser] 检测到抖音链接，已交由抖音解析器处理")
                return

            url = urls[0]
        logger.info(f"[social_parser] 检测到链接: {url}")

        local_files_to_clean = []
        cookie_warn_msg = ""
        platform_name = "未知平台"
        msg_id = None

        try:
            reply_msg = await event.send_reply("正在解析链接，请稍候...")
            msg_id = getattr(reply_msg, "message_id", None)
        except Exception:
            # 某些适配器没有 send_reply，忽略即可
            pass

        try:
            if "t.cn/" in url.lower():
                url = await asyncio.to_thread(self._expand_short_url, url)
                logger.info(f"[social_parser] 短链还原真实地址: {url}")

            platform = None
            url_lower = url.lower()
            if "youtube.com" in url_lower or "youtu.be" in url_lower:
                platform = "youtube"
                platform_name = "YouTube"
            elif "tiktok.com" in url_lower:
                platform = "tiktok"
                platform_name = "TikTok"
            elif "douyin.com" in url_lower or "iesdouyin.com" in url_lower:
                platform = "douyin"
                platform_name = "抖音"
            elif "instagram.com" in url_lower:
                platform = "instagram"
                platform_name = "Instagram"
            elif "x.com" in url_lower or "twitter.com" in url_lower:
                platform = "x"
                platform_name = "Twitter/X"
            elif "weibo.com" in url_lower or "weibo.cn" in url_lower:
                platform = "weibo"
                platform_name = "新浪微博"
            elif "pixiv.net" in url_lower or "pixiv.me" in url_lower:
                platform = "pixiv"
                platform_name = "Pixiv"
            elif "artstation.com" in url_lower:
                platform = "artstation"
                platform_name = "ArtStation"

            enabled_flags = {
                "x": getattr(self, "twitter_enabled", True),
                "youtube": getattr(self, "youtube_enabled", True),
                "weibo": getattr(self, "weibo_enabled", True),
            }
            if not enabled_flags.get(platform, True):
                logger.info(f"[social_parser] {platform_name} 未启用，跳过")
                return

            cookie_path = None
            if platform == "instagram":
                # 用户明确要求 Instagram 一律不使用登录 Cookie（曾因此触发风控）。
                # 这里直接置空：后续 yt-dlp 免 Cookie、第三方中转、网页兜底
                # 均不会读取 cookies/instagram/cookies.txt。
                cookie_path = ""
                logger.info("[social_parser] Instagram 按用户要求不使用 Cookie")
            elif platform:
                cookie_path = self._sp_resolve_cookie_path(platform)
                cookie_status = self._sp_check_cookie_status(cookie_path)
                if cookie_status["exists"]:
                    if cookie_status["expired"]:
                        cookie_warn_msg = (
                            f"检测到您的 [{platform_name}] Cookie 已有"
                            f" {cookie_status['expired_count']}/{cookie_status['total_count']}"
                            " 个过期！"
                        )
                    else:
                        logger.info(
                            f"[social_parser] 成功载入 [{platform_name}]"
                            " Cookie（状态健康）"
                        )

            probe_opts = {
                "quiet": True,
                "no_warnings": True,
                "proxy": self.proxy_url or None,
                "cookiefile": (
                    cookie_path
                    if (cookie_path and os.path.exists(cookie_path))
                    else None
                ),
                "extractor_args": self._sp_yt_extractor_args(
                    getattr(self, "youtube_player_client", "default")
                ),
                "sleep_interval_requests": 1,
                "max_sleep_interval_requests": 3,
            }

            info = None
            tweet_data = None
            ins_data = None
            weibo_data = None
            douyin_data = None
            pixiv_data = None
            artstation_data = None

            try:
                # Pixiv / ArtStation 为图片站，yt-dlp 探测只会带来无意义的
                # 网络请求，直接走下面各自的官方接口解析管道。
                if platform not in ("pixiv", "artstation"):
                    info = await asyncio.to_thread(
                        self._extract_info, url, probe_opts
                    )
            except Exception as e:
                err_str = str(e).lower()
                if platform == "x" and "no video" in err_str:
                    logger.info(
                        "[social_parser] yt-dlp 提示无视频，激活"
                        " Twitter 官方 Syndication 管道..."
                    )
                elif platform == "instagram":
                    logger.info(
                        "[social_parser] yt-dlp 确认非视频流，激活"
                        " Instagram 纯图文直取管道..."
                    )
                elif platform == "weibo":
                    logger.info(
                        "[social_parser] yt-dlp 解析微博失败，将回退到微博 API"
                    )
                elif platform == "douyin":
                    logger.info(
                        f"[social_parser] yt-dlp 解析抖音失败，将回退到抖音 API: {e}"
                    )
                else:
                    logger.error(
                        f"[social_parser] yt-dlp 元数据获取失败: {e}"
                    )

            if platform == "x":
                tweet_id = self._extract_tweet_id(url)
                if tweet_id:
                    tweet_data = await asyncio.to_thread(
                        self._parse_twitter_syndication, tweet_id
                    )
                    # 数据不完整则补充 vxtwitter
                    need_vx = (
                        not tweet_data
                        or not tweet_data.get("text")
                        or (
                            not tweet_data.get("photos")
                            and not tweet_data.get("video_url")
                        )
                    )
                    if need_vx:
                        logger.info(
                            "[social_parser] Syndication 数据不完整，"
                            "切入 fxtwitter 深度解密节点..."
                        )
                        vx_data = await asyncio.to_thread(
                            self._parse_fxtwitter_fallback, tweet_id
                        )
                        if vx_data:
                            if not tweet_data:
                                tweet_data = vx_data
                            else:
                                for k in (
                                    "text",
                                    "video_url",
                                    "user",
                                    "duration",
                                    "width",
                                    "height",
                                ):
                                    if not tweet_data.get(k) and vx_data.get(k):
                                        tweet_data[k] = vx_data[k]
                                existing = tweet_data.get("photos") or []
                                existing_urls = {
                                    p.get("url")
                                    for p in existing
                                    if isinstance(p, dict)
                                }
                                for p in vx_data.get("photos") or []:
                                    if (
                                        isinstance(p, dict)
                                        and p.get("url") not in existing_urls
                                    ):
                                        existing.append(p)
                                        existing_urls.add(p["url"])
                                tweet_data["photos"] = existing
                                # 敏感标记不在上面的合并白名单里，必须单独取逻辑或：
                                # Syndication 返回残缺数据（常见于敏感帖，只给
                                # tombstone）时，fxtwitter 的标记否则会被整个丢掉。
                                tweet_data["possibly_sensitive"] = bool(
                                    tweet_data.get("possibly_sensitive")
                                    or vx_data.get("possibly_sensitive")
                                )
            elif platform == "instagram":
                self._ins_cookie_dead = False
                self._ins_audience_restricted = False
                if not info:
                    ins_data = None
                    # ① 第一优先：yt-dlp 免 Cookie 直连（公开内容常可成功）。
                    #    即便配置了 Cookie，也先以无登录态尝试，避免被服务端注销
                    #   （logout_reason:8）的死 Cookie 污染 yt-dlp，导致本可匿名
                    #    访问的公开帖也整条失败。撞到登录墙时返回 None，继续回退。
                    if getattr(self, "ig_use_ytdlp", True):
                        try:
                            ins_data = await asyncio.to_thread(
                                self._parse_instagram_ytdlp, url, None
                            )
                        except Exception as _e:
                            logger.warning(
                                f"[social_parser] yt-dlp Instagram 免 Cookie 失败，"
                                f"继续回退: {_e}"
                            )
                    if getattr(self, "_ins_audience_restricted", False):
                        raise Exception(
                            "该 Instagram 内容仅限特定受众可见"
                            "（年龄 / 地区 / 粉丝限制），当前匿名通道无权访问。"
                            "请在插件「Instagram 设置」中配置第三方解析中转地址，"
                            "或让发布者公开该内容后重试"
                        )
                    # ② 第三方中转（支持多个，逗号/换行分隔，逐个尝试）
                    if not ins_data:
                        mirror_list = [
                            m.strip()
                            for m in re.split(r"[,\n]", str(getattr(self, "ig_mirror_url", "") or ""))
                            if m.strip()
                        ]
                        for murl in mirror_list:
                            ins_data = await asyncio.to_thread(
                                self._parse_instagram_mirror, url, murl
                            )
                            if ins_data:
                                break
                    # ③ 官方 Cookie 通道（仅当配置了有效登录态 Cookie 时生效）
                    if not ins_data:
                        ins_data = await asyncio.to_thread(
                            self._parse_instagram_fallback, url, cookie_path
                        )
            elif platform == "weibo":
                logger.info("[social_parser] 切入微博 API 专属解析管道...")
                weibo_data = await asyncio.to_thread(
                    self._parse_weibo_fallback, url, cookie_path
                )
                if not weibo_data and not info:
                    logger.error("[social_parser] 微博 API 与 yt-dlp 均解析失败")
            elif platform == "douyin":
                # 抖音：yt-dlp 失败时走第三方 API 兜底
                if not info:
                    logger.info("[social_parser] 切入抖音 API 专属解析管道...")
                    douyin_data = await asyncio.to_thread(
                        self._parse_douyin_fallback, url
                    )
                    if douyin_data:
                        info = {
                            "title": douyin_data.get("text", ""),
                            "uploader": douyin_data.get("uploader", "抖音用户"),
                            "description": douyin_data.get("text", ""),
                        }
            elif platform == "pixiv":
                logger.info("[social_parser] 切入 Pixiv 官方 Ajax 解析管道...")
                pixiv_data = await asyncio.to_thread(
                    self._parse_pixiv_illust, url, cookie_path
                )
            elif platform == "artstation":
                logger.info("[social_parser] 切入 ArtStation 官方 JSON 解析管道...")
                artstation_data = await asyncio.to_thread(
                    self._parse_artstation, url, cookie_path
                )

            # X 的敏感标记由作者勾选，命中后所有媒体在发送前统一上下翻转。
            x_sensitive = bool(
                platform == "x"
                and tweet_data
                and tweet_data.get("possibly_sensitive")
            )
            if x_sensitive:
                logger.info(
                    "[social_parser] X 内容带敏感标记，媒体将在发送前上下翻转"
                )

            # 3. 整合基础文本及作者核心字段
            if platform == "x" and tweet_data:
                uploader = (
                    tweet_data.get("user", {}).get("name")
                    or tweet_data.get("user", {}).get("screen_name")
                    or "未知作者"
                )
                text_content = self._sp_coerce_text(tweet_data.get("text"))
                title = ""
            elif platform == "instagram" and ins_data:
                uploader = ins_data.get("uploader") or "未知作者"
                text_content = self._sp_coerce_text(ins_data.get("text"))
                title = ""
            elif platform == "weibo" and weibo_data:
                uploader = weibo_data.get("uploader") or "未知作者"
                text_content = self._sp_coerce_text(weibo_data.get("text"))
                title = ""
            elif platform == "pixiv" and pixiv_data:
                uploader = pixiv_data.get("uploader") or "未知作者"
                text_content = self._sp_coerce_text(pixiv_data.get("text"))
                title = self._sp_coerce_text(pixiv_data.get("title"))
            elif platform == "artstation" and artstation_data:
                uploader = artstation_data.get("uploader") or "未知作者"
                text_content = self._sp_coerce_text(artstation_data.get("text"))
                title = self._sp_coerce_text(artstation_data.get("title"))
            elif info:
                title = self._sp_coerce_text(info.get("title"))
                description = self._sp_coerce_text(info.get("description"))
                text_content = description.strip() if description else title.strip()
                uploader = (
                    info.get("uploader") or info.get("channel") or "未知作者"
                )
            else:
                hint = ""
                if platform == "instagram":
                    hint = (
                        "。Instagram 按用户要求不使用登录 Cookie；公开内容由 yt-dlp "
                        "匿名通道解析，失败时请在插件「Instagram 设置」中填写"
                        "第三方解析中转地址；受限内容需发布者公开后才能解析"
                    )
                if platform == "pixiv":
                    hint = (
                        "。Pixiv 作品可能已删除、设为私密或受年龄限制；"
                        "如需解析登录/限制级内容，请在插件目录"
                        " cookies/pixiv/cookies.txt 放置浏览器导出的登录 Cookie"
                    )
                elif platform == "artstation":
                    hint = (
                        "。ArtStation 作品可能已删除、设为私密或受年龄限制；"
                        "如需解析登录/限制级内容，请在插件目录"
                        " cookies/artstation/cookies.txt 放置浏览器导出的登录 Cookie"
                    )
                raise Exception(
                    f"该 {platform_name}"
                    " 链接受网络限制或已被删除，所有节点均无法获取有效元数据"
                    f"{hint}"
                )

            # 文案一律不含链接：统一清洗作者、标题、正文，避免截断后残留半截链接
            uploader = strip_links(uploader)
            title = strip_links(title)
            text_content = strip_links(text_content)

            # 4. 判断是否存在可下载的视频流
            has_video = False
            weibo_direct_video = None
            if platform == "weibo" and weibo_data and weibo_data.get("video_url"):
                has_video = True
                weibo_direct_video = weibo_data.get("video_url")
            elif (
                platform == "instagram" and ins_data and ins_data.get("video_url")
            ):
                has_video = True
            elif platform == "x" and tweet_data and tweet_data.get("video_url"):
                has_video = True
            elif (
                platform == "pixiv"
                and pixiv_data
                and pixiv_data.get("ugoira")
            ):
                has_video = True
            elif (
                platform == "artstation"
                and artstation_data
                and artstation_data.get("video_url")
            ):
                has_video = True
            elif platform in ("youtube", "tiktok") and info:
                has_video = True
            elif platform == "douyin" and (
                info or (douyin_data and douyin_data.get("video_url"))
            ):
                has_video = True
            elif info:
                is_playlist = info.get("_type") == "playlist"
                entries = info.get("entries", []) if is_playlist else []
                if is_playlist and entries:
                    for entry in entries:
                        if entry and any(
                            fmt.get("vcodec") and fmt.get("vcodec") != "none"
                            for fmt in entry.get("formats", [])
                        ):
                            has_video = True
                            break
                else:
                    has_video = any(
                        fmt.get("vcodec") and fmt.get("vcodec") != "none"
                        for fmt in info.get("formats", [])
                    )

            # 5. 平行提取所有潜在的关联图片 URL 列表
            image_urls = []
            thumb_only = False
            if platform == "x" and tweet_data:
                photos = tweet_data.get("photos", []) or []
                for p in photos:
                    p_url = p.get("url") if isinstance(p, dict) else None
                    if p_url and not any(
                        p_url.lower().endswith(ext)
                        for ext in [".mp4", ".webm", ".mov", ".m3u8"]
                    ):
                        if (
                            "pbs.twimg.com/media/" in p_url
                            and "?" not in p_url
                        ):
                            base, ext = os.path.splitext(p_url)
                            fmt = ext.replace(".", "") if ext else "jpg"
                            if len(fmt) > 4 or not fmt.isalnum():
                                fmt = "jpg"
                            p_url = f"{base}?format={fmt}&name=large"
                        if p_url not in image_urls:
                            image_urls.append(p_url)
            elif platform == "instagram" and ins_data:
                for img in ins_data.get("images", []):
                    if img and img not in image_urls:
                        image_urls.append(img)
            elif platform == "weibo" and weibo_data:
                for img in weibo_data.get("images", []):
                    if img and img not in image_urls:
                        image_urls.append(img)
            elif platform == "douyin" and douyin_data:
                for img in douyin_data.get("images", []) or []:
                    if img and img not in image_urls:
                        image_urls.append(img)
            elif platform == "pixiv" and pixiv_data:
                for img in pixiv_data.get("images", []) or []:
                    if img and img not in image_urls:
                        image_urls.append(img)
            elif platform == "artstation" and artstation_data:
                for img in artstation_data.get("images", []) or []:
                    if img and img not in image_urls:
                        image_urls.append(img)

            if not image_urls and info:
                self._extract_images_from_info(info, image_urls)
                # 这批图片来自 yt-dlp 的 thumbnails（视频封面 / 作者头像），
                # 视频下载失败时不能把它们当作图文内容发送。
                thumb_only = bool(image_urls)

            # 6. 统一执行图片下载
            downloaded_images = []
            if image_urls:
                logger.info(
                    f"[social_parser] 成功提取到 {len(image_urls)}"
                    " 张关联图片，准备下载..."
                )
                for img_url in image_urls[:9]:
                    try:
                        img_path = await asyncio.to_thread(
                            self._download_image, img_url
                        )
                        if img_path and os.path.exists(img_path):
                            if x_sensitive:
                                flipped = await asyncio.to_thread(
                                    flip_media_vertical_sync,
                                    img_path,
                                    getattr(self, "ffmpeg_exe", None),
                                )
                                if flipped:
                                    logger.info(
                                        "[social_parser] 敏感内容已上下翻转:"
                                        f" {os.path.basename(img_path)}"
                                    )
                            downloaded_images.append(img_path)
                            local_files_to_clean.append(img_path)
                    except Exception as img_err:
                        logger.warning(
                            f"[social_parser] 下载图片失败 ({img_url}):"
                            f" {img_err}"
                        )

            # 7. 精准分流下载视频
            local_file_path = None
            download_info = {}
            video_failed_msg = None
            if has_video:
                logger.info(
                    "[social_parser] 检测到视频内容，启动"
                    f" [{platform_name}] 专属下载通道..."
                )
                try:
                    if platform == "weibo" and weibo_direct_video:
                        local_file_path = await asyncio.to_thread(
                            self._download_direct_file, weibo_direct_video, ".mp4"
                        )
                        download_info = {
                            "title": text_content[:30],
                            "uploader": uploader,
                            "duration": 0,
                        }
                    elif platform == "x" and tweet_data and tweet_data.get("video_url"):
                        local_file_path = await asyncio.to_thread(
                            self._sp_download_x_video, tweet_data["video_url"]
                        )
                        download_info = {
                            "title": text_content[:30],
                            "uploader": uploader,
                            "duration": tweet_data.get("duration") or 0,
                            "width": tweet_data.get("width"),
                            "height": tweet_data.get("height"),
                        }
                    elif platform == "douyin" and douyin_data and douyin_data.get("video_url"):
                        local_file_path = await asyncio.to_thread(
                            self._download_direct_file, douyin_data["video_url"], ".mp4"
                        )
                        download_info = {
                            "title": text_content[:30],
                            "uploader": uploader,
                            "duration": 0,
                        }
                    elif (
                        platform == "instagram"
                        and ins_data
                        and ins_data.get("video_url")
                    ):
                        try:
                            local_file_path = await asyncio.to_thread(
                                self._download_direct_file,
                                ins_data["video_url"],
                                ".mp4",
                                "https://www.instagram.com/",
                                True,
                            )
                        except Exception as direct_err:
                            # CDN 直链多次重试仍失败时，回退到 yt-dlp 原生通道：
                            # 它拿到的是同一帖子的新签名直链，可绕开已失效的旧 URL。
                            logger.warning(
                                "[social_parser] Instagram 视频直链下载失败，"
                                f"改用 yt-dlp 原生通道: {direct_err}"
                            )
                            local_file_path, fallback_info = await asyncio.to_thread(
                                self._download_video_manual_merge, url, cookie_path
                            )
                            download_info = {
                                "title": (
                                    fallback_info.get("title") or text_content or ""
                                )[:30],
                                "uploader": fallback_info.get("uploader") or uploader,
                                "duration": fallback_info.get("duration") or 0,
                                "width": fallback_info.get("width"),
                                "height": fallback_info.get("height"),
                            }
                        else:
                            # DASH 音画分离：yt-dlp 直链是纯视频流（acodec=none），
                            # 必须把独立音频流合并进去，否则发出去的视频没有声音。
                            ig_audio = ins_data.get("audio_url")
                            if ig_audio:
                                merged = await asyncio.to_thread(
                                    self._merge_video_with_audio_url,
                                    local_file_path,
                                    ig_audio,
                                )
                                if merged:
                                    local_file_path = merged
                                    logger.info(
                                        "[social_parser] Instagram 音轨已合并"
                                        f" -> {os.path.basename(local_file_path)}"
                                    )
                            download_info = {
                                "title": text_content[:30],
                                "uploader": uploader,
                                "duration": 0,
                            }
                    elif platform == "pixiv" and pixiv_data and pixiv_data.get("ugoira"):
                        local_file_path = await asyncio.to_thread(
                            self._sp_download_pixiv_ugoira,
                            pixiv_data["ugoira"],
                        )
                        download_info = {
                            "title": (pixiv_data.get("title") or "")[:30],
                            "uploader": uploader,
                            "duration": pixiv_data.get("duration") or 0,
                        }
                    elif (
                        platform == "artstation"
                        and artstation_data
                        and artstation_data.get("video_url")
                    ):
                        # 嵌入的 YouTube / Vimeo 视频交给 yt-dlp 链路下载，
                        # 不要传入 ArtStation 的 Cookie（域名不匹配）。
                        local_file_path, download_info = await asyncio.to_thread(
                            self._download_video_manual_merge,
                            artstation_data["video_url"],
                            "",
                        )
                    elif platform == "instagram":
                        local_file_path, download_info = await asyncio.to_thread(
                            self._download_video_direct, url, cookie_path
                        )
                    else:
                        # YouTube / TikTok / X(yt-dlp 兜底) / 抖音(yt-dlp 兜底)
                        local_file_path, download_info = await asyncio.to_thread(
                            self._download_video_manual_merge, url, cookie_path
                        )

                    # 通用音轨兜底：DASH 音画分离源（Instagram Reel / 抖音部分
                    # 第三方直链）下载后可能只有纯视频流。用 ffmpeg 探测，若确实
                    # 无音轨，则用 yt-dlp 的 bestvideo+bestaudio 重新下载合并，
                    # 确保发出去的视频有声音。失败时保留原文件，不影响主链路。
                    if (
                        local_file_path
                        and os.path.exists(local_file_path)
                        and platform != "pixiv"
                        and not await asyncio.to_thread(
                            self._has_audio_stream, local_file_path
                        )
                    ):
                        logger.info(
                            f"[social_parser] 检测到 [{platform_name}] 视频无音轨，"
                            "尝试 yt-dlp 合并重下..."
                        )
                        try:
                            fixed_path, fixed_info = await asyncio.to_thread(
                                self._download_video_manual_merge, url, cookie_path
                            )
                            if (
                                fixed_path
                                and os.path.exists(fixed_path)
                                and await asyncio.to_thread(
                                    self._has_audio_stream, fixed_path
                                )
                            ):
                                local_file_path = fixed_path
                                download_info = fixed_info or download_info
                                logger.info("[social_parser] 音轨兜底合并成功")
                            else:
                                logger.warning(
                                    "[social_parser] 音轨兜底重下仍无声音，保留原视频"
                                )
                        except Exception as fix_err:
                            logger.warning(
                                f"[social_parser] 音轨兜底合并失败，保留原视频: {fix_err}"
                            )

                    if (
                        x_sensitive
                        and local_file_path
                        and os.path.exists(local_file_path)
                    ):
                        flipped = await asyncio.to_thread(
                            flip_media_vertical_sync,
                            local_file_path,
                            getattr(self, "ffmpeg_exe", None),
                        )
                        if flipped:
                            logger.info(
                                "[social_parser] 敏感内容已上下翻转:"
                                f" {os.path.basename(local_file_path)}"
                            )
                except Exception as e:
                    logger.warning(f"[social_parser] 视频下载失败，将回退为图文: {e}")
                    has_video = False
                    local_file_path = None
                    download_info = {}
                    video_failed_msg = strip_links(str(e)[:150])
                    if thumb_only:
                        # thumbnails 只是视频封面 / 作者头像，直接丢弃，
                        # 避免把头像当成图文内容发给用户。
                        image_urls.clear()
                        downloaded_images = []
                    elif info:
                        self._extract_images_from_info(info, image_urls)
                        downloaded_images = []
                        for img_url in image_urls[:9]:
                            try:
                                img_path = await asyncio.to_thread(
                                    self._download_image, img_url
                                )
                                if img_path and os.path.exists(img_path):
                                    downloaded_images.append(img_path)
                                    local_files_to_clean.append(img_path)
                            except Exception as img_err:
                                logger.warning(
                                    f"[social_parser] 下载图片失败 ({img_url}):"
                                    f" {img_err}"
                                )

                if local_file_path and os.path.exists(local_file_path):
                    local_files_to_clean.append(local_file_path)
                    file_size_mb = os.path.getsize(local_file_path) / (
                        1024 * 1024
                    )
                    if file_size_mb > self.max_video_size_mb:
                        yield event.plain_result(
                            f"运输错误: 视频体积 ({file_size_mb:.1f}MB)"
                            f" 过大，超出 {self.max_video_size_mb}MB 下载限制"
                        )
                        return
                    # 元数据可能缺失（Instagram / 直链下载通道不会带回
                    # duration 与 width/height），对实际文件做一次探测补全。
                    if not download_info.get("duration") or not (
                        download_info.get("width") and download_info.get("height")
                    ):
                        probe = await asyncio.to_thread(
                            self._sp_probe_media_file, local_file_path
                        )
                        if not download_info.get("duration") and probe.get("duration"):
                            download_info["duration"] = probe["duration"]
                        if not download_info.get("width") and probe.get("width"):
                            download_info["width"] = probe["width"]
                            download_info["height"] = probe["height"]

            # 纯视频帖子不发送图片（封面图）；ArtStation 作品里图片和嵌入
            # 视频是并列素材，视频成功时仍应保留图片。
            if has_video and local_file_path and platform != "artstation":
                for img_path in downloaded_images:
                    if img_path in local_files_to_clean:
                        local_files_to_clean.remove(img_path)
                    try:
                        os.remove(img_path)
                    except Exception:
                        pass
                downloaded_images.clear()

            # ======================== 极简紧凑排版拼接 ========================
            if has_video and local_file_path:
                v_title = download_info.get("title") or title or "无标题"
                uploader = (
                    download_info.get("uploader")
                    or download_info.get("channel")
                    or uploader
                )
                duration = download_info.get("duration", 0)
                time_str = self._sp_format_duration(duration)
                width = download_info.get("width")
                height = download_info.get("height")
                resolution_str = (
                    f"{width}x{height}" if width and height else "未知"
                )

                plain_text = (
                    f"[{platform_name}] 解析成功\n作者: {uploader}\n时长:"
                    f" {time_str}\n分辨率: {resolution_str}"
                )

                clean_desc = (text_content if text_content else v_title).strip()
                if clean_desc:
                    if len(clean_desc) > 400:
                        clean_desc = clean_desc[:400] + "..."
                    plain_text += f"\n内容: {clean_desc}"
            else:
                headline = (
                    f"[{platform_name}] 视频下载失败"
                    if video_failed_msg
                    else f"[{platform_name}] 解析成功"
                )
                plain_text = f"{headline}\n作者: {uploader}"
                if video_failed_msg:
                    plain_text += f"\n原因: {video_failed_msg}"
                if text_content:
                    clean_text = text_content.strip()
                    if len(clean_text) > 600:
                        clean_text = clean_text[:600] + "..."
                    plain_text += f"\n内容: {clean_text}"

            if cookie_warn_msg:
                plain_text += f"\n提示: {cookie_warn_msg}"

            yield event.plain_result(strip_links(plain_text))

            if (
                has_video
                and local_file_path
                and os.path.exists(local_file_path)
            ):
                await asyncio.sleep(0.5)
                video_chain = []
                if hasattr(Video, "fromFileSystem"):
                    video_chain.append(Video.fromFileSystem(local_file_path))
                elif hasattr(Video, "fromPath"):
                    video_chain.append(Video.fromPath(local_file_path))
                else:
                    video_chain.append(Video(file=local_file_path))
                try:
                    yield event.chain_result(video_chain)
                except Exception as send_err:
                    logger.error(f"[social_parser] 视频发送失败: {send_err}")

            if downloaded_images:
                await asyncio.sleep(0.5)
                if platform == "pixiv":
                    # Pixiv 原图动辄数 MB，Image 组件会被 aiocqhttp 转成
                    # base64 再发给 NapCat，大图容易触发 QQNT sendMsg 回调
                    # 超时（retcode 1200）。这里直接作为本地文件发送。
                    file_chain = [
                        File(name=os.path.basename(path) or "pixiv_image", file=path)
                        for path in downloaded_images
                    ]
                    try:
                        yield event.chain_result(file_chain)
                    except Exception as file_send_err:
                        logger.error(
                            f"[social_parser] Pixiv 文件发送失败: {file_send_err}"
                        )
                else:
                    image_chain = []
                    for img_path in downloaded_images:
                        if hasattr(Image, "fromFileSystem"):
                            image_chain.append(Image.fromFileSystem(img_path))
                        elif hasattr(Image, "fromPath"):
                            image_chain.append(Image.fromPath(img_path))
                        else:
                            image_chain.append(Image(file=img_path))
                    try:
                        yield event.chain_result(image_chain)
                    except Exception as img_send_err:
                        logger.error(
                            f"[social_parser] 高清图片发送失败: {img_send_err}"
                        )

        except Exception as e:
            logger.error(f"[social_parser] 解析失败: {e}")
            yield event.plain_result(f"解析失败: {strip_links(str(e)[:150])}")

        finally:
            if msg_id:
                try:
                    await event.bot.delete_msg(message_id=msg_id)
                except Exception as e:
                    logger.debug(f"[social_parser] 撤回消息失败: {e}")

            for file_path in local_files_to_clean:
                if file_path and os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except Exception as clean_err:
                        logger.error(
                            f"[social_parser] 清理临时文件失败: {clean_err}"
                        )

            event.stop_event()

    def _extract_images_from_info(self, info: dict, image_urls: list):
        if not info:
            return
        thumbs = info.get("thumbnails") or []
        for t in reversed(thumbs):
            t_url = t.get("url", "")
            if t_url and not any(kw in t_url.lower() for kw in ["profile", "avatar", "logo"]):
                if t_url not in image_urls:
                    image_urls.append(t_url)
                    break
        if info.get("_type") == "playlist" and info.get("entries"):
            for entry in info["entries"]:
                if entry and entry.get("thumbnails"):
                    last_thumb = entry["thumbnails"][-1]
                    t_url = last_thumb.get("url", "")
                    if t_url and t_url not in image_urls:
                        image_urls.append(t_url)
        if not image_urls and info.get("entries"):
            for entry in info["entries"]:
                if entry and entry.get("display_url"):
                    if entry["display_url"] not in image_urls:
                        image_urls.append(entry["display_url"])

    # ========== Pixiv 专属解析 ==========
    def _sp_browser_session(
        self,
        cookie_path: str | None = None,
        referer: str = "https://www.pixiv.net/",
        extra_headers: dict | None = None,
        cookie_label: str = "站点",
    ) -> requests.Session:
        """创建带浏览器请求头与可选登录 Cookie 的会话。"""
        session = requests.Session()
        headers = {
            "User-Agent": self.user_agent,
            "Referer": referer,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
        }
        if extra_headers:
            headers.update(extra_headers)
        session.headers.update(headers)
        if cookie_path and os.path.exists(cookie_path):
            try:
                with open(cookie_path, "r", encoding="utf-8", errors="ignore") as f:
                    for raw in f:
                        line = raw.strip()
                        if line.startswith("#HttpOnly_"):
                            line = line[len("#HttpOnly_") :]
                        if not line or line.startswith("#"):
                            continue
                        parts = line.split("\t")
                        if len(parts) >= 7:
                            domain, _, path, _, _, name, value = parts[:7]
                            session.cookies.set(
                                name.strip(),
                                value.strip(),
                                domain=domain.strip(),
                                path=path.strip() or "/",
                            )
                logger.info(f"[social_parser] 已载入{cookie_label}登录 Cookie")
            except Exception as e:
                logger.warning(f"[social_parser] 载入{cookie_label} Cookie 失败: {e}")
        return session

    def _sp_pixiv_json(self, session: requests.Session, url: str, params=None) -> dict:
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url
            else None
        )
        resp = session.get(
            url, params=params, proxies=proxies, timeout=25, verify=False
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("error"):
            message = data.get("message") if isinstance(data, dict) else "未知错误"
            raise Exception(f"Pixiv 接口返回错误: {message}")
        return data.get("body") or {}

    def _parse_pixiv_illust(self, url: str, cookie_path: str | None = None) -> dict:
        """解析 Pixiv 作品页，返回统一结构（图文 / 动图）。"""
        session = self._sp_browser_session(cookie_path, cookie_label="Pixiv")

        # pixiv.me 是短链，先跟随跳转拿到 /artworks/<id>
        if "pixiv.me" in url.lower():
            proxies = (
                {"http": self.proxy_url, "https": self.proxy_url}
                if self.proxy_url
                else None
            )
            resp = session.get(url, proxies=proxies, timeout=25, verify=False)
            url = resp.url

        match = re.search(r"/(?:artworks|i)/(\d+)", url) or re.search(
            r"illust_id=(\d+)", url
        )
        if not match:
            raise Exception("无法从 Pixiv 链接中提取作品 ID")

        illust_id = match.group(1)
        base = f"https://www.pixiv.net/ajax/illust/{illust_id}"
        meta = self._sp_pixiv_json(session, base)
        pages = self._sp_pixiv_json(session, f"{base}/pages") or []

        caption = str(meta.get("illustComment") or meta.get("description") or "")
        caption = re.sub(r"<br\s*/?>", "\n", caption, flags=re.I)
        caption = html.unescape(re.sub(r"<[^>]+>", "", caption)).strip()
        title = str(meta.get("illustTitle") or meta.get("title") or "")
        text = "\n".join(part for part in (title, caption) if part)

        images: list[str] = []
        ugoira = None
        duration = 0
        try:
            illust_type = int(meta.get("illustType") or 0)
        except (TypeError, ValueError):
            illust_type = 0

        if illust_type == 2:
            # うごイラ：zip 包 + 逐帧延时，下载后由 ffmpeg 合成 MP4
            u_meta = self._sp_pixiv_json(session, f"{base}/ugoira_meta") or {}
            frames = u_meta.get("frames") or []
            ugoira = {
                "zip_url": u_meta.get("originalSrc") or u_meta.get("src"),
                "frames": frames,
            }
            duration = round(
                sum(int(f.get("delay") or 0) for f in frames) / 1000, 2
            )
        else:
            for page in pages:
                urls = page.get("urls") or {}
                img = (
                    urls.get("original")
                    or urls.get("regular")
                    or urls.get("small")
                )
                if img and img not in images:
                    images.append(img)

        if not images and not ugoira:
            raise Exception("Pixiv 作品没有可下载的媒体")

        return {
            "uploader": meta.get("userName") or "未知作者",
            "title": title,
            "text": text,
            "images": images,
            "ugoira": ugoira,
            "duration": duration,
        }

    def _sp_download_pixiv_ugoira(self, ugoira: dict) -> str:
        """下载 Pixiv 动图帧包并用ffmpeg合成 MP4。"""
        zip_url = ugoira.get("zip_url")
        frames = ugoira.get("frames") or []
        if not zip_url or not frames:
            raise Exception("Pixiv 动图元数据不完整")

        zip_path = self._download_direct_file(
            zip_url, ".zip", "https://www.pixiv.net/", True
        )
        work_dir = tempfile.mkdtemp(prefix="pixiv_ugoira_")
        out_path = os.path.join(
            tempfile.gettempdir(), f"pixiv_ugoira_{int(time.time() * 1000)}.mp4"
        )
        try:
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(work_dir)

            lines = []
            for index, frame in enumerate(frames):
                name = str(frame.get("file") or f"{index:06d}.jpg")
                frame_path = os.path.join(work_dir, name).replace("\\", "/")
                lines.append(f"file '{frame_path}'")
                lines.append(
                    "duration "
                    f"{max(1, int(frame.get('delay') or 100)) / 1000:.3f}"
                )
            last_name = str(frames[-1].get("file") or "000000.jpg")
            last_path = os.path.join(work_dir, last_name).replace("\\", "/")
            lines.append(f"file '{last_path}'")

            list_path = os.path.join(work_dir, "concat.txt")
            with open(list_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))

            ffmpeg = self.ffmpeg_exe or "ffmpeg"
            head = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_path]
            tail = [
                "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "18",
                "-movflags", "+faststart", out_path,
            ]
            result = subprocess.run(
                head + ["-fps_mode", "vfr"] + tail,
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode != 0:
                # 旧版 ffmpeg 没有 -fps_mode，回退到已废弃的 -vsync
                result = subprocess.run(
                    head + ["-vsync", "vfr"] + tail,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            if result.returncode != 0:
                raise Exception(
                    "Pixiv 动图转码失败: " + (result.stderr or "")[-200:]
                )
            if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
                raise Exception("Pixiv 动图转码结果异常")
            return out_path
        finally:
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except Exception:
                    pass
            shutil.rmtree(work_dir, ignore_errors=True)

    # ========== ArtStation 专属解析 ==========
    def _parse_artstation(self, url: str, cookie_path: str | None = None) -> dict:
        """解析 ArtStation 单件作品页，返回图片列表与可选嵌入视频链接。"""
        match = re.search(
            r"artstation\.com/(?:artwork|projects)/([A-Za-z0-9_-]+)", url
        )
        if not match:
            raise Exception("无法从 ArtStation 链接中提取作品 ID")
        work_id = match.group(1)

        # ArtStation 的 JSON 接口对请求头敏感，缺少 Sec-Fetch-* 会被
        # Cloudflare 拦截返回 403 挑战页。
        session = self._sp_browser_session(
            cookie_path,
            referer="https://www.artstation.com/",
            extra_headers={
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            },
            cookie_label="ArtStation",
        )
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url
            else None
        )
        api_url = f"https://www.artstation.com/projects/{work_id}.json"
        resp = session.get(api_url, proxies=proxies, timeout=25, verify=False)
        if resp.status_code != 200:
            raise Exception(
                f"ArtStation 接口返回 HTTP {resp.status_code}"
                "（可能触发 Cloudflare 校验或作品已删除）"
            )
        try:
            data = resp.json()
        except Exception as e:
            raise Exception(f"ArtStation 接口返回非 JSON 内容: {e}")

        images: list[str] = []
        video_url = None
        for asset in data.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            if asset.get("asset_type") == "video" or asset.get("has_embedded_player"):
                iframe = str(asset.get("player_embedded") or "")
                match_video = re.search(
                    r"(?:youtube(?:-nocookie)?\.com/(?:embed|v)/|youtu\.be/)"
                    r"([A-Za-z0-9_-]+)",
                    iframe,
                )
                if match_video:
                    video_url = (
                        f"https://www.youtube.com/watch?v={match_video.group(1)}"
                    )
                else:
                    match_vimeo = re.search(r"player\.vimeo\.com/video/(\d+)", iframe)
                    if match_vimeo:
                        video_url = f"https://vimeo.com/{match_vimeo.group(1)}"
                continue
            img = asset.get("image_url")
            if img and img not in images:
                images.append(img)

        if not images and not video_url:
            raise Exception("ArtStation 作品没有可下载的媒体")

        caption = re.sub(
            r"<br\s*/?>",
            "\n",
            str(data.get("description") or ""),
            flags=re.I,
        )
        caption = html.unescape(re.sub(r"<[^>]+>", "", caption)).strip()
        title = str(data.get("title") or "")
        user = data.get("user") or {}

        return {
            "uploader": user.get("full_name") or user.get("username") or "未知作者",
            "title": title,
            "text": "\n".join(part for part in (title, caption) if part),
            "images": images,
            "video_url": video_url,
        }

    # ========== 抖音专属解析 ==========
    def _parse_douyin_fallback(self, url: str) -> dict:
        """抖音兜底解析：使用第三方 API，返回统一结构"""
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url else None
        )
        api_configs = [
            ("https://api.vvhan.com/api/douyin", {"url": url}),
            ("https://api.oioweb.cn/api/douyin/video", {"url": url}),
        ]
        for api_url, params in api_configs:
            try:
                logger.info(f"[social_parser] 尝试抖音接口: {api_url}")
                resp = requests.get(
                    api_url,
                    params=params,
                    headers={"User-Agent": self.user_agent},
                    proxies=proxies,
                    timeout=15,
                    verify=False,
                )
                if resp.status_code != 200:
                    logger.warning(
                        f"[social_parser] 抖音接口 {api_url} 返回状态码 {resp.status_code}"
                    )
                    continue
                try:
                    data = resp.json()
                except Exception:
                    logger.warning(
                        f"[social_parser] 抖音接口 {api_url} 返回非 JSON，前 200 字符: "
                        f"{resp.text[:200]}"
                    )
                    continue
                if not isinstance(data, dict):
                    continue

                info = (
                    data.get("data")
                    if isinstance(data.get("data"), dict)
                    else data
                )
                if not isinstance(info, dict):
                    continue

                video_url = (
                    info.get("video_url")
                    or info.get("play_addr")
                    or info.get("url")
                    or info.get("video")
                )
                if isinstance(video_url, dict):
                    video_url = (
                        video_url.get("url")
                        or video_url.get("play_addr")
                        or (video_url.get("url_list") or [None])[0]
                    )
                if isinstance(video_url, list):
                    video_url = video_url[0] if video_url else None
                if isinstance(video_url, str) and video_url.startswith("//"):
                    video_url = "https:" + video_url

                cover_url = (
                    info.get("cover")
                    or info.get("cover_url")
                    or info.get("origin_cover")
                )
                if isinstance(cover_url, list):
                    cover_url = cover_url[0] if cover_url else None
                if isinstance(cover_url, str) and cover_url.startswith("//"):
                    cover_url = "https:" + cover_url

                images = []
                raw_images = info.get("images") or []
                if isinstance(raw_images, list):
                    for img in raw_images:
                        if isinstance(img, str):
                            images.append(img)
                        elif isinstance(img, dict):
                            u = img.get("url") or img.get("url_list")
                            if isinstance(u, list):
                                u = u[0] if u else None
                            if u:
                                images.append(u)

                if not video_url and not images:
                    continue

                return {
                    "uploader": (
                        info.get("author")
                        or info.get("nickname")
                        or info.get("author_name")
                        or "抖音用户"
                    ),
                    "text": (
                        info.get("title")
                        or info.get("desc")
                        or info.get("description")
                        or ""
                    ),
                    "video_url": video_url,
                    "cover_url": cover_url,
                    "images": images,
                }
            except Exception as e:
                logger.warning(
                    f"[social_parser] 抖音接口请求失败 ({api_url}): {e}"
                )
                continue
        return None

    # ========== 微博专属解析 ==========
    def _generate_weibo_visitor_cookies(self) -> dict:
        url = "https://passport.weibo.com/visitor/genvisitor2"
        headers = {
            "User-Agent": self.user_agent,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"cb": "visitor_gray_callback", "tid": "", "from": "weibo"}
        try:
            resp = requests.post(
                url,
                data=data,
                headers=headers,
                timeout=10,
                verify=False,
                proxies=(
                    {"http": self.proxy_url, "https": self.proxy_url}
                    if self.proxy_url
                    else None
                ),
            )
            if resp.status_code != 200:
                return {}
            cookies = {}
            for item in resp.headers.get("Set-Cookie", "").split(";"):
                if "=" in item:
                    k, v = item.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if k and v:
                        cookies[k] = v
            return cookies if "SUB" in cookies else {}
        except Exception as e:
            logger.warning(f"获取微博访客 Cookie 失败: {e}")
            return {}

    def _expand_short_url(self, short_url: str) -> str:
        headers = {"User-Agent": self.user_agent}
        try:
            resp = requests.head(
                short_url,
                headers=headers,
                timeout=10,
                allow_redirects=True,
                verify=False,
            )
            return resp.url
        except Exception:
            return short_url

    def _parse_weibo_fallback(self, url: str, cookie_path: str) -> dict:
        mblogid = None
        patterns = [
            r"/(?:detail|status|tv/show)/([A-Za-z0-9]+)",
            r"weibo\.(?:com|cn)/\d+/([A-Za-z0-9]+)",
            r"id=([A-Za-z0-9]+)",
            r"weibo\.(?:com|cn)/([A-Za-z0-9]+)$",
        ]
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                mblogid = match.group(1)
                break
        if not mblogid:
            parts = [p for p in url.split("?")[0].split("/") if p]
            if parts:
                mblogid = parts[-1]
        if not mblogid:
            return None

        user_cookies = self._load_cookies_to_dict(cookie_path) if cookie_path else {}
        request_cookies = user_cookies if user_cookies else self._generate_weibo_visitor_cookies()
        if not request_cookies:
            request_cookies = {}

        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url else None
        )

        pc_headers = {
            "User-Agent": self.user_agent,
            "Referer": f"https://weibo.com/detail/{mblogid}",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
        }

        try:
            resp = requests.get(
                f"https://weibo.com/ajax/statuses/show?id={mblogid}",
                headers=pc_headers,
                cookies=request_cookies,
                timeout=12,
                verify=False,
                proxies=proxies,
            )
            if resp.status_code != 200:
                return None

            data = resp.json()
            if not data or "user" not in data:
                return None

            uploader = data.get("user", {}).get("screen_name", "微博用户")
            mid = data.get("mid") or data.get("idstr")
            is_long_text = data.get("isLongText", False)

            def clean_text(raw: str) -> str:
                if not raw:
                    return ""
                raw = re.sub(r"<br\s*/?>", "\n", raw)
                raw = re.sub(r"<[^>]+>", "", raw)
                raw = raw.replace("\u200b", "").replace("​​​", "")
                return "\n".join(line.strip() for line in raw.splitlines() if line.strip())

            full_text = ""
            for key in ["longTextContent_raw", "longTextContent", "text_raw", "text"]:
                val = data.get(key)
                if not val and data.get("longText"):
                    val = data["longText"].get(key.replace("longText", "longTextContent"))
                if val and isinstance(val, str) and len(val) > 100:
                    full_text = clean_text(val)
                    break

            if (is_long_text or len(full_text) < 50) and mblogid:
                try:
                    lt_resp = requests.get(
                        f"https://weibo.com/ajax/statuses/longtext?id={mblogid}",
                        headers=pc_headers,
                        cookies=request_cookies,
                        timeout=10,
                        verify=False,
                        proxies=proxies,
                    )
                    if lt_resp.status_code == 200:
                        lt_data = lt_resp.json().get("data", {})
                        lt_text = lt_data.get("longTextContent") or lt_data.get("longTextContent_raw")
                        if lt_text:
                            full_text = clean_text(lt_text)
                except Exception as e:
                    logger.debug(f"[social_parser] longtext 接口失败: {e}")

            if (is_long_text or len(full_text) < 50) and mid:
                try:
                    m_headers = {
                        "User-Agent": "Mozilla/5.0 (Linux; Android 10; SM-G960U) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
                        "Referer": f"https://m.weibo.cn/detail/{mblogid}",
                        "Accept": "application/json, text/plain, */*",
                        "X-Requested-With": "XMLHttpRequest",
                    }
                    ext_resp = requests.get(
                        f"https://m.weibo.cn/statuses/extend?id={mid}",
                        headers=m_headers,
                        cookies=request_cookies,
                        timeout=10,
                        verify=False,
                        proxies=proxies,
                    )
                    if ext_resp.status_code == 200:
                        ext_data = ext_resp.json().get("data", {})
                        ext_text = ext_data.get("longTextContent") or ext_data.get("text")
                        if ext_text:
                            full_text = clean_text(ext_text)
                except Exception as e:
                    logger.debug(f"[social_parser] 移动端 extend 接口失败: {e}")

            if not full_text:
                full_text = clean_text(data.get("text_raw") or data.get("text", ""))

            retweeted = data.get("retweeted_status")
            target_status = retweeted if retweeted else data

            if retweeted:
                main_text = full_text
                ret_text = clean_text(
                    retweeted.get("longTextContent_raw")
                    or retweeted.get("longTextContent")
                    or retweeted.get("text_raw")
                    or retweeted.get("text", "")
                )
                ret_user = retweeted.get("user", {}).get("screen_name", "未知原作者")
                if main_text and ret_text:
                    final_text = f"{main_text}\n\n--------------------\n转发自 @{ret_user}:\n{ret_text}"
                else:
                    final_text = main_text or ret_text
            else:
                final_text = full_text

            def extract_images_from_status(status_obj: dict) -> list:
                images = []
                if not status_obj:
                    return images
                pic_infos = status_obj.get("pic_infos") or {}
                pic_ids = status_obj.get("pic_ids") or list(pic_infos.keys())
                for pid in pic_ids:
                    info = pic_infos.get(pid) or {}
                    url = (
                        info.get("largest", {}).get("url")
                        or info.get("original", {}).get("url")
                        or info.get("mw2000", {}).get("url")
                        or info.get("large", {}).get("url")
                        or info.get("orj1080", {}).get("url")
                        or info.get("bmiddle", {}).get("url")
                    )
                    if url and url not in images:
                        images.append(url)
                if not images and pic_ids:
                    for pid in pic_ids:
                        if not pid:
                            continue
                        constructed = f"https://wx1.sinaimg.cn/large/{pid}.jpg"
                        if constructed not in images:
                            images.append(constructed)
                if not images:
                    for pic in status_obj.get("pics") or []:
                        if isinstance(pic, dict):
                            url = (
                                pic.get("large", {}).get("url")
                                or pic.get("url")
                                or pic.get("original_pic")
                            )
                            if url and url not in images:
                                images.append(url)
                return images

            images = extract_images_from_status(target_status)

            video_url = None
            page_info = target_status.get("page_info", {}) or {}
            media_info = page_info.get("media_info", {}) or {}
            if media_info:
                play_list = media_info.get("playback_list") or []
                best = None
                best_bitrate = -1
                for item in play_list:
                    pinfo = item.get("play_info") if isinstance(item, dict) else None
                    if pinfo and pinfo.get("url"):
                        br = int(pinfo.get("bitrate") or 0)
                        if br > best_bitrate:
                            best = pinfo["url"]
                            best_bitrate = br
                video_url = best or media_info.get("stream_url_hd") or media_info.get("stream_url")

            return {
                "uploader": uploader,
                "text": final_text,
                "images": images,
                "video_url": video_url,
            }
        except Exception as e:
            logger.warning(f"微博 PC AJAX 解析失败: {e}")

        return None

    # ========== 视频下载 ==========
    def _download_video_manual_merge(
        self,
        url: str,
        cookie_path: str,
        player_client: str | None = None,
    ) -> tuple:
        configured = str(
            player_client
            or getattr(self, "youtube_player_client", "default")
            or "default"
        ).strip() or "default"
        # YouTube 的 player_client 会随站点策略失效（典型报错：
        # "Requested format is not available" / HTTP 403）。默认客户端失败后
        # 自动改用 tv_embedded 再试一轮，避免单客户端被封后整条链路不可用。
        clients = [configured]
        if configured != "tv_embedded":
            clients.append("tv_embedded")

        last_error = None
        for client_index, active_client in enumerate(clients):
            max_retries = 2 if client_index == 0 else 1
            for attempt in range(max_retries):
                try:
                    return self._do_download_video_manual_merge(
                        url, cookie_path, active_client
                    )
                except Exception as e:
                    last_error = e
                    logger.warning(
                        f"[social_parser] 视频下载失败 (客户端 {active_client}, "
                        f"尝试 {attempt+1}/{max_retries}): {e}"
                    )
                    if attempt < max_retries - 1:
                        time.sleep(5)
            error_text = str(last_error or "")
            recoverable = (
                "Requested format is not available" in error_text
                or "403" in error_text
                or "Sign in to confirm" in error_text
            )
            if client_index == 0 and recoverable:
                logger.warning(
                    "[social_parser] 当前 YouTube 客户端不可用，自动回退"
                    " tv_embedded 重试"
                )
                continue
            break
        raise last_error

    def _do_download_video_manual_merge(
        self,
        url: str,
        cookie_path: str,
        player_client: str = "default",
    ) -> tuple:
        ts = int(time.time())
        temp_dir = tempfile.gettempdir()
        out_path = os.path.join(temp_dir, f"merged_{ts}.mp4")

        ffmpeg_dir = (
            os.path.dirname(self.ffmpeg_exe)
            if (self.ffmpeg_exe and os.path.isabs(self.ffmpeg_exe))
            else None
        )

        opts = {
            "quiet": True,
            "no_warnings": True,
            "proxy": self.proxy_url or None,
            "cookiefile": (
                cookie_path
                if (cookie_path and os.path.exists(cookie_path))
                else None
            ),
            "outtmpl": os.path.join(temp_dir, f"dl_{ts}_%(id)s.%(ext)s"),
            "format": (
                "bestvideo[height<=2160][vcodec^=avc1]+bestaudio[ext=m4a]/bestvideo[height<=2160]+bestaudio/best"
            ),
            "merge_output_format": "mp4",
            "extractor_args": self._sp_yt_extractor_args(player_client),
            "sleep_interval_requests": 1,
            "max_sleep_interval_requests": 3,
        }
        if ffmpeg_dir:
            opts["ffmpeg_location"] = ffmpeg_dir

        try:
            with YoutubeDL(opts) as ydl:
                v_info = ydl.extract_info(url, download=True)
                downloaded_file = ydl.prepare_filename(v_info)
                base, _ = os.path.splitext(downloaded_file)
                target_file = base + ".mp4"
                if os.path.exists(target_file):
                    return target_file, v_info
                elif os.path.exists(downloaded_file):
                    return downloaded_file, v_info
        except Exception as direct_err:
            logger.warning(
                "[social_parser] yt-dlp 原生下载合并失败，降级切换手动分轨合并:"
                f" {direct_err}"
            )

        v_tmpl = os.path.join(temp_dir, f"v_{ts}_%(id)s.%(ext)s")
        a_tmpl = os.path.join(temp_dir, f"a_{ts}_%(id)s.%(ext)s")

        common_opts = {
            "quiet": True,
            "no_warnings": True,
            "proxy": self.proxy_url or None,
            "cookiefile": (
                cookie_path
                if (cookie_path and os.path.exists(cookie_path))
                else None
            ),
            "extractor_args": self._sp_yt_extractor_args(player_client),
            "sleep_interval_requests": 1,
            "max_sleep_interval_requests": 3,
        }
        if ffmpeg_dir:
            common_opts["ffmpeg_location"] = ffmpeg_dir

        v_opts = {**common_opts, "outtmpl": v_tmpl, "format": "bestvideo[height<=2160][vcodec^=avc1]/bestvideo[height<=2160]/bestvideo"}
        a_opts = {**common_opts, "outtmpl": a_tmpl, "format": "bestaudio[ext=m4a]/bestaudio"}

        v_file, a_file = "", ""
        with YoutubeDL(v_opts) as ydl:
            v_info = ydl.extract_info(url, download=True)
            v_file = ydl.prepare_filename(v_info)
        with YoutubeDL(a_opts) as ydl:
            v_info_a = ydl.extract_info(url, download=True)
            a_file = ydl.prepare_filename(v_info_a)

        try:
            self._ffmpeg_merge_smart(v_file, a_file, out_path)
        except Exception as e:
            logger.warning(f"[social_parser] 合并失败，回退纯视频流: {e}")
            if os.path.exists(v_file):
                shutil.move(v_file, out_path)
            else:
                raise Exception("无法生成有效视频文件")

        for f in [v_file, a_file]:
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

        return out_path, v_info

    def _download_video_direct(
        self,
        url: str,
        cookie_path: str,
        player_client: str | None = None,
    ) -> tuple:
        ts = int(time.time())
        temp_dir = tempfile.gettempdir()
        out_tmpl = os.path.join(temp_dir, f"direct_{ts}_%(id)s.%(ext)s")

        opts = {
            "quiet": True,
            "no_warnings": True,
            "proxy": self.proxy_url or None,
            "cookiefile": (
                cookie_path
                if (cookie_path and os.path.exists(cookie_path))
                else None
            ),
            "outtmpl": out_tmpl,
            "format": "best",
            "extractor_args": self._sp_yt_extractor_args(player_client),
            "sleep_interval_requests": 1,
            "max_sleep_interval_requests": 3,
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            return filename, info

    def _download_direct_file(
        self,
        url: str,
        suffix: str = ".mp4",
        referer: str = "https://weibo.com/",
        use_proxy: bool = False,
        max_retries: int = 3,
    ) -> str:
        """直接下载直链文件（微博 / 抖音 / X / Instagram 视频）。

        CDN 直链偶发 SSL EOF / 连接重置（Instagram fbcdn 尤其常见），
        这里对网络类异常做退避重试，避免一次抖动就整条解析失败。
        """
        ts = int(time.time())
        temp_dir = tempfile.gettempdir()
        out_path = os.path.join(temp_dir, f"direct_{ts}{suffix}")

        headers = {
            "User-Agent": self.user_agent,
            "Referer": referer,
        }
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if (use_proxy and self.proxy_url)
            else None
        )

        last_error = None
        for attempt in range(max_retries):
            try:
                resp = requests.get(
                    url,
                    headers=headers,
                    proxies=proxies,
                    timeout=60,
                    verify=False,
                    stream=True,
                )
                resp.raise_for_status()

                with open(out_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

                if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
                    raise Exception("直链视频下载失败或文件体积异常")
                return out_path
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                OSError,
            ) as e:
                last_error = e
                if os.path.exists(out_path):
                    try:
                        os.remove(out_path)
                    except OSError:
                        pass
                if attempt < max_retries - 1:
                    logger.warning(
                        f"[social_parser] 直链下载网络异常"
                        f" (尝试 {attempt + 1}/{max_retries}): {str(e)[:160]}"
                    )
                    time.sleep(2 * (attempt + 1))
                    continue
            except Exception:
                if os.path.exists(out_path):
                    try:
                        os.remove(out_path)
                    except OSError:
                        pass
                raise
        raise last_error

    def _sp_download_x_video(self, url: str) -> str:
        """X（Twitter）视频直链下载。

        部署环境在国内，video.twimg.com 直连会被重置（ConnectionResetError 10054），
        因此只要配置了代理就优先走代理；仅在未配置代理时才直连。
        """
        if self.proxy_url:
            try:
                return self._download_direct_file(
                    url, ".mp4", "https://x.com/", True
                )
            except Exception as e:
                logger.warning(
                    f"[social_parser] X 视频经代理下载失败，改用直连重试: {e}"
                )
        return self._download_direct_file(url, ".mp4", "https://x.com/")

    def _ffmpeg_merge_smart(self, video_file: str, audio_file: str, output: str):
        ffmpeg_cmd = self.ffmpeg_exe or "ffmpeg"
        probe_cmd = [ffmpeg_cmd, "-i", video_file, "-f", "null", "-"]
        res = subprocess.run(probe_cmd, capture_output=True, text=True)
        vcodec = None
        for line in (res.stderr + res.stdout).split("\n"):
            if "Stream #0:0" in line or "Video:" in line:
                vcodec = (
                    line.split("Video:")[1].split(",")[0].split(" ")[0].strip()
                    if "Video:" in line
                    else "unknown"
                )
                break
        need_convert = vcodec and vcodec != "h264"
        if need_convert:
            cmd = [
                ffmpeg_cmd, "-i", video_file, "-i", audio_file,
                "-c:v", "libx264", "-c:a", "aac",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                "-map", "0:v:0", "-map", "1:a:0", "-y", output,
            ]
        else:
            cmd = [
                ffmpeg_cmd, "-i", video_file, "-i", audio_file,
                "-c:v", "copy", "-c:a", "aac",
                "-map", "0:v:0", "-map", "1:a:0", "-y", output,
            ]
        subprocess.run(cmd, capture_output=True, check=True)

    # ========== Twitter 图文深度解密组件 ==========
    def _extract_tweet_id(self, url: str) -> str:
        match = re.search(r"/status/(\d+)", url)
        return match.group(1) if match else None

    def _parse_twitter_syndication(self, tweet_id: str) -> dict:
        # X 要求在 id 之外附带 token，缺失时该接口只返回 {} / tweet tombstone。
        token = f"{(int(tweet_id) / 1e15) * math.pi}".replace(".", "")[:18]
        url = (
            f"https://cdn.syndication.twimg.com/tweet-result"
            f"?id={tweet_id}&token={token}&lang=zh"
        )
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url else None
        )
        try:
            resp = requests.get(url, headers=headers, proxies=proxies, timeout=10, verify=False)
            if resp.status_code != 200:
                return None
            raw = resp.json()
        except Exception:
            return None

        def _collect_media(node):
            """从一个 tweet 节点收集图片 URL 列表和视频 URL"""
            photos = []
            seen_photo_urls = set()
            video_url = None
            if not isinstance(node, dict):
                return photos, video_url

            for key in ("photos", "mediaDetails"):
                arr = node.get(key) or []
                if not isinstance(arr, list):
                    continue
                for m in arr:
                    if not isinstance(m, dict):
                        continue
                    m_type = (m.get("type") or "").lower()
                    if m_type in ("video", "animated_gif") or m.get("video_info"):
                        variants = (m.get("video_info") or {}).get("variants") or []
                        best = None
                        best_br = -1
                        for v in variants:
                            if v.get("content_type") == "video/mp4" and v.get("url"):
                                br = int(v.get("bitrate") or 0)
                                if br > best_br:
                                    best_br = br
                                    best = v["url"]
                        if best and not video_url:
                            video_url = best
                        continue
                    # mediaDetails 里的 url 是 t.co 短链（指向 HTML 页面），
                    # 真正的图片地址在 media_url_https，必须优先取它。
                    u = (
                        m.get("media_url_https")
                        or m.get("media_url")
                        or m.get("url")
                    )
                    if not u or "t.co/" in u:
                        continue
                    if u.lower().split("?")[0].endswith(
                        (".mp4", ".webm", ".mov", ".m3u8")
                    ):
                        continue
                    if u in seen_photo_urls:
                        continue
                    seen_photo_urls.add(u)
                    photos.append({"url": u})

            if not video_url and isinstance(node.get("video"), dict):
                variants = node["video"].get("variants") or []
                best = None
                best_br = -1
                for v in variants:
                    if v.get("content_type") == "video/mp4" and v.get("url"):
                        br = int(v.get("bitrate") or 0)
                        if br > best_br:
                            best_br = br
                            best = v["url"]
                video_url = best

            return photos, video_url

        photos, video_url = _collect_media(raw)

        # 递归处理 quoted_tweet / retweeted_status
        for qkey in ("quoted_tweet", "retweeted_status", "quoted_status"):
            sub = raw.get(qkey)
            if isinstance(sub, dict):
                sub_photos, sub_video = _collect_media(sub)
                existing_urls = {p.get("url") for p in photos if isinstance(p, dict)}
                for sp in sub_photos:
                    if sp.get("url") and sp["url"] not in existing_urls:
                        photos.append(sp)
                        existing_urls.add(sp["url"])
                if not video_url and sub_video:
                    video_url = sub_video

        main_text = self._sp_coerce_text(raw.get("text") or raw.get("raw_text"))
        sub_text = ""
        for qkey in ("quoted_tweet", "retweeted_status", "quoted_status"):
            sub = raw.get(qkey)
            if isinstance(sub, dict):
                st = self._sp_coerce_text(sub.get("text"))
                if st:
                    sub_user = (
                        ((sub.get("user") or {}).get("name"))
                        or ((sub.get("user") or {}).get("screen_name"))
                        or "原推"
                    )
                    sub_text = f"\n\n--------------------\n引用 @{sub_user}:\n{st}"
                    break

        user = raw.get("user") or {}
        return {
            "user": {
                "name": user.get("name") or user.get("screen_name") or "未知作者",
            },
            "text": (main_text + sub_text).strip(),
            "photos": photos,
            "video_url": video_url,
            "possibly_sensitive": bool(raw.get("possibly_sensitive", False)),
        }

    def _parse_fxtwitter_fallback(self, tweet_id: str) -> dict:
        """第三方 X 解析节点兜底。

        优先 api.fxtwitter.com（v2 结构），失败时回退 api.vxtwitter.com（旧结构）。
        注意 api.vxtwitter.com 现在经常被 Cloudflare 拦截返回 403，因此以 fxtwitter 为主。
        """
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url else None
        )
        data = None
        for api in ("https://api.fxtwitter.com", "https://api.vxtwitter.com"):
            try:
                resp = requests.get(
                    f"{api}/status/{tweet_id}",
                    headers=headers,
                    proxies=proxies,
                    timeout=12,
                    verify=False,
                )
                if resp.status_code != 200:
                    logger.warning(
                        f"[social_parser] {api} 返回 HTTP {resp.status_code}，尝试下一个节点"
                    )
                    continue
                payload = resp.json()
            except Exception as e:
                logger.warning(f"[social_parser] {api} 节点请求失败: {e}")
                continue
            if isinstance(payload, dict) and (
                payload.get("tweet") or payload.get("text") or payload.get("mediaURLs")
            ):
                data = payload
                break

        if not data:
            return None

        photos = []
        video_url = None
        duration = 0
        width = None
        height = None
        tweet = data.get("tweet")
        if isinstance(tweet, dict):
            # fxtwitter v2 结构：media.photos / media.videos
            media = tweet.get("media") or {}
            for p in media.get("photos") or []:
                u = p.get("url") if isinstance(p, dict) else None
                if u:
                    photos.append({"url": u})
            for v in media.get("videos") or []:
                if not isinstance(v, dict):
                    continue
                best = None
                best_br = -1
                for var in v.get("variants") or []:
                    if var.get("content_type") == "video/mp4" and var.get("url"):
                        br = int(var.get("bitrate") or 0)
                        if br > best_br:
                            best_br = br
                            best = var["url"]
                candidate = v.get("url") or best
                if candidate and not video_url:
                    video_url = candidate
                    duration = int(v.get("duration") or 0)
                    width = v.get("width")
                    height = v.get("height")
            author = tweet.get("author") or {}
            uploader = author.get("name") or author.get("screen_name") or ""
            text = self._sp_coerce_text(
                tweet.get("text") or tweet.get("raw_text")
            )
        else:
            # 旧 vxtwitter 结构：mediaURLs / media_extended
            media_urls = data.get("mediaURLs") or data.get("media_urls") or []
            seen = set()
            for u in media_urls:
                if not u or u in seen:
                    continue
                seen.add(u)
                low = u.lower().split("?")[0]
                if low.endswith((".mp4", ".webm", ".mov", ".m3u8")):
                    if not video_url:
                        video_url = u
                else:
                    photos.append({"url": u})

            for m in data.get("media_extended") or []:
                if not isinstance(m, dict):
                    continue
                m_type = (m.get("type") or "").lower()
                m_url = m.get("url")
                if not m_url or m_url in seen:
                    continue
                seen.add(m_url)
                if m_type in ("video", "gif"):
                    if not video_url:
                        video_url = m_url
                        duration = int(m.get("duration") or 0)
                        width = m.get("width")
                        height = m.get("height")
                else:
                    photos.append({"url": m_url})
            uploader = data.get("user_name") or data.get("user_screen_name") or ""
            text = self._sp_coerce_text(data.get("text"))

        return {
            "user": {"name": uploader or "未知作者"},
            "text": text,
            "photos": photos,
            "video_url": video_url,
            "duration": duration,
            "width": width,
            "height": height,
            "possibly_sensitive": (
                bool(tweet.get("possibly_sensitive", False))
                if isinstance(tweet, dict)
                else False
            ),
        }

    # ========== Instagram 备用解析 ==========
    def _load_cookies_to_dict(self, cookie_path: str) -> dict:
        cookies = {}
        if not cookie_path or not os.path.exists(cookie_path):
            return cookies
        try:
            with open(cookie_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) < 7:
                        parts = line.split()
                    if len(parts) >= 7:
                        # yt-dlp 导出的 cookie 中 sessionid 等可能带百分号编码
                        # （如 %3A 表示冒号），直接原样发送 IG 不认，需解码。
                        cookies[parts[5]] = unquote(parts[6])
        except Exception:
            pass
        return cookies

    def _shortcode_to_media_id(self, shortcode: str) -> int:
        char_map = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        media_id = 0
        for c in shortcode:
            idx = char_map.find(c)
            if idx == -1:
                raise ValueError(f"Invalid character '{c}' in shortcode")
            media_id = media_id * 64 + idx
        return media_id

    def _best_video_url(self, formats) -> str | None:
        """从 yt-dlp 的 formats 列表里挑分辨率最高的视频直链（需含视频流）。"""
        vid = [
            f
            for f in (formats or [])
            if f.get("vcodec") and str(f.get("vcodec")) != "none" and f.get("url")
        ]
        if not vid:
            return None
        vid.sort(
            key=lambda f: (int(f.get("height") or 0), int(f.get("width") or 0)),
            reverse=True,
        )
        return vid[0].get("url")

    def _best_audio_url(self, formats) -> str | None:
        """从 yt-dlp 的 formats 列表里挑最佳纯音频直链。

        Instagram Reel / 抖音等 DASH 音画分离源会把音频放在独立的
        ``acodec!=none, vcodec=none`` 流里，必须与视频流合并才有声音。
        """
        aud = [
            f
            for f in (formats or [])
            if f.get("url")
            and f.get("acodec")
            and str(f.get("acodec")) != "none"
            and (not f.get("vcodec") or str(f.get("vcodec")) == "none")
        ]
        if not aud:
            return None
        aud.sort(
            key=lambda f: int(f.get("abr") or f.get("tbr") or 0),
            reverse=True,
        )
        return aud[0].get("url")

    def _merge_video_with_audio_url(
        self,
        video_path: str,
        audio_url: str,
        referer: str = "https://www.instagram.com/",
    ) -> str | None:
        """下载音频流并与已下载的无声视频合并，返回合并后的文件路径。

        失败时返回 None，由调用方保留原视频，不影响主链路。
        """
        ts = int(time.time())
        temp_dir = tempfile.gettempdir()
        audio_path = os.path.join(temp_dir, f"ig_audio_{ts}.m4a")
        out_path = os.path.join(temp_dir, f"ig_av_{ts}.mp4")
        headers = {"User-Agent": self.user_agent, "Referer": referer}
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url
            else None
        )
        try:
            resp = requests.get(
                audio_url,
                headers=headers,
                proxies=proxies,
                timeout=60,
                verify=False,
                stream=True,
            )
            resp.raise_for_status()
            with open(audio_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            if not os.path.exists(audio_path) or os.path.getsize(audio_path) < 512:
                raise Exception("音频流下载失败或体积异常")
            self._ffmpeg_merge_smart(video_path, audio_path, out_path)
            if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
                raise Exception("音画合并结果异常")
        except Exception as e:
            logger.warning(f"[social_parser] 音轨下载/合并失败: {e}")
            return None
        finally:
            if os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except Exception:
                    pass
        # 合并成功：移除无声原文件，避免临时目录堆积
        if out_path != video_path and os.path.exists(video_path):
            try:
                os.remove(video_path)
            except Exception:
                pass
        return out_path

    def _best_thumb_url(self, thumbs) -> str | None:
        """从 yt-dlp 的 thumbnails 列表里挑像素面积最大的图片直链。"""
        ts = [t for t in (thumbs or []) if t.get("url")]
        if not ts:
            return None
        ts.sort(
            key=lambda t: int(t.get("width") or 0) * int(t.get("height") or 1),
            reverse=True,
        )
        return ts[0].get("url")

    def _parse_instagram_ytdlp(
        self, url: str, cookie_file: str | None = None
    ) -> dict | None:
        """使用 yt-dlp 的 Instagram 专用提取器解析（免 Cookie 优先）。

        与第三方中转 / 官方 Cookie 通道并列，作为 Instagram 解析的第一优先入口。
        默认不传 cookie_file（即免 Cookie 直连）：公开帖子通常由 yt-dlp 社区维护的
        Instagram 提取器直接抓取成功；仅当调用方显式传入时才挂登录态 Cookie。

        安全边界：
        - 仅接受 instagram.com 链接，拒绝任意内网 / 非 IG 地址（防 SSRF）；
        - 通过 allowed_extractors 禁用 generic 提取器，避免 yt-dlp 把链接当作
          任意网页 / 内网地址去抓取。

        返回与 _parse_instagram_mirror 相同结构的 dict，便于复用下游下载 / 翻转 /
        发送管线（images 为图片直链列表，video_url 为视频直链或 None）。
        """
        if "instagram.com" not in url.lower():
            logger.warning(
                "[social_parser] 拒绝非 Instagram 链接进入 yt-dlp 解析: " + url
            )
            return None
        opts = {
            "quiet": True,
            "no_warnings": True,
            "no_color": True,
            "proxy": self.proxy_url or None,
            "cookiefile": (
                cookie_file
                if (cookie_file and os.path.exists(cookie_file))
                else None
            ),
            # 禁用 generic 提取器，仅允许站点专用提取器（含 Instagram），防 SSRF
            "allowed_extractors": ["default", "-generic"],
            "ignore_no_formats_error": True,
            "noplaylist": False,
            "playlist_items": "1-10",
            "sleep_interval_requests": 1,
            "max_sleep_interval_requests": 3,
        }
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as e:
            err = str(e).lower()
            # Instagram 会用这段文案拒绝受限内容（年龄 / 地区 / 粉丝门槛）。
            # 此时页面里根本没有视频数据，继续走网页兜底只会抓到站点资源图。
            if (
                "available to everyone" in err
                or "certain audiences" in err
                or "audience restriction" in err
            ):
                self._ins_audience_restricted = True
                logger.warning(
                    "[social_parser] Instagram 内容受受众限制，当前账号无权访问: "
                    + str(e)[:160]
                )
            elif (
                "login required" in err
                or "not logged in" in err
                or "401" in err
                or "could not authenticate" in err
            ):
                logger.info(
                    "[social_parser] yt-dlp Instagram 免 Cookie 抓取被要求登录"
                    "（公开内容已加固；私密 / 限流内容需 Cookie 或第三方中转）: "
                    + str(e)[:120]
                )
            else:
                logger.warning(f"[social_parser] yt-dlp Instagram 解析异常: {e}")
            return None
        if not info:
            return None

        images, video_url, audio_url = [], None, None
        if info.get("_type") == "playlist" and info.get("entries"):
            # 图文 carousel：每个 entry 要么含视频流，要么是一张图（在 thumbnails 里）
            for entry in info["entries"][:10]:
                if not entry:
                    continue
                vu = self._best_video_url(entry.get("formats"))
                if vu and not video_url:
                    video_url = vu
                    audio_url = self._best_audio_url(entry.get("formats"))
                else:
                    iu = self._best_thumb_url(entry.get("thumbnails"))
                    if iu and iu not in images:
                        images.append(iu)
        else:
            vu = self._best_video_url(info.get("formats"))
            if vu:
                video_url = vu
                audio_url = self._best_audio_url(info.get("formats"))
            else:
                iu = self._best_thumb_url(info.get("thumbnails"))
                if iu:
                    images.append(iu)

        # 纯视频帖的封面不应作为图片发送，这里 images 保持为空即符合下游预期。
        text = (info.get("description") or info.get("title") or "").strip()
        uploader = (
            info.get("uploader")
            or info.get("channel")
            or info.get("uploader_id")
            or "未知作者"
        )
        if not (images or video_url):
            logger.warning(
                "[social_parser] yt-dlp Instagram 未提取到任何可下载媒体"
                "（可能为私密账号 / 已删除 / 需登录）"
            )
            return None
        logger.info(
            "[social_parser] yt-dlp Instagram 解析成功（图片"
            f" {len(images)} 张{'，含视频直链' if video_url else ''}）"
        )
        return {
            "uploader": uploader,
            "text": text,
            "images": images[:9],
            "video_url": video_url,
            "audio_url": audio_url,
            "source": "ytdlp",
        }

    def _parse_instagram_mirror(self, url: str, mirror_url: str | None = None) -> dict | None:
        """走用户配置的第三方解析中转地址（可选通道）。

        Instagram 官方通道对匿名请求一律返回 login_required，而登录态 cookies
        又容易导致账号被封。若配置了 instagram_settings.mirror_url，这里会优先
        走它：地址中可用 {url}（帖子链接）或 {code}（帖子短码）作为占位符，未含
        占位符时自动以 ?url= 形式附加。返回体按 JSON 优先、HTML 兜底解析。
        未配置中转地址时返回 None，不影响原有 cookies 链路。

        可同时配置多个中转地址（逗号或换行分隔），逐个尝试直到成功。
        """
        mirror = str(mirror_url or getattr(self, "ig_mirror_url", "") or "").strip()
        if not mirror:
            return None
        match = re.search(r"/(?:p|reel|tv|stories|share/p)/([^/?#\s]+)", url)
        shortcode = match.group(1) if match else ""
        target = mirror.replace("{url}", quote(url, safe="")).replace(
            "{code}", shortcode
        )
        if "{url}" not in mirror and "{code}" not in mirror:
            target += ("&" if "?" in target else "?") + "url=" + quote(url, safe="")
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url
            else None
        )
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        try:
            resp = requests.get(
                target, headers=headers, proxies=proxies, timeout=20, verify=False
            )
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or resp.encoding
            body = resp.text
        except Exception as e:
            logger.warning(f"[social_parser] Instagram 中转通道请求失败: {e}")
            return None

        def _walk(node, cb):
            if isinstance(node, dict):
                cb(node)
                for item in node.values():
                    _walk(item, cb)
            elif isinstance(node, list):
                for item in node:
                    _walk(item, cb)

        text_keys = ("caption", "description", "text", "title", "content")
        user_keys = (
            "username",
            "uploader",
            "author",
            "user_name",
            "nickname",
            "full_name",
        )
        media_exts = (
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".heic",
            ".gif",
            ".mp4",
            ".mov",
            ".m3u8",
        )
        text, uploader, video_url = "", "", ""
        images, urls = [], []

        data = None
        if "json" in (resp.headers.get("Content-Type") or "").lower():
            try:
                data = resp.json()
            except Exception:
                data = None
        if data is None:
            try:
                data = json.loads(body)
            except Exception:
                data = None

        if data is not None:

            def _collect(node):
                nonlocal text, uploader, video_url
                for key, val in node.items():
                    lk = key.lower()
                    if (
                        not uploader
                        and lk in user_keys
                        and isinstance(val, str)
                        and val.strip()
                    ):
                        uploader = val.strip()
                    if not text and lk in text_keys:
                        if isinstance(val, str) and val.strip():
                            text = val.strip()
                        elif isinstance(val, dict):
                            inner = val.get("text") or val.get("value")
                            if isinstance(inner, str) and inner.strip():
                                text = inner.strip()
                    if not video_url and lk in (
                        "video_url",
                        "video",
                        "playback_url",
                        "video_versions",
                    ):
                        cand = val
                        if isinstance(cand, dict):
                            cand = cand.get("url")
                        elif isinstance(cand, list) and cand:
                            first = cand[0]
                            cand = first.get("url") if isinstance(first, dict) else first
                        if isinstance(cand, str) and cand.startswith("http"):
                            video_url = cand

            _walk(data, _collect)

            def _scan(node):
                if isinstance(node, str):
                    if node.startswith("http") and any(
                        ext in node.lower() for ext in media_exts
                    ):
                        urls.append(node)
                elif isinstance(node, dict):
                    for val in node.values():
                        _scan(val)
                elif isinstance(node, list):
                    for val in node:
                        _scan(val)

            _scan(data)
        else:
            desc = re.search(
                r'<meta[^>]+(?:property|name)=["\']og:description["\']\s+'
                r'content=["\']([^"\']+)["\']',
                body,
            )
            if desc:
                text = desc.group(1)
            ogv = re.search(
                r'<meta[^>]+(?:property|name)=["\']og:video["\']\s+'
                r'content=["\']([^"\']+)["\']',
                body,
            )
            if ogv:
                video_url = ogv.group(1)
            title = re.search(r"<title>([^<]+)</title>", body)
            if title and "on Instagram" in title.group(1):
                uploader = (
                    title.group(1).split("on Instagram")[0].replace("•", "").strip()
                )
            if not uploader:
                user_match = re.search(r'"username"\s*:\s*"([^"]+)"', body)
                if user_match:
                    uploader = user_match.group(1)
            for raw in re.findall(r'https?://[^\s"\'\\<>]+', body):
                urls.append(raw.replace("\\u0026", "&").replace("\\/", "/"))

        for item in urls:
            low = item.lower()
            if any(
                junk in low
                for junk in ("profile", "avatar", "logo", "/theme/", "100x100", "150x150")
            ):
                continue
            if any(ext in low for ext in (".mp4", ".mov", ".m3u8")):
                if not video_url:
                    video_url = item
                continue
            if item not in images:
                images.append(item)

        if not (text or images or video_url):
            logger.warning("[social_parser] Instagram 中转通道未解析出有效内容")
            return None
        logger.info(
            "[social_parser] Instagram 中转通道解析成功（图片"
            f" {len(images)} 张{'，含视频直链' if video_url else ''}）"
        )
        return {
            "uploader": uploader or "未知作者",
            "text": text,
            "images": images[:9],
            "video_url": video_url,
        }

    def _parse_instagram_fallback(self, url: str, cookie_path: str) -> dict | None:
        match = re.search(r"/p/([^/?#\s]+)", url)
        if not match:
            match = re.search(r"/(?:reel|stories|share/p)/([^/?#\s]+)", url)
        if not match:
            logger.error("[social_parser] 未能从URL中提取到 Instagram 帖子短代码")
            return None
        shortcode = match.group(1)
        self._ins_cookie_dead = False
        uploader, text, images = "未知作者", "", []
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url else None
        )
        official_cookies = self._load_cookies_to_dict(cookie_path)
        if not official_cookies:
            logger.info(
                "[social_parser] Instagram 按用户要求不使用登录 Cookie，"
                "且未配置第三方中转地址，跳过官方通道"
            )
            return None
        csrftoken = official_cookies.get("csrftoken", "")
        base_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://www.instagram.com/",
            "X-CSRFToken": csrftoken,
            "X-Requested-With": "XMLHttpRequest",
            "X-IG-App-ID": "936619743392459",
        }
        try:
            json_url = f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=1"
            # 死会话时 IG 会把该端点重定向到自身造成 30 次重定向死循环，
            # 关掉自动跟随，302/403 一律视为未授权，直接走下一节点。
            resp = requests.get(json_url, headers=base_headers, cookies=official_cookies, proxies=proxies, timeout=12, verify=False, allow_redirects=False)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    media = data.get("graphql", {}).get("shortcode_media") or data.get("items", [{}])[0]
                    if media:
                        uploader = media.get("owner", {}).get("username") or media.get("user", {}).get("username", "未知作者")
                        caption = media.get("edge_media_to_caption", {}).get("edges", [])
                        if caption:
                            text = caption[0].get("node", {}).get("text", "")
                        if "edge_sidecar_to_children" in media:
                            for edge in media["edge_sidecar_to_children"]["edges"]:
                                node = edge["node"]
                                if node.get("is_video"):
                                    continue
                                urls = node.get("display_url")
                                if urls:
                                    images.append(urls)
                        elif media.get("display_url"):
                            images.append(media["display_url"])
                        if images:
                            logger.info("[social_parser] JSON 端点成功获取内容")
                            return {"uploader": uploader, "text": text, "images": images}
                except:
                    pass
            else:
                if resp.status_code in (301, 302, 403):
                    self._ins_cookie_dead = True
                logger.warning(f"[social_parser] JSON 端点请求失败，状态码: {resp.status_code}")
        except Exception as e:
            logger.warning(f"[social_parser] JSON 端点尝试出错: {e}")
        try:
            media_id = self._shortcode_to_media_id(shortcode)
            logger.info(f"[social_parser] 通过短码计算出 media_id: {media_id}")
            api_headers = {
                "User-Agent": "Instagram 300.0.0.29.110 Android (28/9; 440dpi; 1440x2560; google; Pixel 4; flame; en_US; 379614385)",
                "X-IG-App-ID": "936619743392459",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "*/*",
                "X-IG-Connection-Type": "WIFI",
            }
            api_url = f"https://i.instagram.com/api/v1/media/{media_id}/info/"
            api_resp = requests.get(api_url, headers=api_headers, cookies=official_cookies, proxies=proxies, timeout=10, verify=False, allow_redirects=False)
            if api_resp.status_code == 200:
                data = api_resp.json()
                if "items" in data and data["items"]:
                    item = data["items"][0]
                    uploader = item.get("user", {}).get("username", "未知作者")
                    caption = item.get("caption")
                    text = caption.get("text", "") if caption else ""
                    image_versions = item.get("image_versions2", {}).get("candidates", [])
                    for img in image_versions:
                        if img.get("url") and img["url"] not in images:
                            images.append(img["url"])
                    if images:
                        logger.info("[social_parser] 移动端 API (计算 media_id) 成功获取内容")
                        return {"uploader": uploader, "text": text, "images": images}
            else:
                if api_resp.status_code == 403 or "login_required" in api_resp.text:
                    self._ins_cookie_dead = True
                logger.warning(f"[social_parser] 移动端 API (计算) 请求失败，状态码: {api_resp.status_code}")
        except Exception as e:
            logger.warning(f"[social_parser] 计算 media_id 请求出错: {e}")
        try:
            page_url = f"https://www.instagram.com/p/{shortcode}/"
            resp = requests.get(page_url, headers=base_headers, cookies=official_cookies, proxies=proxies, timeout=12, verify=False, allow_redirects=False)
            if resp.status_code == 200:
                html = resp.text
                media_id_match = re.search(r'"media_id"\s*:\s*"(\d+)"', html)
                if media_id_match:
                    media_id = media_id_match.group(1)
                    logger.info(f"[social_parser] 从页面提取 media_id: {media_id}，尝试移动端 API...")
                    api_headers = {
                        "User-Agent": "Instagram 300.0.0.29.110 Android (28/9; 440dpi; 1440x2560; google; Pixel 4; flame; en_US; 379614385)",
                        "X-IG-App-ID": "936619743392459",
                        "X-Requested-With": "XMLHttpRequest",
                        "Accept": "*/*",
                        "X-IG-Connection-Type": "WIFI",
                    }
                    api_url = f"https://i.instagram.com/api/v1/media/{media_id}/info/"
                    api_resp = requests.get(api_url, headers=api_headers, cookies=official_cookies, proxies=proxies, timeout=10, verify=False, allow_redirects=False)
                    if api_resp.status_code == 200:
                        data = api_resp.json()
                        if "items" in data and data["items"]:
                            item = data["items"][0]
                            uploader = item.get("user", {}).get("username", "未知作者")
                            caption = item.get("caption")
                            text = caption.get("text", "") if caption else ""
                            image_versions = item.get("image_versions2", {}).get("candidates", [])
                            for img in image_versions:
                                if img.get("url") and img["url"] not in images:
                                    images.append(img["url"])
                            if images:
                                logger.info("[social_parser] 移动端 API (页面提取 media_id) 成功获取内容")
                                return {"uploader": uploader, "text": text, "images": images}
                    elif api_resp.status_code == 403 or "login_required" in api_resp.text:
                        self._ins_cookie_dead = True
            else:
                if resp.status_code in (301, 302, 403):
                    self._ins_cookie_dead = True
                logger.warning(f"[social_parser] 获取帖子页面失败，状态码: {resp.status_code}")
        except Exception as e:
            logger.warning(f"[social_parser] 页面解析/API 请求出错: {e}")
        try:
            if "html" not in locals() or not html:
                resp = requests.get(page_url, headers=base_headers, cookies=official_cookies, proxies=proxies, timeout=12, verify=False, allow_redirects=False)
                if resp.status_code == 200:
                    html = resp.text
                else:
                    return None
            if not html:
                return None
            desc_match = re.search(r'<meta[^>]+(?:\bproperty|\bname)=["\']og:description["\']\s+content=["\']([^"\']+)["\']', html)
            if desc_match:
                text = desc_match.group(1)
            title_match = re.search(r"<title>([^<]+)</title>", html)
            if title_match:
                t_val = title_match.group(1)
                if "on Instagram" in t_val:
                    uploader = t_val.split("on Instagram")[0].replace("•", "").strip()
            raw_cdns = re.findall(r'(https://[^"\s\\>]+?cdninstagram\.com/[^"\s\\>]+)', html)
            for img in raw_cdns:
                img_clean = img.replace("\\u0026", "&").replace("\\/", "/")
                parsed = urlparse(img_clean)
                host = (parsed.hostname or "").lower()
                path = parsed.path.lower()
                # static.cdninstagram.com/rsrc.php 是站点自身的 CSS/JS/图标，
                # 不是作品媒体。受限内容页面只含这类资源，早年会被误当图集发送。
                if host.startswith("static.") or "/rsrc.php/" in path:
                    continue
                is_media_path = (
                    "/v/" in path
                    or "/vp/" in path
                    or path.endswith((".jpg", ".jpeg", ".png", ".webp", ".mp4"))
                )
                if not is_media_path:
                    continue
                if any(x in img_clean.lower() for x in ["profile", "avatar", "logo", "150x150", "/theme/", "100x100"]):
                    continue
                if img_clean not in images:
                    images.append(img_clean)
            if images:
                logger.info(f"[social_parser] 常规网页解析成功，获取到 {len(images)} 张图片")
                return {"uploader": uploader, "text": text, "images": images}
        except Exception as e:
            logger.error(f"[social_parser] 网页解析发生异常: {e}")
        logger.error("[social_parser] 所有 Instagram 解析节点均失败，请检查 cookies 和代理设置。")
        return None

    def _download_image(self, url: str) -> str | None:
        referer = (
            "https://weibo.com/"
            if "weibo" in url.lower() or "sinaimg" in url.lower()
            else (
                "https://www.instagram.com/"
                if "instagram" in url.lower() or "cdninstagram" in url.lower()
                else (
                    "https://www.pixiv.net/"
                    if "pixiv.net" in url.lower() or "pximg.net" in url.lower()
                    else (
                        "https://www.artstation.com/"
                        if "artstation.com" in url.lower()
                        else "https://x.com/"
                    )
                )
            )
        )
        headers = {"User-Agent": self.user_agent, "Referer": referer}
        proxies = (
            None
            if "sinaimg.cn" in url or "weibo.cn" in url
            else (
                {"http": self.proxy_url, "https": self.proxy_url}
                if self.proxy_url
                else None
            )
        )
        resp = requests.get(url, headers=headers, proxies=proxies, timeout=20, verify=False)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").lower()
        if not content_type.startswith("image/"):
            # 短链 / 失效地址会返回 HTML、JSON 等非图片内容，
            # 直接丢弃，避免把网页当成图片发给客户端（QQ 会报 rich media transfer failed）。
            logger.warning(
                f"[social_parser] 跳过非图片响应 ({content_type or '未知类型'}): {url}"
            )
            return None
        if "png" in content_type:
            suffix = ".png"
        elif "gif" in content_type:
            suffix = ".gif"
        elif "webp" in content_type:
            suffix = ".webp"
        else:
            suffix = ".jpg"
        tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=tempfile.gettempdir())
        with open(tmp_file.name, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        size = os.path.getsize(tmp_file.name)
        if size < 1024 or not self._sp_is_valid_image(tmp_file.name):
            logger.warning(f"[social_parser] 丢弃无效图片 ({size} 字节): {url}")
            try:
                os.remove(tmp_file.name)
            except OSError:
                pass
            return None

        return tmp_file.name

    @staticmethod
    def _sp_is_valid_image(path: str) -> bool:
        """通过文件头魔数判断是否为真实图片（不依赖 Pillow）。"""
        try:
            with open(path, "rb") as f:
                head = f.read(12)
        except OSError:
            return False
        if head.startswith(b"\xff\xd8\xff"):  # JPEG
            return True
        if head.startswith(b"\x89PNG\r\n\x1a\n"):  # PNG
            return True
        if head.startswith((b"GIF87a", b"GIF89a")):  # GIF
            return True
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":  # WebP
            return True
        return False

    def _extract_info(self, url: str, opts: dict) -> dict:
        opts = dict(opts)
        opts["ignore_no_formats_error"] = True
        with YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    def _sp_check_cookie_status(self, cookie_path: str) -> dict:
        status = {"exists": False, "expired": False, "expired_count": 0, "total_count": 0}
        if not cookie_path or not os.path.exists(cookie_path):
            return status
        status["exists"] = True
        now = time.time()
        try:
            with open(cookie_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) < 7:
                        parts = line.split()
                    if len(parts) >= 7:
                        status["total_count"] += 1
                        try:
                            if 0 < int(parts[4]) < now:
                                status["expired_count"] += 1
                        except ValueError:
                            pass
            if status["expired_count"] > 0:
                status["expired"] = True
        except Exception:
            pass
        return status

    def _has_audio_stream(self, path: str) -> bool:
        """用 ffmpeg 探测本地媒体文件是否含音轨。

        - 找到 ``Audio:`` 流 → True
        - 只有视频流、无任何音轨 → False
        - 探测失败 / 无法判定 → True（保守放过，避免误触发重下或丢弃正常视频）
        """
        ffmpeg = self.ffmpeg_exe or "ffmpeg"
        try:
            res = subprocess.run(
                [ffmpeg, "-i", path],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:
            return True
        output = (res.stderr or "") + (res.stdout or "")
        if "Audio:" in output:
            return True
        if "Video:" in output:
            # 探测成功、确有视频流，但没有音轨
            return False
        return True

    def _sp_probe_media_file(self, path: str) -> dict:
        """用 ffmpeg 探测本地媒体文件的时长与分辨率。

        部分平台（Instagram 等）的 yt-dlp 元数据缺少 duration / width / height，
        直链下载通道也不会带回这两个字段，这里对实际下载的文件做一次兜底探测。
        """
        ffmpeg = self.ffmpeg_exe or "ffmpeg"
        try:
            res = subprocess.run(
                [ffmpeg, "-i", path],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as e:
            logger.warning(f"[social_parser] ffmpeg 探测媒体信息失败: {e}")
            return {}
        output = (res.stderr or "") + (res.stdout or "")
        duration = 0.0
        d_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", output)
        if d_match:
            duration = (
                int(d_match.group(1)) * 3600
                + int(d_match.group(2)) * 60
                + float(d_match.group(3))
            )
        width = None
        height = None
        v_match = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", output)
        if v_match:
            width = int(v_match.group(1))
            height = int(v_match.group(2))
        return {"duration": int(round(duration)), "width": width, "height": height}

    def _sp_format_duration(self, seconds: float) -> str:
        if not seconds:
            return "00:00"
        total_seconds = int(round(seconds))
        h, remainder = divmod(total_seconds, 3600)
        m, s = divmod(remainder, 60)
        if h > 0:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"
