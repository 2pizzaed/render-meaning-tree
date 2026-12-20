"""Склонение русских имён объектов по падежам (pymorphy3, словарь ru).

Имя объекта — именная группа с хвостом, например ``цикл <code>while</code>
на строке 5`` или ``условие существования следующего элемента``. Склоняется
только начальная группа: согласованные прилагательные/причастия и главное
существительное в именительном падеже. Всё после неё (дополнения в родительном
падеже, HTML-разметка, «на строке N») остаётся как есть. Текст, который не
начинается с такой группы, возвращается без изменений.
"""

from __future__ import annotations

import re
from enum import StrEnum
from functools import cache
from typing import Self

import pymorphy3
from pymorphy3.analyzer import Parse


class GrammaticalCase(StrEnum):
    """Падеж; значение — граммема pymorphy3."""

    NOMINATIVE = "nomn"
    GENITIVE = "gent"
    DATIVE = "datv"
    ACCUSATIVE = "accs"
    INSTRUMENTAL = "ablt"
    PREPOSITIONAL = "loct"

    @classmethod
    def parse(cls, label: str) -> GrammaticalCase:
        """Падеж по первой букве русского названия (``'р'``, ``'родительный'``) или граммеме."""
        label = label.strip().lower()
        return _CASES_BY_LETTER.get(label[:1]) or cls(label)  # ValueError для неизвестного


_CASES_BY_LETTER = {
    "и": GrammaticalCase.NOMINATIVE,
    "р": GrammaticalCase.GENITIVE,
    "д": GrammaticalCase.DATIVE,
    "в": GrammaticalCase.ACCUSATIVE,
    "т": GrammaticalCase.INSTRUMENTAL,
    "п": GrammaticalCase.PREPOSITIONAL,
}

_WORD = r"(?P<word>[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*)"
_WORD_RE = re.compile(r"\s*" + _WORD)
_COMMA_WORD_RE = re.compile(r",\s*" + _WORD)
_ADJECTIVES = frozenset({"ADJF", "PRTF"})
# В программировании эти слова обозначают неодушевлённые сущности.
_INANIMATE_NOUNS = frozenset({"оператор", "прототип"})


@cache
def _morph() -> pymorphy3.MorphAnalyzer:
    return pymorphy3.MorphAnalyzer(lang="ru")


def decline(text: str, case: GrammaticalCase) -> str:
    """``text`` с начальной именной группой в падеже ``case``."""
    if case is GrammaticalCase.NOMINATIVE:
        return text
    group = _leading_group(text)
    if not group:
        return text
    prefix = _inflect_group(text, group, case)
    return text if prefix is None else prefix + text[group[-1][0].end():]


def localized_name_cases(text: str) -> str | None:
    """Шесть форм склоняемого префикса имени в формате TPG."""
    group = _leading_group(text)
    if not group:
        return None
    nominative = text[:group[-1][0].end()]
    if nominative != nominative.strip() or not matches_case_prefix(text, nominative):
        return None
    forms = [_inflect_group(text, group, case) for case in GrammaticalCase]
    if any(form is None for form in forms) or len(set(forms)) <= 1:
        return None
    return "|".join(form for form in forms if form is not None)


def _leading_group(text: str) -> list[tuple[re.Match[str], Parse]]:
    """Начальная именная группа, включая согласованное причастие после запятой."""
    group: list[tuple[re.Match[str], Parse]] = []
    pos = 0
    while (match := _WORD_RE.match(text, pos)) is not None:
        parse = _nominative_parse(match["word"])
        if parse is None:
            break
        group.append((match, parse))
        pos = match.end()
        if parse.tag.POS == "NOUN":
            if (following := _COMMA_WORD_RE.match(text, pos)) is not None:
                participle = next((
                    candidate for candidate in _morph().parse(following["word"])
                    if candidate.tag.POS == "PRTF" and "nomn" in candidate.tag
                    and candidate.tag.number == parse.tag.number
                    and candidate.tag.gender == parse.tag.gender
                ), None)
                if participle is not None:
                    group.append((following, participle))
            break
    return group


def _inflect_group(text: str, group: list[tuple[re.Match[str], Parse]], case: GrammaticalCase) -> str | None:
    """Склоняет только найденную группу, сохраняя её пунктуацию."""
    if case is GrammaticalCase.NOMINATIVE:
        return text[:group[-1][0].end()]
    animacy = next((parse.tag.animacy for _, parse in group if parse.tag.POS == "NOUN"), None)
    parts: list[str] = []
    last = 0
    for match, parse in group:
        grammemes = {case.value}
        # Винительный прилагательных мужского рода и мн. числа зависит от одушевлённости.
        if case is GrammaticalCase.ACCUSATIVE and animacy is not None and (
            parse.tag.gender == "masc" or parse.tag.number == "plur"
        ):
            grammemes.add(animacy)
        inflected = parse.inflect(grammemes)
        if inflected is None:
            return None
        parts += [text[last : match.start("word")], _same_capitalization(match["word"], inflected.word)]
        last = match.end()
    return "".join(parts)


def _nominative_parse(word: str) -> Parse | None:
    """Разбор слова как существительного или прилагательного в именительном падеже."""
    parses = _morph().parse(word)
    if word.lower() in _INANIMATE_NOUNS:
        inanimate = next((parse for parse in parses if {"NOUN", "nomn", "inan"} in parse.tag), None)
        if inanimate is not None:
            return inanimate
    return next(
        (
            parse
            for parse in parses
            if "nomn" in parse.tag and (parse.tag.POS == "NOUN" or parse.tag.POS in _ADJECTIVES)
        ),
        None,
    )


def _same_capitalization(original: str, word: str) -> str:
    if len(original) > 1 and original.isupper():
        return word.upper()
    return word[:1].upper() + word[1:] if original[:1].isupper() else word


def matches_case_prefix(name: str, prefix: str) -> bool:
    """Проверяет границу префикса по правилам TPG LocalizedName."""
    return name[:len(prefix)].lower() == prefix.lower() and (
        len(name) == len(prefix) or not (name[len(prefix)].isalnum() or name[len(prefix)] == "-")
    )


class LocalizedName(str):
    """Имя из LOQI с явно заданными падежными формами."""

    case_forms: tuple[str, ...]

    def __new__(cls, name: str, cases: str | None = None) -> Self:
        result = super().__new__(cls, name)
        forms = tuple(form.strip() for form in cases.split("|")) if cases is not None else ()
        if cases is not None and (len(forms) != len(GrammaticalCase) or not all(forms)):
            raise ValueError(f"Expected six non-empty localizedNameCases forms: {cases!r}")
        if forms and not matches_case_prefix(name, forms[0]):
            raise ValueError(f"localizedName {name!r} must begin with {forms[0]!r}")
        result.case_forms = forms
        return result

    def in_case(self, case: GrammaticalCase) -> str:
        if not self.case_forms or case is GrammaticalCase.NOMINATIVE:
            return self
        length = len(self.case_forms[0])
        form = self.case_forms[list(GrammaticalCase).index(case)]
        return _same_capitalization(self[:length], form) + self[length:]


__all__ = ["GrammaticalCase", "LocalizedName", "decline", "localized_name_cases", "matches_case_prefix"]
