"""核の単体テスト。"""

from __future__ import annotations

import ast
import random
import time
from collections import namedtuple
from pathlib import Path

from behavioral_diff.core import facts, treediff
from behavioral_diff.core.changes import build_changes, candidate_values
from behavioral_diff.adapters.process_analyzer import ProcessAnalyzer
from behavioral_diff.core.compare import AdapterRun, _always_inactive, build_report, short_name
from behavioral_diff.core.context import add_context, flat, node_at, units
from behavioral_diff.core.ports import AnalyzerError
from behavioral_diff.core.facts import FactsError, parse_extract, parse_plan
from behavioral_diff.core.match import aggregate, match
from behavioral_diff.core.ports import ChangedFile
from behavioral_diff.core.select import contexts, select
from behavioral_diff.report.summary_md import render_summary
from support import compare_op, flatten, function, node, run_compare, settings

import pytest

CAPABILITIES = ["statements", "typed_comparisons"]


def plan_data(units, **extra):
    return {"facts_schema": 1, "adapter": {"name": "x", "version": "1", "language": "X"},
            "capabilities": CAPABILITIES, "configs": [{"id": "K1", "identity": "i"}], "units": units, **extra}


def extract_data(plan_units, functions):
    data = plan_data([{"id": u["id"], "key": u["key"], "config": "K1", "status": "ok"} for u in plan_units])
    data.update(files=[], functions=functions, declarations=[])
    return data


UNIT = {"id": "U1", "key": "src/a.cpp", "config": "K1", "inputs": {"src/a.cpp": "h"}}


def parsed(roots, **extra):
    data = extract_data([UNIT], [function("F", roots, unit="U1", **extra)])
    return parse_extract(data, parse_plan(plan_data([UNIT]))).functions[0]


def flow(before, after):
    old, new = parsed(before).roots, parsed(after).roots
    result = treediff.diff(old, new)
    changes = build_changes(result, old, new, "src/a.cpp", "src/a.cpp", True)
    return result, changes


def shape(entries):
    """比較しやすい形にする。"""
    result = []
    for e in entries:
        if e["op"] == "fold":
            result.append(("fold", e["count"]))
        else:
            item = (("moved " if e.get("moved") else "") + e["op"], (e["after"] or e["before"])["text"])
            result.append((*item, shape(e["children"])) if e["children"] else item)
    return result


def calls(*names):
    return [node("call", f"{n}()", line=i + 1) for i, n in enumerate(names)]


def test_early_return_is_added_and_rest_folded():
    before = calls("Alpha", "Bravo", "Charlie", "Delta")
    guard = node("condition", "dead", node("exit", "return", slot="then"), line=9)
    result, changes = flow(before, [*before[:2], guard, *before[2:]])
    assert shape(result) == [("fold", 2), ("added", "dead", [("added", "return")]), ("fold", 2)]
    assert [(c["kind"], c["descendants"]) for c in changes] == [("condition_added", 1)]


def test_fold_keeps_statements_that_always_end():
    def tree(*extra):
        both = node("condition", "b", node("exit", "return 1", slot="then"), node("exit", "return 2", slot="else"), line=5)
        guard = node("condition", "g", *calls("A", "B"), node("exit", "return", line=3), line=1)
        return [guard, *calls("C", "D"), both, *extra]

    result, _ = flow(tree(), tree(node("call", "New()", line=9)))
    assert shape(result) == [("fold", 6), ("same", "b", [("same", "return 1"), ("same", "return 2")]), ("added", "New()")]
    changed, _ = flow([node("condition", "g", *calls("A", "B"), node("exit", "return", line=3))],
                      [node("condition", "g", node("call", "N()"), *calls("A", "B"), node("exit", "return", line=3))])
    assert shape(changed) == [("same", "g", [("added", "N()"), ("fold", 2), ("same", "return")])]


def test_leaves_needs_a_whole_word():
    assert all(map(treediff.leaves, ("return", "return;", "break", "throw E()", "goto end")))
    assert not any(map(treediff.leaves, ("return_if(a)", "RETURN_IF_FAILED(hr)", "throw_if(a)", "")))


def test_condition_change_keeps_children():
    def tree(op, value):
        return [node("condition", f"stamina {op} 10", node("assign", f"velocity = {value}", slot="then"),
                     comparisons=[compare_op("stamina", op, "10")])]

    result, changes = flow(tree(">=", 10), tree(">", 12))
    assert shape(result) == [("changed", "stamina > 10", [("changed", "velocity = 12")])]
    assert [c["kind"] for c in changes] == ["condition_changed", "assign_changed"]
    assert changes[1]["context"] == ["stamina > 10"]


def test_text_only_difference_is_not_a_change():
    before = [node("call", "Go(a)", shape="call:go")]
    after = [node("call", "Go(b)", shape="call:go")]
    result, changes = flow(before, after)
    assert not treediff.has_change(result) and changes == []


def test_wrapping_marks_moved():
    before = calls("Alpha", "Bravo")
    wrapped = [node("condition", "ready", *[dict(c, slot="then") for c in before], line=1)]
    result, changes = flow(before, wrapped)
    assert shape(result) == [("added", "ready", [("moved same", "Alpha()"), ("moved same", "Bravo()")])]
    assert [(c["kind"], c["descendants"]) for c in changes] == [("condition_added", 0)]


def test_unwrapping_marks_moved():
    inner = calls("Alpha", "Bravo")
    wrapped = [node("loop", "i < 3", *inner)]
    result, changes = flow(wrapped, inner)
    assert shape(result) == [("removed", "i < 3", [("moved same", "Alpha()"), ("moved same", "Bravo()")])]
    assert [c["kind"] for c in changes] == ["loop_removed"]


def test_wrapping_an_existing_condition():
    old = node("condition", "grounded", *[dict(c, slot="then") for c in calls("Jump")])
    result, changes = flow([old], [node("condition", "alive", dict(old, slot="then"))])
    assert [c["kind"] for c in changes] == ["condition_added"]
    assert result[0]["children"][0]["moved"] is True


def test_fold_counts_descendants():
    block = node("loop", "i < 3", *calls("Alpha", "Bravo"))
    tail = node("call", "Tail()")
    result, _ = flow([block, tail], [block, tail, node("call", "Added()")])
    assert shape(result) == [("fold", 4), ("added", "Added()")]


def test_reorder_is_removal_and_addition():
    before = calls("Alpha", "Bravo")
    result, changes = flow(before, before[::-1])
    assert sorted(e["op"] for e in result) == ["added", "removed", "same"]
    assert sorted(c["kind"] for c in changes) == ["call_added", "call_removed"]


def test_else_context_is_negated():
    def tree(name):
        return [node("condition", "grounded", *calls("Jump"), node("call", name, slot="else"))]

    before, after = tree("Fall(1)"), tree("Fall(2)")
    before[0]["children"][0]["slot"] = after[0]["children"][0]["slot"] = "then"
    _, changes = flow(before, after)
    assert changes[0]["context"] == ["!(grounded)"]


def test_candidates_range_and_certainty():
    item = parsed([node("condition", "a >= 0 && b > x", comparisons=[
        compare_op("a", ">=", "0", low="0"), compare_op("b", ">", "1", certain=False)])]).roots[0]
    assert candidate_values([item]) == {"a": ["0", "1"]}



def _fn(key, roots, signature="s1", name="F"):
    data = extract_data([UNIT], [function(name, roots, unit="U1", key=key, signature=signature)])
    return parse_extract(data, parse_plan(plan_data([UNIT]))).functions[0]


