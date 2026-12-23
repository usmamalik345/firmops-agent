"""OpenTelemetry spans for each graph node, kept in memory for the run-trace tab."""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

_READY = False
exporter: "CapExporter | None" = None


class CapExporter(SpanExporter):
    def __init__(self, cap: int = 500) -> None:
        self.spans: list = []
        self.cap = cap

    def export(self, spans) -> SpanExportResult:  # type: ignore[no-untyped-def]
        self.spans.extend(spans)
        if len(self.spans) > self.cap:
            self.spans = self.spans[-self.cap :]
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 0) -> bool:
        return True


def setup_telemetry() -> CapExporter:
    global _READY, exporter
    if exporter is None:
        exporter = CapExporter()
    if not _READY:
        provider = TracerProvider(resource=Resource.create({"service.name": "firmops"}))
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _READY = True
    return exporter


def tracer():
    setup_telemetry()
    return trace.get_tracer("firmops")
