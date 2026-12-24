from pathlib import Path
from unittest.mock import Mock

import pytest

from src.ast_managers import prepare_code
from src.coderenderer.html import extract_buttons_from_context, prepare_html_context
from src.generator.fragment import fragment_rejections
from src.generator.helpers.call_graph import call_graph
from src.generator.registry import SituationRegistry
from src.generator.serialization import registry_to_loqi
from src.generator.skills import (
    call_bindings,
    collect_skills,
    has_overload_exact_match_preferred,
)
from src.generator.utilities import code_manager_to_registry, code_snippet_to_registry
from src.helpers.tpg import TraceStep
from src.helpers.tpg.explanations import (
    ExplanationType,
    collect_explanations_from_result,
    nested_trace_elements,
)
from src.helpers.tpg.reasoning import (
    check_graph_stepwise_reasoning,
    find_graph_next_correct_action,
    solve_graph_full_reasoning,
    solve_pipeline_reasoning,
)
from src.model.situation import CallSignature
from src.tpg_domain import validate_domain_loqi
from src.types import SupportedProgrammingLanguage
from test.playground.app import serialize_reasoning_result


@pytest.mark.parametrize(
    ("language", "code"),
    [
        ("java", "class A { int f(int x) {return x;} int run(A a) {return a.f(1);} }"),
        ("c++", "struct A { int f(int x) {return x;} }; int run(A a) {return a.f(1);}"),
        (
            "python",
            "class A:\n def f(self, x: int):\n  return x\ndef run(a: A):\n return a.f(1)\n",
        ),
    ],
)
def test_method_with_local_body_has_construct_signature_and_buttons(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    manager = registry.code
    [call] = [n for n in manager.nodes_cache.values() if n["type"] == "method_call"]
    definition = manager.program_procedure_definition(call["id"])
    assert definition is not None and definition["type"] == "method_definition"
    construct = registry.get_construct_for(call["id"])
    assert construct is not None and construct.rule.name == "method_call_structure"
    signature = registry.call_signatures[call["id"]]
    assert signature.call is construct
    assert signature.owner is None
    expected_type = None if language == "python" else registry.types["A"]
    assert signature.declared_owner is expected_type
    assert signature.arguments[0].type is registry.types["int"]
    for role in ("receiver", "func"):
        [action] = [a for a in construct.actions if a.rule.role == role]
        assert action.ast_id == call["id"]
        assert action.expands_to() is None
    buttons = extract_buttons_from_context(prepare_html_context(manager))
    assert {b["type"] for b in buttons if b["node_id"] == call["id"]} >= {
        "step-into",
        "step-out",
    }
    _, loqi = registry_to_loqi(registry)
    assert loqi.count("hasDeclaredOwner(") == int(expected_type is not None)
    assert loqi.count("hasOwner(") == sum(
        s.owner is not None for s in registry.call_signatures.values() if s.procedure_body
    )
    situation = tmp_path / "methods.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=language.replace("c++", "cpp"))


def test_procedure_definitions_are_distinct_and_skipped_in_sequence(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "struct A { A() {} ~A() {} int f() {return 2;} }; "
        "int f() {return 1;} A a; int x = 1;",
        language="c++",
        mode="full",
    )
    definitions = [
        s.procedure_body for s in registry.call_signatures.values() if s.procedure_body
    ]
    assert len(definitions) == 4
    assert {(c.rule.name, c.rule.kind.structure.value) for c in definitions} == {
        ("func_def_structure", "function"),
        ("method_def_structure", "method"),
        ("constructor_def_structure", "constructor"),
        ("destructor_def_structure", "destructor"),
    }

    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain")
    assert output.result.result is True and not output.result.exceptions
    assert not any(act.action.parent.rule.kind.procedure for act in registry.trace_acts)


@pytest.mark.parametrize(
    ("language", "code", "expected"),
    [
        pytest.param(
            "java",
            "class A { void f() {} } class B extends A { void f() {} }\n"
            "class Main { public static void main(String[] args) {\n"
            "  A a = new B();\n"
            "  for (int i = 0; i < 2; i++) { a.f(); }\n"
            "  new B().f();\n"
            "  A c = new B(); if (args.length > 0) { c = new A(); } c.f();\n"
            "} }",
            # (класс объекта, число значений) по порядку вызовов: цикл по умолчанию -
            # две итерации; класс c зависит от ветви и по коду не виден.
            [("B", 2), ("B", 1), (None, 0)],
            id="java",
        ),
        pytest.param(
            "c++",
            "struct A { virtual void f() {} }; struct B : A { void f() override {} };\n"
            "int main() {\n"
            "  B b; b.f();\n"
            "  A* p = new B(); p->f();\n"
            "  A& r = b; r.f();\n"
            "  A* q = new B(); q = new A(); q->f();\n"
            "  return 0;\n"
            "}",
            # Класс объекта-значения - объявленный, у ссылки r - класс b (real_type MT).
            [("B", 1), ("B", 1), ("B", 1), (None, 0)],
            id="cpp",
        ),
    ],
)
def test_receiver_values_carry_object_class(
    tmp_path: Path,
    language: SupportedProgrammingLanguage,
    code: str,
    expected: list[tuple[str | None, int]],
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    receivers = sorted(
        (
            (registry.code.code_line_number_by_id(construct.ast_id) or 0, action)
            for construct in registry.constructs.values()
            for action in construct.action_by_role("receiver")
        ),
        key=lambda item: item[0],
    )
    actual = []
    for _, action in receivers:
        object_class = action.values[0].type if action.values else None
        assert all(value.type is object_class for value in action.values)
        actual.append((object_class.name if object_class else None, len(action.values)))
    assert actual == expected
    _, loqi = registry_to_loqi(registry)
    situation = tmp_path / "receivers.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=language.replace("c++", "cpp"))


@pytest.mark.parametrize(
    ("language", "code"),
    [
        ("java", "class A { void f() {} void run(A a) { a.f(); } }"),
        ("c++", "struct A { void f() {} }; void run(A* a) { a->f(); }"),
        ("python", "class A:\n def f(self):\n  pass\ndef run(a: A):\n a.f()\n"),
    ],
)
def test_method_call_statement_is_call_statement(
    language: SupportedProgrammingLanguage, code: str
) -> None:
    # Иначе оператор остаётся шагом студента, а кнопки у него нет: вопрос не экспортируется.
    registry = code_snippet_to_registry(code, language=language, mode="full")
    [statement] = registry.code.ast.find_paths_by_type("expression_statement")
    construct = registry.get_construct_for(statement.id)
    assert construct is not None and construct.rule.name == "call_statement_structure"


@pytest.mark.parametrize(
    ("language", "code"),
    [
        (
            "java",
            "class A { int f(int x) {return x;} } abstract class B { abstract int f(int x); } class Main { int run(B b) {return b.f(1);} }",
        ),
        (
            "c++",
            "struct A { int f(int x) {return x;} }; struct B { int f(int x); }; int run(B b) {return b.f(1);}",
        ),
        (
            "python",
            "class A:\n def f(self, x):\n  return x\ndef run(b):\n return b.f(1)\n",
        ),
    ],
)
def test_method_without_known_receiver_body_has_no_call_construct_or_buttons(
    language: SupportedProgrammingLanguage, code: str
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    manager = registry.code
    [call] = [n for n in manager.nodes_cache.values() if n["type"] == "method_call"]
    assert manager.program_procedure_definition(call["id"]) is None
    assert registry.get_construct_for(call["id"]) is None
    assert call["id"] not in registry.call_signatures
    buttons = extract_buttons_from_context(prepare_html_context(manager))
    assert not [
        b
        for b in buttons
        if b["node_id"] == call["id"] and b["type"] in {"step-into", "step-out"}
    ]


def test_abstract_call_has_buttons_and_only_concrete_targets() -> None:
    registry = code_snippet_to_registry(
        "abstract class A { abstract int f(); } class B extends A { int f() {return 2;} } "
        "class Main { public static void main(String[] args) { A a = new B(); a.f(); } }",
        language="java",
        mode="full",
    )
    [actual] = [s for s in registry.call_signatures.values() if s.call]
    buttons = extract_buttons_from_context(prepare_html_context(registry.code))
    assert {b["type"] for b in buttons if b["node_id"] == actual.ast_id} >= {"step-into", "step-out"}
    [implementation] = [s for s in registry.call_signatures.values() if s.overrides]
    assert [site.callee for site in call_graph(registry)] == [implementation.procedure_body]


def test_inherited_and_static_method_owners() -> None:
    registry = code_snippet_to_registry(
        "class A { int f(int x) {return x;} static int s(int x) {return x;} } "
        "class B extends A {} class Main { int run(B b) {b.f(1); return A.s(2);} }",
        language="java",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert {s.name: s.declared_owner.name if s.declared_owner else None for s in calls} == {
        "f": "B",
        "s": "A",
    }


@pytest.mark.parametrize("receiver", ["self", "(self)"])
def test_self_method_calls_are_constructed(receiver: str) -> None:
    registry = code_snippet_to_registry(
        f"class A:\n def f(self, x):\n  return x\n def g(self):\n  return {receiver}.f(1)\n",
        language="python",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert len(calls) == 1 and calls[0].name == "f"
    assert calls[0].declared_owner is None
    assert calls[0].object_class is registry.types["A"]


def test_method_receiver_call_is_evaluated_before_method() -> None:
    registry = code_snippet_to_registry(
        "class A { int f(int x) {return x;} static A make(A a) {return a;} "
        "int run(A a) {return make(a).f(1);} }",
        language="java",
        mode="full",
    )
    calls = {s.name: s for s in registry.call_signatures.values() if s.call is not None}
    assert set(calls) == {"make", "f"}
    assert calls["f"].declared_owner is registry.types["A"]
    [statement] = [
        c
        for c in registry.constructs.values()
        if len([a for a in c.actions if a.rule.role == "content"]) == 2
    ]
    contents = [a for a in statement.actions if a.rule.role == "content"]
    assert [a.ast_id for a in contents] == [calls["make"].ast_id, calls["f"].ast_id]


def test_definition_of_other_overload_does_not_enable_bodyless_call() -> None:
    registry = code_snippet_to_registry(
        "int f(int x); double f(double x) {return x;} int main() {return f(1);}",
        language="c++",
        mode="full",
    )
    [call] = registry.code.ast.find_paths_by_type("function_call")
    assert registry.code.program_procedure_definition(call.id) is None
    assert registry.get_construct_for(call.id) is None


def test_cpp_out_of_class_method_body_is_available() -> None:
    registry = code_snippet_to_registry(
        "struct A { virtual int f(int x); }; int A::f(int x) { return x; } "
        "int run(A* a) { return a->f(1); }",
        language="c++",
        mode="full",
    )
    [call] = registry.code.ast.find_paths_by_type("pointer_method_call")
    definition = registry.code.program_procedure_definition(call.id)
    assert definition is not None
    assert registry.get_construct_for(call.id) is not None
    assert registry.call_signatures[call.id].declared_owner is registry.types["A"]
    [formal] = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None and s.name == "f"
    ]
    assert formal.owner is registry.types["A"]
    assert formal.dispatch.value == "virtual"


def test_cpp_prototype_matches_top_level_const_parameter() -> None:
    registry = code_snippet_to_registry(
        "int f(int x); int f(const int x) { return x; } int main() {return f(1);}",
        language="c++",
        mode="full",
    )
    [call] = registry.code.ast.find_paths_by_type("function_call")
    assert registry.code.program_procedure_definition(call.id) is not None
    assert registry.get_construct_for(call.id) is not None


def test_pipeline_does_not_resolve_call_to_definition() -> None:
    manager = prepare_code(
        "def f(x: int) -> int:\n return x\nf(1)\n", "python", mode="full"
    )
    manager.program_procedure_definition = Mock(
        side_effect=AssertionError("AST binding is forbidden")
    )
    registry = code_manager_to_registry(manager)
    [actual] = [s for s in registry.call_signatures.values() if s.call is not None]
    assert actual.call is not None
    [action] = actual.call.action_by_role("func")
    assert action.ast_id == actual.call.ast_id
    assert action.expands_to() is None
    assert actual.procedure_body is None


@pytest.mark.parametrize(
    ("language", "code"),
    [
        ("python", "def f(x: int) -> int:\n return x\nf(1)\nf(2)\n"),
        (
            "python",
            "class A:\n def f(self, x: int) -> int:\n  return x\na: A = A()\na.f(1)\n",
        ),
        (
            "python",
            "class A:\n def f(self, x: int) -> int:\n  return x\nclass B(A):\n pass\na: B = B()\na.f(1)\n",
        ),
        (
            "python",
            "def f(n: int) -> int:\n if n > 0:  # <! TF >\n  f(n - 1)\n return n\nf(1)\n",
        ),
        ("python", "def f(x, y=0):\n return x\nf(1)\n"),
        (
            "c++",
            "int f(int x) {return x;} double f(double x) {return x;} int main() {return f(1);}",
        ),
        (
            "c++",
            "int f(int x, double y) {return x;} int f(double x, int y) {return y;} int main() {return f(1, 2.0);}",
        ),
        (
            "java",
            "class Main { static int f(int x) {return x;} static double f(double x) {return x;} public static void main(String[] args) {f(1);} }",
        ),
        (
            "java",
            "class Main { static long f(long x) {return x;} public static void main(String[] args) {f(1);} }",
        ),
    ],
)
def test_find_correct_binds_signatures_and_enters_definition(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    [expected] = [
        s.procedure_body
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.name == "f"
        and (s.arguments[0].type is None or s.arguments[0].type.name in {"int", "long"})
    ]
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=10
    )
    assert output.result.result is True and not output.result.exceptions
    entries = [
        act.action.parent
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN"
        and act.action.parent.rule.kind.procedure
    ]
    assert entries and all(entry is expected for entry in entries)


# B наследует __init__ от A и переопределяет f.
_PYTHON_OVERRIDE = (
    "class A:\n def __init__(self, x):\n  self.x = x\n def f(self):\n  return 1\n"
    "class B(A):\n def f(self):\n  return 2\n"
)


_PYTHON_DIAMOND = (
    "class A:\n def f(self):\n  return 1\nclass X(A):\n pass\n"
    "class Y(A):\n def f(self):\n  return 2\nclass B(X, Y):\n pass\nr = B().f()\n"
)
_PYTHON_SIBLINGS = (
    "class A:\n def f(self, x):\n  return 1\nclass B:\n def f(self, x, y=0):\n  return 2\n"
    "class D(B, A):\n pass\n"
)
_CPP_OTHER_BASE = (
    "struct A { virtual int f() {return 1;} }; struct X { virtual int f() {return 2;} }; "
    "struct B : A, X {}; A* p = new B(); int r = p->f();"
)
_CPP_VIRTUAL_DIAMOND = (
    "struct A { virtual int f() {return 1;} }; struct X : virtual A {}; "
    "struct Y : virtual A { int f() override {return 2;} }; struct B : X, Y {}; "
    "A* p = new B(); int r = p->f();"
)
_CPP_VIRTUAL_ONLY_IN_DERIVED = (
    "struct A { int f() {return 1;} }; struct B : A { virtual int f() {return 2;} };\n"
    "A* p = new B(); int r = p->f();"
)
_JAVA_STATIC = (
    "class A { static int f() {return 1;} } class B extends A { static int f() {return 2;} } "
    "class Main { public static void main(String[] args) { B.f(); } }"
)


@pytest.mark.parametrize(
    ("language", "code", "expected_owner", "dispatch"),
    [
        pytest.param("c++", _CPP_OTHER_BASE, "A", "virtual", id="cpp_other_base"),
        pytest.param("python", _PYTHON_DIAMOND, "Y", "unknown", id="python_single_override_diamond"),
        pytest.param("c++", _CPP_VIRTUAL_DIAMOND, "Y", "virtual", id="cpp_virtual_diamond"),
        pytest.param(
            "c++", _CPP_VIRTUAL_DIAMOND.replace("A* p", "B* p"),
            "Y", "virtual", id="cpp_virtual_diamond_lookup",
        ),
        pytest.param(
            "java",
            "class A { int f() {return 1;} } class B extends A { int f() {return 2;} } "
            "class Main { public static void main(String[] args) { A a = new B(); a.f(); } }",
            "B", "virtual",
            id="java_override",
        ),
        pytest.param(
            "java",
            "class A { int f() {return 1;} } class B extends A { int f() {return 2;} } "
            "class C extends B {} "
            "class Main { public static void main(String[] args) { A a = new C(); a.f(); } }",
            "B", "virtual",
            id="java_inherited_override",
        ),
        pytest.param(
            "java",
            "class A { int f() {return 1;} } class B extends A { int f() {return 2;} } "
            "class Main { public static void main(String[] args) {\n"
            "  A a = new B(); if (args.length > 0) { a = new A(); } a.f(); } }",
            # Класс объекта по коду не виден: граф входит в метод объявленного типа,
            # генератор задач такие фрагменты отклоняет (check_fragment).
            "A", "virtual",
            id="java_unknown_class",
        ),
        pytest.param(
            "c++",
            "struct A { virtual int f() {return 1;} }; struct B : A { int f() override {return 2;} };\n"
            "A* p = new B(); int r = p->f();",
            "B", "virtual",
            id="cpp_virtual",
        ),
        pytest.param(
            "c++",
            "struct A { int f() {return 1;} }; struct B : A { int f() {return 2;} };\n"
            "A* p = new B(); int r = p->f();",
            "A", "non_virtual",
            id="cpp_non_virtual",
        ),
        pytest.param(
            "c++", _CPP_VIRTUAL_ONLY_IN_DERIVED, "A", "non_virtual", id="cpp_virtual_only_in_derived"
        ),
        pytest.param("java", _JAVA_STATIC, "B", "static", id="java_static"),
        # Python: MT строит B(...) как создание объекта, класс объекта виден по коду.
        pytest.param(
            "python",
            f"{_PYTHON_OVERRIDE}a = B(1)\nr = a.f()\n",
            "B", "unknown",
            id="python_unannotated",
        ),
        pytest.param(
            "python",
            f"{_PYTHON_OVERRIDE}a: A = B(1)\nr = a.f()\n",
            "B", "unknown",
            id="python_declared_base",
        ),
        pytest.param(
            "python",
            f"{_PYTHON_OVERRIDE}r = B(1).f()\n",
            "B", "unknown",
            id="python_temporary_object",
        ),
        # Явный вызов метода предка выполняет его без диспетчеризации.
        pytest.param(
            "java",
            "class A { int f() {return 1;} } "
            "class B extends A { int f() {return 2;} int g() {return super.f();} } "
            "class Main { public static void main(String[] args) { B b = new B(); b.g(); } }",
            "A", "explicit",
            id="java_super",
        ),
        pytest.param(
            "c++",
            "struct A { virtual int f() {return 1;} };\n"
            "struct B : A { int f() override {return 2;} int g() {return A::f();} };\n"
            "B* b = new B(); int r = b->g();",
            "A", "explicit",
            id="cpp_base_qualified",
        ),
        pytest.param(
            "python",
            f"{_PYTHON_OVERRIDE} def g(self):\n  return super().f()\nr = B(1).g()\n",
            "A", "explicit",
            id="python_super",
        ),
    ],
)
def test_find_correct_enters_override_of_object_class(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str, expected_owner: str, dispatch: str
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=20
    )
    assert output.result.result is True and not output.result.exceptions
    owners = {
        s.procedure_body.ast_id: s.owner.name
        for s in registry.call_signatures.values()
        if s.name == "f" and s.procedure_body is not None and s.owner is not None
    }
    entered = [
        owners[act.action.parent.ast_id]
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN" and act.action.parent.ast_id in owners
    ]
    assert entered == [expected_owner]
    skills = collect_skills(registry.code.ast, registry.trace_acts)
    [call] = [s for s in registry.call_signatures.values() if s.call and s.name == "f"]
    assert call.dispatch.value == dispatch
    fixed = dispatch in {"static", "non_virtual", "explicit"}
    assert ("call_ignores_object_class" in skills) == fixed
    if fixed:
        assert "overriding_method_executed" not in skills


def test_python_self_hiding_uses_each_call_frame(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "class A:\n def f(self):\n  return 1\n def g(self):\n  return self.f()\n"
        " def h(self):\n  x = A().g()\n  return self.g()\n"
        "class B:\n def f(self):\n  return 2\nclass D(B, A):\n pass\nx = D().h()\n",
        language="python", mode="full",
    )
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain")
    assert output.result.result is True and not output.result.exceptions
    bindings = call_bindings(registry.code.ast, registry.trace_acts)
    assert [
        (actual.lookup_owner, formal.owner) for _, actual, formal in bindings if actual.name == "f"
    ] == [(registry.types["A"], registry.types["A"]), (registry.types["D"], registry.types["B"])]
    skills = collect_skills(registry.code.ast, registry.trace_acts)
    assert "nearer_definition_hides_farther" in skills
    assert "overriding_method_executed" not in skills


def test_unknown_receiver_cannot_select_module_function(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "def f():\n return 0\n"
        "class A:\n def f(self):\n  return 1\n"
        "def run(a: A):\n return a.f()\nr = run(A())\n",
        language="python",
        mode="full",
    )
    signatures = [s for s in registry.call_signatures.values() if s.name == "f"]
    [call] = [s for s in signatures if s.call]
    assert call.lookup_owner is None
    reasons = fragment_rejections(registry, max_loop_iterations=10)
    assert any("класс объекта в вызове f не виден" in reason for reason in reasons)
    assert not any(site.call is call.call for site in call_graph(registry))

    _advance_to_call(tmp_path, registry, call)
    registry.variables["P"] = registry.trace_acts[-1]
    hint = solve_pipeline_reasoning(
        tmp_path, registry, model_dir="domain", tree="findCorrect", restore_exported_trace=False
    ).result
    assert any(e.exception_name == "UnknownReceiverClass" for e in hint.exceptions)

    [free] = [s.procedure_body for s in signatures if s.procedure_body and s.owner is None]
    [entry] = free.action_by_role("func_body")
    body = entry.expands_to()
    assert body is not None
    [action] = body.action_by_role("first")
    registry.variables["A"] = action
    check = solve_pipeline_reasoning(tmp_path, registry, model_dir="domain").result
    assert check.result is False


def test_find_correct_enters_module_function_from_python_method(tmp_path: Path) -> None:
    # f() в методе вызывает функцию модуля, одноимённый метод класса — только через self.
    registry = code_snippet_to_registry(
        "def f():\n return 0\n"
        "class A:\n def f(self):\n  return 1\n def g(self):\n  return f()\n"
        "r = A().g()\n",
        language="python",
        mode="full",
    )
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=20
    )
    assert output.result.result is True and not output.result.exceptions
    bodies = {
        s.procedure_body.ast_id: s.owner
        for s in registry.call_signatures.values()
        if s.name == "f" and s.procedure_body is not None
    }
    entered = [
        bodies[act.action.parent.ast_id]
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN" and act.action.parent.ast_id in bodies
    ]
    assert entered == [None]


@pytest.mark.parametrize(
    ("overloads", "argument"),
    [
        ("static int f(A x) {return 0;} static int f(Object x) {return 0;}", "new B()"),
        ("static int f(Object x) {return 0;}", "1"),
        # Точное соответствие уже расширения.
        ("static int f(long x) {return 0;} static int f(int x) {return 0;}", "1"),
    ],
)
def test_find_correct_chooses_overload_like_meaning_tree(
    tmp_path: Path, overloads: str, argument: str
) -> None:
    registry = code_snippet_to_registry(
        "class A {} class B extends A {} "
        f"class Main {{ {overloads} "
        f"public static void main(String[] args) {{ Integer v = 2; f({argument}); }} }}",
        language="java",
        mode="full",
    )
    [call] = [s for s in registry.call_signatures.values() if s.name == "f" and s.call]
    call_node = registry.code.get_node_by_id(call.ast_id)
    assert call_node is not None
    [expected] = [
        s.procedure_body
        for s in registry.call_signatures.values()
        if s.procedure_body is not None and s.ast_id == call_node.get("resolved_declaration_id")
    ]
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=20
    )
    assert output.result.result is True and not output.result.exceptions
    definitions = {
        s.procedure_body.ast_id
        for s in registry.call_signatures.values()
        if s.name == "f" and s.procedure_body is not None
    }
    entered = [
        act.action.parent.ast_id
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN" and act.action.parent.ast_id in definitions
    ]
    assert expected is not None and entered == [expected.ast_id]


@pytest.mark.parametrize("reverse", [False, True], ids=["original", "reversed"])
@pytest.mark.parametrize(
    ("language", "parameters", "statement", "expected"),
    [
        ("java", ("int", "long", "double"), "f(1);", "int"),
        ("java", ("long", "double"), "f(1);", None),
        ("java", ("long", "Object"), "f(1);", None),
        ("java", ("long", "boolean"), "f(1);", "long"),
        ("java", ("A", "B"), "f(new C());", "B"),
        ("java", ("A, A", "A, B"), "f(new C(), new C());", "A, B"),
        ("java", ("A, B", "B, A"), "f(new C(), new C());", None),
        ("java", ("int", "Integer"), "f(1);", "int"),
        ("java", ("int", "Integer"), "Integer v = 1; f(v);", "Integer"),
        ("java", ("Integer", "Object"), "f(1);", "Integer"),
        ("java", ("long", "Integer"), "f(1);", None),
        ("java", ("Object", "int"), "Integer v = 1; f(v);", None),
        ("java", ("long", "boolean"), "Integer v = 1; f(v);", "long"),
        ("c++", ("int", "long"), "f(1);", "int"),
        ("c++", ("int", "A*"), "f(1.5);", "int"),
        ("c++", ("int&", "double"), "int x = 1; f(x);", "int"),
        ("c++", ("int&", "double"), "const int x = 1; f(x);", "double"),
        ("c++", ("int&", "double"), "f(1);", "double"),
        ("c++", ("int&", "double"), "short x = 1; f(x);", "double"),
        ("c++", ("const int&", "double"), "f(1);", "int"),
        ("c++", ("A", "B"), "C c; f(c);", "B"),
        ("c++", ("A&", "B&"), "C c; f(c);", "B"),
        ("c++", ("A*", "B*"), "C* c = new C(); f(c);", "B*"),
        ("c++", ("const A*", "const B*"), "C* c = new C(); f(c);", "const B*"),
    ],
    ids=[
        "exact-java", "widening-java", "primitive-or-object-java", "only-conversion-java", "ancestor-java",
        "second-argument-java", "incomparable-java",
        "exact-primitive-java", "exact-wrapper-java", "boxed-ancestor-java", "boxing-priority-java",
        "unboxing-priority-java", "unboxing-widening-java",
        "exact-cpp", "only-conversion-cpp", "reference-cpp", "const-variable-cpp",
        "temporary-cpp", "reference-conversion-cpp", "const-reference-cpp",
        "ancestor-value-cpp", "ancestor-reference-cpp", "ancestor-pointer-cpp", "ancestor-const-pointer-cpp",
    ],
)
def test_hint_and_check_agree_on_overload(
    tmp_path: Path,
    language: SupportedProgrammingLanguage,
    parameters: tuple[str, ...],
    statement: str,
    expected: str | None,
    reverse: bool,
) -> None:
    modifier = "static " if language == "java" else ""
    declarations = []
    for types in parameters:
        args = ", ".join(f"{t} x{i}" for i, t in enumerate(types.split(", ")))
        declarations.append(f"{modifier}int f({args}) {{return 1;}}")
    definitions = " ".join(declarations[::-1] if reverse else declarations)
    if language == "java":
        code = (
            "class A {} class B extends A {} class C extends B {} "
            f"class Main {{ {definitions} public static void main(String[] args) {{ {statement} }} }}"
        )
    else:
        code = f"struct A {{}}; struct B : A {{}}; struct C : B {{}};\n{definitions}\n{statement}"
    registry = code_snippet_to_registry(code, language=language, mode="full")
    [call] = [s for s in registry.call_signatures.values() if s.name == "f" and s.call]
    _advance_to_call(tmp_path, registry, call)

    # Не восстанавливаем трассу после ответа, чтобы каждый выбор начинался с того же префикса.
    registry.variables["P"] = registry.trace_acts[-1]
    bodies: dict[int, str] = {}
    accepted: list[int] = []
    priority_used = False
    for signature in registry.call_signatures.values():
        body = signature.procedure_body
        if signature.name != "f" or body is None:
            continue
        bodies[body.ast_id] = ", ".join(arg.type.name for arg in signature.arguments if arg.type)
        [body_action] = body.action_by_role("func_body")
        block = body_action.expands_to()
        assert block is not None
        registry.variables["A"] = block.begin_action()
        result = solve_pipeline_reasoning(
            tmp_path, registry, model_dir="domain", json_trace=True, restore_exported_trace=False
        ).result
        assert not result.exceptions
        feedback = serialize_reasoning_result(result, language)
        texts = feedback["localizedExplanations"]
        assert isinstance(texts, dict)
        assert "${" not in str(texts)
        if result.result is True:
            accepted.append(body.ast_id)
            skills = feedback["skills"]
            assert isinstance(skills, list)
            priority_used = "overload_exact_match_preferred" in skills
        else:
            assert result.result is False
        if result.result is False or priority_used:
            assert texts["RU"]["explanations"] and texts["EN"]["explanations"]

    assert len(bodies) == len(parameters)
    if expected is None:
        assert not accepted
        registry.variables.pop("A")
        result = solve_pipeline_reasoning(tmp_path, registry, model_dir="domain", tree="findCorrect").result
        assert any(e.exception_name == "AmbiguousOrMissingProcedure" for e in result.exceptions)
        return
    assert [bodies[body_id] for body_id in accepted] == [expected]
    prefix = len(registry.trace_acts)
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    entered = [
        act.action.parent.ast_id
        for act in registry.trace_acts[prefix:]
        if act.action.rule.role == "BEGIN" and act.action.parent.ast_id in bodies
    ]
    assert entered == accepted
    assert has_overload_exact_match_preferred(registry.code.ast, registry.trace_acts) == priority_used


@pytest.mark.parametrize(
    ("parameter_type", "return_type", "diagnostics"),
    [
        ("boolean", "boolean", {"call_argument_type_matches"}),
        ("long", "int", {"call_exact_argument_preferred"}),
    ],
)
def test_main_explains_selected_overload(
    tmp_path: Path, parameter_type: str, return_type: str, diagnostics: set[str]
) -> None:
    result = "x" if parameter_type == "boolean" else "0"
    registry = code_snippet_to_registry(
        "class Main { static int f(int x) {return x;} "
        f"static {return_type} f({parameter_type} x) {{return {result};}} "
        "public static void main(String[] args) {f(1);} }",
        language="java",
        mode="full",
    )
    [wrong] = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.name == "f"
        and s.arguments[0].type is not None
        and s.arguments[0].type.name == parameter_type
    ]
    assert wrong.procedure_body is not None
    [body_action] = wrong.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    [selected] = body.action_by_role("first")
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(selected)],
        model_dir="domain",
        json_trace=True,
    )
    assert output.result.result is False and not output.result.exceptions
    feedback = serialize_reasoning_result(output.result, "java")
    skills = feedback["skills"]
    assert isinstance(skills, list)
    # Встроенные типы объявлены в языковом теге, а не в ситуации: имя берётся оттуда.
    assert f"тип {parameter_type}" in str(feedback["localizedExplanations"])
    explanation = collect_explanations_from_result(ExplanationType.ERROR, output.result)
    assert explanation is not None
    expected_skills = (
        {"overload_matches_arguments"}
        if parameter_type == "boolean"
        else {"overload_exact_match_preferred"}
    )
    assert explanation.skill_names() == expected_skills
    assert "overriding_method_executed" not in skills
    assert all(diagnostic in str(output.result.trace) for diagnostic in diagnostics)
    # f(int) точно подходит к аргументу, поэтому это не «более узкий» соперник.
    assert "call_most_specific_preferred" not in str(output.result.trace)


