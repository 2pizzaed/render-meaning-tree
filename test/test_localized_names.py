from __future__ import annotations

import re
from pathlib import Path
from textwrap import dedent

import pytest

from src.ast_managers import CodeManager
from src.generator.registry import SituationRegistry
from src.generator.serialization import registry_to_loqi
from src.generator.utilities import code_snippet_to_registry
from src.localization import MessageBundle, load_bundle, parse_properties
from src.model.rules import Metadata
from src.serialization.localized_names import (
    TRACED_PREFIX_KEY,
    TRACED_SUFFIX_KEY,
    NameMetadata,
    NameParts,
    NamingContext,
    ast_node_namings,
    format_localized_name,
    localized_name_entries,
    resolve_action,
    resolve_semantic_value,
)
from src.serialization.loqi import (
    LoqiAdapterContext,
    LoqiEnumLiteral,
    LoqiMetadataEntry,
    LoqiObject,
    LoqiObjectSpec,
    LoqiProperty,
    LoqiRenderResult,
    LoqiSerializer,
)
from src.types import Node
from test.helpers.trace import TraceBuilder, ast_node

# Код или идентификатор в имени так, как он записан в метаданных LOQI.
_ID = '<code class=\\"id\\">%s</code>'
_BEGIN_CASES = "начало|начала|началу|начало|началом|начале"
_BODY_CASES = "тело|тела|телу|тело|телом|теле"
_CALL_CASES = "вызов|вызова|вызову|вызов|вызовом|вызове"
_ACTION_CASES = "действие|действия|действию|действие|действием|действии"

BUNDLE = MessageBundle(
    {
        "en": {
            "loop": "loop",
            "on_line": "on line",
            "on_lines": "on lines",
            "function_call": "function call",
            "traced_prefix": "traced",
            "begin": "begin of",
        },
        "ru": {
            "loop": "цикл", "on_line": "на строке", "on_lines": "на строках",
            "traced_suffix": "в трассе", "begin": "начало",
        },
    }
)


def test_parse_properties_skips_comments_and_keeps_separators_in_value() -> None:
    assert parse_properties("# comment\n! other\n\nkey = a=b\nempty=\n") == {
        "key": "a=b",
        "empty": "",
    }


def test_message_bundle_translate_falls_back_to_default_language_then_key() -> None:
    assert BUNDLE.translate("loop", "ru") == "цикл"
    assert BUNDLE.translate("function_call", "ru") == "function call"
    assert BUNDLE.translate("missing", "ru") == "missing"
    assert BUNDLE.get("function_call", "ru") is None


def test_message_bundle_load_detects_languages_by_file_suffix(tmp_path: Path) -> None:
    (tmp_path / "names_en.properties").write_text("loop=loop\n", encoding="utf-8")
    (tmp_path / "names_ru.properties").write_text("loop=цикл\n", encoding="utf-8")
    (tmp_path / "other_en.properties").write_text("loop=other\n", encoding="utf-8")

    bundle = MessageBundle.load("names", directory=tmp_path)

    assert bundle.languages == ("en", "ru")
    assert bundle.translate("loop", "ru") == "цикл"


def test_definitions_bundles_share_keys_except_optional_affixes() -> None:
    bundle = load_bundle("definitions")
    optional = {TRACED_PREFIX_KEY, TRACED_SUFFIX_KEY}

    assert set(bundle.languages) == {"en", "ru"}
    assert _definition_keys(bundle, "en") - optional == _definition_keys(bundle, "ru") - optional


def test_format_localized_name_wraps_keyword_and_identifier() -> None:
    loop = NameParts(NameMetadata(trace_name="loop", keyword="while"))
    call = NameParts(NameMetadata("function_call"))

    assert format_localized_name(loop, BUNDLE, "ru", line=3) == "цикл <code>while</code> на строке 3"
    assert (
        format_localized_name(call, BUNDLE, "en", identifier="f<x>")
        == 'function call <code class="id">f&lt;x&gt;</code>'
    )