def test_match_rules():
    one = [_fn("F(int)", calls("A", "B"))]
    two = [_fn("F(int,int)", calls("A", "C"), "s2")]

    def run(old, new):
        pairs = match(aggregate([(f, "u", "u", "i", {}) for f in old]),
                      aggregate([(f, "u", "u", "i", {}) for f in new]))
        return sorted((p.match, p.before.function.key if p.before else "", p.after.function.key if p.after else "")
                      for p in pairs)

    assert run(one, two) == [("signature_changed", "F(int)", "F(int,int)")]
    old = [_fn("o1", calls("A", "B")), _fn("o2", calls("C", "D"))]
    new = [_fn("n1", calls("C", "D", "E")), _fn("n2", calls("A", "B", "E"))]
    assert run(old, new) == [("signature_changed", "o1", "n2"), ("signature_changed", "o2", "n1")]
    tied = [_fn("n1", calls("A", "B", "X")), _fn("n2", calls("A", "B", "Y"))]
    assert [m for m, *_ in run(old[:1], tied)] == ["ambiguous"] * 3
    renamed = [_fn("G", calls("A", "B"), name="G")]
    assert [m for m, *_ in run(one, renamed)] == ["added", "removed"]


def test_path_and_reference_validation():
    for path in ("/etc/a", "C:/a", "../a", "a/../b", "a\\b"):
        with pytest.raises(FactsError):
            parse_plan(plan_data([dict(UNIT, inputs={path: "h"})]))
    with pytest.raises(FactsError):
        parse_plan(plan_data([UNIT, UNIT]))
    with pytest.raises(FactsError):
        parse_plan(plan_data([dict(UNIT, config="K9")]))
    with pytest.raises(FactsError):
        parsed([node("mystery", "x")])


def test_csharp_like_facts():
    """プロパティと、ヘッダーのない解析単位。"""
    unit = {"id": "U1", "key": "Game.asmdef", "config": "K1", "inputs": {"Assets/Player.cs": "1"}}
    plans, extracts = [], []
    for digest, limit in (("1", "0"), ("2", "1")):
        unit_now = dict(unit, inputs={"Assets/Player.cs": digest})
        plans.append(parse_plan(plan_data([unit_now], extensions=[".cs"])))
        getter = function("IsAlive.get", [node("exit", f"return hp > {limit}")], path="Assets/Player.cs",
                          scope="Game.Player", key="Game.Player.IsAlive.get", unit="U1")
        extracts.append(parse_extract(extract_data([unit_now], [getter]), plans[-1]))
    changed = [ChangedFile("modified", "Assets/Player.cs", "Assets/Player.cs", {1}, {1})]
    run = AdapterRun(frozenset({".cs"}), select(plans[0], plans[1], changed, {".cs"}),
                     plans[0], plans[1], extracts[0], extracts[1])
    report = build_report([run], changed, {"before": "a", "after": "b"}, "t")
    assert report["functions"][0]["short_name"] == "Player::IsAlive.get"
    assert report["summary"]["changed"] == 1
    assert "IsAlive.get" in render_summary(report)
    assert short_name("", "Main") == "Main"
    assert short_name("a::Box<std::string>", "Get") == "Box<std::string>::Get"


def report_of(before_units, after_units, before_functions, after_functions, outside=("same", "same"),
              changed_path="src/a.cpp", hidden=None):
    """plan から report までを、プロセスを使わずに通す。"""
    plans, extracts = [], []
    for units, functions, shape_ in ((before_units, before_functions, outside[0]),
                                     (after_units, after_functions, outside[1])):
        configs = [{"id": "K1", "identity": "plain"}, {"id": "K2", "identity": "debug"}]
        plans.append(parse_plan(plan_data(units, configs=configs)))
        data = extract_data(units, functions)
        data["files"] = [{"path": changed_path, "unit": u["id"], "outside_shape": shape_} for u in units]
        extracts.append(parse_extract(data, plans[-1]))
    changed = [ChangedFile("modified", changed_path, changed_path, {1}, {1})]
    run = AdapterRun(frozenset({".cpp", ".h"}), select(plans[0], plans[1], changed, {".cpp", ".h"}),
                     plans[0], plans[1], extracts[0], extracts[1])
    return build_report([run], changed, {"before": "a", "after": "b"}, "t", hidden=hidden)


def test_outside_change_is_warned():
    units = [UNIT], [dict(UNIT, inputs={"src/a.cpp": "h2"})]
    report = report_of(*units, [], [], outside=("1", "2"))
    assert report["summary"]["outside_changed"] == 1 and report["files"][0]["outside_changed"]
    assert [w["kind"] for w in report["warnings"]] == ["outside_changed"]
    assert "差分なしとは判断できません" in render_summary(report)


def test_same_key_with_different_bodies_per_config():
    """同じヘッダー関数が、片方の構成でだけ変わる。"""
    def units(digest):
        return [{"id": f"U{i}", "key": f"{i}.cpp", "config": f"K{i}", "inputs": {"h.h": digest}} for i in (1, 2)]

    def one(unit, text):
        return function("F", [node("call", text)], path="h.h", unit=unit)

    # 変更前は両構成が同じ、変更後は K1 だけが違う
    report = report_of(units("1"), units("2"), [one("U1", "A()"), one("U2", "A()")],
                       [one("U1", "B()"), one("U2", "A()")], changed_path="h.h")
    assert (report["summary"]["changed"], report["summary"]["added"], report["summary"]["unchanged"]) == (1, 0, 0)
    (changed,) = report["functions"]
    assert changed["configs"] == ["C001"]

    # 両版で構成ごとに本体が違い、両方が変わる
    report = report_of(units("1"), units("2"), [one("U1", "A()"), one("U2", "C()")],
                       [one("U1", "B()"), one("U2", "D()")], changed_path="h.h")
    assert (report["summary"]["changed"], report["summary"]["added"], report["summary"]["removed"]) == (2, 0, 0)
    assert sorted(f["configs"] for f in report["functions"]) == [["C001"], ["C002"]]


def test_markdown_escaping():
    text = "a || b `x` <img> @user\nnext"
    report = {"title": text, "comparison": {"before": "a", "after": "b"}, "adapters": [], "warnings": [
        {"kind": "outside_changed", "path": "a|b.cpp", "message": "m", "detail": text}],
        "summary": dict.fromkeys(["changed", "added", "removed", "unchanged", "units_total", "units_ok",
                                  "units_failed", "unsupported_files", "outside_changed"], 0), "functions": []}
    result = render_summary(report)
    assert "`" not in result and "<img>" not in result and "a || b" not in result
    assert "@user" not in result


def test_core_imports_are_pure():
    allowed = {"__future__", "collections", "dataclasses", "difflib", "hashlib", "pathlib", "re", "typing"}
    core = Path(__file__).resolve().parents[1] / "behavioral_diff" / "core"
    found = set()
    for path in core.glob("*.py"):
        for item in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(item, ast.Import):
                found.update(a.name.split(".")[0] for a in item.names)
            elif isinstance(item, ast.ImportFrom) and item.level == 0:
                found.add(item.module.split(".")[0])
            elif isinstance(item, ast.ImportFrom):
                assert item.level == 1, f"{path.name} が core の外を参照しています"
    assert found <= allowed, found - allowed


def test_same_target_declaration_is_a_change():
    result, _ = flow([node("declare", "bool playLogo = true")],
                     [node("declare", "bool playLogo = m_entry == Entry::Opening")])
    assert [e["op"] for e in result] == ["changed"]


def _random_tree(rng, depth=0):
    """同じ文が重なりやすいよう、種類を絞った小さな木を作る。"""
    result = []
    for _ in range(rng.randint(0 if depth else 1, 3)):
        kind = rng.choice(["call", "call", "condition", "loop"] if depth < 2 else ["call"])
        item = node(kind, rng.choice("abc"), slot="body")
        if kind != "call":
            item["children"] = [dict(c, slot="then" if kind == "condition" else "body")
                                for c in _random_tree(rng, depth + 1)]
            if kind == "condition" and rng.random() < 0.3:
                item["children"] += [dict(c, slot="else") for c in _random_tree(rng, depth + 1)]
        result.append(item)
    return result