@pytest.mark.parametrize(
    ("overloads", "selected_type", "diagnostic", "explained"),
    [
        ("B|A", "A", "call_most_specific_preferred", "имеет тип A"),
    ],
)
def test_main_explains_most_specific_overload(
    tmp_path: Path,
    overloads: str,
    selected_type: str,
    diagnostic: str,
    explained: str,
) -> None:
    definitions = " ".join(f"static int f({t} x) {{return 0;}}" for t in overloads.split("|"))
    registry = code_snippet_to_registry(
        "class A {} class B extends A {} class C extends B {} "
        f"class Main {{ {definitions} public static void main(String[] args) {{f(new C());}} }}",
        language="java",
        mode="full",
    )
    [chosen] = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.arguments[0].type is not None
        and s.arguments[0].type.name == selected_type
    ]
    assert chosen.procedure_body is not None
    # Шаг студента - вход в выбранное определение.
    [selected] = chosen.procedure_body.action_by_role("BEGIN")
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = check_graph_stepwise_reasoning(
        tmp_path, registry, [TraceStep(selected)], model_dir="domain", json_trace=True
    )
    assert not output.result.exceptions
    feedback = serialize_reasoning_result(output.result, "java")
    assert output.result.result is False
    assert diagnostic in str(output.result.trace)
    assert explained in str(feedback["localizedExplanations"])
    explanation = collect_explanations_from_result(ExplanationType.ERROR, output.result)
    assert explanation is not None
    assert explanation.skill_names() == {"overload_exact_match_preferred"}


