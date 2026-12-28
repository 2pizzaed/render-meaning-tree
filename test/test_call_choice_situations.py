"""Какое определение выполняет тренажёр при вызове: таблица ситуаций по языкам.

Каждая строка - программа, определения, которые она выполняет, и текущий исход тренажёра.
Исход фиксирует и известные расхождения с языком: неверный вердикт или отказ. Когда
поведение меняется, исход строки обновляется - таблица показывает, что поддержано.
"""

import logging
from pathlib import Path

import pytest

from src.ast_managers import prepare_code
from src.generator.fragment import definition_choice_rejections, signature_label
from src.generator.pipeline import LearningProblemGeneratorPipeline
from src.generator.problems import ProblemGenerationConfig
from src.generator.utilities import code_snippet_to_problems
from src.helpers.tpg.reasoning import solve_graph_full_reasoning
from src.types import SupportedProgrammingLanguage

# Исход тренажёра, если он расходится с программой:
# - список - определения, в которые входит тренажёр (пустой - вызов не трассируется);
# - строка - отказ: часть причины, по которой генератор отклоняет фрагмент.
type Outcome = list[str] | str

AMBIGUOUS = "правила тренажёра не позволяют выбрать одно определение"
NO_DEFINITION = "не подходит ни одно определение"
VARARGS = "переменное число аргументов (varargs) не поддерживается"
OBJECT_CLASS_UNKNOWN = "класс объекта в вызове f не виден по коду"
UNKNOWN_FRAME_RECEIVER = "вызов f: не удалось определить класс объекта"


def _java(classes: str, body: str, statics: str = "") -> str:
    return f"{classes} class Main {{ {statics} public static void main(String[] args) {{ {body} }} }}"


_JAVA_OVERRIDE = "class A { int f() {return 1;} } class B extends A { int f() {return 2;} }"
_JAVA_DEFAULT = "interface I { default int f() {return 1;} } "
_JAVA_INHERITED = "class A { public int f() {return 2;} } class B extends A implements I {}"
_JAVA_SUBINTERFACE = (
    _JAVA_DEFAULT + "interface J extends I { default int f() {return 2;} } class B implements I, J {}"
)
_CPP_VIRTUAL = "struct A { virtual int f() {return 1;} }; struct B : A { int f() override {return 2;} };\n"
_CPP_TWO_OVERRIDES = (
    "struct A { virtual int f() {return 1;} }; "
    "struct B : virtual A { int f() override {return 2;} }; "
    "struct C : virtual A { int f() override {return 3;} }; "
)
_PYTHON_OVERRIDE = "class A:\n def f(self):\n  return 1\nclass B(A):\n def f(self):\n  return 2\n"
_PYTHON_BRANCHES = _PYTHON_OVERRIDE + "class C(A):\n def f(self):\n  return 3\n"

_PYTHON_HIDING = (
    "class A:\n def f(self, x):\n  return 1\nclass B(A):\n def f(self, x, y=0):\n  return 2\n"
)


def _case(
    case_id: str,
    language: SupportedProgrammingLanguage,
    code: str,
    executes: list[str],
    outcome: Outcome | None = None,
) -> object:
    """Строка таблицы; без ``outcome`` тренажёр входит в те же определения, что и программа."""
    return pytest.param(language, code, executes, outcome, id=case_id)


