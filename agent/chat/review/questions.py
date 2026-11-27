"""把澄清绑定到当前会话，用户选择只能作为下一轮输入，不能直接授权写入。"""

import re
from uuid import uuid4

from agent.chat.review.contracts import QuestionAnswer, ReviewQuestion


def user_text(value: str) -> str:
    """模型有时在任务说明引用内部函数，展示边界统一替换为用户动作名称。"""
    replacements = {"preview_review_changes": "生成修改预览", "commit_review_draft": "保存修改",
                    "move_activity": "调整地点顺序", "before_item_id": "目标地点",
                    "plan_version": "行程版本", "search_and_pick": "查找附近地点"}
    for internal, label in replacements.items():
        value = value.replace(internal, label)
    value = re.sub(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", "相关操作", value)
    return value.replace("试算", "预览").replace("整批", "本次")


def question_block(question: ReviewQuestion) -> dict | None:
    """拒绝重复或无效选项，避免前端显示不可回答的问题。"""
    ids = [option.id for option in question.options]
    if len(set(ids)) != len(ids) or not set(question.recommended_ids) <= set(ids):
        return None
    if not question.multiple and len(question.recommended_ids) > 1:
        return None
    return {"kind": "question", "question_id": uuid4().hex, "title": user_text(question.title),
            "allow_custom": True, "multiple": question.multiple, "recommended_ids": question.recommended_ids,
            "options": [{**option.model_dump(exclude_none=True), "label": user_text(option.label),
                         **({"description": user_text(option.description)} if option.description else {})}
                        for option in question.options]}


def answer_text(answer: QuestionAnswer, questions: tuple[dict, ...], supplement: str) -> str:
    """严格匹配宿主上轮登记的选项，用可信标签给模型提供用户的实际回答。"""
    question = next((item for item in questions if item["question_id"] == answer.question_id), None)
    if question is None:
        raise ValueError("REVIEW_RUN_CONFLICT")
    selected = answer.option_ids
    options = {option["id"]: option["label"] for option in question["options"]}
    if (len(set(selected)) != len(selected) or not set(selected) <= options.keys()
            or not question["multiple"] and len(selected) > 1):
        raise ValueError("REVIEW_RUN_CONFLICT")
    if not selected and not supplement.strip():
        raise ValueError("REVIEW_RUN_CONFLICT")
    chosen = "、".join(options[key] for key in selected)
    return f"对问题「{question['title']}」的回答：{chosen or '自定义回答'}\n补充：{supplement}"


class ReviewPaused(Exception):
    """Host control signal: unwind resources immediately, without another model turn."""


def clarification(title: str) -> ReviewQuestion:
    """Safe fallback for older rewriter replies that supplied only a title."""
    return ReviewQuestion.model_validate({"title": title, "options": [
        {"id": "provide_details", "label": "我来补充具体信息"},
        {"id": "suggest_only", "label": "先给建议，暂不修改行程"},
    ]})