def test_format_localized_name_skips_affixes_missing_in_language() -> None:
    traced = NameParts(NameMetadata("loop"), prefix_key=TRACED_PREFIX_KEY, suffix_key=TRACED_SUFFIX_KEY)

    assert format_localized_name(traced, BUNDLE, "en", line=3) == "traced loop on line 3"
    assert format_localized_name(traced, BUNDLE, "ru", line=3) == "цикл на строке 3 в трассе"


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("end, ru, en", [
    (3, "на строке 3", "on line 3"),
    (5, "на строках 3-5", "on lines 3-5"),
    (None, "на строке 3", "on line 3"),
])
def test_localized_name_formats_line_range(raw: bool, end: int | None, ru: str, en: str) -> None:
    metadata = (
        NameMetadata(None, raw_explanation="${translate('loop')} ${ast_location}")
        if raw else NameMetadata("loop")
    )
    parts = NameParts(metadata)

    assert format_localized_name(parts, BUNDLE, "ru", line=3, line_end=end) == f"цикл {ru}"
    assert format_localized_name(parts, BUNDLE, "en", line=3, line_end=end) == f"loop {en}"


def test_format_localized_name_puts_boundary_before_name_declined_in_russian() -> None:
    begin = NameParts(
        NameMetadata("loop", keyword="while"),
        prefix_key=TRACED_PREFIX_KEY,
        suffix_key=TRACED_SUFFIX_KEY,
        boundary_key="begin",
    )

    assert format_localized_name(begin, BUNDLE, "en", line=3) == "traced begin of loop <code>while</code> on line 3"
    assert format_localized_name(begin, BUNDLE, "ru", line=3) == "начало цикла <code>while</code> на строке 3 в трассе"


def test_raw_explanation_replaces_composed_name_and_keeps_other_placeholders() -> None:
    raw = NameMetadata(None, keyword="while", raw_explanation="${translate(\"begin\")} ${translate('loop')}[case='р'] ${X}")
    parts = NameParts(raw, prefix_key=TRACED_PREFIX_KEY, boundary_key="begin")

    assert format_localized_name(parts, BUNDLE, "en", line=3) == "traced begin of loop ${X}"
    assert format_localized_name(parts, BUNDLE, "ru", line=3) == "начало цикла ${X}"
    assert parts.pronoun is None


def test_raw_explanation_inserts_escaped_ast_code() -> None:
    raw = NameMetadata(None, raw_explanation="${translate('begin')} ${ast_code}")
    parts = NameParts(raw, prefix_key=TRACED_PREFIX_KEY)

    assert format_localized_name(parts, BUNDLE, "en", ast_code='a < b & "c"') == (
        'traced begin of a &lt; b &amp; &quot;c&quot;'
    )
    assert format_localized_name(parts, BUNDLE, "en") == "traced begin of "


@pytest.mark.parametrize("line", [None, 1, 17])
def test_raw_explanation_inserts_ast_line(line: int | None) -> None:
    parts = NameParts(NameMetadata(None, raw_explanation="${translate('on_line')} ${ast_line}"))
    number = str(line) if line is not None else ""

    assert format_localized_name(parts, BUNDLE, "ru", line=line) == f"на строке {number}"
    assert format_localized_name(parts, BUNDLE, "en", line=line) == f"on line {number}"


def test_raw_explanation_reads_ast_code_from_node_source() -> None:
    source = "  foo(\r\n\t  a < b   )  "
    call = ast_node(1, "function_call", function=ast_node(2, "simple_identifier", name="foo"))
    builder = TraceBuilder(call)
    source_map = builder.registry.code.source_map.copy()
    source_map["source_code"] = source
    source_map["byte_positions"] = {"1": [0, len(source.encode("utf-8"))]}
    code = CodeManager(builder.ast, source_map, {"type": "tokens", "items": []})
    ctx = NamingContext(LoqiRenderResult((), ()), code)
    parts = NameParts(NameMetadata(None, raw_explanation="end ${ast_code}"), ast_id=1)

    entries = {
        entry.name: entry.value
        for entry in localized_name_entries(parts, BUNDLE, ("en",), ctx)
    }

    assert entries == {"EN.localizedName": "end foo( a &lt; b )"}


