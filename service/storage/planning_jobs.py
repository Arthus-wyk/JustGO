"""Persistent generation jobs and atomic compare-before-commit on the plan row."""
import json
import logging
import time
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from uuid import uuid4
from service.storage.travel_db import compact_routes, connect, ensure_schema, row_to_plan

logger = logging.getLogger(__name__)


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


def generation_input_hash(plan, payload, memory_actor_id=None):
    inputs = {"plan": plan, "payload": payload}
    if memory_actor_id is not None:
        inputs["memory_actor_id"] = memory_actor_id
    return fingerprint(inputs)


class PlanConflict(ValueError):
    pass


class LeaseLost(RuntimeError):
    """The worker no longer owns this generation job."""


@lru_cache(maxsize=1)
def ensure_jobs():
    ensure_schema()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS planning_jobs (
            plan_id VARCHAR(191) PRIMARY KEY, job_id CHAR(32) NOT NULL,
            input_hash CHAR(64) NOT NULL, status VARCHAR(20) NOT NULL,
            stage VARCHAR(80) NOT NULL, error TEXT NOT NULL,
            created_at DATETIME NULL,
            updated_at DATETIME NOT NULL) CHARACTER SET utf8mb4""")
        try:
            cur.execute("ALTER TABLE planning_jobs ADD COLUMN created_at DATETIME NULL")
        except Exception as exc:
            if "duplicate" not in str(exc).lower() and "1060" not in str(exc):
                raise
        # 历史任务默认属于手动图。自动重试参数单独保存，不延长文字或图片的保留时间。
        for field, definition in (
            ("mode", "VARCHAR(16) NOT NULL DEFAULT 'manual'"),
            ("warning", "TEXT NULL"),
            ("auto_request_json", "JSON NULL"),
        ):
            cur.execute(f"SHOW COLUMNS FROM planning_jobs LIKE '{field}'")
            if cur.fetchone() is None:
                try:
                    cur.execute(f"ALTER TABLE planning_jobs ADD COLUMN {field} {definition}")
                except Exception as exc:
                    if not exc.args or exc.args[0] != 1060:
                        raise
        cur.execute("""CREATE TABLE IF NOT EXISTS planning_job_checkpoints (
            plan_id VARCHAR(191) PRIMARY KEY, input_hash CHAR(64) NOT NULL,
            state_json LONGTEXT NOT NULL, updated_at DATETIME NOT NULL
        ) CHARACTER SET utf8mb4""")
        cur.execute("""CREATE TABLE IF NOT EXISTS planning_job_leases (
            plan_id VARCHAR(191) PRIMARY KEY, job_id CHAR(32) NOT NULL,
            plan_json LONGTEXT NOT NULL, payload_json LONGTEXT NOT NULL,
            retry_requested BOOLEAN NOT NULL, worker_id CHAR(32) NULL,
            lease_version BIGINT NOT NULL DEFAULT 0, lease_expires_at DATETIME NULL,
            trace_context TEXT NULL, memory_actor_id VARCHAR(128) NULL,
            INDEX idx_lease_expiry (lease_expires_at)
        ) CHARACTER SET utf8mb4""")
        cur.execute("SHOW COLUMNS FROM planning_job_leases LIKE 'memory_actor_id'")
        if cur.fetchone() is None:
            try:
                cur.execute("ALTER TABLE planning_job_leases ADD COLUMN memory_actor_id VARCHAR(128) NULL")
            except Exception as exc:
                if not exc.args or exc.args[0] != 1060:
                    raise
        try:
            cur.execute("SHOW COLUMNS FROM planning_job_leases LIKE 'trace_context'")
            if cur.fetchone() is None:
                cur.execute("ALTER TABLE planning_job_leases ADD COLUMN trace_context TEXT NULL")
        except Exception:
            logger.warning("Unable to enable persistent observability context")


def _save_trace_context(cur, plan_id, job_id):
    """Store trace context atomically with the lease without failing job creation."""
    saved = False
    try:
        from observability.context import create_trace_context
        carrier = create_trace_context()
        cur.execute("SAVEPOINT observability_context")
        saved = True
        cur.execute("UPDATE planning_job_leases SET trace_context=%s WHERE plan_id=%s AND job_id=%s",
                    (json.dumps({'job_id': job_id, 'carrier': carrier, 'queued_at': time.time()}), plan_id, job_id))
        cur.execute("RELEASE SAVEPOINT observability_context")
    except Exception:
        if saved:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT observability_context")
            except Exception:
                pass
        logger.warning("Unable to persist observability context")


def _utc_iso(value):
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return None
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    return text if text.endswith("Z") or "+" in text[10:] else f"{text}Z"


def read_checkpoint(plan_id, input_hash):
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT state_json FROM planning_job_checkpoints WHERE plan_id=%s AND input_hash=%s", (plan_id, input_hash))
        row = cur.fetchone()
        return json.loads(row["state_json"]) if row else None


def _assert_lease(cur, plan_id, job_id, lease):
    cur.execute("""SELECT l.lease_version FROM planning_jobs j JOIN planning_job_leases l
        ON l.plan_id=j.plan_id AND l.job_id=j.job_id WHERE j.plan_id=%s AND j.job_id=%s
        AND j.status='running' AND l.worker_id=%s AND l.lease_version=%s
        AND l.lease_expires_at>UTC_TIMESTAMP() FOR UPDATE""",
        (plan_id, job_id, lease['worker_id'], lease['lease_version']))
    if cur.fetchone() is None:
        raise LeaseLost('生成任务租约已失效')


def save_checkpoint(plan_id, input_hash, state, *, job_id=None, lease=None):
    with transaction() as conn, conn.cursor() as cur:
        if lease is not None:
            _assert_lease(cur, plan_id, job_id, lease)
        cur.execute("""INSERT INTO planning_job_checkpoints VALUES (%s,%s,%s,UTC_TIMESTAMP())
            ON DUPLICATE KEY UPDATE input_hash=VALUES(input_hash),state_json=VALUES(state_json),updated_at=UTC_TIMESTAMP()""",
            (plan_id, input_hash, json.dumps(state, ensure_ascii=False, default=str)))


def recover_jobs():
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE planning_jobs j LEFT JOIN planning_job_leases l ON l.plan_id=j.plan_id AND l.job_id=j.job_id
                    SET j.status='failed', j.error=%s WHERE j.status IN ('queued','running') AND l.job_id IS NULL""",
                    ("服务重启中断了生成，请重新生成；原行程已保留。",))


