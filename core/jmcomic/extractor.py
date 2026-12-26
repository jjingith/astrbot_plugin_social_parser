# region 导入
import json
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path
from typing import Any

from astrbot.api import logger

from ..common import get_jmcomic_cache_path

# endregion

# region 常量与链接识别
JM_PLATFORM_NAME = "禁漫天堂"

# 主站域名：18comic.vip / jmcomic-zzz.org / comic18j-*.com 等
JM_HOST_PATTERN = (
    r"(?:[a-z0-9-]+\.)*(?:18comic|jmcomic|comic18j)[a-z0-9-]*\.[a-z]{2,10}"
)
JM_LINK_PATH_PATTERN = r"/(?:album|photo)/\d+(?:\.html)?"
JM_LINK_PATTERN = (
    rf"(?<![a-z0-9.-])(?:https?://)?{JM_HOST_PATTERN}(?::\d+)?"
    rf"{JM_LINK_PATH_PATTERN}(?:[/?#][^\s\"'<>，。；！？、）】》]*)?"
)
# 禁漫车牌：JM + 5~9 位数字（如 JM1498616），支持 JM1498616 / jm1498616 / JM 1498616
JM_PLATE_PATTERN = r"(?<![A-Za-z0-9])[Jj][Mm][ \t\u3000]?(\d{5,9})(?![A-Za-z0-9])"

# AstrBot filter.regex 使用 re.search，这里保留与小红书一致的 (?s).* 前缀
JM_MESSAGE_PATTERN = (
    r"(?is).*(?:" + JM_LINK_PATTERN + r"|" + JM_PLATE_PATTERN + r")"
)

_JM_LINK_RE = re.compile(JM_LINK_PATTERN, re.IGNORECASE)
_JM_PLATE_RE = re.compile(JM_PLATE_PATTERN)
_JM_KIND_ID_RE = re.compile(r"/(album|photo)/(\d+)", re.IGNORECASE)
_JM_HOST_RE = re.compile(JM_HOST_PATTERN, re.IGNORECASE)
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')

# 网页端候选域名（禁漫发布页当前列出的主站域名），按可用性排序；
# 全部不可用时会自动从发布页拉取最新域名后重试。api 端留空时交给 jmcomic 自动获取最新 API 域名。
DEFAULT_HTML_DOMAINS = (
    "jmcomic-zzz.org",
    "jmcomic-zzz.one",
    "18comic.vip",
    "comic18j-fufi.com",
    "comic18j-bubu.com",
    "comic18j-kiki.com",
)

# 禁漫发布页：域名失效时从这里拉取最新主站域名
JM_PUBLISH_URLS = (
    "https://jmcomicvv.site/",
    "https://jmcomicgo.org/",
)
DOMAIN_CACHE_FILENAME = "domains.json"
DOMAIN_CACHE_TTL_SEC = 24 * 3600
DOMAIN_REFRESH_COOLDOWN_SEC = 120

# 发布页中标记主站域名的区块 class（国际通用 / 东南亚路线 / 内地网域 / 分流）
_PUBLISH_SECTION_RE = re.compile(
    r'class="(?:international|southeast_asia|china|first_line|second_line)"[^>]*>(.*?)</div>',
    re.IGNORECASE | re.DOTALL,
)
_SPAN_TEXT_RE = re.compile(r"<span[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_DOMAIN_TEXT_RE = re.compile(
    r"(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,10})", re.IGNORECASE
)
# 发布页里出现但不属于漫画主站的域名（发布页自身、APP 下载、社群等）
_EXCLUDED_PUBLISH_HOSTS = ("jmcomicvv.site", "jmcomicgo.org", "jm-uu.cc")
# endregion


# region 异常与数据结构
class JmcomicParseError(Exception):
    """禁漫天堂解析/下载失败。"""


@dataclass(slots=True)
class JmcomicChapter:
    """本子中的单个章节（photo）。"""

    photo_id: str
    title: str = ""
    index: int = 1


