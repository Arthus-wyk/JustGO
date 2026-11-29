"""存储审核页暂停状态，以及与行程修改同事务落库的确认回执。"""

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from service.storage.planning_jobs import PlanConflict, fingerprint, transaction, write_review_changes
from service.storage.travel_db import row_to_plan

if TYPE_CHECKING:
    from service.storage.review_undo import EditIntent


# ============初始化审核断点表 ============
@lru_cache(maxsize=1)
def ensure_review_checkpoints() -> None:
    """按需创建断点表，并为过期清理保留索引。"""
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS review_checkpoints (
            checkpoint_id CHAR(32) PRIMARY KEY, plan_id VARCHAR(191) NOT NULL,
            conversation_id VARCHAR(128) NOT NULL, status VARCHAR(12) NOT NULL,
            state_json LONGTEXT NOT NULL, expires_at DATETIME NOT NULL,
            INDEX idx_review_checkpoint_expiry (expires_at)
        ) CHARACTER SET utf8mb4""")


# ============保存暂停状态 ============
def offer(checkpoint_id: str, plan_id: str, conversation_id: str, state: dict) -> None:
    """保存 24 小时内可恢复的交互状态。"""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM review_checkpoints WHERE expires_at <= UTC_TIMESTAMP() LIMIT 100")
        cur.execute("""INSERT INTO review_checkpoints VALUES
                    (%s,%s,%s,'paused',%s,UTC_TIMESTAMP() + INTERVAL 1 DAY)""",
                    (checkpoint_id, plan_id, conversation_id, json.dumps(state, ensure_ascii=False)))


# ============认领恢复请求 ============
def claim(checkpoint_id: str, plan_id: str, conversation_id: str) -> tuple[str, dict]:
    """锁定对应会话的状态，并返回已完成请求的原结果。"""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("""SELECT status,state_json FROM review_checkpoints
                       WHERE checkpoint_id=%s AND plan_id=%s AND conversation_id=%s
                       AND expires_at > UTC_TIMESTAMP() FOR UPDATE""",
                    (checkpoint_id, plan_id, conversation_id))
        row = cur.fetchone()
        if not row:
            raise PlanConflict("这个选项已失效，请重新提问")
        if row["status"] == "running":
            raise PlanConflict("这次选择正在处理，请稍后查看结果")
        if row["status"] == "paused":
            cur.execute("UPDATE review_checkpoints SET status='running' WHERE checkpoint_id=%s", (checkpoint_id,))
        return row["status"], json.loads(row["state_json"])


# ============释放或完成断点 ============
def finish(checkpoint_id: str, response: dict | None = None) -> None:
    """失败时释放选择，成功时保存可重放响应。"""
    with transaction() as conn, conn.cursor() as cur:
        if response is None:
            cur.execute("""UPDATE review_checkpoints SET status='paused'
                           WHERE checkpoint_id=%s AND status='running'""", (checkpoint_id,))
        else:
            cur.execute("""UPDATE review_checkpoints SET status='completed', state_json=%s
                           WHERE checkpoint_id=%s AND status='running'""",
                        (json.dumps(response, ensure_ascii=False, default=str), checkpoint_id))


@dataclass(frozen=True)
class ReviewCommitKey:
    """持久回执的查询边界。重试仍须匹配操作者、会话和原行程版本。"""
    draft_id: str
    plan_id: str
    actor_id: str
    conversation_id: str
    plan_version: str


def _completed_review(cursor, key: ReviewCommitKey) -> dict | None:
    # 应用会话 ID 区分大小写，不能把 MySQL 排序规则下相等的另一会话当成原确认。
    cursor.execute("""SELECT state_json FROM review_checkpoints
                   WHERE checkpoint_id=%s AND BINARY plan_id=BINARY %s AND BINARY conversation_id=BINARY %s
                   AND status='review_saved' AND expires_at > UTC_TIMESTAMP()""",
                   (key.draft_id, key.plan_id, key.conversation_id))
    row = cursor.fetchone()
    if not row:
        return None
    state = json.loads(row["state_json"])
    if state["actor_id"] != key.actor_id or state["base_version"] != key.plan_version:
        raise PlanConflict("此确认不属于当前会话或版本。")
    return state["receipt"]


def completed_review(key: ReviewCommitKey) -> dict | None:
    """恢复已经提交的结果，进程重启或客户端重试时无需再次写行程。"""
    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cursor:
        return _completed_review(cursor, key)


def commit_review_preview(key: ReviewCommitKey, updated: dict, response: dict, *, budget_only: bool,
                          intent: "EditIntent | None" = None) -> dict:
    return commit_review_changes(key, updated, response, budget_only=budget_only, intent=intent)[0]


def commit_review_changes(key: ReviewCommitKey, updated: dict, response: dict, *, budget_only: bool,
                          intent: "EditIntent | None" = None) -> tuple[dict, dict | None]:
    """同事务返回回执和实际落库快照，供直接编辑运行时同步版本。"""
    """锁定行程后检查回执和版本，在同一事务保存试算结果、可选撤回卡和确认回执。"""
    from service.storage.review_undo import save_locked_edit

    ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE", (key.plan_id,))
        row = cursor.fetchone()
        # 同一确认的重放使用提交前版本。须优先检查回执，再判断当前版本是否已变化。
        receipt = _completed_review(cursor, key)
        if receipt is not None:
            current = row_to_plan(row) if row else None
            return receipt, current
        current = row_to_plan(row) if row else None
        if (current is None or fingerprint(current) != key.plan_version
                or current["planning"]["stage"] not in {"review", "confirmed"}):
            raise PlanConflict("行程已更新，请重新试算后确认。")
        card = None
        if intent is not None:
            saved, card = save_locked_edit(cursor, key.plan_id, row, current, intent, updated)
        elif current == updated:
            saved = current
        else:
            write_review_changes(cursor, key.plan_id, updated, budget_only=budget_only)
            cursor.execute("SELECT * FROM travel_plans WHERE plan_id=%s", (key.plan_id,))
            saved = row_to_plan(cursor.fetchone())
        receipt = {**response, "plan_version": fingerprint(saved), "undo_card": card}
        if "blocks" in response:
            # The DB readback may normalize timestamps and numbers, changing the fingerprint.
            receipt["blocks"] = [{**block, "plan_version": receipt["plan_version"]}
                                 if block.get("kind") == "commit" else block for block in response["blocks"]]
        state = {"actor_id": key.actor_id, "base_version": key.plan_version, "receipt": receipt}
        cursor.execute("DELETE FROM review_checkpoints WHERE expires_at <= UTC_TIMESTAMP() LIMIT 100")
        cursor.execute("""INSERT INTO review_checkpoints VALUES
                       (%s,%s,%s,'review_saved',%s,UTC_TIMESTAMP() + INTERVAL 1 DAY)""",
                       (key.draft_id, key.plan_id, key.conversation_id,
                        json.dumps(state, ensure_ascii=False, default=str)))
        return receipt, saved
