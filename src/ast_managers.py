import inspect
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property, wraps
from typing import Any, Literal, Protocol, cast, runtime_checkable

from src.coderenderer.colors import colorize_token
from src.coderenderer.entities import RendererEntity, Token
from src.exceptions import SkipStreamIterationException
from src.meaning_tree import convert, node_hierarchy, to_tokens
from src.types import (
    CALL_NODE_TYPES,
    JSON,
    MeaningTree,
    Node,
    ObjectLifetimeReport,
    ScopeTable,
    ScopeVariable,
    SourceMap,
    SupportedProgrammingLanguage,
    TokenList,
)
from src.types import Token as TokenJson

type Declaration = tuple[str, int]
type TopLevelKey = Literal["functions", "classes", "globals"]
type InnerLevelKey = Literal["methods", "fields", "classes"]
type DeclarationElement = (
    Declaration | tuple[Declaration, dict[InnerLevelKey, list["DeclarationElement"]]]
)
type DeclarationContainer = dict[TopLevelKey, list[DeclarationElement]]
type ProcedureKey = tuple[str | None, str | None, tuple[str, ...]]

node_type_hierarchy: JSON | None = None

_LEGACY_PROGRAM_ENTRY_POINT_REFERENCE_FIELDS = frozenset(
    {"entry_point_node", "main_class"}
)


def ast_type_name(node: Node, *, ignore_const: bool = False) -> str:
    """Сохранить имя, размер, знаковость, упаковку, указатели, ссылки и const в ключе типа."""
    if node["type"] in {"pointer_type", "reference_type"}:
        target = node.get("target_type")
        if not isinstance(target, dict):
            return ""
        suffix = "*" if node["type"] == "pointer_type" else "&"
        name = ast_type_name(cast(Node, target)) + suffix
        return name + (" const" if node.get("is_const") and not ignore_const else "")
    name = node.get("name")
    if isinstance(name, dict):
        name = name.get("repr_name") or name.get("name")
    if not isinstance(name, str) or not name:
        name = f"{node['type']}:{node.get('size')}:{node.get('unsigned')}"
    if node.get("is_boxed"):
        name = "boxed " + name
    return ("const " if node.get("is_const") and not ignore_const else "") + name


def ast_parent_types(declaration: Node) -> list[Node]:
    """Получить непосредственных предков из текущего и прежнего форматов MT."""
    parents = declaration.get("parents")
    result: list[Node] = []
    if isinstance(parents, list):
        for parent in parents:
            if isinstance(parent, dict) and parent.get("type") == "inheritance_specifier":
                parent = parent.get("parent_type")
            if (
                isinstance(parent, dict)
                and isinstance(parent.get("type"), str)
                and isinstance(parent.get("id"), int)
            ):
                result.append(cast(Node, parent))
    return result


@runtime_checkable
class Observation(Protocol):
    """
    Протокол для декорированных функций наблюдения.
    Имеет атрибуты id и accepts_node_only.
    """

    id: str
    accepts_node_only: bool

    def __call__(self, cur: "TokenCursor | NodePathElement") -> bool | None: ...

    def use_for(self, injection: Callable[["InjectionPoint"], None]) -> "Injection": ...


@runtime_checkable
class Injection(Protocol):
    """
    Протокол для инъекций.
    Имеет атрибут conditions (список/кортеж наблюдений) и возвращает bool (сработал или нет).
    """

    conditions: tuple[Observation, ...]

    def __call__(self, point: "InjectionPoint") -> bool: ...


@dataclass
class NodePathElement:
    parent: "NodePathElement | None"
    id: int
    type: str
    field_name: str | None
    field_type: Literal["plain", "map", "collection"]
    container_field_id: int | str | None

    def instanceof(self, match_type: str) -> bool:
        # instanceof check
        if self.type == match_type:
            return True
        parents = ASTNodeManager.get_node_type_parents(self.type)
        return match_type in (parents or [])

    def get(self, analyzer: "ASTNodeManager") -> Node | None:
        return analyzer.get(self)

    def has_parent(
        self, id_or_type: int | str | list[str], strict: bool = False
    ) -> bool:
        if isinstance(id_or_type, str) and not strict:
            return (
                self.find_first_parent(lambda x: x.instanceof(id_or_type)) is not None
            )
        return self.find_first_parent(id_or_type) is not None

    def find_first_parent(
        self,
        query: str | Iterable[str] | int | Callable[["NodePathElement"], bool | None],
    ) -> "NodePathElement | None":
        """
        Ищет первый совпавший по условию `NodePathElement` ТОЛЬКО среди родителей
        """
        curr = self.parent
        predicate: Callable[[NodePathElement], bool | None]
        if isinstance(query, str):
            query_type = query

            def type_predicate(x: NodePathElement) -> bool:
                return x.type == query_type

            predicate = type_predicate
        elif isinstance(query, int):
            query_id = query

            def id_predicate(x: NodePathElement) -> bool:
                return x.id == query_id

            predicate = id_predicate
        elif isinstance(query, Iterable):
            query_types = query

            def iterable_predicate(x: NodePathElement) -> bool:
                return x.type in query_types

            predicate = iterable_predicate
        else:
            predicate = query
        while curr is not None and not predicate(curr):
            curr = curr.parent
        return curr

    def find_first(
        self,
        query: str | Iterable[str] | int | Callable[["NodePathElement"], bool | None],
    ) -> "NodePathElement | None":
        """
        Ищет первый совпавший по условию `NodePathElement` среди текущего и его родителей
        """
        predicate: Callable[[NodePathElement], bool | None]
        if isinstance(query, str):
            query_type = query

            def type_predicate(x: NodePathElement) -> bool:
                return x.type == query_type

            predicate = type_predicate
        elif isinstance(query, int):
            query_id = query

            def id_predicate(x: NodePathElement) -> bool:
                return x.id == query_id

            predicate = id_predicate
        elif isinstance(query, Iterable):
            query_types = query

            def iterable_predicate(x: NodePathElement) -> bool:
                return x.type in query_types

            predicate = iterable_predicate
        else:
            predicate = query
        result = predicate(self)
        if not result:
            return self.find_first_parent(predicate)
        return self