def read_job(plan_id):
    ensure_jobs()
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM planning_jobs WHERE plan_id=%s", (plan_id,))
        row = cur.fetchone()
        if row:
            row.pop("auto_request_json", None)
            updated = _utc_iso(row.get("updated_at")) or ""
            row["updated_at"] = updated
            row["created_at"] = _utc_iso(row.get("created_at")) or updated
        return row


def create_job(plan_id, payload, *, retry=False, memory_actor_id=None):
    ensure_jobs()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE", (plan_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Plan not found")
        plan = row_to_plan(row)
        cur.execute("SELECT * FROM planning_jobs WHERE plan_id=%s FOR UPDATE", (plan_id,))
        previous = cur.fetchone()
        mode = payload.get("mode", "manual")
        if retry and previous and previous.get("mode", "manual") != mode:
            raise ValueError("请使用原模式重试，切换模式时请发起新生成")
        if retry and previous and previous.get("mode", "manual") == mode == "xhs_auto":
            saved_request = previous.get("auto_request_json")
            if saved_request:
                payload = json.loads(saved_request)
        digest = generation_input_hash(plan, payload, memory_actor_id)
        if previous and previous["status"] in {"queued", "running"}:
            if previous["input_hash"] != digest:
                raise ValueError("该行程正在生成，请等待当前任务结束后重新提交")
            return previous["job_id"], None
        if retry:
            cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s AND input_hash<>%s", (plan_id, digest))
        else:
            cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s", (plan_id,))
        job_id = uuid4().hex
        cur.execute("""INSERT INTO planning_jobs
            (plan_id,job_id,input_hash,status,stage,error,created_at,updated_at,mode,warning,auto_request_json)
            VALUES (%s,%s,%s,'queued','queued','',UTC_TIMESTAMP(),UTC_TIMESTAMP(),%s,NULL,%s)
            ON DUPLICATE KEY UPDATE job_id=VALUES(job_id), input_hash=VALUES(input_hash),
            status='queued',stage='queued',error='', mode=VALUES(mode),warning=NULL,
            auto_request_json=VALUES(auto_request_json),
            created_at=UTC_TIMESTAMP(),updated_at=UTC_TIMESTAMP()""",
                    (plan_id, job_id, digest, mode,
                     json.dumps(payload, ensure_ascii=False) if mode == "xhs_auto" else None))
        cur.execute("""INSERT INTO planning_job_leases
            (plan_id,job_id,plan_json,payload_json,retry_requested,worker_id,lease_version,lease_expires_at,memory_actor_id)
            VALUES (%s,%s,%s,%s,%s,NULL,0,NULL,%s) ON DUPLICATE KEY UPDATE
            job_id=VALUES(job_id),plan_json=VALUES(plan_json),payload_json=VALUES(payload_json),
            retry_requested=VALUES(retry_requested),worker_id=NULL,lease_version=0,lease_expires_at=NULL,
            memory_actor_id=VALUES(memory_actor_id)""",
            (plan_id, job_id, json.dumps(plan, ensure_ascii=False, default=str),
             json.dumps(payload, ensure_ascii=False), retry, memory_actor_id))
        _save_trace_context(cur, plan_id, job_id)
        return job_id, plan


