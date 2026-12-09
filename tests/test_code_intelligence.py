import json

from app.schemas.bug_report import BugAnalysisReport, VideoObservation
from app.services.code_intelligence import analyze_codebase
from app.services.context_builder import build_context
from app.services.repository_scanner import SourceDocument
from app.services.tree_sitter_parser import parse_source


def test_react_extraction_and_relevant_component_graph(tmp_path):
    root = tmp_path / "react"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text('{"dependencies":{"react":"^19"}}')
    (root / "src" / "Checkout.tsx").write_text(
        'import { useState } from "react";\n'
        'import PremiumSummary from "./PremiumSummary";\n'
        "export function Checkout({ amount, onSubmit }) {\n"
        "  const [premium, setPremium] = useState(amount);\n"
        '  const submit = () => fetch("/api/premium", { method: "POST" });\n'
        "  return <PremiumSummary amount={premium} onSubmit={submit} />;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "src" / "PremiumSummary.tsx").write_text(
        "export default function PremiumSummary({ amount }) {\n"
        "  return <span>{amount}</span>;\n"
        "}\n",
        encoding="utf-8",
    )

    analysis = analyze_codebase(
        root,
        "insurance premium remains unchanged after submit",
        ["src/Checkout.tsx"],
        max_results=4,
    )

    checkout = next(item for item in analysis.symbols if item.name == "Checkout")
    assert checkout.kind == "component"
    assert checkout.props == ["amount", "onSubmit"]
    assert "useState" in checkout.hooks
    assert any(
        edge.parent_file == "src/Checkout.tsx"
        and edge.child_file == "src/PremiumSummary.tsx"
        and edge.parent_component == "Checkout"
        and edge.passed_props == ["amount"]
        and edge.passed_callbacks == ["onSubmit"]
        for edge in analysis.component_dependencies
    )
    assert any(
        flow.endpoint == "/api/premium" and flow.method == "POST"
        for flow in analysis.api_flows
    )
    assert any(
        finding.state_name == "premium" and finding.updater == "setPremium"
        for finding in analysis.state_findings
    )

    phase1 = BugAnalysisReport(
        bug_summary="Premium remains unchanged.",
        reproduction_steps=["Submit a changed premium."],
        expected_behavior="Premium is recalculated.",
        actual_behavior="Premium remains unchanged.",
        framework="react",
        relevant_files=[],
        root_cause_hypotheses=[],
        suggested_solutions=[],
        recommended_test_cases=[],
        unresolved_questions=[],
        overall_confidence=0.4,
        video_observations=[VideoObservation(timestamp=0, observation="Synthetic frame.")],
        analysis_limitations=[],
    )
    bounded = build_context(phase1, analysis, max_context_chars=5000)
    assert bounded.intelligence.context_characters <= 5000
    assert bounded.source_context.files
    assert len({file.path for file in bounded.source_context.files}) == len(
        bounded.source_context.files
    )
    long_report = phase1.model_copy(update={
        "video_observations": [
            VideoObservation(timestamp=index, observation="v" * 300)
            for index in range(12)
        ],
        "suggested_solutions": ["s" * 400] * 8,
        "recommended_test_cases": ["t" * 400] * 8,
        "unresolved_questions": ["q" * 300] * 8,
        "analysis_limitations": ["l" * 300] * 12,
    })
    clipped = build_context(long_report, analysis, max_context_chars=5000)
    assert clipped.intelligence.context_characters <= 5000
    assert json.loads(clipped.prompt_context)["context_truncated"]


def test_react_state_trace_uses_exact_evidence_and_reports_missing_flow(tmp_path):
    root = tmp_path / "insurance"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text('{"dependencies":{"react":"^19"}}')
    (root / "src" / "App.jsx").write_text(
        'import { useMemo, useState } from "react";\n'
        'import PremiumView from "./PremiumView";\n'
        "export default function App() {\n"
        "  const [amount, setAmount] = useState(1000);\n"
        "  const [premium, setPremium] = useState(100);\n"
        "  const recalculated = useMemo(() => amount * 0.1, [amount]);\n"
        "  function handleSubmit() {\n"
        "    setAmount(Number(amount) + 100);\n"
        "  }\n"
        "  return <main><button onClick={handleSubmit}>Submit</button>"
        "<PremiumView amount={premium} /></main>;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "src" / "PremiumView.jsx").write_text(
        "export default function PremiumView({ amount }) {\n"
        "  return <span>{amount}</span>;\n"
        "}\n",
        encoding="utf-8",
    )
    analysis = analyze_codebase(
        root, "Amount increases but premium remains unchanged after Submit.",
        ["src/App.jsx"],
    )
    phase1 = BugAnalysisReport(
        bug_summary="Amount increases but premium remains unchanged.",
        reproduction_steps=["Submit is reported to increase Amount."],
        expected_behavior="Premium is recalculated from Amount.",
        actual_behavior="Premium remains unchanged.",
        framework="react",
        relevant_files=[],
        root_cause_hypotheses=[{
            "description": "Premium is not updated when Amount changes.",
            "evidence": ["src/App.jsx:7"],
            "confidence": 1.0,
        }],
        suggested_solutions=[],
        recommended_test_cases=[],
        unresolved_questions=[],
        overall_confidence=0.8,
        video_observations=[VideoObservation(
            timestamp=1.0,
            observation="Amount increased while premium remained unchanged.",
        )],
        analysis_limitations=[],
    )
    built = build_context(phase1, analysis, max_context_chars=30_000)
    intelligence = built.intelligence
    states = intelligence.state_analysis
    assert {item.state_name for item in states.declarations} == {"amount", "premium"}
    amount_update = next(item for item in states.updates if item.state_name == "amount")
    assert amount_update.setter == "setAmount"
    assert amount_update.updater == "handleSubmit"
    assert amount_update.reads_state == ["amount"]
    assert any(
        item.hook_name == "useMemo" and item.dependencies == ["amount"]
        for item in states.hook_dependencies
    )
    assert any(
        item.event_name == "onClick" and item.handler == "handleSubmit"
        for item in intelligence.react_analysis.event_handlers
    )
    assert any(
        edge.parent_component == "App"
        and edge.child_component == "PremiumView"
        and edge.passed_props == ["amount"]
        for edge in intelligence.component_dependencies
    )
    assert not intelligence.data_flow.input_controls_found
    assert any(
        gap.target == "premium update or recalculation"
        for gap in intelligence.data_flow.gaps
    )
    assert any(
        gap.source == "amount state" and gap.target == "premium calculation/state"
        for gap in intelligence.data_flow.gaps
    )
    correlation = intelligence.data_flow.video_correlations[0]
    assert correlation.correlation_status == "correlated"
    assert "specific click" in correlation.caveat
    evidence = next(
        item for item in intelligence.source_evidence
        if item.evidence_type == "state_update" and item.symbol == "handleSubmit"
    )
    assert evidence.file_path == "src/App.jsx"
    assert evidence.start_line == evidence.end_line == 8
    assert evidence.code.strip() == "setAmount(Number(amount) + 100);"
    assert intelligence.root_cause_assessments[0].finding_status == "inferred"
    assert intelligence.root_cause_assessments[0].confidence_level != "high"
    assert intelligence.analysis_metadata.files_parsed_successfully == 2
    assert "src/App.jsx" in intelligence.analysis_metadata.scanned_files
    assert intelligence.context_package.context_characters <= 30_000