class ASTNodeManager:
    def __init__(self, root: MeaningTree | Node):
        self._root = root
        self._cache: dict[int, tuple[NodePathElement, Node]] = {}
        self._init_hierarchy()

    @property
    def root(self) -> MeaningTree | Node:
        return self._root

    def properties(
        self, root: Node | NodePathElement | int | None = None
    ) -> dict[str, Any]:
        if root is None:
            src = self.root
        elif isinstance(root, (int, NodePathElement)):
            src = self.get(root) or {}

        labels: dict[str, Any] = {}
        raw_labels: list[dict[str, Any]] = src.get("labels", [])  # type: ignore
        if isinstance(raw_labels, list):
            for label in raw_labels:
                label_id = label.get("id", None)
                if label_id == 0:
                    labels["value"] = label.get("attr")
                elif label_id == 3:
                    match label.get("attr", "").lower():
                        case 0:
                            labels["origin_language"] = "c++"
                        case 1:
                            labels["origin_language"] = "python"
                        case 2:
                            labels["origin_language"] = "java"
        return labels

    @staticmethod
    def _init_hierarchy():
        global node_type_hierarchy
        if node_type_hierarchy is None:
            node_type_hierarchy = node_hierarchy()

    def _process(self):
        def traverse(
            node,
            prev: NodePathElement | None = None,
            field: str | None = None,
            f_id: str | int | None = None,
        ) -> NodePathElement | None:
            if isinstance(node, dict) and "id" in node and "type" in node:
                if (
                    node["id"] in self._cache
                    and node["type"] != self._cache[node["id"]][1]["type"]
                ):
                    raise ValueError(
                        f"AST ID collision detected for ID {node['id']}, tree is corrupted"
                    )

                if node["id"] not in self._cache:
                    node_id = int(node["id"])

                    field_type = "plain"
                    if prev is not None:
                        prev_node = prev.get(self)
                        if prev_node is not None:
                            field_value = prev_node.get(field or "")
                            if (
                                isinstance(field_value, dict)
                                and "id" not in field_value
                            ):
                                field_type = "map"
                            elif isinstance(field_value, list):
                                field_type = "collection"

                    path_element = NodePathElement(
                        parent=prev,
                        id=node_id,
                        type=node["type"],
                        field_name=field,
                        field_type=field_type,
                        container_field_id=f_id,
                    )
                    # The guards above establish the required Node keys; the
                    # remaining serializer-specific fields stay open.
                    self._cache[node_id] = (path_element, cast(Node, node))
                    for key, value in node.items():
                        # `_ref` marks a non-structural NodeReference payload.
                        # The explicit ProgramEntryPoint names keep source maps
                        # produced by older MeaningTree versions compatible.
                        if (
                            key.endswith("_ref")
                            or (
                                node["type"] == "program_entry_point"
                                and key
                                in _LEGACY_PROGRAM_ENTRY_POINT_REFERENCE_FIELDS
                            )
                        ):
                            continue
                        if isinstance(value, (list, dict)):
                            traverse(value, path_element, key)
                    return path_element
                else:
                    return self._cache[int(node["id"])][0]
            elif isinstance(node, list):
                for i, item in enumerate(node):
                    if isinstance(item, (list, dict)):
                        traverse(item, prev, field, i)
            elif isinstance(node, dict) and "id" not in node:
                for key, value in node.items():
                    if isinstance(value, (list, dict)):
                        traverse(value, prev, field, key)

        traverse(self.root.get("root_node", self.root))

    def get_path(self, node_ast_id: int) -> NodePathElement | None:
        return self._cache.get(node_ast_id, (None, None))[0]

    def get(self, node: int | NodePathElement) -> Node | None:
        if isinstance(node, int):
            return self._cache.get(node, (None, None))[1]
        else:
            for (path_element, ast_node) in self._cache.values():
                if path_element == node:
                    return ast_node

    def find_paths_by_type(
        self,
        node_type: str,
        *,
        include_subtypes: bool = False,
    ) -> list[NodePathElement]:
        if include_subtypes:
            return [
                path
                for path, _node in self._cache.values()
                if path.instanceof(node_type)
            ]
        return [path for path, _node in self._cache.values() if path.type == node_type]

    def get_parent_of(self, node: int | NodePathElement) -> Node | None:
        if isinstance(node, int):
            if path := self.get_path(node):
                return path.parent.get(self) if path.parent else None
        else:
            return node.parent.get(self) if node.parent else None

    def parent_type_of(self, ast_id: int) -> str | None:
        parent = self.get_parent_of(ast_id)
        node_type = parent.get("type") if parent is not None else None
        return node_type if isinstance(node_type, str) else None

    @classmethod
    def get_node_type_parents(cls, node_type: str) -> list[str] | None:
        cls._init_hierarchy()
        if not node_type_hierarchy:
            return None
        return node_type_hierarchy.get(node_type)  # type: ignore

    def instanceof(self, node_id: int, node_type: str) -> bool:
        node = self.get_path(node_id)
        return node.instanceof(node_type) if node else False

    def exists(self, ast_id: int) -> bool:
        return ast_id in self._cache

    def __iter__(self):
        return iter(self._cache.items())


def _node_path_depth(node: NodePathElement) -> int:
    depth = 0
    current = node.parent
    while current is not None:
        depth += 1
        current = current.parent
    return depth


class TokenCursor:
    """Указатель на токен (индекс равен 0), вокруг него могут быть другие токены (индексы -1, -2... и +1, +2...) в зависимости от lookaround"""

    def __init__(
        self,
        owner: "CodeManager",
        lookaround: int,
        real_index: int,
        buf: "list[RendererEntity] | list_view",
        center_override: int | None = None,
    ):
        self._center = center_override if center_override is not None else lookaround
        self._lookaround = lookaround
        self._buf: list[RendererEntity] | list_view = buf
        self._owner = owner
        self._context_node: NodePathElement | None = None
        self._real_index = real_index

    def _align(self, index: int) -> int:
        return index + self._center

    def __iter__(self):
        return iter(self._buf)

    def __getitem__(
        self, offset: int | slice
    ) -> RendererEntity | list[RendererEntity] | None:
        if isinstance(offset, slice):
            s = self._align(offset.start)
            e = self._align(offset.stop)
            if offset.start < abs(self._lookaround) and not (0 <= s < len(self._buf)):
                s = self._align(0)
            if offset.stop < abs(self._lookaround) and not (0 <= e < len(self._buf)):
                e = self._align(self._lookaround)
            return self._buf[s:e]

        if offset < abs(self._lookaround) and not (
            0 <= self._align(offset) < len(self._buf)
        ):
            return None
        else:
            return self._buf[self._align(offset)]

    def has_next(self) -> bool:
        return self._align(1) < len(self._buf)

    def _translate_index(self, offset: int | slice) -> int | slice:
        """
        Крайне не рекомендуется использовать в изменяемых буферах
        Получает реальный индекс элемента в буфере (а не в общем списке токенов!!)
        """
        if isinstance(offset, slice):
            return slice(
                self._real_index + offset.start,
                self._real_index + offset.stop,
                offset.step,
            )
        return self._real_index + offset

    def token(self, index: int) -> Token | None:
        tok = self[index]
        if isinstance(tok, Token):
            return tok
        return None

    def token_index(self, index: int) -> int | None:
        """
        Индекс токена в глобальном списке токенов.
        Поддерживает изменяемые буферы
        """
        tok = self.token(index)
        return self._owner.token_indexof(tok) if tok else None

    def ast_node(self, index: int) -> NodePathElement | None:
        tok = self[index]
        if isinstance(tok, Token) and tok.ast_node is not None:
            return tok.ast_node
        return None

    def provide_context(
        self, context_node: NodePathElement | None, rewrite: bool = False
    ) -> NodePathElement | None:
        # Вовзращает себя, чтобы можно было использовать в выражениях проверки
        if context_node is not None and (rewrite or self._context_node is None):
            self._context_node = context_node
        return context_node

    @property
    def manager(self) -> "CodeManager":
        return self._owner

    @property
    def lookaround(self) -> int:
        """Заданный 'радиус' доступных токенов вокруг текущего"""
        return self._lookaround


