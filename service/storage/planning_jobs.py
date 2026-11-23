"""Persistent generation jobs and atomic compare-before-commit on the plan row."""
import json
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from uuid import uuid4
from service.storage.travel_db import compact_routes, connect, ensure_schema, row_to_plan


@contextmanager
def transaction():
    with connect() as conn:
        conn.begin()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def fingerprint(plan):
    return sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


class PlanConflict(ValueError):
    pass


@lru_cache(maxsize=1)
def ensure_jobs():
    ensure_schema()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS planning_jobs (
            plan_id VARCHAR(191) PRIMARY KEY, job_id CHAR(32) NOT NULL,
            input_hash CHAR(64) NOT NULL, status VARCHAR(20) NOT NULL,
            stage VARCHAR(80) NOT NULL, error TEXT NOT NULL,
            updated_at DATETIME NOT NULL) CHARACTER SET utf8mb4""")
        cur.execute("""CREATE TABLE IF NOT EXISTS planning_job_checkpoints (
            plan_id VARCHAR(191) PRIMARY KEY, input_hash CHAR(64) NOT NULL,
            state_json LONGTEXT NOT NULL, updated_at DATETIME NOT NULL
        ) CHARACTER SET utf8mb4""")


def read_checkpoint(plan_id, input_hash):
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT state_json FROM planning_job_checkpoints WHERE plan_id=%s AND input_hash=%s", (plan_id, input_hash))
        row = cur.fetchone()
        return json.loads(row["state_json"]) if row else None


def save_checkpoint(plan_id, input_hash, state):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO planning_job_checkpoints VALUES (%s,%s,%s,UTC_TIMESTAMP())
            ON DUPLICATE KEY UPDATE input_hash=VALUES(input_hash),state_json=VALUES(state_json),updated_at=UTC_TIMESTAMP()""",
            (plan_id, input_hash, json.dumps(state, ensure_ascii=False, default=str)))


def recover_jobs():
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE planning_jobs SET status='failed', error=%s WHERE status IN ('queued','running')",
                    ("服务重启中断了生成，请重新生成；原行程已保留。",))


def read_job(plan_id):
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM planning_jobs WHERE plan_id=%s", (plan_id,))
        row = cur.fetchone()
        if row:
            row["updated_at"] = str(row["updated_at"])
        return row


def create_job(plan_id, payload, *, retry=False):
    ensure_jobs()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE", (plan_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Plan not found")
        plan = row_to_plan(row)
        cur.execute("SELECT * FROM planning_jobs WHERE plan_id=%s FOR UPDATE", (plan_id,))
        previous = cur.fetchone()
        digest = fingerprint({"plan": plan, "payload": payload})
        if previous and previous["status"] in {"queued", "running"}:
            if previous["input_hash"] != digest:
                raise ValueError("该行程正在生成，请等待当前任务结束后重新提交")
            return previous["job_id"], None
        if retry:
            cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s AND input_hash<>%s", (plan_id, digest))
        else:
            cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s", (plan_id,))
        job_id = uuid4().hex
        cur.execute("""INSERT INTO planning_jobs VALUES (%s,%s,%s,'queued','queued','',UTC_TIMESTAMP())
            ON DUPLICATE KEY UPDATE job_id=VALUES(job_id), input_hash=VALUES(input_hash),
            status='queued',stage='queued',error='',updated_at=UTC_TIMESTAMP()""", (plan_id, job_id, digest))
        return job_id, plan


def update_job(plan_id, job_id, status, stage, error=""):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE planning_jobs SET status=%s,stage=%s,error=%s,updated_at=UTC_TIMESTAMP() WHERE plan_id=%s AND job_id=%s",
                    (status, stage, error, plan_id, job_id))


def commit_result(plan_id, job_id, original, result, *, needs_input=None):
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE", (plan_id,))
        row = cur.fetchone()
        if not row or fingerprint(row_to_plan(row)) != fingerprint(original):
            raise ValueError("生成期间行程已修改，本次结果未覆盖新版本，请重新生成")
        cur.execute("SELECT job_id,status FROM planning_jobs WHERE plan_id=%s FOR UPDATE", (plan_id,))
        job = cur.fetchone()
        if not job or job["job_id"] != job_id or job["status"] != "running":
            raise ValueError("生成任务已失效")
        cur.execute("""UPDATE travel_plans SET itinerary=%s,routes=%s,planning=%s,budget_items=%s,
            updated_at=UTC_TIMESTAMP() WHERE plan_id=%s""",
            tuple(json.dumps(compact_routes(result.get(k) or []) if k == "routes" else
                             result.get(k, [] if k != "planning" else {}), ensure_ascii=False)
                  for k in ("itinerary", "routes", "planning", "budget_items")) + (plan_id,))
        cur.execute("UPDATE planning_jobs SET status=%s,stage=%s,error=%s,updated_at=UTC_TIMESTAMP() WHERE plan_id=%s AND job_id=%s",
                    ('needs_input' if needs_input else 'completed', 'prepare_draft' if needs_input else 'completed', needs_input or '', plan_id, job_id))
        cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s", (plan_id,))


def write_review_changes(cursor, plan_id: str, result: dict, *, budget_only: bool = False) -> None:
    """Write the shared review columns while the caller holds the plan row lock."""
    from service.travel.planning import itinerary_for_storage

    columns, values = "budget=%s", (result["budget"],)
    if not budget_only:
        columns = "itinerary=%s,routes=%s,planning=%s,budget=%s"
        values = (json.dumps(itinerary_for_storage(result), ensure_ascii=False),
                  json.dumps(compact_routes(result["routes"]), ensure_ascii=False),
                  json.dumps(result["planning"], ensure_ascii=False), *values)
    cursor.execute(f"UPDATE travel_plans SET {columns},"
                   "updated_at=GREATEST(UTC_TIMESTAMP(),updated_at + INTERVAL 1 SECOND) WHERE plan_id=%s",
                   (*values, plan_id))


def save_review_changes(plan_id, original, result, *, budget_only: bool = False, skip_unchanged: bool = False,
                        checkpoint_id=None, response=None):
    """保存审核结果，续跑写入同时完成断点，避免重复提交。"""
    with transaction() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE', (plan_id,))
        row = cur.fetchone()
        current = row_to_plan(row) if row else None
        if current is None or fingerprint(current) != fingerprint(original):
            raise PlanConflict('行程已在其他页面修改，请重新读取后保存')
        if checkpoint_id is None and (budget_only and current["budget"] == result["budget"]
                                      or skip_unchanged and current == result):
            return
        write_review_changes(cur, plan_id, result, budget_only=budget_only)
        if checkpoint_id is not None:
            cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s", (plan_id,))
            saved = row_to_plan(cur.fetchone())
            response = {**response, "plan": saved, "plan_version": fingerprint(saved)}
            cur.execute("""UPDATE review_checkpoints SET status='completed', state_json=%s
                           WHERE checkpoint_id=%s AND status='running'""",
                        (json.dumps(response, ensure_ascii=False, default=str), checkpoint_id))
            if cur.rowcount != 1:
                raise PlanConflict("本次选择已失效，请检查行程后重试")
            return response
