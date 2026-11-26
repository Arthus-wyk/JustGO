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


@contextmanager
def _cursor():
    ensure_review_conversations()
    with transaction() as conn, conn.cursor() as cursor:
        yield cursor


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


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

    def recent(self, key, limit=8):
        with _cursor() as cursor:
            cursor.execute(f"""SELECT user_text, assistant_text, context_json FROM review_conversation_turns
                               WHERE {_KEY} ORDER BY id DESC LIMIT %s""", (*key, limit))
            return [(row['user_text'], row['assistant_text'], json.loads(row['context_json']))
                    for row in reversed(cursor.fetchall())]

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
