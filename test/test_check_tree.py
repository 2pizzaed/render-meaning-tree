"""Тесты графа проверок ``domain/main.tpg`` (см. docs/check_graph_idea.md).

Каждый сценарий:

1. строит pipeline по фрагменту кода и патчит значения условий (SemanticValue);
2. продвигает частичную трассу прогонами ``findCorrect`` (эталонное поведение
   решателя, как в ``test_solve_tree.py``) до заданного действия;
3. выбирает «действие студента» ``A`` (строка + роль действия);
4. запускает дерево проверок (``main.tpg`` -> дерево по умолчанию) с ``S``/``P``/``A``;
5. проверяет вердикт: ``skill`` из метаданных conclude-узла (извлекается из
   текстовой трассы рассуждателя) и инвариант частичной трассы — после любого
   прогона проверки трасса обязана оставаться префиксом эталонной трассы
   (эталон считается отдельным полным прогоном ``findCorrect`` на свежем
   pipeline с теми же патчами значений).

Выбор действий по (строка, роль) вместо индексов ``line_actions`` сделан
намеренно: роли (``first_cond``, ``if_branch``, ``BEGIN``, ``END``...) заданы
constructs.yml и не зависят от прозрачности/порядка действий на строке.

Языки: основная масса сценариев — Python; C++/Java добавлены для случаев,
которые видны только там (непрозрачные BEGIN/END блоков-скобок:
``construct_not_entered``, ``no_transition`` при закрытии пустого блока).

Кейсы с пометкой «ТРЕБУЕТ ОДОБРЕНИЯ» в комментариях фиксируют фактическое
(проверенное прогоном) поведение графа там, где классификация ошибки может
обсуждаться — ожидания в них стоит пересмотреть вместе с разработчиком.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from src.generator.helpers import line_actions
from src.generator.registry import SituationRegistry
from src.generator.utilities import code_snippet_to_registry
from src.helpers.templating import interpolate
from src.helpers.tpg import restore_trace_from_loqi, solve_pipeline_reasoning
from src.helpers.tpg.explanations import (
    ExplanationType,
    collect_explanations_from_trace,
    flatten_explanation_texts,
)
from src.helpers.tpg.loqi_values import LoqiPropertyResolver
from src.model.rules import ConstraintsDeclaration, EffectDeclaration, InterruptionType
from src.model.situation import Action, SemanticValue, TraceAct, Type, TypeKind
from src.tpg_domain import ReasoningResult

FIND_CORRECT_TREE = "findCorrect"
# main.tpg загружается как дерево по умолчанию (normalizeTreeName: "main" -> "");
# отсутствие параметра tree у reasoner-а означает именно его.
CHECK_TREE: str | None = None

MAX_ADVANCE_SOLVES = 80
SOLVE_TIME_LIMIT_SECONDS = 60

# (строка, роль, значения) — выбор действия по роли, см. докстринг модуля.
ValuePatch = tuple[int, str, list[bool]]
# (строка, роль[, имя правила конструкта]) — адрес конкретного действия.
ActionSpec = tuple[int, str] | tuple[int, str, str]
# Сигнатура акта трассы, не зависящая от конкретного pipeline.
TraceSignature = list[tuple[int, str]]

_REFERENCE_CACHE: dict[tuple[str, str, str], TraceSignature] = {}


@dataclass(frozen=True)
class CheckCase:
    """Один сценарий проверки выбора студента.

    ``advance_to``:
      * ``None`` — частичная трасса пуста (P = корневой акт);
      * ``"end"`` — прогнать findCorrect до END всей программы;
      * ``(line, role)`` — прогонять findCorrect, пока P не встанет на это
        действие (``advance_occurrence`` — какая по счёту остановка на нём).
    ``expected_skills`` — допустимые skill вердикта (хотя бы один обязан
    встретиться в трассе проверки); для корректного ответа — засчитанное
    умение и ``expected_correct=True``. ``unexpected_skills`` — skill, которых
    в трассе проверки быть не должно (ошибочное объяснение рядом с верным).

    ``expected_action_appended`` отключается для успешных терминальных
    вердиктов, которые не фиксируют выбранное действие в уже завершённой трассе.

    ``action_occurrence`` / ``advance_action_occurrence`` — индекс кандидата,
    когда на строке несколько действий с одинаковой ролью и конструктом
    (например, две ``func`` разных вызовов одной функции).

    ``value`` — значение ``V``, выбранное вместе с ``A`` (пункт dropdown step-out):
    действие и индекс значения в его цепочке. Без него граф берёт ``NoValue``.
    ``expected_explanation`` — часть RU-объяснения conclude-узла, на котором
    остановилась проверка (различает ветки с одним skill).

    ``student_steps`` — действия ``(адрес, occurrence)``, которые студент выбрал
    до предпрогонки; каждое обязано пройти проверку. Вместе с ними
    ``follows_reference=False`` нужен для действий со свободным порядком
    (``strict_order: false``): трасса законно уходит от эталонного порядка, и
    префикс эталона не проверяется.
    """

    id: str
    language: str
    code: str
    action: ActionSpec
    expected_skills: tuple[str, ...]
    unexpected_skills: tuple[str, ...] = ()
    expected_correct: bool = False
    expected_action_appended: bool = True
    action_occurrence: int = 0
    advance_to: ActionSpec | str | None = None
    advance_occurrence: int = 1
    advance_action_occurrence: int = 0
    value_patches: tuple[ValuePatch, ...] = field(default_factory=tuple)
    value: tuple[ActionSpec, int] | None = None
    expected_explanation: str = ""
    student_steps: tuple[tuple[ActionSpec, int], ...] = ()
    follows_reference: bool = True


# -- Программы-фикстуры --------------------------------------------------------

PLAIN_STATEMENTS = """
x = 1
y = 2
z = 3
"""

IF_SIMPLE = """
if a > b:
    x = 1
y = 2
"""

IF_TWO_BODY_STATEMENTS = """
if a > b:
    x = 1
    y = 2
z = 3
"""

IF_WITH_ELSE = """
if a > b:
    x = 1
else:
    y = 2
z = 3
"""

WHILE_TWO_ITERATIONS = """
i = 0
while i < 2:
    i = i + 1
x = i
y = 0
"""

FUNCTION_CALL = """
def add(a, b):
    return a + b

x = add(1, 2)
y = x
"""

# Метод C.f даёт выбор при входе в вызов f(1): одноимённое определение вне классов и в классе.
CALL_INSIDE_CALL = """
class C:
    def f(self, x):
        return x

def g(x):
    return x

def f(x):
    y = x + 1
    return g(y)

f(1)
"""

TWO_SEQUENTIAL_CALLS = """
def f(x):
    return x + 1

a = f(1)
b = f(2)
"""

CALL_AFTER_STATEMENT = """
def g(x):
    return x * 2

a = 1
x = g(a)
print(x)
"""

NESTED_CALL_AFTER_STATEMENT = """
def f(x):
    x = x + 1
    return g(x)

def g(x):
    return x * 2

y = f(1)
"""

IF_CONDITION_CALL = """
def f(x):
    return x

if f(1):
    y = 2
z = 3
"""

PRINT_CALL = """
def f(x):
    return x

print(f(5))
"""

ASSIGN_CALL = """
def f(x):
    return x + 1

y = f(1)
print(y)
"""

TWO_CALLS_IN_EXPRESSION = """
def f(x):
    return x + 1

y = f(1) + f(2)
print(y)
"""

# Строка 7 отрендеренного кода: f(1) + f(2).
CPP_TWO_CALLS = """
int f(int x) { return x; }
int main() { int y = f(1) + f(2); }
"""

# Строка 11: f(g(1) + g(2)), вызовы в порядке текста: f, g(1), g(2).
CPP_UNORDERED_CALL_ARGUMENT = """
int f(int x) { return x; }
int g(int x) { return x; }
int main() { int y = f(g(1) + g(2)); }
"""

# Строка 7: f(f(1)).
CPP_NESTED_CALL = """
int f(int x) { return x; }
int main() { int y = f(f(1)); }
"""

# Строка 7: f(1) && f(2).
CPP_AND_CALLS = """
int f(int x) { return x; }
int main() { int y = f(1) && f(2); }
"""

# Строка 7: (f(1) + f(2)) + f(3).
CPP_NESTED_GROUPS = """
int f(int x) { return x; }
int main() { int y = (f(1) + f(2)) + f(3); }
"""

# Строка 7: `int a[2];`, строка 8: вызовы f(1) в индексе, f(2), f(3).
CPP_INDEX_ASSIGN = """
int f(int x) { return x; }
int main() {
    int a[2];
    a[f(1)] = f(2) + f(3);
}
"""

NESTED_CALL = """
def f(x):
    return x + 1

y = f(f(1))
print(y)
"""

RETURN_NESTED_CALL = """
def f(x):
    return x + 1

def g(x):
    return f(f(x))

y = g(1)
"""

# Присваивание с вызовом в рекурсии: значения вызова размечены, повторного значения нет.
RECURSION_ASSIGN_ANNOTATED = """
def total(n):
    if n == 0:
        return 0
    s = total(n - 1)  # <! (-, "total(0)") >
    return s + n

r = total(1)  # <! (-, "total(1)") >
print(r)
"""

# Хвостовой вызов-оператор: два выхода подряд из одного места вызова.
TAIL_CALL_ANNOTATED = """
def down(n):
    if n == 0:
        return
    print("n =", n)
    down(n - 1)  # <! (-, "down(1)"), (-, "down(0)") >

down(2)  # <! (-, "down(2)") >
"""

RETURN_COMPOUND_DEAD_CODE = """
def g(x):
    return x + 1

def f(x):
    return g(x)
    y = 5

result = f(1)
"""

# Условие цикла с вызовом раскрывается до самого условия: после тела очередь условия.
WHILE_CALL_CONDITION = """
def count(items):
    i = 0
    while i < len(items):
        i += 1
    print(i)

count([5, 6, 7])
"""

WHILE_CALL_CONDITION_ELSE = """
def find(items):
    i = 0
    while i < len(items):
        i += 1
    else:
        print("end")

find([5, 6])
"""

WHILE_BREAK = """
while flag:
    break
x = 1
"""

# MT генерирует после цикла с else пустую строку: x = 1 - строка 8, y = 2 - строка 9.
NESTED_LOOP_ELSE_BREAK = """
for i in range(2):
    j = 0
    while j < 1:
        j = j + 1
    else:
        break
    x = 1
y = 2
"""

NESTED_IFS = """
if a > b:
    if b > c:
        print(c)
x = 1
"""

FACTORIAL_REPEATED_CALL = """
def factorial(x):
    s = 1
    for i in range(x+1):
        s *= i
    return x


if factorial(5) == 125:
   print("Hello")
print(factorial(5))
"""

FOR_IF_REENTRY = """
for i in range(3):
    if i > 0:
        x = 1
