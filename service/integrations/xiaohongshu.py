"""小红书数据源适配层。

封装 `service.xhs_sign` 原生签名客户端，将小红书搜索与笔记详情接口转换为
Travel Planner 统一的结构化响应模型。
"""
from __future__ import annotations

import logging
from typing import Any

from service.xhs_sign.xhs_service import (
    XHSCookieExpiredError,
    XHSFetchError,
    get_note_detail_ssr,
    get_xhs_client,
)
from service.xiaohongshu_models import TextResult, TextSearchResponse

logger = logging.getLogger(__name__)

_DEFAULT_TEXT_LIMIT = 5
_NOTE_URL_TEMPLATE = "https://www.xiaohongshu.com/explore/{note_id}"


def _extract_note_desc(detail_res: dict[str, Any]) -> tuple[str, str]:
    """从 `/api/sns/web/v1/feed` 响应中提取标题与正文文本。

    Args:
        detail_res: 笔记详情接口返回的原始字典。

    Returns:
        `(title, desc)` 二元组，缺失时返回空字符串。
    """
    detail_items = detail_res.get("data", {}).get("items", [])
    if not isinstance(detail_items, list) or not detail_items:
        return "", ""
    first_item = detail_items[0] if isinstance(detail_items[0], dict) else {}
    note_card = first_item.get("note_card", {})
    if not isinstance(note_card, dict):
        return "", ""
    title = str(note_card.get("title") or note_card.get("display_title") or "").strip()
    desc = str(note_card.get("desc") or "").strip()
    return title, desc


def search_xhs_text(
    keyword: str,
    *,
    limit: int = _DEFAULT_TEXT_LIMIT,
    page: int = 1,
    sort_type: int = 0,
) -> TextSearchResponse:
    """按关键词搜索小红书笔记并返回标题、正文与链接。

    Args:
        keyword: 搜索关键词（非空）。
        limit: 最多返回的笔记条数，默认 5。
        page: 搜索页码，默认 1。
        sort_type: 排序方式（0综合、1最新、2最多点赞）。

    Returns:
        `TextSearchResponse` 结构化响应，包含每篇笔记的标题、正文和原文链接。

    Raises:
        ValueError: 当关键词为空或 `limit` 非正数时抛出。
        XHSCookieExpiredError: 当 Cookie 缺失、过期或被风控拦截时抛出。
        XHSFetchError: 当上游请求超时、网络异常或接口返回错误时抛出。
    """
    cleaned_keyword = keyword.strip()
    if not cleaned_keyword:
        raise ValueError("搜索关键词不能为空")
    if limit <= 0:
        raise ValueError("返回条数 limit 必须为正整数")

    logger.info("Searching Xiaohongshu notes: keyword=%s page=%d limit=%d", cleaned_keyword, page, limit)
    results: list[TextResult] = []

    with get_xhs_client() as client:
        # 小红书 Web 搜索接口要求与官方网页一致使用默认 page_size=20，改为其他值可能返回空列表
        res_json = client.search_notes(
            keyword=cleaned_keyword,
            page=page,
            sort_type=sort_type,
            page_size=20,
        )
        raw_items = res_json.get("data", {}).get("items", [])
        if not isinstance(raw_items, list):
            raw_items = []

        for item in raw_items:
            if len(results) >= limit:
                break
            if not isinstance(item, dict) or item.get("model_type") != "note":
                continue

            note_id = str(item.get("id") or "").strip()
            if not note_id:
                continue

            note_card = item.get("note_card", {})
            if not isinstance(note_card, dict):
                note_card = {}
            title = str(note_card.get("display_title") or note_card.get("title") or "").strip()
            xsec_token = str(item.get("xsec_token") or "").strip()

            # 优先通过原生 feed 接口获取完整正文，失败或为空时降级到 SSR
            desc = ""
            detail_title = ""
            try:
                detail_res = client.get_note_detail(note_id, xsec_token)
                detail_title, desc = _extract_note_desc(detail_res)
            except XHSCookieExpiredError:
                raise
            except Exception as exc:
                logger.warning("XHS feed detail failed for note %s, trying SSR fallback: %s", note_id, exc)

            if not desc:
                ssr_note = get_note_detail_ssr(note_id, xsec_token)
                if ssr_note:
                    desc = str(ssr_note.get("desc") or "").strip()
                    if not detail_title:
                        detail_title = str(ssr_note.get("title") or "").strip()

            resolved_title = title or detail_title
            results.append(
                TextResult(
                    title=resolved_title,
                    text=desc,
                    note_url=_NOTE_URL_TEMPLATE.format(note_id=note_id),
                )
            )

    logger.info("Xiaohongshu text search finished: keyword=%s count=%d", cleaned_keyword, len(results))
    return TextSearchResponse(results=results)


# 保留兼容别名，便于既有调用方平滑迁移
search_xhs_attractions_text = search_xhs_text


def search_xhs_attractions_images(keyword: str):
    """图片搜索占位入口（当前阶段未启用）。"""
    raise NotImplementedError("小红书图片搜索功能尚未实现")


__all__ = [
    "XHSCookieExpiredError",
    "XHSFetchError",
    "search_xhs_text",
    "search_xhs_attractions_text",
    "search_xhs_attractions_images",
]
