from __future__ import annotations

from typing import Any

from src.ast_managers import CodeManager
from src.model.rules import (
    ActionDeclaration,
    CallStackAction,
    ConstructDeclaration,
    StructureType,
    TransitionDeclaration,
)
from src.model.situation import (
    Action,
    CallArgument,
    CallSignature,
    Construct,
    SemanticValue,
    SuspendedInterruption,
    TraceAct,
    TraceState,
    Type,
    TypeKind,
)
from src.serialization.adapters.rules import OPTIONAL_BOOL_VALUES
from src.serialization.loqi import (
    LoqiAdapter,
    LoqiAdapterContext,
    LoqiObjectRef,
    LoqiObjectSpec,
    LoqiProperty,
    RelationshipLink,
    _normalize_object_name,
)


def _type_reference(type_: Type) -> Type | LoqiObjectRef:
    """Сослаться на предопределённый тип без повторного объявления в ситуации."""
    return LoqiObjectRef(type_.domain_id) if type_.domain_id is not None else type_


class TypeAdapter:
    def object_name(self, obj: Type) -> str:
        return f"type_ast{obj.ast_id}"

    def type_name(self, obj: Type) -> str:
        return "Type"

    def describe(self, obj: Type, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        properties = [
            ctx.property("ast_id", obj.ast_id),
            ctx.property("ast_type", obj.ast_type),
            ctx.property("name", obj.name),
            ctx.property("kind", obj.kind),
            ctx.property("is_primitive", obj.is_primitive),
        ]
        if obj.is_abstract is not None:
            properties.append(ctx.property("is_abstract", obj.is_abstract))
        links = [ctx.relationship("hasParentType", _type_reference(parent)) for parent in obj.parents]
        links.extend(
            ctx.relationship("inheritedFrom", _type_reference(ancestor))
            for ancestor in obj.with_ancestors()[1:]
        )
        if obj.kind is TypeKind.POINTER and obj.target_type is not None:
            target = obj.target_type.unqualified or obj.target_type
            links.append(ctx.relationship("pointsTo", _type_reference(target)))
        links.extend(
            ctx.relationship("implicitlyCastsTo", _type_reference(target))
            for target in obj.implicitly_casts_to
        )
        return LoqiObjectSpec(
            properties=tuple(properties),
            relationship_links=tuple(links),
        )


class CallArgumentAdapter:
    def object_name(self, obj: CallArgument) -> str:
        return f"call_argument_ast{obj.ast_id}"

    def type_name(self, obj: CallArgument) -> str:
        return "CallArgument"

    def describe(self, obj: CallArgument, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        relationships: list[RelationshipLink] = []
        if obj.type is not None:
            relationships.append(ctx.relationship("hasType", _type_reference(obj.type)))
        if obj.next_argument is not None:
            relationships.append(
                ctx.relationship("directlyBeforeOf", obj.next_argument)
            )
        return LoqiObjectSpec(
            properties=(
                ctx.property("isDefault", obj.is_default),
                ctx.property("isConst", obj.is_const),
                ctx.property("passedByExplicitReference", obj.passed_by_explicit_reference),
                ctx.property("value_category", obj.value_category),
            ),
            relationship_links=tuple(relationships),
        )


class CallSignatureAdapter:
    def object_name(self, obj: CallSignature) -> str:
        return f"call_signature_ast{obj.ast_id}"

    def type_name(self, obj: CallSignature) -> str:
        return "CallSignature"

    def describe(self, obj: CallSignature, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        relationships: list[RelationshipLink] = []
        for name, target in (
            ("hasOwner", _type_reference(obj.owner) if obj.owner is not None else None),
            ("hasDeclaredOwner", _type_reference(obj.declared_owner) if obj.declared_owner else None),
            (
                "hasReturnType",
                _type_reference(obj.return_type)
                if obj.return_type is not None
                else None,
            ),
            ("belongsToProcedureBody", obj.procedure_body),
            ("belongsToCall", obj.call),
            ("hasArguments", obj.arguments[0] if obj.arguments else None),
        ):
            if target is not None:
                relationships.append(ctx.relationship(name, target))
        relationships.extend(ctx.relationship("hides", hidden) for hidden in obj.hides)
        relationships.extend(ctx.relationship("overrides", base) for base in obj.overrides)
        return LoqiObjectSpec(
            properties=(
                ctx.property("name", obj.name),
                ctx.property("dispatch", obj.dispatch),
                ctx.property("is_abstract", obj.is_abstract),
                ctx.property("requiredArgCount", obj.required_arg_count),
                ctx.property("totalArgCount", obj.total_arg_count),
            ),
            relationship_links=tuple(relationships),
        )


class ConstructAdapter:
    def object_name(self, obj: Construct) -> str:
        return f"construct_{obj.rule.name}_ast{obj.ast_id}"

    def type_name(self, obj: Construct) -> str:
        return "CallableUnitConstruct" if obj.rule.kind.procedure else "ConcreteConstruct"

    def describe(self, obj: Construct, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        current_object = ctx.require_current_object()
        action_refs = [
            ctx.serialize(action, backlink=("belongsTo", current_object))
            for action in obj.actions
        ]

        relationships: list[RelationshipLink] = [
            *ctx.relationship_links("hasActions", action_refs),
            ctx.relationship("derivedFrom", _serialize_construct_spec(obj.rule, ctx)),
        ]
        if obj.parent is not None:
            relationships.append(ctx.relationship("hasParent", obj.parent))

        return LoqiObjectSpec(
            properties=(*_ast_properties(obj, ctx), ctx.property("is_wrapper", obj.is_wrapper)),
            relationship_links=tuple(relationships),
        )


class ActionAdapter:
    def object_name(self, obj: Action) -> str:
        return f"{obj.parent.rule.name}__action_{obj.rule.role}_ast{obj.ast_id}"

    def type_name(self, obj: Action) -> str:
        return "ConcreteAction"

    def describe(self, obj: Action, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        # Значение израсходовано любым актом трассы, в том числе текущим P: переход от
        # условия графы выбирают по значению его акта, как и при засчитывании в одном рассуждении.
        consumed_count = obj.consumed_value_count()
        obj.bind_values()
        for index, value in enumerate(obj.values):
            value.used = index < consumed_count
        value_head = obj.values[0] if obj.values else None
        relationships: list[RelationshipLink] = [
            ctx.relationship("belongsTo", obj.parent),
            ctx.relationship("derivedFrom", _serialize_action_spec(obj.rule, ctx)),
        ]
        if value_head is not None:
            relationships.append(ctx.relationship("hasValue", value_head))
        if obj.effects is not None:
            relationships.append(ctx.relationship("hasEffects", obj.effects))

        next_action = _next_by_identity(obj.chain, obj)
        if next_action is not None:
            relationships.append(ctx.relationship("directlyBeforeOf", next_action))

        return LoqiObjectSpec(
            properties=_ast_properties(obj, ctx),
            relationship_links=tuple(relationships),
        )


class TraceActAdapter:
    def object_name(self, obj: TraceAct) -> str:
        if obj.chain_order == 0:
            return "act_root"
        return f"act_{obj.action.parent.rule.name}_{obj.action.rule.role}_{obj.chain_order}_ast{obj.action.ast_id}"

    def type_name(self, obj: TraceAct) -> str:
        return "TraceAct"

    def describe(self, obj: TraceAct, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        action_ref = ctx.serialize(obj.action)
        relationships: list[RelationshipLink] = [
            RelationshipLink(name="hasAction", targets=(action_ref,)),
        ]
        value_ref = _semantic_value_ref_for_trace_act(obj)
        if value_ref is not None:
            relationships.append(ctx.relationship("hasValue", value_ref))

        if obj.unfolded_from is not None:
            relationships.append(
                ctx.relationship("unfoldedFrom", ctx.serialize(obj.unfolded_from))
            )

        frame_act = _frame_act_for(obj)
        if frame_act is not None:
            relationships.append(ctx.relationship("inFrame", frame_act))

        if obj.used_transition is not None:
            relationships.append(
                ctx.relationship(
                    "hasTransition",
                    _serialize_transition_spec(
                        obj.used_transition,
                        obj.action.parent.rule,
                        ctx,
                        action_rule=obj.action.rule,
                    ),
                )
            )

        next_trace_act = _next_by_identity(obj.chain, obj)
        if next_trace_act is not None:
            relationships.append(ctx.relationship("directlyBeforeOf", next_trace_act))

        return LoqiObjectSpec(relationship_links=tuple(relationships))


class TraceStateAdapter:
    def object_name(self, obj: TraceState | SuspendedInterruption) -> str:
        return "trace_state" if isinstance(obj, TraceState) else "suspended"

    def type_name(self, obj: TraceState | SuspendedInterruption) -> str:
        return type(obj).__name__

    def describe(self, obj: TraceState | SuspendedInterruption, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        link = ("hasSuspended", obj.suspended) if isinstance(obj, TraceState) else ("below", obj.below)
        return LoqiObjectSpec(
            properties=(ctx.property("interruption_mode", obj.interruption_mode),),
            relationship_links=(
                *ctx.relationship_links("hasInterruptionSemantic", obj.interruption_semantic),
                *ctx.relationship_links(*link),
            ),
        )


class SemanticValueAdapter:
    def object_name(self, obj: SemanticValue) -> str:
        if obj.owner is None:
            raise ValueError("SemanticValue must belong to an Action")
        return f"semantic_value_{_semantic_scope(obj.owner)}_{obj.index}"

    def type_name(self, obj: SemanticValue) -> str:
        return "SemanticValue"

    def describe(self, obj: SemanticValue, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        relationships: list[RelationshipLink] = []
        if obj.type is not None:
            relationships.append(ctx.relationship("hasType", _type_reference(obj.type)))
        next_value = _next_by_identity(obj.chain, obj)
        if next_value is not None:
            relationships.append(ctx.relationship("directlyBeforeOf", next_value))

        return LoqiObjectSpec(
            properties=(
                ctx.property(
                    "bool_value",
                    obj.bool_value,
                    enum_name="OptionalBool",
                    value_map=OPTIONAL_BOOL_VALUES,
                ),
                ctx.property("used", obj.used),
            ),
            relationship_links=tuple(relationships),
            metadata=ctx.object_metadata({"hint": obj.hint}),
        )


def build_situation_loqi_adapters() -> dict[type[Any], LoqiAdapter[Any]]:
    return {
        Type: TypeAdapter(),
        CallArgument: CallArgumentAdapter(),
        CallSignature: CallSignatureAdapter(),
        Construct: ConstructAdapter(),
        Action: ActionAdapter(),
        TraceAct: TraceActAdapter(),
        TraceState: TraceStateAdapter(),
        SuspendedInterruption: TraceStateAdapter(),
        SemanticValue: SemanticValueAdapter(),
    }


def _semantic_value_ref_for_action(action: Action, index: int) -> LoqiObjectRef | None:
    if not action.values:
        return None
    if index < 0 or index >= len(action.values):
        return None
    return LoqiObjectRef(
        _normalize_object_name(f"semantic_value_{_semantic_scope(action)}_{index}")
    )


def _semantic_value_ref_for_trace_act(trace_act: TraceAct) -> LoqiObjectRef | None:
    if not trace_act.action.values:
        return None
    if isinstance(trace_act.value, SemanticValue):
        return _semantic_value_ref_for_action(trace_act.action, trace_act.value.index)
    return _semantic_value_ref_for_action(
        trace_act.action,
        _trace_act_value_occurrence_index(trace_act),
    )


def _frame_acts(trace_acts: list[TraceAct]) -> list[TraceAct]:
    """Кадр вызова каждого акта трассы (связь ``inFrame``).

    Кадр - акт действия func, по переходу в которое (с ``add_frame``) вошли в тело
    функции; у глобального кода - корневой акт трассы. BEGIN-акт сразу после такого
    акта открывает новый кадр, END того же конструкта его закрывает. Зеркало lambda
    ``frameAfter`` и связей ``inFrame`` в ``domain/findCorrect.tpg``.
    """
    if not trace_acts:
        return []

    stack: list[tuple[TraceAct, Construct | None]] = [(trace_acts[0], None)]
    frames: list[TraceAct] = []
    for order, trace_act in enumerate(trace_acts):
        role = trace_act.action.rule.role
        if order > 0 and role == "BEGIN" and _enters_call_frame(trace_acts[order - 1]):
            stack.append((trace_acts[order - 1], trace_act.action.parent))
        # При аварийном завершении END программы пропускает выходы из активных вызовов.
        if role == "END" and trace_act.action.parent.rule.kind.structure is StructureType.PROGRAM:
            del stack[1:]
        frames.append(stack[-1][0])
        if len(stack) > 1 and role == "END" and trace_act.action.parent is stack[-1][1]:
            stack.pop()
    return frames


def _enters_call_frame(trace_act: TraceAct) -> bool:
    transition = trace_act.used_transition
    if transition is None:
        return False
    transition = (
        _matching_compiled_transition(
            transition, trace_act.action.parent.rule, trace_act.action.rule
        )
        or transition
    )
    return (
        transition.effects is not None
        and transition.effects.call_stack is CallStackAction.ADD_FRAME
    )


def _frame_act_for(trace_act: TraceAct) -> TraceAct | None:
    chain = trace_act.chain
    order = trace_act.chain_order
    if order >= len(chain):
        return None
    return _frame_acts(chain)[order]


def _trace_act_value_occurrence_index(trace_act: TraceAct) -> int:
    chain = trace_act.chain
    order = trace_act.chain_order
    return sum(
        1
        for prior_trace_act in chain[:order]
        if prior_trace_act.action is trace_act.action
    )


def _serialize_construct_spec(
    rule: ConstructDeclaration,
    ctx: LoqiAdapterContext,
) -> LoqiObjectRef:
    return ctx.serialize(rule)


def _serialize_action_spec(
    rule: ActionDeclaration,
    ctx: LoqiAdapterContext,
) -> LoqiObjectRef:
    if rule.parent is not None:
        _serialize_construct_spec(rule.parent, ctx)
    return ctx.serialize(rule)


def _serialize_transition_spec(
    transition: TransitionDeclaration,
    construct_rule: ConstructDeclaration,
    ctx: LoqiAdapterContext,
    *,
    action_rule: ActionDeclaration | None = None,
) -> LoqiObjectRef:
    action_refs_by_role = {
        action.role: _serialize_action_spec(action, ctx)
        for action in construct_rule.actions
    }
    _serialize_construct_spec(construct_rule, ctx)
    transition = (
        _matching_compiled_transition(transition, construct_rule, action_rule)
        or transition
    )
    existing_ref = _existing_transition_ref(transition, ctx)
    if existing_ref is not None:
        return existing_ref
    return ctx.serialize(
        transition,
        state_updates={"action_refs_by_role": action_refs_by_role},
    )


def _matching_compiled_transition(
    transition: TransitionDeclaration,
    construct_rule: ConstructDeclaration,
    action_rule: ActionDeclaration | None,
) -> TransitionDeclaration | None:
    expected_from_role = (
        action_rule.role if action_rule is not None else transition.from_role
    )
    for compiled in construct_rule.compiled_transitions():
        if compiled.from_role != expected_from_role:
            continue
        if compiled.to_role != transition.to_role:
            continue
        if compiled.to_when_absent != transition.to_when_absent:
            continue
        if compiled.constraints != transition.constraints:
            continue
        return compiled
    return None


def _existing_transition_ref(
    transition: TransitionDeclaration,
    ctx: LoqiAdapterContext,
) -> LoqiObjectRef | None:
    if transition.parent is None:
        object_id = _normalize_object_name(
            f"transition_{transition.from_role}_to_{transition.to_role}"
        )
    else:
        object_id = _normalize_object_name(
            f"transition_{transition.parent.name}_{transition.from_role}_to_{transition.to_role}"
        )
    if object_id in ctx.serializer._objects_by_id:
        return LoqiObjectRef(object_id)
    return None


def _next_by_identity[T](chain: list[T], item: T) -> T | None:
    for index, existing in enumerate(chain):
        if existing is item:
            next_index = index + 1
            if next_index < len(chain):
                return chain[next_index]
            return None
    return None


def _ast_properties(obj: Action | Construct, ctx: LoqiAdapterContext) -> tuple[LoqiProperty, ...]:
    """Общие свойства ASTEntity, включая строки узла при известной позиции."""
    if isinstance(obj, Action) and obj.ast_type is not None:
        ast_type = obj.ast_type
    else:
        node = obj.ast_node
        ast_type = node.get("type") if node else None
    properties = (
        ctx.property("ast_id", obj.ast_id if obj.ast_id is not None else -1),
        ctx.property("ast_type", ast_type if isinstance(ast_type, str) else ""),
    )
    code = obj.owner.code
    line_range = (
        code.line_number_range(obj.ast_id)
        if isinstance(code, CodeManager) and obj.ast_id is not None else None
    )
    if line_range is not None:
        properties += (
            ctx.property("ast_line", line_range[0]),
            ctx.property("ast_line_end", line_range[1]),
        )
    return properties


def _semantic_scope(owner: Any) -> str:
    if isinstance(owner, Action):
        # Конструкт различает действия func разных вызовов: их ast_id - общее определение
        # функции. Имя должно быть уникальным: ссылки акта на значение строятся по нему.
        return f"action_{owner.parent.ast_id}_{owner.ast_id}_{owner.rule.role}"
    return f"owner_{id(owner)}"
