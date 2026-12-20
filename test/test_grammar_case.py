from __future__ import annotations

import pytest

from src.cli.add_localized_name_cases import add_localized_name_cases
from src.helpers.grammar_case import (
    GrammaticalCase,
    LocalizedName,
    decline,
    localized_name_cases,
)


@pytest.mark.parametrize(
    ("label", "case"),
    [("р", GrammaticalCase.GENITIVE), ("Творительный", GrammaticalCase.INSTRUMENTAL), ("loct", GrammaticalCase.PREPOSITIONAL)],
)
def test_case_is_parsed_from_russian_name_or_grammeme(label: str, case: GrammaticalCase) -> None:
    assert GrammaticalCase.parse(label) is case


def test_unknown_case_is_rejected() -> None:
    with pytest.raises(ValueError):
        GrammaticalCase.parse("x")


@pytest.mark.parametrize(
    ("text", "case", "expected"),
    [
        ("цикл <code>while</code> на строке 5", GrammaticalCase.GENITIVE, "цикла <code>while</code> на строке 5"),
        ("условие существования следующего элемента", GrammaticalCase.INSTRUMENTAL, "условием существования следующего элемента"),
        ("множественное ветвление", GrammaticalCase.ACCUSATIVE, "множественное ветвление"),
        ("отслеженный вызов функции", GrammaticalCase.DATIVE, "отслеженному вызову функции"),
        ("Остановка цикла", GrammaticalCase.ACCUSATIVE, "Остановку цикла"),
        ("любое", GrammaticalCase.PREPOSITIONAL, "любом"),
    ],
)
def test_leading_noun_phrase_is_declined(text: str, case: GrammaticalCase, expected: str) -> None:
    assert decline(text, case) == expected


@pytest.mark.parametrize("text", ["<code>x</code> на строке 1", "statement", "True"])
def test_text_without_leading_russian_noun_phrase_is_unchanged(text: str) -> None:
    assert decline(text, GrammaticalCase.GENITIVE) == text
    assert localized_name_cases(text) is None


@pytest.mark.parametrize(("name", "forms"), [
    ("выход по break", "выход|выхода|выходу|выход|выходом|выходе"),
    ("множественное ветвление на строках 2-3", "множественное ветвление|множественного ветвления|множественному ветвлению|множественное ветвление|множественным ветвлением|множественном ветвлении"),
    ("оператор <code>break</code>", "оператор|оператора|оператору|оператор|оператором|операторе"),
    ("прототип вызова", "прототип|прототипа|прототипу|прототип|прототипом|прототипе"),
    ("тип, хранимый по значению", "тип, хранимый|типа, хранимого|типу, хранимому|тип, хранимый|типом, хранимым|типе, хранимом"),
])
def test_localized_name_cases_generate_only_the_inflectable_prefix(name: str, forms: str) -> None:
    assert localized_name_cases(name) == forms
    localized = LocalizedName(name, forms)
    assert [localized.in_case(case) for case in GrammaticalCase] == [decline(name, case) for case in GrammaticalCase]


@pytest.mark.parametrize("forms", ["цикл|цикла", "блок|блока|блоку|блок|блоком|блоке"])
def test_localized_name_rejects_invalid_case_forms(forms: str) -> None:
    with pytest.raises(ValueError):
        LocalizedName("цикл", forms)


def test_add_missing_cases_preserves_comments_and_existing_metadata() -> None:
    loqi = '''// RU.localizedName = "условие";
class Action [ RU.localizedName = "цикл <code>while</code>" ]
class Block [ RU.localizedNameCases = "блок|блока|блоку|блок|блоком|блоке"; RU.localizedName = "блок кода"; ]
class Value [ RU.localizedName = "без значения"; note = "RU.localizedName = \\"действие\\""; ]
'''
    expected = loqi.replace('"цикл <code>while</code>" ]', '"цикл <code>while</code>"; RU.localizedNameCases = "цикл|цикла|циклу|цикл|циклом|цикле" ; ]')
    assert add_localized_name_cases(loqi) == expected
    assert add_localized_name_cases(expected) == expected