@pytest.mark.parametrize("source, end_line", [("foo(1)\n", 1), ("while x:\n    x = 1\n    x = 2\n", 3)])
def test_raw_explanation_reads_node_line_range(source: str, end_line: int) -> None:
    registry = code_snippet_to_registry(source, language="python")
    ctx = NamingContext(LoqiRenderResult((), ()), registry.code)
    action = next(action for action in registry.all_actions() if action.rule.role == "first")
    parts = NameParts(
        NameMetadata(None, raw_explanation="${ast_line}-${ast_line_end}"), ast_id=action.ast_id,
    )

    entries = localized_name_entries(parts, BUNDLE, ("en",), ctx)

    assert entries[0].value == f"1-{end_line}"


def test_raw_explanation_without_node_line_range() -> None:
    parts = NameParts(NameMetadata(None, raw_explanation="${ast_line}-${ast_line_end}"))

    assert format_localized_name(parts, BUNDLE, "en") == "-"


def test_raw_explanation_keeps_unresolved_templating_verbatim() -> None:
    raw = "${X}[case='р'] $Y \\$Z ${translate(1, 2)} ${f('a')}"

    assert format_localized_name(NameParts(NameMetadata(None, raw_explanation=raw)), BUNDLE, "ru") == raw


def test_name_metadata_accepts_raw_explanation_without_trace_name() -> None:
    metadata = NameMetadata.from_metadata(Metadata.from_dict({"raw_explanation": "${X}", "locale_pronoun": "it"}))

    assert metadata == NameMetadata(None, pronoun="it", raw_explanation="${X}")
    assert NameMetadata.from_metadata(Metadata.from_dict({"locale_pronoun": "it"})) is None


class _NamedAdapter:
    def type_name(self, obj: object) -> str:
        return "Thing"

    def describe(self, obj: object, ctx: LoqiAdapterContext) -> LoqiObjectSpec:
        return LoqiObjectSpec()


def test_serializer_decorators_modify_copy_and_are_not_repeated() -> None:
    def decorator(result: LoqiRenderResult) -> None:
        for obj in result.objects:
            obj.metadata.append(LoqiMetadataEntry(name="decorated", value=True))

    serializer = LoqiSerializer(adapters_by_type={object: _NamedAdapter()}, decorators=(decorator,))
    serializer.serialize(object())

    first = serializer.render()
    second = serializer.render()

    assert first == second
    assert first.count("decorated = true") == 1
    assert serializer.objects[0].metadata == []


@pytest.fixture(scope="module")
def trace_registry() -> SituationRegistry:
    code = dedent(
        """\
        def foo(a):
            return a

        i = 0
        while foo(i):
            i += 1
            if i > 3:
                break
        """
    )
    return code_snippet_to_registry(code)


@pytest.fixture(scope="module")
def trace_loqi(trace_registry: SituationRegistry) -> str:
    _, loqi = registry_to_loqi(trace_registry)
    return loqi


@pytest.fixture(scope="module")
def statement_names() -> dict[str, dict[str, str]]:
    """Метаданные операторов верхнего уровня по их тексту в коде Meaning Tree, с номером строки."""
    registry = code_snippet_to_registry(
        dedent(
            """\
            def f(a):
                return a, a

            n = 3
            n -= 1
            lo, hi = n, 2
            lo, hi = f(n)
            print(n)
            xs = [n]
            xs.append(n)
            xs[0] = n
            f(n)
            n
            """
        )
    )
    _, loqi = registry_to_loqi(registry)
    rendered = registry.code.code.splitlines()
    names: dict[str, dict[str, str]] = {}
    for object_id in re.findall(r"^obj (global_statements_structure_action_(?:first|next)_ast\d+) :", loqi, re.MULTILINE):
        metadata = _object_metadata(loqi, object_id)
        line = int(metadata["EN.localizedName"].rsplit(" ", 1)[1])
        names[rendered[line - 1].strip()] = {**metadata, "line": str(line)}
    return names