def _mutate(rng, items, slot="body", depth=0):
    """囲む・外す・入れ替え・削除・挿入・内容の変更を混ぜて、新しい版を作る。"""
    result = [dict(i, children=list(i["children"])) for i in items]
    for item in result:
        if item["children"] and rng.random() < 0.5:
            slots = ("then", "else") if item["kind"] == "condition" else ("body",)
            item["children"] = [c for s in slots for c in _mutate(
                rng, [c for c in item["children"] if c["slot"] == s], s, depth + 1)]
    for _ in range(rng.choice([0, 1, 1, 2] if depth == 0 else [0, 0, 1])):
        action = rng.choice(["wrap", "unwrap", "swap", "delete", "insert", "rename"])
        if action == "insert":
            result.insert(rng.randint(0, len(result)), node("call", rng.choice("abc"), slot=slot))
            continue
        if not result:
            continue
        i = rng.randrange(len(result))
        if action == "wrap":
            j = rng.randint(i + 1, len(result))
            inner = [dict(c, slot="then") for c in result[i:j]]
            if rng.random() < 0.3:
                inner.reverse()
            result[i:j] = [node("condition", rng.choice("abk"), *inner, slot=slot)]
        elif action == "unwrap":
            result[i:i + 1] = [dict(c, slot=slot) for c in result[i]["children"]]
        elif action == "swap":
            j = rng.randrange(len(result))
            result[i], result[j] = result[j], result[i]
        elif action == "delete":
            del result[i]
        else:
            result[i] = dict(result[i], shape="x:" + rng.choice("ab"), text="x")
    return result


def _numbered(items):
    """行番号を行きがけ順の通し番号にした、検証済みの木。戻り値は (根, 節の数)。"""
    nodes = flatten(items)
    for number, item in enumerate(nodes, 1):
        item["line"] = item["end_line"] = number
    return facts._nodes(nodes, "t")[0], len(nodes)


def _walk(entries):
    for entry in entries:
        yield entry
        yield from _walk(entry.get("children", []))


def test_flow_invariants_on_random_trees(monkeypatch):
    rng = random.Random(20260101)
    real_fold = treediff._fold
    for _ in range(3000):
        source = _random_tree(rng)
        (old, old_count), (new, new_count) = _numbered(source), _numbered(
            _mutate(rng, source) if rng.random() < 0.95 else source)

        monkeypatch.setattr(treediff, "_fold", lambda entries: entries)
        entries = list(_walk(treediff.diff(old, new)))
        for side, count in (("before", old_count), ("after", new_count)):
            lines = sorted(e[side]["line"] for e in entries if e[side])
            assert lines == list(range(1, count + 1)), (source, side, entries)
        # 新旧の両方にある文（移動を含む）は、順序が入れ替わらない
        pairs = sorted((e["before"]["line"], e["after"]["line"]) for e in entries if e["before"] and e["after"])
        assert [b for _, b in pairs] == sorted(b for _, b in pairs), (source, pairs)

        monkeypatch.setattr(treediff, "_fold", real_fold)
        folded = treediff.diff(old, new)
        assert treediff.has_change(folded) == (treediff.root_hashes(old) != treediff.root_hashes(new))
        for side, count in (("before", old_count), ("after", new_count)):
            assert sum(e.get("count", 0) if e["op"] == "fold" else bool(e[side]) for e in _walk(folded)) == count


def report_for(before_units, after_units, changed, before_functions=(), after_functions=(), outside=({}, {}),
               fail=((), ()), errors=(None, None), configs=None, items=({}, {})):
    """単位は {key: [入力...] または {path: ハッシュ}}。changed は (status, 旧パス, 新パス)。"""
    plans, extracts = [], []
    for side, (units, functions) in enumerate(((before_units, before_functions), (after_units, after_functions))):
        entries = []
        for index, (key, inputs) in enumerate(units.items()):
            if isinstance(inputs, list):
                inputs = dict.fromkeys(inputs, "h")
            entries.append({"id": f"U{index + 1}", "key": key.split("@")[0], "config": key.partition("@")[2] or "K1",
                            "inputs": inputs})
        ids = {u["id"]: name for u, name in zip(entries, units)}
        table = (configs or ({"K1": "i"}, {"K1": "i"}))[side]
        declared = [{"id": k, "identity": v, "fields": {"name": v}} for k, v in table.items()]
        plans.append(None if errors[side] else parse_plan(plan_data(entries, configs=declared)))
        if errors[side]:
            extracts.append(None)
            continue
        data = extract_data(entries, [])
        data["configs"] = declared
        for unit, result in zip(entries, data["units"]):
            result["config"] = unit["config"]
            if ids[unit["id"]] in fail[side]:
                result["status"] = "failed"
        # 実際のアダプタと同じく、主ファイルと変更ファイルのうち読み込んだものを返す。outside が None なら読み込まない
        wanted = {path for _, old, new in changed for path in (old, new)} | outside[side].keys()
        def shape_of(p, u):  # 構成ごとに違う形は dict で渡す
            value = outside[side].get(p, "same")
            return value[u["config"]] if isinstance(value, dict) else value

        data["files"] = [{"path": p, "unit": u["id"], "outside_shape": shape_of(p, u)}
                         for u in entries for p in u["inputs"]
                         if (p in wanted or p == u["key"]) and outside[side].get(p, "same") is not None]
        data["outsides"] = {}
        for entry, unit in zip(data["files"], [u for u in entries for p in u["inputs"]
                                               if (p in wanted or p == u["key"]) and outside[side].get(p, "same") is not None]):
            if entry["path"] in items[side]:
                value = items[side][entry["path"]]  # 構成ごとに違う一覧は dict で渡す
                entry["outside"] = f"{entry['path']}:{unit['config']}"
                data["outsides"][entry["outside"]] = value[unit["config"]] if isinstance(value, dict) else value
        data["functions"] = [{**f, "unit": u["id"]} for u in entries for f in functions
                             if f["range"]["path"] in u["inputs"] and f.get("in", u["config"]) == u["config"]]
        extracts.append(parse_extract(data, plans[-1]))
    files = [ChangedFile(status, old, new, {1} if new else set(), {1} if old else set())
             for status, old, new in changed]
    extensions = frozenset({".cpp", ".h"})
    run = AdapterRun(extensions, select(plans[0], plans[1], files, extensions), plans[0], plans[1],
                     extracts[0], extracts[1], errors[0], errors[1])
    return build_report([run], files, {"before": "a", "after": "b"}, "t")


def warned(report):
    return [(w["kind"], w["path"]) for w in report["warnings"]]


MODIFIED = [("modified", "a.cpp", "a.cpp")]


def source(path="a.cpp", text="Go()", **extra):
    return function("F", [node("call", text)], path=path, **extra)


def test_outside_on_one_side():
    both = {"a.cpp": {"a.cpp": "1"}}, {"a.cpp": {"a.cpp": "2"}}
    report = report_for(*both, MODIFIED, outside=({"a.cpp": None}, {"a.cpp": "x"}))
    assert warned(report) == [("outside_unknown", "a.cpp")] and report["summary"]["outside_changed"] == 0
    assert "構造差分は 0件" not in render_summary(report)
    # 解析の失敗を示したファイルには重ねない
    report = report_for(*both, MODIFIED, outside=({"a.cpp": None}, {"a.cpp": "x"}), fail=(("a.cpp",), ()))
    assert warned(report) == [("before_failed", "a.cpp")]
    for status, old, new, shapes in (("added", None, "a.cpp", ({}, {"a.cpp": "x"})),
                                     ("deleted", "a.cpp", None, ({"a.cpp": "x"}, {}))):
        units = ({} if old is None else {"a.cpp": ["a.cpp"]}), ({} if new is None else {"a.cpp": ["a.cpp"]})
        report = report_for(*units, [(status, old, new)], outside=shapes)
        assert warned(report) == [("outside_changed", "a.cpp")] and report["files"][0]["outside_changed"]


