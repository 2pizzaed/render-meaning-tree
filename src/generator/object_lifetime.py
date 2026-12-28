"""Вызовы из отчёта MT. Исходное дерево и определения процедур остаются общими."""

from collections.abc import Iterable
from typing import cast

from src.ast_managers import CodeManager, ast_type_name
from src.generator.registry import SituationRegistry
from src.model.rules import EffectDeclaration, InterruptionStackAction, StructureType
from src.model.situation import Action, Construct
from src.types import LifetimeInvocation, Node


def _call_label(code: CodeManager, declaration: Node, step: LifetimeInvocation) -> str:
    """Различить вызовы одного тела для родительского класса и полей на одной строке."""
    destructor = step["operation"] == "DESTROY"
    name = code.procedure_name(declaration) or ""
    parts = []
    for key in step["object_path"]:
        node = code.get_node_by_id(key)
        if not node:
            continue
        identifier = node.get("identifier")
        if isinstance(identifier, dict) and identifier.get("name"):
            parts.append(str(identifier["name"]))
        elif node["type"] == "inheritance_specifier":
            base = node.get("parent_type")
            if isinstance(base, dict) and "id" in base and "type" in base:
                parts.append(ast_type_name(cast(Node, base)))
    args = ", ".join(code.code_piece(i) or "…" for i in step["arguments"])
    return ".".join([*parts, f"{'~' if destructor else ''}{name}({args})"])