_JAVA_OVERRIDE = (
    "class A { int f() {return 1;} } class B extends A { int f() {return 2;} } "
    "class C extends B { int f() {return 3;} } "
    "class Main { public static void main(String[] args) { A a = new B(); a.f(); } }"
)
_JAVA_INHERITED_DEFAULT = (
    "interface I { default int f() {return 1;} } class A { public int f() {return 2;} } "
    "class B extends A implements I {} "
    "class Main { public static void main(String[] args) { I b = new B(); b.f(); } }"
)
_CPP_OVERRIDE = (
    "struct A { {virtual} int f() {return 1;} }; struct B : A { int f() {return 2;} };\n"
    "A* p = new B(); int r = p->f();"
)


@pytest.mark.parametrize("receiver", ["A", "B", "I"])
def test_java_interface_priority_skills(tmp_path: Path, receiver: str) -> None:
    concrete = "A" if receiver == "A" else "B"
    code = _JAVA_INHERITED_DEFAULT.replace("I b = new B()", f"{receiver} b = new {concrete}()")
    registry = code_snippet_to_registry(code, language="java", mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain")
    assert output.result.result is True and not output.result.exceptions
    skills = collect_skills(registry.code.ast, registry.trace_acts)
    assert ("overriding_method_executed" in skills) == (receiver != "A")
    assert "nearer_definition_hides_farther" not in skills


@pytest.mark.parametrize(
    ("language", "code", "selected_owner", "diagnostic", "explained"),
    [
        pytest.param(
            "c++", _CPP_OTHER_BASE, "X", "call_owner_matches",
            "метод класса X не переопределяет ни один метод класса A", id="cpp_other_base",
        ),
        pytest.param("c++", _CPP_VIRTUAL_DIAMOND, "Y", None, None, id="cpp_virtual_diamond"),
        pytest.param(
            "c++", _CPP_VIRTUAL_DIAMOND.replace("A* p = new B(); int r = p->f();", "B b; X& x = b; A& a = x; a.f();"),
            "Y", None, None, id="cpp_virtual_diamond_reference",
        ),
        pytest.param(
            "python", _PYTHON_DIAMOND, "A", "call_hidden_method",
            "раньше встречается класс Y", id="python_single_override_diamond",
        ),
        pytest.param(
            "c++", _CPP_VIRTUAL_DIAMOND.replace("A* p", "B* p"), "A", "call_hidden_method",
            "раньше встречается класс Y", id="cpp_virtual_diamond_lookup",
        ),
        pytest.param(
            "c++", _CPP_VIRTUAL_DIAMOND, "A", "call_owner_preferred",
            "Для объекта типа B выполняется", id="cpp_virtual_diamond_base",
        ),
        pytest.param("java", _JAVA_OVERRIDE, "B", None, None, id="java_object_class"),
        pytest.param(
            "java", _JAVA_INHERITED_DEFAULT.replace("I b = new B()", "A b = new A()"),
            "I", "call_owner_matches", "Тип I к ним не относится", id="java_interface_outside_lookup",
        ),
        *[
            pytest.param(
                "java", _JAVA_INHERITED_DEFAULT.replace("I b =", f"{receiver} b ="),
                owner, diagnostic, text, id=f"java_interface_via_{receiver}_select_{owner}",
            )
            for receiver in ("B", "I")
            for owner, diagnostic, text in (
                ("A", None, "Класс объекта наследует метод f от класса A"),
                ("I", "call_owner_preferred", "Выбран метод f интерфейса I"),
            )
        ],
        pytest.param(
            "java",
            "interface I { int f(); } class B implements I { public int f() {return 2;} } "
            "class Main { public static void main(String[] args) { I b = new B(); b.f(); } }",
            "B", None, None, id="java_interface_receiver",
        ),
        pytest.param(
            "java",
            _JAVA_OVERRIDE.replace(
                "class A { int f() {return 1;} }", "abstract class A { abstract int f(); }"
            ),
            "B", None, None, id="java_abstract",
        ),
        pytest.param(
            "c++", _CPP_OVERRIDE.replace("{virtual} int f() {return 1;}", "virtual int f() = 0;"),
            "B", None, None, id="cpp_abstract",
        ),
        pytest.param(
            "java",
            _JAVA_OVERRIDE.replace("class A {", "class A { int g() {return f();}").replace(
                "a.f();", "a.g();"
            ),
            "A", "call_owner_preferred", "для того же объекта класса B", id="java_implicit_this",
        ),
        pytest.param(
            "java", _JAVA_OVERRIDE, "A", "call_owner_preferred",
            "Для объекта типа B выполняется", id="java_declared_type",
        ),
        pytest.param(
            "java", _JAVA_OVERRIDE, "C", "call_owner_matches",
            "Тип C к ним не относится", id="java_subclass_of_object",
        ),
        pytest.param(
            "c++", _CPP_OVERRIDE.replace("{virtual}", "virtual"), "A", "call_owner_preferred",
            "Для объекта типа B выполняется", id="cpp_virtual_declared_type",
        ),
        pytest.param(
            "c++", _CPP_OVERRIDE.replace("{virtual} ", ""), "B", "call_owner_matches",
            "поиск метода f начинается с класса A", id="cpp_non_virtual_object_class",
        ),
        pytest.param(
            "c++", _CPP_VIRTUAL_ONLY_IN_DERIVED, "B", "call_owner_matches",
            "Метод класса B не подходит", id="cpp_virtual_only_in_derived",
        ),
        pytest.param(
            "c++", _CPP_VIRTUAL_ONLY_IN_DERIVED, "A", None,
            "метод f ищут в классе A", id="cpp_non_virtual_hint",
        ),
        pytest.param(
            "c++", _CPP_OVERRIDE.replace("{virtual}", "virtual").replace("p->f()", "p->A::f()"), "B",
            "call_owner_matches", "Метод класса B не подходит", id="cpp_explicit",
        ),
        pytest.param(
            "java", _JAVA_STATIC.replace("B.f();", "A a = new B(); a.f();"), "B",
            "call_owner_matches", "Метод класса B не подходит", id="java_static_through_instance",
        ),
        pytest.param(
            "java", _JAVA_STATIC, "A", "call_owner_preferred",
            "раньше, чем выбранный метод класса A", id="java_static_ancestor",
        ),
        pytest.param(
            "java", _JAVA_STATIC, "B", None,
            "метод f ищут в классе B", id="java_static_hint",
        ),
        pytest.param(
            "c++",
            "struct A { int f(int x) {return 1;} }; "
            "struct B : A { int f(int x) {return 2;} int f(double x) {return 3;} }; "
            "struct C : B {};\nC c; int r = c.f(1);",
            "A", "call_hidden_method", "раньше встречается класс B", id="cpp_hidden_by_overloads",
        ),
        pytest.param(
            "python", f"{_PYTHON_OVERRIDE}a = B(1)\nr = a.f()\n", "A", "call_hidden_method",
            "Метод f класса A скрыт", id="python_hidden",
        ),
        pytest.param(
            "python", f"{_PYTHON_OVERRIDE}a: A = B(1)\nr = a.f()\n", "A", "call_hidden_method",
            "Метод f класса A скрыт", id="python_declared_type",
        ),
    ],
)
def test_main_checks_override_by_object_class(
    tmp_path: Path,
    language: SupportedProgrammingLanguage,
    code: str,
    selected_owner: str,
    diagnostic: str | None,
    explained: str | None,
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    actual = next(s for s in registry.call_signatures.values() if s.call and s.name == "f")
    [selected] = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.name == actual.name
        and s.owner is not None
        and s.owner.name == selected_owner
    ]
    assert selected.procedure_body is not None
    [body_action] = selected.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    _advance_to_call(tmp_path, registry, actual)
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(body.begin_action())],
        model_dir="domain",
        json_trace=True,
    )
    assert not output.result.exceptions
    feedback = serialize_reasoning_result(output.result, language)
    assert output.result.result is (diagnostic is None)
    if diagnostic is not None:
        assert diagnostic in str(output.result.trace)
    texts = feedback["localizedExplanations"]
    assert isinstance(texts, dict) and "${" not in str(texts)
    if explained is None:
        assert "overriding_method_executed" in str(feedback["skills"])
        assert "Объект относится к классу B" in str(texts["RU"])
        assert "implementation of method f" in str(texts["EN"])
        return
    assert explained in str(texts["RU"])
    if code == _CPP_OTHER_BASE:
        assert "method in class X does not override any method of A" in str(texts["EN"])
    elif diagnostic == "call_owner_matches" and not actual.fixed_dispatch:
        assert f"Type {selected_owner} is not one of them" in str(texts["EN"])
    if code in (_JAVA_INHERITED_DEFAULT, _JAVA_INHERITED_DEFAULT.replace("I b =", "B b =")):
        if diagnostic:
            assert "takes precedence over the interface implementation" in str(texts["EN"])
            assert "класса A" not in str(texts["RU"]) and "class A" not in str(texts["EN"])
        else:
            assert "inherits f from class A" in str(texts["EN"])
    if actual.uses_current_object and diagnostic == "call_owner_preferred":
        assert "same object of class B" in str(texts["EN"])
    if actual.fixed_dispatch and diagnostic != "call_hidden_method":
        assert "call_ignores_object_class" in str(feedback["skills"])
        assert "overriding_method_executed" not in str(feedback["skills"])
        if diagnostic == "call_owner_preferred":
            assert "before the selected method of class A" in str(texts["EN"])
        else:
            assert "object's class does not affect which body runs" in str(texts["EN"])


