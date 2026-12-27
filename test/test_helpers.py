import re
from pathlib import Path

import pytest

import test.helpers.dot as helpers_dot_module
import test.helpers.pipeline as helpers_pipeline_module
from src.generator.helpers import add_trace_act_for_line
from src.generator.serialization import registry_to_loqi
from src.generator.utilities import code_snippet_to_registry
from src.helpers.tpg import (
    restore_trace_from_loqi,
    trace_acts_from_loqi,
    trace_state_from_loqi,
)
from src.model.rules import InterruptionType
from src.model.situation import SemanticValue, SuspendedInterruption, Type, TypeKind
from test.helpers import (
    TEST_DATA_DIR,
    load_dataset_code,
    render_trace_acts_artifacts,
    resolve_test_output_dir,
    trace_acts_to_dot,
)
from test.helpers.trace import TraceBuilder, ast_node


def test_trace_acts_from_loqi_restores_trace_chain() -> None:
    code = """
    x = 1
    y = 2
    """
    source_registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(source_registry, 1)
    add_trace_act_for_line(source_registry, 2)
    _serializer, loqi_text = registry_to_loqi(source_registry)

    target_registry = code_snippet_to_registry(code, language="python")
    trace_acts = trace_acts_from_loqi(loqi_text, target_registry)

    expected = [
        (
            trace_act.action.ast_id,
            trace_act.action.rule.role,
            trace_act.used_transition.from_role if trace_act.used_transition else None,
            trace_act.used_transition.to_role if trace_act.used_transition else None,
        )
        for trace_act in source_registry.trace_acts
    ]
    actual = [
        (
            trace_act.action.ast_id,
            trace_act.action.rule.role,
            trace_act.used_transition.from_role if trace_act.used_transition else None,
            trace_act.used_transition.to_role if trace_act.used_transition else None,
        )
        for trace_act in trace_acts
    ]

    assert actual == expected
    assert target_registry.trace_acts == trace_acts


def test_trace_acts_from_loqi_orders_chain_by_directly_before_of() -> None:
    code = """
    x = 1
    y = 2
    """
    source_registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(source_registry, 1)
    add_trace_act_for_line(source_registry, 2)
    _serializer, loqi_text = registry_to_loqi(source_registry)

    trace_act_blocks = re.findall(
        r"(?:var\s+\w+\s*=\s*)?obj\s+[A-Za-z_][A-Za-z0-9_]*\s*:\s*TraceAct\s*\{.*?\}\n?",
        loqi_text,
        re.DOTALL,
    )
    reordered_loqi = loqi_text
    for trace_act_block in trace_act_blocks:
        reordered_loqi = reordered_loqi.replace(trace_act_block, "", 1)
    reordered_loqi += "\n" + "\n".join(reversed(trace_act_blocks))

    target_registry = code_snippet_to_registry(code, language="python")
    trace_acts = trace_acts_from_loqi(reordered_loqi, target_registry)

    assert [trace_act.action.rule.role for trace_act in trace_acts] == [
        trace_act.action.rule.role for trace_act in source_registry.trace_acts
    ]


def test_trace_state_from_loqi_replaces_registry_state() -> None:
    code = """
    x = 1
    """
    registry = code_snippet_to_registry(code, language="python")
    loqi_text = """
    var S = obj trace_state_break : TraceState {
        interruption_mode = InterruptionType:break;
    }
    """

    trace_state = trace_state_from_loqi(loqi_text, registry)

    assert trace_state is not None
    assert trace_state.interruption_mode.value == "break"
    assert registry.trace_state is trace_state
    assert registry.variables["S"] is trace_state


def test_interruption_restores_the_exact_value_of_a_repeated_action() -> None:
    builder = TraceBuilder(ast_node(1, "program_entry_point"))
    action = builder.action(1, builder.construct(1))
    value = SemanticValue(None, type=Type(2, "user_type", "Result", TypeKind.VALUE))
    action.values = [SemanticValue(None), value]
    action.bind_values()
    builder.act(action, value=action.values[0])
    builder.act(action, value=value)
    registry = builder.registry
    registry.trace_state.interruption_mode = InterruptionType.RETURN
    registry.trace_state.interruption_semantic = value
    registry.trace_state.suspended = SuspendedInterruption(
        InterruptionType.NONE, below=SuspendedInterruption(InterruptionType.EXCEPTION, action.values[0])
    )
    serializer, text = registry_to_loqi(registry)
    assert f"hasInterruptionSemantic({serializer.object_name(value)});" in text

    registry.trace_state.interruption_semantic = None
    registry.trace_state.suspended = None
    acts, state = restore_trace_from_loqi(text, registry)
    assert state is not None
    assert state.interruption_semantic is acts[-1].value is value
    assert state.suspended and state.suspended.interruption_mode is InterruptionType.NONE
    assert state.suspended.below and state.suspended.below.interruption_semantic is acts[0].value
    assert state.suspended.below.interruption_mode is InterruptionType.EXCEPTION
    assert acts[0].value is not value


