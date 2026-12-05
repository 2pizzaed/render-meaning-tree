from __future__ import annotations

import logging
import random
import re
import warnings
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import replace
from importlib.resources import as_file, files
from typing import Self, cast

from src.ast_managers import CodeManager, NodePathElement, ast_type_name
from src.generator.automaton import ConstructTransitionAutomaton
from src.generator.evaluation_order import unordered_member_steps
from src.generator.exceptions import BoxingNotSupportedError, ValueAnnotationError
from src.generator.fragment import (
    cyclomatic_complexity,
    first_code_line,
    fragment_rejections,
)
from src.generator.lookup import lookup_next_inline_compound_call_node
from src.generator.pipeline.classification import LearningProblemClassificationPipeline
from src.generator.problems import (
    DEFAULT_SEED,
    FragmentMetrics,
    ProblemGenerationConfig,
    ProblemMetrics,
    QuestionOrigin,
)
from src.generator.registry import SituationRegistry
from src.generator.skills import ERRORNEOUS_SKILLS
from src.generator.type_signatures import generate_types_and_signatures
from src.generator.value_annotations import bind_value_annotations
from src.generator.value_plan import (
    ValuePlan,
    action_key,
    chains_for_all_entries,
    choice_points,
    default_condition_values,
    default_patterns,
    entry_counts,
    is_receiver,
    receiver_values,
)
from src.generator.value_plan import plan_values as build_value_plan
from src.json_search import JSONPath
from src.model.rules import (
    SEQUENCE_STRUCTURES,
    ActionDeclaration,
    ConstructDeclaration,
    EffectDeclaration,
    StructureType,
    TransitionDeclaration,
    load_construct_declarations,
    locate_construct_declaration_by_ast_node,
)
from src.model.situation import Action, Construct, SemanticValue, TraceAct
from src.pipeline import Pipeline
from src.types import CALL_NODE_TYPES, Node, NodeQueryFormat

__all__ = ["LearningProblemClassificationPipeline", "LearningProblemGeneratorPipeline"]

logger = logging.getLogger(__name__)

# Правило не сопоставляется с AST само: его выбирает _eval_group_declaration.
_EVAL_GROUP_RULE = "eval_unordered_structure"

type Branch = Pipeline[SituationRegistry]


