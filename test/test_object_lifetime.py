from pathlib import Path

import pytest

from src.coderenderer.html import extract_buttons_from_context, prepare_html_context
from src.generator.helpers.ui_trace import resolve_button_action
from src.generator.skills import call_bindings
from src.generator.utilities import code_snippet_to_registry
from src.helpers.tpg.reasoning import (
    TraceStep,
    check_graph_stepwise_reasoning,
    find_graph_next_correct_action,
    solve_graph_full_reasoning,
)
from src.model.rules import InterruptionType
from src.types import SupportedProgrammingLanguage
from test.playground.app import serialize_reasoning_result


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (
            "struct A { A() {} ~A() {} }; struct B : virtual A { B() {} ~B() {} }; struct C : B { C() {} ~C() {} }; int main(){ C c; }",
            ["C", "A", "B", "~C", "~B", "~A"],
        ),
        ("struct A { A() {} ~A() {} }; int main(){ A* p = new A(); delete p; }", ["A", "~A"]),
        (
            "struct A { A(){} ~A(){} }; struct B:A { B(){} ~B(){return;} }; int main(){B b;}",
            ["B", "A", "~B", "~A"],
        ),
        (
            "struct A { A() {} ~A() {} }; void f(){ A x; if(true) return; A y; } int main(){ f(); }",
            ["f", "A", "~A"],
        ),
        (
            "struct A{ A(){} ~A(){} }; struct B{ B(){throw 1;} ~B(){} }; struct C { A a; B b; C() {} ~C(){} }; int main(){ try{C c;}catch(int e){ int y = 2; } }",
            ["C", "A", "B", "~A"],
        ),
        (
            "struct A{ A(){} ~A(){} }; struct B{ B(){throw 1;} ~B(){} }; struct C { A a; B b; ~C(){} }; int main(){ try{C c;}catch(int e){ int y = 2; } }",
            ["A", "B", "~A"],
        ),
        (
            "struct A{ A(){} ~A(){} }; struct C { A a; C(){ throw 1; } ~C(){} }; int main(){ try{C c;}catch(int e){ int y = 2; } }",
            ["C", "A", "~A"],
        ),
        (
            "struct A { A(){} ~A(){} }; struct B { B(){} }; struct C { A a; B b; C(){} ~C(){} }; int main(){ try { C c; throw 1; } catch(int e){ int y = 2; } }",
            ["C", "A", "B", "~C", "~A"],
        ),
        (
            "struct A { A(){} ~A(){} }; struct X { X(){} ~X(){} }; struct C { A a; C(){ throw 1; } ~C(){} }; int main(){ try { X x; C c; } catch(int e){ int y = 2; } }",
            ["X", "C", "A", "~A", "~X"],
        ),
        ("struct A { A() {} ~A() {} }; int main() { for(A x; ; ) { A a; break; } }", ["A", "A", "~A", "~A"]),
        ("struct A { A() {} ~A() {} }; int main() { A x; A y; }", ["A", "A", "~A", "~A"]),
        ("struct A { A() {} ~A() {} }; int main() { A x; }", ["A", "~A"]),
        ("struct A { A() {} ~A() {} }; int main() { A x; return 0; A y; }", ["A", "~A"]),
        (
            "struct A { A() {} ~A() {} }; struct B : A { A field; }; int main() { B b; A x; if (true) { A y; } return 0; }",
            ["A"] * 4 + ["~A"] * 4,
        ),
        (
            "struct A { A(int n) {} ~A() {} }; struct B : A { A field; B(int n) : field(n), A(n) {} ~B() {} }; int main() { B b(2); return 0; }",
            ["B", "A", "A", "~B", "~A", "~A"],
        ),
    ],
)
def test_cpp_lifetime(tmp_path: Path, code: str, expected: list[str]) -> None:
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    result = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain", tag="cpp").result
    trace = [(a.action.parent.ast_id, a.action.rule.role) for a in registry.trace_acts]
    assert result.result is True and not result.exceptions, (result.exceptions, trace)
    bindings = list(call_bindings(registry.code.ast, registry.trace_acts))
    assert [formal.name for _, _, formal in bindings] == expected, trace


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("A x, y;", ["x.A()", "y.A()", "y.~A()", "x.~A()"]),
        (
            "int i=0; for(A x; i < 2; i++) { A a; continue; }",
            ["x.A()", "a.A()", "a.~A()", "a.A()", "a.~A()", "x.~A()"],
        ),
        ("B b;", ["b.A.A()", "b.field.A()", "b.field.~A()", "b.A.~A()"]),
        ("for (A x, y; ; ) { A a; break; }", ["x.A()", "y.A()", "a.A()", "a.~A()", "y.~A()", "x.~A()"]),
    ],
)
def test_distinct_implicit_calls(tmp_path: Path, statement: str, expected: list[str]) -> None:
    code = "struct A { A() {} ~A() {} }; struct B : A { A field; }; int main() {" + statement + "}"
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    result = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain", tag="cpp").result
    assert result.result is True and not result.exceptions
    bindings = call_bindings(registry.code.ast, registry.trace_acts)
    assert [registry.code.code_piece(actual.ast_id) for _, actual, _ in bindings] == expected


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("A x; A y(1);", ["x.A()", "y.A(1)", "x.~A()"]),
        ("A x, y(1);", ["x.A()", "y.A(1)", "x.~A()"]),
        ("A x, y, z(1);", ["x.A()", "y.A()", "z.A(1)", "y.~A()", "x.~A()"]),
        ("for (A y(1); ; ) { break; }", ["y.A(1)"]),
        ("for (A x, y(1); ; ) { break; }", ["x.A()", "y.A(1)", "x.~A()"]),
        ("A x, y(f());", ["x.A()", "f()", "x.~A()"]),
        ("for (A x, y(f()); ; ) { break; }", ["x.A()", "f()", "x.~A()"]),
        ("for (A x; ; ) { A y(1); }", ["x.A()", "y.A(1)", "x.~A()"]),
        ("for (A x, y; ; ) { break; } A z;", ["x.A()", "y.A()", "y.~A()", "x.~A()", "z.A()", "z.~A()"]),
        (
            "int i=0; for (A x; i < 2; i++) { A a; continue; }",
            ["x.A()", "a.A()", "a.~A()", "a.A()", "a.~A()", "x.~A()"],
        ),
    ],
)
def test_throw_during_local_initialization(tmp_path: Path, statement: str, expected: list[str]) -> None:
    code = (
        "struct A { A() {} A(int n) { throw 1; } ~A() {} }; int f() { throw 1; } "
        f"int main() {{ try {{ {statement} }} catch (int e) {{ int caught = 1; }} }}"
    )
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    result = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain", tag="cpp").result
    assert result.result is True and not result.exceptions
    bindings = call_bindings(registry.code.ast, registry.trace_acts)
    assert [registry.code.code_piece(actual.ast_id) for _, actual, _ in bindings] == expected


