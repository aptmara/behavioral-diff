import json
import shutil
import subprocess
import sys
import time
from bisect import bisect_left
from pathlib import Path

import pytest

from behavioral_diff.adapters.cpp_clang import context, docs, extract, outside as outside_module, project
from behavioral_diff.adapters.cpp_clang.function import sha
from behavioral_diff.adapters.cpp_clang.source import Source
from behavioral_diff.adapters.process_analyzer import ProcessAnalyzer

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "cpp"


def make_root(root, edit=None, sources=("player.cpp",)):
    shutil.copytree(FIXTURES, root / "src")
    if edit:
        for path in sorted((root / "src").iterdir()):
            path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
    entries = [{"directory": str(root), "file": str(root / "src" / name),
                "arguments": ["clang-cl", "/std:c++20", "/EHsc", "/c", str(root / "src" / name)]}
               for name in sources]
    database = root / "compile_commands.json"
    database.write_text(json.dumps(entries), encoding="utf-8")
    settings = root / "settings.json"
    settings.write_text(json.dumps({"compile_commands": str(database)}), encoding="utf-8")
    return settings


def facts(root, edit=None):
    proj = project.Project.load(str(root), str(make_root(root, edit)))
    result = extract.run(proj, {"units": ["U1"], "files": ["src/player.cpp", "src/player.h"]}, 1)
    assert result["units"][0]["status"] == "ok", result["units"][0]["diagnostics"]
    return result


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return facts(tmp_path_factory.mktemp("base"))


def function(result, name):
    return next(f for f in result["functions"] if f["name"] == name)


def node(f, text):
    return next(n for n in f["nodes"] if n["text"] == text)


def children(f, parent):
    return [(n["slot"], n["kind"], n["text"]) for n in f["nodes"] if n["parent"] == parent["id"]]


def shapes(result):
    return {f["key"]: [(n["kind"], n["slot"], n["shape"]) for n in f["nodes"]] for f in result["functions"]}


def outside(result):
    return {f["path"]: f["outside_shape"] for f in result["files"]}


def reformat(text):
    lines = []
    for line in text.split("\n"):
        if line.startswith("#"):
            lines.append(line)
            continue
        # The spacing inside MY_ASSERT arguments changes as well.
        line = line.replace("MY_ASSERT(stamina >= 0)", "MY_ASSERT( stamina>=0 )")
        line = line.replace(" + ", "  /* c */  +\n      ").replace("if (", "if  (  ")
        lines += ["// moved", "", "  " + line]
    return "// header comment\n\n\n" + "\n".join(lines)


def test_formatting_and_line_moves_change_nothing(base, tmp_path):
    moved = facts(tmp_path / "another_root", reformat)
    assert shapes(moved) == shapes(base)
    assert outside(moved) == outside(base)
    assert [f["signature_shape"] for f in moved["functions"]] == [f["signature_shape"] for f in base["functions"]]
    assert function(moved, "CanJump")["range"] != function(base, "CanJump")["range"]


def test_operator_and_literal_changes_are_visible(base, tmp_path):
    changed = facts(tmp_path, lambda t: t.replace("stamina >= 10", "stamina > 10").replace("+ 100;", "+ 101;")
                    .replace("total += step", "total -= step").replace("++total", "total++"))
    before, after = shapes(base), shapes(changed)
    assert before.keys() == after.keys()
    differing = {(k, i) for k in before for i, (a, b) in enumerate(zip(before[k], after[k])) if a != b}
    texts = set()
    for f in changed["functions"]:
        texts |= {f["nodes"][i]["text"] for k, i in differing if k == f["key"]}
    assert texts == {"return stamina > 10 && 100 > stamina", "return Twice(v) + 101", "total -= step", "total++"}
    assert outside(changed) == outside(base)


def test_outside_shape_sees_declarations(base, tmp_path):
    changed = facts(tmp_path, lambda t: t.replace("int m_values[4];", "int m_values[8];"))
    assert outside(changed)["src/player.h"] != outside(base)["src/player.h"]
    assert outside(changed)["src/player.cpp"] == outside(base)["src/player.cpp"]


def test_keys_and_display(base):
    assert function(base, "CanJump")["display"] == "game::Player::CanJump(int, bool) const"
    assert function(base, "Twice")["display"] == "Twice(int)"
    assert function(base, "Twice")["key"].endswith("|src/player.cpp")
    assert function(base, "Plain")["key"].endswith("|src/player.cpp")
    assert function(base, "Inline")["range"]["path"] == "src/player.h"
    assert {f["name"] for f in base["functions"]} == {
        "Twice", "Plain", "Player", "CanJump", "Update", "Kind", "Touch", "Inline", "Check"}


def test_location_macros_are_replaced_but_literals_are_not(tmp_path, base):
    moved = facts(tmp_path, lambda t: t.replace("  constexpr int kLimit", "\n\n  constexpr int kLimit"))
    assert shapes(moved) == shapes(base)


def test_comparisons(base):
    f = function(base, "CanJump")
    assert children(f, {"id": None})[0] == ("body", "call", "MY_ASSERT(stamina >= 0)")
    condition = node(f, "!grounded")
    assert condition["booleans"] == ["grounded"]
    assert children(f, condition) == [("then", "exit", "return false")]
    g = function(base, "Update")
    elif_node = node(g, "flags < 3 || this->m_stamina == -1")
    assert elif_node["branches"] == 2
    assert elif_node["comparisons"] == [
        {"operand": "flags", "op": "<", "constant": "3", "min": "0", "max": "4294967295", "certain": True},
        {"operand": "this->m_stamina", "op": "==", "constant": "-1", "min": "-2147483648",
         "max": "2147483647", "certain": True}]
    plain = node(function(base, "Plain"), "v > kLimit")
    assert plain["comparisons"][0]["constant"] == "5"


def test_statement_tree(base):
    f = function(base, "Update")
    first = node(f, "refs.startAtMenu")
    assert first["booleans"] == ["refs.startAtMenu"]
    assert children(f, first) == [("then", "assign", "total = 1"),
                                  ("else", "condition", "flags < 3 || this->m_stamina == -1")]
    assert node(f, "int step = 1")["kind"] == "declare"
    lam = node(f, "auto add = [&](int q) {…}")
    assert children(f, lam) == [("lambda", "condition", "q != 7")]
    assert node(f, "int i = 0; i < 4; ++i")["comparisons"][0]["op"] == "<"
    assert node(f, "total > 1000")["kind"] == "loop"
    assert node(f, "step < 0")["kind"] == "loop"
    assert node(f, "return total")["kind"] == "exit"


def test_switch_try_and_if_init(base):
    f = function(base, "Kind")
    switch = node(f, "code")
    cases = [n for n in f["nodes"] if n["parent"] == switch["id"]]
    assert [(n["slot"], n["text"]) for n in cases] == [
        ("case", "case 1"), ("case", "case 2"), ("case", "case 3"), ("case", "default")]
    assert children(f, cases[0]) == []
    assert children(f, cases[1]) == [("body", "assign", "m_entry = code"), ("body", "exit", "break")]
    assert children(f, cases[2]) == [("body", "exit", "return 3")]
    attempt = node(f, "try")
    assert [c[:2] for c in children(f, attempt)] == [("body", "call"), ("catch", "other")]
    touch = function(base, "Touch")
    condition = node(touch, "int left = other.count; left > 2")
    assert condition["comparisons"][0]["operand"] == "left"
    assert children(touch, condition) == [("then", "assign", "m_counter = other")]


def test_constructor_initializers(base):
    f = function(base, "Player")
    assert [(n["kind"], n["text"]) for n in f["nodes"]] == [
        ("assign", "m_entry(entry)"), ("assign", "m_stamina{extra + 1}"), ("assign", "m_external = nullptr")]
    assert [(a["name"], a["mode"]) for a in f["accesses"]] == [
        ("Player::m_entry", "write"), ("Player::m_stamina", "write"), ("Player::m_external", "write")]