y = 2
"""

# Цепочки на все выполнения условия: цикл factorial - по две итерации в каждом из
# двух вызовов, условие if в цикле истинно на обеих итерациях.
FACTORIAL_REPEATED_CALL_VALUES: tuple[ValuePatch, ...] = (
    (3, "cond", [True, True, False, True, True, False]),
)
FOR_IF_REENTRY_VALUES: tuple[ValuePatch, ...] = ((2, "first_cond", [True, True]),)

CPP_IF_BLOCK = """
int a = 1;
if (a > 0) {
    a = 2;
}
int b = a;
"""

JAVA_IF_BLOCK = """
public class Main {
    static void main(String[] args) {
        int x = 0;
        if (x == 0) {
            x = 1;
        }
        x = 2;
    }
}
"""

FUNCTION_WITH_LOOP = """
def f(x):
    while x > 0:
        x = x - 1
    return x

y = f(1)
z = y
"""

FUNCTION_TWO_STATEMENTS = """
def f(x):
    y = x
    z = y

a = f(1)
b = a
"""

FUNCTION_STATEMENT_AND_RETURN = """
def f(x):
    y = x
    return y

a = f(1)
b = a
"""

CPP_IF_BLOCK_TWO_AFTER = """
int a = 1;
if (a > 0) {
    a = 2;
}
int b = a;
int c = b;
"""

CPP_IF_BLOCK_TWO_STATEMENTS = """
int a = 1;
if (a > 0) {
    a = 2;
    a = 3;
}
int b = a;
"""

CPP_IF_ELSE = """
int a = 1;
if (a > 0) {
    a = 2;
} else {
    a = 3;
}
int b = a;
"""

# case 2 проваливается в case 3; у case 1 и case 3 завершающий break (MT убирает его
# из AST, выход задаёт неявный break - case_exit).
CPP_SWITCH = """
int x = 2;
switch (x) {
    case 1:
        x = 10;
        break;
    case 2:
        x = 20;
    case 3:
        x = 30;
        break;
    default:
        x = 40;
}
int y = x;
"""

# Последняя ветка case без break проваливается в default.
CPP_SWITCH_FALL_INTO_DEFAULT = """
int x = 3;
switch (x) {
    case 1:
        x = 10;
        break;
    case 3:
        x = 30;
    default:
        x = 40;
}
int y = x;
"""

# break внутри match относится к циклу.
PYTHON_MATCH_BREAK = """
for i in range(2):
    match i:
        case 0:
            x = 1
            break
        case _:
            x = 2
y = 3
"""

RECURSION_DEPTH2 = """
def f(n):
    if n > 0:
        f(n - 1)
    print(n)

f(2)
"""

RECURSION_RETURN = """
def f(n):
    if n > 0:
        return f(n - 1)
    return 0

print(f(2))
"""

# Те же фрагменты с аннотациями вызовов: значения null не должны влиять на проверку.
RECURSION_DEPTH2_ANNOTATED = """
def f(n):
    if n > 0:
        f(n - 1)  # <! (-, "f(1)"), (-, "f(0)") >
    print(n)

f(2)  # <! (-, "f(2)") >
"""

RECURSION_RETURN_ANNOTATED = """
def f(n):
    if n > 0:
        return f(n - 1)  # <! (-, "f(1)"), (-, "f(0)") >
    return 0