@pytest.fixture(scope="module")
def lines(trace_registry: SituationRegistry) -> dict[str, int]:
    """Номера строк в коде, сгенерированном Meaning Tree (его и видит студент)."""
    rendered = trace_registry.code.code.splitlines()
    return {
        marker: next(number for number, text in enumerate(rendered, 1) if text.strip().startswith(marker))
        for marker in ("while", "break")
    }


def _object_metadata(loqi: str, object_id: str) -> dict[str, str]:
    match = re.search(rf"^obj {re.escape(object_id)} : .*?^\}}(?P<meta>[^\n]*)$", loqi, re.MULTILINE | re.DOTALL)
    assert match is not None, object_id
    return dict(re.findall(r'([\w.]+) = "((?:[^"\\]|\\.)*)"', match["meta"]))


def test_construct_gets_localized_name_with_keyword_and_line(
    trace_loqi: str, lines: dict[str, int]
) -> None:
    metadata = _object_metadata(trace_loqi, "construct_while_structure_ast54")

    assert metadata == {
        "EN.localizedName": f"loop <code>while</code> on lines {lines['while']}-{lines['break']}",
        "RU.localizedName": f"цикл <code>while</code> на строках {lines['while']}-{lines['break']}",
        "RU.localizedNameCases": "цикл|цикла|циклу|цикл|циклом|цикле",
        "pronoun": "he",
    }


def test_action_prefers_own_metadata_over_construct(
    trace_loqi: str, lines: dict[str, int]
) -> None:
    metadata = _object_metadata(trace_loqi, "while_structure_action_cond_ast28")

    assert metadata["EN.localizedName"] == f"condition on line {lines['while']}"
    assert metadata["pronoun"] == "it"


@pytest.mark.parametrize(
    ("object_id", "en", "ru", "pronoun", "cases"),
    [
        ("while_structure_action_BEGIN_ast54", "begin of loop", "начало цикла", "it", _BEGIN_CASES),
        ("while_structure_action_END_ast54", "end of loop", "завершение цикла", "he", "завершение|завершения|завершению|завершение|завершением|завершении"),
    ],
)
def test_boundary_action_names_construct_with_same_ast_id(
    trace_loqi: str, lines: dict[str, int], object_id: str, en: str, ru: str, pronoun: str, cases: str
) -> None:
    metadata = _object_metadata(trace_loqi, object_id)

    assert metadata == {
        "EN.localizedName": f"{en} <code>while</code> on lines {lines['while']}-{lines['break']}",
        "RU.localizedName": f"{ru} <code>while</code> на строках {lines['while']}-{lines['break']}",
        "RU.localizedNameCases": cases,
        "pronoun": pronoun,
    }


def test_function_call_name_includes_code(
    trace_loqi: str, lines: dict[str, int]
) -> None:
    metadata = _object_metadata(trace_loqi, "construct_func_call_structure_ast28")

    assert metadata["EN.localizedName"] == (
        f'function call <code class=\\"id\\">foo(i)</code> on line {lines["while"]}'
    )


def test_function_call_end_uses_return_phrase_and_call_code(trace_loqi: str, lines: dict[str, int]) -> None:
    metadata = _object_metadata(trace_loqi, "func_call_structure_action_END_ast28")

    assert metadata == {
        "EN.localizedName": f'return to call {_ID % "foo(i)"} on line {lines["while"]}',
        "RU.localizedName": f'возврат к месту вызова {_ID % "foo(i)"} на строке {lines["while"]}',
        "RU.localizedNameCases": "возврат|возврата|возврату|возврат|возвратом|возврате",
        "pronoun": "he",
    }