def test_inputs_outside_the_git_diff_are_warned():
    before = {"a.cpp": {"a.cpp": "1", "t.inc": "1", "old.inc": "9"}}
    after = {"a.cpp": {"a.cpp": "2", "t.inc": "2", "new.inc": "9", "gen.h": "1"}}
    changed = [*MODIFIED, ("renamed", "old.inc", "new.inc")]
    report = report_for(before, after, changed)
    assert warned(report) == [("input_unchecked", "t.inc"), ("input_unchecked", "gen.h")]
    after["a.cpp"].update({"gen2.h": "1"})
    report = report_for(before, after, changed)
    (_, several) = report["warnings"]
    assert several["path"] is None and "gen.h, gen2.h" in several["detail"]
    # 差分に載るファイルと、未対応言語として示したファイルは重ねない
    report = report_for({"a.cpp": {"a.cpp": "1", "k.h": "1"}}, {"a.cpp": {"a.cpp": "2", "k.h": "2"}},
                        [*MODIFIED, ("modified", "k.h", "k.h")])
    assert warned(report) == []


@pytest.mark.parametrize("failed_side", [0, 1])
def test_renamed_unit_with_failure_is_not_added_or_removed(failed_side):
    fail = [(), ()]
    fail[failed_side] = ("a.cpp" if failed_side == 0 else "b.cpp",)
    report = report_for({"a.cpp": ["a.cpp"]}, {"b.cpp": ["b.cpp"]}, [("renamed", "a.cpp", "b.cpp")],
                        [source()], [source("b.cpp")], fail=tuple(fail))
    assert report["functions"] == [] and report["summary"]["units_total"] == 1
    assert report["summary"]["units_ok"] == 0
    assert warned(report) == [("before_failed", "a.cpp") if failed_side == 0 else ("unit_failed", "b.cpp")]


@pytest.mark.parametrize("changed", [MODIFIED, []])
def test_unit_on_one_side_of_the_build_is_not_added_or_removed(changed):
    inputs = {"a.cpp": {"a.cpp": "1"}, "z.cpp": ["z.cpp"]}
    fewer = {"z.cpp": ["z.cpp"]}
    for before, after, functions in ((inputs, fewer, ([source()], [])), (fewer, inputs, ([], [source()]))):
        report = report_for(before, after, changed, *functions)
        assert report["functions"] == []
        assert (report["summary"]["added"], report["summary"]["removed"]) == (0, 0)
        assert warned(report) == [("unit_one_sided", "a.cpp")]


def test_unit_of_added_file_is_still_added():
    report = report_for({}, {"a.cpp": ["a.cpp"]}, [("added", None, "a.cpp")], [], [source()])
    # 追加したファイルには関数外があるので、その警告だけが出る
    assert report["summary"]["added"] == 1 and warned(report) == [("outside_changed", "a.cpp")]


def test_failed_unit_does_not_hide_an_input_shared_with_compared_units():
    def units(digest):
        return {key: {key: digest, "t.inc": digest} for key in ("a.cpp", "b.cpp")}

    report = report_for(units("1"), units("2"), [*MODIFIED, ("modified", "b.cpp", "b.cpp")], fail=((), ("b.cpp",)))
    assert warned(report) == [("unit_failed", "b.cpp"), ("input_unchecked", "t.inc")]
    report = report_for(units("1"), units("2"), [*MODIFIED, ("modified", "b.cpp", "b.cpp")],
                        fail=((), ("a.cpp", "b.cpp")))
    assert warned(report) == [("unit_failed", "a.cpp"), ("unit_failed", "b.cpp")]


def test_configs_are_paired_by_identity_then_content():
    units = {"a.cpp@K1": ["a.cpp"], "a.cpp@K2": ["a.cpp"]}
    functions = [source(text="Debug()", **{"in": "K1"}), source(text="Release()", **{"in": "K2"})]
    # identity の順が入れ替わっても、内容が同じものどうしを組にする
    report = report_for(units, units, MODIFIED, functions, functions,
                        configs=({"K1": "1", "K2": "2"}, {"K1": "9", "K2": "3"}))
    assert report["functions"] == [] and warned(report) == [("config_changed", None)]
    # identity が一致する構成は、順番が変わっても組になり、その構成だけを示す
    changed = [source(text="Debug(1)", **{"in": "K1"}), source(text="Release()", **{"in": "K2"})]
    report = report_for(units, units, MODIFIED, functions, changed,
                        configs=({"K1": "1", "K2": "2"}, {"K1": "1", "K2": "0"}))
    (record,) = report["functions"]
    assert [(c["before"]["text"], c["after"]["text"]) for c in record["changes"]] == [("Debug()", "Debug(1)")]
    assert [(c["before"], c["after"]) for c in report["configs"] if c["id"] in record["configs"]] == [
        ({"name": "1"}, {"name": "1"})]


def test_before_plan_failure_leaves_added_file_unanalyzed():
    report = report_for({}, {"a.cpp": ["a.cpp"]}, [("added", None, "a.cpp")], errors=("壊れた", None))
    assert report["files"][0]["analyzed"] is False


def test_removed_call_is_not_lost_when_two_wrappers_merge():
    def when(name, *children):
        return node("condition", name, *[dict(c, slot="then") for c in children])

    x = node("call", "X()")
    result, changes = flow([when("a", when("b", x)), x], [when("b", x)])
    assert [(c["kind"], c["before"]["text"]) for c in changes] == [("condition_removed", "a"), ("call_removed", "X()")]


@pytest.mark.parametrize("after", [
    [node("condition", "k", *[dict(c, slot="then") for c in calls("Bravo", "Alpha")])],
    [*calls("Golf"), node("condition", "k", *[dict(c, slot="then") for c in calls("Alpha")])],
])
def test_order_change_is_not_hidden_by_wrapping(after):
    before = calls("Alpha", "Bravo" if after[0]["kind"] == "condition" else "Golf")
    _, changes = flow(before, after)
    assert "call_removed" in [c["kind"] for c in changes]


def test_same_target_prefers_the_closer_value():
    result, changes = flow([node("assign", "x = 0"), node("assign", "x = Compute(speed, 1)")],
                           [node("assign", "x = Compute(speed, 22222)")])
    assert [(c["kind"], c["before"]["text"]) for c in changes] == [
        ("assign_removed", "x = 0"), ("assign_changed", "x = Compute(speed, 1)")]


def test_lambda_body_does_not_get_the_condition_as_context():
    def tree(value):
        return [node("condition", "any_of(v, {…})", node("exit", f"return x > {value}", slot="lambda"))]

    _, changes = flow(tree(0), tree(1))
    assert [c["context"] for c in changes] == [[]]


def test_truncated_texts_are_marked_in_summary():
    text = "f(" + "a" * 230
    report = report_for({"a.cpp": {"a.cpp": "1"}}, {"a.cpp": {"a.cpp": "2"}}, MODIFIED,
                        [function("F", [node("call", text + "1)", shape="1")], path="a.cpp")],
                        [function("F", [node("call", text + "2)", shape="2")], path="a.cpp")])
    assert "省略された後半が異なります" in render_summary(report)


def test_analyzer_survives_stat_errors(tmp_path, monkeypatch):
    from behavioral_diff.adapters.process_analyzer import ProcessAnalyzer
    from behavioral_diff.core.ports import AnalyzerError

    real = Path.stat

    def stat(self, **kwargs):
        if self.name == "out.json":
            raise PermissionError("使用中")
        return real(self, **kwargs)

    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: self.name == "out.json" or exists(self, **kwargs))

    (tmp_path / "s.json").write_text('{"units": [], "fault": {"plan": "sleep"}}', encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parent))
    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(AnalyzerError, match="時間切れ"):
        ProcessAnalyzer("fake_adapter", timeout=0.5).plan(tmp_path, tmp_path / "s.json")


