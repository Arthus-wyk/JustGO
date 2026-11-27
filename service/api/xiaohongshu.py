"""HTTP contracts for Xiaohongshu keyword searches."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field
from redis import RedisError

from service.integrations.xiaohongshu import (
    XHSCookieExpiredError,
    XHSFetchError,
    search_xhs_text,
)
from service.xiaohongshu_models import TextSearchResponse
from service.integrations.xhs_images import ImageDownloadError, read_cached_image
from service.storage.xhs_photo_queue import COOLDOWN_SECONDS, PhotoSearchBusy
from service.travel.xhs_photos import keyword_image


class ImageResult(BaseModel):
    """单条小红书图片搜索结果。"""

    title: str = ""
    note_url: str
    image_urls: list[str] = Field(default_factory=list)


class ImageSearchResponse(BaseModel):
    """小红书图片搜索响应体。"""

    success: Literal[True] = True
    results: list[ImageResult]


router = APIRouter(
    prefix="/api/xiaohongshu",
    tags=["小红书"],
)

Keyword = Annotated[str, Query(min_length=1, max_length=200, pattern=r"\S", description="搜索关键词")]


@router.get("/search/text", response_model=TextSearchResponse, summary="按关键词查询小红书文本")
def search_text(keyword: Keyword) -> TextSearchResponse:
    """按关键词搜索小红书笔记并返回结构化文本结果。"""
    try:
        return search_xhs_text(keyword)
    except XHSCookieExpiredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except XHSFetchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/search/images", response_model=ImageSearchResponse, summary="按关键词查询小红书图片")
def search_images(keyword: Keyword) -> ImageSearchResponse:
    """按关键词查找或预取小红书图片，保留既有结果结构并返回本服务图片路径。"""
    try:
        token, image = keyword_image(keyword)
    except PhotoSearchBusy as exc:
        raise HTTPException(429, detail=str(exc), headers={"Retry-After": str(COOLDOWN_SECONDS)}) from exc
    except (XHSCookieExpiredError, RedisError, OSError) as exc:
        raise HTTPException(503, detail="小红书图片暂不可用，请检查 Cookie 或稍后重试") from exc
    except (ImageDownloadError, XHSFetchError, ValueError) as exc:
        raise HTTPException(502, detail="小红书图片获取失败，请稍后重试") from exc
    return ImageSearchResponse(results=[
        ImageResult(title=image.title, note_url=image.note_url,
                    image_urls=[f"/api/xiaohongshu/images/{token}"])
    ] if image else [])


@router.get("/images/{token}", summary="读取小红书搜索图片字节")
def cached_image(token: str) -> Response:
    """按安全缓存令牌读取本地图片，只读且不发起上游请求。"""
    try:
        image = read_cached_image(token)
    except ValueError:
        image = None
    if image is None:
        raise HTTPException(404, detail="小红书图片不存在或已过期", headers={"Cache-Control": "no-store"})
    return Response(image.content, media_type=image.media_type,
                    headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"})
