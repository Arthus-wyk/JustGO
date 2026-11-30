"""以 MySQL 保存长期偏好、抽取任务与审核编辑留痕。"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Sequence
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from uuid import uuid4

from pymysql.err import ProgrammingError

from service.storage import travel_db
from service.storage.planning_jobs import transaction

_ACTOR = "VARBINARY(512) NOT NULL"
_PLAN = "VARBINARY(764) NOT NULL"
_SCENARIO = "VARCHAR(64) NOT NULL"
_STAMP = "DATETIME(6) NOT NULL"
_SCOPE = "actor_id=%s AND scenario_key=%s"
_PROJECTION = "memory_id,category,content,confidence,seen_count,last_seen_at"
_VECTORS = "memory_id,embedding_model,embedding_dim,embedding_json"
_VALID_LEASE = "job_id=%s AND status='running' AND lease_token=%s AND lease_expires_at>UTC_TIMESTAMP(6)"

_TABLES = {
    "memory_scope_versions": (
        {"actor_id": _ACTOR, "scenario_key": _SCENARIO,
         "version": "BIGINT UNSIGNED NOT NULL DEFAULT 0", "updated_at": _STAMP},
        {"PRIMARY": (True, ("actor_id", "scenario_key"))},
    ),
    "user_long_term_memories": (
        {"memory_id": "CHAR(32) NOT NULL", "actor_id": _ACTOR, "scenario_key": _SCENARIO,
         "party_tier": "VARCHAR(16) NOT NULL", "duration_tier": "VARCHAR(16) NOT NULL",
         "hotel_mode": "VARCHAR(16) NOT NULL", "category": "VARCHAR(64) NOT NULL",
         "content": "VARCHAR(255) NOT NULL", "confidence": "TINYINT UNSIGNED NOT NULL",
         "embedding_model": "VARCHAR(128) NOT NULL", "embedding_dim": "SMALLINT UNSIGNED NOT NULL",
         "embedding_json": "LONGTEXT NOT NULL", "source_plan_id": _PLAN,
         "source_message_id": "VARBINARY(128) NOT NULL", "seen_count": "INT UNSIGNED NOT NULL DEFAULT 1",
         "status": "VARCHAR(16) NOT NULL DEFAULT 'active'", "row_version": "BIGINT UNSIGNED NOT NULL DEFAULT 1",
         "last_seen_at": _STAMP, "created_at": _STAMP, "updated_at": _STAMP},
        {"PRIMARY": (True, ("memory_id",)),
         "idx_memory_scope_active": (False, ("actor_id", "scenario_key", "status", "category"))},
    ),
    "memory_extraction_jobs": (
        {"job_id": "CHAR(32) NOT NULL", "actor_id": _ACTOR, "plan_id": _PLAN,
         "conversation_id": "VARBINARY(128) NOT NULL", "message_id": "VARBINARY(128) NOT NULL",
         "scenario_key": _SCENARIO, "payload_json": "LONGTEXT NOT NULL", "status": "VARCHAR(16) NOT NULL",
         "lease_token": "VARBINARY(32) NULL", "lease_expires_at": "DATETIME(6) NULL",
         "attempts": "TINYINT UNSIGNED NOT NULL DEFAULT 0", "last_error": "TEXT NULL",
         "created_at": _STAMP, "updated_at": _STAMP},
        {"PRIMARY": (True, ("job_id",)),
         "uq_memory_job_msg": (True, ("actor_id", "plan_id", "conversation_id", "message_id")),
         "idx_memory_job_claim": (False, ("status", "lease_expires_at", "created_at")),
         "idx_memory_job_scope": (False, ("actor_id", "scenario_key", "status"))},
    ),
    "plan_manual_edit_logs": (
        {"event_id": "CHAR(32) NOT NULL", "actor_id": _ACTOR, "plan_id": _PLAN,
         "source": "VARCHAR(32) NOT NULL", "action": "VARCHAR(64) NOT NULL",
         "base_version": "CHAR(64) NOT NULL", "new_version": "CHAR(64) NOT NULL",
         "commit_ref": "VARCHAR(64) NULL", "scenario_key": _SCENARIO,
         "operations_json": "LONGTEXT NOT NULL", "diff_json": "LONGTEXT NOT NULL",
         "undone": "TINYINT(1) NOT NULL DEFAULT 0", "created_at": _STAMP},
        {"PRIMARY": (True, ("event_id",)),
         "idx_manual_edit_plan": (False, ("plan_id", "created_at")),
         "idx_manual_edit_commit": (False, ("actor_id", "commit_ref"))},
    ),
}


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _ensure_table(cursor, name: str, columns: dict, indexes: dict) -> None:
    # 旧表身份、列类型或唯一索引不兼容时显式失败，避免在业务请求中猜测如何迁移现有数据。
    definitions = [f"`{field}` {definition}" for field, definition in columns.items()]
    for index, (unique, fields) in indexes.items():
        prefix = "PRIMARY KEY" if index == "PRIMARY" else f"{'UNIQUE ' if unique else ''}KEY `{index}`"
        definitions.append(f"{prefix} ({', '.join(fields)})")
    cursor.execute(f"CREATE TABLE IF NOT EXISTS `{name}` ({', '.join(definitions)}) "
                   "ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
    cursor.execute("SHOW TABLE STATUS WHERE Name=%s", (name,))
    status = cursor.fetchone()
    if status["Engine"] != "InnoDB" or status["Collation"] != "utf8mb4_bin":
        raise RuntimeError(f"{name} 需要使用 InnoDB 和 utf8mb4_bin")
    cursor.execute(f"SHOW FULL COLUMNS FROM `{name}`")
    existing = {row["Field"]: row for row in cursor.fetchall()}
    for field, definition in columns.items():
        row = existing.get(field)
        required = " NOT NULL" in definition
        expected = definition.split(" NOT NULL" if required else " NULL", 1)[0].lower()
        actual = row["Type"].lower() if row else ""
        if expected != "tinyint(1)":
            actual = re.sub(r"^(tinyint|smallint|int|bigint)\(\d+\)", r"\1", actual)
        default = definition.split(" DEFAULT ", 1)[1].strip("'") if " DEFAULT " in definition else None
        if (not row or actual != expected or (row["Null"] == "NO") != required
                or row["Collation"] not in (None, "utf8mb4_bin") or row["Default"] != default):
            raise RuntimeError(f"{name}.{field} 与记忆存储列契约不一致")
    for field in existing.keys() - columns.keys():
        row = existing[field]
        if row["Null"] == "NO" and row["Default"] is None and "generated" not in row["Extra"].lower():
            raise RuntimeError(f"{name}.{field} 是记忆契约之外的必填列")
    cursor.execute(f"SHOW INDEX FROM `{name}`")
    actual_indexes = {}
    for row in cursor.fetchall():
        index = row["Key_name"]
        if index not in indexes:
            if not row["Non_unique"]:
                raise RuntimeError(f"{name} 存在额外唯一索引 {index}")
            continue
        if row["Sub_part"] is not None or bool(row["Non_unique"]) == indexes[index][0]:
            raise RuntimeError(f"{name}.{index} 与记忆存储索引契约不一致")
        actual_indexes.setdefault(index, {})[row["Seq_in_index"]] = row["Column_name"]
    for index, (_, fields) in indexes.items():
        if tuple(value for _, value in sorted(actual_indexes.get(index, {}).items())) != fields:
            raise RuntimeError(f"{name}.{index} 与记忆存储索引契约不一致")


@lru_cache(maxsize=1)
def ensure_schema() -> None:
    """在已配置的旅行数据库中按需初始化增量表。"""
    with travel_db.connect(database=travel_db.DB_NAME) as conn, conn.cursor() as cursor:
        for name, (columns, indexes) in _TABLES.items():
            _ensure_table(cursor, name, columns, indexes)


@contextmanager
def _write_cursor():
    ensure_schema()
    with transaction() as conn, conn.cursor() as cursor:
        yield cursor


def _read(query: str, args: tuple, timeout: float | None = None) -> list[dict]:
    try:
        with travel_db.connect(database=travel_db.DB_NAME, timeout=timeout) as conn, conn.cursor() as cursor:
            cursor.execute(query, args)
            return list(cursor.fetchall())
    except ProgrammingError as exc:
        # 读开关可以先于写开关启用。缺少可选表等同尚无偏好，读路径不会触发 DDL。
        if exc.args[0] != 1146:
            raise
        return []


def _scope(job: dict) -> tuple:
    return job["actor_id"], job["scenario_key"]


def _lease(job: dict) -> tuple:
    return job["job_id"], job["lease_token"]


def _vectors(rows: list[dict]) -> list[dict]:
    for row in rows:
        try:
            row["embedding_json"] = json.loads(row["embedding_json"])
        except (TypeError, ValueError):
            # 历史损坏的向量仍可按正文和类目召回，不参与相似度计算。
            row["embedding_json"] = None
    return rows


class _WriteConflict(RuntimeError):
    """租约、作用域或记录版本与提交时的快照不同。"""


def _apply(cursor, job: dict, mutation: dict) -> None:
    decision = mutation["decision"]
    memory_id = mutation["memory_id"]
    if decision in {"ADD", "UPDATE"}:
        vector = (mutation["embedding_model"], mutation["embedding_dim"], _json(mutation["embedding_json"]))
    if decision == "ADD":
        cursor.execute("""INSERT INTO user_long_term_memories
            (memory_id,actor_id,scenario_key,party_tier,duration_tier,hotel_mode,category,content,confidence,
             embedding_model,embedding_dim,embedding_json,source_plan_id,source_message_id,
             last_seen_at,created_at,updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                       (memory_id, *_scope(job), *job["scenario_key"].split(":"), mutation["category"],
                        mutation["content"], mutation["confidence"], *vector, job["plan_id"], job["message_id"]))
        return
    if decision == "UPDATE":
        fields = "content=%s,confidence=%s,embedding_model=%s,embedding_dim=%s,embedding_json=%s,"
        values = (mutation["content"], mutation["confidence"], *vector)
    elif decision == "NOOP":
        fields, values = "", ()
    else:
        raise ValueError("未知记忆变更类型")
    cursor.execute(f"""UPDATE user_long_term_memories
        SET {fields} seen_count=seen_count+1,row_version=row_version+1,
            last_seen_at=UTC_TIMESTAMP(6),updated_at=UTC_TIMESTAMP(6)
        WHERE memory_id=%s AND {_SCOPE} AND status='active' AND row_version=%s""",
                   (*values, memory_id, *_scope(job), mutation["row_version"]))
    if cursor.rowcount != 1:
        raise _WriteConflict()


