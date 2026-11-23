"""Persist resumable review state and atomically consume waiting questions."""
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from time import time

from agent.chat.review.contracts import ViewerPlaceDetail
from agent.chat.review.edit_tools import AppliedReview
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.runtime import ReviewRun, ReviewRuntime
from agent.chat.review.rewrite import RewrittenPlan

WAIT_SECONDS = 30 * 60


def snapshot(runtime: ReviewRuntime) -> dict:
    run, ledger = runtime.run, runtime.ledger
    budget = run.budget
    groups = []
    for ref, group in ledger.candidate_groups.items():
        existing = next((entry for entry in groups if entry['block'] is group), None)
        if existing is None:
            groups.append({'refs': [ref], 'block': group})
        else:
            existing['refs'].append(ref)
    return {'run_id': run.run_id, 'version': run.version, 'question': run.question,
        'parent_messages': run.parent_messages, 'messages': run.messages,
        'tool_events': run.tool_events, 'last_rewritten': run.last_rewritten,
        'rewritten': runtime.rewritten.model_dump(mode='json') if runtime.rewritten else None,
        'commits': [asdict(commit) for commit in runtime.commits],
        'candidate_deliveries': runtime.candidate_deliveries,
        'completed_search_tasks': list(runtime.completed_search_tasks),
        'scope': asdict(ledger.scope), 'facts': ledger.facts,
        'details': [d.model_dump(mode='json') for d in ledger.place_details(ledger.scope)],
        'groups': groups, 'map_sources': ledger.map_sources, 'direct_place_ids': list(ledger.direct_place_ids),
        'budget': budget.checkpoint()}


def restore(state: dict) -> ReviewRun:
    run = ReviewRun(state['version'], run_id=state['run_id'])
    run.question = state['question']
    run.parent_messages = state['parent_messages']
    run.messages = state['messages']
    run.tool_events = state['tool_events']
    run.last_rewritten = state['last_rewritten']
    run.saved_runtime = state
    run.budget.restore(state['budget'])
    ledger = EvidenceLedger(ReviewScope(**state['scope']))
    ledger.facts = state['facts']
    ledger.map_sources = state['map_sources']
    ledger.direct_place_ids = set(state['direct_place_ids'])
    for group in state['groups']:
        ledger.candidate_groups.update(dict.fromkeys(group['refs'], group['block']))
    for detail in state['details']:
        ledger.record_place_detail(ViewerPlaceDetail.model_validate(detail))
    run.evidence = ledger
    return run


def restore_runtime(runtime: ReviewRuntime) -> None:
    state = runtime.run.saved_runtime
    if not state:
        return
    runtime.rewritten = RewrittenPlan.model_validate(state['rewritten']) if state['rewritten'] else None
    runtime.commits = [AppliedReview(**{**commit, 'operations': tuple(commit['operations'])}) for commit in state['commits']]
    runtime.candidate_deliveries = state['candidate_deliveries']
    runtime.completed_search_tasks = set(state['completed_search_tasks'])


class SQLiteReviewCheckpoints:
    def __init__(self, path: str):
        self.path = path
        with self.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS review_waiting_runs (
                actor TEXT NOT NULL, plan_id TEXT NOT NULL, conversation TEXT NOT NULL,
                run_id TEXT NOT NULL, status TEXT NOT NULL, expires REAL NOT NULL,
                state TEXT NOT NULL, reply TEXT NOT NULL,
                PRIMARY KEY(actor,plan_id,conversation))''')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def start(self, key: tuple[str, str, str], run: ReviewRun, request_id: str, digest: str) -> None:
        """Acquire the conversation before any model call, including across workers."""
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT status,expires FROM review_waiting_runs WHERE actor=? AND plan_id=? AND conversation=?', key).fetchone()
            if row and row[0] in {'waiting_user', 'running'} and row[1] > time():
                raise ValueError('REVIEW_RUN_CONFLICT')
            reply = {'schema_version': 1, 'run_id': run.run_id, 'plan_version': run.version,
                     'status': 'running', 'blocks': [], 'message': '正在处理。', 'error': None}
            state = {'request_id': request_id, 'digest': digest}
            conn.execute('INSERT OR REPLACE INTO review_waiting_runs VALUES (?,?,?,?,?,?,?,?)',
                (*key, run.run_id, 'running', time() + 240, json.dumps(state), json.dumps(reply, ensure_ascii=False)))

    def save(self, key: tuple[str, str, str], run: ReviewRun, response: dict, state: dict) -> None:
        with self.connect() as conn:
            updated = conn.execute('''INSERT INTO review_waiting_runs VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(actor,plan_id,conversation) DO UPDATE SET
                run_id=excluded.run_id,status=excluded.status,expires=excluded.expires,
                state=excluded.state,reply=excluded.reply
                WHERE review_waiting_runs.run_id=excluded.run_id''',
                (*key, run.run_id, response['status'], run.expires_at or 0,
                 json.dumps(state, ensure_ascii=False, allow_nan=False),
                 json.dumps(response, ensure_ascii=False, allow_nan=False)))
            if updated.rowcount != 1:
                raise ValueError('REVIEW_RUN_CONFLICT')

    def get(self, key: tuple[str, str, str]) -> tuple[str, dict, dict] | None:
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT status,expires,state,reply FROM review_waiting_runs WHERE actor=? AND plan_id=? AND conversation=?', key).fetchone()
            if row is None:
                return None
            status, expires, state, reply = row[0], row[1], json.loads(row[2]), json.loads(row[3])
            if status in {'waiting_user', 'running'} and expires <= time():
                status = 'expired' if status == 'waiting_user' else 'failed'
                reply.update(status=status, message='等待已过期或执行已中断，请重新读取行程后提出需求。', error='REVIEW_QUESTION_EXPIRED' if status == 'expired' else 'REVIEW_EXECUTION_INTERRUPTED')
                reply['blocks'] = [b for b in reply['blocks'] if b['kind'] != 'question']
                conn.execute('UPDATE review_waiting_runs SET status=?,reply=? WHERE actor=? AND plan_id=? AND conversation=?',
                             (status, json.dumps(reply, ensure_ascii=False), *key))
            return status, state, reply

    def invalidate(self, key: tuple[str, str, str], run_id: str, reply: dict) -> None:
        with self.connect() as conn:
            conn.execute('UPDATE review_waiting_runs SET status=?,reply=? WHERE actor=? AND plan_id=? AND conversation=? AND run_id=? AND status=?',
                ('stale', json.dumps(reply, ensure_ascii=False), *key, run_id, 'waiting_user'))

    def claim(self, key: tuple[str, str, str], run_id: str, question_id: str) -> None:
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT state FROM review_waiting_runs WHERE actor=? AND plan_id=? AND conversation=? AND run_id=? AND status=? AND expires>?',
                               (*key, run_id, 'waiting_user', time())).fetchone()
            if not row or json.loads(row[0])['question']['question_id'] != question_id:
                raise ValueError('REVIEW_RUN_CONFLICT')
            conn.execute('UPDATE review_waiting_runs SET status=?,expires=? WHERE actor=? AND plan_id=? AND conversation=?', ('running', time() + 240, *key))