def test_header_that_no_unit_read_is_not_reported_as_analyzed():
    """inputs は文字上の #include をたどるので、無効な #ifdef の中のヘッダーも入る。"""
    unit = {"a.cpp": {"a.cpp": "1", "h.h": "2"}}
    for status, old in (("added", None), ("modified", "h.h")):
        before = {"a.cpp": {"a.cpp": "1", "h.h": "1"} if old else {"a.cpp": "1"}}
        changed = [(status, old, "h.h")]
        report = report_for(before, unit, changed, outside=({"h.h": None}, {"h.h": None}))
        (item,) = report["files"]
        assert not item["analyzed"] and warned(report) == [("unresolved_file", "h.h")]
        assert "読み込まれておらず" in report["warnings"][0]["message"]
        read = report_for(before, unit, changed)
        assert read["files"][0]["analyzed"] and ("unresolved_file", "h.h") not in warned(read)


def test_unread_header_is_not_warned_again_when_every_unit_failed():
    units = ({"a.cpp": {"a.cpp": "1", "h.h": digest}} for digest in ("1", "2"))
    report = report_for(*units, [("modified", "h.h", "h.h")], fail=((), ("a.cpp",)))
    assert warned(report) == [("unit_failed", "a.cpp")] and not report["files"][0]["analyzed"]


def inactive(*items):
    return [{"start": start, "end": end, "shape": shape_} for start, end, shape_ in items]


def test_inactive_parts_are_compared_in_order():
    def one(call, *items):
        return function("F", [node("call", call)], end=40, inactive=inactive(*items), tokens=str(items) + call)

    def run(old, new):
        return report_of([UNIT], [dict(UNIT, inputs={"src/a.cpp": "h2"})], [dict(old, unit="U1")],
                         [dict(new, unit="U1")])

    # 行がずれただけなら差にしない
    (changed,) = run(one("A()", (3, 5, "r")), one("B()", (8, 10, "r")))["functions"]
    assert changed["inactive_changes"] == []
    # 指示行の追加と、隣り合う範囲のまとめ
    (changed,) = run(one("A()", (3, 5, "r"), (9, 9, "#endif")),
                     one("B()", (3, 6, "s"), (7, 7, "#ifdef X"), (9, 9, "#endif"), (12, 12, "#endif")))["functions"]
    assert changed["inactive_changes"] == [{"side": "before", "start": 3, "end": 5},
                                           {"side": "after", "start": 3, "end": 7},
                                           {"side": "after", "start": 12, "end": 12}]
    assert [c["kind"] for c in changed["changes"]] == ["call_removed", "call_added"]
    # 無効な部分だけが違う関数は、分類できない変更のまま
    report = run(one("A()", (3, 5, "r")), one("A()", (3, 6, "s")))
    assert report["functions"] == [] and report["summary"]["unclassified"] == 1
    (warning,) = [w for w in report["warnings"] if w["kind"] == "unclassified_changed"]
    assert warning["message"] == "関数内の、プリプロセッサの行（#ifdef など）か、今の構成で無効な部分に変更があります"
    report = run(one("A()"), function("F", [node("call", "A()")], end=40, tokens="other"))
    assert [w["message"] for w in report["warnings"]] == ["関数内に分類できない変更があります"]
    # 新規の関数は、指示行を除く無効な領域すべて
    added = run(function("G", [], end=40), one("A()", (3, 5, "r"), (9, 9, "#endif")))["functions"]
    (new,) = [f for f in added if f["match"] == "added"]
    assert new["inactive_changes"] == [{"side": "after", "start": 3, "end": 5}]


@pytest.mark.parametrize("entry", [{"start": 30, "end": 31, "shape": "s"}, {"start": 3, "end": 2, "shape": "s"},
                                   {"start": 3, "end": 4}])
def test_inactive_lines_are_checked(entry):
    with pytest.raises(FactsError):
        parsed([], inactive=[entry])


def moved_report(before_nodes, after_nodes, before_items, after_items, tokens=("a", "b")):
    def one(nodes, items, token):
        statements = [node("call", text, line=line) for text, line in nodes]
        return function("F", statements, end=10_000, inactive=inactive(*items), tokens=token, unit="U1")

    return report_of([UNIT], [dict(UNIT, inputs={"src/a.cpp": "h2"})], [one(before_nodes, before_items, tokens[0])],
                     [one(after_nodes, after_items, tokens[1])])


def test_inactive_parts_that_moved_past_a_statement():
    items = (3, 3, "#ifndef"), (5, 5, "#endif")
    before = [("g = 1", 2), ("x()", 4), ("y()", 6)]
    # #endif が y() の後ろへ。図には g だけが出る
    report = moved_report(before, [("g = 2", 2), ("x()", 4), ("y()", 5)], items, ((3, 3, "#ifndef"), (6, 6, "#endif")))
    (changed,) = report["functions"]
    assert changed["inactive_changes"] == [{"side": "before", "start": 5, "end": 5},
                                           {"side": "after", "start": 6, "end": 6}]
    # flow に差がなくても同じ判定
    report = moved_report(before[1:], [("x()", 4), ("y()", 5)], items, ((3, 3, "#ifndef"), (6, 6, "#endif")))
    assert report["functions"] == [] and "プリプロセッサの行" in report["warnings"][-1]["message"]
    # 無効な領域が y() の後ろへ
    report = moved_report([("g = 1", 2), ("y()", 6)], [("g = 2", 2), ("y()", 3)], [(3, 5, "r")], [(4, 6, "r")])
    assert len(report["functions"][0]["inactive_changes"]) == 2
    # 近くの無関係な行の追加と変更では出ない
    report = moved_report(before, [("g = 2", 2), ("new()", 3), ("x()", 5), ("z()", 7), ("y()", 8)], items,
                          ((4, 4, "#ifndef"), (6, 6, "#endif")))
    assert report["functions"][0]["inactive_changes"] == []


def test_directives_that_swapped_places():
    report = moved_report([("g = 1", 2)], [("g = 2", 2)], [(3, 3, "#define A"), (5, 5, "#undef A")],
                          [(3, 3, "#undef A"), (5, 5, "#define A")])
    assert {c["side"] for c in report["functions"][0]["inactive_changes"]} == {"before", "after"}


def test_same_source_has_no_inactive_changes():
    report = moved_report([("g()", 2)], [("h()", 2)], [(3, 5, "r")], [(6, 8, "s")], tokens=("same", "same"))
    assert report["functions"][0]["inactive_changes"] == []


def test_thousands_of_directives_do_not_hang():
    many = [(n, n, "#endif" if n % 2 else "#ifdef") for n in range(3, 6003)]
    nodes = [(f"s{i}()", 7000 + i) for i in range(2000)]
    started = time.monotonic()
    report = moved_report(nodes, nodes, many, many[1:])
    assert report["functions"] == [] and report["summary"]["unclassified"] == 1
    changed = moved_report([("g()", 1)], [("h()", 1)], many, many[1:])["functions"][0]["inactive_changes"]
    # 上限を超えたら、黙って省かず全項目を変更扱いにする
    assert changed == [{"side": "before", "start": 3, "end": 6002}, {"side": "after", "start": 4, "end": 6002}]
    assert time.monotonic() - started < 10


