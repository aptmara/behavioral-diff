"""index.html の表示。"""

from __future__ import annotations

import re

import pytest

from behavioral_diff.core import facts, treediff
from behavioral_diff.report import html
from support import flatten, node


def rendered(before, after):
    roots = [facts._nodes(flatten(tree), "t")[0] for tree in (before, after)]
    return html._sequence(treediff.diff(*roots))


def tails(page):
    return [t for t in re.findall(r'<div class="tail end">(.*?)</div>', page)]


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
    # A() と break は省略されて種類が分からないので、次の分岐先へ続かないとは言えない
    assert tails(page) == ["ここで終了"]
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
    lambda_box, _, branches = page.partition('<div class="branches same">')
    assert "後で呼ばれる処理（ラムダ）" in lambda_box and "return x &gt;" in lambda_box
    assert "return" not in branches and "A()" in branches


def test_loop_body_is_not_labelled_as_lambda():
    def tree(value):
        return [block("loop", exit_(f"return x > {value}", slot="lambda"), call("A()"))]

    page = rendered(tree(0), tree(1))
    assert page.index("後で呼ばれる処理") < page.index("繰り返す処理") < page.index("A()")


def test_truncated_change_is_marked():
    text = "f(" + "a" * 230
    page = rendered([call(text + "1)", shape="1")], [call(text + "2)", shape="2")])
    assert "省略された後半が異なります" in page
