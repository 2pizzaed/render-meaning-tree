"""Типы и формальные/фактические сигнатуры из AST MeaningTree."""

from __future__ import annotations

import builtins
from dataclasses import replace
from graphlib import CycleError, TopologicalSorter
from itertools import combinations, pairwise
from typing import cast

from src.ast_managers import ast_parent_types, ast_type_name
from src.generator.registry import SituationRegistry
from src.generator.type_conversions import STANDARD_TYPES, TypeConversionRegistry
from src.model.situation import (
    CallArgument,
    CallSignature,
    MethodDispatchKind,
    Type,
    TypeKind,
    ValueCategory,
)
from src.types import CALL_NODE_TYPES, Node

_TYPE_DECLARATIONS = {
    "class_declaration",
    "structure_declaration",
    "interface_declaration",
    "enum_declaration",
}
_NAMED_TYPES = {
    "user_type",
    "class_type",
    "structure_type",
    "interface_type",
    "enum_type",
}
# MT передаёт обёртку Java как тип примитива с is_boxed.
_JAVA_BOXED_NAMES = {
    "boolean": "Boolean",
    "byte": "Byte",
    "short": "Short",
    "char": "Character",
    "int": "Integer",
    "long": "Long",
    "float": "Float",
    "double": "Double",
}
_PROCEDURES = {
    "function_declaration",
    "method_declaration",
    "object_constructor_declaration",
    "object_destructor_declaration",
}


def generate_types_and_signatures(registry: SituationRegistry) -> None:
    """Заполнить реестр типов и сигнатур после построения конструктов."""
    _TypeSignatureBuilder(registry).generate()


def _node(value: object) -> Node | None:
    """Распознать AST-узел среди произвольных значений JSON."""
    if (
        isinstance(value, dict)
        and isinstance(value.get("id"), int)
        and isinstance(value.get("type"), str)
    ):
        return cast(Node, value)
    return None


