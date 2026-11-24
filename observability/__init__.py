"""Fail-open entry points shared by business code."""
from contextlib import contextmanager
import logging
from threading import Lock
from service.config import get_env_or_dotenv

logger = logging.getLogger(__name__)
_backend = None
_initialized = False
_lock = Lock()


class _NoopObservation:
    def update(self, **kwargs):
        pass


_noop = _NoopObservation()


def configure(backend):
    """Replace the backend, primarily for application setup and tests."""
    global _backend, _initialized
    _backend, _initialized = backend, True


def _get_backend():
    global _backend, _initialized
    if not _initialized:
        with _lock:
            if not _initialized:
                try:
                    if get_env_or_dotenv("OBSERVABILITY_ENABLED", "false").lower() in {"1", "true", "yes"}:
                        from observability.langfuse_backend import LangfuseBackend
                        _backend = LangfuseBackend()
                except Exception:
                    logger.warning("Observability initialization failed")
                _initialized = True
    return _backend


class _SafeObservation:
    def __init__(self, observation):
        self._observation = observation

    def update(self, **kwargs):
        try:
            self._observation.update(**kwargs)
        except Exception:
            logger.warning("Observability update failed")


@contextmanager
def span(name, *, kind="span", input=None, metadata=None, model=None,
         expected_exceptions=(), expected_status=None):
    manager = None
    observation = _noop
    try:
        backend = _get_backend()
        if backend is not None:
            manager = backend.start(name, kind=kind, input=input, metadata=metadata, model=model)
            observation = _SafeObservation(manager.__enter__())
    except Exception:
        manager = None
        logger.warning("Observability span start failed")
    try:
        yield observation
    except BaseException as exc:
        # 业务侧声明的预期中断异常（如等待用户澄清）不记为 ERROR；
        # 具体状态名由业务调用方通过 expected_status 传入，保持通用监控层与具体业务解耦。
        if isinstance(exc, expected_exceptions):
            if expected_status:
                observation.update(metadata={"status": expected_status})
        else:
            observation.update(level="ERROR", status_message=type(exc).__name__)
        raise
    finally:
        if manager is not None:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                logger.warning("Observability span end failed")


def flush():
    try:
        backend = _backend if _initialized else None
        if backend is not None:
            backend.flush()
    except Exception:
        logger.warning("Observability flush failed")


def graph_config():
    """Return optional LangGraph callbacks without making monitoring a dependency."""
    try:
        backend = _get_backend()
        callback = backend.callback() if backend is not None else None
        return {"callbacks": [callback]} if callback is not None else {}
    except Exception:
        logger.warning("Observability callback initialization failed")
        return {}
