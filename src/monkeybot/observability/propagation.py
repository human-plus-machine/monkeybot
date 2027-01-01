from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from monkeybot.observability._state import is_observability_enabled

if TYPE_CHECKING:
    from opentelemetry.context import Context

logger = logging.getLogger(__name__)


def inject_traceparent(carrier: dict[str, str]) -> None:
    if not is_observability_enabled():
        return
    try:
        from opentelemetry import propagate, trace
    except ImportError:
        return
    try:
        span_ctx = trace.get_current_span().get_span_context()
        if not span_ctx.is_valid:
            return
        propagate.inject(carrier)
    except Exception:
        return


def extract_traceparent(carrier: dict[str, str]) -> Context | None:
    raw = carrier.get("traceparent")
    if raw is None:
        return None
    if not isinstance(raw, str):
        logger.warning("malformed traceparent in carrier: expected string")
        return None
    traceparent = raw.strip()
    if not traceparent:
        return None
    try:
        from opentelemetry import propagate, trace
    except ImportError:
        return None
    try:
        ctx = propagate.extract(carrier)
        span_ctx = trace.get_current_span(ctx).get_span_context()
        if not span_ctx.is_valid:
            logger.warning("malformed traceparent: invalid span context after extract")
            return None
        return ctx
    except Exception:
        logger.warning("malformed traceparent: propagation extract failed")
        return None