def test_one_function_in_two_configs_is_counted_once():
    def units(digest):
        return [{"id": f"U{i}", "key": f"{i}.cpp", "config": f"K{i}", "inputs": {"h.h": digest}} for i in (1, 2)]

    def one(unit, text, token, *items):
        return function("F", [node("call", text)], path="h.h", unit=unit, end=40, tokens=token, inactive=inactive(*items))

    # K1 では指示行、K2 では無効な領域
    report = report_of(units("1"), units("2"),
                       [one("U1", "A()", "a", (3, 3, "#ifdef"), (5, 5, "#endif")), one("U2", "A()", "a", (3, 5, "p"))],
                       [one("U1", "B()", "b", (3, 3, "#ifdef"), (5, 5, "#endif")), one("U2", "B()", "b", (3, 5, "q"))],
                       changed_path="h.h")
    assert report["summary"]["changed"] == 1
    (changed,) = report["functions"]
    assert changed["inactive_changes"] == [{"side": "before", "start": 3, "end": 5},
                                           {"side": "after", "start": 3, "end": 5}]


@pytest.mark.parametrize("token", ["a", "b"])
def test_inactive_lines_are_handed_over_even_with_functions_that_did_not_change(token):
    """変更のない関数や分類できない関数が並んでも、無効な行の範囲を呼び出し側へ渡せる。"""
    def one(name, text, token):
        return function(name, [node("call", text)], end=40, tokens=token, inactive=inactive((3, 5, "p")), unit="U1")

    hidden: dict = {}
    report = report_of([UNIT], [dict(UNIT, inputs={"src/a.cpp": "h2"})], [one("F", "A()", "a"), one("G", "C()", "a")],
                       [one("F", "B()", "b"), one("G", "C()", token)], hidden=hidden)
    assert report["summary"]["unclassified"] == (token == "b")
    assert hidden == {report["functions"][0]["id"]: [[3, 5]]}


# ---- context


def flow_node(op, text, *children, kind="call", line=1, **extra):
    where = {"line": line, "text": text}
    return {"op": op, "kind": kind, "slot": "body", "before": None if op == "added" else where,
            "after": None if op == "removed" else where, "children": list(children), **extra}


def context_report(flow, capabilities=("context",)):
    changes = [{"kind": f"{n['kind']}_{n['op']}", "before": n["before"], "after": n["after"]}
               for n in flow if n["op"] != "same"]
    where = {"path": "a.cpp", "start": 1, "end": 9}
    return {"adapters": [{"capabilities": list(capabilities)}], "warnings": [], "functions": [
        {"id": "F001", "short_name": "Player::Jump", "match": "same_signature", "before": where, "after": where,
         "flow": flow, "changes": changes, "after_returns": "void"}]}


def test_every_changed_node_belongs_to_exactly_one_unit():
    rng = random.Random(7)

    def build(depth):
        out = []
        for _ in range(rng.randint(0, 4)):
            if rng.random() < 0.15:
                out.append({"op": "fold", "slot": "body", "count": 1})
                continue
            kids = build(depth + 1) if depth < 3 else []
            op = rng.choice(["added", "removed", "changed", "same"])
            out.append(flow_node(op, rng.choice("abc"), *kids, kind=rng.choice(["call", "condition", "exit"]),
                                 moved=op == "same" and rng.random() < 0.5))
        return out

    for _ in range(300):
        flow = build(0)
        covered = []
        for unit in units(flow):
            for side in ("before", "after"):
                for n in flat([node_at(flow, p) for p in unit[side]]):
                    if n["op"] != "same":
                        covered.append(id(n))
        changed = [id(n) for n in flat(flow) if n["op"] != "same"]
        assert set(covered) == set(changed)  # 「変更」は新旧の両方に入るので、重なりは数えない


def test_context_asks_each_side_once_and_marks_guarded_removals():
    report = context_report([flow_node("removed", "Begin()"), flow_node("added", "Other()", line=2)][:1])
    calls = []

    def call(side, request):
        calls.append((side, request))
        unit = {"guard": "PROFILE"} if side == "after" else {"guard": None}
        return {"functions": {"F001": {"changes": {"U1": unit}}}, "outer": {}, "types": {}, "present": []}

    add_context(report, {"F001": [[3, 5]]}, call)
    assert [side for side, _ in calls] == ["after", "before"]
    after = calls[0][1]["functions"][0]
    assert after["changes"][0]["removed"] == [{"kind": "call", "text": "Begin()"}] and after["inactive"] == [[3, 5]]
    assert (after["scope"], after["name"]) == ("Player", "Jump")
    function_ = report["functions"][0]
    assert function_["flow"][0]["guard"] == "PROFILE" and function_["changes"][0]["guard"] == "PROFILE"
    assert report["context"]["units"][0]["before"] == [[0]] and report["warnings"] == []


@pytest.mark.parametrize("fault", ["raise", "broken", "unsupported"])
def test_context_failure_leaves_one_warning_and_the_comparison(fault):
    report = context_report([flow_node("added", "A()")], () if fault == "unsupported" else ("context",))

    def call(side, request):
        if fault == "raise":
            raise AnalyzerError("context: 30秒の時間切れ")
        return {"functions": []}

    add_context(report, {}, call)
    assert report["context"] is None and len(report["functions"]) == 1
    assert [w["kind"] for w in report["warnings"]] == ["context_failed"]


def test_context_is_not_called_without_changes_to_draw():
    report = context_report([], ())
    add_context(report, {}, lambda *a: pytest.fail("呼ばない"))
    assert report["context"] is None and report["warnings"] == []


@pytest.mark.parametrize("fault", [None, "crash"])
def test_compare_stores_context_and_keeps_the_exit_code(tmp_path, monkeypatch, fault):
    old = function("F", [node("call", "A()")])
    new = function("F", [node("call", "B()")])
    after = settings(["src/a.cpp"], [new], **({"fault": {"context": fault}} if fault else {}))
    code, report, summary = run_compare(tmp_path, monkeypatch, {"src/a.cpp": "1"}, {"src/a.cpp": "2"},
                                        settings(["src/a.cpp"], [old]), after)
    assert code == 0 and report["summary"]["changed"] == 1
    assert (report["context"] is None) == bool(fault)
    assert [w["kind"] for w in report["warnings"]] == (["context_failed"] if fault else [])
    assert "欠落があります" not in summary  # 比較は欠けていない


@pytest.mark.parametrize("flow_,kinds", [
    ([flow_node("removed", "Lock()"), flow_node("same", "Write()"), flow_node("added", "Lock()")], ["order"]),
    ([flow_node("added", "Free()"), {"op": "fold", "slot": "body", "count": 2}, flow_node("removed", "Free()")],
     ["order"]),
    ([flow_node("removed", "A()"), flow_node("removed", "B()"), flow_node("added", "B()"), flow_node("added", "A()")],
     ["order", "order"]),
    ([flow_node("removed", "A()"), flow_node("added", "A()")], ["same"]),
    ([flow_node("changed", "Foo(" + "a, " * 60 + "…")], ["edit"]),
])
def test_reorder_and_cut_off_statements_are_not_the_same_writing(flow_, kinds):
    assert [u["kind"] for u in units(flow_)] == kinds


def test_inactive_lines_must_be_inactive_in_every_unit():
    Range = namedtuple("Range", "start end")
    found = {"K1": (1, [Range(3, 8)]), "K2": (1, [Range(5, 10)])}
    assert _always_inactive(found) == [(5, 8)]
    assert _always_inactive({**found, "K3": (1, [])}) == []


def test_context_has_its_own_shorter_timeout(monkeypatch):
    seen = []
    monkeypatch.setattr(ProcessAnalyzer, "_run", lambda self, *a: seen.append(a[-1]))
    for timeout in (1800, 60):
        ProcessAnalyzer("x", timeout=timeout).context(Path("."), Path("."), {})
    assert seen == [300, 60]


# --- 関数の外の項目 --------------------------------------------------------

def item(kind, name, text=None, scope="", line=1, parent=None, shape=None, **extra):
    text = f"{kind} {name}" if text is None else text
    return {"kind": kind, "name": name, "scope": scope, "text": text, "shape": shape or text,
            "line": line, "end_line": line, "parent": parent, **extra}