@pytest.mark.parametrize(
    ("language", "code", "receiver", "hidden"),
    [
        (
            "c++",
            (
                "struct A { int f(double x) {return 1;} }; "
                "struct B : A { int f(int x) {return 2;} };\nB b; int r = b.f(1.5);"
            ),
            "B", True,
        ),
        (
            "python",
            (
                "class A:\n def f(self, x):\n  return 1\n"
                "class B(A):\n def f(self, x, y=0):\n  return 2\nb: A = B()\nr = b.f(1)\n"
            ),
            "B", True,
        ),
        pytest.param("python", _PYTHON_SIBLINGS + "r = D().f(1)\n", "D", True, id="python_mro"),
        pytest.param("python", _PYTHON_SIBLINGS + "r = B().f(1)\n", "B", False, id="python_mro_outside_lookup"),
    ],
)
def test_hidden_method_is_excluded_before_overload_resolution(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str, receiver: str, hidden: bool
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    [call] = [s for s in registry.call_signatures.values() if s.call and s.name == "f"]
    if language == "python":
        assert call.declared_owner is None
        assert call.object_class is registry.types[receiver]
        assert call.lookup_owner is call.object_class
        _, loqi = registry_to_loqi(registry)
        assert "hasDeclaredOwner(" not in loqi
    else:
        assert call.declared_owner is registry.types[receiver]
    _advance_to_call(tmp_path, registry, call)
    registry.variables["P"] = registry.trace_acts[-1]
    skill = "nearer_definition_hides_farther"
    for owner in ("A", "B"):
        [selected] = [
            s for s in registry.call_signatures.values()
            if s.procedure_body and s.name == "f" and s.owner is registry.types[owner]
        ]
        assert selected.procedure_body is not None
        if receiver == "D" and owner == "B":
            assert not selected.overrides
            assert [s.owner for s in selected.hides] == [registry.types["A"]]
        [body_action] = selected.procedure_body.action_by_role("func_body")
        body = body_action.expands_to()
        assert body is not None
        action = body.begin_action()
        if not action.is_opaque:
            [action] = body.action_by_role("first")
        registry.variables["A"] = action
        result = solve_pipeline_reasoning(
            tmp_path, registry, model_dir="domain", json_trace=True, restore_exported_trace=False
        ).result
        feedback = serialize_reasoning_result(result, language)
        assert not result.exceptions and result.result is (owner == "B"), feedback["explanations"]
        texts = feedback["localizedExplanations"]
        assert isinstance(texts, dict) and "${" not in str(texts)
        assert (skill in str(feedback["skills"])) == hidden, texts
        if not hidden:
            continue
        assert "overload_" not in str(feedback["skills"])
        if owner == "A":
            assert "Метод f класса A скрыт" in str(texts["RU"])
            assert "method f in class A is hidden" in str(texts["EN"])
        else:
            assert "класс B" in str(texts["RU"])
            assert "Class B" in str(texts["EN"])
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    skills = collect_skills(registry.code.ast, registry.trace_acts)
    assert (skill in skills) == hidden
    assert not skills.intersection({"overload_matches_arguments", "overload_exact_match_preferred"})


@pytest.mark.parametrize(
    ("statement", "by_reference", "diagnostic", "ru", "en"),
    [
        ("int x = 1; f(0, x);", True, None, "", ""),
        ("f(0, 1);", False, None, "", ""),
        ("const int x = 1; f(0, x);", True, "call_reference_const", "только для чтения", "read-only"),
        ("f(0, 1);", True, "call_reference_value", "временное значение", "temporary value"),
        ("short x = 1; f(0, x);", True, "call_reference_type", "типа short", "type short"),
    ],
)
def test_main_checks_mutable_reference(
    tmp_path: Path, statement: str, by_reference: bool, diagnostic: str | None, ru: str, en: str
) -> None:
    registry = code_snippet_to_registry(
        "int f(int n, int& x) {return 1;} int f(int n, double x) {return 2;}\n" + statement,
        language="c++",
        mode="full",
    )
    [actual] = [s for s in registry.call_signatures.values() if s.call]
    [chosen] = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body and s.arguments[1].passed_by_explicit_reference == by_reference
    ]
    assert chosen.procedure_body is not None
    [action] = chosen.procedure_body.action_by_role("func_body")
    body = action.expands_to()
    assert body is not None
    _advance_to_call(tmp_path, registry, actual)
    output = check_graph_stepwise_reasoning(
        tmp_path, registry, [TraceStep(body.begin_action())], model_dir="domain", json_trace=True
    )
    assert not output.result.exceptions
    assert output.result.result is (diagnostic is None)
    if diagnostic:
        assert diagnostic in str(output.result.trace)
        feedback = serialize_reasoning_result(output.result, "c++")
        texts = feedback["localizedExplanations"]
        assert isinstance(texts, dict)
        assert ru in str(texts["RU"]) and en in str(texts["EN"])
        assert "${" not in str(texts)
        assert "overload_matches_arguments" in str(feedback["skills"])


