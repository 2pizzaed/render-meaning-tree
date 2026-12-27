import hashlib
import json
import logging
import re
import textwrap
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from src.ast_managers import prepare_code
from src.generator.pipeline import LearningProblemGeneratorPipeline
from src.generator.problems import (
    DEFAULT_MODEL_DIR,
    DEFAULT_SEED,
    GenerationOptions,
    LearningProblem,
    ProblemGenerationConfig,
)
from src.generator.utilities import (
    code_snippet_to_problem_pipeline,
    code_snippet_to_problems,
    code_snippet_to_registry,
    problem_statement_registry,
)
from src.helpers.tpg.reasoning import solve_graph_full_reasoning
from src.model.rules import StructureType
from src.model.situation import SemanticValue

RECURSIVE_FACT = """
    def fact(n):
        if n <= 1:{marker}
            return 1
        return n * fact(n - 1)
    fact(3)
    """


def test_generation_options_round_trip_json_and_reject_invalid_values():
    options = GenerationOptions(disable_call_dropdown=True, skip_first_actions=1, skip_steps_after=3)

    assert GenerationOptions.from_json(options.to_json()) == options
    assert GenerationOptions.from_json("{}") == GenerationOptions()
    assert options.fingerprint() == GenerationOptions.from_json(options.to_json()).fingerprint()
    assert re.fullmatch(r"[0-9a-f]{10}", options.fingerprint())
    assert options.fingerprint() != GenerationOptions().fingerprint()
    # Хэш - по флагам, отличным от умолчаний: поля с умолчанием в него не входят.
    expected = json.dumps(
        {"disable_call_dropdown": True, "skip_first_actions": 1, "skip_steps_after": 3},
        sort_keys=True,
    )
    assert options.fingerprint() == hashlib.sha256(expected.encode()).hexdigest()[:10]
    for text in (
        "[]",
        '{"unknown": 1}',
        '{"skip_first_actions": "1"}',
        '{"disable_call_dropdown": 1}',
        '{"skip_first_actions": -1}',
        '{"skip_first_actions": 2, "skip_steps_after": 2}',
    ):
        with pytest.raises((TypeError, ValueError)):
            GenerationOptions.from_json(text)


def test_generation_options_student_steps_range():
    assert GenerationOptions().student_steps_range(4) == range(4)
    assert GenerationOptions(skip_first_actions=1, skip_steps_after=3).student_steps_range(4) == range(1, 3)
    # Шаг после конца трассы тренажёр не встретит: студент проходит её до конца.
    assert GenerationOptions(skip_steps_after=9).student_steps_range(4) == range(4)
    with pytest.raises(ValueError):
        GenerationOptions(skip_first_actions=4).student_steps_range(4)


def _checked(
    code: str, language: str = "python", mode: str = "procedural"
) -> LearningProblemGeneratorPipeline:
    manager = prepare_code(textwrap.dedent(code), language, mode=mode)  # type: ignore[arg-type]
    return LearningProblemGeneratorPipeline.from_code(manager).run_until("check_fragment")


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        pytest.param(
            "while True:\n    x = 1\n    break\n", "строка 1: бесконечный цикл", id="infinite"
        ),
        pytest.param(
            "for i in range(10):\n    print(i)\n",
            "строка 1: цикл выполняется 10 раз, допустимо не больше 4",
            id="too-many-iterations",
        ),
        pytest.param(
            RECURSIVE_FACT.format(marker=""),
            "условие в рекурсивной функции fact требует <! … >",
            id="recursion",
        ),
        ("raise", "не удалось определить тип"),
        ("raise unknown()", "не удалось определить тип"),
        ("try:\n    x = 1\nexcept:\n    x = 2", "один тип исключения"),
        ("try:\n    x = 1\nexcept (KeyError, ValueError):\n    x = 2", "один тип исключения"),
    ],
)
def test_check_fragment_rejects_fragment_with_reason(code: str, reason: str):
    pipeline = _checked(code)

    assert pipeline.is_terminated
    assert pipeline.termination_reason is not None
    assert reason in pipeline.termination_reason


