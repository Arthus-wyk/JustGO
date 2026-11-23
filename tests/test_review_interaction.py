import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy

from agent.chat.review.workflow import ReviewWorkflow
from agent.chat.review.history import SQLiteConversationHistory
from agent.chat.review.model_adapter import ModelTurn
from service.storage.planning_jobs import fingerprint

QUESTION = {'title': '安排在哪一天？', 'options': [
    {'id': 'day1', 'label': '第一天'}, {'id': 'day2', 'label': '第二天'}]}

class Adapter:
    def __init__(self):
        self.calls = []
    async def request(self, role, messages, tools, budget, **kwargs):
        budget.reserve_request(role, new_round=True)
        self.calls.append((role, deepcopy(messages)))
        if role == 'rewriter':
            return ModelTurn(json.dumps({'rewritten_prompt': '核对预算', 'tasks': [{'type': 'read', 'goal': '预算'}]}), ())
        answered = '对问题「' in next(m['content'] for m in reversed(messages) if m['role'] == 'user')
        if answered:
            if any(m.get('tool_name') == 'read_review_budget' and json.loads(m['content']).get('ok') for m in messages):
                return ModelTurn(json.dumps({'kind': 'facts', 'refs': ['budget']}), ())
            return ModelTurn('', ({'id': 'read2', 'function': {'name': 'read_review_budget', 'arguments': {'plan_version': VERSION}}},))
        return ModelTurn('', (
            {'id': 'ask', 'function': {'name': 'ask_review_question', 'arguments': {'plan_version': VERSION, 'question': QUESTION}}},
            {'id': 'must-not-execute', 'function': {'name': 'read_review_budget', 'arguments': {'plan_version': VERSION}}},
        ))
    async def aclose(self):
        pass

PLAN = {'plan_id': 'plan', 'budget': 1000, 'currency': 'CNY', 'itinerary': [], 'planning': {'stage': 'review'}}
VERSION = fingerprint(PLAN)

class ReviewInteractionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SQLiteConversationHistory(Path(self.temp.name)/'history.sqlite')
        self.adapter = Adapter()
        self.plan = deepcopy(PLAN)
        self.workflow = self.make_workflow()
    def make_workflow(self):
        return ReviewWorkflow(lambda: self.adapter, lambda _: (self.plan, None), history_store=self.store)
    def request(self, **overrides):
        return {'conversation_id': 'chat', 'message_id': 'first', 'plan_version': VERSION, 'text': '核对预算', **overrides}
    async def pause(self):
        return await self.workflow.message('owner', 'plan', self.request())
    def answer(self, reply, **overrides):
        return self.request(**{'message_id': 'answer', 'resume_run_id': reply['run_id'], 'text': '还要保留晚餐',
            'answer': {'question_id': reply['blocks'][-1]['question_id'], 'option_ids': ['day2'], 'custom_text': '保留晚餐'}, **overrides})
    async def test_pause_stops_batch_and_resume_includes_answer_after_restart(self):
        reply = await self.pause()
        self.assertEqual(reply['status'], 'waiting_user')
        self.assertEqual(reply['usage']['tool_calls'], 1)
        self.assertEqual(len(self.adapter.calls), 2)
        self.assertEqual(len(reply['blocks'][-1]['options']), 2)
        self.workflow = self.make_workflow()
        self.assertEqual((await self.workflow.status('owner', 'plan', 'chat'))['status'], 'waiting_user')
        result = await self.workflow.message('owner', 'plan', self.answer(reply))
        self.assertEqual(result['status'], 'done')
        self.assertTrue(any('第二天' in str(m) and '保留晚餐' in str(m) for _, m in self.adapter.calls))
        self.assertEqual(result['usage']['tool_calls'], 2)
        count = len(self.adapter.calls)
        self.assertEqual(await self.workflow.message('owner', 'plan', self.answer(reply)), result)
        self.assertEqual(len(self.adapter.calls), count)
    async def test_invalid_answers_do_not_consume_question(self):
        reply = await self.pause()
        bad = self.answer(reply)
        bad['answer']['option_ids'] = ['forged']
        with self.assertRaises(ValueError):
            await self.workflow.message('owner', 'plan', bad)
        self.assertEqual((await self.workflow.status('owner', 'plan', 'chat'))['status'], 'waiting_user')
        self.assertEqual((await self.workflow.message('owner', 'plan', self.answer(reply)))['status'], 'done')
    async def test_stale_and_cross_session_answers_rejected(self):
        reply = await self.pause()
        for actor, conv in [('other', 'chat'), ('owner', 'other')]:
            with self.assertRaises((ValueError, LookupError)):
                await self.workflow.message(actor, 'plan', self.answer(reply, conversation_id=conv))
        self.plan['budget'] = 2000
        with self.assertRaisesRegex(ValueError, 'STALE_PLAN_VERSION'):
            await self.workflow.message('owner', 'plan', self.answer(reply))
    async def test_version_change_invalidates_question_and_allows_new_request(self):
        reply = await self.pause()
        self.plan['budget'] = 2000
        status = await self.workflow.status('owner', 'plan', 'chat')
        self.assertEqual(status['status'], 'stale')
        fresh = await self.workflow.message('owner', 'plan', self.request(message_id='new', plan_version=fingerprint(self.plan)))
        # The fixture's hardcoded old-version tool is rejected; a new Run is still allocated.
        self.assertNotEqual(fresh['run_id'], reply['run_id'])
        self.assertNotEqual(fresh.get('error'), 'REVIEW_RUN_CONFLICT')

    async def test_cancel_is_host_action_and_cannot_resume(self):
        reply = await self.pause()
        count = len(self.adapter.calls)
        result = await self.workflow.cancel('owner', 'plan', {'conversation_id': 'chat', 'run_id': reply['run_id'], 'plan_version': VERSION})
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(len(self.adapter.calls), count)
        with self.assertRaises(ValueError):
            await self.workflow.message('owner', 'plan', self.answer(reply))
    async def test_expiry_is_terminal_without_model_calls(self):
        reply = await self.pause()
        with patch('agent.chat.review.checkpoints.time', return_value=10**12):
            status = await self.workflow.status('owner', 'plan', 'chat')
        self.assertEqual(status['status'], 'expired')
        with self.assertRaises(ValueError):
            await self.workflow.message('owner', 'plan', self.answer(reply))

    async def test_answer_can_change_edit_intent_to_read_only(self):
        original = self.adapter.request
        async def rewrite_goal(role, messages, tools, budget, **kwargs):
            if role == 'rewriter':
                has_answer = any('对问题「' in m.get('content', '') for m in messages)
                budget.reserve_request(role, new_round=True)
                self.adapter.calls.append((role, deepcopy(messages)))
                return ModelTurn(json.dumps({'rewritten_prompt': '只核对预算' if has_answer else '调整预算',
                    'tasks': [{'type': 'read' if has_answer else 'edit', 'goal': '预算'}]}), ())
            return await original(role, messages, tools, budget, **kwargs)
        self.adapter.request = rewrite_goal
        reply = await self.pause()
        self.assertEqual(reply['status'], 'waiting_user')
        answer = self.answer(reply)
        answer['answer'].update(option_ids=[], custom_text='先只给建议，不要修改')
        result = await self.workflow.message('owner', 'plan', answer)
        self.assertEqual(result['status'], 'done')
        self.assertEqual(self.plan['budget'], PLAN['budget'])
        self.assertFalse(any(b['kind'] == 'commit' for b in result['blocks']))

    async def test_two_workers_cannot_consume_same_question(self):
        import asyncio
        reply = await self.pause()
        other = self.make_workflow()
        results = await asyncio.gather(
            self.workflow.message('owner', 'plan', self.answer(reply)),
            other.message('owner', 'plan', self.answer(reply, message_id='another')),
            return_exceptions=True)
        self.assertEqual(sum(isinstance(r, dict) and r['status'] == 'done' for r in results), 1)
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1)

    async def test_rewriter_question_resumes_with_original_goal(self):
        original = self.adapter.request
        async def ask_once(role, messages, tools, budget, **kwargs):
            if role == 'rewriter' and len(self.adapter.calls) == 0:
                budget.reserve_request(role, new_round=True)
                self.adapter.calls.append((role, deepcopy(messages)))
                return ModelTurn(json.dumps({'rewritten_prompt': '核对预算', 'tasks': [{'type': 'read', 'goal': '预算'}],
                    'needs_clarification': True, 'question': QUESTION}), ())
            return await original(role, messages, tools, budget, **kwargs)
        self.adapter.request = ask_once
        reply = await self.pause()
        self.assertEqual(reply['status'], 'waiting_user')
        self.assertEqual(reply['usage']['tool_calls'], 0)
        self.workflow = self.make_workflow()
        result = await self.workflow.message('owner', 'plan', self.answer(reply))
        self.assertEqual(result['status'], 'done')
        rewrites = [messages for role, messages in self.adapter.calls if role == 'rewriter']
        self.assertIn('核对预算', str(rewrites[-1]))
        self.assertIn('第二天', str(rewrites[-1]))

    async def test_custom_only_answer_and_remaining_budget(self):
        reply = await self.pause()
        before = reply['usage']['model_requests']
        answer = self.answer(reply)
        answer['answer'].update(option_ids=[], custom_text='第二天，请保留晚餐')
        result = await self.workflow.message('owner', 'plan', answer)
        self.assertEqual(result['status'], 'done')
        self.assertGreater(result['usage']['model_requests'], before)
        self.assertTrue(any('第二天，请保留晚餐' in str(m) for _, m in self.adapter.calls))


