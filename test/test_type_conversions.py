from pathlib import Path

import pytest

from src.generator.type_conversions import TypeConversionRegistry
from src.tpg_domain import query_expression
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