def _lock_edit_ref(cursor, actor_id: str, plan_id: str, commit_ref: str) -> None:
    # 审计发生在业务提交后，原编辑和撤回可能倒序到达。按精确回执共享短锁，并在事务完成后随连接释放。
    key = "travel:edit:" + sha256(_json((actor_id, plan_id, commit_ref)).encode()).hexdigest()[:52]
    cursor.execute("SELECT GET_LOCK(%s, 1) AS acquired", (key,))
    if cursor.fetchone()["acquired"] != 1:
        raise TimeoutError("编辑留痕回执锁超时")


def _mark_undone(cursor, actor_id: str, plan_id: str, commit_ref: str) -> bool:
    cursor.execute("""UPDATE plan_manual_edit_logs SET undone=1
        WHERE actor_id=%s AND plan_id=%s AND commit_ref=%s AND source<>'review_undo' AND undone=0""",
                   (actor_id, plan_id, commit_ref))
    return cursor.rowcount > 0


class MySQLMemoryStore:
    """短事务领取和提交，抽取及向量 I/O 由 Worker 在事务外完成。"""

    def __init__(self, *, lease_seconds: int = 60):
        if lease_seconds <= 0:
            raise ValueError("记忆任务租约必须大于零")
        self.lease_seconds = lease_seconds

    def enqueue(self, actor: str, plan_id: str, conversation_id: str, message_id: str,
                scenario_key: str, payload: dict) -> bool:
        """已完成的重复对话消息只对应一个抽取任务。"""
        with _write_cursor() as cursor:
            cursor.execute("""INSERT INTO memory_scope_versions (actor_id,scenario_key,updated_at)
                VALUES (%s,%s,UTC_TIMESTAMP(6)) ON DUPLICATE KEY UPDATE version=version""", (actor, scenario_key))
            cursor.execute("""INSERT INTO memory_extraction_jobs
                (job_id,actor_id,plan_id,conversation_id,message_id,scenario_key,payload_json,status,created_at,updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'queued',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE job_id=job_id""",
                           (uuid4().hex, actor, plan_id, conversation_id, message_id, scenario_key, _json(payload)))
            return cursor.rowcount == 1

    def claim(self) -> dict | None:
        """先锁作用域，再领取其中单个任务，避免两个 Worker 各自锁到同场景的不同任务。"""
        with _write_cursor() as cursor:
            # 先用非锁定读找待处理作用域，避免 ORDER BY 扫描时锁住其他用户的大量作用域。
            cursor.execute("""SELECT j.actor_id,j.scenario_key FROM memory_extraction_jobs j
                WHERE (j.status='queued' OR (j.status='running' AND j.lease_expires_at<=UTC_TIMESTAMP(6)))
                AND NOT EXISTS (SELECT 1 FROM memory_extraction_jobs active
                    WHERE active.actor_id=j.actor_id AND active.scenario_key=j.scenario_key
                    AND active.status='running' AND active.lease_expires_at>UTC_TIMESTAMP(6))
                GROUP BY j.actor_id,j.scenario_key
                ORDER BY MIN(j.created_at),j.actor_id,j.scenario_key LIMIT 32""")
            row = None
            for scope in cursor.fetchall():
                row = self._claimable_job(cursor, _scope(scope))
                if row is not None:
                    break
            if row is None:
                return None
            token = uuid4().hex
            cursor.execute("""UPDATE memory_extraction_jobs SET status='running',lease_token=%s,
                lease_expires_at=DATE_ADD(UTC_TIMESTAMP(6),INTERVAL %s SECOND),
                attempts=LEAST(attempts+1,255),last_error=NULL,updated_at=UTC_TIMESTAMP(6) WHERE job_id=%s""",
                           (token, self.lease_seconds, row["job_id"]))
        ids = {key: row[key].decode() for key in ("actor_id", "plan_id", "conversation_id", "message_id")}
        return {**ids, "job_id": row["job_id"], "scenario_key": row["scenario_key"],
                "payload": json.loads(row["payload_json"]), "lease_token": token}

    @staticmethod
    def _claimable_job(cursor, scope: tuple) -> dict | None:
        cursor.execute(f"SELECT version FROM memory_scope_versions WHERE {_SCOPE} FOR UPDATE SKIP LOCKED", scope)
        if cursor.fetchone() is None:
            return None
        # 预选快照可能已过期，必须持有作用域锁，用当前读确认没有活跃租约。
        cursor.execute(f"""SELECT job_id FROM memory_extraction_jobs WHERE {_SCOPE}
            AND status='running' AND lease_expires_at>UTC_TIMESTAMP(6) LIMIT 1 FOR UPDATE""", scope)
        if cursor.fetchone() is not None:
            return None
        cursor.execute(f"""SELECT * FROM memory_extraction_jobs WHERE {_SCOPE}
            AND (status='queued' OR (status='running' AND lease_expires_at<=UTC_TIMESTAMP(6)))
            ORDER BY created_at,job_id LIMIT 1 FOR UPDATE SKIP LOCKED""", scope)
        return cursor.fetchone()

    def renew(self, job: dict) -> bool:
        with _write_cursor() as cursor:
            cursor.execute(f"""UPDATE memory_extraction_jobs
                SET lease_expires_at=DATE_ADD(UTC_TIMESTAMP(6),INTERVAL %s SECOND),updated_at=UTC_TIMESTAMP(6)
                WHERE {_VALID_LEASE}""", (self.lease_seconds, *_lease(job)))
            return cursor.rowcount == 1

    def snapshot(self, job: dict) -> tuple[int, list[dict]]:
        """用一个一致读同时取得版本和向量，返回前释放连接。"""
        rows = _read("""SELECT s.version,m.memory_id,m.category,m.content,m.confidence,m.embedding_model,
                    m.embedding_dim,m.embedding_json,m.row_version
                FROM memory_scope_versions s LEFT JOIN user_long_term_memories m
                    ON m.actor_id=s.actor_id AND m.scenario_key=s.scenario_key AND m.status='active'
                WHERE s.actor_id=%s AND s.scenario_key=%s""", _scope(job))
        version = rows[0]["version"] if rows else 0
        memories = [{key: value for key, value in row.items() if key != "version"}
                    for row in rows if row["memory_id"] is not None]
        return version, _vectors(memories)

    def commit(self, job: dict, base_version: int, mutations: Sequence[dict]) -> bool:
        """整批原子提交。返回 False 时，调用方可重读快照或确认租约已丢失。"""
        try:
            with _write_cursor() as cursor:
                cursor.execute(f"SELECT version FROM memory_scope_versions WHERE {_SCOPE} FOR UPDATE", _scope(job))
                scope = cursor.fetchone()
                if scope is None or scope["version"] != base_version:
                    return False
                cursor.execute(f"""SELECT job_id FROM memory_extraction_jobs
                    WHERE {_VALID_LEASE} AND {_SCOPE} FOR UPDATE""", (*_lease(job), *_scope(job)))
                if cursor.fetchone() is None:
                    return False
                for mutation in mutations:
                    _apply(cursor, job, mutation)
                if mutations:
                    cursor.execute(f"""UPDATE memory_scope_versions SET version=version+1,updated_at=UTC_TIMESTAMP(6)
                        WHERE {_SCOPE}""", _scope(job))
                if not self._finish(cursor, job, "completed", None):
                    raise _WriteConflict()
                return True
        except _WriteConflict:
            return False

    def fail(self, job: dict, error: str) -> bool:
        """记录调用方提供的脱敏错误码，旧租约不可覆盖后继 Worker。"""
        with _write_cursor() as cursor:
            return self._finish(cursor, job, "failed", error[:100])

    @staticmethod
    def _finish(cursor, job: dict, status: str, error: str | None) -> bool:
        cursor.execute(f"""UPDATE memory_extraction_jobs
            SET status=%s,last_error=%s,lease_token=NULL,lease_expires_at=NULL,updated_at=UTC_TIMESTAMP(6)
            WHERE {_VALID_LEASE}""", (status, error, *_lease(job)))
        return cursor.rowcount == 1

    def read_version(self, actor: str, scenario_key: str, *, timeout: float) -> int:
        rows = _read(f"""SELECT /*+ MAX_EXECUTION_TIME(%s) */ version FROM memory_scope_versions WHERE {_SCOPE}""",
                     (max(1, int(timeout * 1000)), actor, scenario_key), timeout)
        return rows[0]["version"] if rows else 0

    def read_candidates(self, actor: str, scenario_key: str, categories: Collection[str], *,
                        timeout: float) -> tuple[int, list[dict]]:
        """只返回类目、正文和排序所需元数据，版本与候选共用同一 SQL 快照。"""
        if not categories:
            return self.read_version(actor, scenario_key, timeout=timeout), []
        placeholders = ",".join(["%s"] * len(categories))
        rows = _read(f"""SELECT /*+ MAX_EXECUTION_TIME(%s) */ s.version,{_PROJECTION}
                FROM memory_scope_versions s LEFT JOIN user_long_term_memories m
                    ON m.actor_id=s.actor_id AND m.scenario_key=s.scenario_key AND m.status='active'
                    AND m.category IN ({placeholders}) WHERE s.actor_id=%s AND s.scenario_key=%s""",
                     (max(1, int(timeout * 1000)), *sorted(categories), actor, scenario_key), timeout)
        version = rows[0]["version"] if rows else 0
        return version, [{key: value for key, value in row.items() if key != "version"}
                         for row in rows if row["memory_id"] is not None]

    def read_vectors(self, actor: str, scenario_key: str, memory_ids: Sequence[str], *,
                     timeout: float) -> list[dict]:
        """仅在 Review 超量重排时读取候选向量。"""
        if not memory_ids:
            return []
        placeholders = ",".join(["%s"] * len(memory_ids))
        return _vectors(_read(f"""SELECT /*+ MAX_EXECUTION_TIME(%s) */ {_VECTORS} FROM user_long_term_memories
            WHERE {_SCOPE} AND status='active' AND memory_id IN ({placeholders})""",
                              (max(1, int(timeout * 1000)), actor, scenario_key, *memory_ids), timeout))

    def log_edit(self, *, actor_id: str, plan_id: str, source: str, action: str, base_version: str,
                 new_version: str, commit_ref: str | None, scenario_key: str, operations: list, diff: dict,
                 event_id: str | None = None) -> None:
        """按指定事件 ID 幂等留痕，撤回事件和对应标记在同一个事务内写入。"""
        with _write_cursor() as cursor:
            undo = source == "review_undo"
            undone = False
            if commit_ref:
                _lock_edit_ref(cursor, actor_id, plan_id, commit_ref)
                if not undo:
                    cursor.execute("""SELECT 1 FROM plan_manual_edit_logs
                        WHERE actor_id=%s AND plan_id=%s AND commit_ref=%s AND source='review_undo' LIMIT 1""",
                                   (actor_id, plan_id, commit_ref))
                    undone = cursor.fetchone() is not None
            cursor.execute("""INSERT INTO plan_manual_edit_logs
                (event_id,actor_id,plan_id,source,action,base_version,new_version,commit_ref,scenario_key,
                 operations_json,diff_json,undone,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE event_id=event_id""",
                           (event_id or uuid4().hex, actor_id, plan_id, source, action, base_version, new_version,
                            commit_ref, scenario_key, _json(operations), _json(diff), undone))
            if commit_ref and undo:
                _mark_undone(cursor, actor_id, plan_id, commit_ref)

    def mark_undone(self, actor: str, plan_id: str, commit_ref: str) -> bool:
        with _write_cursor() as cursor:
            _lock_edit_ref(cursor, actor, plan_id, commit_ref)
            return _mark_undone(cursor, actor, plan_id, commit_ref)
