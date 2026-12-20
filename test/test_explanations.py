from __future__ import annotations

from typing import Any

from src.helpers.templating import (
    interpolate,
    referenced_variables,
    split_reference,
)
from src.helpers.tpg.explanations import (
    ExplanationType,
    collect_explanations_from_trace,
    flatten_explanation_texts,
)
from src.helpers.tpg.loqi_values import LoqiPropertyResolver

NAMES = {"A": "условие на строке 2", "C": "цикл <code>while</code>"}


def test_case_modifier_declines_name_in_both_syntaxes() -> None:
    assert (
        interpolate("к ${A}[case='д'] внутри ${C}[case('р')]", NAMES)
        == "к условию на строке 2 внутри цикла <code>while</code>"
    )


def test_case_modifier_with_unknown_case_stays_verbatim() -> None:
    assert interpolate("${A}[case='x'], ${A}[case]", NAMES) == "${A}[case='x'], ${A}[case]"


def test_modifier_list_is_applied_left_to_right() -> None:
    modifiers = {"wrap": lambda text, left, right: f"{left}{text}{right}", "upper": str.upper}

    assert interpolate("${A}[upper, wrap('«', \"»\"),]", {"A": "x"}, modifiers) == "«X»"


def test_unknown_modifier_or_variable_stays_verbatim() -> None:
    template = "${A}[declension='р'] и ${B}[case='р']"

    assert interpolate(template, NAMES) == template


def test_brackets_are_modifiers_only_right_after_braced_interpolation() -> None:
    assert interpolate("$A[case='р']", NAMES) == "условие на строке 2[case='р']"
    assert interpolate("${A} [case='р']", NAMES) == "условие на строке 2 [case='р']"


def test_non_modifier_brackets_stay_text_and_are_interpolated() -> None:
    assert interpolate("${A}[1] и ${A}[про $C]", NAMES) == (
        "условие на строке 2[1] и условие на строке 2[про цикл <code>while</code>]"
    )


def test_referenced_variables_ignores_expressions_and_escapes() -> None:
    template = "${A}[case='р'] $C ${3+3} \\$D ${S.mode} ${S->rel} ${f(S).mode} ${S.a.b} ${S.mode->rel}"

    assert referenced_variables(template) == {"A", "C", "S.mode", "S->rel"}


def test_relationship_path_is_split_into_parts() -> None:
    assert split_reference("A") == ("A", (), None)
    assert split_reference("S.mode") == ("S", (), "mode")
    assert split_reference("D->hasValue->next.bool_value") == ("D", ("hasValue", "next"), "bool_value")


def test_property_reference_is_looked_up_by_its_path() -> None:
    values = {"S": "состояние", "S.mode": "возврат из функции"}

    assert interpolate("идёт ${S.mode}[case='р'], $S.mode", values) == "идёт возврата из функции, состояние.mode"


def test_registered_function_result_takes_modifiers() -> None:
    functions = {"name": lambda key: {"loop": "цикл"}[key]}

    assert interpolate("${name('loop')} и ${ name(\"loop\") }[case='р']", {}, functions=functions) == (
        "цикл и цикла"
    )


def test_unregistered_function_or_rejected_arguments_stay_verbatim() -> None:
    functions = {"number": lambda text: str(int(text))}
    template = "${translate('begin')}[case='р'] ${number('x')} ${number(1, 2)}"

    assert interpolate(template, {}) == template
    assert interpolate(template, {}, functions=functions) == template


def test_escape_is_kept_when_unescape_is_off() -> None:
    assert interpolate("\\$A ${A}", NAMES, unescape=False) == "\\$A условие на строке 2"


def _obj(object_name: str, ru_name: str, cases: str | None = None) -> dict[str, Any]:
    metadata = [{"name": "localizedName", "locCode": "RU", "value": ru_name}]
    if cases is not None:
        metadata.append({"name": "localizedNameCases", "locCode": "RU", "value": cases})
    return {
        "repr_name": object_name,
        "object_name": object_name,
        "type": "ConcreteConstruct",
        "metadata": metadata,
    }


def _conclude(variables: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodeType": "BranchResultNode",
        "nodeResult": "ERROR",
        "variables": variables,
        "metadata": [
            {"name": "skill", "locCode": None, "value": "inner_construct_finished_before_next"},
            {"name": "explanation", "locCode": "RU", "value": "Выполнение ${C}[case='р'] не завершено."},
        ],
    }


