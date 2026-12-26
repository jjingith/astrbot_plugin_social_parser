# region 导入
import asyncio
import shutil
import time
import uuid
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File, Image

from ..common import get_jmcomic_cache_path, strip_links
from .extractor import (
    JmcomicPhotoDownload,
    JmcomicResult,
    build_jm_encrypted_pdf,
    build_jm_encrypted_zip,
    build_jm_pdf,
    build_jm_zip,
    extract_jm_links,
    extract_jm_plates,
    jm_plate_to_url,
    sanitize_filename,
)

# endregion

# region 常量
JM_PARSE_TIMEOUT_SEC = 60.0
JM_SEND_MODES = ("PDF", "ZIP", "图片", "文件")
# endregion


# region 禁漫天堂事件处理混入
class JmcomicMixin:
    # region 摘要与打包
    @staticmethod
    def _build_jmcomic_summary(
        result: JmcomicResult,
        *,
        downloads: list[JmcomicPhotoDownload],
        image_count: int,
        display_link: str | None = None,
        plate: str | None = None,
        password: str | None = None,
    ) -> str:
        """构建禁漫天堂解析结果摘要文本。"""
        title = result.title or "未知标题"
        author = result.author or "未知作者"
        lines = ["📚 禁漫天堂", f"作者：{author}", f"标题：{title}"]
        if plate:
            lines.append(f"车牌：{plate}")
        if password:
            lines.append(f"密码：{password}")

        total_chapters = len(result.chapters)
        if total_chapters > 1:
            lines.append(
                f"章节：共 {total_chapters} 章，已解析 {len(downloads)} 章"
            )
        elif downloads and downloads[0].title and downloads[0].title != title:
            lines.append(f"章节：{downloads[0].title}")

        total_pages = sum(d.page_count for d in downloads)
        failed_pages = sum(len(d.failed_indexes) for d in downloads)
        page_text = f"页数：{image_count} 页"
        details: list[str] = []
        if failed_pages:
            details.append(f"失败 {failed_pages} 页")
        if total_pages and image_count < total_pages - failed_pages:
            details.append(f"共 {total_pages} 页，已按上限截断")
        if details:
            page_text += f"（{'，'.join(details)}）"
        lines.append(page_text)

        if result.tags:
            lines.append("标签：" + " / ".join(result.tags[:12]))
        return strip_links("\n".join(lines))

    @staticmethod
    def _resolve_jm_password(
        plate: str | None, result: JmcomicResult, configured: str = ""
    ) -> str:
        """确定 PDF 打开密码：配置优先，其次车牌，最后按本子编号生成 JM<id>；返回空串表示不加密。"""
        raw = str(configured or "").strip()
        if raw.lower() in ("off", "none", "关闭", "不加密", "禁用"):
            return ""
        if raw:
            return raw
        if plate:
            plate = plate.strip().upper()
            return plate if plate.startswith("JM") else f"JM{plate}"
        for candidate in (
            getattr(result, "album_id", ""),
            getattr(result, "photo_id", ""),
        ):
            digits = str(candidate or "").strip()
            if digits.isdigit() and int(digits) > 0:
                return f"JM{digits}"
        return ""

    @staticmethod
    def _build_jmcomic_bundle(
        send_mode: str,
        image_paths: list[Path],
        base_dir: Path,
        result: JmcomicResult,
        downloads: list[JmcomicPhotoDownload],
        password: str = "",
    ) -> Path:
        """把已下载的图片合并为 PDF 或 ZIP；PDF 模式按需直接给 PDF 加密（不再套 ZIP）。"""
        safe_title = sanitize_filename(result.title, max_length=40, fallback="jmcomic")
        id_part = result.photo_id or result.album_id or "unknown"
        if len(downloads) > 1 and downloads[0].photo_id != downloads[-1].photo_id:
            id_part = f"{downloads[0].photo_id}-{downloads[-1].photo_id}"
        if send_mode == "PDF":
            pdf_path = base_dir / f"{safe_title}_{id_part}.pdf"
            if not password:
                return build_jm_pdf(image_paths, pdf_path)
            plain_pdf = base_dir / f"{safe_title}_{id_part}.plain.pdf"
            try:
                build_jm_pdf(image_paths, plain_pdf)
                return build_jm_encrypted_pdf(plain_pdf, pdf_path, password)
            finally:
                plain_pdf.unlink(missing_ok=True)
        return build_jm_zip(image_paths, base_dir / f"{safe_title}_{id_part}.zip")

    @staticmethod
    def _cleanup_jm_files(path: Path) -> None:
        try:
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        except Exception as exc:
            logger.debug("🧹 禁漫天堂缓存清理失败: %s", exc)

    # endregion

    # region 解析与发送流程
    async def _process_jmcomic(
        self,
        event: AstrMessageEvent,
        target_link: str,
        *,
        plate: str | None = None,
    ):
        if not getattr(self, "jm_enabled", False):
            return
        request_id = uuid.uuid4().hex[:8]

        await self._send_reaction_emoji(event, "")

        target_link = (target_link or "").strip()
        if not target_link:
            logger.warning("⚠️ 禁漫天堂链接为空")
            return
        logger.info("📚 禁漫天堂解析: %s", target_link)

        # region 解析元数据
        parse_start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self.jm_extractor.parse, target_link),
                timeout=JM_PARSE_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            logger.info("♻️ 禁漫天堂解析任务已中断")
            return
        except asyncio.TimeoutError:
            logger.error(
                "❌ 禁漫天堂解析超时(%.0fs): %s", JM_PARSE_TIMEOUT_SEC, target_link
            )
            return
        except Exception as exc:
            logger.error(
                "❌ 禁漫天堂解析失败: %s (%s)", str(exc)[:300], target_link
            )
            return

        if result is None:
            return
        logger.info(
            "📚 禁漫天堂解析完成: 标题=%s, 作者=%s, 章节=%d, 接口=%s, 耗时=%.2fs",
            (result.title or "")[:40],
            (result.author or "")[:30],
            len(result.chapters),
            result.client_impl,
            time.perf_counter() - parse_start,
        )
        # endregion

        max_media = max(1, int(getattr(self, "jm_max_media", 60)))
        max_chapters = max(1, int(getattr(self, "jm_max_chapters", 1)))
        send_mode = str(getattr(self, "jm_send_mode", "PDF") or "PDF")
        if send_mode not in JM_SEND_MODES:
            send_mode = "PDF"
        keep_files = bool(getattr(self, "jm_keep_files", False))
        # PDF 模式直接给 PDF 设置打开密码，密码默认为车牌（如 JM1498616）
        password = self._resolve_jm_password(
            plate, result, getattr(self, "jm_pdf_password", "")
        )

        base_dir = (
            get_jmcomic_cache_path()
            / f"{request_id}_{result.album_id or result.photo_id or 'jm'}"
        )
        downloads: list[JmcomicPhotoDownload] = []
        all_paths: list[Path] = []
        remaining = max_media
        selected_chapters = result.chapters[:max_chapters]

        # region 下载图片
        download_start = time.perf_counter()
        for chapter in selected_chapters:
            if remaining <= 0:
                break
            chapter_dir = base_dir / f"{chapter.index:02d}_{chapter.photo_id}"
            try:
                dl = await asyncio.to_thread(
                    self.jm_extractor.download_photo,
                    chapter.photo_id,
                    index=chapter.index,
                    title=chapter.title,
                    output_dir=chapter_dir,
                    limit=remaining,
                    preferred_impl=result.client_impl or None,
                )
            except asyncio.CancelledError:
                logger.info("♻️ 禁漫天堂下载任务已中断")
                return
            except Exception as exc:
                logger.error(
                    "❌ 禁漫天堂章节下载失败 photo_id=%s: %s",
                    chapter.photo_id,
                    str(exc)[:300],
                )
                continue

            downloads.append(dl)
            if dl.paths:
                all_paths.extend(dl.paths)
                remaining = max(0, max_media - len(all_paths))
            logger.info(
                "📚 禁漫天堂章节完成: photo_id=%s, 成功=%d/%d, 失败=%d, 接口=%s",
                dl.photo_id,
                len(dl.paths),
                dl.page_count,
                len(dl.failed_indexes),
                dl.client_impl,
            )

        logger.info(
            "📚 禁漫天堂下载完成: 图片=%d, 章节=%d/%d, 耗时=%.2fs",
            len(all_paths),
            len(downloads),
            len(result.chapters),
            time.perf_counter() - download_start,
        )
        if not all_paths:
            logger.warning("⚠️ 禁漫天堂未下载到任何图片: %s", target_link)
            if not keep_files:
                self._cleanup_jm_files(base_dir)
            return
        # endregion

        # region 发送结果
        summary_text = self._build_jmcomic_summary(
            result,
            downloads=downloads,
            image_count=len(all_paths),
            display_link=target_link,
            plate=plate,
            password=password if send_mode == "PDF" else None,
        )
        send_start = time.perf_counter()

        if send_mode in ("PDF", "ZIP"):
            try:
                bundle_path = await asyncio.to_thread(
                    self._build_jmcomic_bundle,
                    send_mode,
                    all_paths,
                    base_dir,
                    result,
                    downloads,
                    password if send_mode == "PDF" else "",
                )
            except asyncio.CancelledError:
                logger.info("♻️ 禁漫天堂打包任务已中断")
                return
            except Exception as exc:
                logger.error(
                    "❌ 禁漫天堂打包 %s 失败: %s", send_mode, str(exc)[:300]
                )
                if not keep_files:
                    self._cleanup_jm_files(base_dir)
                return
            yield event.plain_result(summary_text)
            await asyncio.sleep(0.5)
            yield event.chain_result(
                [File(name=bundle_path.name, file=str(bundle_path))]
            )
            if send_mode == "PDF" and password:
                logger.info(
                    "🔒 禁漫天堂 PDF 已加密: %s (密码=%s)",
                    bundle_path.name,
                    password,
                )
            logger.info(
                "📚 禁漫天堂发送完成: 模式=%s, 文件=%s (%.2fMB)",
                send_mode,
                bundle_path.name,
                bundle_path.stat().st_size / 1024 / 1024,
            )
        elif send_mode == "文件":
            yield event.plain_result(summary_text)
            for path in all_paths:
                await asyncio.sleep(0.5)
                yield event.chain_result([File(name=path.name, file=str(path))])
        else:
            yield event.plain_result(summary_text)
            for path in all_paths:
                await asyncio.sleep(0.8)
                yield event.chain_result(
                    [Image.fromFileSystem(str(path.resolve()))]
                )
        # endregion

        if not keep_files:
            self._cleanup_jm_files(base_dir)
        logger.info(
            "📚 禁漫天堂处理完成: 发送模式=%s, 图片=%d, 发送耗时=%.2fs",
            send_mode,
            len(all_paths),
            time.perf_counter() - send_start,
        )

    # endregion

    # region 事件处理器
    # 事件过滤器由 main.py 注册，确保绑定插件实例。
    async def handle_jmcomic(self, event: AstrMessageEvent):
        if not getattr(self, "jm_enabled", False):
            return
        if self._is_self_message(event):
            return
        if await self._is_bot_muted(event):
            return
        event.should_call_llm(True)

        target_link: str | None = None
        plate: str | None = None
        links = extract_jm_links(event.message_str)
        if links:
            target_link = links[0]
            logger.info("📚 禁漫天堂匹配链接: %s", links[0])
        else:
            plates = extract_jm_plates(event.message_str)
            if plates:
                plate = f"JM{plates[0]}"
                target_link = jm_plate_to_url(plates[0])
                logger.info(
                    "📚 禁漫天堂匹配车牌: %s -> %s", plate, target_link
                )
        if not target_link:
            return
        try:
            async for result in self._process_jmcomic(
                event, target_link, plate=plate
            ):
                yield result
        except asyncio.CancelledError:
            logger.info("♻️ 禁漫天堂解析任务已中断")
            return

    # endregion


# endregion