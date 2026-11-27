"""移植旧服务的即时下载和字节落盘方案，供现用小红书客户端复用。"""

import base64
import json
import re
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

from service.utils.replay_hooks import xhs_interceptor


CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "photo_cache"
TTL_SECONDS = 24 * 3600
MAX_BYTES = 10 * 1024 * 1024
_HOSTS = ("xiaohongshu.com", "xhscdn.com")
_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"}
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Travel Planner)",
            "Referer": "https://www.xiaohongshu.com/", "Accept-Encoding": "identity"}


class ImageDownloadError(RuntimeError):
    """图片响应、网络或大小校验失败，保留状态码供调用方识别过期直链。"""

    def __init__(self, message, status_code=None):
        """保留可安全展示的失败说明和可选的上游 HTTP 状态码。"""
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class CachedImage:
    """已验明的图片字节和公开来源，元数据中不保存时效直链。"""

    content: bytes
    media_type: str
    title: str = ""
    note_url: str = ""


def validate_image_url(url):
    """只允许标准 HTTPS 端口的小红书 CDN 地址，拒绝凭据和非白名单主机。"""
    if not isinstance(url, str):
        raise ValueError("小红书图片地址格式错误")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or not any(host == suffix or host.endswith("." + suffix) for suffix in _HOSTS)):
        raise ValueError("小红书图片地址不在白名单")


def _valid_image(content, media_type):
    """按被允许的光栅格式检查文件标识，避免把 HTML 或 SVG 当图像输出。"""
    if not 0 < len(content) <= MAX_BYTES:
        return False
    if media_type == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if media_type == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/gif":
        return content.startswith((b"GIF87a", b"GIF89a"))
    if media_type == "image/webp":
        return content.startswith(b"RIFF") and content[8:12] == b"WEBP"
    return media_type == "image/avif" and content[4:12] == b"ftypavif"


def download_image(url, *, transport=None):
    """即时流式下载一张 CDN 图片，按字节计数、内容类型和总耗时限制响应。"""
    validate_image_url(url)
    deadline = time.monotonic() + 15
    try:
        # 旧代理自动跟随重定向会绕过首跳域名检查。这里直接拒绝跳转，且不传 Cookie。
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False, transport=transport) as client:
            with client.stream("GET", url, headers=_HEADERS) as response:
                if response.status_code != 200:
                    raise ImageDownloadError("小红书图片下载失败", response.status_code)
                media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if media_type not in _TYPES:
                    raise ImageDownloadError("小红书响应不是支持的图片格式")
                # 图片已压缩，拒绝再套 HTTP 压缩，以免解码在体积计数之前消耗过多内存。
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ImageDownloadError("不支持压缩传输的小红书图片")
                length = response.headers.get("content-length", "")
                if length.isdecimal() and (len(length) > 8 or int(length) > MAX_BYTES):
                    raise ImageDownloadError("小红书图片超过下载体积限制")
                buffer = bytearray()
                # 逐个传输块计时。聚合到固定块大小会让慢速响应长期绕过总时间检查。
                for chunk in response.iter_bytes():
                    if len(buffer) + len(chunk) > MAX_BYTES or time.monotonic() > deadline:
                        raise ImageDownloadError("小红书图片超过下载体积或时间限制")
                    buffer.extend(chunk)
    except httpx.HTTPError:
        # 异常对象可能带有时效签名，日志与 API 只保留通用错误。
        raise ImageDownloadError("小红书图片网络请求失败") from None
    content = bytes(buffer)
    if not _valid_image(content, media_type):
        raise ImageDownloadError("小红书图片内容无效")
    return content, media_type


def fetch_cover(keyword, cover):
    """按稳定的关键词和笔记地址录放下载结果，回放时不会访问已经过期的直链。"""
    hook = xhs_interceptor.get()

    def live():
        """即时取回图片并编码为录制文件支持的 JSON 值。"""
        content, media_type = download_image(cover["url"])
        return {"data": base64.b64encode(content).decode("ascii"), "media_type": media_type}

    if hook is None:
        content, media_type = download_image(cover["url"])
    else:
        record = hook.handle_xhs("image_download", [keyword, cover["note_url"]], live)
        content, media_type = base64.b64decode(record["data"], validate=True), record["media_type"]
        if not _valid_image(content, media_type):
            raise ImageDownloadError("回放图片内容无效")
    return CachedImage(content, media_type, cover["title"], cover["note_url"])


def cache_token(key):
    """把 POI 或搜索关键词的业务缓存键转换成文件与 API 共享的安全令牌。"""
    return sha256(key.encode("utf-8")).hexdigest()


def _paths(token):
    """解析令牌对应的两份缓存文件，拒绝任意路径。"""
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("图片缓存令牌无效")
    return CACHE_DIR / f"{token}.img", CACHE_DIR / f"{token}.meta"


def read_cached_image(token):
    """读取未过期且摘要和格式一致的缓存，文件缺失或换代中时交给上层兜底。"""
    img, meta = _paths(token)
    try:
        stat = img.stat()
        if stat.st_size > MAX_BYTES or time.time() - stat.st_mtime >= TTL_SECONDS or meta.stat().st_size > 8192:
            return None
        fields = json.loads(meta.read_text(encoding="utf-8"))
        with img.open("rb") as source:
            content = source.read(MAX_BYTES + 1)
        if sha256(content).hexdigest() != fields["digest"] or not _valid_image(content, fields["media_type"]):
            return None
        return CachedImage(content, fields["media_type"], fields["title"], fields["note_url"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def store_image(token, image):
    """先独立原子替换字节，再发布带内容摘要的元数据；失败向队列传播以便恢复。"""
    img, meta = _paths(token)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fields = {"digest": sha256(image.content).hexdigest(), "media_type": image.media_type,
              "title": image.title, "note_url": image.note_url}
    for path, body in ((img, image.content), (meta, json.dumps(fields, ensure_ascii=False).encode("utf-8"))):
        # 不共享固定临时文件名，避免多个进程互相覆盖尚未写完的内容。
        with NamedTemporaryFile(dir=CACHE_DIR, delete=False) as stream:
            temp = Path(stream.name)
        try:
            temp.write_bytes(body)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