def test_leaf_text_uses_its_own_variable_snapshot() -> None:
    """Один conclude-узел на двух итерациях цикла агрегации — два разных объекта C."""
    levels = [
        _obj("construct_if", "ветвление", "ветвление|ветвления|ветвлению|ветвление|ветвлением|ветвлении"),
        _obj("construct_block", "блок кода", "блок|блока|блоку|блок|блоком|блоке"),
    ]
    trace = {
        "branchResult": "ERROR",
        "elements": [
            {
                "nodeType": "CycleAggregationNode",
                "aggregationMethod": "AND",
                "nodeResult": "ERROR",
                "variables": {},
                "metadata": [],
                "branches": [
                    {"branch": str(index), "trace": {"elements": [_conclude({"C": level})]}}
                    for index, level in enumerate(levels)
                ],
            }
        ],
    }

    tree = collect_explanations_from_trace(ExplanationType.ERROR, trace)
    # Финальные переменные рассуждателя содержат только последнее значение C.
    texts = flatten_explanation_texts(tree, loc_code="RU", variables={"C": levels[-1]})

    assert texts == ["Выполнение ветвления не завершено.", "Выполнение блока кода не завершено."]


def test_case_modifier_keeps_name_outside_russian() -> None:
    element = _conclude({"C": _obj("construct_if", "ветвление")})
    element["metadata"].append({"name": "explanation", "locCode": "EN", "value": "${C}[case='р'] is open."})
    tree = collect_explanations_from_trace(ExplanationType.ERROR, {"branchResult": "ERROR", "elements": [element]})

    assert flatten_explanation_texts(tree, loc_code="EN", variables={}) == ["ветвление is open."]


def test_explanation_does_not_guess_missing_case_forms() -> None:
    element = _conclude({"C": _obj("construct_if", "ветвление")})
    tree = collect_explanations_from_trace(ExplanationType.ERROR, {"branchResult": "ERROR", "elements": [element]})

    assert flatten_explanation_texts(tree, loc_code="RU", variables={}) == ["Выполнение ветвление не завершено."]


def test_explanation_inherits_case_forms_from_matching_class() -> None:
    element = _conclude({"C": _obj("construct_block", "блок кода")})
    tree = collect_explanations_from_trace(ExplanationType.ERROR, {"branchResult": "ERROR", "elements": [element]})
    properties = LoqiPropertyResolver("", '''
class ConcreteConstruct [
    RU.localizedName = "блок";
    RU.localizedNameCases = "блок|блока|блоку|блок|блоком|блоке";
]
''')

    assert flatten_explanation_texts(tree, loc_code="RU", variables={}, properties=properties) == [
        "Выполнение блока кода не завершено.",
    ]


def test_property_of_snapshot_variable_is_resolved_for_its_object() -> None:
    conclude = _conclude({"S": _obj("trace_state", "состояние")})
    conclude["metadata"][1]["value"] = "Идёт ${S.interruption_mode}."
    trace = {"branchResult": "ERROR", "elements": [conclude]}
    tree = collect_explanations_from_trace(ExplanationType.ERROR, trace)
    calls: list[tuple[str, str, str]] = []

    def properties(
        object_name: str, relationships: tuple[str, ...], prop: str | None, loc_code: str
    ) -> str | None:
        assert relationships == ()
        assert prop is not None
        calls.append((object_name, prop, loc_code))
        return "возврат из функции"

    assert flatten_explanation_texts(tree, loc_code="RU", variables={}, properties=properties) == [
        "Идёт возврат из функции."
    ]
    assert calls == [("trace_state", "interruption_mode", "RU")]
    # без resolver свойство не разрешается и остаётся в тексте как есть
    assert flatten_explanation_texts(tree, loc_code="RU", variables={}) == ["Идёт ${S.interruption_mode}."]


def test_relationship_path_of_snapshot_variable_is_resolved_for_its_object() -> None:
    conclude = _conclude({"D": _obj("act_7", "акт")})
    conclude["metadata"][1]["value"] = "Значение ${D->hasValue.bool_value}, ${D->hasValue}."
    trace = {"branchResult": "ERROR", "elements": [conclude]}
    tree = collect_explanations_from_trace(ExplanationType.ERROR, trace)
    calls: list[tuple[str, tuple[str, ...], str | None]] = []

    def properties(
        object_name: str, relationships: tuple[str, ...], prop: str | None, loc_code: str
    ) -> str | None:
        calls.append((object_name, relationships, prop))
        return "true" if prop == "bool_value" else None

    assert flatten_explanation_texts(tree, loc_code="RU", variables={}, properties=properties) == [
        "Значение true, ${D->hasValue}."
    ]
    assert sorted(calls, key=str) == [("act_7", ("hasValue",), "bool_value"), ("act_7", ("hasValue",), None)]
