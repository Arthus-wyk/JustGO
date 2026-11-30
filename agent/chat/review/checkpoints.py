"""Serialize the review runtime for durable continuation."""
from dataclasses import asdict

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
        'parent_messages': run.parent_messages, 'messages': run.messages, 'memory_read': run.memory_read,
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
    run.memory_read = state.get('memory_read')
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
