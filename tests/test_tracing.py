"""One incident = one trace: our root span, ADK's agent/model/tool spans, our tool spans."""

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from incidentpilot.tracing import incident_span, record_result, set_attributes, trace_id

from .test_multi_agent import FINDINGS, call, run, submit, text

EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)


def test_b2_run_is_one_trace_with_nested_agent_and_tool_spans():
    EXPORTER.clear()
    with incident_span("incident demo b2", fault="demo", system="b2") as root:
        result, _ = run({
            "orchestrator": [call("get_anomalies"), call("cluster_specialist", request="pods?"), submit()],
            "cluster_specialist": [call("get_cluster_state", namespace="boutique"), text(FINDINGS)],
            "critic": [text('{"verdict": "accept", "reasons": []}')],
        })
        set_attributes(root, {"predicted": result.diagnosis.root_cause_service, "top1": True})
        tid = trace_id(root)

    spans = EXPORTER.get_finished_spans()
    assert {format(s.context.trace_id, "032x") for s in spans} == {tid}     # everything in one trace
    by_name = {s.name: s for s in spans}
    root_span = by_name["incident demo b2"]
    assert root_span.attributes["incidentpilot.predicted"] == "paymentservice"

    tool = by_name["tool get_cluster_state"]
    assert tool.attributes["incidentpilot.call_id"] == "c2"
    assert tool.attributes["incidentpilot.tool.output_chars"] > 0

    # walk up: our tool span -> ADK execute_tool -> ... -> root
    parents = {s.context.span_id: s for s in spans}
    chain, node = [], tool
    while node.parent is not None:
        node = parents[node.parent.span_id]
        chain.append(node.name)
    assert chain[0] == "execute_tool get_cluster_state"
    assert "invoke_agent cluster_specialist" in chain and "invoke_agent orchestrator" in chain
    assert chain[-1] == "incident demo b2"

    model_calls = [s for s in spans if s.name.startswith("generate_content")]
    assert sum(s.attributes.get("gen_ai.usage.input_tokens", 0) for s in model_calls) == result.input_tokens


def test_results_recorded_after_the_span_closed_still_land_in_the_trace():
    EXPORTER.clear()
    with incident_span("incident demo b1", fault="demo", system="b1") as root:
        tid = trace_id(root)
    record_result(root, {"top1": True, "predicted": "paymentservice"})   # after the span ended
    spans = {s.name: s for s in EXPORTER.get_finished_spans()}
    result = spans["incident result"]
    assert format(result.context.trace_id, "032x") == tid
    assert result.parent.span_id == spans["incident demo b1"].context.span_id
    assert result.attributes["incidentpilot.top1"] is True