print(f(2))  # <! (-, "f(2)") >
"""

# Рекурсия: активации одной функции различаются кадрами вызова (TraceAct.inFrame).
# Значения условий расходуются по всей трассе, поэтому патч задаёт их для всех активаций
# подряд; при привязке значений к активации патчи, вероятно, придётся переписать.
RECURSION_VALUES: tuple[ValuePatch, ...] = ((2, "first_cond", [True, True, False]),)

# -- Сценарии ------------------------------------------------------------------

CHECK_CASES: list[Any] = [
    CheckCase(
        id="function_return_before_uncomputed_condition",
        language="python",
        code=RECURSION_ASSIGN_ANNOTATED,
        advance_to=(8, "BEGIN", "func_call_structure"),
        action=(5, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((2, "first_cond", [False, True]),),
    ),
    CheckCase(
        id="recursive_return_before_uncomputed_condition",
        language="python",
        code=RECURSION_ASSIGN_ANNOTATED,
        advance_to=(4, "BEGIN", "func_call_structure"),
        action=(5, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((2, "first_cond", [False, True]),),
    ),
    CheckCase(
        id="function_accepts_uncomputed_condition",
        language="python",
        code=RECURSION_ASSIGN_ANNOTATED,
        advance_to=(8, "BEGIN", "func_call_structure"),
        action=(2, "first_cond"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
        value_patches=((2, "first_cond", [False, True]),),
    ),
    CheckCase(
        id="recursive_call_accepts_uncomputed_condition",
        language="python",
        code=RECURSION_ASSIGN_ANNOTATED,
        advance_to=(4, "BEGIN", "func_call_structure"),
        action=(2, "first_cond"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
        value_patches=((2, "first_cond", [False, True]),),
    ),
    # --- Линейная последовательность операторов (случай 1.x идеи) ---
    CheckCase(
        id="plain_correct_next",
        language="python",
        code=PLAIN_STATEMENTS,
        advance_to=(1, "first"),
        action=(2, "next"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
    ),
    CheckCase(
        # Шаг 2а алгоритма: программа уже полностью вычислена.
        id="plain_everything_evaluated",
        language="python",
        code=PLAIN_STATEMENTS,
        advance_to="end",
        action=(1, "first"),
        expected_correct=True,
        expected_action_appended=False,
        expected_skills=("everything_evaluated",),
    ),
    CheckCase(
        # Возврат к уже выполненному оператору (переход назад по цепочке).
        id="plain_action_already_passed",
        language="python",
        code=PLAIN_STATEMENTS,
        advance_to=(2, "next"),
        action=(1, "first"),
        expected_skills=("passed_action_repeat",),
    ),
    CheckCase(
        # Пропуск оператора между P и A внутри одной цепочки (порядок, 5.2).
        id="plain_actions_order_violated",
        language="python",
        code=PLAIN_STATEMENTS,
        advance_to=(1, "first"),
        action=(3, "next"),
        expected_skills=("actions_in_order",),
    ),
    # --- Условный оператор ---
    # if_branch в Python раскрывает блок с прозрачным BEGIN, поэтому предпрогонка
    # проходит его автоматически: корректный шаг после истинного условия —
    # первый оператор ветки, а повторный выбор самого if_branch — ошибка.
    CheckCase(
        id="if_correct_enter_body",
        language="python",
        code=IF_SIMPLE,
        advance_to=(1, "first_cond"),
        action=(2, "first"),
        expected_skills=("condition_value_selects_next",),
        expected_correct=True,
        value_patches=((1, "first_cond", [True]),),
    ),
    CheckCase(
        # Выбор if_branch, уже пройденного предпрогонкой автоматически:
        # конструкция этого действия сейчас выполняется и не завершена.
        id="if_branch_reselected_after_auto_entry",
        language="python",
        code=IF_SIMPLE,
        advance_to=(1, "first_cond"),
        action=(2, "if_branch"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((1, "first_cond", [True]),),
    ),
    CheckCase(
        # Условие истинно, студент выбирает вход в else-ветку: переход
        # cond -> else_branch (через to_when_absent) существует, но его
        # ограничение condition_value = false не выполняется (3.1 идеи:
        # «не учтено значение условия»). Предпрогонка здесь останавливается
        # на непрозрачном if_branch, поэтому контекст условия сохраняется.
        id="if_condition_value_not_considered",
        language="python",
        code=IF_WITH_ELSE,
        advance_to=(1, "first_cond"),
        action=(4, "else_branch"),
        expected_skills=("condition_value_selects_next",),
        value_patches=((1, "first_cond", [True]),),
    ),
    CheckCase(
        # Условие ложно, студент выбирает вход в true-ветку: предпрогонка уже
        # прозрачно закрыла if по переходу со значением false, и уточнение
        # autoPassedRefinement возвращает первопричину — значение условия.
        id="if_branch_after_false_condition",
        language="python",
        code=IF_SIMPLE,
        advance_to=(1, "first_cond"),
        action=(2, "if_branch"),
        expected_skills=("condition_value_selects_next",),
        value_patches=((1, "first_cond", [False]),),
    ),
    CheckCase(
        # Выход к оператору после if, когда ветка начата, но не завершена
        # (5.3.2.1: конструкт, раскрытый из D_p, должен быть завершён).
        id="if_construct_not_closed",
        language="python",
        code=IF_TWO_BODY_STATEMENTS,
        advance_to=(2, "first"),
        action=(4, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((1, "first_cond", [True]),),
    ),
    # --- Цикл while: повторяющиеся действия и цепочки значений ---
    CheckCase(
        # Второе вычисление условия после тела — корректный повтор действия
        # с неиспользованным значением в цепочке.
        id="while_correct_second_condition",
        language="python",
        code=WHILE_TWO_ITERATIONS,
        advance_to=(3, "first"),
        action=(2, "cond"),
        expected_skills=("passed_action_repeat",),
        expected_correct=True,
        value_patches=((2, "cond", [True, True, False]),),
    ),
    CheckCase(
        # Немедленный повтор условия: предпрогонка по истинному значению уже
        # вошла в тело цикла — уточнение autoPassedRefinement объясняет ошибку
        # через значение условия (выполнение уже пошло по другому пути).
        id="while_premature_condition_repeat",
        language="python",
        code=WHILE_TWO_ITERATIONS,
        advance_to=(2, "cond"),
        action=(2, "cond"),
        expected_skills=("condition_value_selects_next",),
        value_patches=((2, "cond", [True, True, False]),),
    ),
    CheckCase(
        # Шаг 2б алгоритма: у действия не осталось неиспользованных значений
        # (цикл уже завершился, все значения условия израсходованы).
        id="while_action_cannot_repeat",
        language="python",
        code=WHILE_TWO_ITERATIONS,
        advance_to=(4, "next"),
        action=(2, "cond"),
        expected_skills=("passed_action_repeat",),
        value_patches=((2, "cond", [True, True, False]),),
    ),
    # --- Функции (3.2 идеи) ---
    CheckCase(
        # Действие внутри функции, вызов которой ещё не выполнялся.
        id="function_not_entered",
        language="python",
        code=FUNCTION_CALL,
        advance_to=None,
        action=(2, "first"),
        expected_skills=("function_body_runs_on_call",),
    ),
    CheckCase(
        # Вход в вызов — первый шаг оператора с вызовом: конструкт вызова помечен
        # preorder и раскрывается раньше породившего его действия, поэтому
        # предпрогонка останавливается перед непрозрачным BEGIN, не добавляя его.
        id="function_begin_is_first_step",
        language="python",
        code=FUNCTION_CALL,
        advance_to=None,
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # Оператор с вызовом выполняется ПОСЛЕ завершения вызова (preorder):
        # отложенное действие берётся из unfoldedFrom BEGIN-акта вызова.
        id="function_statement_after_call_exit",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    CheckCase(
        # Тот же оператор до завершения вызова выбрать нельзя: раскрытая им
        # конструкция (вызов) ещё выполняется.
        id="function_statement_before_call_exit",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "BEGIN", "func_call_structure"),
        action=(5, "first"),
        expected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # Корректный шаг после начала вызова — первый оператор тела функции:
        # переход func и BEGIN тела предпрогонка проходит автоматически
        # (согласовано с эталонными остановками findCorrect).
        id="function_correct_body",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "BEGIN", "func_call_structure"),
        action=(2, "first"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
    ),
    CheckCase(
        # Выбор действия func, уже пройденного предпрогонкой автоматически:
        # конструкция вызова сейчас выполняется и не завершена.
        id="function_func_after_auto_entry",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "BEGIN", "func_call_structure"),
        action=(5, "func"),
        expected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # При входе в f(1) выбор функции f, а не метода C.f, засчитывает поиск определения.
        id="call_entry_confirms_definition_choice",
        language="python",
        code=CALL_INSIDE_CALL,
        advance_to=(13, "BEGIN", "func_call_structure"),
        action=(9, "first"),
        expected_skills=("method_found_in_receiver_hierarchy",),
        expected_correct=True,
    ),
    CheckCase(
        # Определение выбирается только при входе в вызов: после шага внутри f
        # действие ещё не вызванной g объясняется отсутствием вызова.
        id="uncalled_function_after_step_in_call",
        language="python",
        code=CALL_INSIDE_CALL,
        advance_to=(9, "first"),
        action=(5, "first"),
        expected_skills=("function_body_runs_on_call",),
        unexpected_skills=("method_found_in_receiver_hierarchy",),
    ),
    CheckCase(
        # Обычный шаг внутри вызова не засчитывает повторно выбор определения.
        id="step_in_call_does_not_confirm_definition_choice",
        language="python",
        code=CALL_INSIDE_CALL,
        advance_to=(9, "first"),
        action=(10, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        unexpected_skills=("method_found_in_receiver_hierarchy",),
        expected_correct=True,
    ),
    CheckCase(
        # Корректное завершение вызова (выход из функции через END вызова).
        # Пересекает границу функции: роль P на уровнях вне тела разрешается
        # через конструкт определения функции + ослабляющий критерий
        # actAlreadyCurrent (проверено прогоном — работает).
        id="function_correct_exit_call",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(2, "first"),
        action=(5, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    CheckCase(
        # Первое действие тела после входа в вызов засчитывает правило «тело выполняется при вызове».
        id="function_body_entry_credits_call_rule",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "BEGIN", "func_call_structure"),
        action=(2, "first"),
        expected_skills=("function_body_runs_on_call",),
        expected_correct=True,
    ),
    CheckCase(
        # Выход из вызова после завершения тела засчитывает правило «тело не продолжается после выхода».
        id="function_exit_credits_finished_body",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(2, "first"),
        action=(5, "END", "func_call_structure"),
        expected_skills=("function_not_resumed_after_exit",),
        expected_correct=True,
    ),
    CheckCase(
        # Действие внутри функции, из которой уже вышли.
        id="function_already_exited",
        language="python",
        code=FUNCTION_CALL,
        advance_to=(5, "END", "func_call_structure"),
        action=(2, "first"),
        expected_skills=("function_not_resumed_after_exit",),
    ),
    CheckCase(
        # Повторный вызов той же функции: после BEGIN второго вызова тело
        # снова доступно (повторные активации тела, поиск «в рамках акта E»).
        id="function_second_call_enter",
        language="python",
        code=TWO_SEQUENTIAL_CALLS,
        advance_to=(6, "BEGIN", "func_call_structure"),
        action=(2, "first"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
    ),
    CheckCase(
        # Между вызовами тело функции закрыто — вход без нового вызова невозможен.
        id="function_exited_between_calls",
        language="python",
        code=TWO_SEQUENTIAL_CALLS,
        advance_to=(5, "END", "func_call_structure"),
        action=(2, "first"),
        expected_skills=("function_not_resumed_after_exit",),
    ),
    CheckCase(
        # Выход из вызова, стоящего не первым оператором блока: роль P на уровне
        # вызывающего блока берётся по стеку вызовов, а не BEGIN блока.
        id="function_exit_call_after_statement",
        language="python",
        code=CALL_AFTER_STATEMENT,
        advance_to=(2, "first"),
        action=(6, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    CheckCase(
        # То же для вложенного вызова: g вызывается вторым оператором тела f.
        id="function_exit_nested_call_after_statement",
        language="python",
        code=NESTED_CALL_AFTER_STATEMENT,
        advance_to=(7, "first"),
        action=(3, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    # --- Вызов внутри условия (preorder) ---
    CheckCase(
        # Условие с вызовом вычисляется ПОСЛЕ возврата из вызова: отложенное
        # действие first_cond берётся из unfoldedFrom BEGIN-акта вызова.
        id="condition_call_correct_after_exit",
        language="python",
        code=IF_CONDITION_CALL,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "first_cond"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    CheckCase(
        # До завершения вызова условие вычислить нельзя.
        id="condition_call_before_exit",
        language="python",
        code=IF_CONDITION_CALL,
        advance_to=(5, "BEGIN", "func_call_structure"),
        action=(5, "first_cond"),
        expected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # Вход в вызов внутри условия — первый шаг конструкции ветвления.
        id="condition_call_begin_is_first_step",
        language="python",
        code=IF_CONDITION_CALL,
        advance_to=None,
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # Вызов внутри print: вложенные inline-конструкты (оператор и print_values)
        # оба несут content с ast_id вызова. Источник раскрытия — действие
        # открытого конструкта оператора, а не неоднозначный поиск по ast_id.
        id="print_call_begin_is_first_step",
        language="python",
        code=PRINT_CALL,
        advance_to=None,
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # После выхода из вызова в print оператор выполняется по отложенному
        # действию, записанному в unfoldedFrom BEGIN-акта вызова.
        id="print_call_statement_after_call_exit",
        language="python",
        code=PRINT_CALL,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    # --- вызовы внутри оператора: плоские content самого внешнего inline.compound ---
    CheckCase(
        # Оператор с вызовом уже выполнен: повторно войти в его вызов нельзя.
        id="assign_call_begin_after_statement_is_error",
        language="python",
        code=ASSIGN_CALL,
        advance_to=(5, "first"),
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("passed_action_repeat",),
    ),
    CheckCase(
        # После выхода из f(1) в выражении следующим начинается f(2).
        id="second_call_in_expression_after_first_exit",
        language="python",
        code=TWO_CALLS_IN_EXPRESSION,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # Повторно начать только что завершённый вызов f(1) нельзя.
        id="first_call_in_expression_not_repeated_after_exit",
        language="python",
        code=TWO_CALLS_IN_EXPRESSION,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("passed_action_repeat",),
    ),
    CheckCase(
        # Вызов в аргументе выполняется раньше внешнего вызова.
        id="nested_call_argument_begins_first",
        language="python",
        code=NESTED_CALL,
        advance_to=None,
        action=(5, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # После выхода из вызова в аргументе начинается внешний вызов.
        id="outer_call_begins_after_argument_call_exit",
        language="python",
        code=NESTED_CALL,
        advance_to=(5, "END", "func_call_structure"),
        advance_action_occurrence=1,
        action=(5, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    # --- C++: порядок вызовов в выражении ---
    CheckCase(
        # f(f(1)) не становится группой свободного порядка: аргумент раньше вызова.
        id="cpp_nested_call_argument_begins_first",
        language="c++",
        code=CPP_NESTED_CALL,
        action=(7, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        id="cpp_nested_outer_call_before_argument",
        language="c++",
        code=CPP_NESTED_CALL,
        action=(7, "BEGIN", "func_call_structure"),
        expected_skills=("actions_in_order",),
    ),
    CheckCase(
        # Операнды + не упорядочены; эталон (подсказка) начинает с левого.
        id="cpp_unordered_left_operand_first",
        language="c++",
        code=CPP_TWO_CALLS,
        action=(7, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        id="cpp_unordered_right_operand_first",
        language="c++",
        code=CPP_TWO_CALLS,
        action=(7, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        follows_reference=False,
    ),
    CheckCase(
        id="cpp_unordered_left_after_right",
        language="c++",
        code=CPP_TWO_CALLS,
        student_steps=(((7, "BEGIN", "func_call_structure"), 1),),
        advance_to=(7, "END", "func_call_structure"),
        advance_action_occurrence=1,
        action=(7, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        follows_reference=False,
    ),
    CheckCase(
        # Свободный порядок не разрешает повтор уже выполненного вызова.
        id="cpp_unordered_right_not_repeated",
        language="c++",
        code=CPP_TWO_CALLS,
        student_steps=(((7, "BEGIN", "func_call_structure"), 1),),
        advance_to=(7, "END", "func_call_structure"),
        advance_action_occurrence=1,
        action=(7, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("passed_action_repeat",),
        follows_reference=False,
    ),
    CheckCase(
        # Группа в аргументе вызова: её операнды не упорядочены...
        id="cpp_unordered_call_argument_right_first",
        language="c++",
        code=CPP_UNORDERED_CALL_ARGUMENT,
        action=(11, "BEGIN", "func_call_structure"),
        action_occurrence=2,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        follows_reference=False,
    ),
    CheckCase(
        # ...но сам вызов ждёт весь аргумент.
        id="cpp_unordered_call_argument_outer_first",
        language="c++",
        code=CPP_UNORDERED_CALL_ARGUMENT,
        action=(11, "BEGIN", "func_call_structure"),
        expected_skills=("actions_in_order",),
    ),
    CheckCase(
        # В C++ правая часть присваивания вычисляется раньше индекса левой.
        id="cpp_index_call_before_rhs",
        language="c++",
        code=CPP_INDEX_ASSIGN,
        advance_to=(7, "first"),
        action=(8, "BEGIN", "func_call_structure"),
        expected_skills=("actions_in_order",),
    ),
    CheckCase(
        # Внутри правой части порядок свободный: f(3) раньше f(2).
        id="cpp_rhs_last_operand_first",
        language="c++",
        code=CPP_INDEX_ASSIGN,
        advance_to=(7, "first"),
        action=(8, "BEGIN", "func_call_structure"),
        action_occurrence=2,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        follows_reference=False,
    ),
    CheckCase(
        # То же в return: вызов в аргументе выполняется раньше внешнего вызова.
        id="return_nested_call_argument_begins_first",
        language="python",
        code=RETURN_NESTED_CALL,
        advance_to=(9, "BEGIN", "func_call_structure"),
        action=(6, "BEGIN", "func_call_structure"),
        action_occurrence=1,
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        id="return_outer_call_begins_after_argument_call_exit",
        language="python",
        code=RETURN_NESTED_CALL,
        advance_to=(6, "END", "func_call_structure"),
        advance_action_occurrence=1,
        action=(6, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
    ),
    CheckCase(
        # return до вложенных в него вызовов: раскрытие названо так же, как сам return,
        # поэтому объяснение говорит о вызовах внутри него, а не о незавершённом return.
        id="return_before_its_calls",
        language="python",
        code=RETURN_NESTED_CALL,
        advance_to=(9, "BEGIN", "func_call_structure"),
        action=(6, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_explanation="выполняются раньше самого этого действия",
    ),
    CheckCase(
        # Оператор с вызовом рекурсии уже выполнен: ошибка вместо исчерпанной цепочки значений.
        id="recursion_assign_call_begin_after_statement_is_error",
        language="python",
        code=RECURSION_ASSIGN_ANNOTATED,
        advance_to=(4, "next"),
        action=(4, "BEGIN", "func_call_structure"),
        expected_skills=("passed_action_repeat",),
        value_patches=((2, "first_cond", [False, True]),),
    ),
    CheckCase(
        # Вызов в присваивании завершился, а акт самого присваивания ещё не записан:
        # возврат к предыдущему оператору — повтор пройденного действия, а не общий отказ.
        id="previous_statement_after_call_in_assignment_returned",
        language="python",
        code="""