def items_report(old, new, changed=MODIFIED, functions=((), ()), outside=None):
    """old と new は path -> 項目の一覧。"""
    def units(side, digest):
        return {path: {path: digest} for path in side}

    shapes = outside or tuple({path: str(n) for path in side} for n, side in enumerate((old, new)))
    return report_for(units(old, "1"), units(new, "2"), changed, *functions, outside=shapes, items=(old, new))


def changes(report, path="a.cpp"):
    return next(f for f in report["files"] if f["path"] == path)["outside_changes"]


def brief(entries):
    return [(c["op"], c["kind"], c["name"]) for c in entries]


def diff(old, new):
    return changes(items_report({"a.cpp": old}, {"a.cpp": new}))


def test_outside_items_added_removed_changed():
    report = items_report({"a.cpp": [item("member", "speed", "float speed = 1", access="private", line=3),
                                     item("variable", "gone", line=4)]},
                          {"a.cpp": [item("member", "speed", "float speed = 2", access="private", line=5),
                                     item("alias", "New", line=9)]})
    assert brief(changes(report)) == [("removed", "variable", "gone"), ("changed", "member", "speed"),
                                      ("added", "alias", "New")]
    changed = changes(report)[1]
    assert changed["label"] == "メンバ変数" and changed["before"]["text"] == "float speed = 1"
    assert changed["after"] == {"path": "a.cpp", "line": 5, "end_line": 5, "text": "float speed = 2",
                                "access": "private", "label": "メンバ変数", "scope": ""}
    assert warned(report) == [] and report["summary"]["outside_items"] == 3
    assert report["summary"]["outside_changed"] == 1 and report["files"][0]["outside_changed"]


def test_outside_kind_change_and_access_and_unknown_kind():
    found = diff([item("macro", "N", "#define N 3"), item("member", "x", access="private")],
                 [item("variable", "N", "constexpr int N = 3"), item("member", "x", access="public")])
    assert brief(found) == [("changed", "variable", "N"), ("changed", "member", "x")]
    assert (found[0]["before"]["label"], found[0]["after"]["label"]) == ("マクロ", "変数")
    assert (found[1]["before"]["access"], found[1]["after"]["access"]) == ("private", "public")
    assert brief(diff([], [item("csharp_thing", "X")])) == [("added", "other", "X")]


def test_outside_reorder():
    a, b, c = (item("member", name) for name in "abc")
    assert brief(diff([a, b, c], [b, c, a])) == [("reordered", "member", "a")]
    assert brief(diff([item("other", "", "x"), item("other", "", "y")],
                      [item("other", "", "y"), item("other", "", "x")])) == [("reordered", "other", "")]
    # 別の親の下へ移ったものも示す
    space = item("namespace", "n")
    assert brief(diff([space, item("import", '"a"', parent=0)], [space, item("import", '"a"')])) == [
        ("reordered", "import", '"a"')]


def test_outside_type_children_are_folded_but_not_namespace_children():
    tree = [item("namespace", "n"), item("type", "T", scope="n", parent=0),
            item("member", "a", scope="n::T", parent=1), item("member", "b", scope="n::T", parent=1),
            item("access", "public", scope="n::T", parent=1)]
    found = diff([], tree)
    assert brief(found) == [("added", "namespace", "n"), ("added", "type", "T")]
    assert found[0]["children"] == []
    assert found[1]["children"] == [{"kind": "access", "label": "アクセス指定", "count": 1},
                                    {"kind": "member", "label": "メンバ変数", "count": 2}]
    assert brief(diff(tree, [])) == [("removed", "namespace", "n"), ("removed", "type", "T")]


def test_outside_move_across_files():
    old = {"a.cpp": [item("type", "T", "struct T"), item("member", "x", "int x", scope="T", parent=0),
                     item("member", "y", "int y", scope="T", parent=0), item("import", '"q"', line=9)],
           "b.cpp": []}
    new = {"a.cpp": [], "b.cpp": [item("type", "T", "struct T"), item("member", "x", "int x", scope="T", parent=0),
                                  item("member", "y", "long y", scope="T", parent=0, line=2),
                                  item("import", '"q"', line=9)]}
    changed = [*MODIFIED, ("modified", "b.cpp", "b.cpp")]
    report = items_report(old, new, changed)
    assert brief(changes(report, "a.cpp")) == [("removed", "import", '"q"')]
    assert brief(changes(report, "b.cpp")) == [("moved", "type", "T"), ("changed", "member", "y"),
                                               ("added", "import", '"q"')]
    moved = changes(report, "b.cpp")[0]
    assert (moved["before"]["path"], moved["after"]["path"]) == ("a.cpp", "b.cpp")
    assert changes(report, "b.cpp")[1]["before"]["path"] == "a.cpp"
    assert warned(report) == []
    # 移動元に他の変更がなくても、警告にはしない
    same = [item("constant", "K")]
    report = items_report({"a.cpp": same, "b.cpp": []}, {"a.cpp": [], "b.cpp": same}, changed)
    assert brief(changes(report, "b.cpp")) == [("moved", "constant", "K")] and changes(report, "a.cpp") == []
    assert warned(report) == []


def test_outside_added_and_removed_files_and_function_ids():
    declaration = item("declaration", "F", function="game::Player::F")
    report = items_report({}, {"a.cpp": [declaration]}, [("added", None, "a.cpp")],
                          functions=((), [source()]))
    assert brief(changes(report)) == [("added", "declaration", "F")]
    assert changes(report)[0]["function_id"] == report["functions"][0]["id"] == "F001"
    report = items_report({"a.cpp": [declaration]}, {}, [("deleted", "a.cpp", None)])
    assert brief(changes(report)) == [("removed", "declaration", "F")] and changes(report)[0]["function_id"] is None
    assert warned(report) == []


def test_outside_without_items_keeps_the_warning():
    units = {"a.cpp": {"a.cpp": "1"}}, {"a.cpp": {"a.cpp": "2"}}
    for items in (({}, {}), ({"a.cpp": []}, {})):
        report = report_for(*units, MODIFIED, outside=({"a.cpp": "1"}, {"a.cpp": "2"}), items=items)
        assert warned(report) == [("outside_changed", "a.cpp")] and report["files"][0]["outside_changed"]


def test_outside_difference_without_items_is_explained_by_a_function_or_warned():
    same = {"a.cpp": [item("member", "x")]}
    report = items_report(same, same)
    assert warned(report) == [("outside_changed", "a.cpp")] and changes(report) == []
    hidden = source(tokens="b", inactive=[{"start": 3, "end": 5, "shape": "s"}])
    report = items_report(same, same, functions=([source(tokens="a")], [hidden]))
    assert report["files"][0]["outside_changed"] is False and report["summary"]["outside_changed"] == 0
    assert "outside_changed" not in [k for k, _ in warned(report)]


def test_outside_items_are_limited_and_cut():
    report = items_report({"a.cpp": []}, {"a.cpp": [item("variable", f"v{n}", line=n + 1) for n in range(503)]})
    file = report["files"][0]
    assert len(file["outside_changes"]) == 500 and file["outside_omitted"] == 3
    assert report["summary"]["outside_items"] == 503
    head = "x" * 500
    found = diff([item("variable", "v", head + "OLD")], [item("variable", "v", head + "NEW")])[0]
    before, after = found["before"]["text"], found["after"]["text"]
    assert before.startswith("…") and before.endswith("OLD") and after.endswith("NEW") and len(after) <= 300
    assert len(diff([], [item("variable", "v", head)])[0]["after"]["text"]) == 300


def test_outside_items_are_validated():
    for bad in ([item("member", "x", parent=0)], [{"kind": "member"}], [item("member", "x", line=-1)]):
        with pytest.raises(FactsError):
            diff([], bad)


