"""Локализованные имена объектов промежуточного LOQI-представления.

Декоратор добавляет объектам метаданные ``<LANG>.localizedName``, ``RU.localizedNameCases`` и ``pronoun``.
Какие объекты получают имя и откуда берутся его части, определяет реестр
резолверов ``тип LOQI-объекта → функция``. Чтобы поддержать новый класс,
достаточно написать резолвер и добавить его в ``DEFAULT_NAME_RESOLVERS``.

Резолвер возвращает либо части имени, переводимые через бандл, либо готовую
строку, одинаковую во всех языках: так ``SemanticValue`` получает имя из своей
подсказки ``hint``; логическое значение без своей подсказки переводится.

Исходные значения берутся из сырых метаданных ``ConstructSpec``/``ActionSpec``
(``locale_trace_name``, ``locale_pronoun``, ``keyword``, ``identifier``), номер
строки и имя идентификатора — из кода. Атомарные inline-конструкты (``break``,
``continue``, ...) в представление не попадают, поэтому их метаданные ищутся по
объявлениям правил. Если правила метаданных не задают (например, у простых
операторов), они берутся по типу AST-узла из ``resources/ast_node_names.json``,
а для типа вне этого реестра используется короткий код узла или «действие».
Там же для каждого типа узла задан путь к его идентификатору. Тип имени и путь
берутся только для самого узла, без перехода к вложенному выражению.

Вызовы и присваивания дополняются кодом узла вместо идентификатора. Пробельные
последовательности сворачиваются в один пробел; лимит — ``MAX_CODE_NAME_LENGTH``
символов. Если код длиннее или недоступен, остаётся идентификатор, а без него —
«действие». Определения функций и имена ролей сохраняют прежний формат.
Конструкция, узел которой занят составным действием (``kind: compound``) с
собственными метаданными, называется по этому действию: блок кода в теле функции —
«тело функции». Её ``BEGIN``/``END`` называются так же.
Возвраты дополняются именем ближайшего окружающего определения функции или метода;
номер строки берётся у самого оператора возврата.

``ActionSpec`` с собственными метаданными получает то же имя, что и его
конкретные действия, но без номера строки и идентификатора: спецификация не
связана с кодом.

Действия с ролью ``BEGIN``/``END`` (и их ``ActionSpec``) называются через имя
конструкции: к нему добавляется ``begin``/``end`` из бандла, а в русском имя
конструкции ставится в родительный падеж — «начало цикла <code>while</code> на
строке 5». ``ActionSpec`` границы без собственных метаданных берёт их у своей
``ConstructSpec``.

Вместо ``locale_trace_name`` метаданные могут задать ``raw_explanation`` — готовое
имя-шаблон, например ``${translate("begin")}[case='р'] ... ${ast_code}``. Оно
заменяет всё собранное выше (название, ``keyword``, идентификатор, номер строки и
``begin``/``end``); приставки ``TraceAct`` сохраняются. Для каждого языка
раскрываются вызовы ``${translate("key")}`` (строка бандла, ``[case=...]``
склоняет её в русском), ``${ast_code}`` — исходный текст узла одной строкой
с экранированием HTML, ``${ast_line}`` и ``${ast_line_end}`` — номера первой
и последней строк узла. ``${ast_location}`` даёт локализованную подпись:
«на строке 1» или «на строках 1-5»; обычные имена используют тот же формат.
Без кода или номера строки соответствующая подстановка даёт пустую строку.
Остальной текст, в том числе прочие ``${X}`` и экранирование ``\\$``, переносится
без изменений. Эти подстановки есть только здесь: в шаблонах
объяснений TPG их нет.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from html import escape
from typing import Any, cast

from src.ast_managers import CodeManager
from src.helpers.grammar_case import GrammaticalCase, decline, localized_name_cases
from src.helpers.templating import interpolate, modifiers_for_language
from src.localization import RESOURCES_DIR, MessageBundle
from src.model.rules import (
    ConstructDeclaration,
    Metadata,
    locate_construct_declaration_by_ast_node,
)
from src.serialization.adapters.rules import OPTIONAL_BOOL_VALUES
from src.serialization.loqi import (
    LoqiDecorator,
    LoqiEnumLiteral,
    LoqiMetadataEntry,
    LoqiObject,
    LoqiRenderIndex,
    LoqiRenderResult,
)
from src.types import CALL_NODE_TYPES, Node

TRACED_PREFIX_KEY = "traced_prefix"
TRACED_SUFFIX_KEY = "traced_suffix"
MAX_CODE_NAME_LENGTH = 48
_CODE_NAME_KEYS = {*CALL_NODE_TYPES, "assignment", "statement"}

# Роль граничного действия → ключ бандла, которым дополняется имя конструкции.
BOUNDARY_KEYS: Mapping[str, str] = {"BEGIN": "begin", "END": "end"}
# Местоимение согласуется с добавленным словом: «начало» — ср. род, «конец» — м. род.
_BOUNDARY_PRONOUNS: Mapping[str, str] = {"begin": "it", "end": "he"}


@dataclass(frozen=True, slots=True)
class NameMetadata:
    """Задано ``trace_name`` или ``raw_explanation``; второе важнее."""

    trace_name: str | None
    pronoun: str | None = None
    keyword: str | None = None
    identifier: bool = False
    raw_explanation: str | None = None

    @classmethod
    def from_spec(cls, spec: LoqiObject | None) -> NameMetadata | None:
        """Из сырых метаданных Spec-объекта представления."""
        if spec is None:
            return None
        value = LoqiRenderIndex.metadata_value
        trace_name = _non_empty_str(value(spec, "locale_trace_name"))
        raw_explanation = _non_empty_str(value(spec, "raw_explanation"))
        if trace_name is None and raw_explanation is None:
            return None
        pronoun = value(spec, "locale_pronoun")
        keyword = value(spec, "keyword")
        return cls(
            trace_name=trace_name,
            pronoun=pronoun if isinstance(pronoun, str) else None,
            keyword=keyword if isinstance(keyword, str) else None,
            identifier=value(spec, "identifier") is True,
            raw_explanation=raw_explanation,
        )

    @classmethod
    def from_metadata(cls, metadata: Metadata | None) -> NameMetadata | None:
        """Из метаданных объявления правила."""
        if metadata is None:
            return None
        raw_explanation = _non_empty_str(metadata.extra.get("raw_explanation"))
        if not metadata.locale_trace_name and raw_explanation is None:
            return None
        keyword = metadata.extra.get("keyword")
        return cls(
            trace_name=metadata.locale_trace_name or None,
            pronoun=metadata.locale_pronoun,
            keyword=keyword if isinstance(keyword, str) else None,
            identifier=metadata.extra.get("identifier") is True,
            raw_explanation=raw_explanation,
        )


# Имя объекта, у правила которого нет locale_trace_name, а тип узла не описан в реестре.
DEFAULT_NAME_METADATA = NameMetadata(trace_name="statement", pronoun="it")

AST_NODE_NAMES_FILE = RESOURCES_DIR / "ast_node_names.json"
# Шаг пути к идентификатору, проходящий по всем элементам списка: `lo, hi = ...` называется обоими именами.
EACH = "*"


@dataclass(frozen=True, slots=True)
class AstNodeNaming:
    """Как называть AST-узел своего типа: имя (если правила его не задают) и путь к идентификатору."""

    metadata: NameMetadata | None = None
    identifier_path: tuple[str, ...] = ()


@cache
def ast_node_namings() -> Mapping[str, AstNodeNaming]:
    """Реестр ``resources/ast_node_names.json``; ``metadata`` — в формате ``metadata`` правил."""
    entries = json.loads(AST_NODE_NAMES_FILE.read_text(encoding="utf-8"))
    registry: dict[str, AstNodeNaming] = {}
    for node_type, entry in entries.items():
        metadata = None
        if "metadata" in entry:
            metadata = NameMetadata.from_metadata(Metadata.from_dict(entry["metadata"]))
            if metadata is None:
                raise ValueError(f"{AST_NODE_NAMES_FILE.name}: no name for AST node type {node_type!r}")
        registry[node_type] = AstNodeNaming(metadata, tuple(entry.get("identifier_path", ())))
    return registry


@dataclass(frozen=True, slots=True)
class NameParts:
    """Всё, из чего собирается имя объекта; ключи приставок необязательны."""

    metadata: NameMetadata
    ast_id: int | None = None
    prefix_key: str | None = None
    suffix_key: str | None = None
    boundary_key: str | None = None

    @property
    def pronoun(self) -> str | None:
        # Имя из raw_explanation не дополняется begin/end, его местоимение не меняется.
        if self.boundary_key is not None and self.metadata.raw_explanation is None:
            return _BOUNDARY_PRONOUNS[self.boundary_key]
        return self.metadata.pronoun


class NamingContext:
    """Представление, код и правила, доступные резолверам."""

    def __init__(
        self,
        result: LoqiRenderResult,
        code: CodeManager | None = None,
        rules: Sequence[ConstructDeclaration] = (),
    ) -> None:
        self.index = LoqiRenderIndex(result)
        self.code = code
        self.rules = list(rules)
        self._constructs_by_ast_id = {
            ast_id: construct
            for construct in result.objects
            if construct.type_name in {"ConcreteConstruct", "CallableUnitConstruct"}
            if (ast_id := ast_id_of(construct)) is not None
        }
        # Конструкция на месте составного действия с собственным именем называется по нему:
        # блок кода в теле функции — «тело функции». Inline-действия не учитываются:
        # условие и вызов функции в нём делят один узел, но вызов остаётся вызовом.
        self._compound_role_metadata: dict[int, NameMetadata] = {}
        for action in self.index.objects_of_type("ConcreteAction"):
            spec = self.index.target(action, "derivedFrom")
            ast_id = ast_id_of(action)
            if (
                spec is not None
                and LoqiRenderIndex.property_value(spec, "compound") is True
                and LoqiRenderIndex.property_value(spec, "inline") is not True
                and ast_id in self._constructs_by_ast_id
                and (metadata := NameMetadata.from_spec(spec)) is not None
            ):
                self._compound_role_metadata[ast_id] = metadata
        # Поиск строки проходит по всем токенам, а одно действие встречается
        # в трассе многократно.
        self.line_range = cache(self._line_range)

    def construct_for(self, ast_id: int | None) -> LoqiObject | None:
        return self._constructs_by_ast_id.get(ast_id) if ast_id is not None else None

    def construct_metadata(self, construct: LoqiObject) -> NameMetadata | None:
        """Имя конструкции: по составному действию на её месте, иначе по её Spec."""
        ast_id = ast_id_of(construct)
        role_metadata = self._compound_role_metadata.get(ast_id) if ast_id is not None else None
        return role_metadata or NameMetadata.from_spec(self.index.target(construct, "derivedFrom"))

    def node(self, ast_id: int | None) -> Node | None:
        if self.code is None or ast_id is None:
            return None
        return self.code.get_node_by_id(ast_id)

    def node_code(self, ast_id: int | None) -> str:
        """Исходный текст узла одной строкой; пустая строка, если кода нет."""
        if self.code is None or ast_id is None:
            return ""
        code = self.code.code_piece(ast_id)
        return " ".join(code.split()) if code else ""

    def short_code(self, ast_id: int | None) -> str | None:
        compact = self.node_code(ast_id)
        return compact if compact and len(compact) <= MAX_CODE_NAME_LENGTH else None

    def identifier(self, ast_id: int | None) -> str | None:
        node = self.node(ast_id)
        if node is None or self.code is None:
            return None
        names = [name for name_node in _identifier_nodes(node) if (name := self._name(name_node))]
        return ", ".join(names) or None

    def _name(self, name_node: Node) -> str | None:
        name = name_node.get("name") or name_node.get("repr_name")
        if isinstance(name, str) and name:
            return name
        name_id = name_node.get("id")
        return self.code.code_piece(name_id) if self.code is not None and isinstance(name_id, int) else None

    def node_type_metadata(self, ast_id: int | None) -> NameMetadata | None:
        node = self.node(ast_id)
        if node is not None and node["type"] == "lifetime_calls":
            phase = node["label"]
            return NameMetadata(f"lifetime_{phase}", "she" if phase == "initialize" else "it")
        naming = ast_node_namings().get(str(node.get("type"))) if node is not None else None
        return naming.metadata if naming is not None else None

    def inline_rule(self, ast_id: int | None) -> ConstructDeclaration | None:
        node = self.node(ast_id)
        code = self.code
        if node is None or code is None or not self.rules:
            return None
        rule = locate_construct_declaration_by_ast_node(
            node,
            self.rules,
            type_matcher=lambda query, node_type: isinstance(node_id := query.get("id"), int)
            and code.ast.instanceof(node_id, node_type),
            call_matcher=code.calls_program_procedure,
            parent_type_lookup=code.ast.parent_type_of,
        )
        return rule if rule is not None and rule.is_atomic_inline else None

    def _line_range(self, ast_id: int | None) -> tuple[int, int] | None:
        """Номера первой и последней строк узла, если его позиция известна."""
        if self.code is None or ast_id is None:
            return None
        return self.code.line_number_range(ast_id)


# Строка — готовое имя без перевода, одинаковое во всех языках.
type NameResolver = Callable[[LoqiObject, NamingContext], NameParts | str | None]


def resolve_construct(obj: LoqiObject, ctx: NamingContext) -> NameParts | None:
    ast_id = ast_id_of(obj)
    metadata = ctx.construct_metadata(obj) or ctx.node_type_metadata(ast_id)
    return NameParts(metadata or DEFAULT_NAME_METADATA, ast_id)


def resolve_action(obj: LoqiObject, ctx: NamingContext) -> NameParts | None:
    """
    Метаданные берутся целиком из одного источника, чтобы местоимение было
    согласовано с названием: собственный Spec → Spec конструкта с тем же
    ``ast_id`` → объявление атомарного inline-конструкта узла → реестр типов
    AST-узлов → ``DEFAULT_NAME_METADATA``.
    """
    ast_id = ast_id_of(obj)
    spec = ctx.index.target(obj, "derivedFrom")
    metadata = NameMetadata.from_spec(spec)
    if metadata is None and (construct := ctx.construct_for(ast_id)) is not None:
        metadata = ctx.construct_metadata(construct)
    if metadata is None and (inline_rule := ctx.inline_rule(ast_id)) is not None:
        metadata = NameMetadata.from_metadata(inline_rule.metadata)
    if metadata is None:
        metadata = ctx.node_type_metadata(ast_id)
    return NameParts(metadata or DEFAULT_NAME_METADATA, ast_id, boundary_key=boundary_key_of(spec))


def resolve_action_spec(obj: LoqiObject, ctx: NamingContext) -> NameParts | None:
    metadata = NameMetadata.from_spec(obj)
    boundary_key = boundary_key_of(obj)
    if metadata is None and boundary_key is not None:
        metadata = NameMetadata.from_spec(ctx.index.target(obj, "belongsTo"))
    return NameParts(metadata, boundary_key=boundary_key) if metadata is not None else None


def resolve_trace_act(obj: LoqiObject, ctx: NamingContext) -> NameParts | None:
    action = ctx.index.target(obj, "hasAction")
    parts = resolve_action(action, ctx) if action is not None else None
    if parts is None:
        return None
    return replace(parts, prefix_key=TRACED_PREFIX_KEY, suffix_key=TRACED_SUFFIX_KEY)


def resolve_semantic_value(obj: LoqiObject, ctx: NamingContext) -> NameParts | str | None:
    """Имя значения — его подсказка ``hint`` без перевода.

    Если подсказка показывает само логическое значение (``True``/``False``, как у
    значений без разметки), имя переводится ключом ``true``/``false``.
    """
    hint = LoqiRenderIndex.metadata_value(obj, "hint")
    if not isinstance(hint, str) or not hint:
        return None
    bool_value = LoqiRenderIndex.property_value(obj, "bool_value")
    for value in (True, False):
        if hint == str(value) and bool_value == LoqiEnumLiteral("OptionalBool", OPTIONAL_BOOL_VALUES[value]):
            return NameParts(NameMetadata(trace_name=str(value).lower()))
    return hint


DEFAULT_NAME_RESOLVERS: Mapping[str, NameResolver] = {
    "ConcreteConstruct": resolve_construct,
    "CallableUnitConstruct": resolve_construct,
    "ConcreteAction": resolve_action,
    "ActionSpec": resolve_action_spec,
    "TraceAct": resolve_trace_act,
    "SemanticValue": resolve_semantic_value,
}


def localized_names_decorator(
    bundle: MessageBundle,
    code: CodeManager | None = None,
    rules: Sequence[ConstructDeclaration] = (),
    *,
    resolvers: Mapping[str, NameResolver] = DEFAULT_NAME_RESOLVERS,
    languages: tuple[str, ...] | None = None,
) -> LoqiDecorator:
    target_languages = languages if languages is not None else bundle.languages

    def decorate(result: LoqiRenderResult) -> None:
        ctx = NamingContext(result, code, rules)
        for obj in result.objects:
            resolver = resolvers.get(obj.type_name)
            name = resolver(obj, ctx) if resolver is not None else None
            if isinstance(name, str):
                for lang in target_languages:
                    obj.metadata.extend(_name_entries(lang, name))
            elif name is not None:
                obj.metadata.extend(localized_name_entries(name, bundle, target_languages, ctx))

    return decorate


def localized_name_entries(
    parts: NameParts,
    bundle: MessageBundle,
    languages: tuple[str, ...],
    ctx: NamingContext,
) -> list[LoqiMetadataEntry]:
    line, line_end = ctx.line_range(parts.ast_id) or (None, None)
    metadata = parts.metadata
    identifier: str | None = None
    if (
        metadata.raw_explanation is None
        and metadata.trace_name in {"return", "function_body", "method_body", "constructor_body", "destructor_body"}
        and ctx.code is not None
        and parts.ast_id is not None
    ):
        path = ctx.code.ast.get_path(parts.ast_id)
        # Сам узел тоже: у конструкта определения функции узел — само определение.
        definition = (
            path.find_first(lambda node: node.instanceof("function_definition"))
            if path is not None
            else None
        )
        identifier = ctx.identifier(definition.id) if definition is not None else None
    elif (
        metadata.raw_explanation is None
        and parts.ast_id is not None
        and metadata.trace_name in _CODE_NAME_KEYS
    ):
        identifier = ctx.short_code(parts.ast_id) or ctx.identifier(parts.ast_id)
        if identifier is None:
            parts = replace(parts, metadata=DEFAULT_NAME_METADATA)
        elif metadata.trace_name == "statement":
            parts = replace(parts, metadata=replace(metadata, trace_name=None))
    elif metadata.identifier:
        identifier = ctx.identifier(parts.ast_id)
    ast_code = ctx.node_code(parts.ast_id) if metadata.raw_explanation is not None else ""
    entries: list[LoqiMetadataEntry] = []
    for lang in languages:
        name = format_localized_name(
            parts, bundle, lang, line=line, line_end=line_end, identifier=identifier, ast_code=ast_code
        )
        entries.extend(_name_entries(lang, name))
    if parts.pronoun is not None:
        entries.append(LoqiMetadataEntry(name="pronoun", value=parts.pronoun))
    return entries


def _name_entries(lang: str, name: str) -> list[LoqiMetadataEntry]:
    """Метаданные готового имени и его русских падежных форм."""
    entries = [LoqiMetadataEntry(name=localized_name_key(lang), value=name)]
    if lang.upper() == "RU" and (cases := localized_name_cases(name)) is not None:
        entries.append(LoqiMetadataEntry(name="RU.localizedNameCases", value=cases))
    return entries


def format_localized_name(
    parts: NameParts,
    bundle: MessageBundle,
    lang: str,
    *,
    line: int | None = None,
    line_end: int | None = None,
    identifier: str | None = None,
    ast_code: str = "",
) -> str:
    metadata = parts.metadata
    if metadata.raw_explanation is not None:
        name = expand_raw_explanation(
            metadata.raw_explanation, bundle, lang, ast_code=ast_code,
            ast_line=line, ast_line_end=line_end,
        )
    else:
        words = [bundle.translate(metadata.trace_name, lang)] if metadata.trace_name else []
        if metadata.keyword:
            words.append(f"<code>{escape(bundle.translate(metadata.keyword, lang))}</code>")
        if identifier:
            words.append(f'<code class="id">{escape(identifier)}</code>')
        if line is not None:
            words.append(format_ast_location(bundle, lang, line, line_end))
        name = " ".join(words)
        if parts.boundary_key is not None:
            if lang == "ru":
                name = decline(name, GrammaticalCase.GENITIVE)
            name = f"{bundle.translate(parts.boundary_key, lang)} {name}"
    # Приставки есть не во всех языках: без фолбэка на язык по умолчанию.
    affixed = [_optional(bundle, parts.prefix_key, lang), name, _optional(bundle, parts.suffix_key, lang)]
    return " ".join(word for word in affixed if word)


def format_ast_location(
    bundle: MessageBundle, lang: str, line: int | None, line_end: int | None,
) -> str:
    """Локализованная подпись строки или диапазона строк узла."""
    if line is None:
        return ""
    if line_end is not None and line_end != line:
        return f"{bundle.translate('on_lines', lang)} {line}-{line_end}"
    return f"{bundle.translate('on_line', lang)} {line}"


def expand_raw_explanation(
    template: str, bundle: MessageBundle, lang: str, *, ast_code: str = "",
    ast_line: int | None = None, ast_line_end: int | None = None,
) -> str:
    """Раскрывает перевод, код узла и номера его строк для ``lang``.

    ``ast_code`` — исходный текст узла. В имя он попадает с экранированием HTML.
    """
    safe_code = escape(ast_code)

    def translate(key: object) -> str:
        return bundle.translate(str(key), lang)

    return interpolate(
        template,
        {
            "ast_code": safe_code,
            "ast_line": str(ast_line) if ast_line is not None else "",
            "ast_line_end": str(ast_line_end) if ast_line_end is not None else "",
            "ast_location": format_ast_location(bundle, lang, ast_line, ast_line_end),
        },
        modifiers_for_language(lang),
        {"translate": translate},
        unescape=False,
    )


def localized_name_key(lang: str) -> str:
    return f"{lang.upper()}.localizedName"


def boundary_key_of(spec: LoqiObject | None) -> str | None:
    """Ключ ``begin``/``end`` для ``ActionSpec`` с ролью ``BEGIN``/``END``."""
    role = LoqiRenderIndex.property_value(spec, "role") if spec is not None else None
    return BOUNDARY_KEYS.get(role) if isinstance(role, str) else None


def ast_id_of(obj: LoqiObject) -> int | None:
    value = LoqiRenderIndex.property_value(obj, "ast_id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional(bundle: MessageBundle, key: str | None, lang: str) -> str | None:
    return bundle.get(key, lang) if key is not None else None


def _identifier_nodes(node: Node) -> list[Node]:
    naming = ast_node_namings().get(str(node.get("type")))
    if naming is None or not naming.identifier_path:
        return []
    current: list[Any] = [node]
    for key in naming.identifier_path:
        if key == EACH:
            current = [item for value in current if isinstance(value, list) for item in value]
        else:
            current = [value.get(key) for value in current if isinstance(value, dict)]
    return [cast(Node, value) for value in current if isinstance(value, dict)]


__all__ = [
    "DEFAULT_NAME_METADATA",
    "DEFAULT_NAME_RESOLVERS",
    "NameMetadata",
    "NameParts",
    "NameResolver",
    "NamingContext",
    "expand_raw_explanation",
    "format_localized_name",
    "localized_names_decorator",
    "resolve_action",
    "resolve_action_spec",
    "resolve_construct",
    "resolve_semantic_value",
    "resolve_trace_act",
]
