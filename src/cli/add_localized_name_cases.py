"""Add missing Russian case metadata to LOQI files, preserving their layout."""

from __future__ import annotations

import argparse
import difflib
import json
import re
from pathlib import Path

from src.helpers.grammar_case import localized_name_cases

_STRING = (
    r'"""(?:\\.|[^\\])*?"""'
    r"|'''(?:\\.|[^\\])*?'''"
    r'|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
)
_TOKEN = re.compile(
    rf"//[^\r\n]*|/\*.*?\*/|`[^`]*`"
    rf"|(?P<name>\bRU\s*\.\s*localizedName\s*=\s*(?P<value>{_STRING})(?P<semicolon>\s*;)?)"
    rf"|(?P<cases>\bRU\s*\.\s*localizedNameCases\b)|{_STRING}|(?P<bracket>[\[\]])",
    re.DOTALL,
)
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r"}


def add_localized_name_cases(loqi: str) -> str:
    """Insert generated forms into metadata blocks that do not already have them."""
    name: re.Match[str] | None = None
    has_cases = False
    in_metadata = False
    insertions: list[tuple[int, str]] = []
    for token in _TOKEN.finditer(loqi):
        if token["bracket"] == "[":
            name, has_cases, in_metadata = None, False, True
        elif token["bracket"] == "]":
            if name is not None and not has_cases:
                raw = name["value"]
                quote_length = 3 if raw[:3] in {'"""', "'''"} else 1
                value = re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), raw[quote_length:-quote_length])
                if (cases := localized_name_cases(value)) is not None:
                    line_start = loqi.rfind("\n", 0, name.start()) + 1
                    indent = loqi[line_start:name.start()]
                    newline = "\r\n" if "\r\n" in loqi else "\n"
                    spacing = newline + indent if not indent.strip() else " "
                    separator = "" if name["semicolon"] else ";"
                    position = name.end()
                    if not separator and not indent.strip():
                        position += len(loqi[position:]) - len(loqi[position:].lstrip(" \t"))
                    declaration = f"RU.localizedNameCases = {json.dumps(cases, ensure_ascii=False)} ;"
                    insertions.append((position, separator + spacing + declaration))
            name, in_metadata = None, False
        elif in_metadata and token["name"] is not None:
            name = token
        elif in_metadata and token["cases"] is not None:
            has_cases = True

    for position, addition in reversed(insertions):
        loqi = loqi[:position] + addition + loqi[position:]
    return loqi


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--write", action="store_true", help="Apply changes; otherwise print a diff.")
    args = parser.parse_args(argv)
    for path in args.files:
        original = path.read_bytes().decode("utf-8")
        updated = add_localized_name_cases(original)
        if updated == original:
            continue
        if args.write:
            path.write_bytes(updated.encode("utf-8"))
        else:
            for line in difflib.unified_diff(
                original.splitlines(), updated.splitlines(),
                fromfile=str(path), tofile=str(path), lineterm="",
            ):
                print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