class CodeManager:
    def __init__(self, ast: ASTNodeManager, source_map: SourceMap, tokens: TokenList):
        self._ast = ast
        self._source_map = source_map
        # Несколько вызовов времени жизни могут относиться к одному узлу исходного кода.
        self.lifetime_nodes: dict[int, Node] = {}
        self._tokens: list[Token] = self._remap(tokens)  # type: ignore
        self._code: str = self._source_map.get("source_code", "")  # type: ignore
        self._metrics: dict[str, Any] = cast(
            dict[str, Any], self._source_map.get("metrics", {})
        )
        self._declarations: DeclarationContainer = {
            "functions": [],
            "classes": [],
            "globals": [],
        }
        self._last_stream: InjectionManager | None = None
        self._process_declarations()

    @property
    def language(self) -> SupportedProgrammingLanguage:
        return cast(SupportedProgrammingLanguage, self.source_map.get("language", ""))

    @property
    def object_lifetimes(self) -> ObjectLifetimeReport | None:
        """Отчёт по ID исходного дерева или None для версий MT без анализа."""
        return self.source_map.get("object_lifetimes")

    @property
    def user_defined_function_names(self) -> dict[str, int]:
        """
        Множество имён функций, определённых в исходном файле.

        Используется runtime-слоем для сопоставления вызовов и возвратов функций.
        """
        return dict(self._declarations.get("functions", []))  # type: ignore

    @cached_property
    def inherited_interface_methods(self) -> dict[int, set[int]]:
        """Методы интерфейсов, реализованные унаследованным методом класса (JLS 8.4.8.1)."""
        result: dict[int, set[int]] = {}
        if self.language != "java":
            return result
        classes: dict[ProcedureKey, int] = {}
        interfaces: dict[ProcedureKey, int] = {}
        for method in self.nodes_cache.values():
            if method["type"] != "method_declaration" or not method.get("is_virtual"):
                continue
            owner = self.procedure_owner_type(method)
            modifiers = method.get("modifiers", [])
            if not owner or not isinstance(modifiers, list) or "public" not in modifiers:
                continue
            if owner["type"] == "interface_type":
                interfaces[self.procedure_key(method)] = method["id"]
            elif "abstract" not in modifiers:
                classes[self.procedure_key(method)] = method["id"]
        for declaration in self.nodes_cache.values():
            if declaration["type"] != "class_declaration" or len(ast_parent_types(declaration)) < 2:
                continue
            receiver = cast(Node, declaration["type_node"])
            ancestors = self.type_ancestor_names(receiver)
            for (interface, name, args), base in interfaces.items():
                # Собственное переопределение уже указано в overridden_from_ids.
                if interface not in ancestors or (ast_type_name(receiver), name, args) in classes:
                    continue
                for ancestor in ancestors:
                    implementation = classes.get((ancestor, name, args))
                    if implementation is not None:
                        result.setdefault(implementation, set()).add(base)
        return result

    def overridden_declarations(self, declaration_id: int) -> set[int]:
        """Все объявления, которые метод переопределяет прямо или через предков."""
        found: set[int] = set()
        pending = [declaration_id]
        while pending:
            node = self.get_node_by_id(pending.pop())
            overridden = node.get("overridden_from_ids") if node else None
            if isinstance(overridden, list):
                for parent in overridden:
                    if isinstance(parent, int) and parent not in found:
                        found.add(parent)
                        pending.append(parent)
        found.update(self.inherited_interface_methods.get(declaration_id, ()))
        return found

    def calls_program_procedure(self, call_id: int) -> bool:
        """Есть ли локальное тело, включая реализацию абстрактного метода."""
        call = self.get_node_by_id(call_id)
        resolved = call.get("resolved_declaration_id") if call else None
        if not isinstance(resolved, int):
            return self.program_procedure_definition(call_id) is not None
        declaration = self.get_node_by_id(resolved)
        if declaration is None:
            return False
        # У C++ прототип и определение могут быть разными узлами.
        local = {
            self.procedure_key(cast(Node, declared))
            for node in self.nodes_cache.values()
            if node["type"] in {"function_definition", "method_definition"}
            and isinstance(node.get("body"), dict)
            and isinstance(declared := node.get("declaration"), dict)
        }
        if self.procedure_key(declaration) in local:
            return True
        modifiers = declaration.get("modifiers")
        return isinstance(modifiers, list) and "abstract" in modifiers and any(
            method["type"] == "method_declaration"
            and resolved in self.overridden_declarations(method["id"])
            and self.procedure_key(method) in local
            for method in self.nodes_cache.values()
        )

    def program_procedure_definition(self, call_id: int) -> Node | None:
        """Найти доступное в текущем AST тело вызываемой функции или метода."""
        path = self.ast.get_path(call_id)
        if path is None or not path.instanceof("function_call"):
            return None
        call = self.get_node_by_id(call_id)
        if call is None:
            return None
        resolved_id = call.get("resolved_declaration_id")
        if isinstance(resolved_id, int):
            return self._procedure_definition_by_id(resolved_id)
        if call.get("resolution_issue") or call.get("qualifier"):
            return None
        callee = call.get("method_name") or call.get("function")
        owner = self.method_lookup_type(call)
        name = self._scope_node_name(
            callee.get("member")
            if owner is not None
            and isinstance(callee, dict)
            and callee.get("type") == "qualified_identifier"
            else callee
        )
        if name is None:
            return None
        pending = [self._scope_node_name(owner.get("name"))] if owner else []
        visited: set[str] = set()
        nodes = tuple(self.nodes_cache.values())
        while pending:
            candidates: dict[ProcedureKey, list[Node]] = {}
            parents: list[str | None] = []
            found_name = False
            for owner_name in pending:
                if owner_name is None or owner_name in visited:
                    continue
                visited.add(owner_name)
                for node in nodes:
                    owner_ref = node.get("owner_ref")
                    if (
                        node["type"] == "method_declaration"
                        and isinstance(owner_ref, dict)
                        and self._scope_node_name(owner_ref.get("name")) == owner_name
                        and self._scope_node_name(node.get("name")) == name
                    ):
                        found_name = True
                        arguments = node.get("arguments", [])
                        actual = call.get("arguments", [])
                        if isinstance(arguments, list) and isinstance(actual, list):
                            required = sum(
                                not isinstance(arg, dict) or arg.get("initial") is None
                                for arg in arguments
                            )
                            if required <= len(actual) <= len(arguments):
                                candidates.setdefault(
                                    self.procedure_key(node), []
                                ).append(node)
                    type_node = node.get("type_node")
                    if (
                        isinstance(type_node, dict)
                        and self._scope_node_name(type_node.get("name")) == owner_name
                    ):
                        parents.extend(
                            self._scope_node_name(parent.get("name"))
                            for parent in ast_parent_types(node)
                        )
            if found_name:
                # До TPG-связывания неоднозначную перегрузку не выбираем произвольно.
                if len(candidates) != 1:
                    return None
                definitions = {
                    definition["id"]: definition
                    for candidate in next(iter(candidates.values()))
                    if (definition := self._procedure_definition_by_id(candidate["id"]))
                    is not None
                }
                return (
                    next(iter(definitions.values())) if len(definitions) == 1 else None
                )
            pending = parents
        if path.instanceof("method_call"):
            return None
        declaration_id = self.user_defined_function_names.get(name)
        return (
            self._procedure_definition_by_id(declaration_id)
            if declaration_id is not None
            else None
        )

    def _procedure_definition_by_id(self, declaration_id: int) -> Node | None:
        """Проверить, что определение и его тело входят в структурный AST фрагмента."""
        for candidate in (
            self.get_node_by_id(declaration_id),
            self.ast.get_parent_of(declaration_id),
        ):
            if candidate is None or candidate["type"] not in {
                "function_definition",
                "method_definition",
            }:
                continue
            body = candidate.get("body")
            if (
                isinstance(body, dict)
                and isinstance(body_id := body.get("id"), int)
                and self.get_node_by_id(body_id) is not None
            ):
                return candidate
        declaration = self.get_node_by_id(declaration_id)
        if declaration is None or declaration["type"] not in {
            "function_declaration",
            "method_declaration",
        }:
            return None
        # В C++ прототип и определение могут содержать разные узлы объявления.
        key = self.procedure_key(declaration)
        definitions = []
        for node in self.nodes_cache.values():
            declared = node.get("declaration")
            body = node.get("body")
            if (
                node["type"] in {"function_definition", "method_definition"}
                and isinstance(declared, dict)
                and self.procedure_key(cast(Node, declared)) == key
                and isinstance(body, dict)
                and isinstance(body_id := body.get("id"), int)
                and self.get_node_by_id(body_id) is not None
            ):
                definitions.append(node)
        return definitions[0] if len(definitions) == 1 else None

    def procedure_key(self, declaration: Node) -> ProcedureKey:
        """Сопоставить прототип с определением по владельцу, имени и типам параметров."""
        owner = self.procedure_owner_type(declaration)
        arguments = declaration.get("arguments", [])
        parameter_types = (
            tuple(
                ast_type_name(
                    cast(Node, target),
                    ignore_const=self.language == "c++"
                    and target.get("type") != "reference_type",
                )
                if isinstance(target := arg.get("target_type"), dict)
                else "unknown"
                for arg in arguments
                if isinstance(arg, dict)
            )
            if isinstance(arguments, list)
            else ()
        )
        return (
            CodeManager._scope_node_name(owner.get("name"))
            if isinstance(owner, dict)
            else None,
            self.procedure_name(declaration),
            parameter_types,
        )

    def procedure_owner_type(self, declaration: Node) -> Node | None:
        """Найти класс-владелец, включая определение C++ вида A::method вне класса."""
        owner = declaration.get("owner_ref")
        if isinstance(owner, dict):
            return cast(Node, owner)
        name = declaration.get("name")
        if isinstance(name, dict) and name.get("type") == "qualified_identifier":
            scope_name = self._scope_node_name(name.get("scope"))
            for candidate in self.nodes_cache.values():
                type_node = candidate.get("type_node")
                if (
                    isinstance(type_node, dict)
                    and self._scope_node_name(type_node.get("name")) == scope_name
                ):
                    return cast(Node, type_node)
        return None

    def procedure_name(self, declaration: Node) -> str | None:
        """Прочитать имя метода без квалификатора класса-владельца."""
        name = declaration.get("name")
        if (
            isinstance(name, dict)
            and name.get("type") == "qualified_identifier"
            and self.procedure_owner_type(declaration) is not None
        ):
            name = name.get("member")
        return self._scope_node_name(name)

    def type_ancestor_names(self, type_node: Node) -> set[str]:
        """Имена типа и всех его предков по объявлениям классов фрагмента."""
        names = {ast_type_name(type_node)}
        pending = list(names)
        for name in pending:
            for node in self.nodes_cache.values():
                declared = node.get("type_node")
                if (
                    not isinstance(declared, dict)
                    or ast_type_name(cast(Node, declared)) != name
                ):
                    continue
                for parent in ast_parent_types(node):
                    parent_name = ast_type_name(parent)
                    if parent_name not in names:
                        names.add(parent_name)
                        pending.append(parent_name)
        return names

    @staticmethod
    def call_receiver(call: Node) -> Node | None:
        """Получатель вызова без внешних скобок."""
        receiver = call.get("receiver")
        while isinstance(receiver, dict) and receiver.get("type") == "parenthesized_expression":
            receiver = receiver.get("expression")
        return cast(Node, receiver) if isinstance(receiver, dict) else None

    def receiver_object_type(self, call: Node) -> Node | None:
        """Тип объекта, одинаковый при всех выполнениях вызова, если он известен."""
        receiver = self.call_receiver(call)
        if receiver is None:
            return None
        if receiver.get("type") == "object_new_expression":
            target = receiver.get("target_type")
            return cast(Node, target) if isinstance(target, dict) else None
        receiver_id = receiver.get("id")
        if receiver.get("type") != "identifier" or not isinstance(receiver_id, int):
            return None
        if self.language == "c++":
            # Ссылку нельзя перепривязать. У копии по значению класс задаёт объявление.
            seen: set[int] = set()
            while receiver_id not in seen:
                seen.add(receiver_id)
                declared = self.expression_type_node(receiver_id)
                if not declared or declared["type"] in {"pointer_type", "unknown_type"}:
                    break
                if declared["type"] != "reference_type":
                    return declared
                declarator = self.variable_declarator(receiver_id)
                source = declarator.get("rvalue") if declarator else None
                if not isinstance(source, dict) or source.get("type") != "identifier":
                    break
                receiver_id = cast(Node, source)["id"]
            else:
                return None
        declarator = self.variable_declarator(receiver_id)
        if declarator and declarator.get("is_effectively_constant"):
            real_type = declarator.get("real_type")
            if isinstance(real_type, dict):
                return cast(Node, real_type)
        return None

    def method_lookup_type(self, call: Node) -> Node | None:
        """Начало поиска локального метода до построения сигнатур и трассы."""
        if self.language == "python" and (actual := self.receiver_object_type(call)):
            return actual
        return self.call_owner_type(call["id"])

    def declared_owner(self, call: Node) -> Node | None:
        """Тип, ограничивающий поиск метода независимо от класса объекта."""
        if self.language != "python" or call.get("qualifier"):
            return self.call_owner_type(call["id"])
        receiver = self.call_receiver(call)
        if receiver is None:
            return None
        # В Python только super() и имя класса явно задают начало поиска.
        if receiver["type"] == "super_class_reference" or (
            receiver["type"] == "identifier" and not any(self._visible_declaration(receiver["id"]))
        ):
            return self.call_owner_type(call["id"])
        return None

    def call_owner_type(self, call_id: int) -> Node | None:
        """Тип получателя по AST, включая аннотации Python и явное обращение к предку."""
        call = self.get_node_by_id(call_id)
        if call is None:
            return None
        receiver = self.call_receiver(call)
        resolved_id = call.get("resolved_declaration_id")
        resolved = self.get_node_by_id(resolved_id) if isinstance(resolved_id, int) else None
        if call.get("qualifier") or (
            isinstance(receiver, dict) and receiver.get("type") == "super_class_reference"
        ):
            # Явное обращение к реализации предка использует класс выбранного MT метода.
            type_node = self.procedure_owner_type(resolved) if resolved else None
        elif isinstance(receiver, dict) and isinstance(
            receiver_id := receiver.get("id"), int
        ):
            type_node = self.expression_type_node(receiver_id)
        else:
            type_node = None
            callee = call.get("function")
            scope = callee.get("scope") if isinstance(callee, dict) else None
            if isinstance(scope, dict) and isinstance(scope_id := scope.get("id"), int):
                type_node = self.expression_type_node(scope_id)
            # Неявный получатель — охватывающий класс, если MT не разрешил вызов в свободную
            # функцию (в Python f() в методе — всегда функция модуля).
            free_function = resolved is not None and self.procedure_owner_type(resolved) is None
            path = None if free_function else self.ast.get_path(call_id)
            while path is not None and type_node is None:
                node = self.get_node_by_id(path.id)
                declaration = node.get("declaration") if node else None
                if (
                    isinstance(declaration, dict)
                    and (owner := self.procedure_owner_type(cast(Node, declaration)))
                    is not None
                ):
                    type_node = owner
                    break
                path = path.parent
        while type_node is not None and type_node["type"] in {
            "pointer_type",
            "reference_type",
        }:
            target = type_node.get("target_type")
            type_node = cast(Node, target) if isinstance(target, dict) else None
        return type_node

    def expression_type_node(self, ast_id: int) -> Node | None:
        """Найти сохранённый AST-тип выражения по объявлениям и области видимости."""
        node = self.get_node_by_id(ast_id)
        if node is None:
            return None
        for field in ("target_type", "real_type"):
            target = node.get(field)
            if isinstance(target, dict) and isinstance(target.get("type"), str):
                return cast(Node, target)
        if node["type"] in CALL_NODE_TYPES:
            declaration_id = node.get("resolved_declaration_id")
            declaration = (
                self.get_node_by_id(declaration_id)
                if isinstance(declaration_id, int)
                else None
            )
            if declaration is None:
                definition = self.program_procedure_definition(ast_id)
                declaration = definition.get("declaration") if definition else None
            result = (
                declaration.get("return_type")
                if isinstance(declaration, dict)
                else None
            )
            return cast(Node, result) if isinstance(result, dict) else None
        if node["type"] == "parenthesized_expression":
            inner = node.get("expression")
            if isinstance(inner, dict) and isinstance(inner_id := inner.get("id"), int):
                return self.expression_type_node(inner_id)
            return None
        if node["type"] == "self_reference":
            return self.call_owner_type(ast_id)
        if node["type"] not in {
            "identifier",
            "qualified_identifier",
            "scoped_identifier",
        }:
            return None
        variable, argument = self._visible_declaration(ast_id)
        if variable is not None:
            return variable["type_ref"]
        if argument is not None:
            target = argument.get("target_type")
            return cast(Node, target) if isinstance(target, dict) else None
        name = self._scope_node_name(node)
        for declaration in self.nodes_cache.values():
            type_node = declaration.get("type_node")
            if (
                isinstance(type_node, dict)
                and self._scope_node_name(type_node.get("name")) == name
            ):
                return cast(Node, type_node)
        return None

    def _visible_declaration(
        self, ast_id: int
    ) -> tuple[ScopeVariable | None, Node | None]:
        """Ближайшее видимое объявление имени: переменная области видимости или параметр."""
        name = self._scope_node_name(self.get_node_by_id(ast_id))
        scope_table = self.source_map.get(
            "origin_scope_table", self.source_map["render_scope_table"]
        )
        path = self.ast.get_path(ast_id)
        while path is not None:
            for scope in scope_table["scopes"]:
                if scope.get("owner_ast_id") == path.id:
                    for variable in scope["variables"]:
                        if variable.get("name") == name:
                            return variable, None
            ancestor = self.get_node_by_id(path.id)
            declaration = ancestor.get("declaration") if ancestor else None
            arguments = (
                declaration.get("arguments", [])
                if isinstance(declaration, dict)
                else []
            )
            if isinstance(arguments, list):
                for argument in arguments:
                    if isinstance(argument, dict) and argument.get("name") == name:
                        return None, cast(Node, argument)
            path = path.parent
        for scope in scope_table["scopes"]:
            if scope.get("parent_id") is None:
                for variable in scope["variables"]:
                    if variable.get("name") == name:
                        return variable, None
        return None, None

    def variable_declarator(self, ast_id: int) -> Node | None:
        """Декларатор локальной или глобальной переменной, на которую ссылается имя."""
        variable, _ = self._visible_declaration(ast_id)
        declaration_id = (
            variable.get("declaration", {}).get("ast_id") if variable else None
        )
        declaration = (
            self.get_node_by_id(declaration_id)
            if isinstance(declaration_id, int)
            else None
        )
        declarators = declaration.get("declarators") if declaration else None
        if not isinstance(declarators, list):
            return None
        name = variable.get("name") if variable else None
        return next(
            (
                cast(Node, declarator)
                for declarator in declarators
                if isinstance(declarator, dict)
                and self._scope_node_name(declarator.get("identifier")) == name
            ),
            None,
        )

    @property
    def metrics(self) -> dict[str, Any]:
        return dict(self._metrics)

    def _remap(self, tlist: TokenList) -> list[Token]:
        tokens: list[Token] = tlist.get("items", [])  # type: ignore
        results = [
            colorize_token(
                Token(
                    token.get("id"),
                    token.get("value", "").replace("\r", ""),
                    token.get("token_type", ""),
                    token.get("type", ""),
                    i,
                    self._locate(i, token),
                    [],
                )
            )
            for i, token in enumerate(tokens)
            if not isinstance(token, Token)
        ]
        return results

    def _locate(self, index: int, token: TokenJson) -> NodePathElement | None:
        token_byte_pos: tuple[int, int] | None = token.get("byte_pos", None)  # type: ignore
        if not token_byte_pos:
            return None
        map_byteranges: dict[int, tuple[int, int]] = self._source_map.get(
            "byte_positions", {}
        )  # type: ignore

        candidates: list[tuple[int, tuple[int, int, int]]] = []
        for ast_id, byte_range in map_byteranges.items():
            ast_id = int(ast_id)
            ast_path = self.get_path(ast_id)
            start_byte, length = byte_range
            start_token_byte, token_length = token_byte_pos
            if (
                start_byte <= start_token_byte
                and start_token_byte + token_length <= start_byte + length
                and ast_path
                and ast_path.type != "program_entry_point"
            ):
                # При одинаковом диапазоне (тело ветки case из одного оператора) токен
                # принадлежит самому вложенному узлу, иначе оператор остаётся без позиции.
                candidates.append((ast_id, (length, -start_byte, -_node_path_depth(ast_path))))
        candidates.sort(key=lambda x: x[1])  # по уровню вложенности
        if candidates:
            ast_id = candidates[0][0]
            path_element = self._ast.get_path(ast_id)
            if path_element:
                return path_element

    @property
    def token_count(self) -> int:
        return len(self._tokens)

    @property
    def code(self) -> str:
        return self._code

    @property
    def bytes(self) -> bytes:
        return self._code.encode("utf-8")

    @property
    def line_count(self) -> int:
        return self.code.count("\n")

    @property
    def last_processed(self) -> Sequence[RendererEntity] | None:
        return self._last_stream.result() if self._last_stream else None

    def get_token(self, index: int | slice) -> Token | list[Token] | None:
        if isinstance(index, slice):
            if 0 <= index.start < len(self._tokens) and 0 <= (index.stop - 1) < len(
                self._tokens
            ):
                return self._tokens[index]  # type: ignore
        else:
            if 0 <= index < len(self._tokens):
                return self._tokens[index]
        return None

    def token_indexof(self, token: Token):
        return self._tokens.index(token)

    def code_piece(self, ast_node_id: int) -> str | None:
        if node := self.lifetime_nodes.get(ast_node_id):
            return str(node["label"])
        byte_range: tuple[int, int] = self._source_map.get("byte_positions", {}).get(  # type: ignore
            str(ast_node_id)
        )
        code = self.bytes
        if not byte_range:
            return None
        return code[byte_range[0] : byte_range[0] + byte_range[1]].decode("utf-8")

    def line_number(self, token: int | Token) -> int | None:
        line = 1
        token_index = token.index if isinstance(token, Token) else token
        for i, current in enumerate(self):
            if i == token_index:
                return line
            if newlines := current.has_newline():
                line += newlines
        return None

    def line_number_range(
        self, ast_node: int | NodePathElement
    ) -> tuple[int, int] | None:
        ast_node_id = ast_node.id if isinstance(ast_node, NodePathElement) else ast_node
        token_start, token_end = self.token_index_range(ast_node_id) or (None, None)
        if token_start is None or token_end is None:
            return None
        start_line = self.line_number(token_start)
        # token_index_range возвращает полуоткрытый диапазон [start, end)
        end_line = self.line_number(token_end - 1)
        if start_line is None or end_line is None:
            return None
        return start_line, end_line

    def code_line_number_by_id(self, ast_id: int | str) -> int | None:
        """
        Возвращает номер строки (1-based) по ast_id узла.
        """
        try:
            node_id = int(ast_id)
        except (TypeError, ValueError):
            return None

        line_range = self.line_number_range(node_id)
        if not line_range:
            return None
        return line_range[0]

    def line_number_to_ast_node(self, line_number: int) -> NodePathElement | None:
        """
        Ищет в строке кода наименее вложенный узел ast. Если таких узлов на одном уровне несколько или нет, то возвращается None
        """
        candidates = self.line_number_to_ast_nodes(line_number)
        if not candidates:
            return None

        by_depth: dict[int, list[NodePathElement]] = {}
        for candidate in candidates:
            by_depth.setdefault(_node_path_depth(candidate), []).append(candidate)

        least_depth = min(by_depth)
        least_nested = by_depth[least_depth]
        if len(least_nested) != 1:
            return None
        return least_nested[0]

    def line_number_to_ast_nodes(self, line_number: int) -> list[NodePathElement]:
        """
        Возвращает все AST-узлы, начинающиеся на указанной строке, в порядке обхода по token range.
        """
        if line_number < 1:
            return []

        candidates: list[tuple[int, int, NodePathElement]] = []
        for ast_id, (path, _node) in self._ast:
            if path.type == "program_entry_point":
                continue

            token_range = self.token_index_range(ast_id)
            if token_range is None:
                continue

            start_line = self.line_number(token_range[0])
            if start_line == line_number:
                candidates.append((token_range[0], _node_path_depth(path), path))

        if not candidates:
            return []

        candidates.sort(key=lambda item: (item[0], item[1], item[2].id))
        return [path for _token_start, _depth, path in candidates]

    @property
    def nodes_cache(self) -> dict[int, Node]:
        """
        Совместимый с ASTNodeAnalyzer интерфейс доступа к AST-узлам по ID.

        Используется, в частности, при поиске ast_id для событий в runtime-сценариях.
        """
        return {node_id: node for node_id, (_path, node) in self._ast._cache.items()}

    def get_node_by_id(self, node_id: int | str) -> Node | None:
        """
        Совместимый с ASTNodeAnalyzer метод доступа к узлу по ID.
        """
        try:
            nid = int(node_id)
        except (TypeError, ValueError):
            return None
        return self.lifetime_nodes.get(nid) or self._ast.get(nid)

    def token_index_range(
        self, ast_node: int | NodePathElement
    ) -> tuple[int, int] | None:
        ast_node_id = ast_node.id if isinstance(ast_node, NodePathElement) else ast_node
        if node := self.lifetime_nodes.get(ast_node_id):
            ast_node_id = cast(int, node["source_node_id"])
        min_i, max_i = self.token_count, 0
        for i, token in enumerate(self):
            if not token.ast_node:
                continue
            is_own = token.ast_node.id == ast_node_id
            # Комментарий в конце строки Meaning Tree вешает на выражение
            # (trailing_comments), но кодом узла он не является: иначе диапазон
            # узла растягивается до конца строки, например за `:` заголовка if.
            is_descendant = (
                token.ast_node.has_parent(ast_node_id) and token.type != "comment"
            )
            if is_own or is_descendant:
                min_i = min(min_i, i)
                max_i = max(max_i, i)
        if min_i <= max_i:
            return (min_i, max_i + 1)
        return None

    def is_first_node_token(self, token: Token | int, ast_node: int | NodePathElement):
        ast_node_id = ast_node.id if isinstance(ast_node, NodePathElement) else ast_node
        token_index = self.token_indexof(token) if isinstance(token, Token) else token
        trange = self.token_index_range(ast_node_id)
        if trange:
            return token_index == trange[0]

    def is_last_node_token(self, token: Token | int, ast_node: int | NodePathElement):
        ast_node_id = ast_node.id if isinstance(ast_node, NodePathElement) else ast_node
        token_index = self.token_indexof(token) if isinstance(token, Token) else token
        trange = self.token_index_range(ast_node_id)
        if trange:
            return token_index == (trange[-1] - 1)

    @staticmethod
    def _scope_node_ast_id(node: Any) -> int | None:
        if not isinstance(node, dict):
            return None
        raw_id = node.get("ast_id")
        if raw_id is None:
            return None
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _scope_node_type(node: Any) -> str | None:
        if not isinstance(node, dict):
            return None
        node_type = node.get("node_type")
        return node_type if isinstance(node_type, str) else None

    @staticmethod
    def _scope_node_name(node: Any) -> str | None:
        if isinstance(node, str):
            return node or None
        if not isinstance(node, dict):
            return None
        identifier = node.get("identifier")
        if isinstance(identifier, str) and identifier:
            return identifier
        repr_name = node.get("repr_name")
        if isinstance(repr_name, str) and repr_name:
            return repr_name
        name = node.get("name")
        if isinstance(name, str) and name:
            return name
        return None

    def _append_global_declaration(self, name: str, ast_id: int) -> None:
        entry = (name, ast_id)
        if entry not in self._declarations["globals"]:
            self._declarations["globals"].append(entry)

    def _append_function_declaration(self, name: str, ast_id: int) -> None:
        entry = (name, ast_id)
        if entry not in self._declarations["functions"]:
            self._declarations["functions"].append(entry)

    def _append_class_declaration(self, name: str, ast_id: int) -> None:
        entry = (name, ast_id)
        if any(class_decl[0] == entry for class_decl in self._declarations["classes"]):
            return
        self._declarations["classes"].append(
            (entry, {"methods": [], "fields": [], "classes": []})
        )

    def _process_scope_table_declarations(self, scope_table: ScopeTable) -> None:
        definitions_by_decl_id: dict[int, int] = {}
        symbols = scope_table.get("symbols")
        if isinstance(symbols, dict):
            symbol_declarations = symbols.get("declarations", [])
            if isinstance(symbol_declarations, list):
                for item in symbol_declarations:
                    if not isinstance(item, dict):
                        continue
                    decl = item.get("declaration")
                    decl_type = self._scope_node_type(decl)
                    decl_id = self._scope_node_ast_id(decl)
                    name = item.get("name")
                    if not isinstance(name, str) or not name or decl_id is None:
                        continue
                    if decl_type == "function_declaration":
                        self._append_function_declaration(name, decl_id)
            definitions = symbols.get("definitions", [])
            if isinstance(definitions, list):
                for item in definitions:
                    if not isinstance(item, dict):
                        continue
                    decl_id = self._scope_node_ast_id(item.get("declaration"))
                    definition_id = self._scope_node_ast_id(item.get("definition"))
                    if decl_id is not None and definition_id is not None:
                        definitions_by_decl_id[decl_id] = definition_id

        scopes = scope_table.get("scopes", [])
        if not isinstance(scopes, list):
            return

        for scope in scopes:
            if not isinstance(scope, dict) or scope.get("parent_id") is not None:
                continue

            declarations = scope.get("declarations", [])
            if isinstance(declarations, list):
                for item in declarations:
                    if not isinstance(item, dict):
                        continue
                    decl = item.get("declaration")
                    decl_type = self._scope_node_type(decl)
                    decl_id = self._scope_node_ast_id(decl)
                    name = item.get("name")
                    if not isinstance(name, str) or not name or decl_id is None:
                        continue
                    if decl_type == "function_declaration":
                        self._append_function_declaration(
                            name, definitions_by_decl_id.get(decl_id, decl_id)
                        )

            variables = scope.get("variables", [])
            if isinstance(variables, list):
                for item in variables:
                    if not isinstance(item, dict):
                        continue
                    decl = item.get("declaration")
                    decl_id = self._scope_node_ast_id(decl)
                    name = item.get("name")
                    if isinstance(name, str) and name and decl_id is not None:
                        self._append_global_declaration(name, decl_id)

            type_declarations = scope.get("type_declarations", [])
            if isinstance(type_declarations, list):
                for item in type_declarations:
                    if not isinstance(item, dict):
                        continue
                    decl = item.get("declaration")
                    decl_type = self._scope_node_type(decl)
                    if decl_type not in {"class_declaration", "structure_declaration"}:
                        continue
                    decl_id = self._scope_node_ast_id(decl)
                    name = self._scope_node_name(decl)
                    if name is None or decl_id is None:
                        continue
                    self._append_class_declaration(
                        name, definitions_by_decl_id.get(decl_id, decl_id)
                    )

    def _process_declarations(self) -> None:
        self._process_scope_table_declarations(
            self._source_map["render_scope_table"]
        )

    def __getattr__(self, name):
        # Проксирование к ASTNodeAnalyzer
        try:
            return getattr(self._ast, name)  # если нет в текущем объекте только
        except AttributeError:
            raise AttributeError(
                f"{self.__class__.__name__!r} object has no attribute {name!r}"
            ) from None

    @property
    def ast(self) -> ASTNodeManager:
        return self._ast

    @property
    def source_map(self) -> SourceMap:
        return self._source_map

    def __iter__(self):
        return iter(self._tokens)

    def stream(
        self,
        from_: int | None = None,
        to: int | None = None,
        step: int = 1,
        *,
        lookaround: int = 1,
    ) -> Generator[TokenCursor]:
        """
        Итератор токен, который имеет курсор текущего просматриваемого элемента с индексом 0,
        а также токены слева и справа, если есть, максимальный радиус задает `lookaround`
        """
        from_ = from_ if from_ is not None else 0
        to = to if to is not None else self.token_count

        if from_ < 0 or to > self.token_count or from_ >= to:
            raise IndexError("Token stream 'from' index is out of range")
        if to < 1 or to > self.token_count + 1:
            raise IndexError("Token stream 'to' index is out of range")
        if step < 1:
            raise ValueError("Token stream 'step' must be at least 1")

        for i in range(from_, to, step):
            tokens = []
            center_offset = lookaround + min(i - lookaround, 0)
            for j in range(i - lookaround, i + lookaround + 1):
                if j < 0 or j >= len(self._tokens):
                    continue
                token = self.get_token(j)
                tokens.append(token if token is not None else {})
            yield TokenCursor(self, lookaround, i, tokens, center_offset)

    def apply_injections(
        self,
        injections: "list[Injection] | type[InjectionPool]",
        from_: int | None = None,
        to: int | None = None,
        step: int = 1,
        lookaround: int = 3,
    ):
        """
        К токенам применяется набор трансформаций - инъекций,
        где каждая инъекция - совокупность предиката(-ов) её применимости и действия
        Действие имеет курсор, аналогичный `stream`.

        Кнопка не может быть в центральном элементе курсора, но может быть в окружающих.
        Логика их появления не определена, поэтому нельзя полагаться на наличие этих кнопок
        в индексах курсора, отличных от нуля (используйте `stream_ensure_token` или `TokenCursor.token`)
        """
        self._last_stream = InjectionManager(self, None, from_, to, step, lookaround)
        return self._last_stream.apply(injections)

    def injection_stream(
        self,
        conditions: Iterable[Observation],
        from_: int | None = None,
        to: int | None = None,
        step: int = 1,
        lookaround: int = 3,
    ) -> Generator["InjectionPoint"]:
        """
        Создается итератор, который останавливается только при срабатывании предиката наблюдения

        Курсор аналогичен курсору из `stream`, но обновляется в соответствии
        с добавленными/удаленными элементами на каждом шаге,
        т. е. ссылается на изменяемый буфер.

        Кнопка не может быть в центральном элементе курсора, но может быть в окружающих.
        Логика их появления не определена, поэтому нельзя полагаться на наличие этих кнопок
        в индексах курсора, отличных от нуля (используйте `TokenCursor.token`)
        """
        self._last_stream = InjectionManager(
            self, conditions, from_, to, step, lookaround
        )
        yield from self._last_stream


