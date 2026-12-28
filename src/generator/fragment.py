"""Проверка фрагмента перед генерацией задач и его метаданные."""

from __future__ import annotations

from dataclasses import replace

from src.ast_managers import CodeManager, ast_type_name
from src.generator.helpers.call_graph import (
    call_graph,
    enclosing_function,
    function_name,
    recursive_functions,
)
from src.generator.registry import SituationRegistry
from src.generator.skills import applicable_definitions, call_bindings
from src.generator.value_plan import exact_loop_iterations, is_loop
from src.model.situation import CallSignature, MethodDispatchKind, Type, ValueCategory
from src.types import CALL_NODE_TYPES

# Точки решения для цикломатической сложности, кроме циклов (их ищет иерархия типов).
_DECISION_TYPES = frozenset({"condition_branch", "ternary_operator"})


def fragment_rejections(
    registry: SituationRegistry, *, max_loop_iterations: int
) -> list[str]:
    """Причины, по которым фрагмент не годится для генерации задач."""
    code = registry.code
    reasons = registry.rejection_reasons.copy()
    for node in code.nodes_cache.values():
        if node["type"] == "exception_catch_statement":
            if node.get("resources"):
                reasons.append(f"{_at(code, node['id'])}try с ресурсами не поддерживается")
        elif node["type"] == "catch_clause" and node["id"] not in registry.types_by_ast_id:
            reasons.append(f"{_at(code, node['id'])}обработчик должен указывать один тип исключения")
        elif node["type"] == "raise_exception_statement" and node["id"] not in registry.types_by_ast_id:
            reasons.append(f"{_at(code, node['id'])}не удалось определить тип выбрасываемого исключения")
        if node["type"] == "declaration_argument" and (
            node.get("is_list_unpacking") or node.get("is_dict_unpacking")
        ):
            reasons.append(f"{_at(code, node['id'])}переменное число аргументов (varargs) не поддерживается")
        if node["type"] not in CALL_NODE_TYPES:
            continue
        issue = node.get("resolution_issue")
        if issue == "AMBIGUOUS":
            reasons.append(f"{_at(code, node['id'])}неоднозначный вызов по данным Meaning Tree")
        elif issue == "RECEIVER_DEPENDENT":
            reasons.append(f"{_at(code, node['id'])}выбор метода зависит от класса объекта")
        elif node.get("qualifier") and node.get("resolved_declaration_id") is None:
            reasons.append(f"{_at(code, node['id'])}не удалось разрешить квалифицированный вызов")
        elif (
            code.language == "python"
            and node["type"] == "method_call"
            and node["id"] not in registry.call_signatures
            and code.receiver_object_type(node) is None
            and (declared := code.call_owner_type(node["id"])) is not None
        ):
            # Если метод есть только у потомка, вызов не получил локальной сигнатуры.
            owner = registry.types.get(ast_type_name(declared))
            name = code._scope_node_name(node.get("method_name"))
            if owner and any(
                s.name == name and s.owner and owner in s.owner.with_ancestors()[1:]
                for s in registry.call_signatures.values()
            ):
                reasons.append(
                    f"{_at(code, node['id'])}класс объекта в вызове {name} не виден по коду, "
                    "а метод объявлен у потомка"
                )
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
        if call.call is None:
            continue
        if code.language == "c++":
            function = call.call.ast_node.get("function")
            if call.call.ast_node.get("qualifier") or (
                isinstance(function, dict) and function.get("type") == "qualified_identifier"
            ):
                enclosing = enclosing_function(registry, call.call)
                if (call.object_class and len(call.object_class.parents) > 1) or any(
                    s.procedure_body is enclosing and s.owner and len(s.owner.parents) > 1
                    for s in registry.call_signatures.values()
                ):
                    reasons.append(
                        f"{_at(code, call.ast_id)}явный вызов метода предка при нескольких родительских классах "
                        "не поддерживается"
                    )
            rejection = _reference_rejection(registry, call)
            if rejection:
                reasons.append(f"{_at(code, call.ast_id)}вызов {call.name}: {rejection}")
        if code.language == "java" and call.call.ast_node.get("qualifier"):
            enclosing = enclosing_function(registry, call.call)
            if any(
                s.procedure_body is enclosing and s.owner is not None
                and sum(p.ast_type == "interface_type" for p in s.owner.parents) > 1
                for s in registry.call_signatures.values()
            ):
                reasons.append(f"{_at(code, call.ast_id)}вызов I.super при нескольких интерфейсах не поддерживается")
        if call.object_class is not None or call.fixed_dispatch or call.uses_current_object:
            continue
        if code.language == "python" and not call.missing_receiver_class:
            continue
        overriding = _overriding_class(registry, call)
        if overriding is not None:
            reasons.append(
                f"{_at(code, call.ast_id)}класс объекта в вызове {call.name} не виден по коду, "
                f"а метод переопределён в {overriding.name}"
            )
        elif call.missing_receiver_class:
            reasons.append(f"{_at(code, call.ast_id)}класс объекта в вызове {call.name} не виден по коду")
    return list(dict.fromkeys(reasons))


