"""Public rendering contract: all blocks are validated before leaving the host."""
import json
import math
import re
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import Field, TypeAdapter
from agent.tools.schemas.inputs import ToolInput
from agent.chat.review.contracts import PlaceRef, ReviewQuestion, ViewerPlaceDetail

Money = Annotated[float, Field(ge=0)]
Minutes = Annotated[int, Field(ge=0)]


class TextBlock(ToolInput):
    kind: Literal['text']
    text: str


class QuestionBlock(ReviewQuestion):
    kind: Literal['question']
    question_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    allow_custom: Literal[True] = True
    expires_at: float


class PlaceCard(ToolInput):
    place_id: PlaceRef
    name: str = Field(min_length=1, max_length=300)
    address: str | None = None
    image_url: str | None = Field(default=None, pattern=r'^/api/maps/place-photos/[A-Za-z0-9_-]+$')
    walk_minutes: Minutes | None = None
    travel_mode: Literal['walk', 'transit', 'drive'] | None = None
    travel_minutes: Minutes | None = None
    duration_minutes: Minutes | None = None
    cost_per_person: Money | None = None
    currency: str | None = None
    cost_status: Literal['estimate', 'unknown'] = 'unknown'
    opening_hours: str | None = None
    source: Literal['amap'] = 'amap'
    can_add_directly: bool = False


class CandidatesBlock(ToolInput):
    kind: Literal['candidates']
    city: str
    category: Literal['food', 'attraction', 'hotel']
    travel_mode: Literal['walk', 'transit', 'drive'] | None = None
    radius_meters: int | None = None
    requested_count: int
    matched_count: int | None = None
    anchor_item_id: str | None = None
    candidates: list[PlaceCard]
    warnings: list[str] = Field(default_factory=list)
    selectable: bool = False


class BudgetBlock(ToolInput):
    kind: Literal['budget']
    ref: Literal['budget'] = 'budget'
    budget: Money | None
    currency: str | None
    estimated_total: Money | None = None


class DayItem(ToolInput):
    item_id: str
    title: str | None = None
    time_of_day: str | None = None
    duration_minutes: Minutes | None = None


class RouteOption(ToolInput):
    mode: str
    minutes: float | None = Field(default=None, ge=0)
    fare: Money | None = None


class DayRoute(ToolInput):
    origin_item_id: str
    destination_item_id: str
    duration_minutes: float | None = Field(default=None, ge=0)
    travel_mode: str | None = None
    source: str | None = None
    fare: Money | None = None
    options: list[RouteOption] = Field(default_factory=list)


class DayBlock(ToolInput):
    kind: Literal['day']
    ref: str
    day: int = Field(ge=1)
    items: list[DayItem]
    routes: list[DayRoute] = Field(default_factory=list)


class GuideBlock(ToolInput):
    kind: Literal['guide']
    ref: str
    day: int = Field(ge=1)
    text: str


class BudgetItem(ToolInput):
    label: str
    source: str | None = None
    counted_total: Money | None = None
    cost_unknown: bool = False


class AuditIssue(ToolInput):
    index: int
    type: str
    message: str
    severity: str


class AuditBlock(ToolInput):
    kind: Literal['audit']
    ref: Literal['audit'] = 'audit'
    estimated_total: Money | None = None
    remaining: float | None = None
    currency: str | None = None
    budget_items: list[BudgetItem] = Field(default_factory=list)
    issues: list[AuditIssue] = Field(default_factory=list)


class PlaceDetailBlock(ViewerPlaceDetail):
    kind: Literal['place_detail']


class TaskStatus(ToolInput):
    kind: Literal['read', 'search', 'edit']
    label: str
    status: Literal['done', 'clarify', 'failed']
    message: str | None = None


class TaskStatusBlock(ToolInput):
    kind: Literal['task_status']
    tasks: list[TaskStatus]


class CommitChange(ToolInput):
    kind: Literal['add', 'remove', 'replace', 'move', 'update', 'budget', 'route', 'schedule']
    summary: str = Field(min_length=1, max_length=240)
    day: int | None = Field(default=None, ge=1)
    before: str | None = Field(default=None, max_length=120)
    after: str | None = Field(default=None, max_length=120)


class CommitBlock(ToolInput):
    kind: Literal['commit']
    commit_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    plan_version: str = Field(pattern=r'^[a-f0-9]{64}$')
    changes: list[CommitChange] = Field(default_factory=list, max_length=32)


ReviewBlock = Annotated[TextBlock | QuestionBlock | CandidatesBlock | BudgetBlock | DayBlock |
    GuideBlock | AuditBlock | PlaceDetailBlock | TaskStatusBlock | CommitBlock, Field(discriminator='kind')]
BLOCKS = TypeAdapter(list[ReviewBlock])


def public_blocks(blocks: list[dict]) -> list[dict]:
    # A strict JSON round trip also rejects NaN/Infinity in nested fields.
    json.dumps(blocks, allow_nan=False)
    return [block.model_dump(mode='json') for block in BLOCKS.validate_python(blocks)]


def place_media(place: dict) -> dict:
    """Project only integration-sourced fields; never accept an arbitrary image URL."""
    source = place.get('place_id')
    cost = place.get('cost_per_person')
    known_cost = type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
    return {'address': place.get('address')[:500] if isinstance(place.get('address'), str) else None,
        'image_url': '/api/maps/place-photos/' + quote(source, safe='')
            if isinstance(source, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,191}', source) else None,
        'cost_per_person': cost if known_cost else None,
        'currency': None, 'cost_status': 'estimate' if known_cost else 'unknown',
        'duration_minutes': None, 'opening_hours': None, 'source': 'amap'}