class InjectionPoint(TokenCursor):
    def __init__(
        self,
        owner: "InjectionManager",
        lookaround: int,
        real_index: int,
        matched_conditions: list[Observation],
        buf: "list[RendererEntity] | list_view",
        center_override: int | None = None,
        context_node: NodePathElement | None = None,
    ):
        super().__init__(owner._owner, lookaround, real_index, buf, center_override)
        self._injection_owner = owner
        self._context_node = context_node
        self._matched_conditions = matched_conditions

    @property
    def matched_conditions(self) -> list[Observation]:
        return self._matched_conditions

    @property
    def context_node(self) -> NodePathElement | None:
        return self._context_node

    @property
    def applied_injections_before(self):
        return self._injection_owner._applied_count

    def cancel(self):
        """Отменяет инъекцию"""
        raise SkipStreamIterationException()

    def push_before(self, *items: RendererEntity):
        self.insert(0, *items)

    def push_after(self, *items: RendererEntity):
        self.insert(1, *items)

    def __setitem__(self, index: int, item: RendererEntity):
        self._buf[self._align(index)] = item
        self._injection_owner._trigger()

    def remove_after(self, count: int):  # в пределах lookaround
        self.remove(1, count)

    def remove_before(self, count: int):  # в пределах lookaround
        self.remove(0, count, rtl=True)

    def flag(self, name: str, value: int | bool | None = None) -> int | bool | None:
        self._owner._flags.setdefault(name, value)
        return self._owner._flags[name]

    @property
    def distances(self) -> tuple[int, int]:
        """Использовать вместо `lookaround`, так как теперь буфер может изменяться"""
        return (self._align(0), len(self._buf) - self._align(1) - 1)

    def insert(self, i: int, *items: RendererEntity):
        aligned_i = self._align(i)
        if i <= 0:
            self._real_index += len(items)
            self._center += len(items)
        self._buf[aligned_i:aligned_i] = items
        self._injection_owner._trigger()

    def remove(self, i: int, count: int, rtl=False):
        i = self._align(i)
        if count <= 0:
            return
        if rtl:
            # Режим Backspace: удаляем элементы СЛЕВА от i
            # Диапазон: [i - count, i)
            # max(0, ...) нужен, чтобы не уйти в отрицательные индексы
            start = max(0, i - count)
            end = i
        else:
            # Режим Delete: удаляем элементы СПРАВА от i (включая i)
            # Диапазон: [i, i + count)
            start = i
            end = i + count

        # Используем срез для удаления (работает для list и bytearray)
        del self._buf[start:end]
        self._injection_owner._trigger()