@dataclass(slots=True)
class JmcomicResult:
    """禁漫天堂链接解析结果（本子或章节元数据）。"""

    source_url: str
    kind: str  # "album" | "photo"
    album_id: str
    photo_id: str | None
    title: str
    author: str
    tags: list[str] = field(default_factory=list)
    chapters: list[JmcomicChapter] = field(default_factory=list)
    client_impl: str = ""


@dataclass(slots=True)
class JmcomicPhotoDownload:
    """单个章节的下载结果。"""

    photo_id: str
    title: str
    index: int
    page_count: int
    paths: list[Path] = field(default_factory=list)
    failed_indexes: list[int] = field(default_factory=list)
    client_impl: str = ""


# endregion


# region 链接/车牌提取与工具函数
def extract_jm_links(text: str) -> list[str]:
    """从文本中提取所有禁漫天堂链接（album / photo）。"""
    links: list[str] = []
    if not text:
        return links
    for match in _JM_LINK_RE.finditer(text):
        url = match.group(0).strip().rstrip(".,;:!?)]}>")
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url.lstrip("/")
        if url not in links:
            links.append(url)
    return links


def extract_jm_plates(text: str) -> list[str]:
    """从文本中提取禁漫车牌（JM + 数字，如 JM1498616），返回纯数字 id 列表。"""
    plates: list[str] = []
    if not text:
        return plates
    for match in _JM_PLATE_RE.finditer(text):
        plate_id = match.group(1)
        if plate_id not in plates:
            plates.append(plate_id)
    return plates


def jm_plate_to_url(plate_id: str) -> str:
    """把禁漫车牌（纯数字 id）转换为标准 album 链接。"""
    return f"https://18comic.vip/album/{plate_id}/"


def parse_jm_link(url: str) -> tuple[str, str]:
    """解析禁漫天堂链接，返回 (kind, id)，kind 为 album 或 photo。"""
    text = (url or "").strip()
    if not _JM_HOST_RE.search(text):
        raise JmcomicParseError(f"不是禁漫天堂链接: {url}")
    match = _JM_KIND_ID_RE.search(text)
    if not match:
        raise JmcomicParseError(f"禁漫天堂链接缺少 album/photo 编号: {url}")
    return match.group(1).lower(), match.group(2)


def _is_excluded_publish_host(host: str) -> bool:
    return any(
        host == excluded or host.endswith("." + excluded)
        for excluded in _EXCLUDED_PUBLISH_HOSTS
    )


def _host_from_publish_text(text: str) -> str | None:
    cleaned = unescape(_TAG_RE.sub(" ", text or "")).strip()
    match = _DOMAIN_TEXT_RE.search(cleaned)
    if not match:
        return None
    host = match.group(1).lower().strip(".")
    if not _JM_HOST_RE.fullmatch(host):
        return None
    if _is_excluded_publish_host(host):
        return None
    return host


def parse_publish_domains(html: str) -> list[str]:
    """从禁漫发布页 HTML 中解析当前主站域名列表（按页面顺序去重）。"""
    domains: list[str] = []
    if not html:
        return domains
    for section in _PUBLISH_SECTION_RE.finditer(html):
        for span in _SPAN_TEXT_RE.findall(section.group(1)):
            host = _host_from_publish_text(span)
            if host and host not in domains:
                domains.append(host)
    if not domains:
        # 发布页结构变化时的兜底：扫描整页文本里的禁漫系域名
        plain = unescape(_TAG_RE.sub(" ", html))
        for match in _DOMAIN_TEXT_RE.finditer(plain):
            host = match.group(1).lower().strip(".")
            if not _JM_HOST_RE.fullmatch(host):
                continue
            if _is_excluded_publish_host(host):
                continue
            if host not in domains:
                domains.append(host)
    return domains


def _parse_cookie_text(cookies: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for part in (cookies or "").replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            result[key] = value.strip()
    return result


def sanitize_filename(
    name: str, *, max_length: int = 60, fallback: str = "jmcomic"
) -> str:
    """清理标题中的非法文件名字符，用于缓存目录与压缩包/PDF 文件名。"""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", (name or "").strip()).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .")
    return cleaned or fallback


