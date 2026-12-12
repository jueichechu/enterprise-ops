"""Application-owned spans for delegated work; framework tracers have separate providers."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import os
import sys
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator


_context = ContextVar("workflow_span_context", default=Context())
_wire = TraceContextTextMapPropagator()
_tracer = None
_provider = None


def configure(service):
    global _provider, _tracer
    endpoint = os.environ.get("ENTERPRISEOPS_TRACE_ENDPOINT")
    log_spans = os.getenv("ENTERPRISEOPS_TRACE_STDOUT") == "1"
    if (not endpoint and not log_spans) or _tracer is not None:
        return
    url = urlsplit(endpoint or "")
    if endpoint and (not url.hostname or url.username or url.password or url.query or url.fragment or
            not (url.scheme == "https" or url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})):
        raise ValueError("Configure an HTTPS trace collector or a loopback collector.")
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

    provider = TracerProvider(resource=Resource({"service.name": service}))
    if endpoint:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, headers={}, timeout=2),
                                                       max_queue_size=512, max_export_batch_size=64,
                                                       schedule_delay_millis=200))
    if log_spans:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(
            out=sys.stdout, formatter=lambda s: s.to_json(indent=None) + "\n")))
    _provider = provider
    _tracer = provider.get_tracer("enterpriseops.workflow")


@asynccontextmanager
async def lifespan(app):
    global _provider, _tracer
    try:
        yield
    finally:
        if _provider is not None:
            await asyncio.to_thread(_provider.shutdown)
            _provider = _tracer = None


def transport_headers():
    headers = {}
    if _tracer is not None:
        _wire.inject(headers, context=_context.get())
    return headers


@contextmanager
def span(name, kind=trace.SpanKind.INTERNAL, *, parent=None):
    if _tracer is None:
        yield trace.INVALID_SPAN
        return
    context = _context.get() if parent is None else _wire.extract({"traceparent": parent}, context=Context())
    current = _tracer.start_span(name, context=context, kind=kind)
    token = _context.set(trace.set_span_in_context(current, Context()))
    try:
        yield current
    except BaseException:
        # Exception messages, stacks and request payloads may contain evidence or credentials.
        current.set_status(trace.StatusCode.ERROR)
        raise
    finally:
        _context.reset(token)
        current.end()