def test_config_pairing_by_fields_and_ambiguity():
    before = parse_plan(plan_data([{"id": "U1", "key": "a", "config": "K1", "inputs": {}},
                                   {"id": "U2", "key": "a", "config": "K2", "inputs": {}}],
                                  configs=[{"id": "K1", "identity": "1", "fields": {"d": "A", "s": 1}},
                                           {"id": "K2", "identity": "2", "fields": {"d": "B", "s": 1}}]))
    after = parse_plan(plan_data([{"id": "U1", "key": "a", "config": "K1", "inputs": {}},
                                  {"id": "U2", "key": "a", "config": "K2", "inputs": {}}],
                                 configs=[{"id": "K1", "identity": "3", "fields": {"d": "B", "s": 2}},
                                          {"id": "K2", "identity": "4", "fields": {"d": "A", "s": 2}}]))
    old, new, undecided = contexts(before, after)
    assert (old["U1"], old["U2"]) == (new["U2"], new["U1"]) and undecided == set()


@pytest.mark.parametrize("shapes, expected", [({"K1": "1", "K2": "1"}, False), ({"K1": "1", "K2": "2"}, True)])
def test_ambiguous_configs_with_different_shapes_are_warned(shapes, expected):
    units = {"a.cpp@K1": ["a.cpp"], "a.cpp@K2": ["a.cpp"]}
    report = report_for(units, units, MODIFIED, configs=({"K1": "1", "K2": "2"}, {"K1": "3", "K2": "4"}),
                        outside=({"a.cpp": shapes}, {"a.cpp": shapes}))
    message = "複数の構成の対応を決められず、関数外の比較が正しくないかもしれません"
    assert (message in [w["message"] for w in report["warnings"]]) == expected


def test_header_read_by_one_version_only_is_not_added():
    header = [("modified", "a.cpp", "a.cpp"), ("modified", "h.h", "h.h")]
    function_in_header = source("h.h")
    for before, after, functions in (
            ({"a.cpp": ["a.cpp"]}, {"a.cpp": ["a.cpp", "h.h"]}, ((), [function_in_header])),
            ({"a.cpp": ["a.cpp", "h.h"]}, {"a.cpp": ["a.cpp"]}, ([function_in_header], ()))):
        report = report_for(before, after, header, *functions)
        assert (report["summary"]["added"], report["summary"]["removed"]) == (0, 0)
        assert ("file_one_sided", "h.h") in warned(report)


def two_files(old_a, old_b, new_a, new_b):
    return items_report({"a.cpp": old_a, "b.cpp": old_b}, {"a.cpp": new_a, "b.cpp": new_b},
                        [*MODIFIED, ("modified", "b.cpp", "b.cpp")])


def ops(report, path):
    return [(c["op"], c["name"]) for c in changes(report, path)]


def test_outside_move_needs_the_same_scope_and_function():
    report = two_files([item("variable", "v", scope="a")], [], [], [item("variable", "v", scope="b")])
    assert ops(report, "a.cpp") == [("removed", "v")] and ops(report, "b.cpp") == [("added", "v")]
    for key, expected in (("k1", "moved"), ("k2", "added")):
        report = two_files([item("declaration", "f", function="k1")], [], [],
                           [item("declaration", "f", function=key)])
        assert ops(report, "b.cpp") == [(expected, "f")]


def typed(scope, *members):
    return [item("type", "T", "struct T", scope=scope)] + [
        item("member", name, text, scope=f"{scope}::T", parent=0, line=n + 2)
        for n, (name, text) in enumerate(members)]


def test_outside_type_moves_between_scopes_only_with_similar_children():
    similar = typed("a", ("hp", "int hp = 1"), ("x", "int x")), typed("b", ("hp", "int hp = 2"), ("y", "int y"))
    report = two_files(similar[0], [], [], similar[1])
    assert ops(report, "b.cpp") == [("moved", "T"), ("changed", "hp"), ("added", "y")] or \
        set(ops(report, "b.cpp")) == {("moved", "T"), ("changed", "hp"), ("added", "y"), ("removed", "x")}
    moved = changes(report, "b.cpp")[0]
    assert (moved["before"]["scope"], moved["after"]["scope"], moved["scope"]) == ("a", "b", "b")
    for old, new in ((typed("a", ("p", "int p"), ("q", "int q"), ("r", "int r")),
                      typed("b", ("p", "int p"), ("s", "int s"), ("t", "int t"))),
                     (typed("a"), typed("b"))):
        report = two_files(old, [], [], new)
        assert ops(report, "a.cpp") == [("removed", "T")] and ops(report, "b.cpp") == [("added", "T")]


def test_outside_type_that_changed_scope_in_one_file_keeps_the_inner_changes():
    found = diff(typed("a", ("hp", "int hp = 1")), typed("b", ("hp", "int hp = 2")))
    assert [(c["op"], c["name"]) for c in found] == [("moved", "T"), ("changed", "hp")]
    assert found[1]["before"]["text"] == "int hp = 1" and found[1]["after"]["text"] == "int hp = 2"


def test_declarations_are_paired_by_function_before_order():
    def declaration(kind, text):
        return item("declaration", "f", text, function=kind)

    found = diff([declaration("int", "f(int)"), declaration("float", "f(float)")],
                 [declaration("float", "f(float) const"), declaration("int", "f(int) const")])
    pairs = {(c["before"]["text"], c["after"]["text"]) for c in found if c["op"] == "changed"}
    assert pairs == {("f(int)", "f(int) const"), ("f(float)", "f(float) const")}


def test_outside_text_that_reads_the_same_is_marked():
    head = "x" * 400
    (found,) = diff([item("variable", "v", head, shape="1")], [item("variable", "v", head, shape="2")])
    assert found["text_same"] is True and found["before"]["text"].startswith("xxx")
    (found,) = diff([item("member", "v", access="public")], [item("member", "v", access="private")])
    assert found["text_same"] is False
    assert diff([], [item("member", "v")])[0]["text_same"] is False


def test_configs_with_the_same_shape_and_different_items_are_undecided():
    units = {"a.cpp@K1": {"a.cpp": "1"}, "a.cpp@K2": {"a.cpp": "1"}}
    later = {"a.cpp@K1": {"a.cpp": "2"}, "a.cpp@K2": {"a.cpp": "2"}}
    lists = {"a.cpp": {"K1": [item("member", "x")], "K2": [item("member", "y")]}}
    report = report_for(units, later, MODIFIED, configs=({"K1": "1", "K2": "2"}, {"K1": "3", "K2": "4"}),
                        outside=({"a.cpp": "1"}, {"a.cpp": "2"}), items=(lists, lists))
    message = "複数の構成の対応を決められず、関数外の比較が正しくないかもしれません"
    assert message in [w["message"] for w in report["warnings"]]


def test_configs_of_a_renamed_unit_are_paired():
    def plan(key):
        units = [{"id": f"U{n}", "key": key, "config": f"K{n}", "inputs": {}} for n in (1, 2)]
        return parse_plan(plan_data(units, configs=[{"id": f"K{n}", "identity": str(n)} for n in (1, 2)]))

    old, new, undecided = contexts(plan("a"), plan("b"), {"a": "b"})
    assert old == new and len(set(old.values())) == 2 and undecided == set()


def test_outside_type_with_only_the_same_access_line_is_not_moved():
    def body(scope, member):
        return [item("type", "T", scope=scope), item("access", "public", scope=f"{scope}::T", parent=0, line=2),
                item("member", member, scope=f"{scope}::T", parent=0, line=3)]
    report = two_files(body("a", "x"), [], [], body("b", "y"))
    assert ops(report, "a.cpp") == [("removed", "T")] and ops(report, "b.cpp") == [("added", "T")]
