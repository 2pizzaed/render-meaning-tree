import json
import os
from pathlib import Path

import pytest

from src.exceptions import RpcError
from src.meaning_tree import rpc as meaning_tree_rpc
from src.meaning_tree.cli import _parse_source_map, convert, generate, to_tokens


def test_convert_supports_skip_errors_and_project_context(monkeypatch) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_run_meaning_tree(*args: str, stdin_data: str | None = None) -> str:
        calls.append((args, stdin_data))
        return "converted"

    monkeypatch.setattr("src.meaning_tree.cli._run_meaning_tree", fake_run_meaning_tree)

    result = convert(
        "print(1)",
        "python",
        "python",
        skip_errors=True,
        project_root="/repo",
        project_file="src/main.py",
    )

    assert result == "converted"
    args, stdin_data = calls[0]
    assert args[:5] == ("translate", "--from", "python", "--to", "python")
    assert "--skip-errors" in args
    assert "--project" in args
    assert args[args.index("--project") + 1] == f"{Path('/repo')}{os.pathsep}{Path('src/main.py')}"
    assert stdin_data == "print(1)"


def test_to_tokens_supports_skip_errors_without_conversion(monkeypatch) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_run_meaning_tree(*args: str, stdin_data: str | None = None) -> str:
        calls.append((args, stdin_data))
        return "{}"

    monkeypatch.setattr("src.meaning_tree.cli._run_meaning_tree", fake_run_meaning_tree)

    result = to_tokens("python", "print(1)", skip_errors=True)

    assert result == {}
    args, _stdin_data = calls[0]
    assert args[:3] == ("translate", "--from", "python")
    assert "--tokenize-noconvert" in args
    assert "--skip-errors" in args


def test_rpc_tokenization_preserves_server_error(monkeypatch) -> None:
    def fail_rpc_call(*_args, **_kwargs):
        raise RpcError("translate failed: Given code has syntax errors: [def (]")

    monkeypatch.setattr(meaning_tree_rpc, "_rpc_call", fail_rpc_call)

    with pytest.raises(RpcError, match="Given code has syntax errors"):
        meaning_tree_rpc.to_tokens("python", "def (", "python")


def test_generate_supports_skip_errors(monkeypatch) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_run_meaning_tree(*args: str, stdin_data: str | None = None) -> str:
        calls.append((args, stdin_data))
        return "generated"

    monkeypatch.setattr("src.meaning_tree.cli._run_meaning_tree", fake_run_meaning_tree)

    result = generate('{"root_node": {}}', "python", skip_errors=True)

    assert result == "generated"
    args, stdin_data = calls[0]
    assert args[:5] == ("generate", "--to", "python", "--format", "json")
    assert "--skip-errors" in args
    assert stdin_data == '{"root_node": {}}'


def test_convert_requires_both_project_root_and_project_file() -> None:
    with pytest.raises(
        ValueError, match="project_root and project_file must be provided together"
    ):
        convert("print(1)", "python", "python", project_root="/repo")


def test_parse_source_map_accepts_current_scope_table_format() -> None:
    render_scope_table = {
        "type": "scope_table",
        "current_scope_id": 0,
        "assignment_binding": "LOCAL",
        "symbols": {
            "declarations": [],
            "definitions": [],
            "overload_groups": [],
        },
        "types": {
            "declared_types": [],
            "type_declarations": [],
            "hierarchy": [],
        },
        "imports": {"items": []},
        "scopes": [],
    }
    source_map = {
        "type": "source_map",
        "origin": {"id": 1, "type": "program_entry_point"},
        "source_code": "",
        "language": "python",
        "byte_positions": {},
        "render_scope_table": render_scope_table,
        "metrics": {},
    }

    parsed = _parse_source_map(json.dumps(source_map))

    assert parsed is not None
    assert parsed["render_scope_table"] == render_scope_table
    assert "object_lifetimes" not in parsed
    for invalid in (None, {}, {"objects": []}):
        assert _parse_source_map(json.dumps({**source_map, "object_lifetimes": invalid})) is None


def test_parse_source_map_rejects_legacy_scope_table_format() -> None:
    source_map = {
        "type": "source_map",
        "origin": {"id": 1, "type": "program_entry_point"},
        "source_code": "",
        "language": "python",
        "byte_positions": {},
        "scope_table": {},
        "metrics": {},
    }

    assert _parse_source_map(json.dumps(source_map)) is None
