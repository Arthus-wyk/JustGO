"""核验只读、搜索和界面子任务的证据；修改成果由实际提交回执交付。"""
from dataclasses import dataclass

from agent.chat.review.contracts import Delivery, ParentDelivery
from agent.chat.review.evidence import EvidenceLedger
from agent.chat.review.guards import delivery_blocks
from agent.chat.review.questions import question_block, user_text


@dataclass(frozen=True)
class ReviewDelivery:
    blocks: list[dict]
    has_pending: bool
    has_failed: bool


def task_delivery(delivery: ParentDelivery, ledger: EvidenceLedger) -> ReviewDelivery | None:
    """只接受来自当前账本的引用，不生成草稿或候选二次勾选。"""
    if delivery.refs or not delivery.tasks:
        return None
    tasks, blocks = [], []
    for task in delivery.tasks:
        if task.status in {"failed", "clarify"}:
            if task.refs:
                return None
            if task.question:
                block = question_block(task.question)
                if block is None or task.status != "clarify":
                    return None
                blocks.append(block)
        else:
            if task.kind == "edit" or task.status != "done" or not task.refs:
                return None
            evidence = delivery_blocks(Delivery(kind="candidates" if task.kind == "search" else "facts",
                                                refs=task.refs), ledger)
            if evidence is None:
                return None
            for block in evidence:
                if block not in blocks:
                    blocks.append(block)
        summary = task.model_dump(exclude={"refs", "question"}, exclude_none=True)
        summary["label"] = user_text(summary["label"])
        if summary.get("message"):
            summary["message"] = user_text(summary["message"])
        tasks.append(summary)
    blocks.insert(0, {"kind": "task_status", "tasks": tasks})
    return ReviewDelivery(blocks, any(task.status == "clarify" for task in delivery.tasks),
                          any(task.status == "failed" for task in delivery.tasks))
