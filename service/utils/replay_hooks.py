"""Zero-dependency ContextVar hooks for offline replay, recording, and cut-point testing.

Production paths see ``None`` by default and incur only a single ContextVar lookup.
No business or evaluation packages are imported here so lower layers remain decoupled.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import Any, Iterator
from uuid import uuid4

llm_interceptor: ContextVar[Any | None] = ContextVar("replay_llm_interceptor", default=None)
amap_interceptor: ContextVar[Any | None] = ContextVar("replay_amap_interceptor", default=None)
ocr_interceptor: ContextVar[Any | None] = ContextVar("replay_ocr_interceptor", default=None)
xhs_interceptor: ContextVar[Any | None] = ContextVar("replay_xhs_interceptor", default=None)
review_commit_interceptor: ContextVar[Any | None] = ContextVar("replay_review_commit_interceptor", default=None)
review_rewrite_interceptor: ContextVar[Any | None] = ContextVar("replay_review_rewrite_interceptor", default=None)
memory_interceptor: ContextVar[Any | None] = ContextVar("replay_memory_interceptor", default=None)
deterministic_ids: ContextVar[bool] = ContextVar("replay_deterministic_ids", default=False)
fast_retry_sleep: ContextVar[bool] = ContextVar("replay_fast_retry_sleep", default=False)


def new_place_ref(upstream_poi_id: str) -> str:
    """Return a virtual review candidate ID (pl_<32 hex>), deterministic when replay/record is active."""
    if deterministic_ids.get():
        return "pl_" + sha256(upstream_poi_id.encode("utf-8")).hexdigest()[:32]
    return f"pl_{uuid4().hex}"


@contextmanager
def activate_replay_hooks(
    *,
    llm: Any | None = None,
    amap: Any | None = None,
    ocr: Any | None = None,
    xhs: Any | None = None,
    review_commit: Any | None = None,
    review_rewrite: Any | None = None,
    memory: Any | None = None,
    deterministic: bool | None = None,
    fast_sleep: bool | None = None,
) -> Iterator[None]:
    """Activate one or more replay/recording interceptors within the current context."""
    tokens: list[tuple[ContextVar[Any], Any]] = []
    if llm is not None:
        tokens.append((llm_interceptor, llm_interceptor.set(llm)))
    if amap is not None:
        tokens.append((amap_interceptor, amap_interceptor.set(amap)))
    if ocr is not None:
        tokens.append((ocr_interceptor, ocr_interceptor.set(ocr)))
    if xhs is not None:
        tokens.append((xhs_interceptor, xhs_interceptor.set(xhs)))
    if review_commit is not None:
        tokens.append((review_commit_interceptor, review_commit_interceptor.set(review_commit)))
    if review_rewrite is not None:
        tokens.append((review_rewrite_interceptor, review_rewrite_interceptor.set(review_rewrite)))
    if memory is not None:
        tokens.append((memory_interceptor, memory_interceptor.set(memory)))
    if deterministic is not None:
        tokens.append((deterministic_ids, deterministic_ids.set(deterministic)))
    if fast_sleep is not None:
        tokens.append((fast_retry_sleep, fast_retry_sleep.set(fast_sleep)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