@pytest.mark.parametrize(
    "statement",
    ["A a; throw 1;", "B b;", "f();"],
    ids=["cleanup", "rollback", "nested_call"],
)
def test_second_exception_terminates_unwinding(tmp_path: Path, statement: str) -> None:
    code = (
        "struct X { X(){} ~X(){} }; struct A { A(){} ~A() noexcept(false) { throw 2; } }; "
        "struct B { A a; B(){ throw 1; } }; "
        "void f(){ A a; throw 1; } "
        f"int main(){{ try {{ X x; {statement} }} catch(int e) {{ int caught = 1; }} }}"
    )
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    for _ in range(30):
        state = registry.trace_state
        if state.interruption_mode is InterruptionType.EXCEPTION and state.suspended is not None:
            break
        hint = find_graph_next_correct_action(tmp_path, registry, model_dir="domain", tag="cpp")
        assert not hint.finished
    else:
        pytest.fail("Не достигнут второй throw")
    before = registry.clone()
    hint = find_graph_next_correct_action(tmp_path, registry, model_dir="domain", tag="cpp")
    assert hint.finished and hint.action is None
    assert not any(act.action.rule.role == "handler" for act in registry.trace_acts)
    calls = [formal.name for _, _, formal in call_bindings(registry.code.ast, registry.trace_acts)]
    assert "~A" in calls and "~X" not in calls
    assert registry.trace_state.interruption_mode is InterruptionType.FATAL
    assert registry.trace_state.interruption_semantic is None and registry.trace_state.suspended is None
    assert "everything_evaluated" in str(hint.output.result.trace)
    assert registry.trace_acts[-1].action is registry.trace_acts[0].action.parent.end_action()

    handler = before.find_actions(role="handler")[0]
    checked = check_graph_stepwise_reasoning(
        tmp_path, before, [TraceStep(handler)], model_dir="domain", tag="cpp", json_trace=True
    )
    assert checked.result.result is True and not checked.result.exceptions
    assert before.trace_state.interruption_mode is InterruptionType.FATAL
    assert not any(act.action is handler for act in before.trace_acts)
    assert "everything_evaluated" in str(checked.result.trace)
    texts = serialize_reasoning_result(checked.result, "c++")["localizedExplanations"]
    assert isinstance(texts, dict)
    assert "второе исключение" in str(texts["RU"]) and "second exception" in str(texts["EN"])
    assert "std::terminate()" in str(texts["RU"]) and "std::terminate()" in str(texts["EN"])


