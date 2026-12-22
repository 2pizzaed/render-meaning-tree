"""Граф вызовов пользовательских функций ситуации."""

from __future__ import annotations

from dataclasses import dataclass

from src.generator.helpers.trace_features import is_function_construct
from src.generator.registry import SituationRegistry
from src.model.situation import Construct


@dataclass(frozen=True, slots=True)
class CallSite:
    # Конструкт func_call_structure.
    call: Construct
    # Ближайшая объемлющая функция или корень программы.
    caller: Construct
    # Возможная цель для планирования; исполняемую процедуру выбирает TPG.
    callee: Construct


def call_graph(registry: SituationRegistry) -> list[CallSite]:
    """Консервативный граф возможных вызовов для планирования значений.

    Перегрузки с одним именем остаются кандидатами: здесь не выбирается
    исполняемое определение и не создаётся связь вызова с телом в ситуации.
    """
    sites: list[CallSite] = []
    signatures = list(registry.call_signatures.values())
    for actual in signatures:
        if actual.call is None or (actual.missing_receiver_class and not actual.uses_current_object):
            continue
        owner = actual.lookup_owner
        owners = owner.with_ancestors() if owner is not None else [None]
        hidden = registry.hidden_definitions(actual)
        visible = {
            s for s in signatures
            if s.call is None and s.name == actual.name and s.owner in owners and s not in hidden
        }
        for formal in signatures:
            body = formal.procedure_body
            if body is None or formal.name != actual.name:
                continue
            if actual.missing_receiver_class:
                # Для self в Python класс станет известен только в кадре вызова.
                if formal.owner is None:
                    continue
            elif formal not in visible and (
                actual.fixed_dispatch or visible.isdisjoint(formal.overrides)
            ):
                continue
            callee = body
            if is_function_construct(registry.code.ast, callee):
                sites.append(
                    CallSite(
                        actual.call, enclosing_function(registry, actual.call), callee
                    )
                )
    return sites


def enclosing_function(registry: SituationRegistry, construct: Construct) -> Construct:
    """Ближайшая объемлющая функция конструкта или корень программы."""
    current = construct
    while current.parent is not None:
        current = current.parent
        if is_function_construct(registry.code.ast, current):
            return current
    return current


def function_name(function: Construct) -> str:
    declaration = function.ast_node.get("declaration")
    name = declaration.get("name") if isinstance(declaration, dict) else None
    value = name.get("name") if isinstance(name, dict) else None
    return value if isinstance(value, str) else f"#{function.ast_id}"


def recursive_functions(sites: list[CallSite]) -> set[int]:
    """AST id функций, лежащих на цикле графа вызовов (включая взаимную рекурсию)."""
    callees: dict[int, set[int]] = {}
    for site in sites:
        callees.setdefault(site.caller.ast_id, set()).add(site.callee.ast_id)

    def reaches(start: int, target: int) -> bool:
        seen: set[int] = set()
        stack = list(callees.get(start, ()))
        while stack:
            current = stack.pop()
            if current == target:
                return True
            if current not in seen:
                seen.add(current)
                stack.extend(callees.get(current, ()))
        return False

    return {function for function in callees if reaches(function, function)}