def test_accesses_and_unresolved(base):
    f = function(base, "Update")
    found = {(a["name"], a["mode"]) for a in f["accesses"]}
    assert found == {("Refs::startAtMenu", "read"), ("Player::m_stamina", "read"),
                     ("Player::m_stamina", "readwrite"), ("Player::m_values", "write"),
                     ("Player::m_external", "read"), ("Player::m_counter", "read")}
    assert sorted((u["text"], u["reason"]) for u in f["unresolved"]) == [
        ("&m_stamina", "address_taken"), ("Bump(m_entry)", "nonconst_ref"),
        ("Fill(m_values)", "address_taken"), ("m_counter.Add(step)", "nonconst_call")]
    touch = {(a["name"], a["mode"]) for a in function(base, "Touch")["accesses"]}
    assert ("Player::m_counter", "write") in touch and ("Counter::count", "read") in touch


def test_errors_fail_the_unit(tmp_path):
    proj = project.Project.load(str(tmp_path), str(make_root(tmp_path, lambda t: t.replace("++total;", "nope;"))))
    result = extract.run(proj, {"units": ["U1"], "files": ["src/player.cpp"]}, 1)
    unit = result["units"][0]
    assert unit["status"] == "failed"
    assert unit["diagnostics"][0]["path"] == "src/player.cpp" and unit["diagnostics"][0]["line"] > 0
    assert result["functions"] == [] and result["files"] == []


def test_cli_plan_and_parallel_extract_are_deterministic(tmp_path):
    settings = make_root(tmp_path, sources=("player.cpp", "player.cpp"))
    (tmp_path / "src" / "player.cpp").write_text(
        '#include "missing.h"\n' + (tmp_path / "src" / "player.cpp").read_text(encoding="utf-8"), encoding="utf-8")

    def cli(*args):
        subprocess.run([sys.executable, "-m", "behavioral_diff.adapters.cpp_clang", args[0], "--root",
                        str(tmp_path), "--settings", str(settings), *args[1:]], cwd=REPO, check=True)

    cli("plan", "--out", str(tmp_path / "plan.json"))
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert [u["key"] for u in plan["units"]] == ["src/player.cpp#1", "src/player.cpp#2"]
    assert sorted(plan["units"][0]["inputs"]) == ["src/player.cpp", "src/player.h"]
    assert plan["units"][0]["unresolved_inputs"] == ["missing.h"]
    assert len(plan["configs"]) == 1

    (tmp_path / "src" / "missing.h").write_text("", encoding="utf-8")
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"units": ["U1", "U2"], "files": []}), encoding="utf-8")
    outputs = []
    for jobs in ("1", "2"):
        cli("extract", "--request", str(request), "--out", str(tmp_path / f"{jobs}.json"), "--jobs", jobs)
        outputs.append((tmp_path / f"{jobs}.json").read_bytes())
    assert outputs[0] == outputs[1]
    result = json.loads(outputs[0])
    assert [u["status"] for u in result["units"]] == ["ok", "ok"]
    assert {f["path"] for f in result["files"]} == {"src/player.cpp"}


def test_literals_inside_macro_arguments_are_kept(base, tmp_path):
    changed = facts(tmp_path, lambda t: t.replace("MY_ASSERT(code != 9)", "MY_ASSERT(code != 8)"))
    assert node(function(changed, "Kind"), "MY_ASSERT(code != 8)")["shape"] != \
        node(function(base, "Kind"), "MY_ASSERT(code != 9)")["shape"]


def test_values_of_exit_assign_and_declare_have_candidates(base):
    f = function(base, "Check")

    def candidates(text):
        n = node(f, text)
        return [(c["operand"], c["op"], c["constant"]) for c in n["comparisons"]], n["booleans"]

    assert candidates("return grounded && stamina >= 20") == ([("stamina", ">=", "20")], ["grounded"])
    assert candidates("bool ok = hp > 0") == ([("hp", ">", "0")], [])
    assert candidates("bool braced{!(hp < 100) && ready}") == ([("hp", "<", "100")], ["ready"])
    assert candidates("ok = grounded && stamina >= 20") == ([("stamina", ">=", "20")], ["grounded"])
    assert candidates("out.count |= stamina == 3") == ([("stamina", "==", "3")], [])
    assert candidates("return ready") == ([], [])
    assert candidates("bool copy = ready") == ([], [])


def test_precompiled_header_does_not_change_the_facts(tmp_path):
    settings = make_root(tmp_path, sources=("player.cpp", "player.cpp"))
    database = tmp_path / "compile_commands.json"
    entries = json.loads(database.read_text(encoding="utf-8"))
    (tmp_path / "src" / "forced.h").write_text(
        "#pragma once\n#define FORCED 1\ninline int forced(int v) { return v > 2; }\n", encoding="utf-8")
    for entry in entries:
        entry["arguments"].insert(1, "/FI" + str(tmp_path / "src" / "forced.h"))
    database.write_text(json.dumps(entries), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(settings))
    files = ["src/player.cpp", "src/player.h", "src/forced.h"]

    specs = extract.precompile_specs(
        proj, proj.units, [{"root": proj.paths.root, "directory": u.directory, "args": proj.parse_args(u)}
                           for u in proj.units], str(tmp_path))
    assert extract.precompile(specs[0])["included"] == ["src/forced.h"]

    together = extract.run(proj, {"units": ["U1", "U2"], "files": files}, 1)
    alone = extract.run(proj, {"units": ["U1"], "files": files}, 1)
    assert together["units"][0]["status"] == "ok"
    assert [f for f in together["functions"] if f["unit"] == "U1"] == alone["functions"]
    assert [f for f in together["files"] if f["unit"] == "U1"] == alone["files"]
    assert "forced" in {f["name"] for f in alone["functions"]}


def test_lambda_template_argument_ignores_offset(tmp_path):
    """テンプレート引数に入ったラムダの位置（file.cpp@123）を、変更として数えない。"""
    code = ("namespace n { template <class T, class F> T *make(F f) { return new T(f); }\n"
            "struct S { template <class F> S(F) {} };\n"
            "struct Q { void run(int &); };\n"
            "void Q::run(int &x) { auto p = make<S>([&x]() { return x; }); delete p; } }\n")
    results = []
    for name, pad in (("a", ""), ("b", "// 位置をずらす\n\n\n")):
        root = tmp_path / name
        settings = make_root(root)
        (root / "src" / "player.cpp").write_text(pad + code, encoding="utf-8", newline="\n")
        proj = project.Project.load(str(root), str(settings))
        results.append(extract.run(proj, {"units": ["U1"], "files": []}, 1))
        assert results[-1]["units"][0]["status"] == "ok"
    assert shapes(results[0]) == shapes(results[1])


def test_usr_offsets_are_removed_everywhere():
    from behavioral_diff.adapters.cpp_clang.clangx import USR_OFFSET
    usr = "c:@N@std@F@make_unique<#$@S@A#p1$R.cpp@9465@N@g@F@f#@Sa#VI0>#"
    assert USR_OFFSET.sub(r"\1", usr) == "c:@N@std@F@make_unique<#$@S@A#p1$R.cpp@N@g@F@f#@Sa#VI0>#"
    assert USR_OFFSET.sub(r"\1", "c:a.cpp@41@F@g") == "c:a.cpp@F@g"


# ---- small self-made sources ---------------------------------------------

