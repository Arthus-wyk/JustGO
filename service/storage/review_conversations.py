"""MySQL persistence for review dialogue, distinct from plan edit receipts."""

import json
from contextlib import contextmanager
from functools import lru_cache

from service.storage.planning_jobs import transaction
from service.storage.travel_db import ensure_schema

_KEY = "actor_id=%s AND plan_id=%s AND conversation_id=%s"
_RUN_LEASE_SECONDS = 240
_KEY_COLUMNS = """
    actor_id VARBINARY(512) NOT NULL,
    plan_id VARBINARY(764) NOT NULL,
    conversation_id VARBINARY(128) NOT NULL
"""


class ReviewRunConflict(ValueError):
    def __init__(self):
        super().__init__('REVIEW_RUN_CONFLICT')


@lru_cache(maxsize=1)
def ensure_review_conversations() -> None:
    ensure_schema()
    with transaction() as conn, conn.cursor() as cursor:
        # Byte comparisons preserve SQLite's case-sensitive application IDs.
        cursor.execute(f"""CREATE TABLE IF NOT EXISTS review_conversation_turns (
            id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            {_KEY_COLUMNS}, message_id VARBINARY(128) NOT NULL,
            request_digest CHAR(64) NOT NULL,
            user_text LONGTEXT NOT NULL, assistant_text LONGTEXT NOT NULL,
            context_json LONGTEXT NOT NULL, reply_json LONGTEXT NOT NULL,
            created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            UNIQUE KEY uq_review_message (actor_id, plan_id, conversation_id, message_id),
            KEY idx_review_turns (actor_id, plan_id, conversation_id, id)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""")
        cursor.execute(f"""CREATE TABLE IF NOT EXISTS review_waiting_runs (
            {_KEY_COLUMNS}, run_id VARBINARY(128) NOT NULL,
            lease_token VARBINARY(32) NOT NULL, status VARCHAR(16) NOT NULL, expires DOUBLE NOT NULL,
            state_json LONGTEXT NOT NULL, reply_json LONGTEXT NOT NULL,
            PRIMARY KEY (actor_id, plan_id, conversation_id)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""")


@lru_cache(maxsize=1)
def ensure_review_conversation_summaries() -> None:
    """旧会话保留全部轮次，首次启用摘要时单独创建增量表。"""
    ensure_review_conversations()
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute(f"""CREATE TABLE IF NOT EXISTS review_conversation_summaries (
            {_KEY_COLUMNS}, summarized_up_to_turn_id BIGINT UNSIGNED NOT NULL DEFAULT 0,
            summary_json LONGTEXT NOT NULL,
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            PRIMARY KEY (actor_id, plan_id, conversation_id)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""")


@contextmanager
def _cursor():
    ensure_review_conversations()
    with transaction() as conn, conn.cursor() as cursor:
        yield cursor


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _decode_id(value) -> str:
    return value.decode('utf-8') if isinstance(value, (bytes, bytearray)) else str(value)


def _locked_run(cursor, key):
    cursor.execute(f"""SELECT run_id, lease_token, status, expires <= UNIX_TIMESTAMP() AS expired, state_json, reply_json
                       FROM review_waiting_runs WHERE {_KEY} FOR UPDATE""", key)
    return cursor.fetchone()


def _find_reply(cursor, key, message_id):
    cursor.execute(f"""SELECT request_digest, reply_json FROM review_conversation_turns
                       WHERE {_KEY} AND message_id=%s""", (*key, message_id))
    row = cursor.fetchone()
    return (row['request_digest'], json.loads(row['reply_json'])) if row else None


def _save_locked_run(cursor, key, lease_token, expires, reply, state):
    row = _locked_run(cursor, key)
    if row is None or row['lease_token'] != lease_token.encode('ascii') or row['status'] != 'running' or row['expired']:
        raise ReviewRunConflict()
    cursor.execute(f"""UPDATE review_waiting_runs SET status=%s, expires=%s, state_json=%s, reply_json=%s
                       WHERE {_KEY}""", (reply['status'], expires or 0, _json(state), _json(reply), *key))


