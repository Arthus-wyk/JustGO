"""Serialize and restore standard W3C trace context across processes."""
from contextlib import contextmanager
import logging

from opentelemetry import context, propagate, trace
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

logger = logging.getLogger(__name__)


def current_trace_context() -> dict[str, str]:
    carrier: dict[str, str] = {}
    try:
        propagate.inject(carrier)
    except Exception:
        logger.warning("Unable to capture observability context")
    return carrier


def create_trace_context() -> dict[str, str]:
    generator = RandomIdGenerator()
    span_context = trace.SpanContext(
        trace_id=generator.generate_trace_id(), span_id=generator.generate_span_id(),
        is_remote=False, trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
    )
    current = trace.set_span_in_context(trace.NonRecordingSpan(span_context))
    carrier: dict[str, str] = {}
    propagate.inject(carrier, context=current)
    return carrier


@contextmanager
def use_trace_context(carrier: dict[str, str]):
    token = None
    try:
        token = context.attach(propagate.extract(carrier))
    except Exception:
        logger.warning("Unable to restore observability context")
    try:
        yield
    finally:
        if token is not None:
            try:
                context.detach(token)
            except Exception:
                logger.warning("Unable to detach observability context")