@pytest.mark.parametrize(
    ("body", "statement", "caught_type", "handlers"),
    [
        ("try { throw 2; } catch(int e) {}", "throw true;", "bool", 2),
        ("throw 2;", "", "int", 1),
    ],
)
def test_destructor_exception_without_termination(
    tmp_path: Path, body: str, statement: str, caught_type: str, handlers: int
) -> None:
    code = (
        f"struct A {{ A(){{}} ~A() noexcept(false) {{ {body} }} }}; "
        f"int main(){{ try {{ A a; {statement} }} catch({caught_type} e) {{}} }}"
    )
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    solve_graph_full_reasoning(tmp_path, registry, model_dir="domain", tag="cpp")
    assert sum(act.action.rule.role == "handler" for act in registry.trace_acts) == handlers
    assert registry.trace_state.interruption_mode is InterruptionType.NONE
    assert registry.trace_state.suspended is None


def test_lifetime_buttons_and_hints(tmp_path: Path) -> None:
    code = "struct A { A() {} ~A() {} }; int main() { A x; return 0; A y; }"
    registry = code_snippet_to_registry(code, language="c++", mode="full")
    hints = code_snippet_to_registry(code, language="c++", mode="full")
    buttons = extract_buttons_from_context(prepare_html_context(registry.code))
    actions = [resolve_button_action(registry, b) for b in buttons]
    assert len({b["action_id"] for b in buttons}) == len(buttons)
    assert [b["type"] for b in buttons].count("step-into") == 4
    wrong = next(
        a
        for a in actions
        if a and a.rule.role == "BEGIN" and registry.code.code_piece(a.parent.ast_id) == "y.A()"
    )
    rejected = check_graph_stepwise_reasoning(
        tmp_path, registry, [TraceStep(wrong)], model_dir="domain", tag="cpp"
    )
    assert rejected.result.result is False and not rejected.result.exceptions
    names = []
    for _ in range(20):
        hint = find_graph_next_correct_action(tmp_path, hints, model_dir="domain", tag="cpp")
        if hint.action is None:
            break
        step = hint.action
        if step.parent.parent is None and step.rule.role == "END":
            break
        matches = [a for a in actions if a and a.ast_id == step.ast_id and a.rule.role == step.rule.role]
        assert len(matches) == 1, (step.ast_id, step.rule.role)
        if step.rule.role == "BEGIN" and step.ast_id in registry.code.lifetime_nodes:
            names.append(registry.code.code_piece(step.parent.ast_id))
        checked = check_graph_stepwise_reasoning(
            tmp_path, registry, [TraceStep(matches[0])], model_dir="domain", tag="cpp"
        )
        assert checked.result.result is True, (step.ast_id, step.rule.role, checked.result.exceptions)
    assert names == ["x.A()", "x.~A()"]


def test_wrapper_flag_distinguishes_call_groups_from_source_statements() -> None:
    registry = code_snippet_to_registry(
        "struct A { A(){} ~A(){} }; void foo() {} int main(){ A x; foo(); }", language="c++", mode="full"
    )
    groups = [c for c in registry.constructs.values() if c.rule.name == "call_statement_structure"]
    assert {(c.ast_node["type"], c.is_wrapper) for c in groups} == {
        ("expression_statement", False),
        ("lifetime_calls", True),
    }


