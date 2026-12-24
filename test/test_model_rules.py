import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from src.json_property_path import ResolvedJSONPath
from src.model.rules import (
    ActionDeclaration,
    ActionKind,
    CallStackAction,
    ConstructDeclaration,
    ConstructKind,
    EffectDeclaration,
    Identification,
    InterruptionType,
    StructureType,
    TransitionDeclaration,
    load_construct_declarations_from_dict,
    locate_construct_declaration_by_ast_node,
)
from src.types import JSON, Node


def test_constructs_match_schema() -> None:
    schema = json.loads(Path("schemas/constructs.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    rules = yaml.safe_load(Path("src/resources/constructs.yml").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(rules)


def test_identification_resolve_json_ignores_parent_origin_for_property_path():
    data: JSON = {
        "root": {
            "body": [
                {"type": "first"},
                {"type": "second"},
            ]
        }
    }
    identification = Identification(origin="parent", property_path="body / [0]")

    resolved = identification.resolve_json(data, current_path=("root",))

    assert resolved == ResolvedJSONPath(
        path=("root", "body", 0),
        value={"type": "first"},
    )


def test_identification_resolve_json_supports_previous_origin_with_next_navigation():
    data: JSON = {
        "branches": [
            {"condition": {"name": "a"}},
            {"condition": {"name": "b"}},
        ]
    }
    identification = Identification(
        origin="previous", property_path="^ / [next] / condition"
    )

    resolved = identification.resolve_json(
        data, previous_path=("branches", 0, "condition")
    )

    assert resolved == ResolvedJSONPath(
        path=("branches", 1, "condition"),
        value={"name": "b"},
    )


def test_identification_get_from_json_supports_direct_property_lookup():
    data: JSON = {"program": {"elseBranch": {"type": "compound_statement"}}}
    identification = Identification(origin="parent", property="elseBranch")

    value = identification.get_from_json(data, current_path=("program", "condition"))

    assert value == {"type": "compound_statement"}


def test_identification_resolve_json_supports_role_in_list_from_parent():
    data: JSON = {
        "branches": [
            {"condition": {"name": "a"}},
            {"condition": {"name": "b"}},
        ]
    }
    identification = Identification(origin="parent", role_in_list="first_in_list")

    resolved = identification.resolve_json(data, current_path=("branches", 1))

    assert resolved == ResolvedJSONPath(path=("branches", 0), value=data["branches"][0])  # type: ignore


def test_identification_resolve_json_supports_role_in_list_next_from_previous():
    data: JSON = {
        "branches": [
            {"condition": {"name": "a"}},
            {"condition": {"name": "b"}},
        ]
    }
    identification = Identification(role_in_list="next_in_list")

    resolved = identification.resolve_json(
        data,
        current_path=("branches",),
        previous_path=("branches", 0),
    )

    assert resolved == ResolvedJSONPath(path=("branches", 1), value=data["branches"][1])  # type: ignore


def test_transition_declaration_loads_single_effect_from_legacy_list():
    transition = TransitionDeclaration.from_dict(
        {
            "from": "body",
            "to": "END",
            "effects": [
                {"interruption_stop": "return"},
                {"call_stack": "drop_frame"},
            ],
        }
    )

    assert transition.effects is not None
    assert transition.effects.interruption_stop is InterruptionType.RETURN
    assert transition.effects.call_stack is CallStackAction.DROP_FRAME


def test_action_declaration_knows_parent_construct_declaration():
    action = ActionDeclaration(role="body", kind=ActionKind.parse("inline"))
    construct = ConstructDeclaration(
        name="demo",
        kind=ConstructKind.parse("compound"),
        ast_node="demo_node",
        actions=[action],
    )

    assert action.parent is construct


def test_action_declaration_loads_explicit_opaque_flag():
    action = ActionDeclaration.from_dict(
        {"role": "name", "opaque": False}
    )

    assert action.opaque is False
    assert not action.is_opaque


def test_action_declaration_allows_explicit_opaque_boundary_roles():
    begin = ActionDeclaration.from_dict(
        {"role": "BEGIN", "opaque": True}
    )
    end = ActionDeclaration.from_dict(
        {"role": "END", "opaque": True}
    )

    assert begin.is_opaque
    assert end.is_opaque


def test_action_declaration_defaults_to_transparent_boundary_roles():
    begin = ActionDeclaration.from_dict({"role": "BEGIN"})
    end = ActionDeclaration.from_dict({"role": "END"})
    body = ActionDeclaration.from_dict({"role": "body", "kind": "inline"})

    assert not begin.is_opaque
    assert not end.is_opaque
    assert body.is_opaque


def test_construct_declaration_from_dict_adds_missing_boundary_actions():
    construct = ConstructDeclaration.from_dict(
        "demo",
        {
            "kind": "compound",
            "ast_node": "demo_node",
            "actions": [
                {"role": "body", "kind": "inline"},
            ],
        },
    )

    assert [(action.role, action.kind) for action in construct.actions] == [
        ("BEGIN", ActionKind()),
        ("body", ActionKind(inline=True)),
        ("END", ActionKind()),
    ]
    assert all(action.parent is construct for action in construct.actions)


def test_construct_declaration_from_dict_keeps_explicit_boundary_actions():
    construct = ConstructDeclaration.from_dict(
        "demo",
        {
            "kind": "compound",
            "ast_node": "demo_node",
            "actions": [
                {"role": "BEGIN", "kind": "annotated"},
                {"role": "body", "kind": "inline"},
                {"role": "END", "kind": "annotated"},
            ],
        },
    )

    assert [(action.role, action.kind) for action in construct.actions] == [
        ("BEGIN", ActionKind(annotated=True)),
        ("body", ActionKind(inline=True)),
        ("END", ActionKind(annotated=True)),
    ]


def test_kind_parse_reads_structure_and_flags():
    kind = ConstructKind.parse("function.compound")

    assert kind == ConstructKind(structure=StructureType.FUNCTION, compound=True)
    assert kind.procedure
    assert ConstructKind.parse("inline").structure is StructureType.STATEMENT
    assert ActionKind.parse(None) == ActionKind()


@pytest.mark.parametrize(
    ("kind_type", "text"),
    [
        (ConstructKind, "loop.cycle"),
        (ConstructKind, "loop.alternative"),
        (ConstructKind, "inline.inline"),
        (ConstructKind, "optional"),
        (ActionKind, "loop"),
        (ActionKind, "noop"),
        (ActionKind, "inline..condition"),
    ],
)
def test_kind_parse_rejects_unknown_or_repeated_words(
    kind_type: type[ConstructKind] | type[ActionKind], text: str
):
    with pytest.raises(ValueError):
        kind_type.parse(text)


def test_construct_declaration_from_dict_keeps_boundary_actions_explicit_opaque():
    construct = ConstructDeclaration.from_dict(
        "demo",
        {
            "kind": "compound",
            "ast_node": "demo_node",
            "actions": [
                {"role": "BEGIN", "opaque": True},
                {"role": "body", "kind": "inline"},
                {"role": "END", "opaque": True},
            ],
        },
    )

    assert [action.is_opaque for action in construct.actions] == [True, True, True]


@pytest.mark.parametrize("role", ["BEGIN", "END", "unknown", True])
def test_implicit_end_requires_declared_action(role):
    with pytest.raises(ValueError, match="implicit_end_action"):
        ConstructDeclaration.from_dict(
            "demo", {"kind": "compound", "ast_node": "demo", "implicit_end_action": role}
        )


@pytest.mark.parametrize("fallback", [["other", "END"], ["other", "finish", "END"], ["other", "END", "finish"]])
def test_implicit_end_redirects_compiled_targets_only(fallback):
    rule = ConstructDeclaration.from_dict(
        "demo",
        {
            "kind": "compound",
            "ast_node": "demo",
            "implicit_end_action": "finish",
            "actions": [{"role": role} for role in ("body", "other", "finish")],
            "transitions": [
                {"from": "BEGIN", "to": "body", "to_when_absent": fallback.copy()},
                {"from": "body", "to": "other", "to_when_absent": "END"},
                {"from": "other", "to": "END"},
                {"from": "finish", "to": "END"},
            ],
        },
    )
    assert [(t.to_role, t.to_when_absent) for t in rule.compiled_transitions()] == [
        ("body", ["other", "finish", "END"]),
        ("other", ["finish", "END"]),
        ("finish", "END"),
        ("END", None),
    ]
    assert rule.transitions[0].to_when_absent == fallback
    assert rule.transitions[2].to_role == "END"


def test_construct_declaration_compiled_transitions_expand_generalization():
    construct = ConstructDeclaration(
        name="sequence",
        kind=ConstructKind.parse("compound"),
        ast_node="sequence_node",
        actions=[
            ActionDeclaration(role="BEGIN"),
            ActionDeclaration(role="first", kind=ActionKind.parse("inline"), generalization="item"),
            ActionDeclaration(role="next", kind=ActionKind.parse("inline"), generalization="item"),
            ActionDeclaration(role="END"),
        ],
        transitions=[
            TransitionDeclaration(from_role="BEGIN", to_role="first"),
            TransitionDeclaration(
                from_role="item", to_role="next", to_when_absent="END"
            ),
        ],
    )

    compiled = construct.compiled_transitions()

    assert [(transition.from_role, transition.to_role) for transition in compiled] == [
        ("BEGIN", "first"),
        ("first", "next"),
        ("next", "next"),
    ]
    assert all(transition.from_role != "item" for transition in compiled)


def test_construct_declaration_compiled_transition_search_supports_generalization():
    construct = ConstructDeclaration(
        name="sequence",
        kind=ConstructKind.parse("compound"),
        ast_node="sequence_node",
        actions=[
            ActionDeclaration(role="first", kind=ActionKind.parse("inline"), generalization="item"),
            ActionDeclaration(role="next", kind=ActionKind.parse("inline"), generalization="item"),
        ],
        transitions=[TransitionDeclaration(from_role="item", to_role="next")],
    )

    concrete = construct.compiled_transitions_from_role("first")
    generalized = construct.compiled_transitions_from_role("item")

    assert [transition.from_role for transition in concrete] == ["first"]
    assert [transition.from_role for transition in generalized] == ["first", "next"]


def test_construct_declaration_compiled_transitions_merge_effects_without_overwriting_transition_effect():
    action_effect = EffectDeclaration(
        interruption_stop=InterruptionType.RETURN,
        call_stack=CallStackAction.ADD_FRAME,
    )
    transition_effect = EffectDeclaration(interruption_start=InterruptionType.NONE)
    construct = ConstructDeclaration(
        name="loop",
        kind=ConstructKind.parse("compound"),
        ast_node="loop_node",
        actions=[
            ActionDeclaration(role="BEGIN", effects=action_effect),
            ActionDeclaration(role="body", kind=ActionKind.parse("inline")),
        ],
        transitions=[
            TransitionDeclaration(
                from_role="BEGIN", to_role="END", effects=transition_effect
            ),
            TransitionDeclaration(
                from_role="END", to_role="BEGIN", effects=transition_effect
            ),
        ],
    )

    begin_transition, end_transition = construct.compiled_transitions()

    assert begin_transition.effects is not None
    assert begin_transition.effects.interruption_start is InterruptionType.NONE
    assert begin_transition.effects.interruption_stop is InterruptionType.RETURN
    assert begin_transition.effects.call_stack is CallStackAction.ADD_FRAME

    assert end_transition.effects is not None
    assert end_transition.effects.interruption_start is InterruptionType.NONE
    assert end_transition.effects.interruption_stop is None
    assert end_transition.effects.call_stack is None


def test_construct_effects_are_allowed_only_for_statement_constructs():
    stop_break = EffectDeclaration(interruption_stop=InterruptionType.BREAK)

    # Эффект оператора: атомарный inline и preorder-конструкт его несут.
    ConstructDeclaration(
        name="break", kind=ConstructKind.parse("inline"), ast_node="break_statement", effects=stop_break
    )
    ConstructDeclaration(
        name="return_call",
        kind=ConstructKind.parse("inline.compound"),
        ast_node="return_statement",
        preorder=True,
        effects=stop_break,
        actions=[ActionDeclaration(role="content", kind=ActionKind.parse("optional"))],
    )
    # У составного конструкта у выхода в END нет единственного источника.
    with pytest.raises(ValueError, match="construct effects are allowed only"):
        ConstructDeclaration(
            name="loop",
            kind=ConstructKind.parse("loop.compound"),
            ast_node="while_loop",
            effects=stop_break,
            actions=[ActionDeclaration(role="body", kind=ActionKind.parse("compound"))],
        )


def test_construct_declaration_compiled_transitions_merge_action_effect_into_all_outgoing_transitions():
    action_effect = EffectDeclaration(interruption_stop=InterruptionType.RETURN)
    construct = ConstructDeclaration(
        name="call",
        kind=ConstructKind.parse("compound"),
        ast_node="call_node",
        actions=[
            ActionDeclaration(role="func", kind=ActionKind.parse("compound"), effects=action_effect),
            ActionDeclaration(role="END"),
        ],
        transitions=[
            TransitionDeclaration(from_role="func", to_role="END"),
            TransitionDeclaration(from_role="func", to_role="END", constraints=None),
        ],
    )

    compiled = construct.compiled_transitions()

    assert len(compiled) == 2
    assert all(transition.effects is not None for transition in compiled)
    assert all(
        transition.effects.interruption_stop is InterruptionType.RETURN
        for transition in compiled
        if transition.effects
    )


def test_construct_declaration_compiled_transitions_do_not_mutate_original_declarations():
    action_effect = EffectDeclaration(call_stack=CallStackAction.ADD_FRAME)
    construct = ConstructDeclaration(
        name="sequence",
        kind=ConstructKind.parse("compound"),
        ast_node="sequence_node",
        actions=[
            ActionDeclaration(
                role="first",
                kind=ActionKind.parse("inline"),
                generalization="item",
                effects=action_effect,
            ),
            ActionDeclaration(role="next", kind=ActionKind.parse("inline"), generalization="item"),
        ],
        transitions=[
            TransitionDeclaration(
                from_role="item", to_role="next", to_when_absent=["END"]
            ),
        ],
    )

    compiled = construct.compiled_transitions()
    compiled[0].to_when_absent.append("first")  # type: ignore[union-attr]
    compiled[0].effects.call_stack = CallStackAction.DROP_FRAME  # type: ignore[union-attr]

    assert construct.transitions[0].from_role == "item"
    assert construct.transitions[0].effects is None
    assert construct.transitions[0].to_when_absent == ["END"]
    assert action_effect.call_stack is CallStackAction.ADD_FRAME


def test_construct_declaration_ast_node_query_matches_node_conditions():
    construct = ConstructDeclaration(
        name="program_with_body",
        kind=ConstructKind.parse("program.compound"),
        ast_node={
            "query": [
                {"type": "program_entry_point", "exists": "body / [0]"},
                {
                    "type": "program_entry_point",
                    "equals": {"path": "body / [0] / type", "value": "int_literal"},
                },
                {
                    "type": "program_entry_point",
                    "length": {"path": "body", "equals": 1},
                },
                {
                    "type": "program_entry_point",
                    "contains": {"path": "tags", "value": "entry"},
                },
            ],
        },
    )

    assert construct.matches_ast_node(
        {
            "type": "program_entry_point",
            "body": [{"type": "int_literal"}],
            "tags": ["entry"],
        }
    )
    assert not construct.matches_ast_node(
        {
            "type": "program_entry_point",
            "body": [{"type": "identifier"}],
            "tags": ["entry"],
        }
    )


def test_construct_declaration_ast_node_query_supports_contains_any():
    construct = ConstructDeclaration(
        name="inline_compound_atom",
        kind=ConstructKind.parse("inline"),
        ast_node={
            "query": [
                {
                    "type": ["assignment_statement", "expression_statement"],
                    "contains_any": {
                        "key": "type",
                        "value_in": ["function_call", "method_call"],
                    },
                }
            ],
        },
    )

    assert construct.matches_ast_node(
        {
            "type": "assignment_statement",
            "left": {"type": "identifier"},
            "right": {
                "type": "function_call",
                "function": {"type": "identifier", "name": "f"},
            },
        }
    )
    assert not construct.matches_ast_node(
        {
            "type": "assignment_statement",
            "left": {"type": "identifier"},
            "right": {"type": "int_literal", "value": 1},
        }
    )

    logical_construct = ConstructDeclaration(
        name="inline_named_call_atom",
        kind=ConstructKind.parse("inline"),
        ast_node={
            "query": [
                {
                    "type": "assignment_statement",
                    "contains_any": {
                        "and": [
                            {"key": "type", "value": "function_call"},
                            {"not": {"key": "name", "value": "ignored"}},
                        ]
                    },
                }
            ],
        },
    )
    assert logical_construct.matches_ast_node(
        {
            "type": "assignment_statement",
            "right": {"type": "function_call", "name": "used"},
        }
    )


def test_locate_construct_declaration_supports_ast_node_query():
    declarations = load_construct_declarations_from_dict(
        {
            "program": {
                "kind": "program.compound",
                "ast_node": {
                    "query": [{"type": "program_entry_point", "exists": "body / [0]"}],
                },
            },
            "empty_program": {
                "kind": "program.compound",
                "ast_node": {
                    "query": [
                        {
                            "type": "program_entry_point",
                            "length": {"path": "body", "equals": 0},
                        }
                    ],
                },
            },
        }
    )

    matched = locate_construct_declaration_by_ast_node(
        {"type": "program_entry_point", "body": [{"type": "identifier"}]},
        declarations,
    )

    assert matched is not None
    assert matched.name == "program"
    assert (
        locate_construct_declaration_by_ast_node("program_entry_point", declarations)
        is None
    )


def test_locate_construct_declaration_supports_top_level_instanceof():
    declarations = load_construct_declarations_from_dict(
        {
            "statement": {
                "kind": "inline",
                "ast_node": {"instanceof": ["statement"]},
            },
        }
    )
    node: Node = {"id": 1, "type": "assignment_statement"}

    assert locate_construct_declaration_by_ast_node(node, declarations) is None

    matched = locate_construct_declaration_by_ast_node(
        node,
        declarations,
        type_matcher=lambda node, match_type: (
            match_type == "statement" and node["type"] == "assignment_statement"
        ),
    )

    assert matched is not None
    assert matched.name == "statement"


def test_locate_construct_declaration_supports_query_type_instanceof():
    declarations = load_construct_declarations_from_dict(
        {
            "loop_with_body": {
                "kind": "loop.compound",
                "ast_node": {
                    "query": [
                        {
                            "type": {"instanceof": "loop"},
                            "exists": "body",
                        }
                    ]
                },
            },
        }
    )

    matched = locate_construct_declaration_by_ast_node(
        {"id": 1, "type": "while_loop", "body": {"id": 2, "type": "block"}},
        declarations,
        type_matcher=lambda node, match_type: (
            match_type == "loop" and node["type"] == "while_loop"
        ),
    )

    assert matched is not None
    assert matched.name == "loop_with_body"


def test_locate_construct_declaration_prefers_exact_type_over_instanceof():
    declarations = load_construct_declarations_from_dict(
        {
            "statement": {
                "kind": "inline",
                "ast_node": {"instanceof": "statement"},
            },
            "assignment": {
                "kind": "inline",
                "ast_node": "assignment_statement",
            },
        }
    )

    matched = locate_construct_declaration_by_ast_node(
        {"id": 1, "type": "assignment_statement"},
        declarations,
        type_matcher=lambda node, match_type: (
            match_type == "statement" and node["type"] == "assignment_statement"
        ),
    )

    assert matched is not None
    assert matched.name == "assignment"


def test_locate_construct_declaration_prefers_more_specific_ast_node_query():
    declarations = load_construct_declarations_from_dict(
        {
            "inline_atom": {
                "kind": "inline",
                "ast_node": ["assignment_statement", "expression_statement"],
            },
            "inline_compound_atom": {
                "kind": "inline",
                "ast_node": {
                    "query": [
                        {
                            "type": ["assignment_statement", "expression_statement"],
                            "contains_any": {"key": "type", "value": "function_call"},
                        }
                    ]
                },
            },
        }
    )

    matched = locate_construct_declaration_by_ast_node(
        {
            "type": "assignment_statement",
            "right": {"type": "function_call"},
        },
        declarations,
    )

    assert matched is not None
    assert matched.name == "inline_compound_atom"


def test_load_construct_declarations_from_dict_skips_shared_entries():
    declarations = load_construct_declarations_from_dict(
        {
            "inline_atom_ast_nodes": ["identifier", "assignment_statement"],
            "inline_atom": {
                "kind": "inline",
                "ast_node": ["identifier", "assignment_statement"],
            },
        }
    )

    assert [declaration.name for declaration in declarations] == ["inline_atom"]


def test_construct_declaration_ast_node_query_supports_logical_operators():
    construct = ConstructDeclaration(
        name="branching_control",
        kind=ConstructKind.parse("alternative.compound"),
        ast_node={
            "query": [
                {
                    "or": [
                        {"type": "if_statement", "exists": "branches / [0]"},
                        {"type": "while_loop", "exists": "condition"},
                    ]
                },
                {
                    "not": {
                        "type": "while_loop",
                        "length": {"path": "body / statements", "equals": 0},
                    }
                },
            ]
        },
    )

    assert construct.matches_ast_node(
        {
            "type": "if_statement",
            "branches": [{"condition": {"type": "identifier"}}],
        }
    )
    assert not construct.matches_ast_node(
        {
            "type": "while_loop",
            "condition": {"type": "identifier"},
            "body": {"statements": []},
        }
    )


def test_construct_declaration_ast_node_query_rejects_multiple_checks_in_one_item():
    try:
        ConstructDeclaration(
            name="ambiguous_predicate",
            kind=ConstructKind.parse("inline"),
            ast_node={
                "query": [
                    {
                        "type": "identifier",
                        "exists": "name",
                        "contains": {"path": "tags", "value": "entry"},
                    }
                ]
            },
        )
    except ValueError as error:
        assert "at most one check operator" in str(error)
    else:
        raise AssertionError("Multiple ast_node checks in one query item should fail")


def test_construct_declarations_reject_duplicate_ast_node_predicates():
    data = {
        "first": {
            "kind": "inline",
            "ast_node": ["identifier", "int_literal"],
        },
        "second": {
            "kind": "inline",
            "ast_node": "identifier",
        },
    }

    try:
        load_construct_declarations_from_dict(data)
    except ValueError as error:
        assert "Duplicate ast_node predicate" in str(error)
    else:
        raise AssertionError("Duplicate ast_node predicate should fail")


def test_construct_declarations_reject_duplicate_shorthand_and_single_query_predicate():
    data = {
        "first": {
            "kind": "inline",
            "ast_node": "identifier",
        },
        "second": {
            "kind": "inline",
            "ast_node": {"query": [{"type": "identifier"}]},
        },
    }

    try:
        load_construct_declarations_from_dict(data)
    except ValueError as error:
        assert "Duplicate ast_node predicate" in str(error)
    else:
        raise AssertionError("Duplicate ast_node predicate should fail")


def test_construct_declarations_allow_same_ast_node_for_disjoint_languages():
    data = {
        "switch_structure": {
            "kind": "compound",
            "ast_node": "switch_statement",
            "applicable_languages": ["java", "c++"],
        },
        "match_structure": {
            "kind": "compound",
            "ast_node": "switch_statement",
            "applicable_languages": ["python"],
        },
    }

    names = [declaration.name for declaration in load_construct_declarations_from_dict(data)]

    assert names == ["switch_structure", "match_structure"]


@pytest.mark.parametrize("second_languages", [["c++", "python"], []])
def test_construct_declarations_reject_same_ast_node_for_overlapping_languages(
    second_languages: list[str],
):
    data = {
        "first": {
            "kind": "compound",
            "ast_node": "switch_statement",
            "applicable_languages": ["java", "c++"],
        },
        "second": {
            "kind": "compound",
            "ast_node": "switch_statement",
            "applicable_languages": second_languages,
        },
    }

    with pytest.raises(ValueError, match="Duplicate ast_node predicate"):
        load_construct_declarations_from_dict(data)


def test_construct_declaration_ast_node_query_supports_parent_type():
    construct = ConstructDeclaration(
        name="case_body_structure",
        kind=ConstructKind.parse("case_block.compound"),
        ast_node={
            "query": [
                {
                    "type": "compound_statement",
                    "parent_type": ["fallthrough_case_block", "default_case_block"],
                }
            ]
        },
    )
    parent_types = {1: "fallthrough_case_block", 2: "function_definition"}
    node: Node = {"type": "compound_statement", "id": 1}

    assert construct.matches_ast_node(node, parent_type_lookup=parent_types.get)
    assert not construct.matches_ast_node(
        {"type": "compound_statement", "id": 2}, parent_type_lookup=parent_types.get
    )
    # Без сведений о родителе проверка не выполняется.
    assert not construct.matches_ast_node(node)
