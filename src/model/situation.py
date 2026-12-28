from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from src.ast_managers import CodeManager
from src.model.rules import (
    ActionDeclaration,
    ConstructDeclaration,
    EffectDeclaration,
    InterruptionType,
    TransitionDeclaration,
)
from src.types import Node


class SituationContext(Protocol):
    @property
    def code(self) -> CodeManager: ...

    @property
    def rules(self) -> list[ConstructDeclaration]: ...

    @property
    def trace_acts(self) -> list[TraceAct]: ...

    def get_construct_for(self, ast_id: int) -> Construct | None: ...

    def get_actions_for(self, ast_id: int) -> list[Action]: ...

    def get_related_actions(self, construct: Construct) -> list[Action]: ...

    def add(self, object: Any): ...


class OrderedChain[T](Protocol):
    @property
    def chain(self) -> list[T]: ...

    @property
    def chain_order(self) -> int: ...


class TypeKind(StrEnum):
    VALUE = "value"
    POINTER = "pointer"
    REFERENCE = "reference"


class MethodDispatchKind(StrEnum):
    UNKNOWN = "unknown"
    STATIC = "static"
    NON_VIRTUAL = "non_virtual"
    VIRTUAL = "virtual"
    EXPLICIT = "explicit"


class ValueCategory(StrEnum):
    UNKNOWN = "unknown"
    LVALUE = "lvalue"
    RVALUE = "rvalue"


@dataclass(eq=False, slots=True)
class Type:
    """Тип из AST; одинаковые употребления разделяют один объект ситуации."""

    ast_id: int
    ast_type: str
    name: str
    kind: TypeKind
    is_abstract: bool | None = None
    is_primitive: bool = False
    parents: list[Type] = field(default_factory=list)
    implicitly_casts_to: list[Type] = field(default_factory=list)
    # Предопределённый объект языкового тега: экспортируется ссылкой, без объявления.
    domain_id: str | None = None
    # Для преобразований важен const, для сравнения классов за указателями — нет.
    builtin_id: str | None = None
    is_const: bool = False
    target_type: Type | None = None
    unqualified: Type | None = None

    def with_ancestors(self) -> list[Type]:
        """Этот тип и все его предки, начиная с ближайших."""
        chain: list[Type] = [self]
        for current in chain:
            chain.extend(parent for parent in current.parents if parent not in chain)
        return chain


@dataclass(eq=False, slots=True)
class CallArgument:
    ast_id: int
    type: Type | None
    is_default: bool
    next_argument: CallArgument | None = None
    value_category: ValueCategory = ValueCategory.UNKNOWN
    is_const: bool = False
    passed_by_explicit_reference: bool = False


@dataclass(eq=False, slots=True)
class CallSignature:
    """Сигнатура объявления (в том числе абстрактного) либо места вызова."""

    ast_id: int
    name: str
    arguments: list[CallArgument]
    dispatch: MethodDispatchKind = MethodDispatchKind.UNKNOWN
    owner: Type | None = None
    return_type: Type | None = None
    procedure_body: Construct | None = None
    call: Construct | None = None
    declared_owner: Type | None = None
    # Класс объекта-получателя, если он виден по коду: в LOQI попадает через значения
    # действия receiver, а не через сигнатуру.
    object_class: Type | None = None
    hides: list[CallSignature] = field(default_factory=list)
    is_abstract: bool = False
    overrides: list[CallSignature] = field(default_factory=list)
    is_const_method: bool = False

    @property
    def uses_current_object(self) -> bool:
        """Получатель берётся из кадра вызова метода, включая явный this/self."""
        if self.call is None or self.dispatch is MethodDispatchKind.STATIC:
            return False
        receivers = self.call.action_by_role("receiver")
        if not receivers:
            return self.declared_owner is not None
        node = receivers[0].ast_node
        return node is not None and node["type"] in {"self_reference", "super_class_reference"}

    @property
    def fixed_dispatch(self) -> bool:
        """Для выбора тела достаточно типа, заданного в месте вызова."""
        return self.declared_owner is not None and self.dispatch in {
            MethodDispatchKind.EXPLICIT,
            MethodDispatchKind.STATIC,
            MethodDispatchKind.NON_VIRTUAL,
        }

    @property
    def lookup_owner(self) -> Type | None:
        """Начало поиска при планировании, пока акта получателя ещё нет."""
        return self.declared_owner or self.object_class

    @property
    def missing_receiver_class(self) -> bool:
        """У вызова есть получатель, но неизвестно, с какого класса начать поиск."""
        return (
            self.lookup_owner is None
            and self.call is not None
            and bool(self.call.action_by_role("receiver"))
        )

    @property
    def required_arg_count(self) -> int:
        return sum(not argument.is_default for argument in self.arguments)

    @property
    def total_arg_count(self) -> int:
        return len(self.arguments)


