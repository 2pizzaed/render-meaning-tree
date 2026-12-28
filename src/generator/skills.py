"""Skills exercised by a trace, including skills labelled only on TPG errors.

These predicates describe participation, not student mastery or a replay of
CtrlFlow_check. The input trace and AST are read without advancing execution.
"""

from collections.abc import Iterator, Sequence
from dataclasses import replace

from src.ast_managers import ASTNodeManager
from src.generator.helpers.trace_features import (
    TracePredicate,
    construct_runs,
    is_function_construct,
    is_within,
)
from src.generator.registry import SituationRegistry
from src.generator.type_conversions import TypeConversionRegistry
from src.helpers.bitflags import bit
from src.model.rules import (
    EffectDeclaration,
    InterruptionStackAction,
    InterruptionType,
    StructureType,
)
from src.model.situation import (
    Action,
    CallArgument,
    CallSignature,
    Construct,
    SemanticValue,
    TraceAct,
    Type,
    ValueCategory,
)

# Идентификаторы skill из domain/main.tpg в порядке первого появления.
# Skill — умение студента: правильный исход проверки засчитывает его, ошибочный — нарушает.
SKILLS: dict[str, int] = {
    "interruption_exits_constructs": bit(0),
    "condition_value_selects_next": bit(1),
    "construct_entered_before_inner": bit(2),
    "inner_construct_finished_before_next": bit(3),
    "passed_action_repeat": bit(4),
    "containing_action_before_inner": bit(5),
    "alternative_single_branch": bit(6),
    "alternative_conditions_in_order": bit(7),
    "actions_in_order": bit(8),
    "no_early_exit_without_interruption": bit(9),
    # Метка завершения программы (conclude: true), а не умение.
    "everything_evaluated": bit(10),
    "function_body_runs_on_call": bit(11),
    "function_not_resumed_after_exit": bit(12),
    "call_return_matches_activation": bit(13),
    # Выбор определения при входе в вызов, в порядке рассуждения: где искать метод,
    # какое переопределение выполняется, какая перегрузка подходит, приоритет точной.
    "method_found_in_receiver_hierarchy": bit(14),
    "overriding_method_executed": bit(15),
    "overload_matches_arguments": bit(16),
    "overload_exact_match_preferred": bit(17),
    "nearer_definition_hides_farther": bit(18),
    "call_ignores_object_class": bit(19),
}
# Проверка значения вызова, выбранного в dropdown кнопки step-out.
CALL_VALUE_SKILL = "call_return_matches_activation"

# Умения, которые может нарушить ошибочный ответ (skill у conclude: error).
ERRORNEOUS_SKILLS: set[str] = {
    "interruption_exits_constructs",
    "condition_value_selects_next",
    "construct_entered_before_inner",
    "inner_construct_finished_before_next",
    "passed_action_repeat",
    "containing_action_before_inner",
    "alternative_single_branch",
    "alternative_conditions_in_order",
    "actions_in_order",
    "no_early_exit_without_interruption",
    "function_body_runs_on_call",
    "function_not_resumed_after_exit",
    "call_return_matches_activation",
    "method_found_in_receiver_hierarchy",
    "overriding_method_executed",
    "overload_matches_arguments",
    "overload_exact_match_preferred",
    "nearer_definition_hides_farther",
    "call_ignores_object_class",
}


def _apply_effect(
    mode: InterruptionType, effect: EffectDeclaration | None
) -> InterruptionType:
    if effect is None:
        return mode
    if (
        effect.interruption_start is not None
        and effect.interruption_start != InterruptionType.NONE
    ):
        return effect.interruption_start
    if effect.interruption_stop in {InterruptionType.ANY, mode}:
        return InterruptionType.NONE
    return mode