class list_view:
    def __init__(self, src: list, indices: Iterable[int] | range):
        self._src = src
        self._indices = list(indices)

    def __iter__(self):
        for i in self._indices:
            yield self._src[i]

    def __getitem__(self, i: int | slice):
        if isinstance(i, slice):
            start = (
                None if i.start is None else cast(int, self.translate_index(i.start))
            )
            stop = None if i.stop is None else cast(int, self.translate_index(i.stop))
            return self._src[start : stop : i.step]
        return self._src[self.translate_index(i)]

    def __setitem__(self, i: int | slice, item: Any):
        if isinstance(i, slice):
            start, stop, step = i.indices(len(self._indices))

            if step != 1:
                # Extended slice - размер должен совпадать
                target_indices = self._indices[i]
                if hasattr(item, "__iter__") and not isinstance(item, str):
                    items = list(item)
                    if len(items) != len(target_indices):
                        raise ValueError(
                            f"attempt to assign sequence of size {len(items)} "
                            f"to extended slice of size {len(target_indices)}"
                        )
                    for idx, val in zip(target_indices, items):
                        self._src[idx] = val
                else:
                    for idx in target_indices:
                        self._src[idx] = item
            else:
                # Simple slice - можно вставлять/удалять
                old_indices = self._indices[start:stop]
                items = (
                    list(item)
                    if hasattr(item, "__iter__") and not isinstance(item, str)
                    else [item]
                )

                # Определяем позицию вставки в исходном списке
                if start >= len(self._indices):
                    insert_pos = len(self._src)
                elif start == 0 and not self._indices:
                    insert_pos = 0
                else:
                    insert_pos = (
                        self._indices[start]
                        if start < len(self._indices)
                        else len(self._src)
                    )

                # Удаляем старые элементы (с конца)
                for src_idx in sorted(old_indices, reverse=True):
                    del self._src[src_idx]
                    if src_idx < insert_pos:
                        insert_pos -= 1

                # Вставляем новые элементы
                for offset, val in enumerate(items):
                    self._src.insert(insert_pos + offset, val)

                # Пересчитываем индексы
                new_indices = []

                for idx_pos, idx in enumerate(self._indices):
                    if idx_pos < start or idx_pos >= stop:
                        # Считаем сдвиг
                        deleted_before = sum(1 for d in old_indices if d < idx)
                        added_offset = len(items) if idx >= insert_pos else 0
                        new_indices.append(idx - deleted_before + added_offset)

                # Добавляем новые индексы на место старых
                new_item_indices = list(range(insert_pos, insert_pos + len(items)))
                self._indices = (
                    new_indices[:start] + new_item_indices + new_indices[start:]
                )
        else:
            self._src[self._indices[i]] = item

    def __delitem__(self, item: int | slice):
        if isinstance(item, int):
            return self.pop(item)

        # Получаем индексы для удаления
        indices_to_remove = self._indices[item]

        # Проверяем валидность всех индексов
        for idx in indices_to_remove:
            if idx < 0 or idx >= len(self._src):
                raise IndexError(f"source index {idx} out of range")

        # Удаляем из исходного списка (с конца, чтобы не сбить индексы)
        sorted_to_remove = sorted(indices_to_remove, reverse=True)
        for src_idx in sorted_to_remove:
            del self._src[src_idx]

        # Обновляем индексы view
        deleted_set = set(indices_to_remove)
        new_indices = []

        for idx in self._indices:
            if idx in deleted_set:
                continue
            # Считаем смещение
            offset = sum(1 for d in sorted_to_remove if d < idx)
            new_indices.append(idx - offset)

        self._indices = new_indices

    def __len__(self):
        return len(self._indices)

    @property
    def source(self):
        return self._src

    def translate_index(self, i: int | slice) -> int | slice:
        if isinstance(i, slice):
            return slice(
                self.translate_index(i.start), self.translate_index(i.stop), i.step
            )
        if i < 0 or i >= len(self._indices):
            raise IndexError(f"Invalid list_view position, {i}")
        return self._indices[i]

    def insert(self, pos: int, item: Any):
        """Вставляет элемент в исходный список и обновляет индексы"""
        # Находим позицию в исходном списке
        if pos < 0 or pos > len(self._indices):
            raise IndexError(f"Position {pos} not found in list_view")
        insert_idx = (
            self._indices[-1] + 1 if pos == len(self._indices) else self._indices[pos]
        )

        # Вставляем в исходный список
        self._src.insert(insert_idx, item)

        # Обновляем все индексы >= insert_idx
        self._indices = [idx + 1 if idx >= insert_idx else idx for idx in self._indices]

        # Добавляем новый индекс
        self._indices.insert(pos, insert_idx)

    def remove(self, item: Any):
        """Удаляет первое вхождение элемента"""
        for i, idx in enumerate(self._indices):
            if self._src[idx] == item:
                self.pop(i)
                return
        raise ValueError(f"{item} not in list_view")

    def pop(self, pos: int = -1):
        """Удаляет элемент по позиции в view"""
        if not self._indices:
            raise IndexError("pop from empty list_view")

        # Получаем индекс в исходном списке
        src_idx = self._indices[pos]
        item = self._src[src_idx]

        # Удаляем из исходного списка
        del self._src[src_idx]

        # Обновляем индексы
        self._indices.pop(pos)
        self._indices = [idx - 1 if idx > src_idx else idx for idx in self._indices]

        return item