def analyze(root, code, name="player.cpp", args=(), files=None, sources=None):
    """Facts of `code` (a file of its own, without the standard library)."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    written = {name: code, **(files or {})}
    for path, text in written.items():
        (root / "src" / path).write_text(text, encoding="utf-8", newline="\n")
    entries = [{"directory": str(root), "file": str(root / "src" / source),
                "arguments": ["clang-cl", "/std:c++20", "/EHsc", *args, "/c", str(root / "src" / source)]}
               for source in (sources or [name])]
    (root / "compile_commands.json").write_text(json.dumps(entries), encoding="utf-8")
    (root / "settings.json").write_text(
        json.dumps({"compile_commands": str(root / "compile_commands.json")}), encoding="utf-8")
    proj = project.Project.load(str(root), str(root / "settings.json"))
    result = extract.run(proj, {"units": [u.id for u in proj.units], "files": [f"src/{p}" for p in written]}, 1)
    assert all(u["status"] == "ok" for u in result["units"]), result["units"]
    return result


def shape_of(result):
    """What the core compares to decide that a function changed."""
    return sorted((f["name"], f["signature_shape"], [(n["kind"], n["slot"], n["shape"]) for n in f["nodes"]])
                  for f in result["functions"])


def pair(tmp_path, template, before, after, **options):
    return [analyze(tmp_path / side, template.replace("@@", text), **options)
            for side, text in (("before", before), ("after", after))]


TRAITS = "template<class A, class B> constexpr bool same = false;\n"
CONCEPT = "template<class T, class U> concept C = true;\n"

CHANGES = {
    # signature
    "default argument": ("struct S { int f(int a = @@) { return a; } };", "1", "2"),
    "default argument of a declaration": (
        "struct S { int f(int a = @@); };\nint S::f(int a) { return a; }", "1", "2"),
    "virtual": ("struct S { @@ int f(int a) { return a; } };", "", "virtual"),
    "static": ("struct S { @@ int f(int a) { return a; } };", "", "static"),
    "constexpr": ("@@ int f(int a) { return a; }", "", "constexpr"),
    "inline": ("@@ int f() { return 1; }", "inline", ""),
    "explicit": ("struct S { int m; @@ S(int a) : m(a) {} };", "", "explicit"),
    "noexcept": ("struct S { int f(int a) @@ { return a; } };", "", "noexcept"),
    "override": ("struct B { virtual int f() { return 1; } };\nstruct S : B { int f() @@ { return 2; } };",
                 "override", "final"),
    "const return": ("struct S { int a; @@ int &f() { return a; } };", "", "const"),
    "const parameter": ("int f(@@ int a) { return a; }", "", "const"),
    "template default": ("template<class T = @@> int f() { return sizeof(T); }", "int", "char"),
    "requires": ("template<class T> requires (sizeof(T) > @@) int f(T) { return 1; }", "1", "4"),
    "attribute": ("[[@@]] int f() { return 1; }", "nodiscard", "deprecated"),
    # expressions
    "fold operator": ("template<class... A> bool f(A... a) { return (a @@ ...); }", "&&", "||"),
    "fold direction": ("template<class... A> auto f(A... a) { return @@; }", "(a - ...)", "(... - a)"),
    "variable template argument": (
        TRAITS + "template<class T> int f(T) { if constexpr (same<T, @@>) return 1; return 0; }", "int", "char"),
    "concept argument": (
        CONCEPT + "template<class T> int f(T) { if constexpr (C<T, @@>) return 1; return 0; }", "int", "char"),
    "trait builtin": ("template<class T> int f() { return __is_same(T, @@); }", "int", "char"),
    "structured binding": ("struct D { int a; int b; };\nint f(D d) { auto [@@] = d; return x; }", "x, y", "y, x"),
    "range-for init": (
        "int g(int);\nint f(int (&v)[3]) { int s = 0; for (int k = g(@@); int x : v) s += x + k; return s; }",
        "1", "2"),
    "template base argument": (
        "template<int N> struct B { B(int) {} };\nstruct S : B<3> { S() : B<3>(@@) {} };", "1", "2"),
    "member value initialization": ("struct S { int m; S() @@ {} };", "", ": m()"),
    # statements and local declarations
    "label position": (
        "void g(); void h();\nint f(int i) { @@ if (i < 3) { i++; goto L; } return i; }", "L: g(); h();",
        "g(); L: h();"),
    "local field type": ("int f() { struct L { @@ a; }; return sizeof(L); }", "int", "char"),
    "local method name": ("void f() { struct L { int @@() { return 1; } int c() { return 2; } }; }", "a", "b"),
    "local enum order": ("int f() { enum E { @@ }; return A; }", "A, B", "B, A"),
    "local alias": ("int f() { using T = @@; return sizeof(T); }", "int", "char"),
    "thread_local": ("int f() { static @@ int n = 0; return ++n; }", "", "thread_local"),
    "const reference": ("int f(int &v) { @@ int &r = v; return r; }", "", "const"),
    "static_assert": ("int f() { static_assert(sizeof(int) >= @@); return 1; }", "2", "4"),
    "asm": ('void f() { __asm__("@@"); }', "nop", "int3"),
}


@pytest.mark.parametrize("case", CHANGES)
def test_change_of_meaning_is_visible(tmp_path, case):
    before, after = pair(tmp_path, *CHANGES[case])
    assert shape_of(before) != shape_of(after)


@pytest.mark.parametrize("case", CHANGES)
def test_layout_of_the_same_code_is_not_a_change(tmp_path, case):
    template, text, _ = CHANGES[case]
    code = template.replace("@@", text)
    before = analyze(tmp_path / "before", code)
    after = analyze(tmp_path / "another" / "root", "// moved\n\n\n" + code.replace("{ ", "{ /* c */\n   "))
    assert shape_of(before) == shape_of(after)
    assert [f["tokens"] for f in before["functions"]] == [f["tokens"] for f in after["functions"]]
    assert [f["key"] for f in before["functions"]] == [f["key"] for f in after["functions"]]


def test_tokens_cover_the_whole_definition_only(tmp_path):
    code = ("template<class T>\nstruct S { int f() { return 1; } };\nint g() {\n#ifdef FOO\n  return @@;\n#endif\n"
            "  return 0;\n}\nint h() { return 2; }")
    before, after = pair(tmp_path, code, "1", "2")
    tokens = [{f["name"]: f["tokens"] for f in r["functions"]} for r in (before, after)]
    assert tokens[0]["g"] != tokens[1]["g"] and tokens[0]["h"] == tokens[1]["h"]
    # The change in the inactive branch is also outside the shapes.
    assert outside(before) != outside(after)


def test_inactive_code_outside_the_shapes_ignores_layout(tmp_path):
    code = "int g() {\n#ifdef FOO\n  return 1;\n#endif\n  return 0;\n}\n"
    before = analyze(tmp_path / "before", code)
    after = analyze(tmp_path / "after", "\n\n" + code.replace("return 1;", "return  1; // c"))
    assert outside(before) == outside(after)


def test_parameter_names_are_not_part_of_the_signature(tmp_path):
    code = ("template<class @T> struct S { @T f(@T @a, int @b = 1) noexcept(sizeof(@a) > 1); };\n"
            "template<class @T> @T S<@T>::f(@T @a, int @b) noexcept(sizeof(@a) > 1) { return @a; }\n"
            "template<int @N> int g(int @x) requires (@N > 0) { return @x + @N; }\n")
    before = analyze(tmp_path / "before", code.replace("@", ""))
    after = analyze(tmp_path / "after", code.replace("@", "other_"))
    assert [f["signature_shape"] for f in before["functions"]] == [f["signature_shape"] for f in after["functions"]]


@pytest.mark.parametrize("inside, outside_class", [
    ("virtual int f(int a = 1) const { return a; }",
     "virtual int f(int a = 1) const;\n};\nint S::f(int a) const { return a; }"),
    ("static void f() {}", "static void f();\n};\nvoid S::f() {}"),
    ("explicit S(int a) : m(a) {}", "explicit S(int a);\n};\nS::S(int a) : m(a) {}"),
    ("[[nodiscard]] int f() noexcept { return 1; }",
     "[[nodiscard]] int f() noexcept;\n};\nint S::f() noexcept { return 1; }"),
])
def test_moving_a_definition_out_of_its_class_keeps_the_signature(tmp_path, inside, outside_class):
    before = analyze(tmp_path / "before", "struct S { int m;\n" + inside + "\n};")
    after = analyze(tmp_path / "after", "struct S { int m;\n" + outside_class)
    assert [f["signature_shape"] for f in before["functions"]] == [f["signature_shape"] for f in after["functions"]]


def test_moving_a_template_member_out_of_its_class_keeps_the_signature(tmp_path):
    before = analyze(tmp_path / "before", "template<class T> struct S { T f(T a) { return a; } };")
    after = analyze(tmp_path / "after",
                    "template<class T> struct S { T f(T a); };\ntemplate<class T> T S<T>::f(T a) { return a; }")
    assert shape_of(before) == shape_of(after)


@pytest.mark.parametrize("code", [
    "template<class T> requires (sizeof(T) == 1) int f(T) { return 1; }\n"
    "template<class T> requires (sizeof(T) == 4) int f(T) { return 2; }\n",
    "template<class T> struct S { int f() requires (sizeof(T) == 1) { return 1; }\n"
    "int f() requires (sizeof(T) == 4) { return 2; } };\n",
    "template<class T> struct S { int f() { return 0; } };\n"
    "template<class T> requires (sizeof(T) == 1) struct S<T> { int f() { return 1; } };\n"
    "template<class T> requires (sizeof(T) == 4) struct S<T> { int f() { return 2; } };\n",
    "template<class T> concept A = sizeof(T) == 1;\ntemplate<class T> concept B = sizeof(T) == 4;\n"
    "template<A T> int f(T) { return 1; }\ntemplate<B T> int f(T) { return 2; }\n",
])
def test_functions_that_differ_only_in_constraints_are_all_kept(tmp_path, code):
    expected = code.count("int f(")
    before = analyze(tmp_path / "before", code)
    after = analyze(tmp_path / "after", "\n\n" + code)
    keys = [f["key"] for f in before["functions"]]
    assert len(set(keys)) == len(keys) == expected
    assert keys == [f["key"] for f in after["functions"]]


@pytest.mark.parametrize("code", [
    "int f() { struct { int a; } q{1}; auto z = q; return z.a; }",
    "template<class T> int g(T t) { return t(); }\nint f() { auto l = [] { return 1; }; return g(l); }",
    "struct { int a; } q;\nint f() { return q.a; }",
    "static const struct { int a; const char *n; } table[] = {{1, \"a\"}};\nint f() { return table[0].a; }",
    "struct A { struct { int a; } q; union { int u; float w; }; int f() { return q.a + u; } };",
    "template<int N> struct S { int f() { return N; } };",
    "template<int N> struct S { int f(); };\ntemplate<int N> int S<N>::f() { return N; }",
    "template<class T, int N> struct S { int f(T t) { return N + t.x; } };",
    "namespace { auto L = [] { return 1; }; }\nint f() { auto z = L; return z(); }",
])
def test_positions_and_roots_leave_no_trace_in_shapes(tmp_path, code):
    before = analyze(tmp_path / "before", code)
    after = analyze(tmp_path / "elsewhere" / "after", "// p\n\n\n" + code)
    assert shape_of(before) == shape_of(after)
    assert [f["key"] for f in before["functions"]] == [f["key"] for f in after["functions"]]


def test_template_parameters_stay_distinct(tmp_path):
    before, after = pair(tmp_path, "template<int N, int M> struct S { int f() { return @@; } };", "N", "M")
    assert shape_of(before) != shape_of(after)


def test_renaming_a_file_does_not_change_the_callers(tmp_path):
    code = "static int h(int a) { return a; }\nnamespace { int k() { return 1; } }\nint f() { return h(2) + k(); }\n"
    before = analyze(tmp_path / "before", code, name="a.cpp")
    after = analyze(tmp_path / "after", code, name="c.cpp")
    assert shape_of(before) == shape_of(after)
    assert any("a.cpp" in f["key"] for f in before["functions"])
    changed = analyze(tmp_path / "changed", code.replace("h(2)", "k()"), name="a.cpp")
    assert shape_of(before) != shape_of(changed)


LINE_MACROS = ("void g(int);\n#define MX 3\n#define HERE __LINE__\n#define WRAPPED HERE\n"
               "#define LOG(x) do { g(42); g(__LINE__); } while (0)\n")


def test_macro_constants_that_equal_the_line_number_are_values(tmp_path):
    # `return a > MX;` is on line 3 of the first version.
    before = analyze(tmp_path / "before", "#define MX 3\n\nbool f(int a) { return a > MX; }\n")
    moved = analyze(tmp_path / "moved", "#define MX 3\n\n\nbool f(int a) { return a > MX; }\n")
    changed = analyze(tmp_path / "changed", "#define MX 4\n\n\nbool f(int a) { return a > MX; }\n")
    assert shape_of(before) == shape_of(moved)
    assert shape_of(before) != shape_of(changed)


def test_line_numbers_from_macros_are_ignored(tmp_path):
    code = LINE_MACROS + "int f() {\n  LOG(1);\n  auto l = [] { return WRAPPED + HERE; };\n  return HERE;\n}\n"
    before = analyze(tmp_path / "before", code)
    after = analyze(tmp_path / "after", "\n\n\n" + code)
    assert shape_of(before) == shape_of(after)
    changed = analyze(tmp_path / "changed", code.replace("g(42)", "g(43)"))
    assert shape_of(before) != shape_of(changed)


LIBRARY = {
    "lib.h": "#pragma once\n#ifndef LIMIT\n#define LIMIT 3\n#endif\nconstexpr int kLimit = LIMIT;\n",
    "area.h": "#pragma once\nint area(int);\n",
    "area2.h": "#pragma once\ndouble area(double);\n",
    "forced.h": "#pragma once\nvoid g(int);\n#define CHECK(x) do { if (!(x)) g(__LINE__); } while (0)\n"
                "inline void check(int a) {\n  CHECK(a > 1);\n#ifdef NOPE\n  g(2);\n#endif\n}\n",
}


@pytest.mark.parametrize("first, second", [
    ("#define LIMIT 9\n#include <lib.h>\nbool f(int a) { return a > kLimit; }", "#include <lib.h>\nint q;"),
    ("#include <area.h>\nint f(double d) { return area(d); }", "#include <area.h>\n#include <area2.h>\nint q;"),
    ("int f(int a) { CHECK(a > 2); return a; }", "int q;"),
])
def test_units_analyzed_together_give_the_same_facts(tmp_path, first, second):
    external = tmp_path / "library"
    external.mkdir()
    for name, text in LIBRARY.items():
        (external / name).write_text(text, encoding="utf-8")
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    shutil.copy(external / "forced.h", root / "src" / "forced.h")
    args = ["/I" + str(external), "/FI" + str(root / "src" / "forced.h")]
    both = analyze(root, first, name="a.cpp", args=args, sources=["a.cpp", "b.cpp"],
                   files={"b.cpp": second, "forced.h": LIBRARY["forced.h"]})
    alone = analyze(root, first, name="a.cpp", args=args, files={"b.cpp": second, "forced.h": LIBRARY["forced.h"]})
    for key in ("functions", "files"):
        assert [f for f in both[key] if f["unit"] == "U1"] == alone[key]


def test_an_include_missing_in_one_unit_still_fails(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.h").write_text("#pragma once\nconstexpr int kLimit = 3;\n", encoding="utf-8")
    (tmp_path / "src" / "a.cpp").write_text("int g() { return kLimit; }", encoding="utf-8")
    (tmp_path / "src" / "b.cpp").write_text('#include "lib.h"\nint q;', encoding="utf-8")
    entries = [{"directory": str(tmp_path), "file": str(tmp_path / "src" / n),
                "arguments": ["clang-cl", "/c", str(tmp_path / "src" / n)]} for n in ("a.cpp", "b.cpp")]
    (tmp_path / "cc.json").write_text(json.dumps(entries), encoding="utf-8")
    (tmp_path / "s.json").write_text(json.dumps({"compile_commands": str(tmp_path / "cc.json")}), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(tmp_path / "s.json"))
    result = extract.run(proj, {"units": ["U1", "U2"], "files": []}, 1)
    assert [u["status"] for u in result["units"]] == ["failed", "ok"]


def test_file_macro_does_not_depend_on_how_the_header_is_included(tmp_path):
    # `..` stays in __FILE__, together with the folder the sources are checked out to.
    header = "#pragma once\nvoid g(const char*);\n#define LOG() g(__FILE__)\ninline void f() { LOG(); }\n"
    shapes = []
    for name, source, include in (("a", "ui/a.cpp", "../log.h"), ("b", "ui/a.cpp", "../log.h"),
                                  ("c", "x/y/b.cpp", "../../log.h"), ("d", "c.cpp", "log.h")):
        (tmp_path / name / "src" / source).parent.mkdir(parents=True)
        shapes.append(shape_of(analyze(tmp_path / name, f'#include "{include}"\n', source, files={"log.h": header})))
    assert shapes[0] and all(s == shapes[0] for s in shapes)


def inactive_lines(result, name="f"):
    return [(i["start"], i["end"]) for i in function(result, name).get("inactive", [])]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_inactive_parts_and_directives_have_exact_lines(tmp_path, newline):
    lines = ["// 日本語のコメント", "int f(int a) {", "  const char *s = \"#if 0\";  // #endif", "#ifdef FOO",
             "  a += 1;  // 日本語", "#else", "  a += 2;", "  #  endif", "#if defined(BAR) || \\", "    1",
             "  /* 日本語", "#else", "  */ a += 3;", "#endif", "  return a + s[0];", "}", ""]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cpp").write_bytes(newline.join(lines).encode("utf-8"))
    make = [{"directory": str(tmp_path), "file": str(tmp_path / "src" / "a.cpp"),
             "arguments": ["clang-cl", "/std:c++20", "/c", str(tmp_path / "src" / "a.cpp")]}]
    (tmp_path / "compile_commands.json").write_text(json.dumps(make), encoding="utf-8")
    (tmp_path / "settings.json").write_text(
        json.dumps({"compile_commands": str(tmp_path / "compile_commands.json")}), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(tmp_path / "settings.json"))
    result = extract.run(proj, {"units": ["U1"], "files": []}, 1)
    assert inactive_lines(result) == [(4, 6), (8, 8), (9, 9), (14, 14)]


def test_active_ifdef_adds_only_directive_lines(tmp_path):
    code = "int f() {\n  int a = 0;\n@@  return a;\n}\n"
    before, after = pair(tmp_path, code, "", "#ifndef FOO\n  a = 1;\n#endif\n", name="a.cpp")
    assert inactive_lines(before) == [] and "inactive" not in function(before, "f")
    assert inactive_lines(after) == [(3, 3), (5, 5)]


def test_returns_are_shown_except_for_constructors(tmp_path):
    code = ("struct S { S() {} ~S() {} template<class T> S(T) {} long g() { return 1; } };\n"
            "template<class T> struct U { U() {} T g() { return T(); } };\n")
    result = analyze(tmp_path, code, name="a.cpp")
    assert sorted((f["name"], f.get("returns")) for f in result["functions"]) == sorted(
        [("S", None), ("~S", None), ("S", None), ("g", "long"), ("U<T>", None), ("g", "T")])


def test_every_directive_in_a_function_is_reported(tmp_path):
    code = ("int g();\nint f() {\n#pragma warning(disable:4100)\n#define A 1\n  int a = A;\n#\n#undef A\n"
            "#line 100\n  _Pragma(\"once\") return a;\n}\n")
    result = analyze(tmp_path, code, name="a.cpp")
    assert inactive_lines(result) == [(3, 3), (4, 4), (7, 7), (8, 8)]


def test_header_read_twice_keeps_directives_in_the_function(tmp_path):
    header = ("#ifndef H\n#define H\ninline int f() {\n  int a = 0;\n#ifndef S\n  a = 1;\n#endif\n"
              "  return a;\n}\n#endif\n")
    result = analyze(tmp_path, '#include "h.h"\n#include "h.h"\nint m() { return f(); }\n', name="a.cpp",
                     files={"h.h": header})
    assert inactive_lines(result) == [(5, 5), (7, 7)]


# ---- context（libclang も compile_commands も使わない）


HEADER = """#pragma once
/// 衝突の出来事
struct CollisionEvent {
    int entityA; ///< 当てた側
    float depth = 0;
};
/**
 * @brief 物理の更新を
 * 行います
 */