def add_lifetime_actions(registry: SituationRegistry) -> None:
    """Вставить вызовы после построения действий операторов и до сбора сигнатур."""
    code = registry.code
    report = code.object_lifetimes
    if not report or not any(report.values()):
        return
    nodes = code.nodes_cache
    code.lifetime_nodes.clear()
    next_id = max(nodes, default=0) + 1
    rules = {rule.name: rule for rule in registry.rules}

    bodies = {
        declaration_id: definition["id"]
        for definition in nodes.values()
        if definition["type"] in {"object_constructor_definition", "object_destructor_definition"}
        and isinstance(decl := definition.get("declaration"), dict)
        and isinstance(declaration_id := decl.get("id"), int)
        and isinstance(body := definition.get("body"), dict)
        and body.get("id") in nodes
    }
    can_throw = any(node["type"] == "raise_exception_statement" for node in nodes.values())
    cleanup = report["constructor_cleanup"]
    initializers = report["constructor_initializers"]
    finalizers = report["destructor_finalizers"]
    bases = {key for key, node in nodes.items() if node["type"] == "inheritance_specifier"}
    # Вызовы для виртуального родительского класса учитываем только у самого производного класса.
    base_bodies = {
        bodies[resolved]
        for index in (initializers, finalizers)
        for steps in index.values()
        for step in steps
        if step["object_path"]
        and step["object_path"][-1] in bases
        and (resolved := step.get("resolved_declaration_id")) in bodies
    }

    def calls(steps: Iterable[LifetimeInvocation], owner: int | None = None) -> list[LifetimeInvocation]:
        """Пропустить вызовы без тел, сохранив порядок вызовов для родительских классов и полей из MT."""
        result = []
        for step in steps:
            if step["virtual_base"] and owner in base_bodies:
                continue
            definition = bodies.get(step.get("resolved_declaration_id", -1))
            if (
                step["origin"] == "USER_DEFINED"
                and step["operation"] != "INITIALIZE_FIELD"
                and definition is not None
            ):
                path = step["object_path"]
                complete = definition in base_bodies and path and path[-1] not in bases
                if complete and step["operation"] == "CONSTRUCT":
                    result.extend(calls(s for s in initializers.get(definition, []) if s["virtual_base"]))
                result.append(step)
                if complete and step["operation"] == "DESTROY":
                    result.extend(calls(s for s in finalizers.get(definition, []) if s["virtual_base"]))
            else:
                result.extend(calls(step["nested"]))
        return result

    def construct(parent: Construct, rule: str, source: int, kind: str, label: str) -> Construct:
        """Дать месту вызова собственный ID, сохранив привязку к исходному узлу."""
        nonlocal next_id
        key = next_id
        next_id += 1
        code.lifetime_nodes[key] = Node(id=key, type=kind, source_node_id=source, label=label)
        result = Construct(parent, key, rules[rule], registry, is_wrapper=kind in {"lifetime_scope", "lifetime_calls"})
        registry.add(result)
        return result

    def link(parent: Construct, role: str, child: Construct) -> Action:
        """Связать действие с конструктом и отложить прерывание на время очистки."""
        rule = parent.rule.action_declaration_by_role(role)
        assert rule is not None
        action = Action(child.ast_id, [], rule, parent, registry)
        if role in {"cleanup", "rollback"}:
            action.effects = EffectDeclaration(interruption_stack=InterruptionStackAction.PUSH)
        registry.add(action)
        return action

    def move(action: Action, parent: Construct, role: str) -> None:
        """Перенести действие вместе с раскрываемым конструктом в остаток области."""
        rule = parent.rule.action_declaration_by_role(role)
        assert rule is not None
        if child := action.expands_to():
            child.parent = parent
        action.parent = parent
        action.rule = rule

    def append_call(parent: Construct, step: LifetimeInvocation, anchor: int, role: str = "content") -> None:
        """Дать вызову те же роли, что у обычной функции с телом."""
        resolved = step.get("resolved_declaration_id")
        assert resolved is not None
        kind = "lifetime_destructor" if step["operation"] == "DESTROY" else "lifetime_constructor"
        source = step.get("source_node_id", anchor)
        if code.token_index_range(source) is None:
            source = anchor
        label = _call_label(code, nodes[resolved], step)
        call = construct(parent, "func_call_structure", source, kind, label)
        call.ast_node["resolved_declaration_id"] = resolved
        call.ast_node["arguments"] = [nodes[arg] for arg in step["arguments"]]
        link(parent, role, call)
        link(call, "func", call)

    def phase(parent: Construct, role: str, steps: list[LifetimeInvocation], anchor: int) -> None:
        """Обернуть последовательность вызовов, чтобы PUSH предшествовал первому вызову."""
        existing = parent.action_by_role(role)
        if existing:
            group = existing[0].expands_to()
            assert group is not None
        else:
            group = construct(parent, "call_statement_structure", anchor, "lifetime_calls", role)
            link(parent, role, group)
        for step in steps:
            append_call(group, step, anchor)

    def initialize(parent: Construct, steps: list[LifetimeInvocation], anchor: int, owner: int) -> None:
        """После каждого успешного вызова защитить оставшуюся инициализацию и тело."""
        body = next(iter(parent.action_by_role("func_body")), None)
        rollback = (
            {tuple(step["object_path"]): step for step in calls(cleanup.get(owner, []))} if can_throw else {}
        )
        group = parent
        if body:
            group = construct(parent, "call_statement_structure", anchor, "lifetime_calls", "initialize")
            link(parent, "initialize", group)
        for index, step in enumerate(steps):
            role = "initializer" if group.rule.name == "lifetime_scope_structure" else "content"
            append_call(group, step, anchor, role)
            path = step["object_path"] if body else step["object_path"][1:]
            destroy = rollback.get(tuple(path))
            if destroy is None or (not body and index == len(steps) - 1):
                continue
            guard = construct(group, "lifetime_scope_structure", anchor, "lifetime_scope", "scope")
            link(group, role, guard)
            phase(guard, "rollback", [destroy], anchor)
            group = guard
        if body and group.rule.name == "lifetime_scope_structure":
            move(body, group, "nested_body")

    initializer_sources = set()
    for owner, before in initializers.items():
        parent = registry.get_construct_for(owner)
        steps = calls(before, owner)
        if parent and steps:
            initializer_sources.update(s.get("source_node_id") for s in steps if "source_node_id" in s)
            initialize(parent, steps, owner, owner)
    for owner, after in finalizers.items():
        parent = registry.get_construct_for(owner)
        if parent and (steps := calls(after, owner)):
            phase(parent, "cleanup", steps, owner)

    def statement(source: int) -> Action | None:
        """Найти действие с исходным оператором или выражением, содержащим вызов."""
        path = code.ast.get_path(source)
        while path:
            for action in registry.get_actions_for(path.id):
                if action.rule.role not in {"BEGIN", "END", "content", "initializer", "func", "receiver"}:
                    return action
            path = path.parent
        return None

    initializer_actions: dict[int, list[Action]] = {}
    sites = {
        key: obj["constructors"]
        for key, obj in report["objects"].items()
        if obj["storage"] != "STATIC" and obj["construction"].get("source_node_id") not in initializer_sources
    }
    for explicit in (report["explicit_constructors"], report["explicit_destructors"]):
        for key, step in explicit.items():
            sites[key] = [step]
    for key in nodes:
        if key not in sites or not (steps := calls(sites[key])):
            continue
        action = statement(key)
        if not action or action.ast_id is None:
            continue
        group = action.expands_to()
        if group is None:
            group = Construct(action.parent, action.ast_id, rules["inline_compound_atom_structure"], registry)
            registry.add(group)
        obj = report["objects"].get(key)
        owner = obj["construction"].get("type_id", -1) if obj else -1
        earlier = group.action_by_role("content")
        initialize(group, steps, key, owner)
        if can_throw and obj and obj["storage"] == "AUTOMATIC":
            # Вызовы в аргументах должны остаться перед конструктором своего объекта.
            initializer_actions[key] = [
                a
                for a in earlier
                if a.ast_id is not None and (arg := code.ast.get_path(a.ast_id)) and arg.has_parent(key)
            ] + group.action_by_role("content")[len(earlier) :]
        # В new A().f() конструктор идёт после своих аргументов, но перед f().
        path = code.ast.get_path(key)
        if earlier and path:
            for index, previous in enumerate(earlier):
                if previous.ast_id is not None and path.has_parent(previous.ast_id):
                    chain = group.action_by_role("content")
                    ordered = earlier[:index] + chain[len(earlier) :] + earlier[index:]
                    orders = [a.registration_order for a in chain]
                    for item, order in zip(ordered, orders, strict=True):
                        item.registration_order = order
                    break

    # Вход в остаток блока возможен только после успешной инициализации объекта.
    # Начинаем с последнего объекта: его область станет вложенной в предыдущую.
    for scope_id, object_ids in report["scope_destructors"].items():
        block = registry.get_construct_for(scope_id)
        if not block:
            continue
        loop = block.rule.kind.structure is StructureType.LOOP
        entry_by_declaration: dict[int, Action] = {}
        for key in object_ids:
            steps = calls(report["objects"][key]["destructors"])
            if not steps:
                continue
            declaration = statement(key)
            if declaration is None or declaration.ast_id is None:
                continue
            start = entry_by_declaration.get(declaration.ast_id)
            if start is None and declaration.parent is not block:
                continue
            if loop and not can_throw:
                phase(block, "cleanup", steps, key)
                continue
            split = can_throw and (loop or start is not None)
            if start is None:
                start = statement(scope_id) if loop else declaration
                if start is None:
                    continue
            tail = []
            if not loop:
                tail = [
                    a
                    for a in block.actions
                    if a.registration_order > start.registration_order and a.rule.role not in {"BEGIN", "END"}
                ]
            if split:
                # Сначала вызовы одного декларатора, затем остальные объекты и сам оператор.
                group = construct(start.parent, "call_statement_structure", key, "lifetime_calls", "initialize")
                entry = link(start.parent, start.rule.role, group)
                entry.registration_order = start.registration_order
                for action in initializer_actions.get(key, []):
                    move(action, group, "content")
                tail.insert(0, start)
            else:
                group = block
                entry = start
            entry_by_declaration[declaration.ast_id] = entry
            scope = construct(group, "lifetime_scope_structure", key, "lifetime_scope", "scope")
            link(group, "content" if split else "next", scope)
            for action in tail:
                move(action, scope, "item")
            phase(scope, "cleanup", steps, key)