def update_job(plan_id, job_id, status, stage, error="", *, lease=None):
    with transaction() as conn, conn.cursor() as cur:
        if lease is not None:
            _assert_lease(cur, plan_id, job_id, lease)
        cur.execute("UPDATE planning_jobs SET status=%s,stage=%s,error=%s,updated_at=UTC_TIMESTAMP() WHERE plan_id=%s AND job_id=%s",
                    (status, stage, error, plan_id, job_id))
        if lease is not None and status in {'failed', 'needs_input'}:
            cur.execute("DELETE FROM planning_job_leases WHERE plan_id=%s AND job_id=%s", (plan_id, job_id))


def commit_result(plan_id, job_id, original, result, *, needs_input=None, lease=None):
    regenerate = bool(original.get("itinerary")) and not needs_input
    if regenerate:
        from service.storage.review_checkpoints import ensure_review_checkpoints
        ensure_review_checkpoints()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE", (plan_id,))
        row = cur.fetchone()
        if not row or fingerprint(row_to_plan(row)) != fingerprint(original):
            raise ValueError("生成期间行程已修改，本次结果未覆盖新版本，请重新生成")
        cur.execute("SELECT job_id,status FROM planning_jobs WHERE plan_id=%s FOR UPDATE", (plan_id,))
        job = cur.fetchone()
        if not job or job["job_id"] != job_id or job["status"] != "running":
            raise ValueError("生成任务已失效")
        if lease is not None:
            _assert_lease(cur, plan_id, job_id, lease)
        planning = dict(result.get("planning") or {})
        if regenerate:
            # 成功覆盖时同时清理旧预算明细和审核状态，顶层预算上限不在此 UPDATE 中。
            planning.update(stage="review", purchases=[])
            planning.pop("roadbook", None)
            cur.execute("DELETE FROM review_checkpoints WHERE plan_id=%s AND status IN ('undo_ready','paused')",
                        (plan_id,))
        result = {**result, "planning": planning, **({"budget_items": []} if regenerate else {})}
        cur.execute("""UPDATE travel_plans SET itinerary=%s,routes=%s,planning=%s,budget_items=%s,pace=%s,
            updated_at=UTC_TIMESTAMP() WHERE plan_id=%s""",
            tuple(json.dumps(compact_routes(result.get(k) or []) if k == "routes" else
                             result.get(k, [] if k != "planning" else {}), ensure_ascii=False)
                  for k in ("itinerary", "routes", "planning", "budget_items"))
                    + (result.get("pace", original["pace"]), plan_id))
        warnings = planning.get("generation_warnings") or []
        warning = "；".join(warnings) if not needs_input else None
        cur.execute("UPDATE planning_jobs SET status=%s,stage=%s,error=%s,warning=%s,updated_at=UTC_TIMESTAMP() WHERE plan_id=%s AND job_id=%s",
                    ('needs_input' if needs_input else 'completed', 'prepare_draft' if needs_input else 'completed', needs_input or '', warning, plan_id, job_id))
        cur.execute("DELETE FROM planning_job_checkpoints WHERE plan_id=%s", (plan_id,))
        if lease is not None:
            cur.execute("DELETE FROM planning_job_leases WHERE plan_id=%s AND job_id=%s", (plan_id, job_id))