def test_main_checks_later_argument_types(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "class Main { static int f(int x, boolean y) {return x;} static int f(int x, int y) {return y;} public static void main(String[] args) {f(1, true);} }",
        language="java",
        mode="full",
    )
    wrong = next(
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.name == "f"
        and s.arguments[1].type is registry.types["int"]
    )
    assert wrong.procedure_body is not None
    [body_action] = wrong.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    [selected] = body.action_by_role("first")
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(selected)],
        model_dir="domain",
        json_trace=True,
        time_limit_seconds=10,
    )
    assert output.result.result is False and not output.result.exceptions
    assert "call_argument_type_matches" in str(output.result.trace)


def test_unknown_types_do_not_choose_an_arbitrary_overload(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "class Main { static int f(int x) {return x;} static boolean f(boolean x) {return x;} public static void main(String[] args) {f(1);} }",
        language="java",
        mode="full",
    )
    actual = next(s for s in registry.call_signatures.values() if s.call is not None)
    actual.arguments[0].type = None
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = solve_pipeline_reasoning(
        tmp_path,
        registry,
        model_dir="domain",
        tree="findCorrect",
        time_limit_seconds=10,
    )
    assert any(
        error.exception_name == "AmbiguousOrMissingProcedure"
        for error in output.result.exceptions
    )
    assert not any(act.action.parent.rule.kind.procedure for act in registry.trace_acts)


