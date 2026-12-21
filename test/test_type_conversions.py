from pathlib import Path

import pytest

from src.generator.serialization import registry_to_loqi
from src.generator.type_conversions import TypeConversionRegistry
from src.generator.utilities import code_snippet_to_registry
from src.model.situation import Type, TypeKind, ValueCategory
from src.tpg_domain import query_expression, validate_domain_loqi
from src.types import SupportedProgrammingLanguage


@pytest.mark.parametrize("language", ["java", "python", "c++"])
def test_builtin_conversion_registry_matches_existing_tags(
    tmp_path: Path, language: SupportedProgrammingLanguage
) -> None:
    rules = TypeConversionRegistry(language)
    situation = tmp_path / "empty.loqi"
    situation.write_text("", encoding="utf-8")
    for source in rules.builtin_types.values():
        result = query_expression(
            situation,
            f"find Type T {{ obj:{source.domain_id}=>implicitlyCastsTo($T) }}",
            model_dir="domain",
            tag=language.replace("c++", "cpp"),
        )
        assert result is not None
        assert set(result.objects) == {
            target.domain_id
            for target in rules.builtin_types.values()
            if target is not source and rules.can_convert_value(source, target)
        }, source.name


def test_cpp_qualified_types_export_value_conversions(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "void f(const int x, int& r, const int& cr, int* p, "
        "const int* cp, double* dp, void* vp) {}",
        language="c++",
        mode="full",
    )
    for name in ("const int", "int&", "const int&"):
        targets = registry.types[name].implicitly_casts_to
        assert any(t.domain_id == "type_int" for t in targets)
        assert any(t.domain_id == "type_double" for t in targets)
        assert registry.types["int&"] not in targets
    pointer = registry.types["int*"]
    const_pointer = registry.types["const int*"]
    assert const_pointer in pointer.implicitly_casts_to
    assert pointer not in const_pointer.implicitly_casts_to
    assert registry.types["double*"] not in pointer.implicitly_casts_to
    assert (
        "void*" not in registry.types
    )  # MeaningTree теряет целевой void в текущем AST.
    void_pointer = Type(
        -1,
        "pointer_type",
        "void*",
        TypeKind.POINTER,
        target_type=TypeConversionRegistry("c++").builtin_types["type_void"],
    )
    assert TypeConversionRegistry("c++").can_convert_value(pointer, void_pointer)
    assert any(t.domain_id == "type_bool" for t in pointer.implicitly_casts_to)
    _, loqi = registry_to_loqi(registry)
    situation = tmp_path / "qualified.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="cpp")
    assert "obj type_double :" not in loqi


def test_cpp_base_conversions_follow_inheritance_only_one_pointer_level_deep() -> None:
    registry = code_snippet_to_registry(
        "struct A {}; struct B : A {}; struct C : B {}; struct D {}; "
        "void f(A* a, C* c, D* d, const A* ca, const C* cc, A** aa, C** cc2) {}",
        language="c++",
        mode="full",
    )
    types = registry.types
    assert types["A"] in types["C"].implicitly_casts_to
    assert types["C"] not in types["A"].implicitly_casts_to
    assert types["A*"] in types["C*"].implicitly_casts_to
    assert types["C*"] not in types["A*"].implicitly_casts_to
    assert types["D*"] not in types["C*"].implicitly_casts_to
    assert types["const A*"] in types["C*"].implicitly_casts_to
    assert types["const A*"] in types["const C*"].implicitly_casts_to
    assert types["A*"] not in types["const C*"].implicitly_casts_to
    assert types["A**"] not in types["C**"].implicitly_casts_to


def test_cpp_nested_pointers_do_not_inherit_numeric_or_unsafe_const_casts() -> None:
    registry = code_snippet_to_registry(
        "void f(int** p, const int** cp, int* const* pc, double** dp) {}",
        language="c++",
        mode="full",
    )
    pointer = registry.types["int**"]
    assert registry.types["const int**"] not in pointer.implicitly_casts_to
    assert registry.types["double**"] not in pointer.implicitly_casts_to
    assert registry.types["int* const*"] in pointer.implicitly_casts_to


def test_cpp_actual_argument_categories_are_exported(tmp_path: Path) -> None:
    registry = code_snippet_to_registry(
        "void f(int x) {} void g(int x) { f(x); f(1); f((x)); }",
        language="c++",
        mode="full",
    )
    calls = [s for s in registry.call_signatures.values() if s.call is not None]
    assert [s.arguments[0].value_category for s in calls] == [
        ValueCategory.LVALUE,
        ValueCategory.RVALUE,
        ValueCategory.LVALUE,
    ]
    assert all(
        arg.value_category is ValueCategory.UNKNOWN
        for signature in registry.call_signatures.values()
        if signature.procedure_body is not None
        for arg in signature.arguments
    )
    _, loqi = registry_to_loqi(registry)
    assert "value_category = ValueCategory:lvalue" in loqi
    assert "value_category = ValueCategory:rvalue" in loqi
    assert "value_category = ValueCategory:unknown" in loqi
    situation = tmp_path / "categories.loqi"
    situation.write_text(loqi, encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag="cpp")


def test_python_arguments_keep_unknown_value_category() -> None:
    registry = code_snippet_to_registry(
        "def f(x):\n    pass\nf(1)\n", language="python", mode="full"
    )
    assert all(
        arg.value_category is ValueCategory.UNKNOWN
        for signature in registry.call_signatures.values()
        for arg in signature.arguments
    )


def test_cpp_reference_results_keep_unknown_category_and_values_are_rvalues() -> None:
    registry = code_snippet_to_registry(
        "int& r(int& x) { return x; } int v(int x) { return x; } "
        "void f(int x) {} void g(int x) { f(r(x)); f(v(x)); f('a'); }",
        language="c++",
        mode="full",
    )
    calls = [
        s
        for s in registry.call_signatures.values()
        if s.call is not None and s.name == "f"
    ]
    assert [s.arguments[0].value_category for s in calls] == [
        ValueCategory.UNKNOWN,
        ValueCategory.RVALUE,
        ValueCategory.RVALUE,
    ]