SITUATIONS = [
    # Поле объекта через this и без
    _case(
        "field_this-java",
        "java",
        _java(
            "class Counter { int value; void set(int value) { this.value = value; } "
            "void increment() { value++; } }",
            "Counter c = new Counter(); c.set(1); c.increment();",
        ),
        ["Counter.set(int)", "Counter.increment()"],
    ),
    _case(
        "field_this-cpp",
        "c++",
        "struct Counter { int value; void set(int value) { this->value = value; } "
        "void increment() { value++; } };\nCounter* c = new Counter(); c->set(1); c->increment();",
        ["Counter.set(int)", "Counter.increment()"],
    ),
    _case(
        "field_this-python",
        "python",
        "class Counter:\n def set(self, value):\n  self.value = value\n"
        " def increment(self):\n  self.value += 1\nc = Counter()\nc.set(1)\nc.increment()\n",
        ["Counter.set(_)", "Counter.increment()"],
    ),
    # Унаследованный метод
    _case(
        "inherited-java",
        "java",
        _java("class A { int f() {return 1;} } class B extends A {}", "B b = new B(); b.f();"),
        ["A.f()"],
    ),
    _case(
        "inherited-cpp",
        "c++",
        "struct A { int f() {return 1;} }; struct B : A {};\nB* b = new B(); int r = b->f();",
        ["A.f()"],
    ),
    _case(
        "inherited-python",
        "python",
        "class A:\n def f(self):\n  return 1\nclass B(A):\n pass\nr = B().f()\n",
        ["A.f()"],
    ),
    # Переопределение: объект потомка в переменной предка
    _case("override-java", "java", _java(_JAVA_OVERRIDE, "A a = new B(); a.f();"), ["B.f()"]),
    _case("override-cpp", "c++", _CPP_VIRTUAL + "A* a = new B(); int r = a->f();", ["B.f()"]),
    _case("override-python", "python", _PYTHON_OVERRIDE + "a = B()\nr = a.f()\n", ["B.f()"]),
    # f(), this.f() и вызов метода предка в методе потомка
    _case(
        "self_and_super_calls-java",
        "java",
        _java(
            "class A { int f() {return 1;} } "
            "class B extends A { int f() {return 2;} void g() { f(); this.f(); super.f(); } }",
            "B b = new B(); b.g();",
        ),
        ["B.g()", "B.f()", "B.f()", "A.f()"],
    ),
    _case(
        "self_and_super_calls-cpp",
        "c++",
        "struct A { virtual int f() {return 1;} };\n"
        "struct B : A { int f() override {return 2;} void g() { f(); this->f(); A::f(); } };\n"
        "B* b = new B(); b->g();",
        ["B.g()", "B.f()", "B.f()", "A.f()"],
    ),
    _case(
        "self_and_super_calls-python",
        "python",
        _PYTHON_OVERRIDE + " def g(self):\n  self.f()\n  super().f()\nb = B()\nb.g()\n",
        ["B.g()", "B.f()", "A.f()"],
    ),
    _case(
        "qualified_receiver_calls-cpp",
        "c++",
        _CPP_VIRTUAL + "B b; B* p = new B(); int x = b.A::f(); int y = p->A::f();",
        ["A.f()", "A.f()"],
    ),
    _case(
        "virtual_base-cpp",
        "c++",
        "struct A { int f() {return 1;} }; struct B : virtual A {};\n"
        "B* b = new B(); int r = b->f();",
        ["A.f()"],
    ),
    _case(
        "interface_implementation-java",
        "java",
        _java(
            "interface I { int f(); } class B implements I { public int f() {return 2;} }",
            "I b = new B(); b.f();",
        ),
        ["B.f()"],
    ),
    *[
        _case(
            f"{case}_via_{receiver}-java",
            "java",
            _java(classes, f"{receiver} b = new B(); b.f();"),
            [expected],
        )
        for case, classes, expected in (
            ("interface_default", _JAVA_DEFAULT + "class B implements I {}", "I.f()"),
            ("subinterface", _JAVA_SUBINTERFACE, "J.f()"),
            ("interface_class", _JAVA_DEFAULT + _JAVA_INHERITED, "A.f()"),
        )
        for receiver in ("B", "I")
    ],
    _case(
        "interface_inherited_implementation-java",
        "java",
        _java("interface I { int f(); } " + _JAVA_INHERITED, "I b = new B(); b.f();"),
        ["A.f()"],
    ),
    _case(
        "interface_other_implementation-java",
        "java",
        _java(
            _JAVA_DEFAULT + _JAVA_INHERITED + " class C implements I {}",
            "I b = new B(); I c = new C(); b.f(); c.f();",
        ),
        ["A.f()", "I.f()"],
    ),
    _case(
        "interface_other_overload-java",
        "java",
        _java(
            "interface I { default int f(int x) {return 1;} default int f(Integer x) {return 2;} } "
            "class A { public int f(int x) {return 3;} } class B extends A implements I {}",
            "B b = new B(); Integer x = 1; b.f(x); b.f(1);",
        ),
        ["I.f(Integer)", "A.f(int)"],
    ),
    _case(
        "qualified_interface_super-java",
        "java",
        _java(
            "interface I { default int f() {return 1;} } "
            "class A implements I { public int f() {return I.super.f();} }",
            "A a = new A(); a.f();",
        ),
        ["A.f()", "I.f()"],
    ),
    _case(
        "interface_conflicting_defaults-java",
        "java",
        _java(
            _JAVA_DEFAULT + "interface J { default int f() {return 2;} } class B implements I, J {}",
            "B b = new B(); b.f();",
        ),
        [],
        "неоднозначный вызов",
    ),
    _case(
        "qualified_multiple_interfaces-java",
        "java",
        _java(
            _JAVA_DEFAULT + "interface J {} class B implements I, J { public int f() {return I.super.f();} }",
            "B b = new B(); b.f();",
        ),
        ["B.f()", "I.f()"],
        "при нескольких интерфейсах",
    ),
    _case(
        "virtual_diamond_references-cpp",
        "c++",
        "struct Device { virtual int power() { return 10; } };\n"
        "struct Printer : virtual Device { int power() override { return 30; } };\n"
        "struct Scanner : virtual Device {}; struct AllInOne : Printer, Scanner {};\n"
        "AllInOne machine; Printer& printer = machine; Scanner& scanner = machine;\n"
        "Device& a = printer; Device& b = scanner; a.power(); b.power();",
        ["Printer.power()", "Printer.power()"],
    ),
    _case(
        "nonvirtual_diamond_references-cpp",
        "c++",
        _CPP_VIRTUAL + "struct C : A {}; struct D : B, C {};\n"
        "D d; B& b = d; C& c = d; A& x = b; A& y = c; x.f(); y.f();",
        ["B.f()", "A.f()"],
        "несколько экземпляров родительского класса A",
    ),
    _case(
        "mixed_diamond-cpp",
        "c++",
        _CPP_VIRTUAL + "struct C : virtual A {}; struct D : B, C {}; D d; C& c = d; A& a = c; a.f();",
        ["A.f()"],
        "несколько экземпляров родительского класса A",
    ),
    _case(
        "resolved_overrides_diamond-cpp",
        "c++",
        _CPP_TWO_OVERRIDES + "struct D : B, C { int f() override {return 4;} }; A* p = new D(); p->f();",
        ["D.f()"],
    ),
    _case(
        "conflicting_overrides_diamond-cpp",
        "c++",
        _CPP_TWO_OVERRIDES + "struct D : B, C {}; A* p = new D(); p->f();",
        [],
        "нет единственного конечного переопределения",
    ),
    _case(
        "qualified_multiple_bases-cpp",
        "c++",
        "struct A { int f() {return 1;} }; struct B {}; "
        "struct D : A, B { int g() {return A::f();} }; D d; d.g();",
        ["D.g()", "A.f()"],
        "при нескольких родительских классах",
    ),
    _case(
        "ambiguous_diamond-cpp",
        "c++",
        "struct A { int f() {return 1;} }; struct B : A {}; struct C : A {}; "
        "struct D : B, C {};\nD* d = new D(); int r = d->f();",
        [],
        "неоднозначный вызов",
    ),
    _case(
        "receiver_dependent_super-python",
        "python",
        "class A:\n def f(self):\n  return 1\n"
        "class B(A):\n def f(self):\n  return super().f()\n"
        "class C(A):\n def f(self):\n  return 3\nclass D(B, C):\n pass\nr = D().f()\n",
        ["B.f()", "C.f()"],
        "выбор метода зависит от класса объекта",
    ),
    _case(
        "multiple_parents-python",
        "python",
        "class A:\n def f(self):\n  return 1\nclass B:\n pass\nclass C(A, B):\n pass\nr = C().f()\n",
        ["A.f()"],
    ),
    _case(
        "mro_diamond-python",
        "python",
        _PYTHON_BRANCHES + "class D(B, C):\n pass\nr = D().f()\ns = C().f()\n",
        ["B.f()", "C.f()"],
    ),
    _case(
        "mro_reversed-python",
        "python",
        _PYTHON_BRANCHES + "class D(C, B):\n pass\nr = D().f()\n",
        ["C.f()"],
    ),
    _case(
        "mro_before_sibling-python",
        "python",
        "class A:\n def f(self):\n  return 1\nclass B(A):\n pass\n"
        "class C:\n def f(self):\n  return 2\nclass D(B, C):\n pass\nr = D().f()\n",
        ["A.f()"],
    ),
    _case(
        "mro_self-python",
        "python",
        "class A:\n def f(self):\n  return 1\n def g(self):\n  return self.f()\n"
        "class B:\n def f(self):\n  return 2\nclass D(B, A):\n pass\nr = D().g()\ns = A().g()\n",
        ["A.g()", "B.f()", "A.g()", "A.f()"],
    ),
    _case(
        "mro_wrong_arity-python",
        "python",
        "class A:\n def f(self, x):\n  return 1\nclass B:\n def f(self):\n  return 2\n"
        "class D(A, B):\n pass\nr = D().f()\n",
        [],
        NO_DEFINITION,
    ),
    _case(
        "mro_conflict-python",
        "python",
        _PYTHON_BRANCHES + "class D(B, C):\n pass\nclass E(C, B):\n pass\nr = D().f()\ns = E().f()\n",
        ["B.f()", "C.f()"],
        "противоположный порядок",
    ),
    _case(
        "mro_inconsistent-python",
        "python",
        _PYTHON_OVERRIDE + "class C(A, B):\n pass\nr = C().f()\n",
        [],
        "невозможно построить MRO",
    ),
    # Метод предка вызывает переопределённый метод
    _case(
        "base_calls_override-java",
        "java",
        _java(
            "class A { int f() {return 1;} int g() { return f(); } } "
            "class B extends A { int f() {return 2;} }",
            "B b = new B(); b.g();",
        ),
        ["A.g()", "B.f()"],
    ),
    _case(
        "base_calls_override-cpp",
        "c++",
        "struct A { virtual int f() {return 1;} int g() { return f(); } };\n"
        "struct B : A { int f() override {return 2;} };\nB* b = new B(); int r = b->g();",
        ["A.g()", "B.f()"],
    ),
    _case(
        "base_calls_override-python",
        "python",
        "class A:\n def f(self):\n  return 1\n def g(self):\n  return self.f()\n"
        "class B(A):\n def f(self):\n  return 2\nb = B()\nr = b.g()\n",
        ["A.g()", "B.f()"],
    ),
    _case(
        "base_calls_override_twice-java",
        "java",
        _java(
            "abstract class A { abstract int f(); int g() { return h(); } "
            "int h() { return this.f(); } } "
            "class B extends A { int f() { return 2; } } "
            "class C extends A { int f() { return 3; } }",
            "A b = new B(); A c = new C(); b.g(); c.g();",
        ),
        ["A.g()", "A.h()", "B.f()", "A.g()", "A.h()", "C.f()"],
    ),
    _case(
        "base_calls_override_qualified-cpp",
        "c++",
        "struct A { virtual int f() {return 1;} int g() { return this->f(); } };\n"
        "struct B : A { int f() override {return 2;} };\nB b; int r = b.A::g();",
        ["A.g()", "B.f()"],
    ),
    _case(
        "base_calls_override_by_value-cpp",
        "c++",
        "struct A { virtual int f() {return 1;} int g() { return f(); } };\n"
        "struct B : A { int f() override {return 2;} };\nB b; A a = b; int r = a.g();",
        ["A.g()", "A.f()"],
    ),
    _case(
        "base_calls_other-java",
        "java",
        _java(
            "class A { int f() {return 1;} int g(A other) { return other.f(); } } "
            "class B extends A { int f() {return 2;} }",
            "B b = new B(); A a = new A(); b.g(a);",
        ),
        ["A.g(A)", "A.f()"],
        OBJECT_CLASS_UNKNOWN,
    ),
    _case(
        "base_calls_override_unknown-java",
        "java",
        _java(
            "class A { int f() {return 1;} int g() { return f(); } } "
            "class B extends A { int f() {return 2;} }",
            "run(new B());",
            "static int run(A a) { return a.g(); }",
        ),
        ["Main.run(A)", "A.g()", "B.f()"],
        UNKNOWN_FRAME_RECEIVER,
    ),
    # Абстрактный метод
    _case(
        "abstract-java",
        "java",
        _java(
            "abstract class A { abstract int f(); } class B extends A { int f() {return 2;} }",
            "A a = new B(); a.f();",
        ),
        ["B.f()"],
    ),
    _case(
        "abstract-cpp",
        "c++",
        "struct A { virtual int f() = 0; }; struct B : A { int f() override {return 2;} };\n"
        "A* a = new B(); int r = a->f();",
        ["B.f()"],
    ),
    _case(
        "abstract_out_of_class-cpp",
        "c++",
        "struct A { virtual int f() = 0; }; struct B : A { int f() override; };\n"
        "int B::f() {return 2;}\nA* a = new B(); int r = a->f();",
        ["B.f()"],
    ),
    _case(
        "abstract-python",
        "python",
        "from abc import ABC, abstractmethod\nclass A(ABC):\n @abstractmethod\n def f(self):\n  pass\n"
        "class B(A):\n def f(self):\n  return 2\na = B()\nr = a.f()\n",
        ["B.f()"],
    ),
    # Статический метод выбирается по объявленному типу
    _case(
        "static-java",
        "java",
        _java(
            "class A { static int f() {return 1;} } class B extends A { static int f() {return 2;} }",
            "A a = new B(); a.f(); B.f();",
        ),
        ["A.f()", "B.f()"],
    ),
    _case(
        "static-cpp",
        "c++",
        "struct A { static int f() {return 1;} }; struct B : A { static int f() {return 2;} };\n"
        "A* a = new B(); int r = a->f(); int s = B::f();",
        ["A.f()", "B.f()"],
    ),
    _case(
        "static-python",
        "python",
        "class A:\n @staticmethod\n def f():\n  return 1\n"
        "class B(A):\n @staticmethod\n def f():\n  return 2\nr = A.f()\ns = B.f()\n",
        ["A.f()", "B.f()"],
    ),
    # Виртуальный и невиртуальный метод через указатель на предка
    _case(
        "virtual_and_non_virtual-cpp",
        "c++",
        "struct A { virtual int f() {return 1;} int g() {return 1;} };\n"
        "struct B : A { int f() override {return 2;} int g() {return 2;} };\n"
        "B* b = new B(); A* a = b; int r1 = a->f(); int r2 = a->g(); int r3 = b->f(); int r4 = b->g();",
        ["B.f()", "A.g()", "B.f()", "B.g()"],
    ),
    # Перегрузки: точное совпадение типа
    _case(
        "exact_match-java",
        "java",
        _java("", "f(1);", "static int f(int x) {return 1;} static int f(long x) {return 2;}"),
        ["Main.f(int)"],
    ),
    _case(
        "exact_match-cpp",
        "c++",
        "int f(int x) {return 1;} int f(long x) {return 2;}\nint r = f(1);",
        ["f(int)"],
    ),
    # Расширение примитива: f(long), f(double) с int
    _case(
        "widening-java",
        "java",
        _java("", "f(1);", "static int f(long x) {return 1;} static int f(double x) {return 2;}"),
        ["Main.f(long)"],
        AMBIGUOUS,
    ),
    # Ближайший предок: f(A), f(B) с объектом C
    _case(
        "nearest_ancestor-java",
        "java",
        _java(
            "class A {} class B extends A {} class C extends B {}",
            "f(new C());",
            "static int f(A x) {return 1;} static int f(B x) {return 2;}",
        ),
        ["Main.f(B)"],
    ),
    _case(
        "this_argument-cpp",
        "c++",
        "struct A {}; int f(A* value) { return 1; }\n"
        "class B : private A { public: int run() { return f(this); } };\n"
        "B object; object.run();",
        ["B.run()", "f(A*)"],
    ),
    _case(
        "const_this_argument-cpp",
        "c++",
        "struct B { int f(B* p) const {return 1;} int f(const B* p) const {return 2;} "
        "int run() const {return f(this);} int other() {return f(this);} }; B b; b.run(); b.other();",
        ["B.run()", "B.f(const B*)", "B.other()", "B.f(B*)"],
    ),
    _case(
        "const_method_overloads-cpp",
        "c++",
        "struct B { int get() {return 1;} int get() const {return 2;} }; B b; b.get();",
        ["B.get()"],
        "методы различаются только константностью",
    ),
    _case(
        "const_method_overloads_reference-cpp",
        "c++",
        "struct B { int get() const {return 1;} int get() {return 2;} }; B b; const B& c = b; c.get();",
        ["B.get()"],
        "методы различаются только константностью",
    ),
    _case(
        "hidden_const_method_overloads-cpp",
        "c++",
        "struct A { int get() {return 1;} int get() const {return 2;} }; "
        "struct B : A { int get() {return 3;} }; B b; b.get();",
        ["B.get()"],
    ),
    _case(
        "nearest_ancestor-cpp",
        "c++",
        "struct A {}; struct B : A {}; struct C : B {};\nint f(A* x) {return 1;} int f(B* x) {return 2;}\n"
        "C* c = new C(); int r = f(c);",
        ["f(B*)"],
    ),
    # При нескольких аргументах преимущество должно сохраняться во всех позициях.
    _case(
        "nearest_ancestor_two_arguments-java",
        "java",
        _java(
            "class A {} class B extends A {} class C extends B {}",
            "f(new C(), new C());",
            "static int f(A x, A y) {return 1;} static int f(B x, A y) {return 2;}",
        ),
        ["Main.f(B, A)"],
    ),
    _case(
        "incomparable_ancestors-java",
        "java",
        _java(
            "class A {} class B extends A {} class C extends B {}",
            "f(new C(), new C());",
            "static int f(B x, A y) {return 1;} static int f(A x, B y) {return 2;}",
        ),
        [],
        "неоднозначный вызов",
    ),
    # Упаковка
    _case(
        "boxing_single-java",
        "java",
        _java("", "boxed(1);", "static int boxed(Integer x) {return 1;}"),
        ["Main.boxed(Integer)"],
    ),
    _case(
        "boxing_priority-java",
        "java",
        _java("", "f(1);", "static int f(long x) {return 1;} static int f(Integer x) {return 2;}"),
        ["Main.f(long)"],
        AMBIGUOUS,
    ),
    _case(
        "unboxing_single-java",
        "java",
        _java("", "Integer v = 1; f(v);", "static int f(int x) {return 1;}"),
        ["Main.f(int)"],
    ),
    _case(
        "unboxing_widening-java",
        "java",
        _java("", "Integer v = 1; f(v);", "static int f(long x) {return 1;}"),
        ["Main.f(long)"],
    ),
    _case(
        "unboxing_priority-java",
        "java",
        _java(
            "",
            "Integer v = 1; f(v);",
            "static int f(Object x) {return 1;} static int f(int x) {return 2;}",
        ),
        ["Main.f(Object)"],
        AMBIGUOUS,
    ),
    # Перегрузки примитива и его обёртки
    _case(
        "primitive_and_wrapper_with_primitive-java",
        "java",
        _java("", "f(1);", "static int f(int x) {return 1;} static int f(Integer x) {return 2;}"),
        ["Main.f(int)"],
    ),
    _case(
        "primitive_and_wrapper_with_wrapper-java",
        "java",
        _java(
            "",
            "Integer v = 1; f(v);",
            "static int f(int x) {return 1;} static int f(Integer x) {return 2;}",
        ),
        ["Main.f(Integer)"],
    ),
    _case(
        "primitive_and_wrapper_with_short-java",
        "java",
        _java(
            "",
            "short s = 1; f(s);",
            "static int f(int x) {return 1;} static int f(Integer x) {return 2;}",
        ),
        ["Main.f(int)"],
    ),
    # Перегрузка и переопределение в одном вызове
    _case(
        "overload_and_override-java",
        "java",
        _java(
            "class A { int f(Object x) {return 1;} int f(String x) {return 2;} } "
            "class B extends A { int f(Object x) {return 3;} }",
            'A a = new B(); Object x = "text"; a.f(x);',
        ),
        ["B.f(Object)"],
    ),
    _case(
        "overload_and_override-cpp",
        "c++",
        "struct A { virtual int f(double x) {return 1;} int f(int x) {return 2;} };\n"
        "struct B : A { int f(double x) override {return 3;} };\nA* a = new B(); int r = a->f(1.5);",
        ["B.f(double)"],
    ),
    # Перегрузки предка через потомка видны в Java
    _case(
        "ancestor_overload-java",
        "java",
        _java(
            "class A { int f(int x) {return 1;} } class B extends A { int f(long x) {return 2;} }",
            "B b = new B(); b.f(1);",
        ),
        ["A.f(int)"],
    ),
    # Сокрытие имён: метод потомка скрывает перегрузки предка
    _case(
        "name_hiding-cpp",
        "c++",
        "struct A { int f(double x) {return 1;} }; struct B : A { int f(int x) {return 2;} };\n"
        "B* b = new B(); int r = b->f(1.5);",
        ["B.f(int)"],
    ),
    _case(
        "name_hiding_base_receiver-cpp",
        "c++",
        "struct A { int f(double x) {return 1;} }; struct B : A { int f(int x) {return 2;} };\n"
        "A* a = new B(); int r = a->f(1.5);",
        ["A.f(double)"],
    ),
    _case(
        "name_hiding_qualified-cpp",
        "c++",
        "struct A { int f(double x) {return 1;} }; struct B : A { int f(int x) {return 2;} };\n"
        "B b; int r = b.A::f(1.5);",
        ["A.f(double)"],
    ),
    # Функция без получателя в методе
    _case(
        "module_function_and_method-python",
        "python",
        "def f():\n return 0\nclass A:\n def f(self):\n  return 1\n def g(self):\n  return f()\n"
        "r = A().g()\n",
        ["A.g()", "f()"],
    ),
    _case(
        "free_function_in_method-cpp",
        "c++",
        "int f() {return 0;}\nstruct A { int g() { return f(); } };\nA* a = new A(); int r = a->g();",
        ["A.g()", "f()"],
    ),
    _case(
        "free_function_in_method-python",
        "python",
        "def f():\n return 0\nclass A:\n def g(self):\n  return f()\nr = A().g()\n",
        ["A.g()", "f()"],
    ),
    _case(
        "class_with_virtual_bodies-cpp",
        "c++",
        "class A { public: virtual int f() {return 1;} };\n"
        "class B : public A { public: int f() override {return 2;} };\nA* a = new B(); int r = a->f();",
        ["B.f()"],
    ),
    # В Python поиск по имени не зависит от числа параметров.
    _case(
        "override_other_arg_count-python",
        "python",
        _PYTHON_HIDING + "b = B()\nr = b.f(1)\n",
        ["B.f(_, _)"],
    ),
    _case(
        "name_hiding_wrong_arity-python",
        "python",
        "class A:\n def f(self, x):\n  return 1\nclass B(A):\n def f(self, x, y):\n  return 2\n"
        "a: A = B()\na.f(1, 2)\nr = a.f(1)\n",
        ["B.f(_, _)"],
        NO_DEFINITION,
    ),
    _case(
        "override_other_arg_count_base_receiver-python",
        "python",
        _PYTHON_HIDING + "a: A = B()\nr = a.f(1)\n",
        ["B.f(_, _)"],
    ),
    _case(
        "name_hiding_two_arguments-python",
        "python",
        _PYTHON_HIDING + "a: A = B()\nr = a.f(1, 2)\n",
        ["B.f(_, _)"],
    ),
    _case(
        "name_hiding_inherited-python",
        "python",
        _PYTHON_HIDING + "class C(B):\n pass\na: A = C()\nr = a.f(1)\n",
        ["B.f(_, _)"],
    ),
    _case(
        "method_only_on_runtime_class-python",
        "python",
        "class A:\n pass\nclass B(A):\n def f(self):\n  return 2\na: A = B()\nr = a.f()\n",
        ["B.f()"],
    ),
    _case(
        "method_only_on_unknown_subclass-python",
        "python",
        "class A:\n pass\nclass B(A):\n def f(self):\n  return 2\n"
        "def run(a: A):\n return a.f()\nr = run(B())\n",
        ["run(_)", "B.f()"],
        OBJECT_CLASS_UNKNOWN,
    ),
    _case(
        "name_hiding_unknown_parameter-python",
        "python",
        _PYTHON_HIDING + "def run(a: A):\n return a.f(1)\nr = run(B())\n",
        ["run(_)", "B.f(_, _)"],
        OBJECT_CLASS_UNKNOWN,
    ),
    _case(
        "name_hiding_reassigned-python",
        "python",
        _PYTHON_HIDING + "a: A = A()\na = B()\nr = a.f(1)\n",
        ["B.f(_, _)"],
        OBJECT_CLASS_UNKNOWN,
    ),
    _case(
        "override_other_annotations-python",
        "python",
        "class A:\n def f(self, x: int):\n  return 1\nclass B(A):\n def f(self, x: float):\n  return 2\n"
        "r = B().f(1)\n",
        ["B.f(_)"],
    ),
    # Python не проверяет аннотации при вызове
    _case(
        "annotation_mismatch-python",
        "python",
        "def f(x: int):\n return x\nr = f(1.5)\n",
        ["f(_)"],
    ),
    # C++: ссылки и передача потомка в параметр-предок
    _case(
        "reference-cpp",
        "c++",
        "void inc(int& x) { x++; }\nint v = 1; inc(v);",
        ["inc(int)"],
    ),
    _case(
        "const_reference-cpp",
        "c++",
        "int get(const int& x) { return x; }\nint v = 1; int r = get(v);",
        ["get(int)"],
    ),
    _case(
        "const_reference_literal-cpp",
        "c++",
        "int f(const int& x) {return 1;} int f(double x) {return 2;}\nint r = f(1);",
        ["f(int)"],
    ),
    *[
        _case(
            f"mutable_reference_{case}-cpp",
            "c++",
            "int f(int& x) {return 1;} int f(double x) {return 2;}\n" + code,
            [expected],
        )
        for case, code, expected in (
            ("variable", "int v = 1; int r = f(v);", "f(int)"),
            ("const", "const int v = 1; int r = f(v);", "f(double)"),
            ("literal", "int r = f(1);", "f(double)"),
            ("conversion", "short v = 1; int r = f(v);", "f(double)"),
        )
    ],
    _case(
        "derived_to_base_reference-cpp",
        "c++",
        "struct A {}; struct B : A {}; int g(A& a) {return 1;}\nB b; int r = g(b);",
        ["g(A)"],
    ),
    _case(
        "forward_reference-cpp",
        "c++",
        "void inc(int& x) {x++;} void run(int& y) {inc(y);}\nint v = 1; run(v);",
        ["run(int)", "inc(int)"],
    ),
    _case(
        "nearest_reference_ancestor-cpp",
        "c++",
        "struct A {}; struct B : A {}; struct C : B {};\n"
        "int f(A& a) {return 1;} int f(B& b) {return 2;}\nC c; int r = f(c);",
        ["f(B)"],
    ),
    _case(
        "reference_only_overloads-cpp",
        "c++",
        "int f(int& x) {return 1;} int f(const int& x) {return 2;}\nint r = f(1);",
        ["f(int)"],
        "различаются только ссылкой или const",
    ),
    _case(
        "unknown_reference_category-cpp",
        "c++",
        "int& get(int& x) {return x;} void f(int& x) {}\nint v = 1; f(get(v));",
        ["get(int)", "f(int)"],
        "неизвестна категория аргумента",
    ),
    _case(
        "derived_to_base_pointer-cpp",
        "c++",
        "struct A {}; struct B : A {};\nint g(A* a) { return 1; }\nB* b = new B(); int r = g(b);",
        ["g(A*)"],
    ),
    _case(
        "derived_to_base_value-cpp",
        "c++",
        "struct A { int f() {return 1;} }; struct B : A {};\nint h(A a) { return a.f(); }\n"
        "B b; int r = h(b);",
        ["h(A)", "A.f()"],
    ),
    _case(
        "virtual_call_through_base_pointer_parameter-cpp",
        "c++",
        _CPP_VIRTUAL + "int g(A* a) { return a->f(); }\nB* b = new B(); int r = g(b);",
        ["g(A)", "B.f()"],
        OBJECT_CLASS_UNKNOWN,
    ),
    _case(
        "virtual_call_through_base_reference_parameter-cpp",
        "c++",
        _CPP_VIRTUAL + "int h(A& a) { return a.f(); }\nB b; int r = h(b);",
        ["h(A)", "B.f()"],
        OBJECT_CLASS_UNKNOWN,
    ),
    # C++: ранги преобразований
    _case(
        "rank_promotion-cpp",
        "c++",
        "int f(short x) {return 1;} int f(int x) {return 2;}\nchar c = 'a'; int r = f(c);",
        ["f(int)"],
        AMBIGUOUS,
    ),
    _case(
        "rank_conversion-cpp",
        "c++",
        "int f(int x) {return 1;} int f(double x) {return 2;}\nchar c = 'a'; int r = f(c);",
        ["f(int)"],
        AMBIGUOUS,
    ),
    # Java: этапы выбора перегрузки и varargs
    _case(
        "phases-java",
        "java",
        _java(
            "",
            "f(1, 1);",
            "static int f(int x, Object y) {return 1;} static int f(long x, long y) {return 2;}",
        ),
        ["Main.f(long, long)"],
        AMBIGUOUS,
    ),
    _case(
        "varargs-java",
        "java",
        _java("", "f(1, 2);", "static int f(int... xs) {return 1;}"),
        ["Main.f(int...)"],
        VARARGS,
    ),
    _case("varargs-cpp", "c++", "int f(int x, ...) {return x;} int r = f(1, 2);", [], VARARGS),
    _case("varargs-python", "python", "def f(*xs):\n return 1\nf(1)\n", [], VARARGS),
    _case("kwargs-python", "python", "def f(**xs):\n return 1\nf()\n", [], VARARGS),
]