class InjectionManager:
    def __init__(
        self,
        tokens: CodeManager,
        conditions: Iterable[Observation] | None = None,
        from_: int | None = None,
        to_: int | None = None,
        step: int | None = None,
        lookaround: int = 1,
    ):
        self._lookaround = lookaround
        self._owner = tokens
        self._conditions = conditions
        self._applied_count = 0
        self._skipped_count = 0
        self._triggered = False
        self._origin = tokens._tokens[from_:to_:step]
        self._result: list[RendererEntity] = list(self._origin)  # type: ignore
        self._ptr = -1
        self._flags: dict[str, int | bool] = {}

    def _trigger(self):
        self._triggered = True

    def __detect_trigger(self):
        if self._triggered:
            self._applied_count += 1
            self._triggered = False

    def _count_injected_before(self, abs_pos: int) -> int:
        return sum(
            1
            for i, x in enumerate(self._result)
            if i < abs_pos and not isinstance(x, Token)
        )

    def __next__(self):
        self.__detect_trigger()
        self._ptr += 1
        if self._ptr >= len(self._origin):
            raise StopIteration
        ptr = self._result.index(self._origin[self._ptr])
        lookaround_delta = min(ptr - self._lookaround, 0)
        begin_index = max(ptr - self._lookaround, 0)
        center_buf_position = self._lookaround + lookaround_delta
        center_index = begin_index + center_buf_position
        end_index = min(ptr + self._lookaround + 1, len(self._result))

        buffer = list_view(self._result, range(begin_index, end_index))
        cursor = TokenCursor(
            self._owner, self._lookaround, center_index, buffer, center_buf_position
        )
        matched: list[Observation] = []
        for obs in self._conditions or []:
            try:
                if obs(cursor):
                    matched.append(obs)
            except SkipStreamIterationException:
                pass
        context_node: NodePathElement | None = cursor._context_node
        cursor = InjectionPoint(
            self,
            cursor.lookaround,
            center_index,
            matched,
            buffer,
            center_buf_position,
            context_node,
        )
        return cursor

    def __iter__(self) -> Iterator[InjectionPoint]:
        return self

    def apply(self, pool: "list[Injection] | type[InjectionPool]"):
        if isinstance(pool, type) and issubclass(pool, InjectionPool):
            pool = pool.declared_injections()
        self._conditions = observations_from(pool)
        for point in self:
            for injection in pool:
                try:
                    injection(point)
                    self.__detect_trigger()
                except SkipStreamIterationException:
                    self._skipped_count += 1

    def result(self) -> Sequence[RendererEntity]:
        return self._result


