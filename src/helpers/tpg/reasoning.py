from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO

from src.generator.registry import SituationRegistry
from src.generator.serialization import registry_to_loqi
from src.helpers.tpg.trace import restore_trace_from_loqi
from src.model.rules import StructureType
from src.model.situation import (
    Action,
    CallSignature,
    SemanticValue,
    TraceAct,
    TraceState,
)
from src.serialization.loqi import LoqiSerializer
from src.tpg_domain import ReasoningCallError, ReasoningResult, solve_reasoning


@dataclass(frozen=True, slots=True)
class TraceStep:
    """Шаг студента для main.tpg: действие ``A`` и выбранное вместе с ним значение ``V``."""

    action: Action
    # Вызов, из которого студент возвращается (пункт dropdown step-out). Без выбора
    # граф берёт NoValue.
    value: SemanticValue | None = None


@dataclass(frozen=True, slots=True)
class PipelineReasoningOutput:
    serializer: LoqiSerializer
    loqi_file: Path
    loqi_text: str
    result: ReasoningResult
    exported_loqi: str | None
    trace_acts: list[TraceAct]
    trace_state: TraceState | None
    # Индекс последнего проверенного действия selected_trace (только для пошаговой проверки).
    step_index: int | None = None


class FindCorrectError(RuntimeError):
    """При отказе в выборе определения сохраняет сигнатуру проблемного вызова."""

    def __init__(self, output: PipelineReasoningOutput) -> None:
        super().__init__(f"findCorrect solve failed: {output.result}")
        self.unresolved_call: CallSignature | None = None
        names = {e.exception_name for e in output.result.exceptions}
        self.unknown_receiver = "UnknownReceiverClass" in names
        if not self.unknown_receiver and "AmbiguousOrMissingProcedure" not in names:
            return
        variable = output.result.variable_objects.get("actualSignature")
        if isinstance(variable, dict):
            actual = output.serializer.object_by_name(variable.get("object_name", ""))
            if isinstance(actual, CallSignature):
                self.unresolved_call = actual


@dataclass(frozen=True, slots=True)
class NextCorrectActionOutput:
    output: PipelineReasoningOutput
    # Последнее непрозрачное действие, добавленное findCorrect; None, если программа вычислена.
    action: Action | None
    finished: bool
    # Значение акта этого действия, если оно есть.
    value: SemanticValue | None = None


def solve_pipeline_reasoning(
    directory: Path,
    registry: SituationRegistry,
    *,
    model_dir: str | Path,
    filename: str = "generated-domain.loqi",
    tag: str | None = None,
    tree: str | None = None,
    verbose: bool = False,
    json_trace: bool = False,
    debug_enabled: bool = True,
    export_domain: bool = True,
    time_limit_seconds: int | None = None,
    reasoner_output_stream: TextIO | None = None,
    restore_exported_trace: bool = True,
) -> PipelineReasoningOutput:
    return _solve_pipeline_reasoning_once(
        directory,
        registry,
        model_dir=model_dir,
        filename=filename,
        tag=tag,
        tree=tree,
        verbose=verbose,
        json_trace=json_trace,
        debug_enabled=debug_enabled,
        export_domain=export_domain,
        time_limit_seconds=time_limit_seconds,
        reasoner_output_stream=reasoner_output_stream,
        restore_exported_trace=restore_exported_trace,
    )