def test_function_definition_is_named_as_function_body(trace_loqi: str) -> None:
    # Определение выполняется только как тело при вызове, поэтому так и называется.
    match = re.search(r"^obj (construct_func_def_structure_ast\d+) :", trace_loqi, re.MULTILINE)
    assert match is not None
    metadata = _object_metadata(trace_loqi, match[1])

    assert metadata["EN.localizedName"] == f"function body {_ID % 'foo'} on lines 1-2"
    assert metadata["RU.localizedName"] == f"тело функции {_ID % 'foo'} на строках 1-2"


def test_cpp_procedure_names_include_kind_identifier_and_lines() -> None:
    registry = code_snippet_to_registry(
        "struct A { A() {} ~A() {} int f() {return 2;} };", language="c++", mode="full"
    )
    _, loqi = registry_to_loqi(registry)
    for kind, en, ru, name, cases, pronoun in (
        ("method", "method body", "тело метода", "f", _BODY_CASES, "it"),
        (
            "constructor", "constructor", "конструктор", "A",
            "конструктор|конструктора|конструктору|конструктор|конструктором|конструкторе", "he",
        ),
        ("destructor", "destructor body", "тело деструктора", "A", _BODY_CASES, "it"),
    ):
        match = re.search(
            rf"^obj (construct_{kind}_def_structure_ast\d+) : CallableUnitConstruct \{{"
            r"[^}]*ast_line = (\d+);[^}]*ast_line_end = (\d+);",
            loqi, re.MULTILINE,
        )
        assert match is not None
        lines = f"{match[2]}-{match[3]}"
        assert _object_metadata(loqi, match[1]) == {
            "EN.localizedName": f"{en} {_ID % name} on lines {lines}",
            "RU.localizedName": f"{ru} {_ID % name} на строках {lines}",
            "RU.localizedNameCases": cases,
            "pronoun": pronoun,
        }


def test_function_body_includes_enclosing_function(trace_loqi: str) -> None:
    match = re.search(r"^obj (func_def_structure_action_func_body_ast\d+) :", trace_loqi, re.MULTILINE)
    assert match is not None
    metadata = _object_metadata(trace_loqi, match[1])

    assert metadata == {
        "EN.localizedName": f"function body {_ID % 'foo'} on line 2",
        "RU.localizedName": f"тело функции {_ID % 'foo'} на строке 2",
        "RU.localizedNameCases": _BODY_CASES,
        "pronoun": "it",
    }


def test_function_body_block_is_named_as_function_body(trace_loqi: str) -> None:
    # Блок кода на месте тела функции называется по этой роли, его начало — тоже.
    match = re.search(r"^obj func_def_structure_action_func_body_ast(\d+) :", trace_loqi, re.MULTILINE)
    assert match is not None

    assert _object_metadata(trace_loqi, f"construct_block_structure_ast{match[1]}") == {
        "EN.localizedName": f"function body {_ID % 'foo'} on line 2",
        "RU.localizedName": f"тело функции {_ID % 'foo'} на строке 2",
        "RU.localizedNameCases": _BODY_CASES,
        "pronoun": "it",
    }
    begin = _object_metadata(trace_loqi, f"block_structure_action_BEGIN_ast{match[1]}")
    assert begin["RU.localizedName"] == f"начало тела функции {_ID % 'foo'} на строке 2"


def test_call_func_action_is_named_as_call(trace_loqi: str) -> None:
    # Узел AST действия func — сам вызов: определение для него выбирает TPG по сигнатурам.
    match = re.search(r"^obj (func_call_structure_action_func_ast\d+\w*) :", trace_loqi, re.MULTILINE)
    assert match is not None
    metadata = _object_metadata(trace_loqi, match[1])

    assert metadata == {
        "EN.localizedName": f"function call {_ID % 'foo(i)'} on line 6",
        "RU.localizedName": f"вызов функции {_ID % 'foo(i)'} на строке 6",
        "RU.localizedNameCases": _CALL_CASES,
        "pronoun": "he",
    }