@pytest.mark.parametrize(
    ("code", "target", "previous", "ru", "en"),
    [
        ("int main(){ A x; A y; return 0; }", "return 0;", "A y;", "в теле функции", "in the function body"),
        ("int main(){ for(A x; ; ) { A a; break; } }", "break;", "A a;", "в блоке кода", "in the code block"),
        ("int main(){ A x; A y; }", "y.~A()", None, "в уничтожении объектов", "in the object destruction"),
        (
            "struct C { A a; C(){ throw 1; } }; int main(){ try { C c; } catch(int e) {} }",
            "a.~A()",
            None,
            "в уничтожении объектов при исключении",
            "in the object destruction on exception",
        ),
        (
            "struct B { B(){} }; struct C { A a; B b; C(){} }; int main(){ C c; throw 1; }",
            "b.B()",
            "a.A()",
            "в конструкторе",
            "in the constructor",
        ),
    ],
)
def test_lifetime_order_explanations(
    tmp_path: Path, code: str, target: str, previous: str | None, ru: str, en: str
) -> None:
    registry = code_snippet_to_registry("struct A { A(){} ~A(){} }; " + code, language="c++", mode="full")
    buttons = extract_buttons_from_context(prepare_html_context(registry.code))
    actions = [resolve_button_action(registry, b) for b in buttons]
    nested = registry.find_actions(role="nested_body")
    check_body = False
    for _ in range(25):
        before = registry.clone()
        step = find_graph_next_correct_action(tmp_path, registry, model_dir="domain", tag="cpp").action
        assert step is not None
        if step.rule.role == "END" or step.ast_id is None:
            continue
        if check_body and step.ast_id != nested[0].ast_id:
            continue
        if not check_body and registry.code.code_piece(step.ast_id) != target:
            continue
        assert sum(a is step for a in actions) == 1
        chosen = before.require_action(ast_id=step.ast_id, role=step.rule.role)
        checked = check_graph_stepwise_reasoning(
            tmp_path, before, [TraceStep(chosen)], model_dir="domain", tag="cpp", json_trace=True
        )
        assert checked.result.result is True and not checked.result.exceptions
        texts = serialize_reasoning_result(checked.result, "c++")["localizedExplanations"]
        assert isinstance(texts, dict)
        if check_body:
            assert step.rule.role == "BEGIN"
            assert "тела конструктора" in str(texts["RU"]) and "constructor body" in str(texts["EN"])
            return
        assert ru in str(texts["RU"]) and en in str(texts["EN"])
        if previous:
            assert previous in str(texts["RU"]) and previous in str(texts["EN"])
        if target != "b.B()":
            return
        assert len(nested) == 1
        check_body = True
    pytest.fail(f"Не достигнуто действие {target} или вход в тело конструктора")


@pytest.mark.parametrize("decl", ["A(); ~A();", "A() = default; ~A() = default;", ""])
def test_no_body_means_no_call_or_buttons(decl: str) -> None:
    registry = code_snippet_to_registry(
        f"struct A {{ {decl} }}; int main() {{ A a; }}", language="c++", mode="full"
    )
    assert not registry.code.lifetime_nodes
    assert not any(s.call for s in registry.call_signatures.values())
    buttons = extract_buttons_from_context(prepare_html_context(registry.code))
    assert not any(b["type"].startswith("step-") for b in buttons)


@pytest.mark.parametrize(
    ("language", "code", "expected"),
    [
        (
            "java",
            "class A { A() {} } class B extends A { A a = new A(); B() {} } class M { public static void main(String[] args) { B b = new B(); } }",
            ["B", "A", "A"],
        ),
        (
            "java",
            "class A { A() {} int f(){ return 1; } } class M { public static void main(String[] args) { int i = new A().f(); } }",
            ["A", "f"],
        ),
        (
            "python",
            "class A:\n    def __init__(self):\n        self.x = 1\nclass B(A):\n    def __init__(self):\n        self.y = 2\n        super().__init__()\nb = B()\n",
            ["__init__", "__init__"],
        ),
    ],
)
def test_managed_construction(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str, expected: list[str]
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    registry.variables["P"] = registry.trace_acts[-1]
    result = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain", tag=language).result
    assert result.result is True and not result.exceptions
    assert [s.name for _, _, s in call_bindings(registry.code.ast, registry.trace_acts)] == expected
