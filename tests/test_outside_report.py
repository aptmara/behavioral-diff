"""「関数の外の変更」の表示（PR コメント、summary.md、index.html）。"""

import re
from random import Random

import pytest

from behavioral_diff.report import comment_md, html, outside, summary_md

URL = "https://github.com/o/r/actions/runs/1"


def side(text, path="src/a.h", line=3, access=None, label="変数", scope="game"):
    return {"path": path, "line": line, "end_line": line, "text": text, "access": access, "label": label, "scope": scope}


def change(op, old=None, new=None, kind="variable", name="kSpeed", **extra):
    label = extra.pop("label", "変数")
    values = {"op": op, "kind": kind, "label": label, "scope": "game", "name": name, "scope_doc": None, "doc": None,
              "function_id": None, "children": [], "text_same": False,
              "before": None if old is None else side(old, label=label),
              "after": None if new is None else side(new, label=label)}
    return {**values, **extra}


def report(*files, functions=(), warnings=(), omitted=0):
    items = [{"path": path, "status": status, "analyzed": True, "lines": {"added": 1, "removed": 1}, "functions": [],
              "unchanged_functions": [], "unclassified_functions": [], "outside_changed": True,
              "outside_changes": changes, "outside_omitted": omitted} for path, status, changes in files]
    return {"schema_version": 1, "title": "t", "comparison": {"before": "a" * 40, "after": "b" * 40},
            "adapters": [], "configs": [], "warnings": list(warnings), "files": items, "functions": list(functions),
            "summary": {"changed": 0, "added": 0, "removed": 0, "unchanged": 0, "unclassified": 0, "units_total": 1,
                        "units_ok": 1, "units_failed": 0, "unsupported_files": 0, "outside_changed": len(items),
                        "outside_items": sum(len(f["outside_changes"]) + omitted for f in items)}}


def views(value):
    return comment_md.render_comment(value, URL), summary_md.render_summary(value), html.render(value)


def rows(body):
    return re.findall(r"(?m)^[-+ ] .*$", "\n".join(re.findall(r"(?s)`{3,}diff\n(.*?)\n`{3,}", body)))


def counted(body):
    """行、件数の行、順番の行、終わりの文から数えた、変更の件数。変更は "-" と "+" の2行で1件。"""
    lines = rows(body)
    both = sum(a.startswith("- ") and b.startswith("+ ") and "対" in a for a, b in zip(lines, lines[1:]))
    total = sum(line[0] in "+-" for line in lines) - both + sum("から移動" in line for line in lines)
    for line in lines:
        if "並び順が変わった: " in line:
            total += len(re.findall("、", line)) + 1
        total += sum(map(int, re.findall(r"^  ほか (\d+)件（|並び順が変わった.* ほか(\d+)件$", line) and [
            next(filter(None, re.search(r"^  ほか (\d+)件（|並び順が変わった.* ほか(\d+)件$", line).groups()))]))
    rest = re.findall(r"(?m)^長さの都合で、ほか (\d+)件|^行を並べていない変更 (\d+)件|^新規・削除した関数の宣言 (\d+)件", body)
    return total + sum(int(n) for found in rest for n in found if n)


def test_every_change_is_counted_once():
    random = Random(1)
    for _ in range(150):
        files = []
        for i in range(random.randint(1, 5)):
            changes = []
            for j in range(random.randint(1, 120)):
                op = random.choice(["added", "removed", "changed", "moved", "reordered"])
                pad = "x" * random.randint(1, 200)
                values = {"kind": random.choice(["variable", "import", "directive", "forward", "declaration"]),
                          "name": f"対{j}", "scope": random.choice(["", "a", "b"]), "doc": random.choice([None, "説明"])}
                if values["kind"] == "declaration" and op == "added":
                    values["function_id"] = "F001"
                texts = {"added": (None, pad), "removed": (pad, None)}.get(op, (f"対{pad}1", f"対{pad}2"))
                changes.append(change(op, *texts, **values))
            files.append((f"f{i}.h", random.choice(["modified", "added", "deleted", "renamed"]), changes))
        value = report(*files)
        value["functions"] = [{"id": "F001", "match": "added", "short_name": "f"}]
        for room in (1_000, 5_000, 12_000, 60_000):
            body = "\n".join(outside.markdown(value, str, room))
            assert counted(body) == value["summary"]["outside_items"]
            assert len(body) <= max(room, 3_000)