def claim_job(worker_id, lease_seconds=30):
    ensure_jobs()
    with transaction() as conn, conn.cursor() as cur:
        cur.execute("""SELECT l.*
            FROM planning_jobs j JOIN planning_job_leases l ON l.plan_id=j.plan_id AND l.job_id=j.job_id
            WHERE j.status='queued' OR (j.status='running' AND l.lease_expires_at<=UTC_TIMESTAMP())
            ORDER BY j.updated_at LIMIT 1 FOR UPDATE""")
        row = cur.fetchone()
        if row is None:
            return None
        version = row['lease_version'] + 1
        cur.execute("""UPDATE planning_job_leases SET worker_id=%s,lease_version=%s,
            lease_expires_at=DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND) WHERE plan_id=%s AND job_id=%s""",
            (worker_id, version, lease_seconds, row['plan_id'], row['job_id']))
        cur.execute("UPDATE planning_jobs SET status='running',updated_at=UTC_TIMESTAMP() WHERE plan_id=%s AND job_id=%s",
                    (row['plan_id'], row['job_id']))
        try:
            stored_trace = json.loads(row.get('trace_context') or '{}')
            matching = isinstance(stored_trace, dict) and stored_trace.get('job_id') == row['job_id']
            carrier = stored_trace.get('carrier', {}) if matching else {}
            queued_at = stored_trace.get('queued_at') if matching else None
            if not isinstance(carrier, dict):
                carrier = {}
        except (TypeError, ValueError):
            carrier = {}
            queued_at = None
        return {'plan_id': row['plan_id'], 'job_id': row['job_id'], 'worker_id': worker_id,
                'lease_version': version, 'plan': json.loads(row['plan_json']),
                'payload': json.loads(row['payload_json']), 'retry': bool(row['retry_requested']),
                'memory_actor_id': row.get('memory_actor_id'),
                'trace_context': carrier, 'trace_queued_at': queued_at}


def renew_lease(lease, lease_seconds=30):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE planning_job_leases SET lease_expires_at=DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND)
            WHERE plan_id=%s AND job_id=%s AND worker_id=%s AND lease_version=%s
            AND lease_expires_at>UTC_TIMESTAMP()""", (lease_seconds, lease['plan_id'], lease['job_id'],
            lease['worker_id'], lease['lease_version']))
        return cur.rowcount == 1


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
                        checkpoint_id=None, response=None, return_snapshot: bool = False):
    """保存审核结果，续跑写入同时完成断点，避免重复提交。"""
    with transaction() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM travel_plans WHERE plan_id=%s FOR UPDATE', (plan_id,))
        row = cur.fetchone()
        current = row_to_plan(row) if row else None
        if current is None or fingerprint(current) != fingerprint(original):
            raise PlanConflict('行程已在其他页面修改，请重新读取后保存')
        if checkpoint_id is None and (budget_only and current["budget"] == result["budget"]
                                      or skip_unchanged and current == result):
            return current if return_snapshot else None
        write_review_changes(cur, plan_id, result, budget_only=budget_only)
        if checkpoint_id is not None or return_snapshot:
            cur.execute("SELECT * FROM travel_plans WHERE plan_id=%s", (plan_id,))
            saved = row_to_plan(cur.fetchone())
        if checkpoint_id is not None:
            response = {**response, "plan": saved, "plan_version": fingerprint(saved)}
            cur.execute("""UPDATE review_checkpoints SET status='completed', state_json=%s
                           WHERE checkpoint_id=%s AND status='running'""",
                        (json.dumps(response, ensure_ascii=False, default=str), checkpoint_id))
            if cur.rowcount != 1:
                raise PlanConflict("本次选择已失效，请检查行程后重试")
            return response
        if return_snapshot:
            return saved