class LearningProblemGeneratorPipeline(Pipeline[SituationRegistry]):
    """Генерирует учебные задачи по фрагменту кода.

    Первые стадии строят ситуацию: rules -> конструкты -> actions -> начальная трасса
    -> значения условий по умолчанию; ``run_until("assign_default_values")`` даёт её
    без рассуждателя. Дальше фрагмент проверяется, планируются варианты значений (по
    ветке LearningProblemClassificationPipeline на вариант), и select_problems
    отбирает до top_k задач. Результаты - LearningProblem отобранных веток.
    """

    stages = (
        "load_rules",
        "generate_constructs",
        "fill_actions",
        "generate_types_and_signatures",
        "bind_value_annotations",
        "create_default_situation",
        "assign_default_values",
        "check_fragment",
        "plan_values",
        "generate_values",
        "select_problems",
    )

    @classmethod
    def from_code(
        cls,
        code: CodeManager,
        *,
        seed: int = DEFAULT_SEED,
        config: ProblemGenerationConfig | None = None,
    ) -> Self:
        config = config or ProblemGenerationConfig()
        return cls(
            SituationRegistry(code=code, config=config, budget=config.new_budget(), seed=seed)
        )

    def set_origin(self, origin: str, license: str | None = None) -> Self:
        """Источник и лицензия фрагмента для метаданных задач; вызывать до генерации веток."""
        self.registry.origin = QuestionOrigin(origin, license)
        return self

    @property
    def config(self) -> ProblemGenerationConfig:
        if self.registry.config is None:
            raise RuntimeError("SituationRegistry.config is not set")
        return self.registry.config

    def describe(self) -> str:
        fragment = self.registry.fragment
        description = fragment.description if fragment else first_code_line(self.code)
        return f"фрагмент {description!r}"

    @property
    def code(self) -> CodeManager:
        return self.registry.code

    @property
    def root_rule(self) -> ConstructDeclaration:
        if not self.registry.rules:
            raise RuntimeError("Construct declarations are not loaded")
        return self.registry.rules[0]

    def load_rules(self) -> None:
        resource = files("src").joinpath("resources", "constructs.yml")
        with as_file(resource) as resource_path:
            self.registry.rules = load_construct_declarations(resource_path)
        self.registry.rules = [
            construct
            for construct in self.registry.rules
            if construct.applicable_to_language(self.code.language)
        ]
        self._patch_rules_for_language()

    def _patch_rules_for_language(self) -> None:
        # Без явных границ блоков C++/Java размечаются, как Python: по умолчанию правил.
        if self.code.language == "python" or not self.config.options.explicit_compound_boundaries:
            return

        for construct in self.registry.rules:
            for action in construct.actions:
                if action.kind.compound:
                    action.opaque = False
                if construct.kind.structure is StructureType.BLOCK and action.role in {
                    "BEGIN",
                    "END",
                }:
                    action.opaque = True

    def _build_construct(self, ast_id: int, node: Node) -> Construct | None:
        if ast_id in self.registry.constructs:
            return self.registry.constructs[ast_id]
        node_type: str = cast(str, node.get("type"))
        construct_decl = self._eval_group_declaration(ast_id, node) or self._locate_construct_declaration(node)
        if not construct_decl:
            # Ветви if и switch - части своего ветвления, а не самостоятельные операторы.
            is_branch = node_type == "condition_branch" or self.code.ast.instanceof(
                ast_id, "case_block"
            )
            if not is_branch and self.code.ast.instanceof(ast_id, "statement"):
                warnings.warn(
                    f"No construct declaration found for AST node type {node_type!r} (id: {ast_id})",
                    stacklevel=2,
                )
            return
        if not construct_decl.should_build_construct:
            # конструкты для этих AST структур либо атомарные actions, либо не нужны рассуждателю
            return
        if construct_decl.kind.structure is StructureType.CALL and not self._calls_program_procedure(ast_id):
            return
        # Подвыражение с вызовами внутри оператора или условия выполняется через content
        # самого внешнего inline.compound: свой конструкт продублировал бы его действия.
        if (
            _is_inline_compound(construct_decl)
            and construct_decl.name != _EVAL_GROUP_RULE
            and self._outer_inline_compound(ast_id) is not None
        ):
            return
        parent = self._build_parent_construct(ast_id)
        if parent is None and construct_decl is not self.root_rule:
            raise ValueError(
                f"Non-root construct {construct_decl.name!r} for AST node {ast_id} has no parent construct"
            )
        self.registry.constructs[ast_id] = Construct(
            parent, ast_id, construct_decl, self.registry
        )
        return self.registry.constructs[ast_id]

    def _build_parent_construct(self, ast_id: int) -> Construct | None:
        # Вызовы внутри оператора, в том числе в аргументах другого вызова, - плоские
        # действия content самого внешнего inline.compound, а не потомки ближайшего конструкта.
        # Исключение - операнды группы свободного порядка: они действия самой группы.
        outer = self._outer_inline_compound(ast_id)
        if outer is not None:
            return self._build_construct(*(self._enclosing_eval_group(ast_id, outer[0]) or outer))
        par_node = self.code.ast.get_parent_of(ast_id)
        while par_node:
            par_node_id = cast(int | None, par_node.get("id"))
            if par_node_id is None:
                return None
            parent = self._build_construct(par_node_id, par_node)
            if parent is not None:
                return parent
            par_node = self.code.ast.get_parent_of(par_node_id)
        return None

    def _outer_inline_compound(self, ast_id: int) -> tuple[int, Node] | None:
        """Самый внешний предок узла, для которого строится конструкт inline.compound."""
        outer: tuple[int, Node] | None = None
        par_node = self.code.ast.get_parent_of(ast_id)
        while par_node:
            par_node_id = cast(int | None, par_node.get("id"))
            if par_node_id is None:
                break
            decl = self._locate_construct_declaration(par_node)
            if decl is not None and decl.should_build_construct and _is_inline_compound(decl):
                outer = (par_node_id, par_node)
            par_node = self.code.ast.get_parent_of(par_node_id)
        return outer

    def _eval_group_declaration(self, ast_id: int, node: Node) -> ConstructDeclaration | None:
        """Правило группы для оператора со свободным порядком операндов внутри inline.compound."""
        if unordered_member_steps(node, self.code.language) is None:
            return None
        outer = self._outer_inline_compound(ast_id)
        if outer is None:
            return None
        # Вложенная группа входит в охватывающую: её участники - действия внешней группы.
        if self._enclosing_eval_group(ast_id, outer[0]) is not None:
            return None
        return next((rule for rule in self.registry.rules if rule.name == _EVAL_GROUP_RULE), None)

    def _enclosing_eval_group(self, ast_id: int, outer_id: int) -> tuple[int, Node] | None:
        """Самая внешняя группа свободного порядка между узлом и внешним inline.compound."""
        group: tuple[int, Node] | None = None
        par_node = self.code.ast.get_parent_of(ast_id)
        while par_node:
            par_node_id = cast(int | None, par_node.get("id"))
            if par_node_id is None or par_node_id == outer_id:
                break
            if unordered_member_steps(par_node, self.code.language) is not None:
                group = par_node_id, par_node
            par_node = self.code.ast.get_parent_of(par_node_id)
        return group

    def _locate_construct_declaration(self, node: Node) -> ConstructDeclaration | None:
        # Конструктор и деструктор имеют ту же структуру declaration/body,
        # поэтому используют существующее правило определения процедуры.
        if node["type"] in {"object_constructor_definition", "object_destructor_definition"}:
            return next((rule for rule in self.registry.rules if rule.name == "func_def_structure"), None)
        return locate_construct_declaration_by_ast_node(
            node,
            self.registry.rules,
            type_matcher=self._matches_ast_node_type,
            call_matcher=self._calls_program_procedure,
            parent_type_lookup=self.code.ast.parent_type_of,
        )

    def _matches_ast_node_type(self, node: NodeQueryFormat, node_type: str) -> bool:
        ast_id = cast(int | None, node.get("id"))
        if ast_id is None:
            return False
        return self.code.ast.instanceof(ast_id, node_type)

    def _calls_program_procedure(self, call_id: int) -> bool:
        """Вызов процедуры с телом во фрагменте, без выбора исполняемого определения.

        Подходит одноимённое определение вне классов (для вызова функции) или в классе
        получателя и его предках. Какое из них выполнится, выбирает TPG по сигнатурам.
        """
        call = self.code.get_node_by_id(call_id)
        if call is None or call["type"] not in CALL_NODE_TYPES:
            return False
        callee = call.get("method_name") or call.get("function")
        if isinstance(callee, dict) and callee.get("type") == "qualified_identifier":
            callee = callee.get("member")
        name = self.code._scope_node_name(callee)
        definitions = [
            cast(Node, declaration)
            for node in self.code.nodes_cache.values()
            if isinstance(node.get("body"), dict)
            and isinstance(declaration := node.get("declaration"), dict)
            and declaration.get("type") in {"function_declaration", "method_declaration"}
        ]
        # Сохранённый в AST прототип внешней процедуры не делает её тело локальным.
        resolved_id = call.get("resolved_declaration_id")
        resolved = self.code.get_node_by_id(resolved_id) if isinstance(resolved_id, int) else None
        if resolved is not None and not any(
            self.code.procedure_key(declaration) == self.code.procedure_key(resolved)
            for declaration in definitions
        ):
            return False
        receiver = self.code.call_owner_type(call_id)
        owners = self.code.type_ancestor_names(receiver) if receiver is not None else set()
        for declaration in definitions:
            if self.code.procedure_name(declaration) != name:
                continue
            declared_owner = self.code.procedure_owner_type(declaration)
            if (
                declared_owner is None
                and call["type"] == "function_call"
                or declared_owner is not None
                and ast_type_name(declared_owner) in owners
            ):
                return True
        return False

    def generate_constructs(self) -> None:
        for ast_id, node in self.code.nodes_cache.items():
            self._build_construct(ast_id, node)

    def _lookup_node_without_identification(
        self,
        construct: Construct,
        action_decl: ActionDeclaration,
        previous_path: JSONPath | None,
    ) -> tuple[Node | None, JSONPath | None]:
        if _is_inline_compound(construct.rule):
            inline_call_node = lookup_next_inline_compound_call_node(
                construct, previous_path
            )
            return inline_call_node if inline_call_node is not None else (None, None)

        if construct.rule.kind.structure is StructureType.CALL and action_decl.role == "func":
            # Это место вызова. Определение выбирает TPG по сигнатурам.
            return construct.ast_node, None
        raise ValueError(
            f"{action_decl.role} in {construct.rule.name} can't be identified"
        )

    def _add_action_for_node(
        self,
        construct: Construct,
        action_decl: ActionDeclaration,
        child: Node,
        automaton: ConstructTransitionAutomaton,
    ) -> Action:
        ast_id = cast(int | None, child.get("id"))
        for existing in self.registry.get_related_actions(construct):
            if existing.ast_id == ast_id and existing.rule is action_decl:
                return existing

        action = Action(
            ast_id=ast_id,
            values=[],
            rule=action_decl,
            parent=construct,
            owner=self.registry,
            effects=self._inline_effects_for_node(child),
        )
        self.registry.add(action)
        return action

    def _inline_effects_for_node(self, node: Node) -> EffectDeclaration | None:
        inline_rule = locate_construct_declaration_by_ast_node(
            node,
            self.registry.rules,
            type_matcher=self._matches_ast_node_type,
            call_matcher=self._calls_program_procedure,
            parent_type_lookup=self.code.ast.parent_type_of,
        )
        if inline_rule is None:
            return None
        # Эффект конструкта - эффект самого оператора, его несёт действие узла. Такие эффекты
        # есть только у атомарных inline (конструкт не строится) и preorder-конструктов
        # (действие выполняется после их END) - см. ConstructDeclaration.__post_init__.
        return inline_rule.effects

    def _resolve_action_node(
        self,
        construct: Construct,
        action_decl: ActionDeclaration,
        previous_path: JSONPath | None,
    ) -> tuple[Node | None, JSONPath | None]:
        if not action_decl.identification:
            return self._lookup_node_without_identification(
                construct, action_decl, previous_path
            )

        resolved_path = action_decl.identification.resolve_json(
            construct.ast_node,
            previous_path=previous_path,
        )
        if resolved_path is not None:
            return cast(Node, resolved_path.value), resolved_path.path
        if _has_assumed_value(action_decl):
            return self._lookup_node_without_identification(
                construct, action_decl, previous_path
            )
        return None, None

    def _add_assumed_action(
        self,
        construct: Construct,
        action_decl: ActionDeclaration,
        assumed_value: bool,
    ) -> Action:
        for existing in self.registry.get_related_actions(construct):
            if (
                existing.ast_id == 0
                and existing.rule is action_decl
                and existing.assumed_value == assumed_value
            ):
                return existing

        action = Action(
            ast_id=0,
            values=[SemanticValue(assumed_value)],
            rule=action_decl,
            parent=construct,
            owner=self.registry,
            ast_type="bool_literal",
            assumed_value=assumed_value,
        )
        self.registry.add(action)
        return action

    def fill_actions(self) -> None:
        for construct in self.registry.constructs.values():
            self._fill_construct_actions(construct)
        self._promote_procedural_entry_body_to_root()

    def generate_types_and_signatures(self) -> None:
        """Собрать пользовательские типы и сигнатуры объявлений из AST."""
        try:
            generate_types_and_signatures(self.registry)
        except BoxingNotSupportedError as error:
            self.terminate(str(error))

    def _fill_construct_actions(self, construct: Construct) -> None:
        automaton = ConstructTransitionAutomaton(construct.rule)
        # Структурно обходим граф переходов, передавая JSON path предыдущего
        # action occurrence для identification вида "next".
        queue: deque[tuple[str, str, JSONPath | None, tuple[str, ...]]] = deque()
        for transition in automaton.transitions_from("BEGIN"):
            queue.append(
                (
                    transition.to_role,
                    transition.to_role,
                    None,
                    _transition_absent_roles(transition),
                )
            )

        # Одна роль может найтись в нескольких AST path (sequence next / elif),
        # но один и тот же (role, path) нельзя разворачивать бесконечно.
        visited: set[tuple[str, JSONPath | int | None]] = set()
        while queue:
            role, materialize_role, previous_path, fallback_roles = queue.popleft()
            if role in {"BEGIN", "END"}:
                continue

            resolve_decl = automaton.action_by_role(role)
            materialize_decl = automaton.action_by_role(materialize_role)
            try:
                child, path = self._resolve_action_node(
                    construct, resolve_decl, previous_path
                )
            except ValueError:
                if not _has_assumed_value(resolve_decl) and not _is_optional_action(
                    resolve_decl
                ):
                    raise
                child, path = None, None
            if child is None:
                assumed_value = _assumed_value(resolve_decl)
                if assumed_value is not None:
                    action_key = (materialize_role, 0)
                    if action_key in visited:
                        continue
                    visited.add(action_key)

                    self._add_assumed_action(
                        construct,
                        materialize_decl,
                        assumed_value,
                    )
                    for transition in automaton.transitions_from(materialize_role):
                        absent_roles = _transition_absent_roles(transition)
                        queue.append(
                            (
                                transition.to_role,
                                transition.to_role,
                                previous_path,
                                absent_roles,
                            )
                        )
                    continue

                # Если основной target отсутствует, идем по to_when_absent от
                # того же предыдущего occurrence.
                queue.extend(
                    (fallback_role, fallback_role, previous_path, ())
                    for fallback_role in fallback_roles
                )
                continue

            action_key = (
                materialize_role,
                path if path is not None else cast(int | None, child.get("id")),
            )
            if action_key in visited:
                continue
            visited.add(action_key)

            if self._is_noop_node(child, construct):
                for transition in automaton.transitions_from(role):
                    absent_roles = _transition_absent_roles(transition)
                    next_role = transition.to_role
                    next_decl = automaton.action_by_role(next_role)
                    next_materialize_role = next_role
                    if (
                        materialize_decl.generalization is not None
                        and materialize_decl.generalization == next_decl.generalization
                    ):
                        next_materialize_role = materialize_role
                    queue.append((next_role, next_materialize_role, path, absent_roles))
                continue

            self._add_action_for_node(construct, materialize_decl, child, automaton)
            for transition in automaton.transitions_from(materialize_role):
                absent_roles = _transition_absent_roles(transition)
                queue.append(
                    (transition.to_role, transition.to_role, path, absent_roles)
                )

    def _is_noop_node(self, node: Node, construct: Construct) -> bool:
        matched_rule = locate_construct_declaration_by_ast_node(
            node,
            self.registry.rules,
            type_matcher=self._matches_ast_node_type,
            call_matcher=self._calls_program_procedure,
            parent_type_lookup=self.code.ast.parent_type_of,
        )
        if matched_rule is None:
            return False
        # Определение процедуры - не шаг последовательности операторов.
        if matched_rule.kind.procedure:
            return construct.rule.kind.structure in SEQUENCE_STRUCTURES
        return matched_rule.kind.noop

    def _promote_procedural_entry_body_to_root(self) -> None:
        entry_points = self.code.ast.find_paths_by_type("program_entry_point")
        if not isinstance(entry_points, Sequence) or not entry_points:
            return

        entry_point_path = entry_points[0]
        if not isinstance(entry_point_path, NodePathElement):
            return
        entry_point = entry_point_path.get(self.code.ast)
        if not isinstance(entry_point, dict):
            return

        root_construct = self.registry.constructs.get(entry_point_path.id)
        if root_construct is None:
            return
        if any(
            action.is_opaque
            for action in self.registry.get_related_actions(root_construct)
        ):
            return

        entry_node_id = cast(int | None, entry_point.get("entry_point_node_id"))
        if entry_node_id is None:
            return
        entry_node = self.code.get_node_by_id(entry_node_id)
        if not isinstance(entry_node, dict):
            return
        if cast(str | None, entry_node.get("type")) not in {
            "function_definition",
            "method_definition",
        }:
            return

        body_node = cast(Node | None, entry_node.get("body"))
        if not isinstance(body_node, dict):
            return
        body_id = cast(int | None, body_node.get("id"))
        if body_id is None:
            return

        body_construct = self.registry.constructs.get(body_id)
        if body_construct is None:
            return

        self._remove_construct_actions(root_construct)
        self.registry.constructs.pop(entry_point_path.id, None)
        # Определения остальных функций переходят под новый корень: иначе у тела функции
        # и вызывающего кода нет общего конструкта.
        entry_construct = self.registry.constructs.get(entry_node_id)
        for construct in self.registry.constructs.values():
            if construct.parent is root_construct and construct is not entry_construct:
                construct.parent = body_construct

        body_construct.rule = self.root_rule
        body_construct.parent = None
        self._rebind_construct_actions(body_construct)

        self.registry.redirected_root = body_construct
        self.registry.redirected_root_lookup_ids = {entry_point_path.id, body_id}

    def _remove_construct_actions(self, construct: Construct) -> None:
        for action in self.registry.get_related_actions(construct):
            if action.ast_id is None:
                self.registry.anonymous_actions = [
                    existing
                    for existing in self.registry.anonymous_actions
                    if existing is not action
                ]
                continue
            actions = self.registry.actions.get(action.ast_id, [])
            filtered = [existing for existing in actions if existing is not action]
            if filtered:
                self.registry.actions[action.ast_id] = filtered
            else:
                self.registry.actions.pop(action.ast_id, None)

    def _rebind_construct_actions(self, construct: Construct) -> None:
        for action in self.registry.get_related_actions(construct):
            rebound_rule = construct.rule.action_declaration_by_role(action.rule.role)
            if rebound_rule is not None:
                action.rule = rebound_rule

    def bind_value_annotations(self) -> None:
        try:
            bind_value_annotations(self.registry)
        except ValueAnnotationError as error:
            self.terminate(str(error))

    def create_default_situation(self) -> None:
        entry_point = self.registry.get_construct_for(
            self.code.ast.find_paths_by_type("program_entry_point")[0].id
        )
        assert entry_point, "Unknown entry point"
        self.registry.add(
            TraceAct(
                entry_point.begin_action(),
                None,
                self.registry,
            )
        )

    def assign_default_values(self) -> None:
        points = choice_points(self.registry, max_loop_iterations=self.config.max_loop_iterations)
        patterns = default_patterns(self.registry)
        chains = chains_for_all_entries(self.registry, points, patterns)
        entries = entry_counts(self.registry, points, patterns)
        for action in (*self.registry.all_actions(), *self.registry.anonymous_actions):
            if action.annotation is not None:
                action.values = action.annotation.semantic_values()
            elif is_receiver(action):
                action.values = receiver_values(
                    self.registry, action, entries.get(action.parent.ast_id)
                )
            else:
                values = chains.get(action_key(action), default_condition_values(action))
                action.values = [SemanticValue(value) for value in values]
            action.bind_values()

    def check_fragment(self) -> None:
        reasons = fragment_rejections(
            self.registry, max_loop_iterations=self.config.max_loop_iterations
        )
        if reasons:
            self.terminate("; ".join(reasons))
            return
        self.registry.fragment = FragmentMetrics(
            cyclomatic_complexity=cyclomatic_complexity(self.code),
            description=first_code_line(self.code),
        )

    def plan_values(self) -> None:
        config = self.config
        self.registry.value_plan = build_value_plan(
            self.registry,
            max_loop_iterations=config.max_loop_iterations,
            random_variants=config.random_variants,
            max_variants=config.max_variants,
            seed=self.registry.seed,
        )

    def generate_values(self) -> None:
        for variant in self._value_plan.variants:
            child = self.fork_redirect(LearningProblemClassificationPipeline)
            child.registry.variant = variant

    def select_problems(self) -> None:
        """Дедупликация, оценка Q и отбор до top_k задач среди выживших веток."""
        branches = list(self.forked)
        survivors = self._drop_duplicates([branch for branch in branches if not branch.is_terminated])
        rejected = [branch for branch in branches if branch.is_terminated]
        self._score(survivors)

        config = self.config
        selected = survivors
        if len(survivors) > config.top_k:
            if config.selection == "score":
                ranked = sorted(survivors, key=lambda branch: (-_score(branch), _index(branch)))
                selected = ranked[: config.top_k]
            else:
                rng = random.Random(f"{self.registry.seed}:select")
                selected = rng.sample(survivors, config.top_k)
            for branch in survivors:
                if branch not in selected:
                    branch.terminate(
                        f"не вошла в отбор ({config.selection}, Q={_score(branch):.2f})"
                    )
        self._log_summary(len(branches), rejected, len(survivors) - len(selected), len(selected))
        self.prune()

    @property
    def _value_plan(self) -> ValuePlan:
        if self.registry.value_plan is None:
            raise RuntimeError("SituationRegistry.value_plan is not set")
        return self.registry.value_plan

    def _drop_duplicates(self, branches: list[Branch]) -> list[Branch]:
        """Из веток с одинаковыми итоговыми цепочками остаётся вариант с меньшим номером."""
        first_by_values: dict[object, int] = {}
        unique: list[Branch] = []
        for branch in branches:
            key = tuple(
                (action_key(action), tuple(value.bool_value for value in action.values))
                for action in branch.registry.all_actions()
                if action.is_condition
            )
            if key in first_by_values:
                branch.terminate(f"повторяет вариант #{first_by_values[key]}")
                continue
            first_by_values[key] = _index(branch)
            unique.append(branch)
        return unique

    def _score(self, branches: list[Branch]) -> None:
        """Q = (α·S + (1−α)·C) / (1 + N/N₀); C нормируется по концептам всех веток."""
        config = self.config
        all_concepts = set().union(*(_metrics(branch).concepts for branch in branches))
        for branch in branches:
            metrics = _metrics(branch)
            skills = len(metrics.skills & ERRORNEOUS_SKILLS) / len(ERRORNEOUS_SKILLS)
            concepts = len(metrics.concepts) / len(all_concepts) if all_concepts else 0.0
            quality = config.alpha * skills + (1 - config.alpha) * concepts
            score = quality / (1 + metrics.steps / config.steps_scale)
            branch.registry.metrics = replace(metrics, score=score)

    def _log_summary(
        self, variants: int, rejected: list[Branch], not_selected: int, selected: int
    ) -> None:
        # Причины группируются по первой части без чисел: «повторяет вариант #N».
        reasons = Counter(
            re.sub(r"\d+", "N", (branch.termination_reason or "без причины").split(";")[0])
            for branch in rejected
        )
        details = ", ".join(f"{reason}: {count}" for reason, count in reasons.items())
        budget = self.registry.budget
        logger.log(
            logging.INFO if selected else logging.WARNING,
            "%s: вариантов %d, отказов %d%s, не вошли в отбор %d, отобрано %d, "
            "вызовов рассуждателя %d, %.0f с",
            self.describe(),
            variants,
            len(rejected),
            f" ({details})" if details else "",
            not_selected,
            selected,
            budget.calls if budget else 0,
            budget.elapsed_seconds if budget else 0.0,
        )


def _transition_absent_roles(transition: TransitionDeclaration) -> tuple[str, ...]:
    """Нормализовать to_when_absent в кортеж ролей."""

    if transition.to_when_absent is None:
        return ()
    if isinstance(transition.to_when_absent, list):
        return tuple(transition.to_when_absent)
    return (transition.to_when_absent,)


def _is_inline_compound(rule: ConstructDeclaration) -> bool:
    return rule.kind.inline and rule.kind.compound


def _has_assumed_value(action_decl: ActionDeclaration) -> bool:
    return _assumed_value(action_decl) is not None


def _is_optional_action(action_decl: ActionDeclaration) -> bool:
    return action_decl.kind.optional


def _assumed_value(action_decl: ActionDeclaration) -> bool | None:
    return (
        action_decl.behaviour.assumed_value
        if action_decl.behaviour is not None
        else None
    )


def _metrics(branch: Branch) -> ProblemMetrics:
    if branch.registry.metrics is None:
        raise RuntimeError("SituationRegistry.metrics is not set")
    return branch.registry.metrics


def _score(branch: Branch) -> float:
    return _metrics(branch).score or 0.0


def _index(branch: Branch) -> int:
    variant = branch.registry.variant
    return variant.index if variant is not None else -1