@pytest.mark.parametrize("cleanup", ["", "    finally:\n        y = i\n"])
def test_throw_values_repeat_in_problem_statement(cleanup: str) -> None:
    pipeline = code_snippet_to_problem_pipeline(
        "for i in range(2):  # <! TTF >\n"
        "    try:\n"
        "        raise ValueError()\n"
        "    except ValueError:\n"
        "        x = i\n"
        f"{cleanup}"
        "y = x"
    )
    [problem] = pipeline.results()
    statement = problem_statement_registry(pipeline.registry, problem)
    actions = [a for a in statement.all_actions() if a.values and a.values[0].type]
    assert {a.rule.role for a in actions} == {"first", "first_catch"}
    for action in actions:
        assert len(action.values) == 2
        assert all(v.type is statement.types["ValueError"] for v in action.values)


_JAVA_OVERRIDE = (
    "class A {{ int f() {{return 1;}} }} class B extends A {{ int f() {{return 2;}} }} "
    "class Main {{ public static void main(String[] args) {{ {body} }} }}"
)
_PYTHON_OVERRIDE = textwrap.dedent("""
    class A:
        def f(self):
            return 1
        def g(self):
            return self.f()
    class B(A):
        def f(self):
            return 2
    """)


@pytest.mark.parametrize(
    ("language", "code"),
    [
        pytest.param(
            "java",
            _JAVA_OVERRIDE.format(body="A a = new B(); if (args.length > 0) { a = new A(); } a.f();"),
            id="java_reassigned_in_branch",
        ),
        pytest.param(
            "python", _PYTHON_OVERRIDE + "def run(a: A):\n    return a.f()\nr = run(B())\n",
            id="python_parameter",
        ),
    ],
)
def test_check_fragment_rejects_call_with_unknown_object_class(language: str, code: str):
    pipeline = _checked(code, language, mode="full")

    assert pipeline.termination_reason is not None
    assert "класс объекта в вызове f не виден по коду, а метод переопределён в B" in (
        pipeline.termination_reason
    )


@pytest.mark.parametrize(
    ("language", "code"),
    [
        pytest.param("java", _JAVA_OVERRIDE.format(body="A a = new B(); a.f();"), id="java_known_class"),
        pytest.param("python", _PYTHON_OVERRIDE + "r = B().g()\n", id="python_self"),
        pytest.param(
            "c++",
            "struct A { int f() {return 1;} }; struct B : A { int f() {return 2;} };\n"
            "A* p = new B(); if (p) { p = new A(); } int r = p->f();",
            id="cpp_non_virtual",
        ),
        pytest.param(
            "c++",
            "struct A { virtual int f() {return 1;} };\n"
            "struct B : A { int f() override {return 2;} int g() {return A::f();} };\n"
            "B* b = new B(); int r = b->g();",
            id="cpp_qualified_call",
        ),
        pytest.param(
            "python",
            "class A:\n    def f(self):\n        return 1\n"
            "class B(A):\n    def f(self):\n        return 2\n"
            "a = B()\nr = a.f()\n",
            id="python_known_class",
        ),
    ],
)
def test_check_fragment_accepts_call_with_known_body(language: str, code: str):
    pipeline = _checked(code, language, mode="full")

    assert not pipeline.is_terminated, pipeline.termination_reason


def test_check_fragment_accepts_annotated_recursion_and_exact_short_loop():
    pipeline = _checked(
        RECURSIVE_FACT.format(marker="  # <! FFT >")
        + "for i in range(3):\n    print(i)\n"
    )

    assert not pipeline.is_terminated
    assert pipeline.registry.fragment is not None


def test_check_fragment_counts_cyclomatic_complexity():
    pipeline = _checked(
        """
        x = 3
        while x > 0:
            if x == 1:
                x = 0
            elif x == 2:
                x = 5 if x else 6
            x -= 1
        """
    )

    assert pipeline.registry.fragment is not None
    # while, if, elif, тернарный оператор.
    assert pipeline.registry.fragment.cyclomatic_complexity == 5


