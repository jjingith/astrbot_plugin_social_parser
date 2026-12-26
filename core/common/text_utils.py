"""文案链接清洗工具：保证发送给用户的解析文案不含任何链接。"""

import re

# URL 允许的 ASCII 字符（排除空白与括号/引号等边界标点，天然不吞中文与全角标点）
_URL_CHAR_CLASS = r"[!#$%&*+\-./0-9:;=?@A-Z^_`a-z|~]"

# 带协议的完整 URL
_SCHEME_URL_RE = re.compile(
    r"(?i)\b(?:https?|ftp)://" + _URL_CHAR_CLASS + r"+"
)
# 正文里常见的裸链接（www. 或 域名+路径）；要求带路径以避免误伤异常信息中的 host、版本号、文件名
_BARE_URL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9@._-])"
    r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*"
    r"\.(?:com|cn|net|org|io|co|tv|me|cc|vip|xyz|top|app|link|info|club|online|site|dev|ai|so|ly|be|to|sh|gg|jp|kr|uk|de|ru|hk|tw|sg|us|edu|gov)"
    r"/" + _URL_CHAR_CLASS + r"*"
)
# 带 www. 但无路径的域名
_WWW_URL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9@._-])www\.[a-z0-9-]+(?:\.[a-z0-9-]+)+"
    r"(?:/" + _URL_CHAR_CLASS + r"*)?"
)
# 可能被 URL 正则吞入的 ASCII 尾部标点（中文标点不在 _URL_CHAR_CLASS 内，不会被吞）
_TRAILING_PUNCT = ".,;:!?)]}'\""


def _keep_trailing_punct(url: str) -> str:
    """删除 URL 本体，仅保留可能被误吞的尾部标点。"""
    end = len(url)
    while end > 0 and url[end - 1] in _TRAILING_PUNCT:
        end -= 1
    return url[end:]


def strip_links(text: str) -> str:
    """移除文本中的所有 URL 链接，并清理残留空白。"""
    if not text:
        return text
    result = _SCHEME_URL_RE.sub(lambda m: _keep_trailing_punct(m.group(0)), text)
    result = _BARE_URL_RE.sub(lambda m: _keep_trailing_punct(m.group(0)), result)
    result = _WWW_URL_RE.sub(lambda m: _keep_trailing_punct(m.group(0)), result)
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = "\n".join(line.rstrip() for line in result.splitlines())
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()