def _trainer_outcome(
    tmp_path: Path, language: SupportedProgrammingLanguage, code: str
) -> Outcome:
    """Определения, в которые входит findCorrect, или причина, по которой фрагмент отклонён."""
    manager = prepare_code(code, language, mode="full")
    pipeline = LearningProblemGeneratorPipeline.from_code(manager).run_until("check_fragment")
    if pipeline.is_terminated:
        assert pipeline.termination_reason is not None
        return pipeline.termination_reason
    registry = pipeline.registry
    definitions = {
        s.procedure_body.ast_id: s
        for s in registry.call_signatures.values()
        if s.procedure_body is not None and s.name != "main"
    }
    registry.variables["P"] = registry.trace_acts[-1]
    try:
        output = solve_graph_full_reasoning(tmp_path, registry, model_dir="domain")
    except RuntimeError as error:
        return str(error)
    assert output.result.result is True and not output.result.exceptions
    mismatches = definition_choice_rejections(registry)
    if mismatches:
        return "; ".join(mismatches)
    return [
        signature_label(definitions[act.action.parent.ast_id])
        for act in registry.trace_acts
        if act.action.rule.role == "BEGIN" and act.action.parent.ast_id in definitions
    ]


@pytest.mark.parametrize(("language", "code", "executes", "outcome"), SITUATIONS)
def test_trainer_enters_definitions_like_program(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    language: SupportedProgrammingLanguage,
    code: str,
    executes: list[str],
    outcome: Outcome | None,
) -> None:
    if outcome in (AMBIGUOUS, NO_DEFINITION, VARARGS, UNKNOWN_FRAME_RECEIVER):
        with caplog.at_level(logging.INFO, logger="src.pipeline"):
            problems = code_snippet_to_problems(
                code, language=language, mode="full", config=ProblemGenerationConfig(temp_root=tmp_path)
            )
        assert problems == []
        assert isinstance(outcome, str) and outcome in caplog.text
        if outcome != VARARGS:
            assert "вызов " in caplog.text and "AmbiguousOrMissingProcedure" not in caplog.text
        return

    actual = _trainer_outcome(tmp_path, language, code)
    if isinstance(outcome, str):
        assert isinstance(actual, str) and outcome in actual, actual
    else:
        assert actual == (executes if outcome is None else outcome)