@pytest.mark.parametrize(
    ("language", "code", "expected_owner"),
    [
        (
            "java",
            (
                "class A { int f(int x) {return x;} } "
                "class B extends A { int f(int x) {return x + 1;} } "
                "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }"
            ),
            "B",
        ),
        (
            "java",
            (
                "class A { int f(int x) {return x;} } "
                "class B extends A { int f(boolean x) {return 0;} } "
                "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }"
            ),
            "A",
        ),
        (
            "python",
            (
                "class A:\n def f(self, x):\n  return x\n"
                "class B(A):\n def f(self, x):\n  return x + 1\n"
                "b: B = B()\nb.f(1)\n"
            ),
            "B",
        ),
    ],
)
def test_find_correct_prefers_more_specific_owner_for_same_parameters(
    tmp_path: Path,
    language: SupportedProgrammingLanguage,
    code: str,
    expected_owner: str,
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=5
    )
    assert output.result.result is True and not output.result.exceptions
    entered = {
        act.action.parent.ast_id
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN"
        and act.action.parent.rule.kind.procedure
    }
    assert entered == {
        signature.procedure_body.ast_id
        for signature in registry.call_signatures.values()
        if signature.procedure_body is not None
        and signature.name == "f"
        and signature.owner is not None
        and signature.owner.name == expected_owner
    }


