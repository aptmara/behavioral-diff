"""「関数の外の変更」（型・メンバー・定数など）の一覧。消えた行と増えた行を、ファイルと型ごとに並べる。

report は信頼できない成果物から来るので、文字列はここで1行にし、見えない文字を文字番号にする。
Markdown や HTML に置くための変換は、それぞれの書き出し側で行う。
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter
from typing import NamedTuple

# 追加・削除だけなら、件数を書けば足りる種類
QUIET = frozenset({"import", "namespace", "using", "forward", "access"})
ORDER = {"changed": 0, "moved": 1, "removed": 2, "added": 3, "reordered": 4}
OPS = {"added": "追加", "removed": "削除", "changed": "変更", "moved": "移動", "reordered": "並び順の変更",
       "moved_out": "ほかのファイルへの移動"}
WORDS = {"added": ("新規ファイル", "added"), "deleted": ("削除したファイル", "removed")}  # 状態 -> (呼び方, 全体の操作)
TITLE = "関数の外の変更"
MAX_LENGTH = 12_000  # PR コメントで使う長さ
MAX_ROWS = 40  # 1つの型や名前空間に並べる件数
MAX_TEXT = 160
MAX_DOC = 70
MAX_NAMES = 8
MAX_KINDS = 20
MAX_WIDTH = 92  # 説明を同じ行に書く幅（全角は2）
BEFORE_CHANGE = 60
TOP = "（所属の記録なし）"  # 名前空間の外の項目と、所属を持たない行（前処理の指示、無効な部分）


class Row(NamedTuple):
    mark: str  # "+"、"-"、" "
    text: str
    line: int | None = None  # その版での行


class Section(NamedTuple):
    """1つのファイルの、1つの型や名前空間の中の変更。"""

    file: dict
    title: str
    changes: list


def plain(text) -> str:
    """1行にする。見えない文字は、文字番号で見えるようにする。"""
    text = " ".join(str(text).split())
    if text.isprintable():
        return text
    return "".join(f"〔U+{ord(c):04X}〕" if unicodedata.category(c)[0] == "C" else c for c in text)


def cut(text, limit: int) -> str:
    text = plain(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def base(path: str) -> str:
    return path.rpartition("/")[2]


def tally(changes: list) -> str:
    """種類と操作ごとの件数。"""
    counts = Counter((c["label"], c["op"]) for c in changes)
    labels: dict = {}
    for (label, op), count in counts.items():
        labels.setdefault(label, []).append(f"{OPS[op]} {count}")
    return "、".join(f"{cut(label, 40)} {'・'.join(values)}" for label, values in labels.items())


def _texts(change: dict, limit: int) -> tuple:
    """(変更前の文, 変更後の文)。長い文は、違う所が見えるように切る。"""
    old, new = (None if change[s] is None else plain(change[s]["text"]) for s in ("before", "after"))
    if change["op"] == "changed" and max(len(old), len(new)) > limit:
        same = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
        start = same - BEFORE_CHANGE if old != new and same > limit - BEFORE_CHANGE // 2 else 0
        if start:
            old, new = "…" + old[start:], "…" + new[start:]
    kinds = change["children"]
    kids = "、".join(f"{cut(k['label'], 40)} {k['count']}" for k in kinds[:MAX_KINDS])
    if len(kinds) > MAX_KINDS:
        kids += f"、ほか {sum(k['count'] for k in kinds[MAX_KINDS:])}件"
    name = cut(change["name"], 80)
    result = []
    for side, text in (("before", old), ("after", new)):
        if text is not None:
            text = text if len(text) <= limit else text[:limit - 1] + "…"
            if text.startswith("…") and name not in text:  # 前を切った文でも、何の変更か分かるようにする
                text = f"{name} {text}"
            text += f" {{ {kids} }}" if kids else ""
            if change["op"] == "changed" and change["before"]["access"] != change["after"]["access"]:
                text = f"{cut(change[side]['access'] or '指定なし', 20)}: {text}"
            if change["kind"] == "inactive" or (
                    change["op"] == "changed" and change["before"]["label"] != change["after"]["label"]):
                text = f"［{cut(change[side]['label'], 40)}］{text}"
        result.append(text)
    return tuple(result)


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in text)


def _origin(change: dict) -> str:
    """移動元。ファイルが同じなら、属していた名前。"""
    old, new = change["before"], change["after"]
    scope = plain(old.get("scope", change["scope"]))
    places = [cut(base(old["path"]), 80)] if old["path"] != new["path"] else []
    if scope != plain(new.get("scope", change["scope"])):
        places.append(cut(scope or "一番外側", 80))
    return " の ".join(places) or "別の場所"


def change_rows(change: dict, limit: int = MAX_TEXT, doc_limit: int = MAX_DOC) -> list:
    old, new = _texts(change, limit)
    doc = f"// {cut(change['doc'], doc_limit)}" if change["doc"] else ""
    if change["op"] == "moved":
        sides = [cut(change[s]["access"] or "指定なし", 20) for s in ("before", "after")]
        access = f"。アクセス指定は {sides[0]} → {sides[1]}" if sides[0] != sides[1] else ""
        return [Row(" ", f"{new}  {doc}".rstrip(), change["after"]["line"]),
                Row(" ", f"  （{_origin(change)} から移動{access}）")]
    rows = []
    last = old if new is None else new
    if doc and _width(last + doc) > MAX_WIDTH:
        rows.append(Row(" ", doc))
        doc = ""
    end = f"  {doc}" if doc else ""
    if old is not None:
        rows.append(Row("-", old + (end if new is None else ""), change["before"]["line"]))
    if new is not None:
        rows.append(Row("+", new + end, change["after"]["line"]))
    if old == new:
        spaces = change["before"]["text"] != change["after"]["text"]
        rows.append(Row(" ", "  （空白だけの違いです）" if spaces else "  （違いは、表示した範囲の外にあります）"))
    return rows


def section_rows(section: Section, limit: int | None = MAX_ROWS, text: int = MAX_TEXT, doc: int = MAX_DOC) -> list:
    """見出しの行と変更の行。limit 件を超えた分は件数にする。"""
    rows = [Row(" ", section.title)] if section.title else []
    order = [c for c in section.changes if c["op"] == "reordered"]
    others = [c for c in section.changes if c["op"] != "reordered"]
    for change in others[:limit]:
        rows += change_rows(change, text, doc)
    if limit is not None and len(others) > limit:
        rows.append(Row(" ", f"ほか {len(others) - limit}件（{tally(others[limit:])}）"))
    if order:
        shown = order if limit is None else order[:MAX_NAMES]
        names = "、".join(cut(c["name"] or c["after"]["text"], 60) for c in shown)
        rest = f" ほか{len(order) - len(shown)}件" if len(order) > len(shown) else ""
        rows.append(Row(" ", f"並び順が変わった: {names}{rest}"))
    return rows


def _moved_out(report: dict) -> Counter:
    """ほかのファイルへ移動した件数。移動は移動先のファイルにだけ入っている。"""
    return Counter(c["before"]["path"] for f in changed_files(report) for c in f.get("outside_changes", [])
                   if c["op"] == "moved" and c["before"]["path"] != f["path"])


def note(file: dict, moved: int = 0) -> str:
    """追加・削除したファイルの、中身の全部が追加（削除）か、ほかの変更を含むか。moved はほかのファイルへ移った件数。"""
    if file["status"] not in WORDS:
        return ""
    word, whole = WORDS[file["status"]]
    if file.get("outside_omitted"):
        return f"（{word}）"
    others = Counter(c["op"] for c in file["outside_changes"] if c["op"] != whole)
    if moved:
        others["moved_out"] = moved
    if others:
        return f"（{word}。{'・'.join(f'{OPS[op]} {n}件' for op, n in others.items())}を含む）"
    return f"（{word}。関数の外の中身はすべて{OPS[whole]}）"


def changed_files(report: dict) -> list:
    return [f for f in report.get("files") or [] if f.get("outside_changes") or f.get("outside_omitted")]


def _listed(report: dict) -> set:
    """新規・削除した関数の一覧にある関数の id。"""
    return {f["id"] for f in report["functions"] if f["match"] in ("added", "removed")}


def _is_quiet(file: dict, change: dict) -> bool:
    if change["kind"] == "directive":
        return file["status"] in WORDS and change["op"] == WORDS[file["status"]][1]
    return change["kind"] in QUIET and change["op"] != "changed"


def sections(file: dict, changes: list) -> list:
    groups: dict = {}
    for change in changes:
        groups.setdefault(change["scope"], []).append(change)
    result = []
    for scope, found in groups.items():
        doc = next((c["scope_doc"] for c in found if scope and c.get("scope_doc")), None)
        title = (cut(scope, MAX_TEXT) or (TOP if result else "")) + (f"  // {cut(doc, MAX_DOC)}" if doc else "")
        result.append(Section(file, title, found))
    return result


def _fenced(rows: list) -> list:
    lines = [f"{row.mark} {row.text}" for row in rows]
    longest = max((len(m[0]) for line in lines for m in re.finditer("`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}diff", *lines, fence, ""]


def markdown(report: dict, escape, room: int = MAX_LENGTH) -> list:
    """Markdown の行。escape は Markdown に置くための変換。room に入らない分は、件数を書く。"""
    files = changed_files(report)
    if not files:
        return []
    listed = _listed(report)
    quiet, same, waiting = [], 0, []
    for file in files:
        loud = []
        for change in file.get("outside_changes", []):
            if change["function_id"] in listed:
                same += 1
            elif _is_quiet(file, change):
                quiet.append((file, change))
            else:
                loud.append(change)
        if loud:
            waiting.append((file, loud))
    moved = _moved_out(report)
    waiting.sort(key=lambda w: (w[0]["status"] in WORDS, min(ORDER[c["op"]] for c in w[1])))  # 既存のファイルを先に
    out, left = [f"### {TITLE}", ""], []
    room -= 1_500  # 見出しと、終わりの件数の文
    for file, changes in waiting:
        head = f"**{escape(plain(file['path']))}**{note(file, moved[file['path']])}"
        rows, used = [], len(head) + 30
        for section in sections(file, changes):
            limit = MAX_ROWS
            while True:  # 入らなければ、入る件数まで減らす
                if room - used < 200:
                    break
                found = section_rows(section, limit)
                size = sum(map(len, _fenced(found))) + len(found) + 3
                if used + size <= room or limit == 1:
                    break
                limit = min(limit, len(section.changes)) * 4 // 5 or 1
            if room - used < 200 or used + size > room:
                left += section.changes
                continue
            used += size
            rows += found
        if rows:
            room -= used
            out += [head, "", *_fenced(rows)]
    if left:
        out += [f"長さの都合で、ほか {len(left)}件（{escape(tally(left))}）は、詳しいレポートにだけあります。", ""]
    if quiet:
        text = f"行を並べていない変更 {len(quiet)}件: {escape(tally([c for _, c in quiet]))}"
        if len(quiet) <= MAX_NAMES:
            names = "、".join(f"{OPS[c['op']]} {escape(cut(c['name'] or (c['after'] or c['before'])['text'], 80))}"
                             f"（{escape(cut(base(f['path']), 80))}）" for f, c in quiet)
            text += f"。{names}"
        out += [text, ""]
    if same:
        out += [f"新規・削除した関数の宣言 {same}件は、行を並べていません。", ""]
    unknown = sum(c["kind"] == "other" for f in files for c in f.get("outside_changes", []))
    if unknown:
        out += [f"種類を分類できない変更が {unknown}件あります（上の件数に含みます）。", ""]
    omitted = sum(int(f.get("outside_omitted", 0)) for f in files)
    if omitted:
        out += [f"件数が多く、内容を記録していない変更が、ほかに {omitted}件あります。", ""]
    return out


def page(report: dict) -> str:
    """HTML の一覧。すべての変更を並べる。"""
    def e(text) -> str:
        return html.escape(str(text), quote=True)

    files = changed_files(report)
    if not files:
        return ""
    ids = {f["id"] for f in report["functions"]}
    out, moved = [], _moved_out(report)
    for file in files:
        rows = []
        for section in sections(file, file.get("outside_changes", [])):
            rows += section_rows(section, None, 10_000, 1_000)
        lines = "".join(f'<span class="{ {"+": "in", "-": "out"}.get(r.mark, "") }"><i>{e("" if r.line is None else r.line)}</i>{r.mark} {e(r.text)}</span>'
                        for r in rows)
        links = list(dict.fromkeys(c["function_id"] for c in file.get("outside_changes", []) if c["function_id"] in ids))
        names = {f["id"]: f["short_name"] for f in report["functions"]}
        seen = ('<p class="sub">宣言が追加・削除された関数: ' + "、".join(
            f'<a href="#{e(i)}">{e(plain(names[i]))}</a>' for i in links) + "</p>") if links else ""
        omitted = int(file.get("outside_omitted", 0))
        rest = f'<p class="sub">件数が多く、内容を記録していない変更が、ほかに {omitted}件あります。</p>' if omitted else ""
        out.append(f'<h3>{e(plain(file["path"]))}<small>{e(note(file, moved[file['path']]))}</small></h3><pre class="lines">{lines}</pre>{seen}{rest}')
    changes = [c for f in files for c in f.get("outside_changes", [])]
    return (f'<section aria-labelledby="h-outside"><h2 id="h-outside">{TITLE}</h2>'
            f'<p class="note">{e(tally(changes))}。左の数字は行番号（赤は変更前、ほかは変更後）。</p>{"".join(out)}</section>')