def build_jm_zip(image_paths: list[Path], output_path: Path) -> Path:
    """把已下载的漫画页按顺序打包为 zip。"""
    if not image_paths:
        raise JmcomicParseError("没有可打包的图片")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(
            output_path, "w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            for seq, path in enumerate(image_paths, start=1):
                arcname = f"{seq:03d}{path.suffix.lower() or '.jpg'}"
                zf.write(path, arcname=arcname)
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        raise JmcomicParseError(f"打包 ZIP 失败: {exc}") from exc
    return output_path


def build_jm_encrypted_zip(
    file_paths: list[Path], output_path: Path, password: str
) -> Path:
    """把文件（如 PDF）打包为带密码的 AES-256 加密 ZIP。"""
    if not file_paths:
        raise JmcomicParseError("没有可打包的文件")
    pwd = str(password or "")
    if not pwd:
        raise JmcomicParseError("加密压缩包密码不能为空")
    try:
        import pyzipper
    except ImportError as exc:
        raise JmcomicParseError(
            "未安装 pyzipper 依赖，请在 AstrBot 使用的 Python 环境中执行: pip install pyzipper"
        ) from exc
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with pyzipper.AESZipFile(
            output_path,
            "w",
            compression=pyzipper.ZIP_DEFLATED,
            encryption=pyzipper.WZ_AES,
        ) as zf:
            zf.setpassword(pwd.encode("utf-8"))
            zf.setencryption(pyzipper.WZ_AES, nbits=256)
            for path in file_paths:
                zf.write(path, arcname=path.name)
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        raise JmcomicParseError(f"生成加密压缩包失败: {exc}") from exc
    return output_path


def build_jm_pdf(image_paths: list[Path], output_path: Path) -> Path:
    """把已下载的漫画页按顺序合并为 PDF。"""
    from PIL import Image as PILImage

    if not image_paths:
        raise JmcomicParseError("没有可合成 PDF 的图片")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    images: list[Any] = []
    try:
        for path in image_paths:
            img = PILImage.open(path)
            if img.mode not in ("RGB", "L"):
                # 带透明通道 / 调色板的图片转 RGB，避免 PDF 出现黑底或颜色异常
                if img.mode == "P":
                    img = img.convert("RGBA")
                if img.mode in ("RGBA", "LA"):
                    background = PILImage.new("RGB", img.size, (255, 255, 255))
                    background.paste(img, mask=img.split()[-1])
                    img = background
                else:
                    img = img.convert("RGB")
            images.append(img)
        first, rest = images[0], images[1:]
        if rest:
            first.save(
                output_path,
                "PDF",
                save_all=True,
                append_images=rest,
                resolution=144.0,
            )
        else:
            first.save(output_path, "PDF", resolution=144.0)
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        raise JmcomicParseError(f"合成 PDF 失败: {exc}") from exc
    finally:
        for img in images:
            try:
                img.close()
            except Exception:
                pass
    return output_path


def build_jm_encrypted_pdf(
    pdf_path: Path, output_path: Path, password: str
) -> Path:
    """为 PDF 设置打开密码（AES-256），无需再外套加密 ZIP。"""
    pwd = str(password or "")
    if not pwd:
        raise JmcomicParseError("PDF 密码不能为空")
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise JmcomicParseError(
            "未安装 pypdf 依赖，请在 AstrBot 使用的 Python 环境中执行: pip install pypdf"
        ) from exc
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        reader = PdfReader(str(pdf_path))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        try:
            writer.encrypt(
                user_password=pwd,
                owner_password=pwd,
                algorithm="AES-256",
            )
        except TypeError:
            # 旧版 pypdf 兼容
            writer.encrypt(pwd, pwd, algorithm="AES-256")
        with open(output_path, "wb") as f:
            writer.write(f)
    except Exception as exc:
        output_path.unlink(missing_ok=True)
        raise JmcomicParseError(f"加密 PDF 失败: {exc}") from exc
    return output_path


# endregion


# region 禁漫天堂解析器
class JmcomicExtractor:
    """基于 jmcomic 库的禁漫天堂解析/下载器（同步实现，需在线程中调用）。"""

    def __init__(self) -> None:
        self.proxy_url: str = ""
        self.client_type: str = "api"
        self.custom_domain: str = ""
        self.cookies: str = ""
        self.retry_times: int = 2
        self.concurrency: int = 3
        # 发布页动态域名
        self._publish_domains: list[str] = []
        self._publish_domains_source: str = ""
        self._publish_domains_fetched_at: float = 0.0
        self._last_domain_refresh_attempt: float = 0.0

    def configure(
        self,
        *,
        proxy_url: str = "",
        client_type: str = "api",
        domain: str = "",
        cookies: str = "",
        retry_times: int = 2,
        concurrency: int = 3,
    ) -> None:
        self.proxy_url = str(proxy_url or "").strip()
        self.client_type = (
            "html" if str(client_type or "").strip().lower() == "html" else "api"
        )
        self.custom_domain = str(domain or "").strip()
        self.cookies = str(cookies or "").strip()
        self.retry_times = max(0, int(retry_times))
        self.concurrency = max(1, min(8, int(concurrency)))
        self._load_domain_cache()

    # region 发布页域名刷新与缓存
    @staticmethod
    def _domain_cache_path() -> Path:
        return get_jmcomic_cache_path() / DOMAIN_CACHE_FILENAME

    def _load_domain_cache(self) -> None:
        try:
            path = self._domain_cache_path()
            if not path.exists():
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = float(data.get("fetched_at") or 0)
            domains = [
                str(d).strip().lower()
                for d in data.get("html") or []
                if str(d).strip()
            ]
            if domains and time.time() - fetched_at < DOMAIN_CACHE_TTL_SEC:
                self._publish_domains = domains
                self._publish_domains_fetched_at = fetched_at
                self._publish_domains_source = str(data.get("source") or "")
        except Exception as exc:
            logger.debug("禁漫天堂域名缓存读取失败: %s", exc)

    def _save_domain_cache(self) -> None:
        try:
            path = self._domain_cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "fetched_at": self._publish_domains_fetched_at,
                        "source": self._publish_domains_source,
                        "html": self._publish_domains,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("禁漫天堂域名缓存写入失败: %s", exc)

    def _fetch_publish_domains(self) -> list[str]:
        """请求禁漫发布页并解析当前主站域名列表。"""
        try:
            from curl_cffi import requests as curl_requests
        except ImportError:  # pragma: no cover - jmcomic 依赖自带 curl_cffi
            curl_requests = None
        proxies = (
            {"http": self.proxy_url, "https": self.proxy_url}
            if self.proxy_url
            else None
        )
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,zh-TW;q=0.8",
        }
        for url in JM_PUBLISH_URLS:
            try:
                if curl_requests is not None:
                    resp = curl_requests.get(
                        url,
                        proxies=proxies,
                        headers=headers,
                        impersonate="chrome",
                        timeout=15,
                        allow_redirects=True,
                    )
                else:
                    import requests

                    resp = requests.get(
                        url, proxies=proxies, headers=headers, timeout=15
                    )
                status = int(getattr(resp, "status_code", 0) or 0)
                if status != 200:
                    logger.warning(
                        "⚠️ 禁漫天堂发布页 %s 返回 HTTP %s", url, status
                    )
                    continue
                domains = parse_publish_domains(resp.text)
                if domains:
                    self._publish_domains_source = url
                    return domains
                logger.warning("⚠️ 禁漫天堂发布页 %s 未解析到主站域名", url)
            except Exception as exc:
                logger.warning(
                    "⚠️ 禁漫天堂发布页 %s 拉取失败: %s", url, str(exc)[:200]
                )
        return []

    def _refresh_domains_from_publish(self) -> bool:
        """从发布页拉取最新域名，成功返回 True；带冷却时间避免频繁请求发布页。"""
        now = time.time()
        if now - self._last_domain_refresh_attempt < DOMAIN_REFRESH_COOLDOWN_SEC:
            return False
        self._last_domain_refresh_attempt = now
        domains = self._fetch_publish_domains()
        if not domains:
            return False
        changed = domains != self._publish_domains
        self._publish_domains = domains
        self._publish_domains_fetched_at = now
        self._save_domain_cache()
        logger.info(
            "🔄 禁漫天堂已从发布页拉取最新域名: %s%s",
            ", ".join(domains),
            "" if changed else "（与缓存一致）",
        )
        return True

    # endregion

    # region 客户端构建
    def _client_order(self, preferred_impl: str | None = None) -> list[str]:
        primary = (
            "html" if (preferred_impl or self.client_type) == "html" else "api"
        )
        secondary = "html" if primary == "api" else "api"
        return [primary, secondary]

    def _custom_domains(self) -> list[str]:
        raw = self.custom_domain.replace("，", "\n").replace(",", "\n")
        domains: list[str] = []
        for line in raw.splitlines():
            domain = line.strip().lower()
            if not domain:
                continue
            domain = re.sub(r"^https?://", "", domain).strip("/")
            if domain and domain not in domains:
                domains.append(domain)
        return domains

    def _html_domains(self) -> list[str]:
        """网页端候选域名：发布页新域名优先，其次按内置优先级排列的已知域名。"""
        if not self._publish_domains:
            return list(DEFAULT_HTML_DOMAINS)
        fresh_new = [
            d for d in self._publish_domains if d not in DEFAULT_HTML_DOMAINS
        ]
        known = [d for d in DEFAULT_HTML_DOMAINS if d in self._publish_domains]
        rest = [d for d in DEFAULT_HTML_DOMAINS if d not in known]
        return fresh_new + known + rest

    def _domain_list(self, impl: str) -> list[str]:
        custom = self._custom_domains()
        if custom:
            return custom
        if impl == "api":
            # 留空时由 jmcomic 自动获取最新 API 域名
            return []
        return self._html_domains()

    def _build_option(self, impl: str):
        try:
            from jmcomic import JmOption
        except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底提示
            raise JmcomicParseError(
                "未安装 jmcomic 依赖，请在 AstrBot 使用的 Python 环境中执行: pip install jmcomic"
            ) from exc

        meta_data: dict[str, Any] = {
            "impersonate": "chrome",
            "headers": None,
            "timeout": 15,
        }
        if self.proxy_url:
            meta_data["proxies"] = {
                "http": self.proxy_url,
                "https": self.proxy_url,
            }
        cookie_dict = _parse_cookie_text(self.cookies)
        if cookie_dict:
            meta_data["cookies"] = cookie_dict

        option_dict = {
            "log": False,
            "client": {
                "impl": impl,
                "domain": self._domain_list(impl),
                "cache": None,
                # 单个域名最多重试 1 次即可：后面还有多个候选域名与另一种客户端兜底，
                # 避免域名失效时在死域名上反复重试拖慢「自动拉取最新域名」的触发。
                "retry_times": min(self.retry_times, 1),
                "postman": {"type": "curl_cffi", "meta_data": meta_data},
            },
            "download": {
                "cache": False,
                "image": {"decode": True, "suffix": None},
            },
        }
        try:
            return JmOption.construct(option_dict)
        except Exception as exc:
            raise JmcomicParseError(
                f"初始化禁漫天堂客户端失败({impl}): {exc}"
            ) from exc

    def _new_client(self, impl: str):
        return self._build_option(impl).new_jm_client()

    # endregion

    # region 元数据解析
    def parse(self, url: str) -> JmcomicResult:
        """解析禁漫天堂 album / photo 链接，返回标题、作者、标签与章节列表。"""
        kind, target_id = parse_jm_link(url)
        errors: list[str] = []
        result = self._parse_once(url, kind, target_id, errors)
        if result is not None:
            return result
        # 当前域名全部不可用：从发布页拉取最新域名后重试一次
        if self._refresh_domains_from_publish():
            result = self._parse_once(url, kind, target_id, errors)
            if result is not None:
                return result
        raise JmcomicParseError(
            "; ".join(errors) if errors else "禁漫天堂解析失败"
        )

    def _parse_once(
        self, url: str, kind: str, target_id: str, errors: list[str]
    ) -> JmcomicResult | None:
        for impl in self._client_order():
            try:
                client = self._new_client(impl)
                if kind == "album":
                    return self._parse_album(client, url, target_id, impl)
                return self._parse_photo(client, url, target_id, impl)
            except Exception as exc:
                errors.append(f"{impl}: {exc}")
                logger.warning(
                    "⚠️ 禁漫天堂解析失败[%s]: %s", impl, str(exc)[:300]
                )
        return None

    @staticmethod
    def _clean_tags(tags: Any) -> list[str]:
        cleaned: list[str] = []
        if isinstance(tags, str):
            tags = re.split(r"[,\s]+", tags)
        for tag in tags or []:
            text = str(tag).strip()
            if text and text not in cleaned:
                cleaned.append(text)
        return cleaned

    def _parse_album(
        self, client: Any, url: str, album_id: str, impl: str
    ) -> JmcomicResult:
        album = client.get_album_detail(album_id)
        title = str(
            getattr(album, "name", "") or getattr(album, "title", "") or ""
        ).strip()
        author = str(getattr(album, "author", "") or "").strip()
        tags = self._clean_tags(getattr(album, "tags", None))

        chapters: list[JmcomicChapter] = []
        for i, item in enumerate(album, start=1):
            photo_id = str(
                getattr(item, "photo_id", "") or getattr(item, "id", "") or ""
            ).strip()
            if not photo_id:
                continue
            try:
                chapter_index = int(getattr(item, "album_index", i) or i)
            except (TypeError, ValueError):
                chapter_index = i
            chapters.append(
                JmcomicChapter(
                    photo_id=photo_id,
                    title=str(getattr(item, "name", "") or "").strip(),
                    index=chapter_index,
                )
            )
        if not chapters:
            raise JmcomicParseError("本子没有可用章节")
        chapters.sort(key=lambda c: c.index)
        return JmcomicResult(
            source_url=url,
            kind="album",
            album_id=str(getattr(album, "album_id", album_id) or album_id),
            photo_id=None,
            title=title or f"禁漫天堂本子 {album_id}",
            author=author,
            tags=tags,
            chapters=chapters,
            client_impl=impl,
        )

    def _parse_photo(
        self, client: Any, url: str, photo_id: str, impl: str
    ) -> JmcomicResult:
        photo = client.get_photo_detail(photo_id, fetch_album=True)
        album = getattr(photo, "from_album", None)
        album_title = (
            str(getattr(album, "name", "") or "").strip()
            if album is not None
            else ""
        )
        photo_title = str(getattr(photo, "name", "") or "").strip()
        author = str(
            getattr(photo, "author", "")
            or (getattr(album, "author", "") if album is not None else "")
            or ""
        ).strip()
        tags = self._clean_tags(
            getattr(album, "tags", None)
            if album is not None
            else getattr(photo, "tags", None)
        )
        try:
            chapter_index = int(getattr(photo, "album_index", 1) or 1)
        except (TypeError, ValueError):
            chapter_index = 1
        chapter = JmcomicChapter(
            photo_id=str(photo.photo_id),
            title=photo_title,
            index=chapter_index,
        )
        return JmcomicResult(
            source_url=url,
            kind="photo",
            album_id=str(getattr(photo, "album_id", photo_id) or photo_id),
            photo_id=str(photo.photo_id),
            title=album_title or photo_title or f"禁漫天堂章节 {photo_id}",
            author=author,
            tags=tags,
            chapters=[chapter],
            client_impl=impl,
        )

    # endregion

    # region 章节下载
    def download_photo(
        self,
        photo_id: str,
        *,
        index: int = 1,
        title: str = "",
        output_dir: Path,
        limit: int | None = None,
        preferred_impl: str | None = None,
    ) -> JmcomicPhotoDownload:
        """下载单个章节的前 limit 页（乱序还原后的 JPG/GIF），返回成功路径列表。"""
        order = self._client_order(preferred_impl)
        errors: list[str] = []
        result = self._download_photo_once(
            photo_id,
            index=index,
            title=title,
            output_dir=output_dir,
            limit=limit,
            order=order,
            errors=errors,
        )
        if result is not None:
            return result
        # 当前域名全部不可用：从发布页拉取最新域名后重试一次
        if self._refresh_domains_from_publish():
            result = self._download_photo_once(
                photo_id,
                index=index,
                title=title,
                output_dir=output_dir,
                limit=limit,
                order=order,
                errors=errors,
            )
            if result is not None:
                return result
        raise JmcomicParseError("; ".join(errors) if errors else "章节下载失败")

    def _download_photo_once(
        self,
        photo_id: str,
        *,
        index: int,
        title: str,
        output_dir: Path,
        limit: int | None,
        order: list[str],
        errors: list[str],
    ) -> JmcomicPhotoDownload | None:
        for order_pos, impl in enumerate(order):
            try:
                client = self._new_client(impl)
                photo = client.get_photo_detail(
                    photo_id, fetch_album=False, fetch_scramble_id=True
                )
                page_count = len(photo)
                if page_count <= 0:
                    raise JmcomicParseError("章节页数为 0")
                total = (
                    page_count
                    if limit is None
                    else min(page_count, max(1, int(limit)))
                )
                output_dir.mkdir(parents=True, exist_ok=True)
                images = [photo[i] for i in range(total)]
                results: dict[int, Path] = {}
                failures: dict[int, str] = {}

                def _download_one(
                    pos: int, image: Any
                ) -> tuple[int, Path | None, str | None]:
                    is_gif = bool(getattr(image, "is_gif", False))
                    suffix = ".gif" if is_gif else ".jpg"
                    img_index = int(getattr(image, "index", pos + 1) or pos + 1)
                    path = output_dir / f"{photo_id}_{img_index:05d}{suffix}"
                    try:
                        client.download_by_image_detail(
                            image, str(path), decode_image=not is_gif
                        )
                        if not path.exists() or path.stat().st_size <= 0:
                            raise JmcomicParseError("下载得到的文件为空")
                        return pos, path, None
                    except Exception as exc:
                        return pos, None, str(exc) or exc.__class__.__name__

                if total <= 1 or self.concurrency <= 1:
                    for pos, image in enumerate(images):
                        _, path, err = _download_one(pos, image)
                        if path is not None:
                            results[pos] = path
                        else:
                            failures[pos] = err or "下载失败"
                else:
                    workers = min(self.concurrency, total)
                    with ThreadPoolExecutor(
                        max_workers=workers, thread_name_prefix="jm-dl"
                    ) as pool:
                        futures = [
                            pool.submit(_download_one, pos, image)
                            for pos, image in enumerate(images)
                        ]
                        for future in as_completed(futures):
                            pos, path, err = future.result()
                            if path is not None:
                                results[pos] = path
                            else:
                                failures[pos] = err or "下载失败"

                paths = [results[pos] for pos in sorted(results)]
                failed_indexes = sorted(pos + 1 for pos in failures)
                if failures:
                    sample = "; ".join(
                        f"第{pos + 1}页: {failures[pos]}"
                        for pos in sorted(failures)[:3]
                    )
                    logger.warning(
                        "⚠️ 禁漫章节 %s 下载失败 %d/%d 页: %s",
                        photo_id,
                        len(failures),
                        total,
                        sample[:300],
                    )

                # 当前客户端一张都没下成功时，换另一种客户端重试
                if not paths and order_pos < len(order) - 1:
                    errors.append(f"{impl}: 全部图片下载失败")
                    continue

                return JmcomicPhotoDownload(
                    photo_id=str(getattr(photo, "photo_id", photo_id) or photo_id),
                    title=(
                        str(getattr(photo, "name", "") or "").strip() or title
                    ),
                    index=index,
                    page_count=page_count,
                    paths=paths,
                    failed_indexes=failed_indexes,
                    client_impl=impl,
                )
            except Exception as exc:
                errors.append(f"{impl}: {exc}")
                logger.warning(
                    "⚠️ 禁漫天堂章节下载失败[%s] photo_id=%s: %s",
                    impl,
                    photo_id,
                    str(exc)[:300],
                )
        return None

    # endregion


# endregion