"""小红书原生客户端 - 基于 Spider_XHS 本地 JS 签名引擎。

通过本地 JS 生成 x-s / x-t / x-s-common 等请求头并直连 edith.xiaohongshu.com，
用于搜索笔记列表和获取笔记正文详情，并提供网页 SSR 降级提取能力。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

import httpx

from service import config
from service.xhs_sign.sign_util import generate_request_params, generate_x_b3_traceid

logger = logging.getLogger(__name__)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36 Edg/121.0.0.0"
)
_AUTH_ERROR_CODES = {300011, -100, "300011", "-100"}


class XHSCookieExpiredError(Exception):
    """小红书 Cookie 缺失、过期或触发账号风控时抛出的异常。"""


class XHSFetchError(Exception):
    """小红书网络、协议或业务抓取异常（区别于 Cookie 失效/风控）。"""


def normalize_xhs_cookie(cookie: str) -> str:
    """规范化小红书 Cookie，兼容请求头字符串与浏览器导出的 JSON Cookie 格式。

    Args:
        cookie: 原始 Cookie 字符串，支持 `a=1; b=2`、单条 JSON 对象或 JSON 数组。

    Returns:
        可直接用于请求签名与 Cookie 传递的标准字符串。
    """
    normalized = cookie.strip()
    if not normalized:
        return normalized

    # 去除配置文件中可能包裹在外层的单双引号
    if len(normalized) >= 2 and normalized[0] == normalized[-1] and normalized[0] in {"'", '"'}:
        normalized = normalized[1:-1].strip()

    cookie_items = None
    if normalized.startswith("[") and normalized.endswith("]"):
        try:
            cookie_items = json.loads(normalized)
        except json.JSONDecodeError:
            cookie_items = None
    elif normalized.startswith("{") and '"name"' in normalized and '"value"' in normalized:
        try:
            cookie_items = json.loads(f"[{normalized}]")
        except json.JSONDecodeError:
            cookie_items = None

    if isinstance(cookie_items, list):
        pairs = []
        for item in cookie_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            value = str(item.get("value", "")).strip()
            if name:
                pairs.append(f"{name}={value}")
        if pairs:
            logger.debug("Converted JSON format XHS cookie into header string")
            return "; ".join(pairs)

    return normalized


def _is_cookie_error(code: Any, msg: str) -> bool:
    """判断小红书接口错误码或提示是否属于 Cookie 失效/风控拦截。"""
    return code in _AUTH_ERROR_CODES or "异常" in msg or "登录" in msg


class XhsNativeClient:
    """基于本地 JS 签名的原生小红书 API 客户端。

    通过 `service.xhs_sign.sign_util` 生成完整请求签名直连 `edith.xiaohongshu.com`。
    """

    BASE_URL = "https://edith.xiaohongshu.com"

    def __init__(self, cookies_str: str, *, timeout: float | None = None):
        """初始化客户端。

        Args:
            cookies_str: 已规范化的 Cookie 字符串。
            timeout: 单次 HTTP 请求超时时间（秒），默认读取配置 `XHS_TIMEOUT_SECONDS`。
        """
        self.cookies_str = cookies_str
        self.timeout = float(timeout if timeout is not None else config.XHS_TIMEOUT_SECONDS)
        # 禁用环境变量代理，与原实现保持一致，避免本地无效代理干扰直连
        self._client = httpx.Client(trust_env=False, timeout=self.timeout)

    def close(self) -> None:
        """关闭底层 HTTP 连接池。"""
        self._client.close()

    def __enter__(self) -> "XhsNativeClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _post_signed_json(self, api: str, data: dict[str, Any]) -> dict[str, Any]:
        """对请求体签名后发送 POST 请求并解析 JSON 响应。

        Args:
            api: 小红书接口路径（如 `/api/sns/web/v1/search/notes`）。
            data: 请求体字典。

        Returns:
            解析后的响应 JSON 字典。

        Raises:
            XHSFetchError: 当超时、网络错误、HTTP 状态异常或返回非法 JSON 时抛出。
        """
        headers, cookies, serialized_data = generate_request_params(
            self.cookies_str, api, data, "POST"
        )
        body = serialized_data.encode("utf-8") if isinstance(serialized_data, str) else serialized_data

        try:
            response = self._client.post(
                self.BASE_URL + api,
                headers=headers,
                content=body,
                cookies=cookies,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise XHSFetchError(f"访问小红书接口超时 ({api}): {exc}") from exc
        except httpx.HTTPError as exc:
            raise XHSFetchError(f"访问小红书网络失败 ({api}): {exc}") from exc

        if response.status_code >= 400:
            # 同一种 Cookie 风控也可能随非 2xx 返回。先识别明确的业务错误，补图队列才会暂停。
            try:
                error_body = response.json()
            except ValueError:
                error_body = None
            if isinstance(error_body, dict):
                code, message = error_body.get("code"), str(error_body.get("msg", ""))
                if _is_cookie_error(code if isinstance(code, (str, int)) else None, message):
                    raise XHSCookieExpiredError(f"小红书 Cookie 失效或触发风控（HTTP {response.status_code}）")
            raise XHSFetchError(f"小红书接口返回 HTTP {response.status_code} ({api})")

        try:
            res_json = response.json()
        except ValueError as exc:
            raise XHSFetchError(f"小红书接口返回非 JSON 响应 ({api})") from exc

        if not isinstance(res_json, dict):
            raise XHSFetchError(f"小红书接口返回结构异常 ({api})")
        return res_json

    def search_notes(
        self,
        keyword: str,
        page: int = 1,
        sort_type: int = 0,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """按关键词搜索笔记列表（`/api/sns/web/v1/search/notes`）。

        Args:
            keyword: 搜索关键词。
            page: 页码，从 1 开始。
            sort_type: 排序方式（0综合、1最新、2最多点赞、3最多评论、4最多收藏）。
            page_size: 每页条数。

        Returns:
            小红书搜索接口原始响应 JSON。

        Raises:
            XHSCookieExpiredError: 当 Cookie 失效或触发风控拦截时抛出。
            XHSFetchError: 当网络请求或业务返回失败时抛出。
        """
        sort_map = {
            0: "general",
            1: "time_descending",
            2: "popularity_descending",
            3: "comment_descending",
            4: "collect_descending",
        }
        sort = sort_map.get(sort_type, "general")

        api = "/api/sns/web/v1/search/notes"
        data = {
            "keyword": keyword,
            "page": page,
            "page_size": page_size,
            "search_id": generate_x_b3_traceid(21),
            "sort": "general",
            "note_type": 0,
            "ext_flags": [],
            "filters": [
                {"tags": [sort], "type": "sort_type"},
                {"tags": ["不限"], "type": "filter_note_type"},
                {"tags": ["不限"], "type": "filter_note_time"},
                {"tags": ["不限"], "type": "filter_note_range"},
                {"tags": ["不限"], "type": "filter_pos_distance"},
            ],
            "geo": "",
            "image_formats": ["jpg", "webp", "avif"],
        }

        res_json = self._post_signed_json(api, data)
        if not res_json.get("success"):
            code = res_json.get("code", "")
            msg = str(res_json.get("msg", ""))
            if _is_cookie_error(code, msg):
                raise XHSCookieExpiredError(
                    f"小红书 Cookie 失效或已被风控拦截 (code={code}): {msg}。请更新 XHS_COOKIE 后重试。"
                )
            raise XHSFetchError(f"小红书搜索失败 (code={code}): {msg}")

        return res_json

    def get_note_detail(
        self,
        note_id: str,
        xsec_token: str = "",
        xsec_source: str = "pc_search",
    ) -> dict[str, Any]:
        """获取单篇笔记详情（`/api/sns/web/v1/feed`）。

        Args:
            note_id: 笔记 ID。
            xsec_token: 搜索结果中携带的安全令牌。
            xsec_source: 来源标识，默认 `pc_search`。

        Returns:
            小红书笔记详情接口响应 JSON。

        Raises:
            XHSCookieExpiredError: 当 Cookie 失效或触发风控拦截时抛出。
            XHSFetchError: 当网络或协议请求失败时抛出。
        """
        api = "/api/sns/web/v1/feed"
        data = {
            "source_note_id": note_id,
            "image_formats": ["jpg", "webp", "avif"],
            "extra": {"need_body_topic": "1"},
            "xsec_source": xsec_source,
            "xsec_token": xsec_token,
        }

        res_json = self._post_signed_json(api, data)
        if not res_json.get("success"):
            code = res_json.get("code", "")
            msg = str(res_json.get("msg", ""))
            if _is_cookie_error(code, msg):
                raise XHSCookieExpiredError(
                    f"小红书 Cookie 失效或已被风控拦截 (code={code}): {msg}"
                )

        return res_json


def get_xhs_client(cookie: str | None = None, *, timeout: float | None = None) -> XhsNativeClient:
    """初始化并返回原生小红书客户端。

    Args:
        cookie: 可选显式传入的 Cookie；省略时从环境变量或 `.env` 读取 `XHS_COOKIE`。
        timeout: 可选超时时间（秒）。

    Returns:
        已配置的 `XhsNativeClient` 实例。

    Raises:
        XHSCookieExpiredError: 当 `XHS_COOKIE` 未配置或为空时抛出。
    """
    raw_cookie = cookie if cookie is not None else config.get_xhs_cookie()
    cookie_str = normalize_xhs_cookie(raw_cookie or "")
    if not cookie_str:
        raise XHSCookieExpiredError("小红书 Cookie 未配置，请在环境变量或 .env 中设置 XHS_COOKIE。")
    return XhsNativeClient(cookie_str, timeout=timeout)


def get_note_detail_ssr(
    note_id: str,
    xsec_token: str = "",
    *,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """通过网页 SSR 状态提取笔记详情，作为原生 feed API 的降级备选。

    Args:
        note_id: 笔记 ID。
        xsec_token: 可选安全令牌，附加到查询参数以提高命中率。
        timeout: 请求超时时间（秒）。

    Returns:
        解析出的笔记字典；获取或解析失败时返回空字典。
    """
    url = f"https://www.xiaohongshu.com/explore/{note_id}"
    if xsec_token:
        url = f"{url}?{urlencode({'xsec_token': xsec_token, 'xsec_source': 'pc_search'})}"
    headers = {"User-Agent": _DEFAULT_USER_AGENT}
    try:
        resp = httpx.get(url, headers=headers, timeout=timeout, trust_env=False)
        match = re.search(r"window\.__INITIAL_STATE__=({.*?})</script>", resp.text)
        if match:
            state_json = json.loads(match.group(1).replace("undefined", "null"))
            note_map = state_json.get("note", {}).get("noteDetailMap", {})
            note_detail = note_map.get(note_id, {}).get("note", {})
            return note_detail if isinstance(note_detail, dict) else {}
    except Exception as exc:
        logger.warning("SSR note detail fallback failed for %s: %s", note_id, exc)
    return {}
