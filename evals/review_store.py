"""Isolated dialogue storage for offline replay and workflow tests."""

from copy import deepcopy
from threading import Lock
from time import time

from service.storage.review_conversations import ReviewRunConflict


class OfflineReviewStore:
    def __init__(self):
        self._lock = Lock()
        self._runs = {}
        self._turns = {}
        self._summaries = {}
        self._last_id = 0

    def find_reply(self, key, message_id):
        with self._lock:
            turn = self._turns.get(key, {}).get(message_id)
            return deepcopy(turn[:2]) if turn else None

    def recent(self, key, limit=8, after_id=0, *, oldest=False):
        with self._lock:
            turns = [turn[2] for turn in self._turns.get(key, {}).values() if turn[2][-1] > after_id]
            if limit is not None:
                turns = (turns[:limit] if oldest else turns[-limit:]) if limit else []
            return deepcopy(turns)

    def list_turns(self, key, limit=50):
        with self._lock:
            entries = list(self._turns.get(key, {}).items())[-limit:] if limit else []
            return [{"id": message_id, "text": turn[2][0], "reply": deepcopy(turn[1])}
                    for message_id, turn in entries]

    def latest_conversation_id(self, actor_id, plan_id):
        with self._lock:
            best_cid, best_id = None, -1
            for (actor, pid, cid), turns in self._turns.items():
                if actor == actor_id and pid == plan_id and turns:
                    last_turn_id = max(turn[2][-1] for turn in turns.values())
                    if last_turn_id > best_id:
                        best_cid, best_id = cid, last_turn_id
            if best_cid is not None:
                return best_cid
            for actor, pid, cid in self._runs:
                if actor == actor_id and pid == plan_id:
                    return cid
            return None

    def get_summary(self, key):
        with self._lock:
            return deepcopy(self._summaries.get(key))

    def upsert_summary(self, key, up_to_turn_id, summary):
        with self._lock:
            if up_to_turn_id > self._summaries.get(key, (0, {}))[0]:
                self._summaries[key] = (up_to_turn_id, deepcopy(summary))

    def start(self, key, run_id, lease_token, version, request_id, digest):
        with self._lock:
            previous = self._turns.get(key, {}).get(request_id)
            if previous:
                if previous[0] != digest:
                    raise ReviewRunConflict()
                return deepcopy(previous[1])
            existing = self._runs.get(key)
            if existing and existing[0]['status'] in {'waiting_user', 'running'} and existing[2] > time():
                raise ReviewRunConflict()
            reply = {'schema_version': 1, 'run_id': run_id, 'plan_version': version,
                     'status': 'running', 'blocks': [], 'message': '正在处理。', 'error': None}
            self._runs[key] = (reply, {'request_id': request_id, 'digest': digest}, time() + 240, lease_token)

    def _save(self, key, lease_token, expires, reply, state):
        current, _, lease_end, owner = self._runs.get(key, ({}, None, 0, None))
        if owner != lease_token or current['status'] != 'running' or lease_end <= time():
            raise ReviewRunConflict()
        self._runs[key] = (deepcopy(reply), deepcopy(state), expires or 0, lease_token)

    def save(self, key, lease_token, expires, reply, state):
        with self._lock:
            self._save(key, lease_token, expires, reply, state)

    def complete(self, key, lease_token, expires, reply, state, user_text, context):
        with self._lock:
            turns = self._turns.setdefault(key, {})
            if state['request_id'] in turns:
                raise ReviewRunConflict()
            self._save(key, lease_token, expires, reply, state)
            self._last_id += 1
            turns[state['request_id']] = deepcopy(
                (state['digest'], reply, (user_text, str(reply.get('message') or ''), context, self._last_id)))

    def get(self, key):
        with self._lock:
            if key not in self._runs:
                return None
            reply, state, expires, _ = self._runs[key]
            status = reply['status']
            if status in {'waiting_user', 'running'} and expires <= time():
                waiting = status == 'waiting_user'
                status = 'expired' if waiting else 'failed'
                reply.update(status=status, message='等待已过期或执行已中断，请重新读取行程后提出需求。',
                             error='REVIEW_QUESTION_EXPIRED' if waiting else 'REVIEW_EXECUTION_INTERRUPTED')
                reply['blocks'] = [block for block in reply['blocks'] if block['kind'] != 'question']
            return status, deepcopy(state), deepcopy(reply)

    def invalidate(self, key, run_id, reply):
        with self._lock:
            current, state, expires, lease_token = self._runs[key]
            if current['status'] == 'waiting_user' and current['run_id'] == run_id:
                self._runs[key] = (deepcopy(reply), state, expires, lease_token)

    def claim(self, key, run_id, question_id, lease_token):
        with self._lock:
            current = self._runs.get(key)
            if current:
                reply, state, expires, _ = current
                if (reply['run_id'] == run_id and reply['status'] == 'waiting_user' and expires > time()
                        and state['question']['question_id'] == question_id):
                    self._runs[key] = ({**reply, 'status': 'running'}, state, time() + 240, lease_token)
                    return
            raise ReviewRunConflict()
