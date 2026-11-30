"""Best-effort, privacy-minimized audit of already committed Review edits."""

import logging

from service.config import get_env_or_dotenv
from service.storage.planning_jobs import fingerprint
from service.travel.memory import derive_scenario
from service.travel.plan_diff import compute_manual_edit_diff, safe_manual_operations
from service.utils.replay_hooks import memory_interceptor

logger = logging.getLogger(__name__)


def manual_edit_logging_enabled() -> bool:
    return memory_interceptor.get() is None and get_env_or_dotenv("TRAVEL_MEMORY_ENABLED", "0") == "1"


def record_manual_edit(actor, plan_id, before, after, *, source, action, operations=(),
                       commit_ref=None, event_id=None) -> None:
    if not manual_edit_logging_enabled():
        return
    try:
        base_version, new_version = fingerprint(before), fingerprint(after)
        if base_version == new_version:
            return
        from service.storage.memory import MySQLMemoryStore

        MySQLMemoryStore().log_edit(
            actor_id=actor, plan_id=plan_id, source=source, action=action,
            base_version=base_version, new_version=new_version, commit_ref=commit_ref,
            scenario_key=derive_scenario(before).key, operations=safe_manual_operations(operations),
            diff=compute_manual_edit_diff(before, after, action, operations), event_id=event_id)
    except Exception as exc:
        logger.warning("Manual edit memory audit failed source=%s error_type=%s", source, type(exc).__name__)