def _interruption_modes(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> Iterator[tuple[TraceAct, InterruptionType]]:
    mode = InterruptionType.NONE
    suspended: list[tuple[Action, InterruptionType]] = []
    for act in trace:
        yield act, mode
        mode = _action_mode(ast, act, mode)
        action = act.action
        transition = act.used_transition
        effect = transition.effects if transition else None
        mode = _apply_effect(mode, effect)
        change = effect.interruption_stack if effect else None
        if change is None and action.effects:
            change = action.effects.interruption_stack
        # При вынужденном выходе эффект берётся у роли, открывшей уровень стека.
        if (
            transition is None and action.rule.role == "END"
            and suspended and suspended[-1][0].parent is action.parent
        ):
            exit_effect = suspended[-1][0].rule.effects
            change = exit_effect.interruption_stack if exit_effect else InterruptionStackAction.POP
        if change is InterruptionStackAction.PUSH:
            suspended.append((action, mode))
            mode = InterruptionType.NONE
        elif change in {InterruptionStackAction.POP, InterruptionStackAction.POP_OR_TERMINATE} and suspended:
            _, saved = suspended.pop()
            if (
                change is InterruptionStackAction.POP_OR_TERMINATE
                and mode == saved == InterruptionType.EXCEPTION
            ):
                mode = InterruptionType.FATAL
            elif mode is InterruptionType.NONE:
                mode = saved


def _action_mode(
    ast: ASTNodeManager, act: TraceAct, mode: InterruptionType
) -> InterruptionType:
    effect = act.action.effects or act.action.rule.effects
    if effect is not None:
        return _apply_effect(mode, effect)
    if act.action.rule.role in {"BEGIN", "END"} or act.action.ast_id is None:
        return mode
    node = ast.get(act.action.ast_id)
    node_modes = {
        "break_statement": InterruptionType.BREAK,
        "continue_statement": InterruptionType.CONTINUE,
        "return_statement": InterruptionType.RETURN,
    }
    return node_modes.get(node["type"], mode) if node is not None else mode


def has_interruption_exits_constructs(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """An active interruption caused a construct exit (main.tpg, steps 3.2/7)."""
    return any(
        mode != InterruptionType.NONE
        and act.action.rule.role == "END"
        and ast.exists(act.action.parent.ast_id)
        for act, mode in _interruption_modes(ast, trace)
    )


def has_condition_value_selects_next(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A used transition depends on a condition value (5.2.2.5/creditCondition)."""
    return any(
        act.used_transition is not None
        and act.used_transition.constraints is not None
        and act.used_transition.constraints.condition_value is not None
        and ast.exists(act.action.parent.ast_id)
        for act in trace
    )


def has_construct_entered_before_inner(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """Execution crossed an explicit construct entry (5.2.1)."""
    return any(
        act.action.rule.role == "BEGIN"
        and act.action.is_opaque
        and act.action.parent.rule.kind.structure is not StructureType.PROGRAM
        and ast.exists(act.action.parent.ast_id)
        for act in trace
    )


def has_inner_construct_finished_before_next(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A nested/unfolded construct finished before a subsequent step (5.2.3)."""
    for run in construct_runs(trace):
        if run.end is None or not ast.exists(run.construct.ast_id):
            continue
        if (
            run.parent is None
            and run.construct.parent is None
            and run.acts[0].unfolded_from is None
        ):
            continue
        if run.parent is not None:
            end = run.parent.end + 1 if run.parent.end is not None else len(trace)
            if any(act.action.is_opaque for act in trace[run.end + 1 : end]):
                return True
            continue
        if any(
            act.action.is_opaque and not is_within(act.action.parent, run.construct)
            for act in trace[run.end + 1 :]
        ):
            return True
    return False


def has_passed_action_repeat(ast: ASTNodeManager, trace: Sequence[TraceAct]) -> bool:
    """A performed step is subject to repeat restrictions, even outside loops.

    main.tpg rejects reselecting a completed action and credits valid repeats;
    participation does not require an actual duplicate or an incorrect answer.
    """
    return any(
        act.action.rule.role not in {"BEGIN", "END"}
        and act.action.is_opaque
        and act.action.ast_id is not None
        and ast.exists(act.action.ast_id)
        for act in trace
    )


def has_containing_action_before_inner(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """An explicit containing action precedes its postorder unfolding (5.2.2.1)."""
    for run in construct_runs(trace):
        if run.construct.rule.preorder or not run.acts[0].action.is_opaque:
            continue
        if not ast.exists(run.construct.ast_id):
            continue
        initiating = run.acts[0].unfolded_from
        if initiating is None:
            initiating = next(
                (
                    act.action
                    for act in reversed(trace[: run.begin])
                    if act.action.ast_id == run.construct.ast_id
                    and act.action.parent is not run.construct
                    and act.action.rule.role not in {"BEGIN", "END"}
                ),
                None,
            )
        if initiating is None or not initiating.is_opaque:
            continue
        if not any(act.action is initiating for act in trace[: run.begin]):
            continue
        end = run.end if run.end is not None else len(trace)
        if any(act.action.is_opaque for act in trace[run.begin + 1 : end]):
            return True
    return False


def has_alternative_single_branch(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A branch of an alternative was selected (5.2.2.2)."""
    return any(
        act.action.parent.rule.kind.structure is StructureType.ALTERNATIVE
        and (
            act.action.rule.generalization == "branch"
            or act.action.rule.role in {"if_branch", "else_branch"}
        )
        and ast.exists(act.action.parent.ast_id)
        for act in trace
    )


def has_alternative_conditions_in_order(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """At least two distinct conditions were checked in one activation (5.2.2.3)."""
    return any(
        run.construct.rule.kind.structure is StructureType.ALTERNATIVE
        and ast.exists(run.construct.ast_id)
        and len(
            {
                act.action.ast_id
                for act in run.acts
                if act.action.rule.kind.condition
            }
        )
        > 1
        for run in construct_runs(trace)
    )


def has_actions_in_order(ast: ASTNodeManager, trace: Sequence[TraceAct]) -> bool:
    """Distinct explicit actions occurred at the same level (5.2.2.2-3)."""
    return any(
        ast.exists(run.construct.ast_id)
        and len(
            {
                id(act.action)
                for act in run.acts
                if act.action.is_opaque and act.action.rule.role not in {"BEGIN", "END"}
            }
        )
        > 1
        for run in construct_runs(trace)
    )


def has_no_early_exit_without_interruption(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """An executed role offers an END transition requiring interruption (5.2.2.4).

    Only an opaque END counts: the student can select it, so the check graph can judge
    an early exit. A transparent END (break exit of a loop body) is never a student step.
    """
    for act, mode in _interruption_modes(ast, trace):
        if _action_mode(ast, act, mode) != InterruptionType.NONE or not ast.exists(
            act.action.parent.ast_id
        ):
            continue
        if act.action.rule.role in {"BEGIN", "END"}:
            continue
        end = act.action.parent.rule.action_declaration_by_role("END")
        if end is None or not end.is_opaque:
            continue
        for transition in act.action.possible_transitions():
            if transition.to_role != "END" or transition.constraints is None:
                continue
            if transition.constraints.interruption_mode in {
                InterruptionType.BREAK,
                InterruptionType.CONTINUE,
                InterruptionType.RETURN,
                InterruptionType.EXCEPTION,
            }:
                return True
    return False


def has_function_body_runs_on_call(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A function body was entered, rather than merely declared (step 3.1)."""
    return any(
        act.action.rule.role == "BEGIN"
        and is_function_construct(ast, act.action.parent)
        for act in trace
    )


def has_function_not_resumed_after_exit(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A function activation finished (step 3.1); a later call may enter it again."""
    return any(
        run.end is not None and is_function_construct(ast, run.construct)
        for run in construct_runs(trace)
    )


def has_call_return_matches_activation(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A call exit names its activation: END of an annotated call carries a hint (step 6)."""
    return any(
        act.action.rule.role == "END"
        and act.action.annotation is not None
        and isinstance(act.value, SemanticValue)
        and bool(act.value.hint)
        and ast.exists(act.action.parent.ast_id)
        for act in trace
    )


def call_bindings(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> Iterator[tuple[SituationRegistry, CallSignature, CallSignature]]:
    """Read actual/formal signature pairs from accepted procedure-entry acts."""
    frames: list[tuple[Construct, Type | None]] = []
    for act in trace:
        procedure = act.action.parent
        if act.action.rule.role == "END" and frames and frames[-1][0] is procedure:
            frames.pop()
            continue
        source = act.unfolded_from
        registry = act.situation
        if (
            act.action.rule.role != "BEGIN"
            or not procedure.rule.kind.procedure
            or not ast.exists(procedure.ast_id)
            or source is None
            or not isinstance(registry, SituationRegistry)
        ):
            continue
        actual = registry.call_signatures.get(source.parent.ast_id)
        formal = next(
            (s for s in registry.call_signatures.values() if s.procedure_body is procedure),
            None,
        )
        if actual is not None and actual.call is source.parent and formal is not None:
            if registry.code.language == "python":
                # У одного self.f() в разных вызовах может быть разный класс объекта.
                if frames and actual.uses_current_object and actual.object_class is None:
                    actual = replace(actual, object_class=frames[-1][1])
                frames.append((procedure, actual.object_class))
            yield registry, actual, formal


def _owner_reachable(actual: CallSignature, formal: CallSignature) -> bool:
    """Mirror of TPG ``ownerReachable``: receiver class or ancestor, or both without class."""
    owner = actual.lookup_owner
    if owner is None or formal.owner is None:
        return owner is formal.owner and not actual.missing_receiver_class
    return formal.owner in owner.with_ancestors()


def _same_parameter_types(first: CallSignature, second: CallSignature) -> bool:
    return len(first.arguments) == len(second.arguments) and all(
        left.type is right.type for left, right in zip(first.arguments, second.arguments)
    )


def _other_definitions(
    registry: SituationRegistry, actual: CallSignature, formal: CallSignature | None
) -> Iterator[CallSignature]:
    """Other definitions of the same name after name hiding at this call."""
    hidden = registry.hidden_definitions(actual)
    return (
        other
        for other in registry.call_signatures.values()
        if other is not formal
        and other.call is None
        and other.name == actual.name
        and other not in hidden
    )


def has_method_found_in_receiver_hierarchy(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A definition with the call's name exists outside the receiver's class chain."""
    return any(
        not _owner_reachable(actual, other)
        for registry, actual, formal in call_bindings(ast, trace)
        for other in _other_definitions(registry, actual, formal)
    )


def has_nearer_definition_hides_farther(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """Name lookup excluded at least one ancestor method before overload resolution."""
    return any(
        # Приоритет реализации класса в Java относится к выбору тела по сигнатуре.
        registry.code.language != "java" and registry.hidden_definitions(actual)
        for registry, actual, _ in call_bindings(ast, trace)
    )


def has_overriding_method_executed(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """The executed method overrides a visible declaration."""
    return any(
        not actual.fixed_dispatch
        and _owner_reachable(actual, other)
        and (registry.code.language == "java" or other not in registry.hidden_definitions(actual))
        for registry, actual, formal in call_bindings(ast, trace)
        for other in formal.overrides
    )


def has_call_ignores_object_class(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A fixed lookup type distinguishes methods with the same parameters."""
    return any(
        other.owner is not None
        and (
            other.owner in formal.owner.with_ancestors()[1:]
            or actual.declared_owner in other.owner.with_ancestors()[1:]
        )
        and _same_parameter_types(formal, other)
        for registry, actual, formal in call_bindings(ast, trace)
        if actual.fixed_dispatch and formal.owner is not None
        for other in _other_definitions(registry, actual, formal)
    )


def has_overload_matches_arguments(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """Another reachable definition with the call's name has different parameters."""
    return any(
        _owner_reachable(actual, other) and not _same_parameter_types(formal, other)
        for registry, actual, formal in call_bindings(ast, trace)
        for other in _other_definitions(registry, actual, formal)
    )


def _argument_fits(
    argument: CallArgument, parameter: CallArgument, conversions: TypeConversionRegistry
) -> bool:
    """Mirror argumentFits, including untyped arguments and mutable C++ references."""
    if parameter.passed_by_explicit_reference and not parameter.is_const:
        return (
            argument.value_category is ValueCategory.LVALUE
            and not argument.is_const
            and argument.type is not None
            and parameter.type is not None
            and parameter.type in argument.type.with_ancestors()
        )
    if argument.type is None or parameter.type is None:
        return True
    return conversions.can_convert_value(argument.type, parameter.type)


def applicable_definitions(
    registry: SituationRegistry, actual: CallSignature, exclude: CallSignature | None = None
) -> Iterator[CallSignature]:
    """Visible definitions accepting the supplied arguments before overload ranking."""
    conversions = None
    for other in _other_definitions(registry, actual, exclude):
        if not _owner_reachable(actual, other):
            continue
        if not other.required_arg_count <= actual.total_arg_count <= other.total_arg_count:
            continue
        if conversions is None:
            conversions = TypeConversionRegistry(registry.code.language)
        if all(
            _argument_fits(arg, param, conversions)
            for arg, param in zip(actual.arguments, other.arguments, strict=False)
        ):
            yield other


def has_overload_exact_match_preferred(
    ast: ASTNodeManager, trace: Sequence[TraceAct]
) -> bool:
    """A resolved call used exact matching or inheritance to beat another applicable overload."""
    return any(
        not _same_parameter_types(formal, other)
        and all(param.type is not None for param in other.arguments[:actual.total_arg_count])
        for registry, actual, formal in call_bindings(ast, trace)
        if actual.arguments and all(arg.type is not None for arg in actual.arguments)
        for other in applicable_definitions(registry, actual, formal)
    )


def is_everything_evaluated(ast: ASTNodeManager, trace: Sequence[TraceAct]) -> bool:
    """Program-completion marker (step 2a), deliberately excluded from skills."""
    return bool(trace) and (
        trace[-1].action.rule.role == "END"
        and trace[-1].action.parent.rule.kind.structure is StructureType.PROGRAM
        and ast.exists(trace[-1].action.parent.ast_id)
    )


SKILL_PREDICATES: dict[str, TracePredicate] = {
    "interruption_exits_constructs": has_interruption_exits_constructs,
    "condition_value_selects_next": has_condition_value_selects_next,
    "construct_entered_before_inner": has_construct_entered_before_inner,
    "inner_construct_finished_before_next": has_inner_construct_finished_before_next,
    "passed_action_repeat": has_passed_action_repeat,
    "containing_action_before_inner": has_containing_action_before_inner,
    "alternative_single_branch": has_alternative_single_branch,
    "alternative_conditions_in_order": has_alternative_conditions_in_order,
    "actions_in_order": has_actions_in_order,
    "no_early_exit_without_interruption": has_no_early_exit_without_interruption,
    "function_body_runs_on_call": has_function_body_runs_on_call,
    "function_not_resumed_after_exit": has_function_not_resumed_after_exit,
    "call_return_matches_activation": has_call_return_matches_activation,
    "method_found_in_receiver_hierarchy": has_method_found_in_receiver_hierarchy,
    "overriding_method_executed": has_overriding_method_executed,
    "overload_matches_arguments": has_overload_matches_arguments,
    "overload_exact_match_preferred": has_overload_exact_match_preferred,
    "nearer_definition_hides_farther": has_nearer_definition_hides_farther,
    "call_ignores_object_class": has_call_ignores_object_class,
}


def collect_skills(ast: ASTNodeManager, trace: Sequence[TraceAct]) -> set[str]:
    """Collect participating skills, not the verdicts of a student-answer check."""
    return {
        name for name, predicate in SKILL_PREDICATES.items() if predicate(ast, trace)
    }