@pytest.mark.parametrize(
    ("code", "language", "expected_functions"),
    [
        (
            "def factorial(n):\n    return n\nfactorial(3)\n",
            "python",
            {"return n": "factorial"},
        ),
        (
            "def factorial(n):\n    return factorial(n - 1)\nfactorial(3)\n",
            "python",
            {"return factorial(n - 1)": "factorial"},
        ),
        (
            (
                "def outer(n):\n"
                "    def factorial(n):\n"
                "        return n\n"
                "    return factorial(n)\n"
                "outer(3)\n"
            ),
            "python",
            {"return n": "factorial", "return factorial(n)": "outer"},
        ),
        (
            (
                "class Main {\n"
                "    static int factorial(int n) { return n; }\n"
                "    public static void main(String[] args) { factorial(3); }\n"
                "}\n"
            ),
            "java",
            {"return n": "factorial"},
        ),
    ],
)
def test_return_name_includes_enclosing_function(
    code: str, language: str, expected_functions: dict[str, str]
) -> None:
    registry = code_snippet_to_registry(code, language=language)
    serializer, loqi = registry_to_loqi(registry)
    return_names: dict[str, str] = {}
    for action in registry.all_actions():
        node = action.ast_node
        if (
            node is None
            or node["type"] != "return_statement"
            or action.rule.role in ("BEGIN", "END")
        ):
            continue
        object_name = serializer.object_name(action)
        assert object_name is not None
        metadata = _object_metadata(loqi, object_name)
        line = registry.code.code_line_number_by_id(node["id"])
        statement = (registry.code.code_piece(node["id"]) or "").strip().rstrip(";")
        expected_name = expected_functions[statement]
        assert metadata["RU.localizedName"] == (
            f"возврат из функции {_ID % expected_name} на строке {line}"
        )
        assert metadata["EN.localizedName"] == (
            f"function return {_ID % expected_name} on line {line}"
        )
        return_names[statement] = expected_name

    assert return_names == expected_functions


def test_atomic_inline_action_uses_inline_rule_metadata(
    trace_loqi: str, lines: dict[str, int]
) -> None:
    metadata = _object_metadata(trace_loqi, "block_structure_action_first_ast46")

    assert metadata["EN.localizedName"] == f"break statement on line {lines['break']}"
    assert metadata["RU.localizedName"] == f"оператор <code>break</code> на строке {lines['break']}"
    assert metadata["pronoun"] == "he"


@pytest.mark.parametrize(
    ("statement", "en", "ru", "pronoun"),
    [
        ("n: int = 3", f"assignment {_ID % 'n: int = 3'}", f"присваивание {_ID % 'n: int = 3'}", "it"),
        ("n -= 1", f"assignment {_ID % 'n -= 1'}", f"присваивание {_ID % 'n -= 1'}", "it"),
        ("lo, hi = n, 2", f"assignment {_ID % 'lo, hi = n, 2'}", f"присваивание {_ID % 'lo, hi = n, 2'}", "it"),
        ("lo, hi = f(n)", f"assignment {_ID % 'lo, hi = f(n)'}", f"присваивание {_ID % 'lo, hi = f(n)'}", "it"),
        ("xs[0] = n", f"assignment {_ID % 'xs[0] = n'}", f"присваивание {_ID % 'xs[0] = n'}", "it"),
        ("print(n)", _ID % "print(n)", _ID % "print(n)", "it"),
        ("xs.append(n)", _ID % "xs.append(n)", _ID % "xs.append(n)", "it"),
        ("f(n)", _ID % "f(n)", _ID % "f(n)", "it"),
        ("n", _ID % "n", _ID % "n", "it"),
    ],
)
def test_statement_without_rule_metadata_is_named_by_ast_node_type(
    statement_names: dict[str, dict[str, str]], statement: str, en: str, ru: str, pronoun: str
) -> None:
    metadata = statement_names[statement]
    line = metadata["line"]

    assert (metadata["EN.localizedName"], metadata["RU.localizedName"], metadata["pronoun"]) == (
        f"{en} on line {line}",
        f"{ru} на строке {line}",
        pronoun,
    )