def f(n):
    return n

x = 1
r = f(x)
print(r)
""",
        advance_to=(6, "END", "func_call_structure"),
        action=(5, "first"),
        expected_skills=("passed_action_repeat",),
        unexpected_skills=("actions_in_order",),
    ),
    CheckCase(
        # Второй выход подряд из хвостового вызова берёт следующее значение (down(1)).
        id="tail_call_second_exit_takes_next_value",
        language="python",
        code=TAIL_CALL_ANNOTATED,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "END", "func_call_structure"),
        value=((5, "END", "func_call_structure"), 1),
        expected_skills=("call_return_matches_activation",),
        expected_correct=True,
        value_patches=((2, "first_cond", [False, False, True]),),
    ),
    CheckCase(
        # Значение первого выхода (down(0)) уже израсходовано.
        id="tail_call_second_exit_rejects_used_value",
        language="python",
        code=TAIL_CALL_ANNOTATED,
        advance_to=(5, "END", "func_call_structure"),
        action=(5, "END", "func_call_structure"),
        value=((5, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="уже завершился",
        value_patches=((2, "first_cond", [False, False, True]),),
    ),
    # --- условие цикла с вызовом: акт условия прошлой итерации не заменяет текущее ---
    CheckCase(
        # Следующее значение условия true, но само условие ещё не вычислено.
        id="while_call_condition_body_not_repeated_before_condition",
        language="python",
        code=WHILE_CALL_CONDITION,
        advance_to=(4, "first"),
        action=(4, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((3, "cond", [True, True, True, False]),),
    ),
    CheckCase(
        id="while_call_condition_else_not_before_condition",
        language="python",
        code=WHILE_CALL_CONDITION_ELSE,
        advance_to=(4, "first"),
        advance_occurrence=2,
        action=(6, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((3, "cond", [True, True, False]),),
    ),
    CheckCase(
        # Условие после тела — верный шаг.
        id="while_call_condition_after_body",
        language="python",
        code=WHILE_CALL_CONDITION,
        advance_to=(4, "first"),
        action=(3, "cond"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
        value_patches=((3, "cond", [True, True, True, False]),),
    ),
    # --- return с вызовом (preorder): прерывание начинается на самом return ---
    CheckCase(
        # Сам оператор return выполняется после завершения вложенного вызова.
        id="return_compound_correct_after_call_exit",
        language="python",
        code=RETURN_COMPOUND_DEAD_CODE,
        advance_to=(6, "END", "func_call_structure"),
        action=(6, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
    ),
    CheckCase(
        # Код после return недостижим: прерывание, начатое оператором return,
        # уже вывело выполнение из тела функции.
        id="return_compound_dead_code",
        language="python",
        code=RETURN_COMPOUND_DEAD_CODE,
        advance_to=(6, "first"),
        action=(7, "next"),
        expected_skills=("interruption_exits_constructs",),
    ),
    # --- Прерывания ---
    CheckCase(
        # После break студент снова выбирает условие цикла (3.2 идеи):
        # предпрогонка принудительно (актами END без перехода) вывела
        # выполнение из цикла, и уточнение autoPassedRefinement возвращает
        # первопричину — не учтено прерывание.
        id="break_condition_after_break",
        language="python",
        code=WHILE_BREAK,
        advance_to=(2, "first"),
        action=(1, "cond"),
        expected_skills=("interruption_exits_constructs",),
        value_patches=((1, "cond", [True]),),
    ),
    CheckCase(
        # break в else вложенного цикла выводит и из внешнего цикла: оператор
        # после вложенного цикла не выполняется.
        id="loop_else_break_skips_outer_body",
        language="python",
        code=NESTED_LOOP_ELSE_BREAK,
        advance_to=(6, "first"),
        action=(8, "next"),
        expected_skills=("interruption_exits_constructs",),
        value_patches=((3, "cond", [True, False]),),
    ),
    # --- Вложенные условия (пример из идеи, «конструкты вложены друг в друга») ---
    CheckCase(
        # После истинного внутреннего условия следующий шаг — оператор
        # внутренней ветки (вход в ветку предпрогонка проходит автоматически).
        id="nested_if_correct_inner_body",
        language="python",
        code=NESTED_IFS,
        advance_to=(2, "first_cond"),
        action=(3, "first"),
        expected_skills=("condition_value_selects_next",),
        expected_correct=True,
        value_patches=(
            (1, "first_cond", [True]),
            (2, "first_cond", [True]),
        ),
    ),
    CheckCase(
        # Прыжок вглубь через невыполненное внутреннее условие: на одном из
        # уровней иерархии пропущено обязательное действие. Точный skill
        # зависит от прозрачности if_branch — допущены все ошибки «пропуска».
        id="nested_if_skip_inner_condition",
        language="python",
        code=NESTED_IFS,
        advance_to=(1, "first_cond"),
        action=(3, "first"),
        expected_skills=(
            "containing_action_before_inner",
            "actions_in_order",
            "construct_entered_before_inner",
        ),
        value_patches=(
            (1, "first_cond", [True]),
            (2, "first_cond", [True]),
        ),
    ),
    # --- Повторный вход в конструкт: цепочки заданы на все выполнения ---
    pytest.param(
        CheckCase(
            # Во втором вызове тело функции снова доступно с первого оператора.
            id="function_repeated_call_body",
            language="python",
            code=FACTORIAL_REPEATED_CALL,
            advance_to=(10, "BEGIN", "func_call_structure"),
            action=(2, "first"),
            expected_skills=("actions_in_order",),
            expected_correct=True,
            value_patches=FACTORIAL_REPEATED_CALL_VALUES,
        ),
        id="function_repeated_call_body",
    ),
    pytest.param(
        CheckCase(
            # Условие цикла во втором вызове.
            id="function_repeated_call_loop_condition",
            language="python",
            code=FACTORIAL_REPEATED_CALL,
            advance_to=(3, "init"),
            advance_occurrence=2,
            action=(3, "cond"),
            expected_skills=("actions_in_order",),
            expected_correct=True,
            value_patches=FACTORIAL_REPEATED_CALL_VALUES,
        ),
        id="function_repeated_call_loop_condition",
    ),
    pytest.param(
        CheckCase(
            # Выход из второго вызова после return: вызов стоит не первым оператором
            # глобального блока, роль P на этом уровне берётся по стеку вызовов.
            id="function_repeated_call_exit",
            language="python",
            code=FACTORIAL_REPEATED_CALL,
            advance_to=(5, "next"),
            advance_occurrence=2,
            action=(10, "END", "func_call_structure"),
            expected_skills=("inner_construct_finished_before_next",),
            expected_correct=True,
            value_patches=FACTORIAL_REPEATED_CALL_VALUES,
        ),
        id="function_repeated_call_exit",
    ),
    pytest.param(
        CheckCase(
            # Условие вложенного if на второй итерации тела цикла.
            id="loop_reentry_if_condition",
            language="python",
            code=FOR_IF_REENTRY,
            advance_to=(1, "cond"),
            advance_occurrence=2,
            action=(2, "first_cond"),
            expected_skills=("actions_in_order",),
            expected_correct=True,
            value_patches=FOR_IF_REENTRY_VALUES,
        ),
        id="loop_reentry_if_condition",
    ),
    # --- C++: непрозрачные скобки блоков ---
    CheckCase(
        # Прыжок в тело ветки мимо if_branch и открытия блока `{`
        # (BEGIN блока непрозрачен в C++).
        id="cpp_construct_not_entered",
        language="c++",
        code=CPP_IF_BLOCK,
        advance_to=(2, "first_cond"),
        action=(4, "first"),
        expected_skills=("construct_entered_before_inner", "containing_action_before_inner"),
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # Закрыть блок сразу после открытия, не выполнив тело: перехода
        # BEGIN -> END в непустом блоке нет.
        id="cpp_no_transition_close_empty",
        language="c++",
        code=CPP_IF_BLOCK,
        advance_to=(3, "BEGIN", "block_structure"),
        action=(3, "END", "block_structure"),
        expected_skills=("actions_in_order",),
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # Уйти к оператору после if, не закрыв блок `}`.
        id="cpp_construct_not_closed",
        language="c++",
        code=CPP_IF_BLOCK,
        advance_to=(4, "first"),
        action=(6, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((2, "first_cond", [True]),),
    ),
    # --- Java: та же семантика скобок + процедурная точка входа ---
    CheckCase(
        # После истинного условия прозрачный if_branch проходится автоматически,
        # а непрозрачный BEGIN блока остаётся шагом студента.
        id="java_correct_branch_begin",
        language="java",
        code=JAVA_IF_BLOCK,
        advance_to=(2, "first_cond"),
        action=(2, "BEGIN", "block_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # Прыжок в тело ветки мимо `{`.
        id="java_construct_not_entered",
        language="java",
        code=JAVA_IF_BLOCK,
        advance_to=(2, "first_cond"),
        action=(3, "first"),
        expected_skills=("construct_entered_before_inner", "containing_action_before_inner"),
        value_patches=((2, "first_cond", [True]),),
    ),
    # --- switch: fallthrough и break (в т.ч. неявный, после basic-ветки) ---
    CheckCase(
        # Ветка case 2 без break проваливается в case 3, не проверяя его значение.
        id="switch_fallthrough_correct",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(8, "first"),
        action=(10, "first"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # После case 3 - неявный break: выход из switch к следующему оператору.
        id="switch_exit_after_break_correct",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(10, "first"),
        action=(16, "next"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Ветка case 1 заканчивается break: тело case 2 уже не выполняется.
        id="switch_no_fallthrough_after_break",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(5, "first"),
        action=(8, "first"),
        expected_skills=("interruption_exits_constructs",),
        value_patches=((4, "first_case", [True]),),
    ),
    CheckCase(
        # Ветка case 2 без break: выход из switch мимо case 3 - ошибка.
        id="switch_fallthrough_skipped",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(8, "first"),
        action=(16, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Fallthrough из последней ветки case в default: переход case_branch -> default_branch
        # задан только запасной целью (to_when_absent), а ветки case в конструкте есть.
        id="switch_fallthrough_into_default_correct",
        language="c++",
        code=CPP_SWITCH_FALL_INTO_DEFAULT,
        advance_to=(8, "first"),
        action=(10, "first"),
        expected_skills=("actions_in_order",),
        expected_correct=True,
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Ветка case 3 открыта, но не выполнена: в default переходить рано, хотя после
        # case 3 выполнение туда провалится. Ошибка не должна утверждать, что выполняется
        # только одна из веток: default - запасная цель перехода case_branch -> case_branch.
        id="switch_fallthrough_into_default_body_skipped",
        language="c++",
        code=CPP_SWITCH_FALL_INTO_DEFAULT,
        advance_to=(7, "next_case"),
        action=(10, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        unexpected_skills=("alternative_single_branch",),
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Ни одно значение не совпало: default тоже достигается запасной целью
        # перехода next_case -> next_case.
        id="switch_default_after_false_cases_correct",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(9, "next_case"),
        action=(13, "first"),
        expected_skills=("condition_value_selects_next",),
        expected_correct=True,
        value_patches=(
            (4, "first_case", [False]),
            (7, "next_case", [False]),
            (9, "next_case", [False]),
        ),
    ),
    CheckCase(
        # Значение case 2 совпало, а студент переходит в default.
        id="switch_default_after_true_case",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(7, "next_case"),
        action=(13, "first"),
        # Совпавшую ветку предпрогонка уже открыла (её BEGIN прозрачен), как у
        # if_branch_reselected_after_auto_entry: ошибка - ветка не завершена.
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Ветка case 2 открыта, но её тело не выполнено: в case 3 переходить рано,
        # хотя после case 2 выполнение туда провалится.
        id="switch_fallthrough_body_skipped",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(7, "next_case"),
        action=(10, "first"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((4, "first_case", [False]), (7, "next_case", [True])),
    ),
    CheckCase(
        # Значения case сравниваются по порядку: после ложного case 1 нельзя
        # перейти сразу к case 3.
        id="switch_case_values_in_order",
        language="c++",
        code=CPP_SWITCH,
        advance_to=(4, "first_case"),
        action=(9, "next_case"),
        expected_skills=("alternative_conditions_in_order",),
        value_patches=((4, "first_case", [False]),),
    ),
    CheckCase(
        # break в ветке match выходит из цикла: следующий шаг - оператор после цикла.
        id="python_match_break_exits_loop",
        language="python",
        code=PYTHON_MATCH_BREAK,
        advance_to=(5, "next"),
        action=(8, "next"),
        expected_skills=("interruption_exits_constructs", "actions_in_order"),
        expected_correct=True,
        value_patches=((1, "cond", [True, True, False]), (3, "first_case", [True])),
    ),
    # --- Порядок и агрегация критериев: первопричина вместо побочного диагноза ---
    CheckCase(
        # Условие цикла внутри уже завершённой функции: значения израсходованы,
        # но первопричина — выход из функции (шаг 3.1 проверяется до шага 2б).
        id="function_exited_condition_values_used",
        language="python",
        code=FUNCTION_WITH_LOOP,
        advance_to=(7, "END", "func_call_structure"),
        action=(2, "cond"),
        expected_skills=("function_not_resumed_after_exit",),
        value_patches=((2, "cond", [True, False]),),
    ),
    CheckCase(
        # Тело функции завершилось естественно (без return): это не уход
        # по значению условия, а выход из функции.
        id="function_natural_end_body_action",
        language="python",
        code=FUNCTION_TWO_STATEMENTS,
        advance_to=(3, "next"),
        action=(2, "first"),
        expected_skills=("function_not_resumed_after_exit",),
    ),
    CheckCase(
        # Выход из функции по return по-прежнему объясняется прерыванием
        # (уточнение autoPassedRefinement проверяется раньше шага 3.1).
        id="function_return_body_action",
        language="python",
        code=FUNCTION_STATEMENT_AND_RETURN,
        advance_to=(3, "next"),
        action=(2, "first"),
        expected_skills=("interruption_exits_constructs",),
    ),
    CheckCase(
        # Возврат к первому оператору тела после второго: тело завершилось
        # естественно, значение условия здесь ни при чём.
        id="if_body_statement_already_passed",
        language="python",
        code=IF_TWO_BODY_STATEMENTS,
        advance_to=(3, "next"),
        action=(2, "first"),
        expected_skills=("passed_action_repeat",),
        value_patches=((1, "first_cond", [True]),),
    ),
    CheckCase(
        # Возврат к уже выполненному оператору, пока идёт вызов из более
        # позднего оператора: акта этого оператора в трассе ещё нет.
        # Незавершённость вызова к возврату назад не относится и не сообщается.
        id="back_to_statement_during_call",
        language="python",
        code=CALL_AFTER_STATEMENT,
        advance_to=(2, "first"),
        action=(5, "first"),
        expected_skills=("passed_action_repeat",),
        unexpected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # То же внутри вызывающей функции при вложенном вызове.
        id="back_in_caller_body_during_nested_call",
        language="python",
        code=NESTED_CALL_AFTER_STATEMENT,
        advance_to=(7, "first"),
        action=(2, "first"),
        expected_skills=("passed_action_repeat",),
        unexpected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # Повтор оператора перед оператором с вызовом: предпрогонка уже начала раскрытие
        # следующего оператора, но это не вход в другую ветвь программы.
        id="statement_repeated_before_call_statement",
        language="python",
        code=CALL_AFTER_STATEMENT,
        advance_to=(5, "first"),
        action=(5, "first"),
        expected_skills=("passed_action_repeat",),
        unexpected_skills=("inner_construct_finished_before_next",),
    ),
    CheckCase(
        # Не закрыт `}` и пропущен оператор: агрегация AND сообщает обе ошибки
        # (раньше незакрытый блок скрывался ошибкой порядка).
        id="cpp_unclosed_block_and_skipped_statement",
        language="c++",
        code=CPP_IF_BLOCK_TWO_AFTER,
        advance_to=(4, "first"),
        action=(7, "next"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # Из условия сразу во второй оператор блока: не открыт `{` и пропущен
        # первый оператор. Вход в конструкт — отдельная ветвь агрегации AND,
        # поэтому сообщаются обе ошибки.
        id="cpp_second_block_statement_from_condition",
        language="c++",
        code=CPP_IF_BLOCK_TWO_STATEMENTS,
        advance_to=(2, "first_cond"),
        action=(5, "next"),
        expected_skills=("actions_in_order",),
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # Оператор ветви else из блока if: другую ветвь исключило значение
        # условия, это не «пропуск впереди стоящих действий».
        id="cpp_else_statement_from_if_block",
        language="c++",
        code=CPP_IF_ELSE,
        advance_to=(4, "first"),
        action=(8, "first"),
        expected_skills=("alternative_single_branch",),
        value_patches=((2, "first_cond", [True]),),
    ),
    CheckCase(
        # То же для открытия блока else.
        id="cpp_else_begin_from_if_block",
        language="c++",
        code=CPP_IF_ELSE,
        advance_to=(4, "first"),
        action=(7, "BEGIN", "block_structure"),
        expected_skills=("alternative_single_branch",),
        value_patches=((2, "first_cond", [True]),),
    ),
    # --- Рекурсия ---
    CheckCase(
        # Рекурсивный вызов из тела f: вызов лежит в теле той же функции,
        # связь «вызов -> тело функции» не должна считать, что он уже идёт.
        id="recursion_call_entered",
        language="python",
        code=RECURSION_DEPTH2,
        advance_to=(2, "first_cond"),
        action=(3, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Второй рекурсивный вызов (из активации f(1)): тот же конструкт
        # вызова уже выполняется во внешней активации f(2).
        id="recursion_second_call_entered",
        language="python",
        code=RECURSION_DEPTH2,
        advance_to=(2, "first_cond"),
        advance_occurrence=2,
        action=(3, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # После print самой вложенной активации f(0) выполнение возвращается
        # в активацию f(1): завершается её рекурсивный вызов.
        id="recursion_return_to_outer_activation",
        language="python",
        code=RECURSION_DEPTH2,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Оттуда же сразу к завершению внешнего вызова f(2) нельзя: активации
        # f(1) и f(2) ещё выполняются.
        id="recursion_outer_call_end_too_early",
        language="python",
        code=RECURSION_DEPTH2,
        advance_to=(4, "next"),
        action=(7, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Выход из рекурсии по return: прерывание снимается на вызове
        # своей активации, завершается рекурсивный вызов активации f(1).
        id="recursion_return_statement_to_outer_activation",
        language="python",
        code=RECURSION_RETURN,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    # --- Аннотации вызовов (значения null) ---
    CheckCase(
        id="annotated_recursion_second_call_entered",
        language="python",
        code=RECURSION_DEPTH2_ANNOTATED,
        advance_to=(2, "first_cond"),
        advance_occurrence=2,
        action=(3, "BEGIN", "func_call_structure"),
        expected_skills=("construct_entered_before_inner",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="annotated_recursion_return_to_outer_activation",
        language="python",
        code=RECURSION_DEPTH2_ANNOTATED,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="annotated_recursion_outer_call_end_too_early",
        language="python",
        code=RECURSION_DEPTH2_ANNOTATED,
        advance_to=(4, "next"),
        action=(7, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="annotated_recursion_return_statement_to_outer_activation",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        expected_skills=("inner_construct_finished_before_next",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Выход из вызова вместе с выбранным значением текущей активации f(0).
        id="call_return_value_current_activation",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        value=((3, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_correct=True,
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Выбран внешний вызов f(2), начатый в другом месте вызова.
        id="call_return_value_outer_activation",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        value=((7, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="ещё не выполнено до конца",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        # Второй выход из того же места вызова (f(1)) с значением уже завершённого f(0).
        id="call_return_value_finished_activation",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(3, "first"),
        action=(3, "END", "func_call_structure"),
        value=((3, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="уже завершился",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_premature_value_at_own_site",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(7, "END", "func_call_structure"),
        value=((7, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="ещё не выполнено до конца",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_ready_value_at_wrong_site",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(7, "END", "func_call_structure"),
        value=((3, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="местом начала вызова <code>${V}</code>",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_used_value_at_wrong_site",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(3, "END", "func_call_structure"),
        action=(7, "END", "func_call_structure"),
        value=((3, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="уже завершился",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_value_before_call_start",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        action=(7, "END", "func_call_structure"),
        value=((7, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="ещё не выполнено до конца",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_value_before_body_finished",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(2, "first_cond"),
        action=(7, "END", "func_call_structure"),
        value=((7, "END", "func_call_structure"), 0),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="ещё не выполнено до конца",
        value_patches=RECURSION_VALUES,
    ),
    CheckCase(
        id="call_return_outer_value_at_same_recursive_site",
        language="python",
        code=RECURSION_RETURN_ANNOTATED,
        advance_to=(4, "next"),
        action=(3, "END", "func_call_structure"),
        value=((3, "END", "func_call_structure"), 1),
        expected_skills=("call_return_matches_activation",),
        expected_explanation="ещё не выполнено до конца",
        value_patches=RECURSION_VALUES,
    ),
]


def _case_params() -> list[Any]:
    params: list[Any] = []
    for case in CHECK_CASES:
        if isinstance(case, CheckCase):
            params.append(pytest.param(case, id=case.id))
        else:
            params.append(case)
    return params


# -- Тест ----------------------------------------------------------------------


@pytest.mark.parametrize("case", _case_params())
def test_check_tree(tmp_path: Path, case: CheckCase) -> None:
    reference = _reference_trace_signature(case, tmp_path)

    registry = _build_registry(case.code, language=case.language)
    _apply_value_patches(registry, case.value_patches)
    _advance_partial_trace(tmp_path, registry, case)

    action = _spec_action(registry, case.action, occurrence=case.action_occurrence)
    before_signature = _trace_signature(registry)
    registry.variables["A"] = action
    if case.value is not None:
        value_spec, value_index = case.value
        registry.variables["V"] = _spec_action(registry, value_spec).values[value_index]

    result = _run_check(tmp_path, registry)

    skills = _extract_skills(result)
    assert not result.exceptions, (
        f"check tree raised reasoner exceptions {result.exceptions}; "
        f"skills={skills}\n{_trace_tail(result)}"
    )

    assert set(case.expected_skills) & set(skills), (
        f"expected one of {case.expected_skills}, got {skills}\n{_trace_tail(result)}"
    )
    assert not set(case.unexpected_skills) & set(skills), (
        f"unexpected skills {case.unexpected_skills} in {skills}\n{_trace_tail(result)}"
    )

    if case.expected_explanation:
        explanations = [
            str(entry.value)
            for entry in (result.final_node.metadata if result.final_node else [])
            if entry.name == "explanation" and entry.loc_code == "RU"
        ]
        assert any(case.expected_explanation in text for text in explanations), (
            f"expected explanation with {case.expected_explanation!r}, got {explanations}"
        )

    if case.expected_correct:
        assert result.result is True, (
            f"expected correct verdict, got {result.result}; skills={skills}\n"
            f"{_trace_tail(result)}"
        )
    else:
        assert result.result is False, (
            f"expected error verdict, got {result.result}; skills={skills}\n"
            f"{_trace_tail(result)}"
        )

    _assert_trace_invariants(
        registry,
        result,
        case=case,
        action=action,
        before_signature=before_signature,
        reference=reference,
    )


@pytest.mark.parametrize(
    ("accepted", "rejected", "opaque"),
    [
        ({"type_bool": "strict"}, {"type_int": "strict"}, True),
        ({"type_int": "compatible"}, {"type_float": "compatible"}, False),
    ],
)
def test_explicit_type_constraint_in_both_graphs(
    tmp_path: Path, accepted: dict[str, str], rejected: dict[str, str], opaque: bool
) -> None:
    registry = _build_registry(IF_WITH_ELSE, language="python")
    cond = _role_action(registry, 1, "first_cond")
    # При явном входе в блок main проверяет переход сам, при прозрачном его проходит findCorrect.
    _role_action(registry, 2, "first").parent.begin_action().rule.opaque = opaque
    # В теге Python bool наследует int и приводится к float.
    actual = Type(0, "boolean", "bool", TypeKind.REFERENCE, domain_id="type_bool")
    cond.values = [SemanticValue(None, type=actual), SemanticValue(None)]
    for transition in cond.parent.rule.transitions:
        if transition.from_role == "cond":
            allowed = accepted if transition.to_role == "if_branch" else rejected
            transition.constraints = ConstraintsDeclaration.from_dict({"allowed_for": allowed})
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is cond
    registry.variables["A"] = _role_action(registry, 4, "else_branch")
    wrong = solve_pipeline_reasoning(
        tmp_path, registry, model_dir=Path("domain"), json_trace=True, restore_exported_trace=False
    ).result
    assert wrong.result is False and not wrong.exceptions
    assert isinstance(wrong.trace, dict)
    tree = collect_explanations_from_trace(ExplanationType.ERROR, wrong.trace)
    ru = flatten_explanation_texts(tree, loc_code="RU", variables={})
    en = flatten_explanation_texts(tree, loc_code="EN", variables={})
    assert any("тип" in line.lower() and "на строке 4" in line for line in ru)
    assert any("type" in line and "on line 4" in line for line in en)
    expected = _role_action(registry, 2, "if_branch" if opaque else "first")
    registry.variables["A"] = expected
    right = _run_check(tmp_path, registry)
    assert right.result is True and not right.exceptions
    del registry.variables["A"]
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is expected


@pytest.mark.parametrize(
    ("source", "target", "match", "accepted"),
    [
        ("int", "int", "strict", True),
        ("bool", "int", "compatible", True),
        ("int", "bool", "compatible", False),
        ("int", "float", "strict", False),
        ("bool", "int", "strict", None),
        ("bool", "int", "different", True),
        ("int", "int", "different", False),
        (None, "int", "compatible", None),
        ("int", None, "compatible", None),
    ],
)
def test_interruption_type_match_in_both_graphs(
    tmp_path: Path, source: str | None, target: str | None, match: str, accepted: bool | None
) -> None:
    registry = _build_registry("x = 0" + IF_WITH_ELSE, language="python")
    start = _role_action(registry, 1, "first")
    if source:
        source_type = Type(1, source, source, TypeKind.VALUE, domain_id=f"type_{source}")
        start.values = [SemanticValue(None, type=source_type)]
    cond = _role_action(registry, 2, "first_cond")
    for line in (3, 5):
        _role_action(registry, line, "first").parent.begin_action().rule.opaque = True
    # В Python bool наследует int. Следующее значение относится к другому выполнению.
    target_type = Type(0, target, target, TypeKind.VALUE, domain_id=f"type_{target}") if target else None
    cond.values = [SemanticValue(None, type=target_type), SemanticValue(None)]
    _solve_find_correct_once(tmp_path, registry)
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is cond
    start.effects = EffectDeclaration(interruption_start=InterruptionType.RETURN)
    registry.trace_state.interruption_mode = InterruptionType.RETURN
    registry.trace_state.interruption_semantic = start.values[0] if source else None
    cond.parent.end_action().effects = EffectDeclaration(interruption_stop=InterruptionType.RETURN)
    for transition in cond.parent.rule.transitions:
        if transition.from_role == "cond":
            fallback = "strict" if match == "different" else "none"
            mode = match if transition.to_role == "if_branch" else fallback
            transition.constraints = ConstraintsDeclaration.from_dict(
                {
                    "interruption_mode": "return",
                    "interruption_type_match": mode,
                    "allowed_for": {"type_float": "strict"} if target == "float" else {},
                }
            )
            transition.effects = EffectDeclaration(interruption_stop=InterruptionType.RETURN)
    branch = _role_action(registry, 3, "if_branch")
    other = _role_action(registry, 5, "else_branch")
    if accepted is None:
        # Ни одна ветвь не подходит. Прерывание выводит нас за пределы if.
        _solve_find_correct_once(tmp_path, registry)
        assert registry.trace_acts[-1].action is _role_action(registry, 6, "next")
        return
    assert source and target
    expected = branch if accepted else other
    properties = LoqiPropertyResolver(Path("domain/tag_python.loqi").read_text(encoding="utf-8"), "")
    for action, line in ((branch, 3), (other, 5)):
        registry.variables["A"] = action
        result = solve_pipeline_reasoning(
            tmp_path, registry, model_dir=Path("domain"), json_trace=True, restore_exported_trace=False
        ).result
        correct = action is expected
        assert result.result is correct and not result.exceptions
        assert isinstance(result.trace, dict)
        kind = ExplanationType.HINT if correct else ExplanationType.ERROR
        tree = collect_explanations_from_trace(kind, result.trace)
        ru = flatten_explanation_texts(tree, loc_code="RU", variables={}, properties=properties)
        en = flatten_explanation_texts(tree, loc_code="EN", variables={}, properties=properties)
        assert any(f"на строке {line}" in msg and source in msg and target in msg for msg in ru), ru
        assert any(f"on line {line}" in msg and source in msg and target in msg for msg in en), en
        assert "прерыван" not in " ".join(ru).lower()
        assert "interruption" not in " ".join(en).lower()
        if match == "different" and source == "bool" and correct:
            assert any("различаются" in msg for msg in ru), ru
            assert any("differ" in msg for msg in en), en
        elif match == "different" and source == target and not correct:
            assert any("должны различаться" in msg for msg in ru), ru
            assert any("requires different types" in msg for msg in en), en
        elif match == "compatible" and source == "bool" and target == "int":
            assert any("bool наследует int" in msg for msg in ru), ru
            assert any("bool inherits from int" in msg for msg in en), en
    del registry.variables["A"]
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is expected
    assert registry.trace_state.interruption_mode is InterruptionType.NONE


def test_throw_selects_only_matching_handler(tmp_path: Path) -> None:
    registry = _build_registry(
        """
        try:
            raise ValueError()
            x = 0
        except KeyError:
            x = 1
        except ValueError:
            x = 2
        y = x
        """,
        language="python",
    )
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_state.interruption_mode is InterruptionType.EXCEPTION
    for line, role in [(3, "next"), (5, "first"), (8, "next")]:
        registry.variables["A"] = _role_action(registry, line, role)
        result = _run_check(tmp_path, registry)
        assert not result.exceptions and result.result is False, _trace_tail(result)
    registry.variables["A"] = _role_action(registry, 7, "first")
    result = _run_check(tmp_path, registry)
    assert not result.exceptions and result.result is True, _trace_tail(result)
    _restore_check_trace(registry, result)
    assert registry.trace_state.interruption_mode is InterruptionType.NONE
    assert registry.trace_state.interruption_semantic is None


@pytest.mark.parametrize("exit_kind", ["normal", "forced", "explicit", "stop", "stop_on_exit"])
@pytest.mark.parametrize("check", [False, True])
def test_implicit_end_action_precedes_end(tmp_path: Path, exit_kind: str, check: bool) -> None:
    # Второй оператор играет роль завершающего действия блока.
    first_line = "x = 0" if exit_kind == "normal" else "break"
    registry = _build_registry(f"while flag:\n    {first_line}\n    y = 1\nz = 2", language="python")
    first = _role_action(registry, 2, "first")
    finish = _role_action(registry, 3, "next")
    block = first.parent
    block.rule.implicit_end_action = "next"
    # Обход короткой ветви автомата может обнаружить завершающую роль раньше остальных.
    finish.registration_order, first.registration_order = first.registration_order, finish.registration_order
    block.end_action().rule.opaque = True
    transition = next(t for t in block.rule.transitions if t.from_role == "item")
    transition.to_role = "END"
    transition.to_when_absent = None
    if exit_kind == "explicit":
        transition.constraints = ConstraintsDeclaration(interruption_mode=InterruptionType.BREAK)
    if exit_kind == "stop":
        finish.effects = EffectDeclaration(interruption_stop=InterruptionType.BREAK)
    if exit_kind == "stop_on_exit":
        finish.rule.effects = EffectDeclaration(interruption_stop=InterruptionType.BREAK)
    _solve_find_correct_once(tmp_path, registry)
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is first
    if check:
        registry.variables["A"] = _role_action(registry, 4, "next")
        skipped = _run_check(tmp_path, registry)
        assert skipped.result is False and not skipped.exceptions
        for action in (block.end_action(), finish):
            registry.variables["A"] = action
            result = solve_pipeline_reasoning(
                tmp_path, registry, model_dir=Path("domain"), json_trace=True, restore_exported_trace=False
            ).result
            assert result.result is (action is finish) and not result.exceptions
            if exit_kind == "forced":
                assert isinstance(result.trace, dict)
                kind = ExplanationType.HINT if action is finish else ExplanationType.ERROR
                tree = collect_explanations_from_trace(kind, result.trace)
                ru = flatten_explanation_texts(tree, loc_code="RU", variables={})
                en = flatten_explanation_texts(tree, loc_code="EN", variables={})
                assert any("на строках 2-3" in text for text in ru)
                assert any("on lines 2-3" in text for text in en)
                assert ("на строке 3" in " ".join(ru)) == (action is finish)
                assert ("on line 3" in " ".join(en)) == (action is finish)
            if action is finish:
                _restore_check_trace(registry, result)
        del registry.variables["A"]
    else:
        _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is finish
    assert (registry.trace_acts[-1].used_transition is not None) == (exit_kind in ("normal", "explicit"))
    mode = InterruptionType.NONE if exit_kind in ("normal", "stop") else InterruptionType.BREAK
    assert registry.trace_state.interruption_mode is mode
    _solve_find_correct_once(tmp_path, registry)
    assert sum(act.action is finish for act in registry.trace_acts) == 1
    assert any(act.action is block.end_action() for act in registry.trace_acts)


def test_check_finally_suspends_break_until_body_finishes(tmp_path: Path) -> None:
    code = "while flag:\n    try:\n        break\n    finally:\n        x = 1\n    y = 2\nz = 3"
    registry = _build_registry(code, language="python")
    case = CheckCase("break_finally", "python", code, (5, "first"), (), advance_to=(3, "first"))
    _advance_partial_trace(tmp_path, registry, case)
    registry.variables["A"] = _role_action(registry, 7, "next")
    skipped = _run_check(tmp_path, registry)
    assert skipped.result is False and not skipped.exceptions
    for spec in (case.action, (7, "next")):
        registry.variables["A"] = _spec_action(registry, spec)
        result = _run_check(tmp_path, registry)
        assert result.result is True and not result.exceptions, _trace_tail(result)
        _restore_check_trace(registry, result)
        assert registry.trace_state.interruption_mode is InterruptionType.NONE
        top = registry.trace_state.suspended
        if spec[0] == 5:
            assert top and top.interruption_mode is InterruptionType.BREAK and top.below is None
        else:
            assert top is None


@pytest.mark.parametrize(
    ("code", "last_line", "break_line"),
    [
        ("""
        while flag:
            try:
                break
            finally:
                try:
                    raise ValueError()
                except ValueError:
                    x = 1
            y = 2
        z = 3
        """, 8, 3),
        ("""
        while flag:
            try:
                raise ValueError()
            finally:
                break
            y = 2
        z = 3
        """, 5, 5),
    ],
)
def test_finally_explanation_names_effective_break(
    tmp_path: Path, code: str, last_line: int, break_line: int
) -> None:
    registry = _build_registry(code, language="python")
    case = CheckCase("finally_break", "python", code, (last_line + 1, "next"), (), advance_to=(last_line, "first"))
    _advance_partial_trace(tmp_path, registry, case)
    registry.variables["A"] = _spec_action(registry, case.action)
    result = solve_pipeline_reasoning(tmp_path, registry, model_dir="domain", json_trace=True).result
    assert result.result is False and not result.exceptions
    assert isinstance(result.trace, dict)
    tree = collect_explanations_from_trace(ExplanationType.ERROR, result.trace)
    ru = flatten_explanation_texts(tree, loc_code="RU", variables={})
    en = flatten_explanation_texts(tree, loc_code="EN", variables={})
    assert f"на строке {break_line}" in " ".join(ru), ru
    assert f"on line {break_line}" in " ".join(en), en


def _assert_next_in_both_graphs(tmp_path: Path, registry: SituationRegistry, expected: Action) -> None:
    """Проверить приём шага в main и продолжить ту же трассу через findCorrect."""
    registry.variables["A"] = expected
    result = _run_check(tmp_path, registry)
    assert result.result is True and not result.exceptions
    del registry.variables["A"]
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_acts[-1].action is expected


@pytest.mark.parametrize("present", [False, True])
def test_implicit_end_fallback_and_transparent_body(tmp_path: Path, present: bool) -> None:
    code = IF_WITH_ELSE if present else "if a > b:\n    x = 1\nz = 3"
    registry = _build_registry(code, language="python")
    cond = _role_action(registry, 1, "first_cond")
    cond.values = [SemanticValue(False)]
    rule = cond.parent.rule
    rule.implicit_end_action = "else_branch"
    next_cond = next(t for t in rule.transitions if t.to_role == "next_cond")
    next_cond.to_when_absent = "END"
    _solve_find_correct_once(tmp_path, registry)
    expected = _role_action(registry, 4, "first") if present else _role_action(registry, 3, "next")
    _assert_next_in_both_graphs(tmp_path, registry, expected)
    assert any(act.action.rule.role == "else_branch" for act in registry.trace_acts) == present


@pytest.mark.parametrize("present", [False, True])
def test_implicit_end_on_break_skips_missing_or_runs_transparent_action(tmp_path: Path, present: bool) -> None:
    code = "while flag:\n    break\n    y = 1\nz = 2" if present else WHILE_BREAK
    registry = _build_registry(code, language="python")
    block = _role_action(registry, 2, "first").parent
    block.rule.implicit_end_action = "next"
    if present:
        _role_action(registry, 3, "next").rule.opaque = False
    _solve_find_correct_once(tmp_path, registry)
    _solve_find_correct_once(tmp_path, registry)
    expected = _role_action(registry, 4 if present else 3, "next")
    _assert_next_in_both_graphs(tmp_path, registry, expected)
    assert sum(act.action in block.action_by_role("next") for act in registry.trace_acts) == int(present)
    assert registry.trace_state.interruption_mode is InterruptionType.NONE


def test_explicit_interruption_transition_precedes_implicit_end(tmp_path: Path) -> None:
    registry = _build_registry(IF_WITH_ELSE, language="python")
    cond = _role_action(registry, 1, "first_cond")
    cond.values = [SemanticValue(None)]
    cond.effects = EffectDeclaration(interruption_start=InterruptionType.RETURN)
    rule = cond.parent.rule
    rule.implicit_end_action = "else_branch"
    _role_action(registry, 2, "first").parent.begin_action().rule.opaque = True
    for transition in rule.transitions:
        if transition.to_role == "if_branch":
            transition.constraints = ConstraintsDeclaration(interruption_mode=InterruptionType.RETURN)
            transition.effects = EffectDeclaration(interruption_stop=InterruptionType.RETURN)
    _solve_find_correct_once(tmp_path, registry)
    registry.variables["A"] = _role_action(registry, 4, "else_branch")
    wrong = _run_check(tmp_path, registry)
    assert wrong.result is False and not wrong.exceptions
    expected = _role_action(registry, 2, "if_branch")
    _assert_next_in_both_graphs(tmp_path, registry, expected)
    assert registry.trace_state.interruption_mode is InterruptionType.NONE


@pytest.mark.parametrize("check", [True, False])
def test_typed_interruption_starts_and_stops(tmp_path: Path, check: bool) -> None:
    registry = _build_registry(WHILE_BREAK, language="python")
    action = _role_action(registry, 2, "first")
    value = SemanticValue(None, type=Type(100, "user_type", "Result", TypeKind.VALUE))
    action.values = [value]
    _solve_find_correct_once(tmp_path, registry)
    if check:
        registry.variables["A"] = action
        result = _run_check(tmp_path, registry)
        assert result.result is True and not result.exceptions
        _restore_check_trace(registry, result)
        del registry.variables["A"]
    else:
        _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_state.interruption_mode is InterruptionType.BREAK
    assert registry.trace_state.interruption_semantic is value
    _solve_find_correct_once(tmp_path, registry)
    assert registry.trace_state.interruption_mode is InterruptionType.NONE
    assert registry.trace_state.interruption_semantic is None


@pytest.mark.parametrize("check", [True, False])
def test_transition_carries_source_value_until_interruption_is_replaced(
    tmp_path: Path, check: bool
) -> None:
    registry = _build_registry("x = 1\ny = 2", language="python")
    first = _role_action(registry, 1, "first")
    second = _role_action(registry, 2, "next")
    end = first.parent.end_action()
    source = SemanticValue(None, type=Type(100, "user_type", "Source", TypeKind.VALUE))
    first.values = [source]
    second.values = [SemanticValue(None, type=Type(101, "user_type", "Target", TypeKind.VALUE))]
    first.rule.effects = EffectDeclaration(interruption_start=InterruptionType.RETURN)
    end.effects = EffectDeclaration(interruption_start=InterruptionType.BREAK)
    _solve_find_correct_once(tmp_path, registry)
    for action in (second, end):
        if check:
            registry.variables["A"] = action
            result = _run_check(tmp_path, registry)
            assert result.result is True and not result.exceptions
            _restore_check_trace(registry, result)
        else:
            _solve_find_correct_once(tmp_path, registry)
        assert registry.trace_acts[-1].action is action
        if action is second:
            assert registry.trace_state.interruption_mode is InterruptionType.RETURN
            assert registry.trace_state.interruption_semantic is source
    assert registry.trace_state.interruption_mode is InterruptionType.BREAK
    assert registry.trace_state.interruption_semantic is None


def test_premature_call_explanation_names_selected_call(tmp_path: Path) -> None:
    # Тело не называется: определение для вызова выбирается по сигнатурам при входе.
    case = CheckCase(
        id="premature_outer_call_while_inner_returns",
        language="python",
        code='''
def outer(n):
    return inner(n)  # <! (-, "inner(1)") >

def inner(n):
    return n

outer(1)  # <! (-, "outer(1)") >
''',
        advance_to=(6, "first"),
        action=(9, "END", "func_call_structure"),
        expected_skills=("call_return_matches_activation",),
    )
    registry = _build_registry(case.code, language=case.language)
    _advance_partial_trace(tmp_path, registry, case)
    action = _spec_action(registry, case.action)
    registry.variables["A"] = action
    registry.variables["V"] = action.values[0]

    result = _run_check(tmp_path, registry)

    assert result.result is False and not result.exceptions
    assert "call_return_matches_activation" in _extract_skills(result)
    assert result.final_node is not None
    template = next(
        str(entry.value) for entry in result.final_node.metadata
        if entry.name == "explanation" and entry.loc_code == "RU"
    )
    assert interpolate(template, {"V": "outer(1)"}) == (
        "Каждый вызов функции выполняет её тело отдельно. Для вызова <code>outer(1)</code> "
        "тело функции ещё не выполнено до конца, "
        "поэтому этот вызов не может завершиться сейчас."
    )



@pytest.mark.parametrize(
    ("case", "expected"),
    [
        pytest.param(
            CheckCase(
                id="branch_body_before_condition_after_function_entry",
                language="python",
                code="""