def solve_graph_full_reasoning(
    directory: Path,
    registry: SituationRegistry,
    *,
    model_dir: str | Path,
    filename: str = "generated-domain.loqi",
    tag: str | None = None,
    tree: str | None = "findCorrect",
    verbose: bool = False,
    json_trace: bool = False,
    debug_enabled: bool = True,
    export_domain: bool = True,
    time_limit_seconds: int | None = None,
    reasoner_output_stream: TextIO | None = None,
    max_iterations: int = 100,
    solver_stops: set[int] | None = None,
    before_iteration: Callable[[SituationRegistry], None] | None = None,
) -> PipelineReasoningOutput:
    """Строить трассу вызовами findCorrect, пока она не дойдёт до END программы.

    ``before_iteration`` вызывается перед каждым вызовом рассуждателя; исключение из
    него прерывает построение, registry остаётся в состоянии последней итерации.
    """
    if max_iterations < 1:
        raise ValueError("max_iterations must be at least 1")

    previous_trace_length = len(registry.trace_acts)
    last_output: PipelineReasoningOutput | None = None

    for iteration in range(max_iterations):
        last_trace_act = registry.trace_acts[-1] if registry.trace_acts else None
        if before_iteration is not None:
            before_iteration(registry)
        try:
            last_output = _solve_pipeline_reasoning_once(
                directory,
                registry,
                model_dir=model_dir,
                filename=filename,
                tag=tag,
                tree=tree,
                verbose=verbose,
                json_trace=json_trace,
                debug_enabled=debug_enabled,
                export_domain=export_domain,
                time_limit_seconds=time_limit_seconds,
                reasoner_output_stream=reasoner_output_stream,
                restore_exported_trace=True,
            )
        except ReasoningCallError as exc:
            exc.add_note(
                f"Solve iteration {iteration + 1}; trace length {len(registry.trace_acts)}; "
                f"last trace act: {_describe_trace_act(last_trace_act)}"
            )
            raise
        if last_output.result.result is not True or last_output.result.exceptions:
            raise FindCorrectError(last_output)
        if last_output.exported_loqi is None:
            raise RuntimeError(
                "reasoner returned correct result without exported specificDomain"
            )
        if len(last_output.trace_acts) <= previous_trace_length:
            raise RuntimeError(
                "findCorrect solve did not append a trace action before reaching END"
            )
        previous_trace_length = len(last_output.trace_acts)

        current_trace_act = registry.variables.get("P")
        if solver_stops is not None and isinstance(current_trace_act, TraceAct):
            stop_index = registry.trace_act_index(current_trace_act)
            if stop_index is not None:
                solver_stops.add(stop_index)
        current_action = (
            current_trace_act.action
            if isinstance(current_trace_act, TraceAct)
            else last_output.trace_acts[-1].action
        )
        if _is_root_end_action(registry, current_action):
            return last_output

    raise RuntimeError(
        f"findCorrect did not finish after {max_iterations} iteration(s)"
    )


def check_graph_stepwise_reasoning(
    directory: Path,
    registry: SituationRegistry,
    selected_trace: Sequence[TraceStep],
    *,
    model_dir: str | Path,
    filename: str = "generated-domain.loqi",
    tag: str | None = None,
    tree: str | None = None,
    verbose: bool = False,
    json_trace: bool = False,
    debug_enabled: bool = True,
    export_domain: bool = True,
    time_limit_seconds: int | None = None,
    reasoner_output_stream: TextIO | None = None,
) -> PipelineReasoningOutput:
    if not selected_trace:
        raise ValueError("selected_trace must not be empty")

    last_output: PipelineReasoningOutput | None = None
    for index, step in enumerate(selected_trace):
        _ensure_trace_tail_as_p(registry)
        registry.variables["A"] = step.action
        if step.value is not None:
            registry.variables["V"] = step.value
        else:
            registry.variables.pop("V", None)
        last_output = _solve_pipeline_reasoning_once(
            directory,
            registry,
            model_dir=model_dir,
            filename=filename,
            tag=tag,
            tree=tree,
            verbose=verbose,
            json_trace=json_trace,
            debug_enabled=debug_enabled,
            export_domain=export_domain,
            time_limit_seconds=time_limit_seconds,
            reasoner_output_stream=reasoner_output_stream,
            restore_exported_trace=True,
        )
        last_output = replace(last_output, step_index=index)
        if last_output.result.result is not True or last_output.result.exceptions:
            return last_output
        if index < len(selected_trace) - 1 and last_output.exported_loqi is None:
            raise RuntimeError(
                "stepwise reasoning returned correct result without exported specificDomain"
            )

    if last_output is None:
        raise RuntimeError("stepwise reasoning produced no output")
    return last_output