@dataclass(slots=True)
class Action:
    ast_id: int | None
    values: list[SemanticValue]
    rule: ActionDeclaration
    parent: Construct
    owner: SituationContext
    effects: EffectDeclaration | None = None
    ast_type: str | None = None
    assumed_value: bool | None = None
    # Ручная цепочка из комментария <! … >; в LOQI не сериализуется.
    annotation: ValueAnnotation | None = None
    # Порядок регистрации в реестре до переноса BEGIN и END на границы цепочки.
    registration_order: int = field(default=-1, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        self.bind_values()

    def bind_values(self) -> None:
        for index, value in enumerate(self.values):
            value.owner = self
            value.index = index
            value._chain = self.values

    @property
    def chain(self) -> list[Action]:
        return self.owner.get_related_actions(self.parent)

    @property
    def ast_node(self) -> Node | None:
        return (
            self.owner.code.get_node_by_id(self.ast_id)
            if self.ast_id is not None
            else None
        )

    def is_empty(self) -> bool:
        return self.ast_id == -1

    def consumed_value_count(self) -> int:
        """Сколько значений цепочки израсходовала трасса: по одному на акт действия.

        Акт с явной ссылкой на значение расходует цепочку до этого значения включительно.
        """
        acts = [
            trace_act for trace_act in self.owner.trace_acts if trace_act.action is self
        ]
        explicit_count = 1 + max(
            (act.value.index for act in acts if isinstance(act.value, SemanticValue)),
            default=-1,
        )
        inferred_count = sum(1 for act in acts if act.value is None)
        return max(explicit_count, inferred_count)

    def possible_transitions(self) -> list[TransitionDeclaration]:
        return self.parent.rule.compiled_transitions_for_action(self.rule)

    @property
    def chain_order(self) -> int:
        return _chain_order(self.chain, self)

    def is_atomic(self) -> bool:
        return self.expands_to() is None

    @property
    def is_opaque(self) -> bool:
        return self.rule.is_opaque

    @property
    def is_condition(self) -> bool:
        return self.rule.kind.condition

    @property
    def is_annotatable(self) -> bool:
        """Правило разрешает задать цепочку значений разметкой ``<! … >``."""
        return self.rule.kind.annotated

    def expands_to(self) -> Construct | None:
        if self.ast_id is None:
            return None
        construct = self.owner.get_construct_for(self.ast_id)
        # Узел действия может совпадать с узлом его конструкта (BEGIN/END, case_exit):
        # такое действие ничего не раскрывает, как и в TPG.
        return construct if construct is not self.parent else None


@dataclass(slots=True)
class Construct:
    parent: Construct | None
    ast_id: int
    rule: ConstructDeclaration
    owner: SituationContext
    is_wrapper: bool = False

    def __post_init__(self):
        self.begin_action()
        self.end_action()

    @property
    def ast_node(self) -> Node:
        result = self.owner.code.get_node_by_id(self.ast_id)
        if not result:
            raise ValueError(f"AST node with id {self.ast_id} not found")
        return result

    @property
    def actions(self) -> list[Action]:
        return self.owner.get_related_actions(self)

    def action_by_role(self, role: str) -> list[Action]:
        return [action for action in self.actions if action.rule.role == role]

    def begin_action(self) -> Action:
        return self._ensure_boundary_action("BEGIN")

    def end_action(self) -> Action:
        return self._ensure_boundary_action("END")

    def _ensure_boundary_action(self, role: str) -> Action:
        existing = self.action_by_role(role)
        if existing:
            return existing[0]

        rule = next(filter(lambda action: action.role == role, self.rule.actions), None)
        if not rule:
            raise ValueError(f"Rule for {role} not found in construct {self.rule.name}")

        action = Action(
            ast_id=self.ast_id,
            values=[],
            rule=rule,
            parent=self,
            owner=self.owner,
        )
        self.owner.add(action)
        return action


@dataclass(slots=True)
class TraceAct:
    action: Action
    used_transition: TransitionDeclaration | None
    situation: SituationContext
    value: Any | None = None
    # Заполняется только у BEGIN-акта развёрнутого конструкта: действие, из которого
    # конструкт развёрнут. Для preorder-конструктов по этой связи граф добавляет
    # действие в трассу уже после END конструкта.
    unfolded_from: Action | None = None

    @property
    def chain(self) -> list[TraceAct]:
        return self.situation.trace_acts

    @property
    def chain_order(self) -> int:
        return _chain_order(self.chain, self)


@dataclass(slots=True)
class SuspendedInterruption:
    interruption_mode: InterruptionType
    interruption_semantic: SemanticValue | None = None
    below: SuspendedInterruption | None = None


@dataclass(slots=True)
class TraceState:
    interruption_mode: InterruptionType
    interruption_semantic: SemanticValue | None = None
    suspended: SuspendedInterruption | None = None


@dataclass(frozen=True, slots=True)
class ValueAnnotation:
    """Цепочка значений действия, заданная вручную комментарием ``<! … >``."""

    # У условия - True/False, у вызова - None (только подсказка для трассы).
    values: tuple[bool | None, ...]
    # Подсказки значений по позициям; None - подсказка по умолчанию.
    hints: tuple[str | None, ...]
    # Каноническая запись маркера для сообщений.
    marker: str
    line: int | None

    def semantic_values(self, count: int | None = None) -> list[SemanticValue]:
        """Новые значения первых ``count`` позиций цепочки (по умолчанию всей)."""
        return [
            SemanticValue(value, hint_override=hint)
            for value, hint in zip(self.values[:count], self.hints, strict=False)
        ]


@dataclass(slots=True)
class SemanticValue:
    # None отключает только логическую часть значения.
    bool_value: bool | None
    hint_override: str | None = None
    used: bool = False
    # Тип значения при этом выполнении действия, например класс получателя вызова.
    type: Type | None = None
    owner: Action | None = None
    index: int = 0
    _chain: list[SemanticValue] | None = None

    @property
    def hint(self) -> str:
        if self.hint_override is not None:
            return self.hint_override
        return "" if self.bool_value is None else str(self.bool_value)

    @property
    def chain(self) -> list[SemanticValue]:
        return self._chain or []


def _chain_order[T](chain: list[T], item: T) -> int:
    for index, candidate in enumerate(chain):
        if candidate is item:
            return index
    return len(chain)
