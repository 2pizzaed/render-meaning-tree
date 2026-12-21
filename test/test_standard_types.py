from pathlib import Path

import pytest

from src.tpg_domain import query_expression, validate_domain_loqi


@pytest.mark.parametrize(
    ("tag", "targets", "primitive", "kind", "bool_parents"),
    [
        (
            "java",
            {"type_long", "type_float", "type_double", "type_boxed_int", "type_object"},
            True,
            "value",
            set(),
        ),
        (
            "python",
            {"type_float", "type_complex", "type_object"},
            False,
            "reference",
            {"type_int", "type_object"},
        ),
        (
            "cpp",
            {
                "type_bool",
                "type_char",
                "type_signed_char",
                "type_unsigned_char",
                "type_wchar",
                "type_char8",
                "type_char16",
                "type_char32",
                "type_short",
                "type_unsigned_short",
                "type_unsigned_int",
                "type_long",
                "type_unsigned_long",
                "type_long_long",
                "type_unsigned_long_long",
                "type_float",
                "type_double",
                "type_long_double",
            },
            True,
            "value",
            set(),
        ),
    ],
)
def test_language_tag_standard_types(
    tmp_path: Path,
    tag: str,
    targets: set[str],
    primitive: bool,
    kind: str,
    bool_parents: set[str],
) -> None:
    situation = tmp_path / "empty.loqi"
    situation.write_text("", encoding="utf-8")
    assert validate_domain_loqi(situation, "domain", tag=tag)

    conversions = query_expression(
        situation,
        "find Type T { obj:type_int=>implicitlyCastsTo($T) }",
        model_dir="domain",
        tag=tag,
    )
    assert conversions is not None
    assert set(conversions.objects) == targets

    type_info = query_expression(
        situation,
        f"find Type T {{ $T == obj:type_bool and $T.kind == TypeKind:{kind} "
        f"and $T.is_primitive == {str(primitive).lower()} and not $T.is_abstract }}",
        model_dir="domain",
        tag=tag,
    )
    assert type_info is not None
    assert type_info.objects == ["type_bool"]

    inheritance = query_expression(
        situation,
        "find Type T { obj:type_bool=>inheritedFrom($T) }",
        model_dir="domain",
        tag=tag,
    )
    assert inheritance is not None
    assert set(inheritance.objects) == bool_parents


@pytest.mark.parametrize(
    ("tag", "source", "expected"),
    [
        ("java", "float", False),
        ("python", "float", False),
        ("cpp", "float", True),
        ("java", "double", False),
        ("cpp", "double", True),
    ],
)
def test_language_tags_distinguish_floating_point_to_int_conversion(
    tmp_path: Path,
    tag: str,
    source: str,
    expected: bool,
) -> None:
    situation = tmp_path / "empty.loqi"
    situation.write_text("", encoding="utf-8")
    result = query_expression(
        situation,
        f"find Type T {{ $T == obj:type_int and obj:type_{source}=>implicitlyCastsTo($T) }}",
        model_dir="domain",
        tag=tag,
    )
    assert result is not None
    assert result.objects == (["type_int"] if expected else [])


@pytest.mark.parametrize(
    ("source", "targets"),
    [
        (
            "type_short",
            {"type_int", "type_long", "type_float", "type_double", "type_boxed_short", "type_object"},
        ),
        ("type_boxed_int", {"type_int", "type_long", "type_float", "type_double", "type_object"}),
        ("type_boxed_bool", {"type_bool", "type_object"}),
    ],
)
def test_java_boxing_and_unboxing_targets(
    tmp_path: Path, source: str, targets: set[str]
) -> None:
    situation = tmp_path / "empty.loqi"
    situation.write_text("", encoding="utf-8")
    result = query_expression(
        situation,
        f"find Type T {{ obj:{source}=>implicitlyCastsTo($T) }}",
        model_dir="domain",
        tag="java",
    )
    assert result is not None
    assert set(result.objects) == targets