@pytest.mark.parametrize(
    ("source", "expected_code"),
    [
        ("  foo(\r\n\t  value   )  ", "foo( value )"),
        ("foo(" + "x" * 43 + ")", "foo(" + "x" * 43 + ")"),  # 48 символов
        ("foo(" + "x" * 44 + ")", "foo"),
        ("  foo(\n" + " " * 80 + "value)  ", "foo( value)"),
        ('foo("<тег>&")', "foo(&quot;&lt;тег&gt;&amp;&quot;)"),
        (None, "foo"),
        (" \n\t ", "foo"),
    ],
)
def test_call_code_name_is_compact_bounded_and_escaped(
    source: str | None, expected_code: str
) -> None:
    call = ast_node(
        1, "function_call", function=ast_node(2, "simple_identifier", name="foo")
    )
    builder = TraceBuilder(call)
    source_map = builder.registry.code.source_map.copy()
    source_map["source_code"] = source or ""
    source_map["byte_positions"] = (
        {"1": [0, len(source.encode("utf-8"))]} if source is not None else {}
    )
    code = CodeManager(builder.ast, source_map, {"type": "tokens", "items": []})
    ctx = NamingContext(LoqiRenderResult((), ()), code)
    parts = NameParts(NameMetadata("function_call", "he", identifier=True), ast_id=1)

    entries = {
        entry.name: entry.value
        for entry in localized_name_entries(
            parts, load_bundle("definitions"), ("en", "ru"), ctx
        )
    }

    assert entries == {
        "EN.localizedName": f'function call <code class="id">{expected_code}</code>',
        "RU.localizedName": f'вызов функции <code class="id">{expected_code}</code>',
        "RU.localizedNameCases": _CALL_CASES,
        "pronoun": "he",
    }


@pytest.mark.parametrize("trace_name", ["statement", "assignment", "function_call"])
def test_long_code_without_identifier_falls_back_to_statement(trace_name: str) -> None:
    builder = TraceBuilder(ast_node(1, "unknown_expression"))
    source = "x" * 49
    source_map = builder.registry.code.source_map.copy()
    source_map["source_code"] = source
    source_map["byte_positions"] = {"1": [0, len(source)]}
    code = CodeManager(builder.ast, source_map, {"type": "tokens", "items": []})
    ctx = NamingContext(LoqiRenderResult((), ()), code)
    parts = NameParts(NameMetadata(trace_name, "he", identifier=True), ast_id=1)

    entries = {
        entry.name: entry.value
        for entry in localized_name_entries(
            parts, load_bundle("definitions"), ("en", "ru"), ctx
        )
    }

    assert entries == {
        "EN.localizedName": "statement",
        "RU.localizedName": "действие",
        "RU.localizedNameCases": _ACTION_CASES,
        "pronoun": "it",
    }


@pytest.mark.parametrize(
    "expression",
    [
        ast_node(2, "function_call", function=ast_node(3, "simple_identifier", name="foo")),
        ast_node(2, "method_call", method_name=ast_node(3, "simple_identifier", name="foo")),
        ast_node(2, "assignment_statement", target=ast_node(3, "simple_identifier", name="foo")),
    ],
)
@pytest.mark.parametrize("source", ["foo(x)", "x" * 49, None])
def test_expression_statement_does_not_inherit_nested_name(
    expression: Node, source: str | None
) -> None:
    builder = TraceBuilder(ast_node(1, "expression_statement", expression=expression))
    source_map = builder.registry.code.source_map.copy()
    source_map["source_code"] = source or ""
    source_map["byte_positions"] = (
        {"1": [0, len(source)]} if source is not None else {}
    )
    code = CodeManager(builder.ast, source_map, {"type": "tokens", "items": []})
    ctx = NamingContext(LoqiRenderResult((), ()), code)
    action = LoqiObject("action", "ConcreteAction", properties=[LoqiProperty("ast_id", 1)])
    parts = resolve_action(action, ctx)
    assert parts is not None

    entries = {
        entry.name: entry.value
        for entry in localized_name_entries(
            parts, load_bundle("definitions"), ("en", "ru"), ctx
        )
    }

    short_code = '<code class="id">foo(x)</code>'
    assert entries == {
        "EN.localizedName": short_code if source == "foo(x)" else "statement",
        "RU.localizedName": short_code if source == "foo(x)" else "действие",
        **({} if source == "foo(x)" else {"RU.localizedNameCases": _ACTION_CASES}),
        "pronoun": "it",
    }


