from pathlib import Path

import pytest

import src.helpers.tpg.reasoning as reasoning_module
from src.ast_managers import prepare_code
from src.generator.pipeline import LearningProblemGeneratorPipeline
from src.generator.serialization import registry_to_loqi
from src.generator.utilities import code_snippet_to_registry
from src.model.situation import MethodDispatchKind, TypeKind, ValueCategory
from src.serialization.loqi import LoqiEnumLiteral
from src.tpg_domain import ReasoningResult, query_expression, validate_domain_loqi
from src.types import SupportedProgrammingLanguage
from test.playground.app import load_situation


@pytest.mark.parametrize(
    ("language", "code", "names", "ids"),
    [
        (
            "java",
            "class A { double f(boolean b, byte a, short s, int i, long l, char c, float f, String text) { return 0; } }",
            ["boolean", "byte", "short", "int", "long", "char", "float", "String"],
            ["bool", "byte", "short", "int", "long", "char", "float", "string"],
        ),
        (
            "c++",
            "double f(bool b, short s, int i, unsigned int u, long l, float f) { return 0; }",
            ["bool", "short", "int", "unsigned int", "long", "float"],
            ["bool", "short", "int", "unsigned_int", "long", "float"],
        ),
        (
            "python",
            "def f(b: bool, i: int, f: float, s: str, c: complex, o: object) -> float:\n    return f\n",
            ["bool", "int", "float", "str", "complex", "object"],
            ["bool", "int", "float", "string", "complex", "object"],
        ),
    ],
)
def test_standard_types_reference_language_tag_objects(
    tmp_path: Path, language: str, code: str, names: list[str], ids: list[str]
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    signature = next(s for s in registry.call_signatures.values() if s.name == "f")
    _, loqi = registry_to_loqi(registry)
    for argument, name, suffix in zip(signature.arguments, names, ids, strict=True):
        builtin = registry.types[name]
        assert builtin.domain_id == f"type_{suffix}"
        assert f"obj type_{suffix} :" not in loqi
        if language == "python":
            assert argument.type is None
            assert f"hasType(type_{suffix})" not in loqi
        else:
            assert argument.type is builtin
            assert f"hasType(type_{suffix})" in loqi
    assert signature.return_type is not None
    expected_return = "type_float" if language == "python" else "type_double"
    assert signature.return_type.domain_id == expected_return
    situation = tmp_path / "situation.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=language.replace("c++", "cpp"))


@pytest.mark.parametrize(
    ("language", "tag"), [("java", "java"), ("python", "python"), ("c++", "cpp")]
)
def test_reasoning_selects_tag_from_playground_question_language(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: SupportedProgrammingLanguage,
    tag: str,
) -> None:
    registry = load_situation("x = 1\n", "python", language, None).registry.clone()
    assert registry.code.language == language
    selected_tags: list[str | None] = []

    def reason(*args: object, tag: str | None, **kwargs: object) -> ReasoningResult:
        selected_tags.append(tag)
        return ReasoningResult(True)

    monkeypatch.setattr(reasoning_module, "solve_reasoning", reason)
    reasoning_module.solve_pipeline_reasoning(tmp_path, registry, model_dir="domain")
    reasoning_module.solve_pipeline_reasoning(
        tmp_path, registry, model_dir="domain", tag="explicit"
    )
    assert selected_tags == [tag, "explicit"]


def test_void_none_and_qualified_primitive_pointer_types(tmp_path: Path) -> None:
    cpp = code_snippet_to_registry(
        "void f(int* p, const int& r) {}", language="c++", mode="full"
    )
    signature = next(iter(cpp.call_signatures.values()))
    assert signature.return_type is cpp.types["void"]
    assert signature.return_type is not None
    assert signature.return_type.domain_id == "type_void"
    assert [argument.type for argument in signature.arguments] == [
        cpp.types["int*"],
        cpp.types["int"],
    ]
    assert cpp.types["int"].domain_id == "type_int"
    assert cpp.types["const int"].domain_id is None
    assert signature.arguments[1].is_const
    assert signature.arguments[1].passed_by_explicit_reference
    _, loqi = registry_to_loqi(cpp)
    assert "isConst = true" in loqi
    assert "passedByExplicitReference = true" in loqi
    assert "hasReturnType(type_void)" in loqi
    assert "obj type_int :" not in loqi
    situation = tmp_path / "cpp.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="cpp")

    python = code_snippet_to_registry(
        "def f(x: None) -> None:\n    pass\n", language="python", mode="full"
    )
    signature = next(iter(python.call_signatures.values()))
    assert signature.return_type is python.types["NoneType"]
    assert signature.return_type is not None
    assert signature.arguments[0].type is None
    assert signature.return_type.domain_id == "type_none"
    assert not signature.return_type.is_primitive


def test_cpp_this_argument_keeps_its_pointer_type_before_conversion() -> None:
    registry = code_snippet_to_registry(
        "struct A {}; int f(A* value) { return 1; }\n"
        "struct B : A { int run() { B* p = this; f(p); return f(this); } };\n"
        "B object; object.run();",
        language="c++",
        mode="full",
    )
    arguments = [s.arguments[0] for s in registry.call_signatures.values() if s.call and s.name == "f"]
    assert [a.type for a in arguments] == [registry.types["B*"]] * 2
    assert {a.value_category for a in arguments} == {ValueCategory.LVALUE, ValueCategory.RVALUE}


def test_cpp_parameters_keep_pointee_const_separate_from_pointer_const(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "struct A {}; void f(const A* a, A* const b, A*& c, const A*& d, "
        "A* const& e, const A* const& g, const int& n) {}",
        language="c++",
        mode="full",
    )
    [formal] = registry.call_signatures.values()
    assert [
        (a.type.name, a.is_const, a.passed_by_explicit_reference)
        for a in formal.arguments if a.type
    ] == [
        ("const A*", False, False),
        ("A*", True, False),
        ("A*", False, True),
        ("const A*", False, True),
        ("A*", True, True),
        ("const A*", True, True),
        ("int", True, True),
    ]
    _, loqi = registry_to_loqi(registry)
    situation = tmp_path / "pointers.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="cpp")


def test_java_boxed_types_reference_wrapper_tag_objects() -> None:
    registry = code_snippet_to_registry(
        "class M { static void f(Integer a, int b, Character c, java.lang.Long d) {} }",
        language="java",
        mode="full",
    )
    assert {name: t.domain_id for name, t in registry.types.items() if t.domain_id}.items() >= {
        ("Integer", "type_boxed_int"),
        ("int", "type_int"),
        ("Character", "type_boxed_char"),
        ("Long", "type_boxed_long"),
    }
    assert not registry.types["Integer"].is_primitive
    assert registry.types["Integer"].kind is TypeKind.REFERENCE


@pytest.mark.parametrize(
    "overloads",
    [
        "static int f(Integer x) {return 0;}",
        "static int f(int x) {return 0;} static int f(Integer x) {return 0;}",
    ],
)
def test_java_boxing_preserves_the_argument_type(overloads: str) -> None:
    registry = code_snippet_to_registry(
        f"class Main {{ {overloads} public static void main(String[] args) {{ f(1); }} }}",
        language="java",
        mode="full",
    )
    [call] = [s for s in registry.call_signatures.values() if s.call and s.name == "f"]
    assert call.arguments[0].type is registry.types["int"]
    assert registry.types["int"] is not registry.types["Integer"]


@pytest.mark.parametrize(
    "definitions",
    ["static int f(Object x) {return 0;}", "static int f(long x) {return 0;} static int f(Object x) {return 0;}"],
)
def test_java_call_of_primitive_with_object_parameter_is_accepted(definitions: str) -> None:
    registry = code_snippet_to_registry(
        f"class Main {{ {definitions} public static void main(String[] args) {{ f(1); }} }}",
        language="java",
        mode="full",
    )
    assert any(s.name == "f" and s.call is not None for s in registry.call_signatures.values())


def test_java_call_with_wrappers_only_is_accepted() -> None:
    registry = code_snippet_to_registry(
        "class Main { static int f(Integer x) {return 0;} "
        "public static void main(String[] args) { Integer v = 2; f(v); } }",
        language="java",
        mode="full",
    )
    assert any(s.name == "f" and s.call is not None for s in registry.call_signatures.values())


def test_java_inherited_interface_implementation() -> None:
    registry = code_snippet_to_registry(
        "interface I { int f(); } class A { public int f() {return 1;} } "
        "class B extends A implements I {}",
        language="java",
        mode="full",
    )
    assert registry.types["B"].is_abstract is False
    methods = {s.owner.name: s for s in registry.call_signatures.values() if s.owner}
    assert methods["A"].overrides == [methods["I"]]
    assert methods["A"].hides == [methods["I"]]


def test_java_types_and_signatures_are_built_from_ast() -> None:
    registry = code_snippet_to_registry(
        """
        interface I { I f(I x); }
        abstract class A implements I { public abstract I f(I x); }
        class B extends A {
            public I f(I x) { return x; }
            static A g(B x, int n) { return x; }
        }
        """,
        language="java",
        mode="full",
    )

    assert set(registry.types) == {"I", "A", "B", "int"}
    interface, base, child = (registry.types[name] for name in ("I", "A", "B"))
    assert interface.is_abstract and base.is_abstract
    assert child.is_abstract is False
    assert all(
        t.kind is TypeKind.REFERENCE and not t.is_primitive
        for t in (interface, base, child)
    )
    assert child.parents == [base]
    assert child.implicitly_casts_to[:2] == [base, interface]
    # Класс Java приводится к Object без упаковки: объект тега, а не тип фрагмента.
    assert [t.domain_id for t in child.implicitly_casts_to[2:]] == ["type_object"]
    for node in registry.code.nodes_cache.values():
        if node["type"] in {"class_type", "interface_type"}:
            assert registry.types_by_ast_id[node["id"]].name in registry.types

    methods = list(registry.call_signatures.values())
    assert len(methods) == 4
    method = next(s for s in methods if s.name == "f" and s.owner is child)
    assert {s.owner for s in method.overrides} == {base, interface}
    assert all(s.is_abstract and s.procedure_body is None for s in method.overrides)
    assert method.return_type is interface
    assert method.arguments[0].type is interface
    assert method.dispatch is MethodDispatchKind.VIRTUAL
    assert method.procedure_body is not None
    assert method.procedure_body.ast_node["type"] == "method_definition"
    static = next(s for s in methods if s.name == "g")
    assert static.dispatch is MethodDispatchKind.STATIC
    assert static.return_type is base
    assert static.required_arg_count == static.total_arg_count == 2
    assert [arg.type for arg in static.arguments] == [child, registry.types["int"]]


def test_cpp_type_kinds_defaults_and_abstract_overrides() -> None:
    registry = code_snippet_to_registry(
        """
        struct A { virtual A* f(A& x) = 0; };
        struct B : public A { B* f(A& x) override { return this; } };
        struct C : public A {};
        A* make(A value, A* pointer, const A& reference, int n = 0) { return pointer; }
        """,
        language="c++",
        mode="full",
    )

    assert registry.types["A"].is_abstract
    assert not registry.types["B"].is_abstract
    assert registry.types["C"].is_abstract
    assert registry.types["A"].kind is TypeKind.VALUE
    assert registry.types["A*"].kind is TypeKind.POINTER
    assert registry.types["A&"].kind is TypeKind.REFERENCE
    assert registry.types["const A&"].kind is TypeKind.REFERENCE
    assert registry.types["int"].is_primitive
    make = next(s for s in registry.call_signatures.values() if s.name == "make")
    assert make.owner is None and make.dispatch is MethodDispatchKind.STATIC
    assert make.return_type is registry.types["A*"]
    assert make.required_arg_count == 3 and make.total_arg_count == 4
    assert [a.is_default for a in make.arguments] == [False, False, False, True]
    assert [a.type for a in make.arguments] == [
        registry.types["A"],
        registry.types["A*"],
        registry.types["A"],
        registry.types["int"],
    ]
    override = next(
        s for s in registry.call_signatures.values() if s.owner is registry.types["B"]
    )
    assert override.dispatch is MethodDispatchKind.VIRTUAL
    [abstract] = override.overrides
    assert abstract.is_abstract and abstract.owner is registry.types["A"]
    assert abstract.arguments[0].passed_by_explicit_reference


def test_python_annotations_and_nested_type_identity() -> None:
    registry = code_snippet_to_registry(
        """class A:
    pass
class B(A):
    def f(self, x: A = None) -> A:
        return x
""",
        language="python",
        mode="full",
    )
    method = next(s for s in registry.call_signatures.values() if s.name == "f")
    assert method.owner is registry.types["B"]
    assert method.return_type is registry.types["A"]
    assert method.total_arg_count == 1 and method.required_arg_count == 0
    assert method.arguments[0].type is None
    b_casts = registry.types["B"].implicitly_casts_to
    assert b_casts[0] is registry.types["A"]
    assert [t.domain_id for t in b_casts[1:]] == ["type_object"]

    nested = code_snippet_to_registry(
        "class A {} class Outer { static class A {} A f(A x) { return x; } }",
        language="java",
        mode="full",
    )
    assert {"A", "Outer", "Outer.A"} == set(nested.types)
    method = next(s for s in nested.call_signatures.values() if s.name == "f")
    assert method.return_type is nested.types["Outer.A"]
    assert method.arguments[0].type is nested.types["Outer.A"]


@pytest.mark.parametrize(
    ("language", "code", "hidden_owners"),
    [
        (
            "c++",
            (
                "struct A { int f(int x) {return 1;} int f(double x) {return 2;} }; "
                "struct B : A { int g() {return 3;} }; struct C : B { int f() {return 4;} };"
            ),
            ["A", "A"],
        ),
        (
            "python",
            "class A:\n def f(self, x):\n  return 1\nclass C(A):\n def f(self):\n  return 2\n",
            ["A"],
        ),
        (
            "java",
            "class A { int f(int x) {return 1;} } class C extends A { int f() {return 2;} }",
            [],
        ),
    ],
)
def test_method_name_hiding_before_argument_checks(
    language: str, code: str, hidden_owners: list[str]
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    [method] = [s for s in registry.call_signatures.values() if s.owner is registry.types["C"]]
    assert [s.owner for s in method.hides] == [registry.types[name] for name in hidden_owners]
    assert all(s.name == method.name for s in method.hides)
    _, loqi = registry_to_loqi(registry)
    assert loqi.count("hides(") == len(hidden_owners)


def test_registry_clone_preserves_signature_links_and_export() -> None:
    registry = code_snippet_to_registry(
        "class A {}; A f(A x) { return x; }", language="c++", mode="full"
    )
    clone = registry.clone()
    signature = next(iter(clone.call_signatures.values()))
    assert clone.types["A"] is not registry.types["A"]
    assert signature.arguments[0].type is clone.types["A"]
    assert signature.return_type is clone.types["A"]
    assert signature.procedure_body is not None
    assert signature.procedure_body is clone.get_construct_for(
        signature.procedure_body.ast_id
    )
    _, loqi = registry_to_loqi(registry)
    assert ": Type" in loqi and ": CallSignature" in loqi


def test_oop_objects_serialize_all_fields_and_argument_chain(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "class A {} class B extends A { static A f(B x, int n) { return x; } }",
        language="java",
        mode="full",
    )
    serializer, loqi = registry_to_loqi(registry)
    signature = next(iter(registry.call_signatures.values()))
    for text in (
        "kind = TypeKind:reference",
        "is_abstract = false",
        "is_primitive = false",
        "hasParentType(",
        "implicitlyCastsTo(",
        "hasReturnType(",
        "hasOwner(",
        "dispatch = MethodDispatchKind:static",
        "requiredArgCount = 2",
        "totalArgCount = 2",
        "belongsToProcedureBody(",
        "isDefault = false",
        "isConst = false",
        "passedByExplicitReference = false",
    ):
        assert text in loqi
    first, second = (serializer.object_name(a) for a in signature.arguments)
    assert f"hasArguments({first})" in loqi
    assert f"directlyBeforeOf({second})" in loqi
    situation = tmp_path / "situation.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="java")


def test_diamond_inheritance_through_builtin_type(tmp_path: Path) -> None:
    manager = prepare_code(
        "class A(int): pass\nclass B(A): pass\nclass C(A): pass\nclass D(B, C): pass\n",
        "python",
        mode="full",
    )
    pipeline = LearningProblemGeneratorPipeline.from_code(manager)
    pipeline.run_until("generate_types_and_signatures")
    registry = pipeline.registry
    serializer, loqi = registry_to_loqi(registry)
    situation = tmp_path / "situation.loqi"
    situation.write_text(loqi, encoding="utf-8")
    a, b, c, d = (serializer.object_name(registry.types[name]) for name in "ABCD")
    for source, relation, expected in (
        (d, "hasParentType", {b, c}),
        (d, "inheritedFrom", {a, b, c, "type_int", "type_object"}),
        (a, "hasDescendants", {b, c, d}),
    ):
        result = query_expression(
            situation,
            f"find Type T {{ obj:{source}=>{relation}($T) }}",
            model_dir="domain",
            tag="python",
        )
        assert result is not None
        assert set(result.objects) == expected


def test_generation_stage_runs_without_reasoning() -> None:
    manager = prepare_code("class A {}; A f(A x) { return x; }", "c++", mode="full")
    pipeline = LearningProblemGeneratorPipeline.from_code(manager)
    pipeline.run_until("generate_types_and_signatures")
    assert pipeline.registry.types
    assert pipeline.registry.call_signatures
    assert not pipeline.registry.trace_acts


def test_rebuilding_signatures_does_not_accumulate_fragment_rejections() -> None:
    manager = prepare_code(
        "class A:\n pass\nclass B(A):\n pass\nclass C(A, B):\n pass\ndef f(*args):\n pass\n",
        "python", mode="full",
    )
    pipeline = LearningProblemGeneratorPipeline.from_code(manager).run_until("generate_types_and_signatures")
    [reason] = pipeline.registry.rejection_reasons
    assert "невозможно построить MRO" in reason
    pipeline.generate_types_and_signatures()
    pipeline.run_until("check_fragment")
    assert pipeline.termination_reason and reason in pipeline.termination_reason
    assert "varargs" in pipeline.termination_reason
    assert pipeline.registry.rejection_reasons == [reason]


def test_constructors_overloads_and_virtual_destructors() -> None:
    registry = code_snippet_to_registry(
        "class A {} class B extends A { B() {} B(A x) {} A f(A x) { return x; } A f(B x) { return x; } }",
        language="java",
        mode="full",
    )
    constructors = [s for s in registry.call_signatures.values() if s.name == "B"]
    assert len(constructors) == 2
    assert {s.total_arg_count for s in constructors} == {0, 1}
    assert all(
        s.dispatch is MethodDispatchKind.NON_VIRTUAL and s.owner is registry.types["B"]
        for s in constructors
    )
    overloads = [s for s in registry.call_signatures.values() if s.name == "f"]
    assert len(overloads) == 2
    assert {s.arguments[0].type.name for s in overloads if s.arguments[0].type} == {
        "A",
        "B",
    }

    destructors = code_snippet_to_registry(
        "struct A { virtual ~A() {} }; struct B : A { ~B() {} };",
        language="c++",
        mode="full",
    )
    definitions = [s for s in destructors.call_signatures.values() if s.procedure_body]
    assert {s.name for s in definitions} == {"~A", "~B"}
    assert all(
        s.dispatch is MethodDispatchKind.VIRTUAL
        for s in definitions
    )
    [base_call] = [s for s in destructors.call_signatures.values() if s.call]
    assert base_call.name == "~A" and base_call.dispatch is MethodDispatchKind.EXPLICIT


def test_each_call_has_its_own_actual_signature(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "def f(x: int, y: int = 0) -> int:\n    return x\nf(1)\nf(2, 3)\n",
        language="python",
        mode="full",
    )
    signatures = list(registry.call_signatures.values())
    definitions = [s for s in signatures if s.procedure_body is not None]
    calls = [s for s in signatures if s.call is not None]
    assert len(definitions) == 1 and len(calls) == 2
    assert definitions[0].call is None
    assert definitions[0].required_arg_count == 1
    assert definitions[0].total_arg_count == 2
    assert [s.total_arg_count for s in calls] == [1, 2]
    assert all(s.procedure_body is None for s in calls)
    assert all(s.dispatch is MethodDispatchKind.UNKNOWN for s in calls)
    assert all(not a.is_default for s in calls for a in s.arguments)
    assert all(a.type is registry.types["int"] for s in calls for a in s.arguments)
    serializer, loqi = registry_to_loqi(registry)
    assert "call_argument_count" not in loqi
    for signature in calls:
        assert signature.call is not None
        obj = serializer.loqi_object_by_name(serializer.object_name(signature) or "")
        assert obj is not None
        assert {link.name for link in obj.relationship_links} >= {
            "belongsToCall",
            "hasArguments",
        }
        assert "belongsToProcedureBody" not in {
            link.name for link in obj.relationship_links
        }
        assert next(
            prop.value for prop in obj.properties if prop.name == "dispatch"
        ) == LoqiEnumLiteral("MethodDispatchKind", "unknown")
    clone = registry.clone()
    for original in calls:
        cloned = clone.call_signatures[original.ast_id]
        assert original.call is not None
        assert cloned.call is clone.constructs[original.call.ast_id]
        assert cloned.call is not original.call
        assert cloned.arguments[0].type is clone.types["int"]
    situation = tmp_path / "calls.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="python")
    formal = serializer.object_name(definitions[0])
    result = query_expression(
        situation,
        f"find CallableUnitConstruct D {{ $D=>hasSignature(obj:{formal}) }}",
        model_dir="domain",
        tag="python",
    )
    assert result is not None
    assert list(result.objects) == [serializer.object_name(definitions[0].procedure_body)]


def test_call_argument_types_follow_lexical_scope_and_nested_returns() -> None:
    registry = code_snippet_to_registry(
        "int f(int x) { return x; } "
        "void g(double x) { int y=1; f(y); f(x); f(f(y)); f(); }",
        language="c++",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert len(calls) == 5
    assert sorted(s.total_arg_count for s in calls) == [0, 1, 1, 1, 1]
    assert sorted(a.type.name for s in calls for a in s.arguments if a.type) == [
        "double",
        "int",
        "int",
        "int",
    ]
    assert all(s.procedure_body is None for s in calls)


def test_bodyless_declarations_are_not_definition_signatures() -> None:
    registry = code_snippet_to_registry(
        "int external(int x); int f(int x) { return x; } void g() { external(1); }",
        language="c++",
        mode="full",
    )
    assert [s.name for s in registry.call_signatures.values()] == ["f", "g"]


@pytest.mark.parametrize(
    ("language", "code", "expected"),
    [
        (
            "c++",
            "struct A { void f() {} virtual void g() {} static void h() {} };",
            {
                "f": MethodDispatchKind.NON_VIRTUAL,
                "g": MethodDispatchKind.VIRTUAL,
                "h": MethodDispatchKind.STATIC,
            },
        ),
        (
            "java",
            "class A { private void f() {} void g() {} static void h() {} }",
            {
                "f": MethodDispatchKind.NON_VIRTUAL,
                "g": MethodDispatchKind.VIRTUAL,
                "h": MethodDispatchKind.STATIC,
            },
        ),
    ],
)
def test_method_dispatch_distinguishes_instance_and_static_methods(
    tmp_path: Path, language: str, code: str, expected: dict[str, MethodDispatchKind]
) -> None:
    registry = code_snippet_to_registry(code, language=language, mode="full")
    assert {s.name: s.dispatch for s in registry.call_signatures.values()} == expected
    _, loqi = registry_to_loqi(registry)
    assert "staticDispatch" not in loqi
    for dispatch in expected.values():
        assert f"dispatch = MethodDispatchKind:{dispatch.value}" in loqi
    situation = tmp_path / "dispatch.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=language.replace("c++", "cpp"))


def test_unknown_actual_argument_type_is_not_copied_from_parameter() -> None:
    registry = code_snippet_to_registry(
        "def f(x: int):\n    pass\ndef g(y):\n    f(y)\n",
        language="python",
        mode="full",
    )
    call = next(s for s in registry.call_signatures.values() if s.call is not None)
    assert call.arguments[0].type is None
    _, loqi = registry_to_loqi(registry)
    assert "call_argument_count" not in loqi
