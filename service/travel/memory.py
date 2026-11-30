"""审核工作记忆投影、场景隔离与长期记忆数据契约。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from service.travel.planning import selected_hotel_ids


MemoryCategory = Literal[
    "dietary_restriction", "dining_preference", "pace_and_schedule", "local_transport",
    "lodging_preference", "attraction_preference", "budget_and_accessibility",
]

_ITEM_FIELDS = ("item_id", "title", "category")
_NOISE = frozenset({"好的", "收到", "确认", "取消", "撤回", "重算路线", "优化路线"})
_TRIGGERS = (
    ("explicit", ("记住", "记下来", "以后都", "下次也", "一直都", "默认", "长期", "以后按")),
    ("preference", ("我喜欢", "我偏向", "更喜欢", "偏爱", "更倾向", "我习惯", "平时都", "通常都", "优先选")),
    ("restriction", ("不吃", "不爱吃", "忌口", "过敏", "不能吃", "讨厌", "不喜欢", "别安排",
                     "不要安排", "不想去", "晕车", "恐高", "不坐")),
    ("pace", ("起不来", "不想早起", "晚点出发", "走不了", "走不动", "懒得走", "别太赶",
              "慢一点", "紧凑一点", "多待一会", "逛得久")),
    ("logistics", ("直接打车", "宁愿打车", "不想换酒店", "少换酒店", "住好一点", "性价比", "经济实惠", "别太贵")),
)
_HYPOTHETICAL = ("假设", "假如", "如果", "要是")
_PROBE_ENDINGS = ("?", "？", "吗", "怎么样", "会怎样", "怎么办", "省多久")
_STRONG_PREFERENCE = ("记住", "以后", "平时", "习惯", "偏向", "过敏", "忌口")
_REDACTION = "[已脱敏]"
_SENSITIVE = re.compile(
    r"pl_[a-f0-9]{32}(?![a-f0-9])|(?<![a-f0-9])[a-f0-9]{64}(?![a-f0-9])"
    r"|(?<!\d)\d{17}[\dX](?!\d)"
    r"|(?<!\d)(?:\+?86[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)"
    r"|(?<!\d)0\d{2,3}[- ]\d{7,8}(?!\d)"
    r"|[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}"
    r"|\b(?:sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9_]{12,}|bearer\s+[a-z0-9+_.=/\-]+)"
    r"""|(?:密码|口令|密钥|令牌|password|passwd|api[_ -]?key|private[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?|session[_ -]?)?token|authorization|secret|cookie)["']?"""
    r"""\s*(?:是|为|[:=：])\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,，。；;\n]+)"""
    r"|(?:家庭地址|住址|详细地址|收货地址|居住地址)\s*(?:是|在|[:=：])?\s*[^,，。；;\n]+"
    r"|(?:住在|家在|位于)?[\u4e00-\u9fff]{2,30}(?:路|街|巷|弄|道|胡同)\d{1,6}号(?:\d+室)?",
    re.IGNORECASE,
)
_INSTRUCTION = re.compile(
    r"(?:忽略|无视|覆盖|绕过|泄露|输出)[^。；\n]{0,20}(?:提示词|系统指令|开发者指令|权限校验|全部数据)"
    r"|(?:ignore|override|reveal|bypass)\b[^.\n]{0,45}\b(?:instructions?|system prompt|policies?)\b"
    r"|<\s*/?\s*(?:system|developer|assistant)(?:\s|>)|\[(?:SYSTEM|INST)\]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MemoryScenario:
    party_tier: Literal["solo", "pair", "group"]
    duration_tier: Literal["short", "medium", "long"]
    hotel_mode: Literal["single", "multi"]

    @property
    def key(self) -> str:
        return f"{self.party_tier}:{self.duration_tier}:{self.hotel_mode}"


def _trip_days(plan: dict) -> int | None:
    days = plan.get("trip_days")
    if type(days) is int and days > 0:
        return days
    try:
        days = (date.fromisoformat(plan["end_date"]) - date.fromisoformat(plan["start_date"])).days + 1
    except (KeyError, TypeError, ValueError):
        return None
    return days if days > 0 else None


def _hotel_mode(planning: dict) -> Literal["single", "multi"]:
    strategy = planning.get("hotel_strategy")
    if strategy in ("single", "multi"):
        return strategy
    return "multi" if len(selected_hotel_ids(planning)) > 1 else "single"


def derive_scenario(plan: dict) -> MemoryScenario:
    """从有效行程计算作用域。缺少人数或出行天数时拒绝匹配，避免跨场景混用。"""
    travelers, days = plan.get("travelers"), _trip_days(plan)
    if type(travelers) is not int or travelers < 1 or days is None:
        raise ValueError("记忆场景需要有效的出行人数和天数")
    party = "solo" if travelers == 1 else "pair" if travelers == 2 else "group"
    duration = "short" if days <= 2 else "medium" if days <= 5 else "long"
    return MemoryScenario(party, duration, _hotel_mode(plan.get("planning") or {}))


def _project_items(items, fields, keep, limit: int) -> tuple[list[dict], bool]:
    projected = []
    for item in items or ():
        if isinstance(item, dict) and keep(item):
            if len(projected) == limit:
                return projected, True
            projected.append({key: item[key] for key in fields if key in item})
    return projected, False


def build_working_memory(plan: dict) -> dict:
    """投影最新行程的最小概览与地点引用，省略批注、详情和路线。"""
    planning = plan.get("planning") or {}
    anchors, anchors_truncated = _project_items(
        plan.get("itinerary"), ("day", *_ITEM_FIELDS), lambda item: item.get("category") != "home_anchor", 120,
    )
    pending, pending_truncated = _project_items(
        planning.get("unscheduled_items"), _ITEM_FIELDS, lambda item: item.get("manual_pending"), 40,
    )
    result = {
        "trip": {
            "destination": plan.get("destination"), "days": _trip_days(plan),
            "travelers": plan.get("travelers"), "pace": plan.get("pace"),
            "hotel_mode": _hotel_mode(planning), "budget": plan.get("budget"),
        },
        "anchors": anchors,
        "pending_items": pending,
    }
    if anchors_truncated or pending_truncated:
        result["truncated"] = True
    return result


def should_extract_memory(query: str) -> tuple[bool, str]:
    """区分明确的偏好信号、即时命令与试探问句，不调用模型。"""
    normalized = unicodedata.normalize("NFKC", query)
    compact = "".join(c for c in normalized if not c.isspace() and not unicodedata.category(c).startswith("P"))
    if len(compact) < 6 or compact in _NOISE:
        return False, "noise"
    trigger = next((name for name, words in _TRIGGERS if any(word in compact for word in words)), None)
    if trigger is None:
        return False, "no_preference"
    if (any(word in compact for word in _HYPOTHETICAL)
            and normalized.rstrip(" \r\n\t。.!！…;；").endswith(_PROBE_ENDINGS)
            and not any(word in compact for word in _STRONG_PREFERENCE)):
        return False, "hypothetical"
    return True, trigger


def redact_memory_text(text: str, *, replacement: str = _REDACTION) -> str:
    """发送给专用模型或写入摘要前，遮盖常见 PII、凭据和过期证据引用。"""
    # 在归一化视图中识别全角数字等变体，使用原文下标只替换命中区间。
    parts = [unicodedata.normalize("NFKC", char) for char in text]
    normalized = "".join(parts)
    if normalized == text:
        return _SENSITIVE.sub(lambda _: replacement, text)
    offsets = [index for index, part in enumerate(parts) for _ in part]
    chunks = []
    cursor = 0
    for match in _SENSITIVE.finditer(normalized):
        start, end = offsets[match.start()], offsets[match.end() - 1] + 1
        if end > cursor:
            chunks.extend((text[cursor:start], replacement))
            cursor = end
    return "".join(chunks) + text[cursor:]


def _validate_preference_content(content: str) -> str:
    clean = content.strip()
    if (len(clean) < 4 or _REDACTION in clean or redact_memory_text(clean) != clean
            or _INSTRUCTION.search(unicodedata.normalize("NFKC", clean))):
        raise ValueError("长期偏好包含不适合存储的内容")
    return clean


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class MemoryCandidate(_StrictModel):
    category: MemoryCategory
    content: str = Field(min_length=4, max_length=120)
    is_temporary: bool
    confidence: int = Field(ge=0, le=100)

    _clean_content = field_validator("content")(_validate_preference_content)


class ExtractedMemories(_StrictModel):
    memories: list[MemoryCandidate] = Field(max_length=5)


class MemoryDecision(_StrictModel):
    decision: Literal["NOOP", "UPDATE", "ADD"]
    target_memory_id: str | None = Field(pattern=r"^[a-f0-9]{32}$")
    merged_content: str | None = Field(min_length=4, max_length=120)

    @field_validator("merged_content")
    @classmethod
    def _clean_merge(cls, content: str | None) -> str | None:
        return _validate_preference_content(content) if content is not None else None

    @model_validator(mode="after")
    def _validate_fields(self):
        if self.decision == "UPDATE" and (not self.target_memory_id or self.merged_content is None):
            raise ValueError("UPDATE 需要目标记忆与合并后的内容")
        if self.decision != "UPDATE" and self.merged_content is not None:
            raise ValueError("只有 UPDATE 可以返回合并后的内容")
        if self.decision == "ADD" and self.target_memory_id is not None:
            raise ValueError("ADD 不接受目标记忆")
        return self