def manage_code(tokens: TokenList, source_map: SourceMap) -> CodeManager:
    analyzer = ASTNodeManager(source_map.get("origin", {}))  # type: ignore
    analyzer._process()
    return CodeManager(analyzer, source_map, tokens)


def prepare_code(
    code: str,
    language: SupportedProgrammingLanguage,
    mode: Literal["full", "simple", "procedural", "expression"] = "procedural",
    target_language: SupportedProgrammingLanguage | None = None,
) -> CodeManager:
    config: JSON = {"translationUnitMode": mode}
    # С CRLF MT оставляет \r в тексте комментариев и теряет их токены, и маркеры <! … >
    # не находят свою строку. CRLF присылает, например, textarea формы playground.
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    if target_language is not None and target_language != language:
        # Source map перевода хранит дерево исходника, а печатает дерево, доработанное
        # под целевой язык (например, else цикла становится флагом и if). Перевод
        # разбирается заново, чтобы дерево, действия и показанный код совпадали.
        translated = convert(code, language, target_language, config=config)
        if not isinstance(translated, str):
            raise ValueError(f"Failed to translate code to {target_language}")
        code, language = translated, target_language
    # 1. Токенизация
    tokens_list = to_tokens(language, code, language, config=config)
    if not tokens_list:
        raise ValueError("Failed to tokenize code (backend returned None)")

    # 2. Source Map
    source_map = convert(code, language, language, source_map=True, config=config)
    if not source_map or not isinstance(source_map, dict):
        raise ValueError("Failed to generate source map")
    return manage_code(tokens_list, source_map)