# --- Интеграционные тесты: findCorrect через RPC ---

FAST_CONFIG = ProblemGenerationConfig(random_variants=0, max_loop_iterations=2)

FACT6_FRAGMENTS = [
    pytest.param(
        """
        def g(x):
            while x > 0:
                x -= 1
            return x
        y = 1
        while g(y) > -1 and y < 3:
            y += 1
        """,
        id="call-in-loop-condition",
    ),
    pytest.param(
        """
        def g(x):
            while x > 0:
                x -= 1
            return x
        y = 0
        if g(y) > -1:
            y += 1
        """,
        id="call-in-if-condition",
    ),
    pytest.param(
        """
        i = 0
        while i < 2:
            j = 0
            while j < 2:
                j += 1
            i += 1
        """,
        id="nested-loops",
    ),
    pytest.param(
        """
        x = 0
        while x < 5:
            x += 1
            if x > 1:
                break
        """,
        id="break",
    ),
]


def _problems(
    code: str, config: ProblemGenerationConfig = FAST_CONFIG, seed: int = DEFAULT_SEED
) -> list[LearningProblem]:
    return code_snippet_to_problems(textwrap.dedent(code), seed=seed, config=config)


def _reasons(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "src.pipeline"]


@pytest.mark.parametrize("code", FACT6_FRAGMENTS)
def test_condition_is_evaluated_at_most_once_per_reasoner_call(code: str, tmp_path: Path):
    registry = code_snippet_to_registry(textwrap.dedent(code))
    for action in registry.all_actions():
        if action.is_condition:
            pattern = (True, False) if action.parent.rule.kind.structure is StructureType.LOOP else (True,)
            action.values = [SemanticValue(value) for value in pattern * 10]
            action.bind_values()
    registry.variables["P"] = registry.trace_acts[-1]
    stops: set[int] = set()

    solve_graph_full_reasoning(
        tmp_path, registry, model_dir=DEFAULT_MODEL_DIR, max_iterations=60, solver_stops=stops
    )

    start = 0
    for stop in sorted(stops):
        window = registry.trace_acts[start : stop + 1]
        evaluations = Counter(id(act.action) for act in window if act.action.is_condition)
        assert max(evaluations.values(), default=0) <= 1
        start = stop + 1


@pytest.mark.parametrize("code", FACT6_FRAGMENTS)
def test_generated_chains_build_traces_without_reasoner_failures(
    code: str, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO):
        problems = _problems(code)

    assert problems
    assert not [reason for reason in _reasons(caplog) if "findCorrect" in reason]


def test_repeated_calls_get_loop_chain_per_entry():
    problems = _problems(
        """
        def f(x):
            while x > 0:
                x -= 1
        f(5)
        f(3)
        """
    )

    assert {problem.variant.split("=")[1] for problem in problems} == {"0", "1", "2"}
    two_iterations = next(problem for problem in problems if problem.variant.endswith("=2"))
    assert list(two_iterations.values.values()) == [(True, True, False) * 2]


def test_loop_with_nested_branch_gives_different_problems():
    problems = _problems(
        """
        x = 3
        while x > 0:
            if x % 2 == 0:
                x -= 2
            else:
                x -= 1
        """
    )

    assert len(problems) >= 3
    assert len({tuple(problem.values.items()) for problem in problems}) == len(problems)
    assert all(problem.score is not None for problem in problems)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("while True:\n    x = 1\n    break\n", "бесконечный цикл"),
        ("for i in range(10):\n    print(i)\n", "цикл выполняется 10 раз"),
        (RECURSIVE_FACT.format(marker=""), "требует <! … >"),
    ],
    ids=["infinite", "too-many-iterations", "recursion"],
)
def test_rejected_fragment_gives_no_problems_with_logged_reason(
    code: str, reason: str, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO):
        problems = _problems(code)

    assert problems == []
    assert any(reason in message for message in _reasons(caplog))


