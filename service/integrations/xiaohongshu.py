"""小红书数据源适配层。

封装 `service.xhs_sign` 原生签名客户端，将小红书搜索与笔记详情接口转换为
Travel Planner 统一的结构化响应模型。
"""
from __future__ import annotations

import logging
import re
from contextlib import ExitStack
from typing import Any

from service.xhs_sign.xhs_service import (
    XHSCookieExpiredError,
    XHSFetchError,
    get_note_detail_ssr,
    get_xhs_client,
)
from service.xiaohongshu_models import TextResult, TextSearchResponse
from service.utils.replay_hooks import xhs_interceptor

logger = logging.getLogger(__name__)

_DEFAULT_TEXT_LIMIT = 5
_NOTE_URL_TEMPLATE = "https://www.xiaohongshu.com/explore/{note_id}"


def _note_text(value: Any) -> str:
    # 上游偶尔以空数组或对象表示缺失字段，不能把它们当成有效正文。
    return value.strip() if isinstance(value, str) else ""


def _extract_note_desc(detail_res: dict[str, Any]) -> tuple[str, str]:
    """从 `/api/sns/web/v1/feed` 响应中提取标题与正文文本。

    Args:
        detail_res: 笔记详情接口返回的原始字典。

    Returns:
        `(title, desc)` 二元组，缺失时返回空字符串。
    """
    data = detail_res.get("data") if isinstance(detail_res, dict) else None
    detail_items = data.get("items", []) if isinstance(data, dict) else []
    if not isinstance(detail_items, list) or not detail_items:
        return "", ""
    first_item = detail_items[0] if isinstance(detail_items[0], dict) else {}
    note_card = first_item.get("note_card", {})
    if not isinstance(note_card, dict):
        return "", ""
    title = _note_text(note_card.get("title")) or _note_text(note_card.get("display_title"))
    desc = _note_text(note_card.get("desc"))
    return title, desc


def iter_xhs_notes(
    keyword: str,
    *,
    limit: int = _DEFAULT_TEXT_LIMIT,
    page: int = 1,
    sort_type: int = 0,
    valid_only: bool = True,
):
    """逐条拉取一页内的笔记详情，调用方凑齐候选后可立即关闭迭代器。"""
    cleaned_keyword = keyword.strip()
    if not cleaned_keyword:
        raise ValueError("搜索关键词不能为空")
    if limit <= 0:
        raise ValueError("返回条数 limit 必须为正整数")

    logger.info("Searching Xiaohongshu notes: keyword=%s page=%d limit=%d", cleaned_keyword, page, limit)
    count = 0
    seen: set[str] = set()

    with ExitStack() as stack:
        client = None
        hook = xhs_interceptor.get()

        def call(method, parameters, invoke):
            # 在取 Cookie、构造客户端之前拦截请求，离线回放缺失时也不会访问真实接口。
            def live():
                nonlocal client
                if client is None:
                    client = stack.enter_context(get_xhs_client())
                return invoke(client)
            return hook.handle_xhs(method, parameters, live) if hook is not None else live()

        # 小红书 Web 搜索接口要求与官方网页一致使用默认 page_size=20，改为其他值可能返回空列表
        res_json = call("search", [cleaned_keyword, page, sort_type], lambda client: client.search_notes(
            keyword=cleaned_keyword,
            page=page,
            sort_type=sort_type,
            page_size=20,
        ))
        data = res_json.get("data") if isinstance(res_json, dict) else None
        raw_items = data.get("items", []) if isinstance(data, dict) else []
        if not isinstance(raw_items, list):
            raw_items = []

        for item in raw_items:
            if count >= limit:
                break
            if not isinstance(item, dict) or item.get("model_type") != "note":
                continue

            note_id = _note_text(item.get("id"))
            if not note_id or note_id in seen:
                continue
            seen.add(note_id)

            note_card = item.get("note_card", {})
            if not isinstance(note_card, dict):
                note_card = {}
            title = _note_text(note_card.get("display_title")) or _note_text(note_card.get("title"))
            xsec_token = _note_text(item.get("xsec_token"))

            # 优先通过原生 feed 接口获取完整正文，失败或为空时降级到 SSR
            desc = ""
            detail_title = ""
            try:
                detail_res = call("detail", [note_id], lambda client: client.get_note_detail(note_id, xsec_token))
                detail_title, desc = _extract_note_desc(detail_res)
            except XHSCookieExpiredError:
                raise
            except Exception as exc:
                logger.warning("XHS feed detail failed for note %s, trying SSR fallback: %s", note_id, exc)

            if not desc:
                ssr_note = call("detail_ssr", [note_id], lambda _: get_note_detail_ssr(note_id, xsec_token))
                if isinstance(ssr_note, dict):
                    desc = _note_text(ssr_note.get("desc"))
                    if not detail_title:
                        detail_title = _note_text(ssr_note.get("title"))

            # 自动采集按有效正文计数，空笔记不会占用采集额度。
            if desc or not valid_only:
                count += 1
                yield TextResult(title=title or detail_title, text=desc,
                                 note_url=_NOTE_URL_TEMPLATE.format(note_id=note_id))


def search_xhs_text(keyword: str, *, limit: int = _DEFAULT_TEXT_LIMIT, page: int = 1,
                    sort_type: int = 0) -> TextSearchResponse:
    """保留原搜索接口，包括仅有标题的笔记。"""
    return TextSearchResponse(results=list(iter_xhs_notes(
        keyword, limit=limit, page=page, sort_type=sort_type, valid_only=False)))


# 保留兼容别名，便于既有调用方平滑迁移
search_xhs_attractions_text = search_xhs_text


def search_xhs_attractions_images(keyword: str):
    """在一页最新笔记中找第一张合法封面，返回公开来源和待立即下载的直链。"""
    from service.integrations.xhs_images import validate_image_url

    keyword = keyword.strip()
    if not keyword or len(keyword) > 350:
        raise ValueError("图片搜索关键词无效")

    def search():
        """只看搜索列表封面，补一张图不需要额外请求笔记详情。"""
        with get_xhs_client() as client:
            response = client.search_notes(keyword=keyword, page=1, sort_type=1, page_size=20)
        data = response.get("data") or {}
        items = data.get("items") if isinstance(data, dict) else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("model_type") != "note":
                continue
            note_id = item.get("id")
            card = item.get("note_card")
            if not isinstance(note_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", note_id) or not isinstance(card, dict):
                continue
            cover = card.get("cover")
            if not isinstance(cover, dict):
                continue
            for url in (cover.get("url_default"), cover.get("url_pre"), cover.get("url")):
                try:
                    validate_image_url(url)
                except ValueError:
                    continue
                title = _note_text(card.get("display_title")) or _note_text(card.get("title"))
                return {"title": title[:300], "note_url": _NOTE_URL_TEMPLATE.format(note_id=note_id), "url": url}
        return None

    hook = xhs_interceptor.get()
    return hook.handle_xhs("image_search", [keyword, 1, 1], search) if hook is not None else search()


__all__ = [
    "XHSCookieExpiredError",
    "XHSFetchError",
    "search_xhs_text",
    "search_xhs_attractions_text",
    "search_xhs_attractions_images",
]