@pytest.mark.parametrize("target", ["missing", "saved"])
def test_invalid_suspended_chain_keeps_current_state(target: str) -> None:
    registry = TraceBuilder(ast_node(1, "program_entry_point")).registry
    before = registry.trace_state
    text = f"""
    var S = obj state : TraceState {{
        interruption_mode = InterruptionType:none;
        hasSuspended(saved);
    }}
    obj saved : SuspendedInterruption {{
        interruption_mode = InterruptionType:break;
        below({target});
    }}
    """
    with pytest.raises(LookupError, match=target):
        trace_state_from_loqi(text, registry)
    assert registry.trace_state is before


def test_restore_trace_from_loqi_restores_state_and_trace_chain() -> None:
    code = """
    x = 1
    y = 2
    """
    source_registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(source_registry, 1)
    add_trace_act_for_line(source_registry, 2)
    _serializer, loqi_text = registry_to_loqi(source_registry)

    target_registry = code_snippet_to_registry(code, language="python")
    trace_acts, trace_state = restore_trace_from_loqi(loqi_text, target_registry)

    assert trace_state is target_registry.trace_state
    assert trace_state is target_registry.variables["S"]
    assert trace_acts == target_registry.trace_acts


def test_trace_acts_to_dot_groups_actions_by_construct_and_renders_artifacts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    code = """
x = 1
y = 2
"""
    registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(registry, 1)
    add_trace_act_for_line(registry, 2)

    def fake_render_dot_png(dot_text: str, path: Path) -> Path:
        path.write_bytes(dot_text.encode("utf-8"))
        return path

    monkeypatch.setattr(helpers_dot_module, "render_dot_png", fake_render_dot_png)
    monkeypatch.setenv("PNG_DOT_OUTPUT", "1")

    trace_acts = registry.trace_acts
    dot = trace_acts_to_dot(trace_acts)
    output_dir = resolve_test_output_dir(tmp_path)
    dot_path, png_path = render_trace_acts_artifacts(
        output_dir,
        trace_acts,
        filename_stem="trace-act-graph",
    )

    assert "subgraph cluster_" in dot
    assert "global_statements_structure" in dot
    assert "x: int = 1" in dot
    assert "role:" in dot
    assert dot_path.exists()
    assert png_path.exists()


def test_trace_acts_to_dot_marks_transparency_without_replacing_role_or_stop_color() -> (
    None
):
    registry = code_snippet_to_registry("x = 1", language="python")
    trace_acts = registry.trace_acts

    dot = trace_acts_to_dot(trace_acts, solver_stops={0})

    assert 'fillcolor="#e0f2fe"' in dot
    assert 'color="#b45309"' in dot
    assert "penwidth=3.0" in dot
    assert 'style="rounded,filled,diagonals,bold"' in dot


def test_trace_acts_to_dot_skips_png_when_png_dot_output_disabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    code = """
x = 1
"""
    registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(registry, 1)

    monkeypatch.setenv("PNG_DOT_OUTPUT", "0")

    def fail_render_dot_png(_dot_text: str, _path: Path) -> Path:
        raise AssertionError("render_dot_png should not be called when PNG is disabled")

    monkeypatch.setattr(helpers_dot_module, "render_dot_png", fail_render_dot_png)

    trace_acts = registry.trace_acts
    output_dir = resolve_test_output_dir(tmp_path)
    dot_path, png_path = render_trace_acts_artifacts(
        output_dir,
        trace_acts,
        filename_stem="trace-act-graph",
    )

    assert dot_path.exists()
    assert not png_path.exists()


def test_pipeline_debug_json_artifacts_skips_png_when_png_dot_output_disabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    code = """
x = 1
"""
    registry = code_snippet_to_registry(code, language="python")
    monkeypatch.setenv("PNG_DOT_OUTPUT", "false")

    def fail_render_dot_png(_dot_text: str, _path: Path) -> Path:
        raise AssertionError("render_dot_png should not be called when PNG is disabled")

    monkeypatch.setattr(helpers_pipeline_module, "render_dot_png", fail_render_dot_png)

    artifacts = helpers_pipeline_module.pipeline_debug_json_artifacts(
        tmp_path,
        registry,
        filename_stem="registry",
    )

    assert "meaning_tree_dot" in artifacts
    assert "meaning_tree_png" not in artifacts


def test_trace_acts_to_dot_labels_edges_for_non_none_interruption_mode() -> None:
    code = """
    x = 1
    y = 2
    """
    registry = code_snippet_to_registry(code, language="python")
    add_trace_act_for_line(registry, 1)
    add_trace_act_for_line(registry, 2)
    trace_acts = registry.trace_acts
    dot = trace_acts_to_dot(
        trace_acts,
        trace_act_interruptions=[(0, InterruptionType.BREAK)],
    )
    assert "break" in dot


def test_load_dataset_code_reads_file_relative_to_test_data() -> None:
    relative_path = Path("task_code") / "ctrlflow" / "bifind.py"
    code = load_dataset_code(relative_path)
    assert code == (TEST_DATA_DIR / relative_path).read_text(encoding="utf-8")


def test_load_dataset_code_rejects_path_outside_test_data() -> None:
    with pytest.raises(ValueError):
        load_dataset_code("../conftest.py")
