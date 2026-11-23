"""仅校验工具证据，不从自然语言猜测用户意图。"""
from agent.chat.review.contracts import Delivery
from agent.chat.review.evidence import EvidenceLedger


def delivery_blocks(delivery: Delivery, ledger: EvidenceLedger) -> list[dict] | None:
    """
    纯证据交付守卫：核验模型交付的引用 ID 是否全部真实存在于证据账本中。
    不再使用任何文本正则猜测用户意图。
    """
    if delivery.kind == "clarify":
        return [] if not delivery.refs else None
    if not delivery.refs or len(delivery.refs) != len(set(delivery.refs)):
        return None

    if delivery.kind == "candidates":
        groups = [ledger.candidate_groups.get(ref) for ref in delivery.refs]
        if any(record is None for record in groups) or any(record is not groups[0] for record in groups):
            return None
        block = groups[0]
        candidates = [
            p for p in block["candidates"]
            if p["place_id"] in delivery.refs and p["place_id"] in ledger.map_sources
        ]
        if len(candidates) != len(delivery.refs):
            return None
        return [{
            **block,
            "candidates": candidates,
            "matched_count": len(candidates),
            "warnings": [*block.get("warnings", []),
                         *(["可核验候选不足。"] if len(candidates) < block["requested_count"] else [])],
        }]

    blocks = []
    for ref in delivery.refs:
        if ref in ledger.facts:
            blocks.append(ledger.facts[ref])
        elif (detail := ledger.place_detail(ledger.scope, ref)) is not None:
            blocks.append({"kind": "place_detail", **detail.model_dump(mode="json")})
        else:
            return None
    return blocks