def f(x):
    if x > 0:
        return 1
    return 0

f(1)
""",
                advance_to=(7, "BEGIN", "func_call_structure"),
                action=(3, "first"),
                expected_skills=("actions_in_order",),
            ),
            "Действия внутри ветвления на строках 2-3 выполняются по порядку. Между началом ветвления "
            "на строках 2-3 и выбранным действием есть ещё не выполненные действия, поэтому возврат "
            'из функции <code class="id">f</code> на строке 3 сейчас не выполняется.',
            id="branch",
        ),
        pytest.param(
            CheckCase(
                id="second_statement_after_function_entry",
                language="python",
                code="""
def f(a):
    b = a + 1
    c = b * 2
    return c

f(1)
""",
                advance_to=(7, "BEGIN", "func_call_structure"),
                action=(3, "next"),
                expected_skills=("actions_in_order",),
            ),
            'Действия внутри тела функции <code class="id">f</code> на строках 2-4 выполняются по порядку. '
            'Между началом тела функции <code class="id">f</code> на строках 2-4 и выбранным действием '
            "есть ещё не выполненные действия, поэтому присваивание "
            '<code class="id">c: int = b * 2</code> на строке 3 сейчас не выполняется.',
            id="function_body",
        ),
    ],
)
def test_action_after_invisible_begin_explains_skipped_actions(
    tmp_path: Path, case: CheckCase, expected: str
) -> None:
    # Предыдущее на уровне конструкции — её невидимое начало: объяснение называет его началом
    # конструкции и не раскрывает пропущенное действие.
    registry = _build_registry(case.code, language=case.language)
    _advance_partial_trace(tmp_path, registry, case)
    registry.variables["A"] = _spec_action(registry, case.action)

    result = solve_pipeline_reasoning(
        tmp_path,
        registry,
        model_dir=Path("domain"),
        filename="check.loqi",
        tree=CHECK_TREE,
        export_domain=True,
        json_trace=True,
        time_limit_seconds=SOLVE_TIME_LIMIT_SECONDS,
        restore_exported_trace=False,
    ).result

    assert result.result is False and not result.exceptions
    assert isinstance(result.trace, dict)
    tree = collect_explanations_from_trace(ExplanationType.ERROR, result.trace)
    assert flatten_explanation_texts(tree, loc_code="RU", variables={}) == [expected]

# -- Построение ситуации -------------------------------------------------------


def _build_registry(code: str, *, language: str) -> SituationRegistry:
    registry = code_snippet_to_registry(textwrap.dedent(code), language=language)
    registry.variables["P"] = registry.trace_acts[0]
    return registry


def _apply_value_patches(
    registry: SituationRegistry,
    patches: tuple[ValuePatch, ...],
) -> None:
    for line_number, role, values in patches:
        action = _role_action(registry, line_number, role)
        action.values = [SemanticValue(value) for value in values]
        action.bind_values()


def _spec_action(
    registry: SituationRegistry,
    spec: ActionSpec,
    *,
    occurrence: int = 0,
) -> Action:
    line_number, role = spec[0], spec[1]
    construct = spec[2] if len(spec) == 3 else None
    return _role_action(registry, line_number, role, construct, occurrence=occurrence)


def _role_action(
    registry: SituationRegistry,
    line_number: int,
    role: str,
    construct: str | None = None,
    *,
    occurrence: int = 0,
) -> Action:
    """Действие на строке по роли правила (включая прозрачные действия).

    ``construct`` — имя правила конструкта (например ``func_call_structure``)
    для строк, где одна роль встречается у нескольких конструктов
    (у оператора с вызовом функции два BEGIN/END: обёртки и самого вызова).
    """
    candidates = [
        action
        for action in line_actions(registry, line_number, include_transparent=True)
        if action.rule.role == role
        and (construct is None or action.parent.rule.name == construct)
    ]
    if occurrence >= len(candidates):
        available = [
            (action.rule.role, action.parent.rule.name)
            for action in line_actions(registry, line_number, include_transparent=True)
        ]
        raise LookupError(
            f"No action with role {role!r} (construct {construct!r}, "
            f"occurrence {occurrence}) on line {line_number}; "
            f"available: {available}"
        )
    return candidates[occurrence]


# -- Продвижение частичной трассы (findCorrect) ---------------------------------


def _advance_partial_trace(
    tmp_path: Path,
    registry: SituationRegistry,
    case: CheckCase,
) -> None:
    for spec, occurrence in case.student_steps:
        registry.variables["A"] = _spec_action(registry, spec, occurrence=occurrence)
        result = _run_check(tmp_path, registry)
        assert result.result is True and not result.exceptions, (
            f"student step {spec} (occurrence {occurrence}) was rejected: "
            f"{_extract_skills(result)}\n{_trace_tail(result)}"
        )
        _restore_check_trace(registry, result)

    if case.advance_to is None:
        return
    target: Action | None = None
    if isinstance(case.advance_to, tuple):
        target = _spec_action(
            registry,
            case.advance_to,
            occurrence=case.advance_action_occurrence,
        )

    stops = 0
    for _iteration in range(MAX_ADVANCE_SOLVES):
        _solve_find_correct_once(tmp_path, registry)
        current = registry.variables.get("P")
        current_action = current.action if isinstance(current, TraceAct) else None

        if target is not None and current_action is target:
            stops += 1
            if stops >= case.advance_occurrence:
                return
        if case.advance_to == "end" and _root_end_reached(registry, current_action):
            return
        if current_action is not None and _root_end_reached(registry, current_action):
            raise AssertionError(
                f"findCorrect reached program END before advance target "
                f"{case.advance_to!r} (occurrence {case.advance_occurrence})"
            )

    raise AssertionError(
        f"advance target {case.advance_to!r} not reached in {MAX_ADVANCE_SOLVES} solves"
    )


def _solve_find_correct_once(
    tmp_path: Path,
    registry: SituationRegistry,
) -> None:
    with (tmp_path / "find_correct_output.txt").open("a", encoding="utf-8") as out:
        reasoning = solve_pipeline_reasoning(
            tmp_path,
            registry,
            model_dir=Path("domain"),
            filename="advance.loqi",
            tree=FIND_CORRECT_TREE,
            export_domain=True,
            debug_enabled=True,
            time_limit_seconds=SOLVE_TIME_LIMIT_SECONDS,
            reasoner_output_stream=out,
        )
    assert reasoning.result.result is True and not reasoning.result.exceptions, (
        f"findCorrect failed while advancing the partial trace: {reasoning.result}"
    )
    assert reasoning.exported_loqi is not None, (
        "findCorrect did not export specificDomain"
    )
    assert reasoning.trace_acts, "restored trace is empty"


def _root_end_reached(
    registry: SituationRegistry,
    action: Action | None,
) -> bool:
    if action is None:
        return False
    return (
        action.rule.role == "END"
        and action.parent.rule.name == "global_statements_structure"
    )


# -- Запуск дерева проверок ------------------------------------------------------


def _run_check(
    tmp_path: Path,
    registry: SituationRegistry,
) -> ReasoningResult:
    with (tmp_path / "check_output.txt").open("a", encoding="utf-8") as out:
        reasoning = solve_pipeline_reasoning(
            tmp_path,
            registry,
            model_dir=Path("domain"),
            filename="check.loqi",
            tree=CHECK_TREE,
            export_domain=True,
            debug_enabled=True,
            time_limit_seconds=SOLVE_TIME_LIMIT_SECONDS,
            reasoner_output_stream=out,
            restore_exported_trace=False,
        )
    solve_output = reasoning.result
    if solve_output.trace is not None:
        (tmp_path / "check.trace.txt").write_text(
            str(solve_output.trace), encoding="utf-8"
        )
    return solve_output


# -- Вердикт: skill и трасса -----------------------------------------------------


def _extract_skills(result: ReasoningResult) -> list[str]:
    """Все skill, встретившиеся в текстовой трассе выполненных conclude-узлов."""
    trace_text = result.trace if isinstance(result.trace, str) else str(result.trace)
    return re.findall(r"skill=([A-Za-z0-9_]+)", trace_text)


def _trace_tail(result: ReasoningResult, *, lines: int = 40) -> str:
    trace_text = result.trace if isinstance(result.trace, str) else str(result.trace)
    tail = trace_text.splitlines()[-lines:]
    return "--- trace tail ---\n" + "\n".join(tail)


def _trace_signature(registry: SituationRegistry) -> TraceSignature:
    return [
        (trace_act.action.ast_id or -1, trace_act.action.rule.role)
        for trace_act in registry.trace_acts
    ]


def _reference_trace_signature(case: CheckCase, tmp_path: Path) -> TraceSignature:
    """Эталонная трасса: полный прогон findCorrect на свежем pipeline."""
    key = (
        case.language,
        case.code,
        repr(sorted(case.value_patches)),
    )
    cached = _REFERENCE_CACHE.get(key)
    if cached is not None:
        return cached

    registry = _build_registry(case.code, language=case.language)
    _apply_value_patches(registry, case.value_patches)

    reference_dir = tmp_path / "reference"
    reference_dir.mkdir(exist_ok=True)
    for _iteration in range(MAX_ADVANCE_SOLVES):
        _solve_find_correct_once(reference_dir, registry)
        current = registry.variables.get("P")
        current_action = current.action if isinstance(current, TraceAct) else None
        if _root_end_reached(registry, current_action):
            break
    else:
        raise AssertionError(
            f"reference findCorrect run did not finish in {MAX_ADVANCE_SOLVES} solves"
        )

    signature = _trace_signature(registry)
    _REFERENCE_CACHE[key] = signature
    return signature


def _restore_check_trace(registry: SituationRegistry, result: ReasoningResult) -> None:
    exported = result.artifacts.get("specificDomain")
    assert isinstance(exported, str), "check tree did not export specificDomain"
    restore_trace_from_loqi(exported, registry)


def _assert_trace_invariants(
    registry: SituationRegistry,
    result: ReasoningResult,
    *,
    case: CheckCase,
    action: Action,
    before_signature: TraceSignature,
    reference: TraceSignature,
) -> None:
    _restore_check_trace(registry, result)
    after_signature = _trace_signature(registry)

    # Проверка никогда не укорачивает трассу; предпрогонка и фиксация ответа
    # обязаны держать её префиксом эталонной трассы (доп. акты — только
    # прозрачные шаги корректного продолжения либо сам корректный ответ).
    assert len(after_signature) >= len(before_signature)
    assert not case.follows_reference or after_signature == reference[: len(after_signature)], (
        "trace diverged from the reference findCorrect trace:\n"
        f"  after:     {after_signature}\n"
        f"  reference: {reference[: len(after_signature)]}"
    )

    appended = after_signature[len(before_signature) :]
    action_signature = (action.ast_id or -1, action.rule.role)
    if case.expected_correct and case.expected_action_appended:
        assert action_signature in appended, (
            f"correct verdict must append the chosen action {action_signature}; "
            f"appended acts: {appended}"
        )
    # При error-вердикте добавленные акты допустимы: их персистит предпрогонка
    # (авто-проход прозрачно достижимых действий), а их каноничность уже
    # гарантирована префикс-проверкой выше. Фиксация ответа графом всегда
    # завершается correct, поэтому «коммит при ошибке» невозможен структурно.
