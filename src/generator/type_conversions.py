"""Правила преобразования значений; языковые LOQI-теги остаются неизменными."""

from collections.abc import Iterable

from src.model.situation import Type, TypeKind
from src.types import SupportedProgrammingLanguage

STANDARD_TYPES = {
    "java": {
        "boolean": "bool",
        "byte": "byte",
        "short": "short",
        "int": "int",
        "long": "long",
        "char": "char",
        "float": "float",
        "double": "double",
        "void": "void",
        "String": "string",
        "java.lang.String": "string",
        "Object": "object",
        "java.lang.Object": "object",
        # Обёртки примитивов (в AST MT - тип примитива с is_boxed)
        "Boolean": "boxed_bool",
        "Byte": "boxed_byte",
        "Short": "boxed_short",
        "Character": "boxed_char",
        "Integer": "boxed_int",
        "Long": "boxed_long",
        "Float": "boxed_float",
        "Double": "boxed_double",
    },
    "python": {
        "bool": "bool",
        "int": "int",
        "float": "float",
        "complex": "complex",
        "str": "string",
        "object": "object",
        "None": "none",
        "NoneType": "none",
    },
    "c++": {
        "bool": "bool",
        "char": "char",
        "signed char": "signed_char",
        "unsigned char": "unsigned_char",
        "wchar_t": "wchar",
        "char8_t": "char8",
        "char16_t": "char16",
        "char32_t": "char32",
        "short": "short",
        "unsigned short": "unsigned_short",
        "int": "int",
        "unsigned int": "unsigned_int",
        "long": "long",
        "unsigned long": "unsigned_long",
        "long long": "long_long",
        "unsigned long long": "unsigned_long_long",
        "float": "float",
        "double": "double",
        "long double": "long_double",
        "void": "void",
        "std::string": "string",
    },
}

_CPP_ARITHMETIC = frozenset(
    "type_" + suffix
    for suffix in STANDARD_TYPES["c++"].values()
    if suffix not in {"void", "string"}
)
_BUILTIN_CASTS: dict[SupportedProgrammingLanguage, dict[str, frozenset[str]]] = {
    "c++": {source: _CPP_ARITHMETIC - {source} for source in _CPP_ARITHMETIC},
    "java": {
        "type_bool": frozenset({"type_object"}),
        "type_byte": frozenset(
            {"type_short", "type_int", "type_long", "type_float", "type_double", "type_object"}
        ),
        "type_short": frozenset(
            {"type_int", "type_long", "type_float", "type_double", "type_object"}
        ),
        "type_char": frozenset(
            {"type_int", "type_long", "type_float", "type_double", "type_object"}
        ),
        "type_int": frozenset({"type_long", "type_float", "type_double", "type_object"}),
        "type_long": frozenset({"type_float", "type_double", "type_object"}),
        "type_float": frozenset({"type_double", "type_object"}),
        "type_double": frozenset({"type_object"}),
        "type_string": frozenset({"type_object"}),
        **{
            "type_" + suffix: frozenset({"type_object"})
            for suffix in STANDARD_TYPES["java"].values()
            if suffix.startswith("boxed_")
        },
    },
    # Числовые связи Python описывают смешанную арифметику, не конверсию аргументов.
    "python": {
        "type_bool": frozenset(
            {"type_int", "type_float", "type_complex", "type_object"}
        ),
        "type_int": frozenset({"type_float", "type_complex", "type_object"}),
        "type_float": frozenset({"type_complex", "type_object"}),
        "type_complex": frozenset({"type_object"}),
        "type_string": frozenset({"type_object"}),
        "type_none": frozenset({"type_object"}),
    },
}


class TypeConversionRegistry:
    """Встроенные типы и подтверждённые преобразования в поддерживаемом подмножестве."""

    def __init__(self, language: SupportedProgrammingLanguage) -> None:
        self.language: SupportedProgrammingLanguage = language
        self.builtin_types: dict[str, Type] = {}
        for name, suffix in STANDARD_TYPES[language].items():
            domain_id = "type_" + suffix
            if domain_id in self.builtin_types:
                continue
            if language == "python" and name == "None":
                name = "NoneType"
            primitive = (
                language != "python"
                and suffix not in {"string", "object"}
                and not (language == "java" and (suffix == "void" or suffix.startswith("boxed_")))
            )
            kind = (
                TypeKind.VALUE
                if language == "c++" or primitive or suffix == "void"
                else TypeKind.REFERENCE
            )
            # Эти объекты используются только как ссылки на тег и не объявляются в LOQI.
            self.builtin_types[domain_id] = Type(
                ast_id=-1,
                ast_type="builtin_type",
                name=name,
                kind=kind,
                is_abstract=False,
                is_primitive=primitive,
                domain_id=domain_id,
                builtin_id=domain_id,
            )

    def populate(self, types: Iterable[Type]) -> None:
        """Дополнить производные типы связями, не переобъявляя объекты языкового тега."""
        types = tuple(types)
        present_ids = {type_.domain_id for type_ in types}
        targets = (
            *types,
            *(t for key, t in self.builtin_types.items() if key not in present_ids),
        )
        for source in types:
            if source.domain_id is not None:
                continue
            for target in targets:
                if (
                    target is not source
                    and target not in source.implicitly_casts_to
                    and self.can_convert_value(source, target)
                ):
                    source.implicitly_casts_to.append(target)

    def can_convert_value(self, source: Type, target: Type) -> bool:
        """Подтвердить преобразование значения; привязка ссылок сюда не входит."""
        if self.language == "c++":
            if target.ast_type == "reference_type":
                return False
            if source.ast_type == "reference_type":
                if source.target_type is None:
                    return False
                source = source.target_type
            if source.kind is TypeKind.POINTER:
                if (target.builtin_id or target.domain_id) == "type_bool":
                    return True
                if target.kind is not TypeKind.POINTER:
                    return False
                source_item = source.target_type
                target_item = target.target_type
                if source_item is None or target_item is None:
                    return False
                if source_item.is_const and not target_item.is_const:
                    return False
                if (target_item.builtin_id or target_item.domain_id) == "type_void":
                    return True
                # Сравниваем только один уровень: B* → A* не даёт B** → A**.
                return any(
                    _same_type(base, target_item, ignore_const=True)
                    for base in source_item.with_ancestors()
                )
            if target.kind is TypeKind.POINTER:
                return False
        if _same_type(source, target, ignore_const=self.language == "c++"):
            return True
        source_id = source.builtin_id or source.domain_id
        target_id = target.builtin_id or target.domain_id
        if source_id is not None and target_id is not None:
            return target_id in _BUILTIN_CASTS[self.language].get(source_id, ())
        # Пользовательский класс Java и Python - наследник Object/object.
        if (
            source_id is None
            and target_id == "type_object"
            and self.language != "c++"
            and source.kind is TypeKind.REFERENCE
        ):
            return True
        return target in source.implicitly_casts_to


def _same_type(source: Type, target: Type, *, ignore_const: bool = False) -> bool:
    """Сравнить структуру типов, сохраняя const на вложенных уровнях."""
    if source.kind is not target.kind:
        return False
    if not ignore_const and source.is_const != target.is_const:
        return False
    if source.target_type is not None or target.target_type is not None:
        return (
            source.target_type is not None
            and target.target_type is not None
            and _same_type(source.target_type, target.target_type)
        )
    source_id = source.builtin_id or source.domain_id
    target_id = target.builtin_id or target.domain_id
    if source_id is not None or target_id is not None:
        return source_id == target_id
    return source.name.removeprefix("const ") == target.name.removeprefix("const ")
