"""One change can be followed from the agent's call to the commit."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pg_signoff.core import Refused

spans, reader = InMemorySpanExporter(), InMemoryMetricReader()


@pytest.fixture(scope="module", autouse=True)
def telemetry():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(MeterProvider([reader]))


def test_a_change_can_be_followed_from_proposal_to_commit(shop):
    spans.clear()
    with trace.get_tracer("the agent").start_as_current_span("the agent's task") as task:
        change = shop.propose("update orders set status = 'cancelled' where id = 1")
    shop.approve(change)
    by_name = {}
    for s in spans.get_finished_spans():
        by_name.setdefault(s.name, []).append(s)
    proposed, decided, applied = (by_name[f"signoff.{n}"][0] for n in ("propose", "decide", "apply"))
    assert proposed.context.trace_id == task.get_span_context().trace_id, "the agent's own trace goes on"
    assert applied.parent.span_id == decided.context.span_id
    assert applied.links[0].context.span_id == proposed.context.span_id, (
        "the approval points back at the proposal, days later if need be"
    )
    runs = [
        (s.attributes["signoff.run.kind"], s.attributes["signoff.verdict"], s.attributes["signoff.rows"])
        for s in by_name["signoff.run"]
    ]
    assert runs == [("rehearse", "rehearsed", 3), ("rehearse", "rehearsed", 3), ("apply", "applied", 3)]
    assert applied.attributes["signoff.status"] == "applied"
    everything = str([dict(s.attributes) for s in spans.get_finished_spans()])
    assert "cancelled" not in everything, "no SQL and no data in traces"


def test_counters(shop):
    def became():
        data = reader.get_metrics_data()
        found = [m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics] if data else []
        counts = {p.attributes["became"]: p.value for m in found if m.name == "signoff.changes" for p in m.data.data_points}
        return counts, {m.name for m in found}

    before, _ = became()
    shop.approve(shop.propose("update products set stock = 1 where id = 1"))
    with pytest.raises(Refused):
        shop.propose("update products set stock = -1 where id = 1")
    after, names = became()
    assert {k: after[k] - before.get(k, 0) for k in after} == {
        **dict.fromkeys(before, 0),
        "waiting": 1,
        "applied": 1,
        "refused": 1,
    }
    assert names >= {"signoff.run.duration", "signoff.wait.duration"}


@pytest.fixture
def collector():
    """Takes what an OpenTelemetry exporter sends, and keeps it."""
    got = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.rfile.read(int(self.headers["content-length"])), self.headers.get("content-encoding")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", got
    server.shutdown()


@pytest.mark.anyio
async def test_the_running_service_sends_its_traces_to_a_collector(shop, collector):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    address, got = collector
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    agent, rita = shop.s.add_person("agent", "claude"), shop.s.add_person("reviewer", "Rita")
    url = f"http://127.0.0.1:{port}"
    service = subprocess.Popen(
        [sys.executable, "-c", "from pg_signoff.cli import main; main()", "serve", "--port", str(port)],
        env=dict(
            os.environ,
            SIGNOFF_SERVER_DSN=shop.server_dsn,
            SIGNOFF_AGENT_DSN=shop.agent_dsn,
            SIGNOFF_PUBLIC_URL=url,
            OTEL_EXPORTER_OTLP_ENDPOINT=address,
        ),
    )
    try:
        for _ in range(100):
            try:
                httpx2.get(f"{url}/healthz").raise_for_status()
                break
            except httpx2.TransportError:
                time.sleep(0.1)
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {agent}"}, timeout=30) as http,
            Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client,
        ):
            with trace.get_tracer("the agent").start_as_current_span("the agent's task") as task:
                done = await client.call_tool(
                    "propose_change", {"reason": "testing", "statements": ["update orders set status = 'cancelled' where id = 1"]}
                )
        number = done.structured_content["change"]
        mine = {"Authorization": f"Bearer {rita}"}
        seen = httpx2.get(f"{url}/api/changes/{number}", headers=mine).json()["print"]
        answer = httpx2.post(
            f"{url}/api/changes/{number}/decision", headers=mine, json={"decision": "approve", "print": seen}, timeout=30
        )
        assert answer.json()["status"] == "applied"
    finally:
        service.send_signal(signal.SIGTERM)
        assert service.wait(20) == 0  # this all took less than the five seconds between two batches, so it's sent on the way out

    sent = {}
    for path, body, packed in got:
        assert packed is None
        if path == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                assert {a.key: a.value.string_value for a in resource.resource.attributes}["service.name"] == "pg-signoff"
                for span in (s for scope in resource.scope_spans for s in scope.spans):
                    sent.setdefault(span.name, []).append(span)
    call, proposed = sent["tools/call propose_change"][0], sent["signoff.propose"][0]
    assert call.trace_id == task.get_span_context().trace_id.to_bytes(16, "big"), "it goes on with the agent's own trace"
    assert proposed.parent_span_id == call.span_id
    assert [s.parent_span_id for s in sent["signoff.run"]].count(proposed.span_id) == 2
    applied = sent["signoff.apply"][0]
    assert applied.parent_span_id == sent["signoff.decide"][0].span_id
    assert applied.links[0].span_id == proposed.span_id
    names = {
        m.name
        for path, body, _ in got
        if path == "/v1/metrics"
        for r in ExportMetricsServiceRequest.FromString(body).resource_metrics
        for scope in r.scope_metrics
        for m in scope.metrics
    }
    assert names >= {"signoff.changes", "signoff.run.duration", "signoff.wait.duration"}