@pytest.mark.parametrize(
    (
        "definitions",
        "selected_owner",
        "selected_name",
        "parameter_types",
        "diagnostic",
        "skill",
    ),
    [
        # Другое имя — не выбор определения: тело g выполняется только при своём вызове.
        (
            "class A { static int f(int x) {return x;} static int g(int x) {return x;} }",
            "A",
            "g",
            ("int",),
            None,
            "function_body_runs_on_call",
        ),
        (
            (
                "class A { static int f(int x) {return x;} } "
                "class Other { static int f(int x) {return x;} }"
            ),
            "Other",
            "f",
            ("int",),
            "call_owner_matches",
            "method_found_in_receiver_hierarchy",
        ),
        (
            "class A { static int f(int x) {return x;} static int f(int x, int y) {return y;} }",
            "A",
            "f",
            ("int", "int"),
            "call_argument_count_matches",
            "overload_matches_arguments",
        ),
        (
            "class A { static int f(int x) {return x;} static int f(boolean x) {return 0;} }",
            "A",
            "f",
            ("boolean",),
            "call_argument_type_matches",
            "overload_matches_arguments",
        ),
    ],
)
def test_main_diagnoses_wrong_procedure_signature(
    tmp_path: Path,
    definitions: str,
    selected_owner: str,
    selected_name: str,
    parameter_types: tuple[str, ...],
    diagnostic: str | None,
    skill: str,
) -> None:
    registry = code_snippet_to_registry(
        definitions
        + " class Main { public static void main(String[] args) {A.f(1);} }",
        language="java",
        mode="full",
    )
    wrong = next(
        signature
        for signature in registry.call_signatures.values()
        if signature.procedure_body is not None
        and signature.name == selected_name
        and signature.owner is not None
        and signature.owner.name == selected_owner
        and tuple(
            argument.type.name if argument.type else None
            for argument in signature.arguments
        )
        == parameter_types
    )
    assert wrong.procedure_body is not None
    [body_action] = wrong.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(body.begin_action())],
        model_dir="domain",
        json_trace=True,
    )
    assert output.result.result is False and not output.result.exceptions
    assert diagnostic is None or diagnostic in str(output.result.trace)
    explanation = collect_explanations_from_result(ExplanationType.ERROR, output.result)
    assert explanation is not None
    assert explanation.skill_names() == {skill}


