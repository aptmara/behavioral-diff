"""index.html の表示。"""

from __future__ import annotations

import re

import pytest

from behavioral_diff.core import facts, treediff
from behavioral_diff.report import flowchart, html, summary_md
from support import flatten, node


def rendered(before, after):
    roots = [facts._nodes(flatten(tree), "t")[0] for tree in (before, after)]
    return flowchart.chart(treediff.diff(*roots))


def tails(page):
    return [t for t in re.findall(r'data-ending="(.*?)"', page) if "抜ける" not in t]


def call(text, **extra):
    return node("call", text, **extra)


def exit_(text="return", slot="then"):
    return node("exit", text, slot=slot)


def when(text, *children, **extra):
    return node("condition", text, *children, **extra)


def block(kind, *children, **extra):
    return node(kind, kind, *children, **extra)


def test_skipped_count_excludes_removed_and_includes_moved():
    then = [call(n, slot="then") for n in ("A()", "B()", "C()")]
    assert tails(rendered([when("q", *then)], [when("k", exit_()), when("q", then[2])])) == [
        "ここで終了（この後の2件を通らない）"]
    # 削除される囲みから外れて残った文は、数える
    assert tails(rendered([when("q", *then[:2])], [when("k", exit_()), call("A()"), call("B()")])) == [
        "ここで終了（この後の2件を通らない）"]
    assert tails(rendered([when("k", exit_()), call("A()")], [call("A()")])) == [
        "変更前はここで終了（変更後はこの後の1件へ進む）"]


def test_replaced_exit_does_not_claim_the_rest_is_reached():
    def one(op, side, text):
        return {"op": op, "kind": "exit", "slot": "body", "children": [], "before": None, "after": None,
                side: {"text": text, "line": 1}}

    flow = [one("removed", "before", "return 1"), one("added", "after", "return 2"), {"op": "fold", "slot": "body", "count": 3}]
    assert tails(flowchart.chart(flow)) == ["変更前はここで終了", "ここで終了（この後の3件を通らない）"]


def test_macro_exit_is_not_certain():
    page = flowchart.chart([{"op": "added", "kind": "exit", "slot": "body", "children": [], "before": None,
                             "after": {"text": "RETURN_IF_FAILED(hr)", "line": 1}}])
    assert tails(page) == ["ここで終了することがある"] and "関数の終わり" in page


def test_no_count_when_moved_statements_surround_the_exit():
    then = [call("A()", slot="then"), call("B()", slot="then")]
    before = [when("q", *then)]
    after = [node("call", "A()", line=1), node("condition", "k", exit_(), line=2), node("call", "B()", line=3)]
    assert tails(rendered(before, after)) == ["ここで終了"]


def switch(*cases):
    return [node("switch", "s", *[node("case", str(i), *body, slot="case") for i, body in enumerate(cases)])]


def test_switch_counts_only_its_own_case():
    end = node("exit", "break")
    before = switch([call("A()"), end], [call("B()"), call("C()")])
    after = switch([when("k", exit_()), call("A()"), node("exit", "break")], [call("B()"), call("C()")])
    page = rendered(before, after)
    # break は省略されないので、次の分岐先へ続かないと分かる
    assert tails(page) == ["ここで終了（この後の2件を通らない）"]
    before = switch([call("A()"), node("exit", "break", shape="b")], [call("B()")])
    after = switch([when("k", exit_()), call("A(2)", shape="a2"), node("exit", "break", shape="b2")], [call("B()")])
    assert tails(rendered(before, after)) == ["ここで終了（この後の2件を通らない）"]


def test_switch_with_fallthrough_has_no_count():
    before = switch([call("A()")], [call("B()")])
    after = switch([when("k", exit_()), call("A()")], [call("B()")])
    assert tails(rendered(before, after)) == ["ここで終了"]


def test_throw_inside_try_and_catch_siblings():
    body = [call("A()"), call("L()", slot="catch"), call("M()", slot="catch")]
    throwing = when("k", exit_("throw E()"))
    before = [block("try", *body), call("Z()")]
    assert tails(rendered(before, [block("try", throwing, *body), call("Z()")])) == ["例外を投げる"]
    # catch は、return の後に続く処理として数えない
    assert tails(rendered(before, [block("try", when("k", exit_()), *body), call("Z()")])) == [
        "ここで終了（この後の2件を通らない）"]