class MySQLReviewStore:
    def find_reply(self, key, message_id):
        with _cursor() as cursor:
            return _find_reply(cursor, key, message_id)

    def recent(self, key, limit=8, after_id=0, *, oldest=False):
        """按会话水位筛选并按时间排列；摘要只需查最老的一小批。"""
        direction = "ASC" if oldest or limit is None else "DESC"
        limit_sql = "LIMIT %s" if limit is not None else ""
        args = (*key, after_id, limit) if limit is not None else (*key, after_id)
        with _cursor() as cursor:
            cursor.execute(f"""SELECT id, user_text, assistant_text, context_json FROM review_conversation_turns
                               WHERE {_KEY} AND id > %s ORDER BY id {direction} {limit_sql}""", args)
            rows = cursor.fetchall()
            if direction == "DESC":
                rows = reversed(rows)
            return [(row['user_text'], row['assistant_text'], json.loads(row['context_json']), row['id'])
                    for row in rows]

    def list_turns(self, key, limit=50):
        """按时间顺序返回指定会话的历史问答轮次，供前端恢复完整对话。"""
        with _cursor() as cursor:
            cursor.execute(f"""SELECT message_id, user_text, reply_json FROM review_conversation_turns
                               WHERE {_KEY} ORDER BY id DESC LIMIT %s""", (*key, limit))
            rows = list(reversed(cursor.fetchall()))
            return [{"id": _decode_id(row['message_id']), "text": row['user_text'],
                     "reply": json.loads(row['reply_json'])} for row in rows]

    def latest_conversation_id(self, actor_id, plan_id):
        """定位该行程最近一次有效对话，支持跨标签页或刷新后自动续接。"""
        with _cursor() as cursor:
            cursor.execute("""SELECT conversation_id FROM review_conversation_turns
                              WHERE actor_id=%s AND plan_id=%s ORDER BY id DESC LIMIT 1""",
                           (actor_id, plan_id))
            row = cursor.fetchone()
            if row:
                return _decode_id(row['conversation_id'])
            cursor.execute("""SELECT conversation_id FROM review_waiting_runs
                              WHERE actor_id=%s AND plan_id=%s LIMIT 1""",
                           (actor_id, plan_id))
            row = cursor.fetchone()
            return _decode_id(row['conversation_id']) if row else None

    def get_summary(self, key):
        ensure_review_conversation_summaries()
        with _cursor() as cursor:
            cursor.execute(f"""SELECT summarized_up_to_turn_id, summary_json
                               FROM review_conversation_summaries WHERE {_KEY}""", key)
            row = cursor.fetchone()
            return (row["summarized_up_to_turn_id"], json.loads(row["summary_json"])) if row else None

    def upsert_summary(self, key, up_to_turn_id, summary_json):
        ensure_review_conversation_summaries()
        with _cursor() as cursor:
            # MySQL 按赋值顺序求值，最后更新水位以便前两列读取旧水位。
            cursor.execute("""INSERT INTO review_conversation_summaries
                              (actor_id, plan_id, conversation_id, summarized_up_to_turn_id, summary_json)
                              VALUES (%s,%s,%s,%s,%s)
                              ON DUPLICATE KEY UPDATE
                              summary_json=IF(%s > summarized_up_to_turn_id, %s, summary_json),
                              updated_at=IF(%s > summarized_up_to_turn_id, CURRENT_TIMESTAMP(6), updated_at),
                              summarized_up_to_turn_id=GREATEST(summarized_up_to_turn_id, %s)""",
                           (*key, up_to_turn_id, _json(summary_json), up_to_turn_id, _json(summary_json),
                            up_to_turn_id, up_to_turn_id))

    def start(self, key, run_id, lease_token, version, request_id, digest):
        """Lock the conversation even when two processes see its first message together."""
        state = {'request_id': request_id, 'digest': digest}
        reply = {'schema_version': 1, 'run_id': run_id, 'plan_version': version,
                 'status': 'running', 'blocks': [], 'message': '正在处理。', 'error': None}
        with _cursor() as cursor:
            cursor.execute("""INSERT INTO review_waiting_runs
                           (actor_id, plan_id, conversation_id, run_id, lease_token, status, expires, state_json, reply_json)
                           VALUES (%s,%s,%s,%s,%s,'running',UNIX_TIMESTAMP() + %s,%s,%s)
                           ON DUPLICATE KEY UPDATE run_id=review_waiting_runs.run_id""",
                           (*key, run_id, lease_token, _RUN_LEASE_SECONDS, _json(state), _json(reply)))
            inserted = cursor.rowcount == 1
            row = _locked_run(cursor, key)
            previous = _find_reply(cursor, key, request_id)
            if previous is not None:
                if previous[0] != digest:
                    raise ReviewRunConflict()
                return previous[1]
            if inserted:
                return None
            if row['status'] in {'waiting_user', 'running'} and not row['expired']:
                raise ReviewRunConflict()
            cursor.execute(f"""UPDATE review_waiting_runs SET run_id=%s, lease_token=%s, status='running',
                               expires=UNIX_TIMESTAMP() + %s, state_json=%s, reply_json=%s WHERE {_KEY}""",
                           (run_id, lease_token, _RUN_LEASE_SECONDS, _json(state), _json(reply), *key))

    def save(self, key, lease_token, expires, reply, state):
        with _cursor() as cursor:
            _save_locked_run(cursor, key, lease_token, expires, reply, state)

    def complete(self, key, lease_token, expires, reply, state, user_text, context):
        with _cursor() as cursor:
            _save_locked_run(cursor, key, lease_token, expires, reply, state)
            cursor.execute("""INSERT INTO review_conversation_turns
                           (actor_id,plan_id,conversation_id,message_id,request_digest,
                            user_text,assistant_text,context_json,reply_json)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                           (*key, state['request_id'], state['digest'], user_text,
                            str(reply.get('message') or ''), _json(context), _json(reply)))

    def get(self, key):
        with _cursor() as cursor:
            row = _locked_run(cursor, key)
            if row is None:
                return None
            status = row['status']
            state, reply = json.loads(row['state_json']), json.loads(row['reply_json'])
            if status in {'waiting_user', 'running'} and row['expired']:
                waiting = status == 'waiting_user'
                status = 'expired' if waiting else 'failed'
                reply.update(status=status, message='等待已过期或执行已中断，请重新读取行程后提出需求。',
                             error='REVIEW_QUESTION_EXPIRED' if waiting else 'REVIEW_EXECUTION_INTERRUPTED')
                reply['blocks'] = [block for block in reply['blocks'] if block['kind'] != 'question']
                cursor.execute(f"UPDATE review_waiting_runs SET status=%s, reply_json=%s WHERE {_KEY}",
                               (status, _json(reply), *key))
            return status, state, reply

    def invalidate(self, key, run_id, reply):
        with _cursor() as cursor:
            cursor.execute(f"""UPDATE review_waiting_runs SET status='stale', reply_json=%s
                               WHERE {_KEY} AND run_id=%s AND status='waiting_user'""",
                           (_json(reply), *key, run_id))

    def claim(self, key, run_id, question_id, lease_token):
        with _cursor() as cursor:
            row = _locked_run(cursor, key)
            if (not row or row['run_id'] != run_id.encode('ascii') or row['status'] != 'waiting_user'
                    or row['expired'] or json.loads(row['state_json'])['question']['question_id'] != question_id):
                raise ReviewRunConflict()
            cursor.execute(f"""UPDATE review_waiting_runs SET status='running', lease_token=%s,
                               expires=UNIX_TIMESTAMP() + %s WHERE {_KEY}""",
                           (lease_token, _RUN_LEASE_SECONDS, *key))
