from pathlib import Path
from unittest.mock import Mock

import pytest

from src.ast_managers import prepare_code
from src.coderenderer.html import extract_buttons_from_context, prepare_html_context
from src.generator.serialization import registry_to_loqi
from src.generator.utilities import code_manager_to_registry, code_snippet_to_registry
from src.helpers.tpg.reasoning import find_graph_next_correct_action, solve_graph_full_reasoning, solve_pipeline_reasoning
from src.tpg_domain import validate_domain_loqi
from src.types import SupportedProgrammingLanguage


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
    assert construct is not None and construct.rule.name == "func_call_structure"
    signature = registry.call_signatures[call["id"]]
    assert signature.call is construct
    assert signature.owner is registry.types["A"]
    assert signature.arguments[0].type is registry.types["int"]
    [action] = [a for a in construct.actions if a.rule.role == "func"]
    assert action.ast_id == call["id"]
    assert action.expands_to() is None
    buttons = extract_buttons_from_context(prepare_html_context(manager))
    assert {b["type"] for b in buttons if b["node_id"] == call["id"]} >= {
        "step-into",
        "step-out",
    }
    _, loqi = registry_to_loqi(registry)
    situation = tmp_path / "methods.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=language.replace("c++", "cpp"))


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


def test_inherited_and_static_method_owners() -> None:
    registry = code_snippet_to_registry(
        "class A { int f(int x) {return x;} static int s(int x) {return x;} } "
        "class B extends A {} class Main { int run(B b) {b.f(1); return A.s(2);} }",
        language="java",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert {s.name: s.owner.name if s.owner else None for s in calls} == {
        "f": "B",
        "s": "A",
    }


def test_self_method_calls_are_constructed() -> None:
    registry = code_snippet_to_registry(
        "class A:\n def f(self, x):\n  return x\n def g(self):\n  return self.f(1)\n",
        language="python",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert len(calls) == 1 and calls[0].name == "f"
    assert calls[0].owner is registry.types["A"]


def test_method_receiver_call_is_evaluated_before_method() -> None:
    registry = code_snippet_to_registry(
        "class A { int f(int x) {return x;} static A make(A a) {return a;} "
        "int run(A a) {return make(a).f(1);} }",
        language="java",
        mode="full",
    )
    calls = {s.name: s for s in registry.call_signatures.values() if s.call is not None}
    assert set(calls) == {"make", "f"}
    assert calls["f"].owner is registry.types["A"]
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
    [call] = registry.code.ast.find_paths_by_type("method_call")
    definition = registry.code.program_procedure_definition(call.id)
    assert definition is not None
    assert registry.get_construct_for(call.id) is not None
    assert registry.call_signatures[call.id].owner is registry.types["A"]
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
        and act.action.parent.rule.name == "func_def_structure"
    ]
    assert entries and all(entry is expected for entry in entries)






def test_unknown_types_do_not_choose_an_arbitrary_overload(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "class Main { static int f(int x) {return x;} static boolean f(boolean x) {return x;} public static void main(String[] args) {f(1);} }",
        language="java",
        mode="full",
    )
    actual = next(s for s in registry.call_signatures.values() if s.call is not None)
    actual.arguments[0].type = None
    actual.return_type = None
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
    assert not any(
        act.action.parent.rule.name == "func_def_structure"
        for act in registry.trace_acts
    )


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
        and "procedure" in act.action.parent.rule.kind_classes
    }
    assert entered == {
        signature.procedure_body.ast_id
        for signature in registry.call_signatures.values()
        if signature.procedure_body is not None
        and signature.name == "f"
        and signature.owner is not None
        and signature.owner.name == expected_owner
    }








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
    actual.return_type = registry.types["boolean"]
    registry.variables["P"] = registry.trace_acts[-1]
    output = solve_graph_full_reasoning(
        tmp_path, registry, model_dir="domain", time_limit_seconds=5
    )
    assert output.result.result is True and not output.result.exceptions
    entered = [
        act.action.parent
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN"
        and "procedure" in act.action.parent.rule.kind_classes
    ]
    assert entered == [expected]