@pytest.mark.parametrize("wrapper", [
    lambda child: block("loop", child, call("A()")),
    lambda child: node("call", "run({…})", dict(child, slot="lambda"), call("A()", slot="lambda")),
])
def test_no_count_in_loop_or_lambda(wrapper):
    page = rendered([wrapper(call("B()")), call("Z()")], [wrapper(when("k", exit_())), call("Z()")])
    assert tails(page) == ["ここで終了"]


def test_goto_is_not_counted():
    page = rendered([call("A()")], [when("k", exit_("goto done")), call("A()")])
    assert tails(page) == ["指定の場所へ移る"]


def test_lambda_in_a_condition_is_not_in_the_yes_branch():
    def tree(value):
        return [when("any_of(v, {…})", exit_(f"return x > {value}", slot="lambda"), call("A()", slot="then"))]

    page = rendered(tree(0), tree(1))
    lambda_box, _, branch = page.partition(">はい<")
    assert "後で呼ばれる処理（ラムダ）" in lambda_box and 'class="ending"' in lambda_box
    assert 'class="ending"' not in branch
    assert "変更なし（1件省略）" in page or "A()" in page


def test_loop_body_is_not_labelled_as_lambda():
    def tree(value):
        return [block("loop", exit_(f"return x > {value}", slot="lambda"), call("A()"))]

    page = rendered(tree(0), tree(1))
    assert page.count("後で呼ばれる処理") == 1 and "繰り返す間" in page


def test_each_version_is_shown_without_the_other():
    flow = treediff.diff(*[facts._nodes(flatten(t), "t")[0] for t in (
        [when("old", call("A()", slot="then")), call("B()")], [call("A()"), when("new", call("B()", slot="then"))])])
    after, before = (flowchart.chart(flowchart.project(flow, side)) for side in ("after", "before"))
    assert ">new<" in after and ">old<" not in after and ">A()<" in after and ">B()<" in after
    assert ">old<" in before and ">new<" not in before and ">A()<" in before and ">B()<" in before


def test_truncated_change_is_marked():
    text = "f(" + "a" * 230
    page = rendered([call(text + "1)", shape="1")], [call(text + "2)", shape="2")])
    assert "省略された後半が異なります" in re.sub(r"<[^>]+>", "", page)


def test_operators_are_not_split_across_lines():
    text = "ctx.sceneManager && m_nextSceneFactory && a >= b"
    for width in range(60, 260, 10):
        lines = ["".join(t for t, _ in line) for line in flowchart._wrap([(text, "")], width)]
        assert "".join(lines).replace(" ", "") == text.replace(" ", "")
        assert not any(line.strip().endswith((" &", " >")) or line.strip() in "&>" for line in lines)


def test_signature_and_inactive_changes_are_shown():
    base = {"id": "F001", "adapter": "x", "display": "S::f()", "label": "S::f", "match": "signature_changed",
            "before": {"path": "a.cpp", "start": 1, "end": 9}, "after": {"path": "a.cpp", "start": 1, "end": 9},
            "before_display": "S::f()", "after_display": "S::f()", "before_returns": "int",
            "after_returns": "long", "changes": [], "flow": [],
            "structure": {"lines": {"added": 1, "removed": 1}, "branches": {"before": 0, "after": 0},
                          "state_accesses": [], "unresolved_accesses": []},
            "inactive_changes": [{"side": "after", "start": 3, "end": 5}]}
    report = {"adapters": [{"name": "x", "capabilities": ["paths"]}]}
    page = html._panel(base, report)
    assert "<del>int S::f()</del>" in page and "<ins>long S::f()</ins>" in page
    assert "この図に出ていない変更: プリプロセッサの行（<code>#ifdef</code> など）か、今の構成で無効な部分の変更後 3〜5行" in page
    assert page.index("<h4>処理の流れ</h4>") < page.index("この図に出ていない変更")
    page = html._panel({**base, "after_returns": "int", "inactive_changes": []}, report)
    assert "表示名は同じ" in page and "この図に出ていない" not in page
    cell = summary_md._change_cell(base)
    assert "シグネチャ変更<br>int S::f() → long S::f()" in cell and "図に出ない変更: " in cell