def test_ast_node_names_are_translated_in_every_language() -> None:
    bundle = load_bundle("definitions")
    names = {naming.metadata.trace_name for naming in ast_node_namings().values() if naming.metadata is not None}

    assert {lang: names - _definition_keys(bundle, lang) for lang in bundle.languages} == {"en": set(), "ru": set()}


def test_every_action_and_construct_gets_localized_name(trace_loqi: str) -> None:
    object_ids = re.findall(
        r"^obj (\S+) : (?:ConcreteAction|ConcreteConstruct|CallableUnitConstruct) ", trace_loqi, re.MULTILINE
    )

    assert object_ids
    assert [object_id for object_id in object_ids if "RU.localizedName" not in _object_metadata(trace_loqi, object_id)] == []


def test_trace_act_wraps_action_name_with_traced_affixes(trace_loqi: str) -> None:
    action_metadata = _object_metadata(trace_loqi, "global_statements_structure_action_BEGIN_ast69")
    metadata = _object_metadata(trace_loqi, "act_root")

    assert metadata == {
        "EN.localizedName": f"traced {action_metadata['EN.localizedName']}",
        "RU.localizedName": f"{action_metadata['RU.localizedName']} в трассе",
        "RU.localizedNameCases": action_metadata["RU.localizedNameCases"],
        "pronoun": action_metadata["pronoun"],
    }


def test_action_spec_gets_name_from_own_metadata_without_line(trace_loqi: str) -> None:
    metadata = _object_metadata(trace_loqi, "action_cond")

    assert metadata == {
        "locale_trace_name": "condition",
        "locale_pronoun": "it",
        "EN.localizedName": "condition",
        "RU.localizedName": "условие",
        "RU.localizedNameCases": "условие|условия|условию|условие|условием|условии",
        "pronoun": "it",
    }
    assert "localizedName" not in str(_object_metadata(trace_loqi, "action_body"))


def test_boundary_action_spec_without_own_metadata_uses_construct_spec(trace_loqi: str) -> None:
    spec_id = re.search(
        r"^obj while_structure_action_BEGIN_ast54 : .*?derivedFrom\((\w+)\)", trace_loqi, re.MULTILINE | re.DOTALL
    )
    assert spec_id is not None

    assert _object_metadata(trace_loqi, spec_id[1]) == {
        "EN.localizedName": "begin of loop <code>while</code>",
        "RU.localizedName": "начало цикла <code>while</code>",
        "RU.localizedNameCases": _BEGIN_CASES,
        "pronoun": "it",
    }


def test_semantic_value_showing_bool_value_gets_translated_name(trace_loqi: str) -> None:
    metadata = _object_metadata(trace_loqi, "semantic_value_action_54_28_cond_2")

    assert metadata == {
        "hint": "False", "EN.localizedName": "false", "RU.localizedName": "ложь",
        "RU.localizedNameCases": "ложь|лжи|лжи|ложь|ложью|лжи",
    }


def test_semantic_value_name_copies_own_hint_for_every_language() -> None:
    value = LoqiObject(
        "value",
        "SemanticValue",
        properties=[LoqiProperty("bool_value", LoqiEnumLiteral("OptionalBool", "`true`"))],
        metadata=[LoqiMetadataEntry("hint", "i < 3")],
    )

    assert resolve_semantic_value(value, NamingContext(LoqiRenderResult((), (value,)))) == "i < 3"


def _definition_keys(bundle: MessageBundle, lang: str) -> set[str]:
    return set(bundle._messages[lang])  # pyright: ignore[reportPrivateUsage]
