"""HTTP contracts for Xiaohongshu keyword searches."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from service.integrations.xiaohongshu import (
    XHSCookieExpiredError,
    XHSFetchError,
    search_xhs_text,
)
from service.xiaohongshu_models import TextSearchResponse


class ImageResult(BaseModel):
    """单条小红书图片搜索结果。"""

    title: str = ""
    note_url: str
    image_urls: list[str] = Field(default_factory=list)


class ImageSearchResponse(BaseModel):
    """小红书图片搜索响应体。"""

    success: Literal[True] = True
    results: list[ImageResult]


class SearchUnavailable(BaseModel):
    """搜索功能暂不可用或上游异常时的错误响应体。"""

    success: Literal[False] = False
    message: str


router = APIRouter(
    prefix="/api/xiaohongshu",
    tags=["小红书"],
    responses={501: {"model": SearchUnavailable, "description": "搜索功能尚未实现"}},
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
    """按关键词搜索小红书图片（当前阶段未实现，返回 501）。"""
    raise HTTPException(status_code=501, detail="小红书图片搜索功能尚未实现")