def _reference_rejection(registry: SituationRegistry, call: CallSignature) -> str | None:
    """Отклонить вызов, если после нормализации нельзя надёжно выбрать перегрузку."""
    if call.declared_owner and call.declared_owner.unqualified:
        call = replace(call, declared_owner=call.declared_owner.unqualified)
    owners = call.declared_owner.with_ancestors() if call.declared_owner else [None]
    hidden = registry.hidden_definitions(call)
    seen: dict[tuple[Type | None, ...], tuple[bool | None, ...]] = {}
    methods: dict[tuple[Type, tuple[Type | None, ...]], bool] = {}
    for formal in registry.call_signatures.values():
        if (
            formal.call is not None
            or formal.name != call.name
            or formal.owner not in owners
            or formal in hidden
            or not formal.required_arg_count <= call.total_arg_count <= formal.total_arg_count
        ):
            continue
        types = tuple(a.type for a in formal.arguments)
        # При передаче по значению верхний const не меняет сигнатуру.
        qualifiers = tuple(a.is_const if a.passed_by_explicit_reference else None for a in formal.arguments)
        if types in seen and seen[types] != qualifiers:
            return "определения различаются только ссылкой или const"
        seen[types] = qualifiers
        if formal.owner is not None:
            key = formal.owner, types
            if key in methods and methods[key] != formal.is_const_method:
                return "методы различаются только константностью"
            methods[key] = formal.is_const_method
        for actual, parameter in zip(call.arguments, formal.arguments, strict=False):
            if not parameter.passed_by_explicit_reference or parameter.is_const:
                continue
            if actual.value_category is ValueCategory.UNKNOWN:
                return "неизвестна категория аргумента для передачи по ссылке"
            if actual.type is None or parameter.type is None:
                return "неизвестен тип для передачи по ссылке"
    return None


def definition_choice_rejections(registry: SituationRegistry) -> list[str]:
    """Вызовы корректной трассы, где тренажёр выбрал не то определение, что Meaning Tree.

    MT разрешает вызов в объявление по объявленному типу получателя, а тренажёр входит в
    тело после диспетчеризации. Выбор совпадает, если тело - это объявление или его
    переопределение. Для self в Python учитываем сокрытие по MRO класса объекта.
    Для квалифицированного вызова требуется выбранное тело.
    """
    code = registry.code
    reasons: list[str] = []
    for _, actual, formal in call_bindings(code.ast, registry.trace_acts):
        node = code.get_node_by_id(actual.ast_id) or {}
        resolved = node.get("resolved_declaration_id")
        if not isinstance(resolved, int):
            continue
        expected = registry.call_signatures.get(resolved)
        if expected is None:
            definition = code.program_procedure_definition(actual.ast_id)
            declaration = definition.get("declaration") if definition else None
            if isinstance(declaration, dict) and isinstance(declaration_id := declaration.get("id"), int):
                expected = registry.call_signatures.get(declaration_id)
        if expected is formal:
            continue
        if not node.get("qualifier") and expected in formal.overrides:
            continue
        if (
            code.language == "python"
            and actual.uses_current_object
            and actual.declared_owner is None
            and actual.object_class is not None
            and expected in formal.hides
            and expected in registry.hidden_definitions(actual)
            and formal in applicable_definitions(registry, actual)
        ):
            continue
        reasons.append(
            f"{_at(code, actual.ast_id)}тренажёр входит в {signature_label(formal)}, а программа "
            f"выбирает {signature_label(expected) if expected else 'другое определение'}"
        )
    return list(dict.fromkeys(reasons))


def unresolved_call_reason(registry: SituationRegistry, actual: CallSignature) -> str:
    """Объяснить отказ findCorrect, не выбирая победителя повторно."""
    location = f"{_at(registry.code, actual.ast_id)}вызов {signature_label(actual)}"
    if any(applicable_definitions(registry, actual)):
        return f"{location}: правила тренажёра не позволяют выбрать одно определение"
    return f"{location}: не подходит ни одно определение"


def signature_label(signature: CallSignature) -> str:
    """``A.f(int)``; у параметра без типа - ``_``."""
    owner = f"{signature.owner.name}." if signature.owner is not None else ""
    parameters = ", ".join(a.type.name if a.type is not None else "_" for a in signature.arguments)
    return f"{owner}{signature.name}({parameters})"


def _overriding_class(registry: SituationRegistry, call: CallSignature) -> Type | None:
    """Потомок, в котором выбор метода изменится при другом классе объекта.

    Без класса объекта граф входит в метод объявленного типа, а выполниться может
    переопределение: тело зависит от выполнения, а не от кода.
    """
    owner = call.declared_owner
    if owner is None and registry.code.language == "python":
        # Аннотация полезна для диагностики, но не определяет начало поиска.
        declared = registry.code.call_owner_type(call.ast_id)
        if declared is not None:
            owner = registry.types.get(ast_type_name(declared))
    if owner is None:
        return None
    definitions = [
        s
        for s in registry.call_signatures.values()
        if s.call is None and s.name == call.name and s.owner is not None
    ]
    hidden = registry.hidden_definitions(call)
    visible = [
        s
        for s in definitions
        if s.dispatch is MethodDispatchKind.VIRTUAL
        and s not in hidden
        and s.owner in owner.with_ancestors()
    ]
    for definition in definitions:
        assert definition.owner is not None
        if (
            definition.owner is not owner
            and (owner in definition.owner.with_ancestors() or any(s in definition.overrides for s in visible))
            and any(
                registry.code.language == "python"
                or [a.type for a in definition.arguments]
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