@pytest.mark.parametrize("parameter_type", ["int", "long"])
def test_main_explains_wrong_inherited_definition(
    tmp_path: Path,
    parameter_type: str,
) -> None:
    registry = code_snippet_to_registry(
        f"class A {{ int f({parameter_type} x) {{return 0;}} }} "
        f"class B extends A {{ int f({parameter_type} x) {{return 1;}} }} "
        "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }",
        language="java",
        mode="full",
    )
    wrong = next(
        signature
        for signature in registry.call_signatures.values()
        if signature.procedure_body is not None
        and signature.name == "f"
        and signature.owner is registry.types["A"]
    )
    assert wrong.procedure_body is not None
    [body_action] = wrong.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(body.begin_action())],
        model_dir="domain",
        json_trace=True,
    )
    assert output.result.result is False and not output.result.exceptions
    assert "call_owner_preferred" in str(output.result.trace)
    assert "call_exact_argument_preferred" not in str(output.result.trace)
    explanation = collect_explanations_from_result(ExplanationType.ERROR, output.result)
    assert explanation is not None
    assert explanation.skill_names() == {"overriding_method_executed"}


def _advance_to_call(tmp_path: Path, registry: SituationRegistry, actual: CallSignature) -> None:
    """Accept hinted steps until the next correct step is the entry of the actual call."""
    assert actual.call is not None
    for _ in range(10):
        hint = find_graph_next_correct_action(tmp_path, registry, model_dir="domain")
        assert hint.action is not None
        if hint.action is actual.call.begin_action():
            return
    pytest.fail("Call entry was not reached")


@pytest.mark.parametrize(
    ("code", "known_types", "expected_skills"),
    [
        (
            (
                "class Main { static int f(int x) {return x;} "
                "public static void main(String[] args) {f(1);} }"
            ),
            True,
            set(),
        ),
        (
            (
                "class Main { static int f(int x) {return x;} "
                "static int f(long x) {return 0;} "
                "public static void main(String[] args) {f(1);} }"
            ),
            True,
            {"overload_matches_arguments", "overload_exact_match_preferred"},
        ),
        (
            (
                "class Main { static int f(int x, int y) {return x;} "
                "public static void main(String[] args) {f(1, 2);} }"
            ),
            False,
            set(),
        ),
        (
            (
                "class Main { static int f() {return 1;} "
                "public static void main(String[] args) {f();} }"
            ),
            True,
            set(),
        ),
        (
            (
                "class Main { static long f(long x) {return x;} "
                "public static void main(String[] args) {f(1);} }"
            ),
            True,
            set(),
        ),
        (
            (
                "class Main { static int f(int x) {return x;} "
                "public static void main(String[] args) {f(1);} }"
            ),
            False,
            set(),
        ),
        (
            (
                "class A { static int f(int x) {return x;} } "
                "class Other { static int f(int x) {return x;} } "
                "class Main { public static void main(String[] args) {A.f(1);} }"
            ),
            True,
            {"method_found_in_receiver_hierarchy"},
        ),
        (
            (
                "class A { int f(int x) {return x;} } "
                "class B extends A { int f(int x) {return x;} } "
                "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }"
            ),
            True,
            {"overriding_method_executed"},
        ),
        (
            (
                "class A { int f(int x) {return x;} } class B extends A {} "
                "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }"
            ),
            True,
            set(),
        ),
        (
            (
                "class A { int f(boolean x) {return 0;} } "
                "class B extends A { int f(int x) {return x;} } "
                "class Main { public static void main(String[] args) {B b = new B(); b.f(1);} }"
            ),
            True,
            {"overload_matches_arguments"},
        ),
        (
            (
                "class A {} class B extends A {} class C extends B {} "
                "class Main { static int f(B x) {return 0;} static int f(A x) {return 0;} "
                "public static void main(String[] args) {f(new C());} }"
            ),
            True,
            {"overload_matches_arguments", "overload_exact_match_preferred"},
        ),
        (
            _JAVA_INHERITED_DEFAULT.replace("I b = new B()", "A b = new A()"),
            True,
            {"method_found_in_receiver_hierarchy"},
        ),
    ],
    ids=[
        "single_definition",
        "exact_over_conversion",
        "partly_unknown",
        "no_arguments",
        "conversion",
        "unknown",
        "other_class",
        "override",
        "inherited",
        "inherited_overload",
        "most_specific",
        "interface_outside_lookup",
    ],
)
def test_main_confirms_call_skills_only_for_real_choice(
    tmp_path: Path, code: str, known_types: bool, expected_skills: set[str]
) -> None:
    registry = code_snippet_to_registry(code, language="java", mode="full")
    actual = next(s for s in registry.call_signatures.values() if s.call is not None)
    assert actual.call is not None
    formals = [
        s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None and s.name == actual.name
    ]
    formal = next((s for s in formals if s.owner is actual.lookup_owner), formals[0])
    assert formal.procedure_body is not None
    [body_action] = formal.procedure_body.action_by_role("func_body")
    body = body_action.expands_to()
    assert body is not None
    if not known_types:
        actual.arguments[0].type = None
    _advance_to_call(tmp_path, registry, actual)
    output = check_graph_stepwise_reasoning(
        tmp_path,
        registry,
        [TraceStep(body.begin_action())],
        model_dir="domain",
        json_trace=True,
    )
    assert output.result.result is True and not output.result.exceptions
    feedback = serialize_reasoning_result(output.result)
    all_call_skills = {
        "nearer_definition_hides_farther",
        "method_found_in_receiver_hierarchy",
        "overriding_method_executed",
        "overload_matches_arguments",
        "overload_exact_match_preferred",
    }
    skills = feedback["skills"]
    assert isinstance(skills, list)
    assert set(skills) & all_call_skills == expected_skills
    assert isinstance(output.result.trace, dict)
    for element in nested_trace_elements(output.result.trace):
        metadata = element.get("metadata") or []
        if any(
            entry.get("name") == "skill" and entry.get("value") in all_call_skills
            for entry in metadata
        ):
            assert element["nodeType"] == "BranchResultNode"
            assert element["nodeResult"] == "CORRECT"


def test_find_correct_uses_signature_types_instead_of_ast_resolution(
    tmp_path: Path,
) -> None:
    registry = code_snippet_to_registry(
        "class Main { static int f(int x) {return x;} "
        "static boolean f(boolean x) {return x;} "
        "public static void main(String[] args) {f(1);} }",
        language="java",
        mode="full",
    )
    actual = next(s for s in registry.call_signatures.values() if s.call is not None)
    expected = next(
        s.procedure_body
        for s in registry.call_signatures.values()
        if s.procedure_body is not None
        and s.name == "f"
        and s.arguments[0].type is registry.types["boolean"]
    )
    # Change the situation types without changing the AST or its resolved declaration.
    actual.arguments[0].type = registry.types["boolean"]
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=5
    )
    assert output.result.result is True and not output.result.exceptions
    entered = [
        act.action.parent
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN"
        and act.action.parent.rule.kind.procedure
    ]
    assert entered == [expected]
