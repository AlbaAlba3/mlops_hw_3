import os
from contextlib import contextmanager

from opentelemetry.trace import use_span
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


provider = TracerProvider(
    resource=Resource.create({"service.name": "nimbusdesk-agent"})
)
if os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))

tracer = provider.get_tracer(__name__)

@contextmanager
def stage(name, **attributes):
    span = tracer.start_span(name, attributes=attributes)
    try:
        with use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False):
            yield span
    except Exception as exc:
        span.set_attribute("error.type", type(exc).__name__)
        raise
    finally:
        span.end()
