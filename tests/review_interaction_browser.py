"""Edge exercises actual HTTP/MCP/checkpoint/MySQL flow with external-service fixtures."""
import json
import os
import socket
import subprocess
from contextlib import ExitStack
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


def model_client():
    from service.utils.model_client import OpenAICompatibleClient
    def respond(request):
        messages = json.loads(request.content)['messages']
        if '意图改写与任务拆解器' in messages[0]['content']:
            message = {'content': json.dumps({'rewritten_prompt': '核对并调整预算', 'tasks': [{'type': 'edit', 'goal': '调整预算'}]})}
        else:
            context = next(json.loads(m['content']) for m in messages if m['role'] == 'system' and m['content'].startswith('{"plan_version"'))
            version = context['plan_version']
            answered = '对问题「' in next(m['content'] for m in reversed(messages) if m['role'] == 'user')
            call_names = {c['id']: c['function']['name'] for m in messages for c in m.get('tool_calls', [])}
            tool_names = [call_names.get(m.get('tool_call_id')) for m in messages if m['role'] == 'tool']
            if answered and 'apply_review_changes' in tool_names and any('"ok": true' in m.get('content', '') or '"ok":true' in m.get('content', '') for m in messages if m['role'] == 'tool' and call_names.get(m.get('tool_call_id')) == 'apply_review_changes'):
                if '6300' in next(m['content'] for m in reversed(messages) if m['role'] == 'user'):
                    commit = next(json.loads(m['content'])['data'] for m in reversed(messages) if m['role'] == 'tool' and call_names.get(m.get('tool_call_id')) == 'apply_review_changes' and json.loads(m['content']).get('ok'))
                    message = {'tool_calls': [{'id': uuid4().hex, 'type': 'function', 'function': {'name': 'ask_review_question', 'arguments': json.dumps({'plan_version': commit['plan_version'], 'question': {'title': '保存后，还要继续核对吗？', 'options': [{'id': 'continue', 'label': '继续核对'}, {'id': 'stop', 'label': '到这里就好'}]}})}}]}
                else:
                    message = {'content': json.dumps({'kind': 'review', 'tasks': [{'kind': 'edit', 'label': '调整预算', 'status': 'done'}]})}
            else:
                if answered:
                    name, args = 'apply_review_changes', {'plan_version': version, 'operations': [{'action': 'update_budget', 'budget': 6300 if '6300' in next(m['content'] for m in reversed(messages) if m['role'] == 'user') else 6200}]}
                elif 'read_review_budget' not in tool_names:
                    name, args = 'read_review_budget', {'plan_version': version}
                elif 'search_review_place_name' not in tool_names:
                    name, args = 'search_review_place_name', {'plan_version': version, 'query': '合成餐厅', 'category': 'food'}
                else:
                    name, args = 'ask_review_question', {'plan_version': version, 'question': {'title': '这次预算怎么调整？', 'options': [
                        {'id': 'adjust', 'label': '调整到6200元'}, {'id': 'keep', 'label': '暂时保留预算'}]}}
                message = {'tool_calls': [{'id': uuid4().hex, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}
                if name == 'ask_review_question':
                    message['tool_calls'].append({'id': 'must-not-save', 'type': 'function', 'function': {'name': 'apply_review_changes', 'arguments': json.dumps({'plan_version': version, 'operations': [{'action': 'update_budget', 'budget': 9999}]})}})
        return httpx.Response(200, json={'choices': [{'message': message, 'finish_reason': 'tool_calls' if 'tool_calls' in message else 'stop'}]})
    return OpenAICompatibleClient('https://fixture.invalid', 'fixture', transport=httpx.MockTransport(respond))


def main():
    required = ('TRAVEL_DB_HOST', 'TRAVEL_DB_PORT', 'TRAVEL_DB_USER', 'TRAVEL_DB_PASSWORD')
    if any(k not in os.environ for k in required) or os.environ['TRAVEL_DB_HOST'] != '127.0.0.1':
        raise SystemExit('Disposable local test database configuration is required')
    schema = 'travel_e2e_' + uuid4().hex
    os.environ.update(TRAVEL_DB_NAME=schema, AMAP_API_KEY='', TRAVEL_LOG_HTTP_BODY='0')
    from service.api import server
    from service.storage import travel_db
    from tests.live_review_actions import public_review_plan
    from tests.travel_e2e import ROOT, DIST
    with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE `{schema}`')
    try:
        travel_db.ensure_schema()
        plan = public_review_plan('interaction-browser')
        travel_db.save_plan(plan)
        with ExitStack() as stack:
            stack.enter_context(patch('service.api.server.create_model_client', model_client))
            stack.enter_context(patch('service.api.server.place_photo_url', return_value=None))
            stack.enter_context(patch('service.config.AMAP_API_KEY', ''))
            stack.enter_context(patch('agent.chat.review.search.amap_search_places', return_value={'success': True, 'places': [{'place_id': 'BTEST', 'name': '合成餐厅', 'address': '杭州公开测试地址', 'longitude': 120.16, 'latitude': 30.27, 'types': ['餐饮服务'], 'cost_per_person': 50}]}))
            app = server.create_app(ROOT/'mcp_server.py', review_enabled=True)
            app.mount('/assets', StaticFiles(directory=DIST/'assets'))
            app.add_api_route('/plans/{path:path}', lambda: FileResponse(DIST/'index.html'))
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
                instance = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False, proxy_headers=False, timeout_graceful_shutdown=5))
                thread = Thread(target=instance.run, kwargs={'sockets': [listener]}, daemon=True)
                thread.start()
                try:
                    deadline = monotonic()+15
                    while not instance.started and monotonic() < deadline:
                        sleep(.05)
                    if not instance.started:
                        raise RuntimeError('API did not start')
                    subprocess.run(['node', 'frontend/tests/reviewInteraction.e2e.mjs', f'http://127.0.0.1:{port}', plan['plan_id']], cwd=ROOT, check=True, timeout=100)
                finally:
                    instance.should_exit=True
                    thread.join(timeout=10)
        print('PASS structured review interaction browser flow')
    finally:
        with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
            cursor.execute(f'DROP DATABASE `{schema}`')

if __name__ == '__main__':
    main()