def find_graph_next_correct_action(
    directory: Path,
    registry: SituationRegistry,
    *,
    model_dir: str | Path,
    filename: str = "generated-domain.loqi",
    tag: str | None = None,
    tree: str | None = "findCorrect",
    verbose: bool = False,
    json_trace: bool = False,
    debug_enabled: bool = True,
    export_domain: bool = True,
    time_limit_seconds: int | None = None,
    reasoner_output_stream: TextIO | None = None,
) -> NextCorrectActionOutput:
    """Один вызов findCorrect от хвоста текущей трассы registry.

    Трасса registry должна быть уже восстановлена (например, пошаговой проверкой).
    """
    _ensure_trace_tail_as_p(registry)
    registry.variables.pop("A", None)
    registry.variables.pop("V", None)
    previous_trace_length = len(registry.trace_acts)

    output = _solve_pipeline_reasoning_once(
        directory,
        registry,
        model_dir=model_dir,
        filename=filename,
        tag=tag,
        tree=tree,
        verbose=verbose,
        json_trace=json_trace,
        debug_enabled=debug_enabled,
        export_domain=export_domain,
        time_limit_seconds=time_limit_seconds,
        reasoner_output_stream=reasoner_output_stream,
        restore_exported_trace=True,
    )
    if output.result.result is not True or output.result.exceptions:
        raise RuntimeError(f"findCorrect solve failed: {output.result}")
    if output.exported_loqi is None:
        raise RuntimeError(
            "reasoner returned correct result without exported specificDomain"
        )

    # При раскрутке граф может закрыть вызов непрозрачным END и сразу завершить программу.
    tail = output.trace_acts[-1] if output.trace_acts else None
    if tail is not None and _is_root_end_action(registry, tail.action):
        return NextCorrectActionOutput(output=output, action=None, finished=True)

    opaque_acts = [
        trace_act
        for trace_act in output.trace_acts[previous_trace_length:]
        if trace_act.action.is_opaque
    ]
    if opaque_acts:
        act = opaque_acts[-1]
        value = act.value if isinstance(act.value, SemanticValue) else None
        return NextCorrectActionOutput(
            output=output, action=act.action, finished=False, value=value
        )

    raise RuntimeError(
        "findCorrect did not append an opaque trace action; "
        f"last trace act: {_describe_trace_act(tail)}"
    )


def write_pipeline_loqi(
    directory: Path,
    registry: SituationRegistry,
    *,
    filename: str = "generated-domain.loqi",
) -> tuple[LoqiSerializer, Path, str]:
    serializer, loqi_text = registry_to_loqi(registry)
    loqi_file = directory / filename
    loqi_file.write_text(loqi_text, encoding="utf-8", newline="")
    return serializer, loqi_file, loqi_text


def _solve_pipeline_reasoning_once(
    directory: Path,
    registry: SituationRegistry,
    *,
    model_dir: str | Path,
    filename: str = "generated-domain.loqi",
    tag: str | None = None,
    tree: str | None = None,
    verbose: bool = False,
    json_trace: bool = False,
    debug_enabled: bool = True,
    export_domain: bool = True,
    time_limit_seconds: int | None = None,
    reasoner_output_stream: TextIO | None = None,
    restore_exported_trace: bool = True,
) -> PipelineReasoningOutput:
    serializer, loqi_file, loqi_text = write_pipeline_loqi(
        directory,
        registry,
        filename=filename,
    )
    try:
        result = solve_reasoning(
            model_dir,
            loqi_file,
            tag=tag
            if tag is not None
            else registry.code.language.replace("c++", "cpp"),
            tree=tree,
            verbose=verbose,
            json_trace=json_trace,
            debug_enabled=debug_enabled,
            export_domain=export_domain,
            time_limit_seconds=time_limit_seconds,
            reasoner_output_stream=reasoner_output_stream,
        )
    except ReasoningCallError as exc:
        exc.add_note(f"Tree: {tree or '<default>'}; specific domain LOQI: {loqi_file}")
        raise

    exported_loqi = result.artifacts.get("specificDomain")
    if not isinstance(exported_loqi, str):
        exported_loqi = None

    trace_acts: list[TraceAct] = []
    trace_state: TraceState | None = None
    if restore_exported_trace and exported_loqi is not None:
        trace_acts, trace_state = restore_trace_from_loqi(exported_loqi, registry)

    return PipelineReasoningOutput(
        serializer=serializer,
        loqi_file=loqi_file,
        loqi_text=loqi_text,
        result=result,
        exported_loqi=exported_loqi,
        trace_acts=trace_acts,
        trace_state=trace_state,
    )


def _describe_trace_act(trace_act: TraceAct | None) -> str:
    if trace_act is None:
        return "<none>"
    action = trace_act.action
    return f"{action.parent.rule.name}.{action.rule.role} (ast {action.ast_id})"


def _ensure_trace_tail_as_p(registry: SituationRegistry) -> None:
    if registry.trace_acts:
        registry.variables["P"] = registry.trace_acts[-1]


def _is_root_end_action(
    registry: SituationRegistry,
    action: Action,
) -> bool:
    entry_point_id = registry.code.ast.find_paths_by_type("program_entry_point")[0].id
    entry_point = registry.get_construct_for(entry_point_id)
    if entry_point is None:
        return False
    return (
        action.rule.role == "END"
        and entry_point.rule.kind.structure is StructureType.PROGRAM
        and action.ast_id == entry_point.ast_id
    )