def test_react_effect_updates_state_and_detects_input_control(tmp_path):
    root = tmp_path / "effect"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text('{"dependencies":{"react":"^19"}}')
    (root / "src" / "App.jsx").write_text(
        'import { useEffect, useState } from "react";\n'
        "export default function App() {\n"
        "  const [amount, setAmount] = useState(10);\n"
        "  const [premium, setPremium] = useState(1);\n"
        "  useEffect(() => setPremium(amount * 2), [amount]);\n"
        "  return <><input value={amount} onChange={handleChange} />{premium}</>;\n"
        "}\n",
        encoding="utf-8",
    )
    parsed = parse_source(SourceDocument(
        "src/App.jsx",
        (root / "src" / "App.jsx").read_text(encoding="utf-8"),
    ))
    assert any(item.state_name == "premium" for item in parsed.state_updates)
    assert any(
        item.hook_name == "useEffect" and item.dependencies == ["amount"]
        for item in parsed.hook_dependencies
    )
    assert parsed.input_control_locations


def test_vue_sfc_extracts_template_api_state_and_source_lines():
    source = (
        "<template>\n"
        "  <PremiumSummary />\n"
        "</template>\n"
        "<script setup lang=\"ts\">\n"
        'import { ref } from "vue";\n'
        'import PremiumSummary from "./PremiumSummary.vue";\n'
        "const premium = ref(0);\n"
        "async function submit() {\n"
        '  return fetch("/api/premium");\n'
        "}\n"
        "</script>\n"
    )

    parsed = parse_source(SourceDocument("src/Checkout.vue", source))

    assert any(symbol.name == "Checkout" and symbol.kind == "component" for symbol in parsed.symbols)
    assert any(use.component_name == "PremiumSummary" and use.line == 2 for use in parsed.component_uses)
    assert any(item.state_name == "premium" and item.location.start_line == 7 for item in parsed.state_findings)
    assert any(
        item.endpoint == "/api/premium" and item.location.start_line == 9
        and item.caller == "submit"
        for item in parsed.api_flows
    )
    assert not parsed.parse_error


def test_vue_options_api_vuex_and_pinia_state_patterns():
    options_api = parse_source(SourceDocument(
        "src/LegacyCheckout.vue",
        "<template><button /></template>\n"
        "<script>\n"
        'import { mapState, mapActions } from "vuex";\n'
        "export default {\n"
        "  props: ['amount'],\n"
        "  emits: ['submit'],\n"
        "  computed: { ...mapState(['premium']) },\n"
        "  methods: { ...mapActions(['recalculate']) }\n"
        "};\n"
        "</script>\n",
    ))
    component = next(item for item in options_api.symbols if item.name == "LegacyCheckout")
    assert component.props == ["amount"]
    assert component.emits == ["submit"]
    assert {item.library for item in options_api.state_findings} == {"Vuex"}

    pinia = parse_source(SourceDocument(
        "src/usePremium.ts",
        'import { defineStore, storeToRefs } from "pinia";\n'
        "export const usePremiumStore = defineStore('premium', {\n"
        "  state: () => ({ premium: 0 })\n"
        "});\n"
        "const state = storeToRefs(usePremiumStore());\n",
    ))
    assert any(item.kind == "composable" for item in pinia.symbols)
    assert {item.library for item in pinia.state_findings} == {"Pinia"}


def test_syntax_errors_are_reported_without_aborting_parse():
    parsed = parse_source(SourceDocument(
        "src/Broken.tsx",
        "export function Broken( { return <div>missing close",
    ))

    assert parsed.parse_error
    assert any("parse errors" in item for item in parsed.limitations)