def test_a_constant_in_a_header_is_not_no_difference():
    value = report(("src/a.h", "modified", [change("changed", "int kSpeed = 1", "int kSpeed = 2", doc="速さ")]))
    comment, summary, page = views(value)
    for body in (comment, summary):
        assert "構造差分は 0件です。関数の外の変更が 1件あります。" in body and "### 関数の外の変更" in body
        assert rows(body) == ["  game", "- int kSpeed = 1", "+ int kSpeed = 2  // 速さ"]
        assert "**src/a.h**" in body and "関数の外の変更 1件" in body
    assert '<span class="out"><i>3</i>- int kSpeed = 1</span><span class="in"><i>3</i>+ int kSpeed = 2  // 速さ</span>' in page


def test_old_report_without_items_is_unchanged():
    value = report(("src/a.h", "modified", []))
    for key in ("outside_changes", "outside_omitted"):
        del value["files"][0][key]
    del value["summary"]["outside_items"]
    comment, summary, page = views(value)
    assert "解析した範囲の構造差分は 0件です。" in comment
    assert all("### 関数の外の変更" not in body for body in (comment, summary)) and "h-outside" not in page


def test_new_file_says_whether_everything_is_new():
    new = change("added", new="int a")
    moved = change("moved", "enum E", "enum E", kind="type", name="E")
    moved["before"]["path"] = "src/old.h"
    body = "\n".join(outside.markdown(report(("n.h", "added", [new]), ("m.h", "added", [new, moved])), str))
    assert "**n.h**（新規ファイル。関数の外の中身はすべて追加）" in body
    assert "**m.h**（新規ファイル。移動 1件を含む）" in body and "（old.h から移動）" in body
    gone = "\n".join(outside.markdown(report(("n.h", "deleted", [change("removed", "int a")])), str))
    assert "（削除したファイル。関数の外の中身はすべて削除）" in gone
    assert "すべて" not in "\n".join(outside.markdown(report(("n.h", "added", [new]), omitted=3), str))


def test_what_is_not_listed_is_counted():
    many = [change("added", new=f"int v{i} = {'9' * 90}", name=f"v{i}", scope=f"s{i // 30}") for i in range(900)]
    quiet = [change("added", new='#include "x.h"', kind="import", name='"x.h"', label="include")]
    unknown = [change("added", new="???", kind="other", name="", label="分類できないもの")]
    value = report(("a.h", "modified", many + quiet + unknown), omitted=7)
    body = "\n".join(outside.markdown(value, str))
    assert len(body) <= outside.MAX_LENGTH
    assert counted(body) == 902
    assert re.search(r"長さの都合で、ほか \d+件", body)
    assert 'include 追加 1。追加 "x.h"（a.h）' in body
    assert "分類できない変更が 1件" in body and "ほかに 7件あります" in body
    page = html.render(value)
    assert page.count('class="in"') == 902 and "ほかに 7件あります" in page


def test_one_scope_with_many_items_is_counted():
    many = [change("added", new=f"int v{i}") for i in range(outside.MAX_ROWS + 5)]
    body = "\n".join(outside.markdown(report(("a.h", "modified", many)), str))
    assert "  ほか 5件（変数 追加 5）" in body


def test_changed_quiet_kinds_and_directives_are_listed():
    value = report(("a.h", "modified", [
        change("changed", "namespace a", "inline namespace a", kind="namespace", name="a", label="名前空間"),
        change("added", new="#pragma pack(1)", kind="directive", name="", label="前処理の指示")]))
    assert rows("\n".join(outside.markdown(value, str))) == [
        "  game", "- namespace a", "+ inline namespace a", "+ #pragma pack(1)"]


def test_declarations_of_listed_functions_are_counted_only_when_listed():
    declaration = change("added", new="void f()", kind="declaration", name="f", function_id="F001")
    assert rows("\n".join(outside.markdown(report(("a.h", "modified", [declaration])), str))) == ["  game", "+ void f()"]
    value = report(("a.h", "modified", [declaration]))
    value["functions"] = [{"id": "F001", "match": "added", "short_name": "f"}]
    body = "\n".join(outside.markdown(value, str))
    assert "新規・削除した関数の宣言 1件" in body and not rows(body)


def test_differences_stay_visible():
    long = "int a[] = {" + "1, " * 90
    texts = [r.text for r in outside.change_rows(change("changed", long + "2}", long + "3}"))]
    assert texts[0].endswith("2}") and texts[1].endswith("3}")
    same = change("changed", long, long)
    assert "表示した範囲の外" in outside.change_rows(same)[-1].text
    access = change("changed", "int a", "int a")
    access["before"]["access"], access["after"]["access"] = "private", "public"
    assert [r.text for r in outside.change_rows(access)] == ["private: int a", "public: int a"]
    kind = change("changed", "X", "X")
    kind["before"]["label"] = "マクロ"
    assert [r.text for r in outside.change_rows(kind)] == ["［マクロ］X", "［変数］X"]