void UpdatePhysics(int count);
class Player {
public:
    /// @brief 跳ぶ
    void Jump();
    void Land();
    std::vector<CollisionEvent> m_events;
};
class Other {
public:
    void Land();
};
"""

SOURCE = """#include "game.h"
void Tick() {
    UpdatePhysics(3);
}
void UpdatePhysics(int count) {
    // 全部見る
    for (int i = 0; i < count; ++i) {
        if (i > 1) {
            Player player;
            player.Jump();
            m_events.push_back({i});
        } else {
            Unknown();
        }
    }
    Finish(); // 後始末
}
void Player::Jump() {}
void Player::Land() {}
void Other::Land() {}
void Run(Thing& t) {
    t.Land();
}
void Finish() {}
void Unknown() {}
"""


def context_of(tmp_path, functions, files=None, **extra):
    for name, text in (files or {"src/game.h": HEADER, "src/game.cpp": SOURCE}).items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
    return context.run(str(tmp_path), {"functions": functions, **extra})


def asked(ident, name, start, end, scope="", changes=(), path="src/game.cpp", **extra):
    return {"id": ident, "scope": scope, "name": name, "path": path, "start": start, "end": end,
            "changes": list(changes), **extra}


def at(unit, line, text, kind="call", **extra):
    return {"id": unit, "lines": [line], "statements": [{"line": line, "kind": kind, "text": text}], **extra}


def test_context_reports_enclosing_loops_conditions_and_next(tmp_path):
    result = context_of(tmp_path, [asked("F001", "UpdatePhysics", 5, 17, changes=[
        at("U1", 10, "player.Jump()"), at("U2", 13, "Unknown()"), at("U3", 11, "m_events.push_back({i})")])],
        names=["CollisionEvent", "Finish", "Nowhere"], types=["CollisionEvent"])
    function_ = result["functions"]["F001"]
    changes = function_["changes"]
    assert function_["doc"] == "物理の更新を 行う"
    assert [(s["kind"], s["text"], s["doc"], s["count"]) for s in changes["U1"]["chain"]] == [
        ("loop", "i < count の間", "全部見る", "count"), ("if", "i > 1 のとき", None, None)]
    assert changes["U1"]["docs"] == ["跳ぶ"] and changes["U1"]["next"] == "m_events.push_back()"
    assert changes["U2"]["chain"][1]["text"] == "i > 1 でない"
    assert changes["U2"]["docs"] == [] and changes["U2"]["undocumented"] == ["Unknown"]
    assert changes["U3"]["docs"] == ["衝突の出来事 を追加"] and changes["U3"]["types"] == ["CollisionEvent"]
    assert result["types"]["CollisionEvent"] == {"doc": "衝突の出来事", "members": ["entityA", "depth"]}
    assert result["present"] == ["Finish"]  # コメントにしかない名前、ない名前は含めない


def test_context_callers_are_followed_and_ambiguity_is_kept(tmp_path):
    result = context_of(tmp_path, [asked("F001", "Jump", 18, 18, "Player"), asked("F002", "Land", 19, 19, "Player"),
                                   asked("F003", "Tick", 2, 4)])
    jump = result["functions"]["F001"]
    assert jump["doc"] == "跳ぶ" and [s["name"] for s in jump["callers"]] == ["UpdatePhysics"]
    assert [s["text"] for s in jump["callers"][0]["chain"]] == ["i < count の間", "i > 1 のとき"]
    assert [s["name"] for s in result["outer"]["UpdatePhysics"]["callers"]] == ["Tick"]
    assert "Tick" not in result["outer"]  # 要求した関数は、outer に重ねない
    assert result["functions"]["F002"]["callers"] is None  # 同名の関数があり、特定できない
    assert result["functions"]["F003"]["callers"] == [] and result["functions"]["F003"]["doc"] is None


GUARDED = """void f() {
#ifdef PROFILE
    Begin("a");
    End();
#endif
#ifndef RELEASE
    Check(1);
#endif
#if 0
    Old();
#endif
}
"""


@pytest.mark.parametrize("removed,inactive,expected", [
    (['Begin("a")', "End()"], [[2, 5]], "PROFILE"),
    (['Begin("a")', "Gone()"], [[2, 5]], None),  # 一部しか残っていない
    (['Begin("a")', "Check(1)"], [[2, 5], [6, 8]], None),  # 条件が分かれている
    (["Check(1)"], [[6, 8]], "RELEASE なし"),
    (["Old()"], [[9, 11]], None),
    (['Begin("a")'], [], None),  # 今の構成で有効
])
def test_context_guard_needs_every_statement_in_the_same_inactive_block(tmp_path, removed, inactive, expected):
    unit = {"id": "U1", "lines": [], "statements": [], "removed": removed}
    result = context_of(tmp_path, [asked("F001", "f", 1, 12, path="a.cpp", changes=[unit], inactive=inactive)],
                        files={"a.cpp": GUARDED})
    assert result["functions"]["F001"]["changes"]["U1"]["guard"] == expected


def test_context_runs_as_a_process_without_compile_commands(tmp_path):
    (tmp_path / "a.cpp").write_text("// 説明\nvoid f() {}\n", encoding="utf-8")
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    result = ProcessAnalyzer("behavioral_diff.adapters.cpp_clang").context(
        tmp_path, tmp_path / "settings.json", {"functions": [asked("F001", "f", 2, 2, path="a.cpp")]})
    assert result["functions"]["F001"] == {"doc": "説明", "callers": [], "changes": {}, "callers_unresolved": 0,
                                           "undocumented": False}
    assert "context" in project.CAPABILITIES


@pytest.mark.parametrize("text,expected", [("UI を初期化します。あとで", "UI を初期化"), ("値を返します", "値を返す"),
                                           ("元へ戻します", "元へ戻す"), ("更新を\n行います", "更新を 行う"),
                                           ("部品を作ります", "部品を作る"), ("状態を変えます", "状態を変える"),
                                           ("部品を破棄します", "部品を破棄"), ("お知らせします", "お知らせします"),
                                           ("状態を空にします", "状態を空にする"), ("幕を薄くします", "幕を薄くする"), ("結果を表示します", "結果を表示"),
                                           ("値を検出します", "値を検出"), ("値を示します", "値を示す"), ("案を見直します", "案を見直す")])
def test_context_doc_sentence_is_not_cut_in_the_middle_of_a_word(text, expected):
    assert docs.tidy(text) == expected


def callers_of(tmp_path, files, name, scope="", line=1, path="a.cpp"):
    result = context_of(tmp_path, [asked("F", name, line, line, scope, path=path)], files=files)
    found = result["functions"]["F"]["callers"]
    return (None if found is None else [s["name"] for s in found]), result["functions"]["F"]["callers_unresolved"]


@pytest.mark.parametrize("files,name,scope,line", [
    ({"a.cpp": "static void Init() {}\nvoid UseA() {\n  Init();\n}\n",
      "b.cpp": "static void Init() {}\nvoid UseB() {\n  Init();\n}\n"}, "Init", "", 1),
    ({"a.cpp": "namespace a { void Run() {} }\nnamespace b { void Run() {} }\nvoid X() {\n  a::Run();\n}\n"},
     "Run", "a", 1),
])
def test_context_cannot_tell_same_name_in_two_files_or_namespaces(tmp_path, files, name, scope, line):
    found, unresolved = callers_of(tmp_path, files, name, scope, line)
    assert found is None and unresolved


@pytest.mark.parametrize("body,expected,unresolved", [
    ("  std::vector<int> v;\n  v.clear();\n", [], 0),
    ("  auto v = Make();\n  v.clear();\n", [], 1),
    ("  Make().clear();\n", [], 1),
    ("  Pool pool;\n  pool.clear();\n", ["X"], 0),
    ("  std::unique_ptr<Pool> pool;\n  pool->clear();\n", ["X"], 0),
    ("  std::unique_ptr<Pool> pool;\n  pool.clear();\n", [], 0),
])
def test_context_only_counts_calls_whose_receiver_is_known(tmp_path, body, expected, unresolved):
    source = "class Pool { public: void clear(); };\nvoid Pool::clear() {}\nvoid X() {\n" + body + "}\n"
    assert callers_of(tmp_path, {"a.cpp": source}, "clear", "Pool", 2) == (expected, unresolved)


def test_context_skips_vendored_folders_and_puts_tests_last(tmp_path):
    files = {"src/a.cpp": "void F() {}\nvoid Use() {\n  F();\n}\n",
             "thirdparty/lib.cpp": "void Lib() {\n  F();\n}\n",
             "tests/a.cpp": "void TestF() {\n  F();\n}\n"}
    result = context_of(tmp_path, [asked("F", "F", 1, 1, path="src/a.cpp")], files=files)
    assert [(s["name"], s["test"]) for s in result["functions"]["F"]["callers"]] == [("Use", False), ("TestF", True)]
    changed = context_of(tmp_path, [asked("F", "Lib", 1, 3, path="thirdparty/lib.cpp")], files=files, names=["Lib"])
    assert changed["single"] == ["Lib"]  # 変更されたファイルは、外部ライブラリのフォルダでも読む


def test_context_only_calls_a_name_single_when_there_is_one_definition(tmp_path):
    files = {"a.cpp": "void Once() {}\nvoid Twice() {}\nvoid Twice(int a) {}\nint size() { return 0; }\n"}
    assert context_of(tmp_path, [], files=files, names=["Once", "Twice", "size", "Nowhere"])["single"] == ["Once"]


@pytest.mark.parametrize("body,members", [
    ("int a, b;", ["a", "b"]),
    ("int a; std::function<void()> cb;", None),
    ("int a;\n#ifdef Q\nint q;\n#endif", None),
    ("void (*cb)(int);", None),
    ("MACRO() int x;", None),
    ("public:\n  E() = default;\n  void F() const { g(); }\n  static constexpr int K = 1;\n  int* p{nullptr}, n[4];\n"
     "  struct In { int z; };\n  std::map<int, int> table = {};\n  float w : 3;", ["K", "p", "n", "table", "w"]),
])
def test_context_reads_all_members_or_none(tmp_path, body, members):
    files = {"a.h": "/// 事\nstruct E {\n" + body + "\n};\n"}
    assert context_of(tmp_path, [], files=files, types=["E"])["types"]["E"]["members"] == members


@pytest.mark.parametrize("body,removed,expected", [
    ("  x = y + 1;\n", ["x = y"], None),
    ("  Log(ready);\n  return;\n", [{"kind": "condition", "text": "ready"}, {"kind": "exit", "text": "return"}], None),
    ("  if (!Stop()) Log();\n", [{"kind": "call", "text": "Stop()"}], None),
    ("  Foo();\n", ["Foo()", "Foo()"], None),
    ("  Foo();\n  Foo();\n", ["Foo()", "Foo()"], "DBG"),
    ("  if (ready) {\n    Go();\n  }\n", [{"kind": "condition", "text": "ready"}, "Go()"], "DBG"),
    ("  if (ready && on) {\n    Go();\n  }\n", [{"kind": "condition", "text": "ready"}, "Go()"], None),
    ("  B();\n  A();\n", ["A()", "B()"], None),  # 順序が変わったことを隠さない
    ("  Foo(aaaa);\n", ["Foo(aa…"], None),
])
def test_context_guard_matches_whole_statements_only(tmp_path, body, removed, expected):
    source = "void f() {\n#ifdef DBG\n" + body + "#endif\n}\n"
    unit = {"id": "U1", "lines": [], "statements": [], "removed": removed}
    end = source.count("\n")
    result = context_of(tmp_path, [asked("F", "f", 1, end, path="a.cpp", changes=[unit], inactive=[[3, end - 2]])],
                        files={"a.cpp": source})
    assert result["functions"]["F"]["changes"]["U1"]["guard"] == expected


@pytest.mark.parametrize("head,expected", [
    ("#if A\n  Z();\n#elif B\n", "A なし かつ B"),
    ("#if A > 1\n  Z();\n#elif B\n", None),
    ("#if A > 1\n  Z();\n#else\n", None),
])
def test_context_guard_names_the_whole_condition_of_later_branches(tmp_path, head, expected):
    source = "void f() {\n" + head + "  Foo();\n#endif\n}\n"
    unit = {"id": "U1", "lines": [], "statements": [], "removed": ["Foo()"]}
    end = source.count("\n")
    result = context_of(tmp_path, [asked("F", "f", 1, end, path="a.cpp", changes=[unit], inactive=[[2, end - 1]])],
                        files={"a.cpp": source})
    assert result["functions"]["F"]["changes"]["U1"]["guard"] == expected


def test_context_does_not_say_undocumented_when_it_cannot_tell(tmp_path):
    header = "struct Player {\n  /// 跳ぶ\n  void Land();\n};\nstruct Other {\n  /// 降りる\n  void Land();\n};\n"
    source = "void Q(Thing& p) {\n  p.Land();\n}\n"
    result = context_of(tmp_path, [asked("F", "Q", 1, 3, path="a.cpp", changes=[at("U1", 2, "p.Land()")])],
                        files={"a.h": header, "a.cpp": source})
    assert result["functions"]["F"]["changes"]["U1"]["undocumented"] == []
    assert result["functions"]["F"]["undocumented"] is True  # Q は定義が1つで、説明がないと言える


# --- items outside functions -------------------------------------------------

OUTSIDE_HEADER = r"""#ifndef SAMPLE_H
#define SAMPLE_H
#include "b.h" // 配列
#define DECLARE(n) int n##_a; int n##_b;
/** @brief ゲームの名前空間 */
namespace game {
template <class T, int N = 3> struct Box { T items[N]; };
template <> struct Box<int, 1> { int one; };
template <class T> using Ptr = T*;
typedef struct { int z; } Zed, *ZedPtr;
enum class Color { Red, Green = 2, Blue };
int a = 1, *b, c[3] = {1, 2, 3};
struct { int x; } pos;
extern "C" { void cfunc(int); }
DECLARE(q);
#if 0
int dead;
#endif
/// 移動する体
class [[nodiscard]] Body {
  friend class World;
public:
  Body() = default;
  virtual void tick() = 0;
  void inline_method() { speed = 1; };
  float speed = 1.0f; ///< 速さ
  class Inner {
    int deep;
  };
private:
  __declspec(align(16)) int aligned;
  alignas(16) int aligned2;
};
static_assert(sizeof(int) == 4, "int");
using namespace game;
}  // namespace game
#endif
"""


@pytest.fixture(scope="module")
def outside_parsed(tmp_path_factory):
    """(items, arguments of outside.assign) of a header read twice."""
    root = tmp_path_factory.mktemp("items")
    (root / "src").mkdir()
    (root / "src" / "a.h").write_text(OUTSIDE_HEADER, encoding="utf-8", newline="\n")
    (root / "src" / "b.h").write_text("", encoding="utf-8")
    (root / "src" / "a.cpp").write_text('#include "a.h"\n#include "a.h"\n', encoding="utf-8")
    database = root / "compile_commands.json"
    database.write_text(json.dumps([{"directory": str(root), "file": str(root / "src" / "a.cpp"),
                                     "arguments": ["clang-cl", "/std:c++20", "/c", str(root / "src" / "a.cpp")]}]),
                        encoding="utf-8")
    (root / "settings.json").write_text(json.dumps({"compile_commands": str(database)}), encoding="utf-8")
    captured, real = {}, outside_module.build

    def spy(source, *args):
        if source.data.startswith(b"#ifndef"):
            captured["arguments"] = (source, *args)
        return real(source, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(outside_module, "build", spy)
        proj = project.Project.load(str(root), str(root / "settings.json"))
        result = extract.run(proj, {"units": ["U1"], "files": ["src/a.h"]}, 1)
    assert result["units"][0]["status"] == "ok", result["units"][0]["diagnostics"]
    (entry,) = [f for f in result["files"] if f["path"] == "src/a.h"]
    return result["outsides"][entry["outside"]], captured["arguments"]


def test_outside_items_of_each_kind(outside_parsed):
    items, _ = outside_parsed
    found = {(i["kind"], i["name"]): i for i in items}
    for kind, name in [("import", '"b.h"'), ("macro", "DECLARE"), ("namespace", "game"), ("type", "Box"),
                       ("type", "Box<int, 1>"), ("alias", "Ptr"), ("alias", "Zed, ZedPtr"), ("type", "Color"),
                       ("constant", "Green"), ("variable", "a, b, c"), ("variable", "pos"),
                       ("namespace", 'extern "C"'), ("declaration", "cfunc"), ("macro_use", "DECLARE"),
                       ("inactive", ""), ("type", "Body"), ("declaration", "game::World"), ("access", "public"),
                       ("declaration", "Body"), ("declaration", "tick"), ("member", "speed"), ("type", "Inner"),
                       ("member", "deep"), ("member", "aligned"), ("member", "aligned2"), ("check", ""),
                       ("directive", "")]:
        assert (kind, name) in found, (kind, name)
    speed = found["member", "speed"]
    assert (speed["scope"], speed["access"], speed["doc"]) == ("game::Body", "public", "速さ")
    assert speed["text"] == "float speed = 1.0f"
    assert found["type", "Body"]["doc"] == "移動する体" and found["type", "Body"]["text"].endswith("class [[nodiscard]] Body")
    assert found["namespace", "game"]["doc"] == "ゲームの名前空間"
    assert found["member", "deep"]["access"] == "private"
    assert found["constant", "Green"]["text"] == "Green = 2"
    assert found["declaration", "cfunc"]["function"].startswith("c:")
    assert found["member", "aligned"]["text"].startswith("__declspec")
    for number, item in enumerate(items):  # parents come first
        assert item["parent"] is None or item["parent"] < number
    assert items[found["member", "deep"]["parent"]]["name"] == "Inner"


def test_every_token_outside_functions_is_in_exactly_one_item(outside_parsed):
    _, (source, declarations, ranges, inactive, macros) = outside_parsed
    items, owners = outside_module.assign(source, declarations, ranges, inactive, macros)
    inside = [any(start <= offset < end for start, end in ranges) for offset, _, _ in source.tokens]
    assert [o is None for o in owners] == inside
    for number, item in enumerate(items):
        tokens = [t[2] for t, o in zip(source.tokens, owners) if o == number]
        if item["kind"] == "constant" and tokens[-1] == b",":
            tokens.pop()
        assert tokens and item["shape"] == sha([t.decode("utf-8") for t in tokens])


def test_a_comma_after_the_last_constant_is_not_part_of_it():
    def items(text):
        source = Source(text)
        declarations = [outside_module.Declaration(text.index(n), text.index(n) + 1, "constant", n.decode())
                        for n in (b"A", b"B") if n in text]
        return {i["name"]: i["shape"] for i in outside_module.build(source, declarations, [])}

    assert items(b"enum { A };")["A"] == items(b"enum { A, B };")["A"]


def test_a_used_defaulted_function_is_still_a_declaration(tmp_path):
    header = "struct K { int a; bool operator==(const K&) const = default; };\n"
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.h").write_text(header, encoding="utf-8", newline="\n")
    for name, use in (("used.cpp", "bool same(K a, K b) { return a == b; }\n"), ("unused.cpp", "")):
        (tmp_path / "src" / name).write_text('#include "a.h"\n' + use, encoding="utf-8")
    database = tmp_path / "compile_commands.json"
    database.write_text(json.dumps([{"directory": str(tmp_path), "file": str(tmp_path / "src" / name),
                                     "arguments": ["clang-cl", "/std:c++20", "/c", str(tmp_path / "src" / name)]}
                                    for name in ("used.cpp", "unused.cpp")]), encoding="utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"compile_commands": str(database)}), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(tmp_path / "settings.json"))
    result = extract.run(proj, {"units": [u.id for u in proj.units], "files": ["src/a.h"]}, 1)
    assert [u["status"] for u in result["units"]] == ["ok", "ok"]
    ids = {f["outside"] for f in result["files"] if f["path"] == "src/a.h"}
    assert len(ids) == 1 and "declaration" in [i["kind"] for i in result["outsides"][ids.pop()]]


HEADINGS_HEADER = """#pragma once
namespace core { struct Context; }
namespace game::hud::inner {
using core::Context;
using namespace core;
// 球の速さに応じた回数
constexpr float kSlow = 0.75f;
constexpr float kFast = 8.0f;

// 上限（秒。止まった直後のため）
constexpr float kMax = 0.1f;
/// 最初の値
constexpr int kFirst = 1;
constexpr int kSecond = 2;
// 列の幅
constexpr int kColumn = 3;
constexpr int kIndent = 4; // 字下げ
struct Panel { int x; };
}
"""


def test_headings_forward_declarations_and_nested_namespaces(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.h").write_text(HEADINGS_HEADER, encoding="utf-8", newline="\n")
    (tmp_path / "src" / "a.cpp").write_text('#include "a.h"\n', encoding="utf-8")
    database = tmp_path / "compile_commands.json"
    database.write_text(json.dumps([{"directory": str(tmp_path), "file": str(tmp_path / "src" / "a.cpp"),
                                     "arguments": ["clang-cl", "/std:c++20", "/c", str(tmp_path / "src" / "a.cpp")]}]),
                        encoding="utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"compile_commands": str(database)}), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(tmp_path / "settings.json"))
    result = extract.run(proj, {"units": ["U1"], "files": ["src/a.h"]}, 1)
    items = next(result["outsides"][f["outside"]] for f in result["files"] if f["path"] == "src/a.h")
    assert [(i["kind"], i["name"]) for i in items[:6]] == [
        ("directive", ""), ("namespace", "core"), ("forward", "Context"), ("namespace", "game::hud::inner"),
        ("using", "Context"), ("using", "core")]
    assert items[3]["text"] == "namespace game::hud::inner"
    found = {i["name"]: i for i in items}
    assert found["Panel"]["scope"] == "game::hud::inner" and items[found["Panel"]["parent"]] is items[3]
    assert {n: i.get("doc") for n, i in found.items() if n.startswith("k")} == {
        "kSlow": None, "kFast": None, "kMax": "上限", "kFirst": "最初の値", "kSecond": None,
        "kColumn": "列の幅", "kIndent": "字下げ"}


def header_items(tmp_path, header):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.h").write_text(header, encoding="utf-8", newline="\n")
    (tmp_path / "src" / "a.cpp").write_text('#include "a.h"\n', encoding="utf-8")
    database = tmp_path / "compile_commands.json"
    database.write_text(json.dumps([{"directory": str(tmp_path), "file": str(tmp_path / "src" / "a.cpp"),
                                     "arguments": ["clang-cl", "/std:c++20", "/c", str(tmp_path / "src" / "a.cpp")]}]),
                        encoding="utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"compile_commands": str(database)}), encoding="utf-8")
    proj = project.Project.load(str(tmp_path), str(tmp_path / "settings.json"))
    result = extract.run(proj, {"units": ["U1"], "files": ["src/a.h"]}, 1)
    assert result["units"][0]["status"] == "ok", result["units"][0]["diagnostics"]
    return next(result["outsides"][f["outside"]] for f in result["files"] if f["path"] == "src/a.h")


COMMENTS_HEADER = """struct S {
  int a; /**< あ */
  int b; /*!< い */
  int c;
  int d; // 上の行の続き
         // 二行目
  int e;
  // 一行目
  int f;  // fの末尾
  int g;
  // 前の見出し
  int h; // hの末尾
  /// 正式な説明
  int i;
  // 無効にした行: int old;
  int j;
  // NOLINTNEXTLINE(readability)
  int k;
  // clang-format off
  int l;
  // 次の行は説明
  int m;
  // NOLINT
  int n;
  // 説明の行
  // clang-tidy の指示
  int o;
};
// 別名の見出し
using A1 = int;
using A2 = int;
// マクロの見出し
#define M1 1
#define M2 2
// 宣言の見出し
void f1();
void f2();
"""


@pytest.fixture(scope="module")
def commented(tmp_path_factory):
    return {i["name"]: i.get("doc") for i in header_items(tmp_path_factory.mktemp("comments"), COMMENTS_HEADER)}


def test_trailing_block_comments_belong_to_their_line(commented):
    assert (commented["a"], commented["b"], commented["c"]) == ("あ", "い", None)


def test_continuation_of_a_trailing_comment_is_not_the_next_description(commented):
    assert commented["e"] is None and commented["d"] == "上の行の続き"


def test_trailing_comment_wins_over_a_plain_comment_above_a_group(commented):
    assert (commented["f"], commented["g"]) == ("fの末尾", None)
    assert commented["h"] == "hの末尾" and commented["i"] == "正式な説明"


@pytest.mark.parametrize("name, doc", [("j", None), ("k", None), ("l", None), ("m", "次の行は説明"), ("n", None),
                                       ("o", "説明の行")])
def test_commented_out_code_and_tool_directives_are_no_description(commented, name, doc):
    assert commented[name] == doc


@pytest.mark.parametrize("name", ["A1", "M1", "f1"])
def test_a_heading_over_aliases_macros_and_declarations_is_dropped(commented, name):
    assert commented[name] is None


def test_long_names_and_docs_are_cut(tmp_path):
    name = "n" * 600
    items = header_items(tmp_path, "// " + "あ" * 400 + f"\nint {name};\n")
    (item,) = [i for i in items if i["kind"] == "variable"]
    assert len(item["name"]) == 500 and len(item["doc"]) == 300 and len(item["text"]) == 604


def test_a_namespace_opened_by_a_macro_shows_what_is_before_its_first_child():
    text = b"NS_BEGIN(x)\nstruct S { int a; };\nNS_END\n"
    source = Source(text)
    declarations = [outside_module.Declaration(0, text.index(b"NS_END") + 6, "namespace", "x"),
                    outside_module.Declaration(text.index(b"struct"), text.index(b"};") + 1, "type", "S", "x")]
    items = outside_module.build(source, declarations, [])
    assert next(i for i in items if i["kind"] == "namespace")["text"] == "NS_BEGIN(x)"


def test_many_macro_calls_do_not_make_the_ranges_quadratic():
    count = 30_000
    text = b"M()\n" * count + b"int x;\n" * count
    source = Source(text)
    macros = {4 * n: (4 * n + 3, False, None) for n in range(count)}
    declarations = [outside_module.Declaration(4 * count + 7 * n, 4 * count + 7 * n + 5, "variable", "x")
                    for n in range(count)]
    hidden = [False] * len(source.tokens)
    started = time.perf_counter()
    outside_module.prepare(source, declarations, macros, hidden, hidden,
                           lambda offset: bisect_left(source.starts, offset))
    assert time.perf_counter() - started < 30