def test_hidden_reference_overload_does_not_block_generation() -> None:
    code = (
        "struct A { int f(int& x) {return 1;} }; struct B : A { int f(int x) {return 2;} };\n"
        "B b; int x = 1; int r = b.f(x);"
    )
    [problem] = code_snippet_to_problems(code, language="c++", mode="full", config=FAST_CONFIG)
    assert "nearer_definition_hides_farther" in problem.skills
    assert "overriding_method_executed" not in problem.skills


def test_definition_other_than_meaning_tree_gives_no_problems(caplog: pytest.LogCaptureFixture):
    pipeline = _checked(
        "int f(int x) {return 1;} int f(double x) {return 2;}\nint r = f(1);",
        language="c++",
        mode="full",
    )
    # Меняем тип только в ситуации, чтобы вызвать расхождение с выбором MT.
    [call] = [s for s in pipeline.registry.call_signatures.values() if s.call]
    call.arguments[0].type = pipeline.registry.types["double"]
    with caplog.at_level(logging.INFO):
        problems = pipeline.run().results()

    assert problems == []
    assert any(
        "тренажёр входит в f(double), а программа выбирает f(int)" in message
        for message in _reasons(caplog)
    )


def test_student_steps_count_every_loop_iteration():
    problems = _problems(
        """
        x = 0
        while x < 5:
            x += 1
        print(x)
        """
    )

    assert {problem.variant for problem in problems} == {"while@2=0", "while@2=1", "while@2=2"}
    for problem in problems:
        iterations = int(problem.variant.split("=")[1])
        # x = 0, условие на каждом заходе и при выходе, тело на каждой итерации, print.
        assert problem.student_steps == 3 + 2 * iterations


def test_student_steps_count_every_call_of_repeated_function():
    [problem] = _problems(
        """
        def g(a):
            return a + 1

        g(1)
        g(2)
        """
    )

    # На каждый вызов: вход, return в теле, выход; операторы-вызовы - не шаги.
    assert problem.student_steps == 6


def test_annotated_recursion_gives_problem():
    [problem] = _problems(RECURSIVE_FACT.format(marker="  # <! FFT >"))

    assert list(problem.values.values()) == [(False, False, True)]
    assert "recursion" in problem.concepts


def test_exhausted_manual_chain_terminates_branch_with_line(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.INFO):
        problems = _problems(
            """
            def f(x):
                while x > 0:  # <! TF >
                    x -= 1
            f(1)
            f(1)
            """
        )

    assert problems == []
    assert any(
        "строка 2: цепочка <! TF > кончилась на 3-м вычислении условия" in message
        for message in _reasons(caplog)
    )


def test_same_seed_gives_same_problems():
    code = """
        x = 3
        while x > 0:
            if x == 2:
                x -= 2
            x -= 1
        """
    config = replace(FAST_CONFIG, random_variants=4, top_k=3, selection="random")

    def summary(seed: int) -> list[tuple[object, ...]]:
        return [
            (problem.variant, problem.values, problem.steps, problem.skills, problem.score)
            for problem in _problems(code, config, seed)
        ]

    assert summary(7) == summary(7)


def test_exhausted_budget_terminates_remaining_branches(caplog: pytest.LogCaptureFixture):
    code = """
        def f(x):
            while x > 0:
                x -= 1
        f(3)
        """
    with caplog.at_level(logging.INFO):
        problems = _problems(code, replace(FAST_CONFIG, reasoner_call_budget=1))

    assert problems == []
    exhausted = [
        message
        for message in _reasons(caplog)
        if "бюджет вызовов рассуждателя исчерпан (1)" in message
    ]
    # По ветке на число итераций цикла: 0, 1, 2.
    assert len(exhausted) == FAST_CONFIG.max_loop_iterations + 1


def test_branch_condition_is_evaluated_on_every_loop_iteration():
    problems = _problems(
        """
        xs = [1, 2]
        for ch in xs:
            if ch == 10:
                y = 1
        """
    )

    assert problems
    for problem in problems:
        chains = {role: values for (_, _, role), values in problem.values.items()}
        # Невычисленному условию trim_values оставляет одно значение.
        iterations = max(chains["cond"].count(True), 1)
        assert len(chains["first_cond"]) == iterations, problem.variant