class PublicBlocksTest(unittest.TestCase):
    def test_media_drops_untrusted_urls_and_invalid_prices(self):
        from agent.chat.review.output import place_media, public_blocks
        from pydantic import ValidationError
        for cost in [True, -1, float('nan'), float('inf'), '10']:
            card = place_media({'place_id': 'https://evil.example', 'cost_per_person': cost})
            self.assertIsNone(card['image_url'])
            self.assertIsNone(card['cost_per_person'])
        card = {'place_id': 'pl_' + 'a'*32, 'name': '真实地点', 'walk_minutes': 10,
                **place_media({'place_id': 'B123', 'cost_per_person': 0, 'address': '杭州'})}
        blocks = public_blocks([{'kind': 'candidates', 'city': '杭州', 'category': 'food', 'requested_count': 1, 'candidates': [card]}])
        self.assertEqual(blocks[0]['candidates'][0]['cost_per_person'], 0)
        self.assertEqual(card['image_url'], '/api/maps/place-photos/B123')
        for block in [{'kind': 'ui', 'action': 'show_day'}, {'kind': 'text', 'text': 'hi', 'extra': 'dirty'}]:
            with self.assertRaises(ValidationError):
                public_blocks([block])

    def test_late_completion_cannot_overwrite_new_run(self):
        from agent.chat.review.checkpoints import SQLiteReviewCheckpoints
        from agent.chat.review.runtime import ReviewRun
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteReviewCheckpoints(str(Path(folder)/'state.sqlite'))
            key = ('owner', 'plan', 'chat')
            first, second = ReviewRun(VERSION), ReviewRun(VERSION)
            store.start(key, first, 'first', 'digest')
            with patch('agent.chat.review.checkpoints.time', return_value=10**12):
                store.get(key)
                store.start(key, second, 'second', 'digest')
            with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
                store.save(key, first, {'status': 'done', 'blocks': []}, {})
            self.assertEqual(store.get(key)[2]['run_id'], second.run_id)

    def test_question_has_two_or_three_options(self):
        from agent.chat.review.contracts import ReviewQuestion
        from pydantic import ValidationError
        for count in [0, 1, 4, 8]:
            with self.assertRaises(ValidationError):
                ReviewQuestion.model_validate({'title': '请选择', 'options': [{'id': f'o{i}', 'label': str(i)} for i in range(count)]})

    def test_navigation_not_registered(self):
        from agent.chat.review.catalog import REVIEW_TOOLS
        self.assertNotIn('open_review_view', [tool.name for tool in REVIEW_TOOLS])

class ReviewInteractionHttpTest(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from service.api.server import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        adapter = Adapter()
        store = SQLiteConversationHistory(Path(self.temp.name)/'history.sqlite')
        workflow = ReviewWorkflow(lambda: adapter, lambda _: (deepcopy(PLAN), None), history_store=store)
        with patch('service.api.server.ReviewWorkflow', return_value=workflow):
            app = create_app(Path('mcp_server.py'), review_enabled=True)
        self.client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 8000))
        self.path = '/api/plans/plan/planning/assistant'
        self.payload = {'conversation_id': 'chat', 'message_id': 'first', 'plan_version': VERSION, 'text': '核对预算'}
    def test_json_stream_answer_and_cancel_contracts(self):
        response = self.client.post(self.path+'?stream=true', json=self.payload)
        rows = [json.loads(line) for line in response.text.splitlines()]
        reply = rows[-1]['data']
        self.assertEqual(reply['status'], 'waiting_user')
        self.assertEqual(self.client.get(self.path, params={'conversation_id': 'chat'}).json()['status'], 'waiting_user')
        payload = {**self.payload, 'message_id': 'answer', 'resume_run_id': reply['run_id'],
            'answer': {'question_id': reply['blocks'][-1]['question_id'], 'option_ids': [], 'custom_text': '第二天'}}
        response = self.client.post(self.path, json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'done')
        reply = self.client.post(self.path, json={**self.payload, 'message_id': 'again'}).json()
        response = self.client.post(self.path+'/cancel', json={'conversation_id': 'chat', 'run_id': reply['run_id'], 'plan_version': VERSION})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'cancelled')
    def test_invalid_and_old_navigation_inputs_rejected(self):
        self.assertEqual(self.client.post(self.path, json={**self.payload, 'answer': {'question_id': 'forged'}}).status_code, 422)
        self.assertEqual(self.client.post(self.path, json={**self.payload, 'selected_place_id': 'pl_'+'a'*32}).status_code, 422)