def test_reordered_are_named_and_counted():
    order = [change("reordered", f"E{i}", f"E{i}", kind="constant", name=f"E{i}") for i in range(10)]
    assert rows("\n".join(outside.markdown(report(("a.h", "modified", order)), str)))[1] == (
        "  並び順が変わった: E0、E1、E2、E3、E4、E5、E6、E7 ほか2件")


@pytest.mark.parametrize("text", ["```\n# 見出し", "````` x", "</pre><script>alert(1)</script>", "a\u202eb", "@someone #1"])
def test_hostile_text_stays_in_its_place(text):
    value = report((text, "modified", [change("changed", text, text + "2", name=text, doc=text, scope_doc=text, scope=text),
                                       change("added", new=text, kind="import", name=text, label=text)]))
    comment, summary, page = views(value)
    for body in (comment, summary):
        block = re.search(r"(?ms)^(`{3,})diff\n(.*?)\n\1$", body)
        assert block and all(line[:2] in ("+ ", "- ", "  ") for line in block[2].split("\n"))
        rest = body.replace(block[0], "")
        assert "<script" not in rest and "\u202e" not in body and "\n# 見出し" not in body
        assert not re.search(r"@someone", rest)
        assert "`" * (len(block[1])) not in block[2]
    assert "<script>alert" not in page and "\u202e" not in page.split('id="h-outside"')[1].split("</section>")[0]


def test_comment_stays_within_the_limit():
    files = [(f"f{i}.h", "modified", [change("changed", "x" * 300 + str(j), "y" * 300, doc="説" * 300, scope=f"s{j}")
                                      for j in range(30)]) for i in range(40)]
    warnings = [{"kind": "unit_failed", "path": "p" * 100 + str(i), "message": f"m{i}" * 20, "detail": "d" * 200} for i in range(300)]
    body = comment_md.render_comment(report(*files, warnings=warnings), URL)
    assert len(body) <= comment_md.MAX_LENGTH and "### 関数の外の変更" in body
    assert re.search(r"長さの都合で、ほか \d+件", body)


def test_removed_file_does_not_claim_everything_is_gone_when_something_moved_out():
    moved = change("moved", "struct In", "struct In", kind="type", name="In")
    moved["before"]["path"] = "src/old.h"
    value = report(("src/new.h", "modified", [moved]), ("src/old.h", "deleted", [change("removed", "int b")]))
    for body in views(value):
        assert "すべて削除" not in body and "（削除したファイル。ほかのファイルへの移動 1件を含む）" in body


def test_outermost_changes_are_not_shown_inside_the_previous_scope():
    value = report(("a.h", "modified", [change("changed", "int a = 1", "int a = 2"),
                                        change("added", new="#define X 1", kind="macro", name="X", scope="")]))
    comment, _, page = views(value)
    assert rows(comment) == ["  game", "- int a = 1", "+ int a = 2", "  （所属の記録なし）", "+ #define X 1"]
    assert "（所属の記録なし）" in page


def test_access_changed_by_a_move_is_shown():
    moved = change("moved", "struct In", "struct In", kind="type", name="In")
    moved["before"].update(path="old.h", access="private")
    moved["after"]["access"] = "public"
    for body in views(report(("new.h", "modified", [moved]))):
        assert "（old.h から移動。アクセス指定は private → public）" in body


def test_a_large_section_is_shortened_not_dropped():
    many = [change("changed", f"int v{i} = {'1' * 140}", f"int v{i} = {'2' * 140}", name=f"v{i}", doc="説" * 70)
            for i in range(40)]
    body = "\n".join(outside.markdown(report(("a.h", "modified", many)), str))
    shown = sum(r.startswith("+ ") for r in rows(body))
    assert len(body) <= outside.MAX_LENGTH and 5 <= shown < 40
    assert f"  ほか {40 - shown}件（変数 変更 {40 - shown}）" in body


def test_cut_text_keeps_the_name_and_blank_differences_are_said():
    text = "int member_10 = 1" + " + 1" * 60
    found = outside.change_rows(change("changed", text + " + 1", text + " + 2", name="member_10"))
    assert [r.text.split()[0] for r in found] == ["member_10", "member_10"]
    assert found[0].text.endswith("+ 1") and found[1].text.endswith("+ 2")
    blank = outside.change_rows(change("changed", 'char s[] = "a  b"', 'char s[] = "a b"', name="s"))
    assert "空白だけの違い" in blank[-1].text


def test_many_kinds_of_children_are_counted():
    kinds = [{"kind": "member", "label": "x" * 1000, "count": 1}] * 50
    line = outside.change_rows(change("added", new="struct T", kind="type", name="T", children=kinds))[0].text
    assert "ほか 30件" in line and len(line) < 1200