def _name(value: object) -> str:
    """Прочитать строковое имя либо полное имя AST-идентификатора."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name = value.get("repr_name") or value.get("name")
        return name if isinstance(name, str) else ""
    return ""


def _class_node(type_node: Node | None) -> Node | None:
    """Тип объекта за указателем или ссылкой; не класс - None."""
    while type_node is not None and type_node["type"] in {"pointer_type", "reference_type"}:
        type_node = _node(type_node.get("target_type"))
    return type_node if type_node is not None and type_node["type"] in _NAMED_TYPES else None


type _MethodKey = tuple[str, tuple[str, ...]]


def _arguments(declaration: Node) -> list[Node]:
    """Получить параметры объявления с сохранением исходного порядка."""
    arguments = declaration.get("arguments", [])
    return (
        [node for value in arguments if (node := _node(value)) is not None]
        if isinstance(arguments, list)
        else []
    )


def _modifiers(declaration: Node) -> set[str]:
    """Прочитать строковые модификаторы объявления из AST."""
    modifiers = declaration.get("modifiers", [])
    return (
        {value for value in modifiers if isinstance(value, str)}
        if isinstance(modifiers, list)
        else set()
    )


def _method_key(declaration: Node) -> _MethodKey:
    """Сопоставить переопределения по имени и типам параметров, включая примитивы."""
    name = (
        "~"
        if declaration["type"] == "object_destructor_declaration"
        else _name(declaration.get("name"))
    )
    return name, tuple(
        ast_type_name(target)
        if (target := _node(arg.get("target_type"))) is not None
        else "unknown"
        for arg in _arguments(declaration)
    )


class _TypeSignatureBuilder:
    def __init__(self, registry: SituationRegistry) -> None:
        self.registry = registry
        self.code = registry.code
        self.conversions = TypeConversionRegistry(self.code.language)
        self.nodes = list(self.code.nodes_cache.values())
        self.declarations = {
            node["id"]: node
            for node in self.nodes
            if node["type"] in _TYPE_DECLARATIONS
        }
        self.procedures = [node for node in self.nodes if node["type"] in _PROCEDURES]
        self.definitions = {
            declaration["id"]: node
            for node in self.nodes
            if (declaration := _node(node.get("declaration"))) is not None
            and declaration["type"] in _PROCEDURES
        }
        self.methods: dict[str, dict[_MethodKey, bool]] = {}
        self.by_prototype: dict[int, CallSignature] = {}
        self.this_targets: dict[int, Node] = {}
        self.type_declarations: dict[Type, Node] = {}

    def _standard_type(self, node: Node) -> tuple[str, str] | None:
        """Сопоставить сохранённый в AST тип с ID объекта языкового тега."""
        if node["type"] not in _NAMED_TYPES | {
            "boolean_type",
            "int_type",
            "float_type",
            "character_type",
            "string_type",
            "object_type",
            "no_return",
        }:
            return None
        language = self.code.language
        name = _name(node.get("name"))
        match node["type"]:
            case "boolean_type":
                name = "boolean" if language == "java" else "bool"
            case "int_type" | "float_type" | "character_type":
                size = node.get("size")
                if not isinstance(size, int):
                    return None
                if node["type"] == "int_type":
                    if language == "python":
                        name = "int"
                    elif language == "java":
                        name = {8: "byte", 16: "short", 32: "int", 64: "long"}.get(
                            size, ""
                        )
                    else:
                        name = {
                            8: "signed char",
                            16: "short",
                            32: "int",
                            64: "long",
                        }.get(size, "")
                        if name and node.get("unsigned"):
                            name = "unsigned char" if size == 8 else "unsigned " + name
                elif node["type"] == "float_type":
                    name = (
                        "float"
                        if language == "python"
                        else {32: "float", 64: "double", 80: "long double"}.get(
                            size, ""
                        )
                    )
                else:
                    name = (
                        "char"
                        if language == "java"
                        else {8: "char", 16: "char16_t", 32: "char32_t"}.get(size, "")
                    )
            case "string_type":
                name = {"java": "String", "python": "str"}.get(language, "")
            case "object_type":
                name = {"java": "Object", "python": "object"}.get(language, "")
            case "no_return":
                name = "NoneType" if language == "python" else "void"
        if language == "java" and node.get("is_boxed"):
            name = _JAVA_BOXED_NAMES.get(name, "")
        # Объявленный пользователем класс с именем встроенного типа не подменяем.
        if any(
            _name(declaration.get("name")) == name
            for declaration in self.declarations.values()
        ):
            return None
        suffix = STANDARD_TYPES[language].get(name)
        if suffix is None:
            return None
        if language == "java":
            name = name.removeprefix("java.lang.")
        elif language == "python" and name == "None":
            name = "NoneType"
        return name, "type_" + suffix

    def generate(self) -> None:
        """Сначала зарегистрировать типы, затем наследование и сигнатуры."""
        self.registry.types.clear()
        self.registry.types_by_ast_id.clear()
        self.registry.call_signatures.clear()
        self.registry.rejection_reasons.clear()
        for declaration in self.declarations.values():
            self._type(_node(declaration.get("type_node")))
        for node in self.nodes:
            if node["type"] == "raise_exception_statement":
                exception_type = self._exception_type(_node(node.get("exception")))
            elif node["type"] == "catch_clause":
                types = node.get("exception_types")
                if not isinstance(types, list) or len(types) != 1:
                    continue
                exception_type = self._type(_node(types[0]))
            else:
                self._type(node)
                continue
            if exception_type is not None:
                self.registry.types_by_ast_id[node["id"]] = exception_type
        # Цепочка предков пользовательского класса может продолжаться в языковом теге.
        builtins = self.conversions.builtin_types | {
            t.domain_id: t for t in self.registry.types.values() if t.domain_id is not None
        }
        for key, builtin in builtins.items():
            if builtin.kind is TypeKind.REFERENCE and key != "type_object":
                parent = "type_int" if key == "type_bool" else "type_object"
                builtin.parents = [builtins[parent]]
        for declaration in self.declarations.values():
            type_ = self._type(_node(declaration.get("type_node")))
            if type_ is None:
                continue
            self.type_declarations[type_] = declaration
            type_.parents = [
                parent_type
                for parent in ast_parent_types(declaration)
                if (parent_type := self._type(parent)) is not None
            ]
            if self.code.language == "java" and not type_.parents and type_.domain_id is None:
                root = self.registry.types.get("Object")
                if root is not None and root.domain_id == "type_object":
                    type_.parents.append(root)
        for declaration in self.declarations.values():
            type_ = self._type(_node(declaration.get("type_node")))
            if type_ is None:
                continue
            methods = self._methods(type_)
            type_.is_abstract = (
                declaration["type"] == "interface_declaration"
                or "abstract" in _modifiers(declaration)
                or any(methods.values())
            )
        for declaration in self.procedures:
            self._signature(declaration)
        # У вынесенного определения C++ связи переопределения находятся на прототипе.
        for prototype_id, method in self.by_prototype.items():
            if method.dispatch is MethodDispatchKind.VIRTUAL:
                method.overrides = [
                    self.by_prototype[parent]
                    for parent in sorted(self.code.overridden_declarations(prototype_id))
                    if parent in self.by_prototype
                ]
                if self.code.language == "java" and method.owner is not None:
                    ancestors = method.owner.with_ancestors()
                    method.hides = [base for base in method.overrides if base.owner not in ancestors]
        if self.code.language in {"c++", "python"}:
            # Поиск по имени предшествует проверке числа и типов аргументов.
            precedence = self._python_mro_pairs() if self.code.language == "python" else set()
            definitions = self.registry.call_signatures.values()
            for method in definitions:
                if method.owner is None or not (method.owner.parents or precedence):
                    continue
                ancestors = method.owner.with_ancestors()[1:]
                method.hides = [
                    other for other in definitions
                    if other.name == method.name
                    and other.owner is not None
                    and (other.owner in ancestors or (method.owner, other.owner) in precedence)
                ]
        procedure_names = {s.name for s in self.registry.call_signatures.values()}
        for construct in self.registry.constructs.values():
            node = construct.ast_node
            if node["type"] in {"lifetime_constructor", "lifetime_destructor"}:
                resolved = node.get("resolved_declaration_id")
                assert resolved is not None
                formal = self.registry.call_signatures[resolved]
                self.registry.call_signatures[construct.ast_id] = CallSignature(
                    ast_id=construct.ast_id,
                    name=formal.name,
                    dispatch=MethodDispatchKind.EXPLICIT,
                    arguments=self._actual_arguments(node),
                    declared_owner=formal.owner,
                    call=construct,
                    object_class=formal.owner,
                )
                continue
            if node["type"] not in CALL_NODE_TYPES:
                continue
            callee = node.get("method_name") or node.get("function")
            callee_node = _node(callee)
            name = _name(
                callee_node.get("member")
                if callee_node and callee_node["type"] == "qualified_identifier"
                else callee
            )
            if name not in procedure_names:
                continue
            arguments = self._actual_arguments(node)
            static_type = self._type(self.code.declared_owner(node))
            object_class = self._type(_class_node(self.code.receiver_object_type(node)))
            receiver = self.code.call_receiver(node)
            if self.code.language == "python" and receiver and receiver["type"] == "self_reference":
                # В замкнутой иерархии без потомков класс self известен.
                enclosing = self._type(self.code.call_owner_type(node["id"]))
                if enclosing and not any(enclosing in t.parents for t in self.type_declarations):
                    object_class = enclosing
            if node["type"] == "function_call" and not any(
                s.name == name and s.owner is not None
                for s in self.registry.call_signatures.values()
            ):
                static_type = None
            dispatch = MethodDispatchKind.UNKNOWN
            resolved = node.get("resolved_declaration_id")
            if node.get("qualifier") or receiver and receiver["type"] == "super_class_reference":
                dispatch = MethodDispatchKind.EXPLICIT
            elif static_type is not None and isinstance(resolved, int):
                # Из разрешения MT берём только способ вызова. Перегрузку выбирают графы.
                formal = self.by_prototype.get(resolved) or self.registry.call_signatures.get(resolved)
                if formal:
                    dispatch = formal.dispatch
            # Без типа результата: его знает только уже выбранное объявление,
            # а выбор перегрузки от типа результата не зависит.
            self.registry.call_signatures[node["id"]] = CallSignature(
                ast_id=node["id"],
                name=name,
                dispatch=dispatch,
                arguments=arguments,
                declared_owner=static_type,
                call=construct,
                object_class=object_class,
            )
        if self.code.language == "c++":
            for owner in self.type_declarations:
                if len(owner.parents) > 1:
                    self._check_cpp_bases(owner)
            self._normalize_cpp_arguments()
        for type_ in self.registry.types.values():
            if type_.is_const and type_.name.startswith("const "):
                unqualified = self.registry.types.get(type_.name.removeprefix("const "))
                if unqualified is not None:
                    type_.unqualified = unqualified
                    type_.is_abstract = unqualified.is_abstract
                    type_.parents = unqualified.parents.copy()
            type_.implicitly_casts_to.extend(type_.with_ancestors()[1:])
        self.conversions.populate(self.registry.types.values())

    def _actual_arguments(self, node: Node) -> list[CallArgument]:
        """Собрать цепочку аргументов обычного или неявного вызова."""
        arguments = [
            CallArgument(arg["id"], self._expression_type(arg), False, value_category=self._value_category(arg))
            for arg in _arguments(node)
        ]
        for previous, following in pairwise(arguments):
            previous.next_argument = following
        return arguments

    def _check_cpp_bases(self, owner: Type) -> None:
        """Проверить единственность экземпляров родительских классов и конечных переопределений."""
        ancestors = owner.with_ancestors()
        virtual: dict[Type, bool] = {}
        for derived in ancestors:
            declaration = self.type_declarations.get(derived)
            if not declaration:
                continue
            specs = declaration.get("parents")
            if not isinstance(specs, list) or len(specs) != len(derived.parents):
                self.registry.rejection_reasons.append(f"не удалось определить предков {derived.name}")
                return
            for base, spec in zip(derived.parents, specs, strict=True):
                is_virtual = isinstance(spec, dict) and bool(spec.get("is_virtual"))
                if base in virtual and not (virtual[base] and is_virtual):
                    self.registry.rejection_reasons.append(
                        f"объект типа {owner.name} содержит несколько экземпляров родительского класса {base.name}"
                    )
                    return
                virtual[base] = is_virtual

        methods = [m for m in self.by_prototype.values() if m.owner in ancestors]
        overridden = {base for method in methods for base in method.overrides}
        final_bases: set[CallSignature] = set()
        for method in methods:
            if method in overridden:
                continue
            if not final_bases.isdisjoint(method.overrides):
                self.registry.rejection_reasons.append(
                    f"у типа {owner.name} нет единственного конечного переопределения {method.name}"
                )
                return
            final_bases.update(method.overrides)

    def _python_mro_pairs(self) -> set[tuple[Type, Type]]:
        """Собрать общий для фрагмента порядок пар классов из MRO всех потомков."""
        if not any(len(t.parents) > 1 for t in self.type_declarations):
            return set()
        # C3 вычисляет сам Python на пустых классах, без выполнения кода фрагмента.
        classes: dict[Type, type] = {}
        hierarchy = {t: t.parents for t in self.registry.types.values() if t.parents}
        try:
            for t in TopologicalSorter(hierarchy).static_order():
                bases = tuple(classes[parent] for parent in hierarchy.get(t, []))
                classes[t] = object if t.domain_id == "type_object" else type(t.name, bases, {})
        except (CycleError, TypeError):
            self.registry.rejection_reasons.append("невозможно построить MRO для иерархии классов Python")
            return set()
        owners = {cls: t for t, cls in classes.items()}
        order: set[tuple[Type, Type]] = set()
        for owner, cls in classes.items():
            if len(owner.parents) < 2:
                continue
            ancestors = (owners[base] for base in cls.__mro__[1:-1])
            for first, later in combinations(ancestors, 2):
                if (later, first) in order:
                    self.registry.rejection_reasons.append(
                        f"противоположный порядок классов {first.name} и {later.name} в MRO разных классов"
                    )
                    return set()
                order.add((first, later))
        return order

    def _normalize_cpp_arguments(self) -> None:
        """Отделить передачу по ссылке и верхний const от типа для сравнения."""
        types = self.registry.types
        for signature in self.registry.call_signatures.values():
            for argument in signature.arguments:
                value = argument.type
                if value is not None and value.ast_type == "reference_type":
                    argument.passed_by_explicit_reference = signature.call is None
                    value = value.target_type
                if value is not None and value.is_const:
                    argument.is_const = True
                    name = (
                        value.name.removesuffix(" const")
                        if value.kind is TypeKind.POINTER
                        else value.name.removeprefix("const ")
                    )
                    if name not in types:
                        # У типа без const может не быть собственного узла в AST.
                        types[name] = replace(
                            value,
                            ast_id=argument.ast_id,
                            name=name,
                            is_const=False,
                            domain_id=value.builtin_id,
                            implicitly_casts_to=[],
                        )
                    value = types[name]
                argument.type = value

    def _type(self, node: Node | None) -> Type | None:
        """Объединить употребления типов и привязать встроенные к языковому тегу."""
        if node is None:
            return None
        existing = self.registry.types_by_ast_id.get(node["id"])
        if existing is not None:
            return existing
        kind = TypeKind.VALUE if self.code.language == "c++" else TypeKind.REFERENCE
        standard = self._standard_type(node)
        domain_id: str | None = None
        primitive = False
        target: Type | None = None
        if node["type"] in {"pointer_type", "reference_type"}:
            target = self._type(_node(node.get("target_type")))
            if target is None:
                return None
            kind = (
                TypeKind.POINTER
                if node["type"] == "pointer_type"
                else TypeKind.REFERENCE
            )
            name = target.name + ("*" if kind is TypeKind.POINTER else "&")
            if node.get("is_const"):
                name += " const"
        elif standard is not None:
            name, domain_id = standard
            builtin = self.conversions.builtin_types[domain_id]
            primitive, kind = builtin.is_primitive, builtin.kind
            if node.get("is_const"):
                name = "const " + name
                domain_id = None
        elif node["type"] not in _NAMED_TYPES or not _name(node.get("name")):
            return None
        else:
            name = ast_type_name(node)
        type_ = self.registry.types.get(name)
        if type_ is None:
            type_ = Type(
                node["id"],
                node["type"],
                name,
                kind,
                is_primitive=primitive,
                domain_id=domain_id,
                builtin_id=standard[1] if standard is not None else None,
                is_const=bool(node.get("is_const")),
                target_type=target,
            )
            if standard is not None or node["type"] in {
                "pointer_type",
                "reference_type",
            }:
                type_.is_abstract = False
            self.registry.types[name] = type_
        self.registry.types_by_ast_id[node["id"]] = type_
        return type_

    def _methods(self, type_: Type) -> dict[_MethodKey, bool]:
        """Абстрактность методов класса с учётом унаследованных и переопределённых."""
        if type_.name in self.methods:
            return self.methods[type_.name]
        methods: dict[_MethodKey, bool] = {}
        self.methods[type_.name] = methods
        for parent in type_.parents:
            for key, abstract in self._methods(parent).items():
                if self.code.language == "java":
                    methods[key] = abstract and methods.get(key, True)
                else:
                    methods[key] = abstract or methods.get(key, False)
        declaration = self.type_declarations.get(type_)
        if declaration is None:
            return methods
        for procedure in self.procedures:
            if procedure.get("parent_decl_id") != declaration["id"] or procedure[
                "type"
            ] not in {"method_declaration", "object_destructor_declaration"}:
                continue
            methods[_method_key(procedure)] = "abstract" in _modifiers(procedure)
        return methods

    def _signature(self, declaration: Node) -> None:
        """Собрать параметры и ссылки сигнатуры на владельца, результат и тело."""
        definition = self.definitions.get(declaration["id"])
        procedure_body = (
            self.registry.get_construct_for(definition["id"])
            if definition is not None
            else None
        )
        abstract = declaration["type"] == "method_declaration" and "abstract" in _modifiers(declaration)
        if procedure_body is None and not abstract:
            return
        owner_node: Node | None = self.code.procedure_owner_type(declaration)
        owner = self._type(owner_node)
        prototype = declaration if declaration["type"] == "method_declaration" else next(
            (
                node
                for node in self.procedures
                if node["type"] == "method_declaration"
                and self.code.procedure_key(node)
                == self.code.procedure_key(declaration)
            ),
            declaration,
        )
        prototype_arguments = _arguments(prototype)
        arguments: list[CallArgument] = []
        for index, argument in enumerate(_arguments(declaration)):
            # В Python аннотация параметра не ограничивает допустимые аргументы.
            parameter_type = (
                None
                if self.code.language == "python"
                else self._type(_node(argument.get("target_type")))
            )
            arguments.append(
                CallArgument(
                    argument["id"],
                    parameter_type,
                    argument.get("initial") is not None
                    or (
                        index < len(prototype_arguments)
                        and prototype_arguments[index].get("initial") is not None
                    ),
                )
            )
        for previous, following in pairwise(arguments):
            previous.next_argument = following
        modifiers = _modifiers(declaration) | _modifiers(prototype)
        if owner is None or "static" in modifiers:
            dispatch = MethodDispatchKind.STATIC
        # MT вычисляет виртуальность по правилам языка: virtual/override/final или
        # виртуальный предок в C++ (в том числе у деструктора), все методы, кроме
        # закрытых, в Java и Python. Вынесенное определение C++ признак берёт у
        # прототипа в классе.
        elif declaration["type"] != "object_constructor_declaration" and (
            declaration.get("is_virtual") or prototype.get("is_virtual")
        ):
            dispatch = MethodDispatchKind.VIRTUAL
        else:
            dispatch = MethodDispatchKind.NON_VIRTUAL
        name = self.code.procedure_name(declaration) or ""
        if declaration["type"] == "object_destructor_declaration":
            name = "~" + name
        signature = CallSignature(
            ast_id=declaration["id"],
            name=name,
            dispatch=dispatch,
            arguments=arguments,
            owner=owner,
            return_type=self._type(_node(declaration.get("return_type"))),
            procedure_body=procedure_body,
            is_abstract=abstract,
            is_const_method="const" in modifiers,
        )
        self.registry.call_signatures[signature.ast_id] = signature
        self.by_prototype[prototype["id"]] = signature
        if self.code.language == "c++" and definition and owner_node:
            if signature.is_const_method:
                # Отдельный ID для const B, чтобы не подменить B в кеше типов.
                owner_node = {**owner_node, "id": declaration["id"], "is_const": True}
            self.this_targets[definition["id"]] = owner_node

    def _exception_type(self, node: Node | None) -> Type | None:
        """MT может представить встроенное исключение Python как вызов без объявления."""
        inferred = self._expression_type(node)
        if inferred is not None or node is None or self.code.language != "python":
            return inferred
        if node["type"] == "function_call" and "resolved_declaration_id" not in node:
            node = _node(node.get("function"))
        if node is None or node["type"] != "identifier":
            return None
        name = _name(node)
        builtin = vars(builtins).get(name)
        if isinstance(builtin, type) and issubclass(builtin, BaseException):
            return self._type({"type": "class_type", "id": node["id"], "name": name})
        return None

    def _expression_type(self, node: Node | None) -> Type | None:
        """Найти тип аргумента по AST и объявлениям, не подменяя его типом параметра."""
        if node is None:
            return None
        for field in ("target_type", "real_type"):
            if (type_ := self._type(_node(node.get(field)))) is not None:
                return type_
        match node["type"]:
            case "self_reference" if self.code.language == "c++":
                path = self.code.ast.get_path(node["id"])
                method = path and path.find_first_parent(lambda p: p.id in self.this_targets)
                if method is None:
                    return None
                type_node: Node = {
                    "id": node["id"],
                    "type": "pointer_type",
                    "target_type": self.this_targets[method.id],
                }
            case "identifier" | "self_reference":
                return self._type(self.code.expression_type_node(node["id"]))
            case "parenthesized_expression":
                return self._expression_type(_node(node.get("expression")))
            case "function_call" | "method_call" | "pointer_method_call":
                declaration_id = node.get("resolved_declaration_id")
                declaration = (
                    self.code.get_node_by_id(declaration_id)
                    if isinstance(declaration_id, int)
                    else None
                )
                return (
                    self._type(_node(declaration.get("return_type")))
                    if declaration
                    else None
                )
            case "int_literal":
                type_node = {
                    "id": node["id"],
                    "type": "int_type",
                    "size": 64 if node.get("is_long") else 32,
                    "unsigned": bool(node.get("is_unsigned")),
                }
            case "float_literal":
                type_node = {
                    "id": node["id"],
                    "type": "float_type",
                    "size": 64 if node.get("is_double", True) else 32,
                }
            case "bool_literal":
                type_node = {"id": node["id"], "type": "boolean_type"}
            case "string_literal" if self.code.language in {"java", "python"}:
                type_node = {"id": node["id"], "type": "string_type"}
            case _:
                return None
        return self._type(type_node)

    def _value_category(self, node: Node) -> ValueCategory:
        """Определить категорию простого аргумента C++, оставляя прочие случаи unknown."""
        if self.code.language != "c++":
            return ValueCategory.UNKNOWN
        match node["type"]:
            case "identifier":
                if self._expression_type(node) is not None:
                    return ValueCategory.LVALUE
            case "string_literal":
                return ValueCategory.LVALUE
            case "self_reference" | "int_literal" | "float_literal" | "bool_literal" | "char_literal":
                return ValueCategory.RVALUE
            case "parenthesized_expression":
                if (inner := _node(node.get("expression"))) is not None:
                    return self._value_category(inner)
            case "function_call" | "method_call" | "pointer_method_call":
                return_type = self._expression_type(node)
                # Текущий AST не различает T& и T&&: категорию ссылочного результата не угадываем.
                if return_type is not None and return_type.ast_type != "reference_type":
                    return ValueCategory.RVALUE
        return ValueCategory.UNKNOWN
