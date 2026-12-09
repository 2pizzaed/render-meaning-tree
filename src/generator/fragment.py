"""Проверка фрагмента перед генерацией задач и его метаданные."""

from __future__ import annotations

from src.ast_managers import CodeManager
from src.generator.helpers.call_graph import (
    call_graph,
    enclosing_function,
    function_name,
    recursive_functions,
)
from src.generator.registry import SituationRegistry
from src.generator.skills import call_bindings
from src.generator.value_plan import exact_loop_iterations, is_loop
from src.model.situation import CallSignature, MethodDispatchKind, Type

# Точки решения для цикломатической сложности, кроме циклов (их ищет иерархия типов).
_DECISION_TYPES = frozenset({"condition_branch", "ternary_operator"})


def fragment_rejections(
    registry: SituationRegistry, *, max_loop_iterations: int
) -> list[str]:
    """Причины, по которым фрагмент не годится для генерации задач."""
    code = registry.code
    reasons: list[str] = []
    for loop in code.ast.find_paths_by_type("loop", include_subtypes=True):
        node = code.ast.get(loop.id) or {}
        estimate = node.get("iteration_estimate")
        kind = estimate.get("kind") if isinstance(estimate, dict) else None
        if loop.type == "infinite_loop" or kind == "infinite":
            reasons.append(f"{_at(code, loop.id)}бесконечный цикл")

    recursive = recursive_functions(call_graph(registry))
    for action in registry.all_actions():
        if not action.is_condition:
            continue
        construct = action.parent
        if action.assumed_value is not None and action.ast_id == 0:
            reasons.append(f"{_at(code, construct.ast_id)}цикл без условия")
            continue
        if action.annotation is not None:
            continue
        if is_loop(construct):
            iterations = exact_loop_iterations(construct)
            if iterations is not None and iterations > max_loop_iterations:
                reasons.append(
                    f"{_at(code, construct.ast_id)}цикл выполняется {iterations} раз, "
                    f"допустимо не больше {max_loop_iterations}"
                )
        function = enclosing_function(registry, construct)
        if function.ast_id in recursive:
            reasons.append(
                f"{_at(code, action.ast_id)}условие в рекурсивной функции "
                f"{function_name(function)} требует <! … >"
            )

    for call in registry.call_signatures.values():
        if call.call is None or call.object_class is not None:
            continue
        node = code.get_node_by_id(call.ast_id) or {}
        callee, receiver = node.get("function"), node.get("receiver")
        # A::f(), super.f(), super().f() выполняют определение предка без диспетчеризации.
        if (
            isinstance(callee, dict) and callee.get("type") == "qualified_identifier"
            or isinstance(receiver, dict) and receiver.get("type") == "super_class_reference"
        ):
            continue
        overriding = _overriding_class(registry, call)
        if overriding is not None:
            reasons.append(
                f"{_at(code, call.ast_id)}класс объекта в вызове {call.name} не виден по коду, "
                f"а метод переопределён в {overriding.name}"
            )
    return list(dict.fromkeys(reasons))


def definition_choice_rejections(registry: SituationRegistry) -> list[str]:
    """Вызовы корректной трассы, где тренажёр выбрал не то определение, что Meaning Tree.

    MT разрешает вызов в объявление по объявленному типу получателя, а тренажёр входит в
    тело после диспетчеризации. Выбор совпадает, если тело - это объявление или его
    переопределение. Расхождение - неверный вердикт графа (например, сокрытие имён C++).
    """
    code = registry.code
    reasons: list[str] = []
    for _, actual, formal in call_bindings(code.ast, registry.trace_acts):
        resolved = (code.get_node_by_id(actual.ast_id) or {}).get("resolved_declaration_id")
        if not isinstance(resolved, int) or resolved in _overridden_declarations(code, formal):
            continue
        expected = registry.call_signatures.get(resolved)
        reasons.append(
            f"{_at(code, actual.ast_id)}тренажёр входит в {signature_label(formal)}, а программа "
            f"выбирает {signature_label(expected) if expected else 'другое определение'}"
        )
    return list(dict.fromkeys(reasons))


def signature_label(signature: CallSignature) -> str:
    """``A.f(int)``; у параметра без типа - ``_``."""
    owner = f"{signature.owner.name}." if signature.owner is not None else ""
    parameters = ", ".join(a.type.name if a.type is not None else "_" for a in signature.arguments)
    return f"{owner}{signature.name}({parameters})"


def _overridden_declarations(code: CodeManager, definition: CallSignature) -> set[int]:
    """Объявление определения и все объявления, которые оно переопределяет."""
    found: set[int] = set()
    pending = [definition.ast_id]
    while pending:
        ast_id = pending.pop()
        if ast_id not in found:
            found.add(ast_id)
            overridden = (code.get_node_by_id(ast_id) or {}).get("overridden_from_ids")
            if isinstance(overridden, list):
                pending.extend(i for i in overridden if isinstance(i, int))
    return found


def _overriding_class(registry: SituationRegistry, call: CallSignature) -> Type | None:
    """Потомок типа получателя, переопределяющий виртуальный метод, видимый через этот тип.

    Без класса объекта граф входит в метод объявленного типа, а выполниться может
    переопределение: тело зависит от выполнения, а не от кода.
    """
    if call.owner is None:
        return None
    definitions = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None and s.name == call.name and s.owner is not None
    ]
    visible = [
        s
        for s in definitions
        if s.dispatch is MethodDispatchKind.VIRTUAL
        and s.owner in call.owner.with_ancestors()
    ]
    for definition in definitions:
        assert definition.owner is not None
        if (
            definition.owner is not call.owner
            and call.owner in definition.owner.with_ancestors()
            and any(
                [a.type for a in definition.arguments]
                == [a.type for a in method.arguments]
                for method in visible
            )
        ):
            return definition.owner
    return None


def cyclomatic_complexity(code: CodeManager) -> int:
    """M = 1 + число точек решения: условия ветвей, циклы, тернарные операторы, case."""
    decisions = sum(
        1
        for _, (path, _) in code.ast
        if path.type in _DECISION_TYPES
        or path.instanceof("loop")
        or (path.instanceof("case_block") and path.type != "default_case_block")
    )
    return 1 + decisions


def first_code_line(code: CodeManager) -> str:
    return next((line.strip() for line in code.code.splitlines() if line.strip()), "")


def _at(code: CodeManager, ast_id: int | None) -> str:
    line = code.code_line_number_by_id(ast_id) if ast_id is not None else None
    return f"строка {line}: " if line is not None else ""
