"""「いつ・変更前・変更後」の文。"""

from __future__ import annotations

import random

from behavioral_diff.core import facts, treediff
from behavioral_diff.report.behavior import groups, when_text
from support import flatten, node


def function(name, before, after, match="same_signature"):
    roots = [facts._nodes(flatten(tree), "t")[0] for tree in (before, after)]
    return {"id": name, "short_name": name, "label": name, "match": match, "changes": [], "flow": treediff.diff(*roots)}


def call(text, **extra):
    return node("call", text, **extra)


def when(text, *children, **extra):
    return node("condition", text, *children, **extra)


def told(*functions):
    return [(when_text(g.when), r.function["id"], r.before, r.after) for g in groups(list(functions)) for r in g.rows]


def test_guarding_existing_calls_tells_when_they_stop():
    f = function("F", [call("A(x)"), call("B()")], [when("ready", call("A(x)", slot="then")), call("B()")])
    assert told(f) == [("`ready` でないとき", "F", ["`A` を実行"], ["実行しない"])]


def test_unguarding_and_removed_branch():
    f = function("F", [when("ready", call("A()", slot="then"))], [call("A()")])
    assert told(f) == [("`ready` でないとき", "F", ["実行しない"], ["`A` を実行"])]
    f = function("F", [when("esc", call("Skip()", slot="then"))], [])
    assert told(f) == [("`esc` のとき", "F", ["`Skip` を実行"], ["何もしない"])]


def test_early_return_tells_what_is_skipped():
    f = function("F", [call("A()"), call("B()")],
                 [when("menu", call("Skip()", slot="then"), node("exit", "return", slot="then")), call("A()"), call("B()")])
    assert told(f) == [("`menu` のとき", "F", ["この後の2件の処理へ進む"],
                        ["`Skip` を実行", "関数を終える（この後の2件は実行しない）"])]


def test_condition_is_traced_across_functions_to_its_trigger():
    pause = function("Pause", [when("button.title", call("scenes.ChangeScene(make<Title>())", slot="then"))],
                     [when("button.title", call("scenes.ChangeScene(make<Title>(Entry::Menu))", slot="then"))])
    load = function("Load", [], [node("assign", "refs.atMenu = m_entry == Entry::Menu")])
    init = function("Init", [call("Create()")],
                    [node("declare", "bool prepare = !refs.atMenu"), when("prepare", call("Create()", slot="then"))])
    found = groups([pause, load, init])
    assert [when_text(g.when) for g in found] == ["`m_entry == Entry::Menu` のとき"]
    assert [(r.function["id"], r.before, r.after, r.raw) for r in found[0].rows] == [
        ("Init", ["`Create` を実行"], ["実行しない"], "`prepare` でないとき")]
    assert [r.function["id"] for r in found[0].causes] == ["Pause"]
    assert {r.function["id"] for r in found[0].values} == {"Load", "Init"}


def test_ambiguous_names_are_not_rewritten():
    one = function("One", [], [node("assign", "flag = a")])
    two = function("Two", [], [node("assign", "flag = b")])
    use = function("Use", [], [when("flag", call("A()", slot="then"))])
    assert "`flag` のとき" in [w for w, *_ in told(one, two, use)]


def test_every_change_is_told_somewhere():
    rng = random.Random(7)

    def tree(prefix, depth=0, slot="body"):
        out = []
        for _ in range(rng.randint(1, 3)):
            name = f"{prefix}{rng.randint(0, 5)}"
            kind = rng.choice(["call", "call", "condition", "loop"]) if depth < 2 else "call"
            if kind == "call":
                out.append(call(f"{name}()", slot=slot))
            else:
                inner = "then" if kind == "condition" else "body"
                out.append(node(kind, f"c{name}", *tree(prefix, depth + 1, inner), slot=slot))
        return out

    def leaves(nodes):
        for n in nodes:
            if n["op"] in ("added", "removed") and n["kind"] == "call":
                yield (n["after"] or n["before"])["text"][:-2]
            yield from leaves(n.get("children") or [])

    checked = 0
    for _ in range(1500):
        f = function("F", tree("a"), tree("a"))
        rows = [t for _, _, b, a in told(f) for t in b + a]
        if any("ほか" in t for t in rows):
            continue
        text = " ".join(rows)
        for name in leaves(f["flow"]):
            assert f"`{name}`" in text, (name, rows)
            checked += 1
    assert checked > 1000


def test_same_rows_and_same_text_are_told_once():
    log = [call("LOG(x)", shape=s) for s in ("a", "b")]
    f = function("F", [log[0], log[0]], [log[1], log[1]])
    rows = told(f)
    assert len(rows) == 1 and rows[0][2] == ["`LOG(x)`"] and "書かれた文は同じ" in rows[0][3][0]


def test_long_else_chains_and_declared_conditions_are_short():
    chain = tuple((f"a == {i}", "% でないとき") for i in range(5)) + (("a == 9", "% のとき"),)
    assert when_text(chain) == "`a == 9` のとき、かつ ほかの5個の条件に当てはまらないとき"
    assert when_text(chain[:2]) == "`a == 0` でないとき、かつ `a == 1` でないとき"
    assert when_text(chain[:5]).count("でないとき") == 5  # すべて否定なら省かない
    assert when_text((("auto* p = Get<T>(e)", "% のとき"),)) == "`p` が有効なとき（`Get<T>(e)`）"
    assert when_text((("a == b", "% のとき"),)) == "`a == b` のとき"


def test_chained_calls_are_not_merged():
    names = ["log().SetA(\")\", f(1))", "log().SetB(x)", "log().SetB(y)"]
    rows = told(function("F", [], [call(t) for t in names]))
    assert [r[3] for r in rows] == [["`log().SetA` を実行"], ["`log().SetB` を実行"], ["`log().SetB` を実行"]]