def observable_token(
    before: list[Observation] | None = None,
    name: str = "",
) -> Callable[[Callable], Any]:
    """
    Фабрика декораторов.
    Использование: @observable_token(before=[...], name="...")
    """

    def decorator(observation: Callable[[TokenCursor], bool | None]) -> Any:
        nonlocal name
        if not name:
            name = observation.__name__

        @wraps(observation)
        def wrapper(cur: TokenCursor | NodePathElement) -> bool | None:
            for obs in before or []:
                # Если условие before не выполнено, прерываем
                if obs(cur) is False:
                    return False
            return observation(cur)  # type: ignore

        # Метаданные
        wrapper.accepts_node_only = False  # type: ignore
        wrapper.id = name  # type: ignore

        # Хелпер для инъекции. Мы передаем сам 'wrapper' как условие,
        # но так как мы вернем staticmethod, используем саму функцию wrapper для регистрации.
        wrapper.use_for = lambda x: injection_for_all(wrapper)(x)  # type: ignore

        # Возвращаем staticmethod, чтобы метод в классе не требовал self
        return staticmethod(wrapper)

    return decorator


def observable_node(
    before: list[Observation] | None = None, name: str = ""
) -> Callable[[Callable], Any]:
    """
    Фабрика декораторов.
    Использование: @observable_node(name="is_atomic")
    """

    def decorator(observation: Callable[[NodePathElement], bool | None]) -> Any:
        nonlocal name
        if not name:
            name = observation.__name__

        @wraps(observation)
        def wrapper(cur: TokenCursor | NodePathElement) -> bool | None:
            for obs in before or []:
                res = obs(cur)
                if not res:
                    return res

            # Логика приведения типов
            if isinstance(cur, TokenCursor):
                tok = cur[0]
                if isinstance(tok, Token) and tok.ast_node:
                    cur = tok.ast_node
                else:
                    raise ValueError("Required Token as RendererEntity for observation")

            return observation(cur)

        # Метаданные
        wrapper.accepts_node_only = True  # type: ignore
        wrapper.id = name  # type: ignore
        wrapper.use_for = lambda x: injection_for_all(wrapper)(x)  # type: ignore

        # Возвращаем staticmethod
        return staticmethod(wrapper)

    return decorator


def injection_for_any(*for_: Observation) -> Callable[[Callable], Any]:
    """
    Декоратор-фабрика.
    Использование: @injection_for(condition1, condition2)
    """

    def decorator(injection: Callable[[InjectionPoint], None]):
        @wraps(injection)
        def wrapper(point: InjectionPoint) -> bool:
            matched = set(for_) & set(point.matched_conditions)
            if matched:
                injection(point)
                return True
            return False

        wrapper.conditions = for_  # type: ignore
        return wrapper

    return decorator


def injection_for_all(*for_: Observation) -> Callable[[Callable], Any]:
    """
    Декоратор-фабрика.
    Использование: @injection_for(condition1, condition2)
    """

    def decorator(injection: Callable[[InjectionPoint], None]):
        @wraps(injection)
        def wrapper(point: InjectionPoint) -> bool:
            base = set(for_)
            matched = set(for_) & set(point.matched_conditions)
            if len(matched) == len(base):
                injection(point)
                return True
            return False

        wrapper.conditions = [join_observations(for_)]  # type: ignore
        return wrapper

    return decorator


class InjectionPool:
    def __init_subclass__(cls):
        for name, attr in cls.__dict__.items():
            if callable(attr) and not name.startswith("__"):
                setattr(cls, name, staticmethod(attr))

    def __new__(cls, *args, **kwargs):
        raise TypeError("Injection pool classes cannot be instantiated")

    @classmethod
    def declared_observations(cls) -> list[Observation]:
        """Возвращает все методы класса, соответствующие протоколу Observation"""
        observations = []
        # inspect.getmembers автоматически разворачивает дескрипторы (staticmethod),
        # возвращая сами функции-обертки, у которых есть нужные атрибуты.
        for name, value in inspect.getmembers(cls):
            if not name.startswith("__") and isinstance(value, Observation):
                observations.append(value)
        return observations

    @classmethod
    def declared_injections(cls) -> list[Injection]:
        """Возвращает все методы класса, соответствующие протоколу Injection"""
        injections = []
        for name, value in inspect.getmembers(cls):
            if not name.startswith("__") and isinstance(value, Injection):
                injections.append(value)
        return injections


def join_observations(obs: Sequence[Observation], name: str = "") -> Observation:
    if len(obs) == 1:
        return obs[0]

    def joined_obs(cur: TokenCursor) -> bool | None:
        res = False
        for o in obs:
            res = o(cur)
            if not res:
                return res
        return res

    return observable_token(name=name)(joined_obs)


def observations_from(pool: list[Injection]) -> list[Observation]:
    res = []
    for inj in pool:
        res.extend(inj.conditions)
    return res


def stream_require[T](obj: T | None, msg: str | None = None) -> T:
    """
    Пропускает итерацию (наблюдение или инъекция), если значение - None
    Пропускает только при вызове `apply_injections`, в остальных случаях - исключение
    """
    if obj is None:
        raise SkipStreamIterationException(
            msg or "Stream point requires non null element"
        )
    return obj


def stream_ensure_token(obj: Any) -> Token:
    """
    Пропускает итерацию (наблюдение или инъекция), если значение не типа `Token`
    Пропускает только при вызове `apply_injections`, в остальных случаях - исключение
    """
    if not isinstance(obj, Token):
        raise SkipStreamIterationException(
            "Stream point requires token at specified position"
        )
    return obj


def is_language(name: SupportedProgrammingLanguage) -> Observation:

    @observable_token()
    def is_language_instance(cur: TokenCursor) -> bool | None:
        return cur.manager.language == name

    return is_language_instance


def is_language_not_in(names: list[SupportedProgrammingLanguage]) -> Observation:
    @observable_token()
    def is_notlanguage_instance(cur: TokenCursor) -> bool | None:
        return cur.manager.language not in names

    return is_notlanguage_instance
