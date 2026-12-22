"""「変更の流れ」の図（PR コメント）。1つの変更を、呼び出し元、関数、くり返し・条件、変更前と変更後の順の1枚にする。

材料は report.json の flow と context だけで、ソースは読まない。どちらも信頼できない入力なので、
型・長さ・件数を確かめ、ラベルはすべてエスケープする。壊れていたら図を出さない（None）。
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import NamedTuple

from ..core.context import flat, node_at, units as split_units
from ..core.labels import cut, short, strip_namespaces
from .flowchart import TRUNCATED_NOTE, truncated_same
from .mermaid import SHAPES, _label, _lines
from .summary_md import comment_text

MAX_CHARTS = 6
MAX_LENGTH = 45_000  # 図と添え書きの合計
MAX_PLACES = 6  # 1枚に描く変更の数
MAX_UNITS = 20_000
MAX_LIST = 5_000  # context の一覧（呼び出し元など）の長さ
MAX_STEPS = 60  # くり返し・条件の入れ子
MAX_STRING = 500
MAX_TEXT = 300  # flow の文は、読む時点でこの長さに切る
MAX_PRE = 2  # 変わっていない条件を赤・緑の箱に入れるのは、この行数まで
MAX_KINDS = 4  # 「図にしていないもの」に並べる種類の数
MAX_MISSES = 20  # 長さに収まらず図にできないのがこれだけ続いたら、残りは件数にする
HIDDEN_NOTE = "（省略しているため、違いはここに表示できません）"
MAX_NAMES = 6  # 添え書きに並べる名前の数
MAX_DEPTH = 5  # 呼び出し元をたどる段数
MAX_MERGED = 7  # まとめた1つの箱の行数
WRAP = 188  # 箱の中の文を折り返す幅
BUTTONS = {3: 3, 4: 5, 5: 6, 6: 8}  # 図の列の数ごとの、GitHub の拡大・移動ボタンを避ける余白の行数。2列以下は重ならない
NUMBERS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
LEGEND = "🟥 変更前　🟩 変更後　↻ くり返し"
INIT = ('%%{init: {"flowchart": {"wrappingWidth": 420, "nodeSpacing": 16, "rankSpacing": 22, "padding": 8, '
        '"curve": "linear"}}}%%')
STYLES = {"plain": "fill:#ffffff,stroke:#afb8c1,color:#1f2328",
          "removed": "fill:#ffebe9,stroke:#ff8182,color:#1f2328",
          "added": "fill:#dafbe1,stroke:#4ac26b,color:#1f2328"}
WORD = re.compile(r'"(?:\\.|[^"\\])*"|([A-Za-z_]\w*)')
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\w+|\s+|.')
ENDS = ("関数の終わり", "return")
IGNORED_LINKS = frozenset("auto const return static_cast double size_t float nullptr true false".split())


class Result(NamedTuple):
    lines: list  # コメントに入れる行
    drawn: int  # 図に描いた変更の数
    written: int  # 図にせず件数を書いた変更の数


# ---- 入力を確かめて読む ----------------------------------------------------

def _need(ok: bool) -> None:
    if not ok:
        raise ValueError("context")


def _string(value, optional: bool = False):
    if value is None and optional:
        return None
    _need(isinstance(value, str))
    return value if len(value) <= MAX_STRING else value[:MAX_STRING - 1] + "…"


def _list(value, limit: int = MAX_LIST) -> list:
    _need(isinstance(value, list) and len(value) <= limit)
    return value


def _strings(value) -> list:
    return [_string(v) for v in _list(value)]


def _dict(value) -> dict:
    _need(isinstance(value, dict))
    return value


def _steps(value) -> list:
    return [{"kind": _string(s["kind"]), "text": _string(s["text"]), "doc": _string(s.get("doc"), True),
             "count": _string(s.get("count"), True)} for s in map(_dict, _list(value, MAX_STEPS))]


def _function_info(value: dict) -> dict:
    """context の関数の説明と呼び出し元。callers の None は「特定できない」。"""
    callers = value.get("callers")
    if callers is not None:
        callers = [{"name": _string(s.get("name"), True), "path": _string(s["path"]), "chain": _steps(s["chain"]),
                    "test": s.get("test") is True} for s in map(_dict, _list(callers))]
    unresolved = value.get("callers_unresolved", 0)
    _need(type(unresolved) is int and 0 <= unresolved < 10 ** 9)
    return {"doc": _string(value.get("doc"), True), "callers": callers, "unresolved": unresolved,
            "undocumented": value.get("undocumented") is True}


def _change_info(value: dict) -> dict:
    return {"chain": _steps(value.get("chain", [])), "docs": _strings(value.get("docs", [])),
            "undocumented": _strings(value.get("undocumented", [])), "next": _string(value.get("next"), True),
            "guard": _string(value.get("guard"), True)}


class Side:
    """1つの版の context。"""

    def __init__(self, value: dict):
        functions = _dict(value.get("functions", {}))
        self.functions = {k: _function_info(_dict(v)) for k, v in functions.items()}
        self.changes = {k: {u: _change_info(_dict(c)) for u, c in _dict(v.get("changes", {})).items()}
                        for k, v in functions.items()}
        self.outer = {k: _function_info(_dict(v)) for k, v in _dict(value.get("outer", {})).items()}
        self.types = {}
        for name, entry in _dict(value.get("types", {})).items():
            members = _dict(entry).get("members")
            self.types[name] = {"doc": _string(entry.get("doc"), True),
                                "members": None if members is None else _strings(members)}
        self.present = set(_strings(value.get("present", [])))
        self.single = set(_strings(value.get("single", [])))  # 定義が1つだけの名前


@dataclass(eq=False)
class Unit:
    """1か所の変更。before と after は flow の節。"""

    function: dict
    id: str
    kind: str  # edit、added、removed、same、guard、order
    before: list
    after: list
    cache: dict = field(default_factory=dict)

    @property
    def side(self) -> str:
        return "after" if self.after else "before"

    def words(self, side: str) -> set:
        """その版の節に出る名前。「変更」の節は、どちらの版でも変更後の文を見る（まとめ方の基準）。"""
        if side not in self.cache:
            self.cache[side] = {w for n in flat(getattr(self, side)) for w in WORD.findall(text_of(n, "after")) if w}
        return self.cache[side]

    def size(self) -> int:
        return sum(1 for _ in flat(self.before)) + sum(1 for _ in flat(self.after))

    def line(self) -> int:
        return min((n.get(self.side) or n["after"] or n["before"])["line"] for n in flat(getattr(self, self.side)))


def text_of(n: dict, side: str) -> str:
    text = str((n.get(side) or n.get("after") or n.get("before"))["text"])
    text = " ".join(text[:MAX_TEXT * 2].split())
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"


def scope_name(function: dict) -> str:
    """図に出す関数の名前。名前空間（小文字で始まる）は省く。"""
    parts = [p for p in re.split(r"::(?![^<(]*[>)])", function["short_name"]) if p]
    return parts[-1] if len(parts) < 2 or parts[-2][:1].islower() else "::".join(parts[-2:])


def bare(name: str) -> str:
    return re.split(r"::(?![^<(]*[>)])", name)[-1].split("(")[0]


class Model:
    def __init__(self, report: dict):
        context = _dict(report["context"])
        functions = {f["id"]: f for f in report["functions"]}
        self.functions = report["functions"]
        self.sides = {side: Side(_dict(context[side])) for side in ("before", "after")}
        # 単位は flow から作り直せる。合わなければ、欠けや偽りのある context
        expected = []
        for f in self.functions:
            if f["match"] not in ("added", "removed"):
                for unit in split_units(f["flow"]):
                    expected.append({"id": f"U{len(expected) + 1}", "function": f["id"], **unit})
                    _need(len(expected) <= MAX_UNITS)
        _need(context["units"] == expected)
        self.ids: dict = {}  # 図に出す関数の名前 -> その名前の関数の id
        for f in self.functions:
            self.ids.setdefault(scope_name(f), []).append(f["id"])
        self.units = []
        for item in _list(context["units"], MAX_UNITS):
            function = functions[_dict(item)["function"]]
            nodes = {side: [node_at(function["flow"], _path(p)) for p in _list(item[side])]
                     for side in ("before", "after")}
            _need(nodes["before"] or nodes["after"])
            _need(all(n.get(side) for side, found in nodes.items() for n in found))
            self.units.append(Unit(function, _string(item["id"]), _string(item["kind"]), **nodes))
        self.added = {bare(f["short_name"]): f for f in self.functions if f["match"] == "added"}
        self.news = {bare(f["short_name"]) for f in self.functions if f["match"] in ("added", "removed")}

    def change(self, unit: Unit, side: str):
        return self.sides[side].changes.get(unit.function["id"], {}).get(unit.id)

    def guard(self, unit: Unit):
        """なくなった処理が、変更後に #if つきで残っていれば、その条件。"""
        if unit.after or not unit.before:
            return None
        info = self.change(unit, "after")
        return info and info["guard"]


def _path(value) -> list:
    path = _list(value, MAX_STEPS * 4)
    _need(path and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in path))
    return path


# ---- 変更をまとめる ---------------------------------------------------------

def _swap(unit: Unit):
    """1つの文どうしの置き換えなら、違う部分の (旧, 新)。"""
    if unit.kind != "edit" or len(unit.before) != 1 or len(unit.after) != 1 or (
            unit.before[0].get("children") and unit.before[0] is not unit.after[0]):
        return None
    old, new = (re.findall(r'"(?:\\.|[^"\\])*"|\w+(?:::\w+)*|\s+|.', text_of(n[0], side))
                for n, side in ((unit.before, "before"), (unit.after, "after")))
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    x, y = "".join(old[head:len(old) - tail]).strip(), "".join(new[head:len(new) - tail]).strip()
    return (x, y) if x and y and len(x) < 40 and len(y) < 40 and re.search(r"\w", x + y) else None


def _plain(unit: Unit) -> bool:
    """1か所だけの変更として並べてよい、小さな変更。"""
    return (unit.kind != "guard" and len(unit.before) <= 2 and len(unit.after) <= 2
            and not any(n.get("children") and n["op"] != "changed" for n in unit.before + unit.after))


class _Union:
    def __init__(self, size: int):
        self.parent = list(range(size))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, members: list) -> None:
        for other in members[1:]:
            self.parent[self.find(other)] = self.find(members[0])

    def components(self) -> list:
        found: dict = {}
        for i in range(len(self.parent)):
            found.setdefault(self.find(i), []).append(i)
        return list(found.values())


def groups(units: list, news: set) -> list:
    """同じ変更のまとまり (種類, 名前, 単位)。種類は link、swap、guard、small、same。"""
    same: dict = {}
    for unit in units:
        if unit.kind == "same":
            macro = re.match(r"[A-Z][A-Z0-9_]+(?=\()", text_of(unit.after[0], "after"))
            same.setdefault(macro[0] if macro else "", []).append(unit)
    guards: dict = {}
    for unit in units:
        if unit.kind == "guard":
            first = (unit.after or unit.before)[0]
            guards.setdefault((bool(unit.after), text_of(first, "after" if unit.after else "before")), []).append(unit)
    orders: dict = {}
    for unit in units:
        if unit.kind == "order":
            orders.setdefault(unit.function["id"], []).append(unit)
    rest = [u for u in units if u.kind not in ("same", "guard", "order")]
    for key, found in list(guards.items()):
        if len(found) < 2:
            rest += found
            del guards[key]
    swaps: dict = {}
    for unit in rest:
        if found := _swap(unit):
            swaps.setdefault(found, []).append(unit)
    swaps = {key: found for key, found in swaps.items() if len(found) > 1}
    swapped = {u for found in swaps.values() for u in found}
    rest = [u for u in rest if u not in swapped]

    old = set().union(*(u.words("before") for u in rest), set())
    new = set().union(*(u.words("after") for u in rest), set())
    names: dict = {}  # このPRで現れた・消えた名前 -> その名前を持つ単位
    for i, unit in enumerate(rest):
        for word in (unit.words("after") - old) | (unit.words("before") - new):
            if len(word) > 3:
                names.setdefault(word, []).append(i)
    unchanged: dict = {}  # その関数の変わっていない文にも出る名前は、つながりの手がかりにしない
    for unit in rest:
        key = id(unit.function)
        if key not in unchanged:
            unchanged[key] = {w for n in flat(unit.function["flow"]) if n["op"] == "same"
                              for w in WORD.findall(text_of(n, "after")) if w}
    links = {w: v for w, v in names.items() if len(v) > 1 and w not in IGNORED_LINKS
             and not any(w in unchanged[id(rest[i].function)] for i in v)}
    union = _Union(len(rest))
    for members in links.values():
        union.join(members)
    owned: dict = {}  # まとまりの代表 -> その中の手がかりの名前
    for w, x in links.items():
        owned.setdefault(union.find(x[0]), []).append(w)

    out = []
    for members in union.components():
        found = [rest[i] for i in members]
        weight = {w: len({rest[i].function["id"] for i in links[w]}) * 100 + len(links[w])
                  for w in owned.get(union.find(members[0]), ())}
        # 名前は、このPRで増減した関数、変数、型の順に選ぶ
        rank = lambda w: (w in news, not w[0].isupper() or "_" in w, weight[w])
        out.append(("link", max(weight, key=rank) if weight else "", found))
    small = [g for g in out if not g[1] and all(map(_plain, g[2]))]
    out = [g for g in out if g not in small]
    out += [("swap", key, found) for key, found in swaps.items()]
    out += [("guard", key[1], found) for key, found in guards.items()]
    out += [("order", "", found) for found in orders.values()]
    out.sort(key=lambda g: -_functions(g[2]) * 10 - sum(u.size() for u in g[2]) / 10)
    if small:
        out.append(("small", "", [u for g in small for u in g[2]]))
    return out + [("same", key, found) for key, found in same.items()]


def join_groups(grouped: list, present: dict) -> tuple[list, list]:
    """このPRで初めて現れた（消えた）名前を共有する変更を、関数をまたいで1つにする。

    戻り値は (複数の関数のまとまり, 1つの関数だけの単位)。「書き方は同じ」は含めない。
    """
    units: list = []
    base: dict = {}
    labels: dict = {}
    for number, (kind, name, found) in enumerate(grouped):
        if kind == "same":
            continue
        for unit in found:
            base.setdefault(number if kind != "small" else ("small", len(units)), []).append(len(units))
            labels[len(units)] = (kind, name)
            units.append(unit)
    union = _Union(len(units))
    for members in base.values():
        union.join(members)
    fresh = present["before"] ^ present["after"]  # 変更した関数全体で、片方の版にだけある名前
    names: dict = {}
    for i, unit in enumerate(units):
        for word in (unit.words("before") | unit.words("after")) & fresh:
            if len(word) > 3:
                names.setdefault(word, []).append(i)
    for members in names.values():
        union.join(members)
    big, one = [], []
    for members in union.components():
        found = [units[i] for i in members]
        if _functions(found) < 2:
            one += found
            continue
        counted = Counter(labels[i] for i in members if labels[i][0] != "small")
        if counted:
            kind, name = counted.most_common(1)[0][0]
        else:
            inside = set(members)
            shared: Counter = Counter()
            for i in members:
                for word in (units[i].words("before") | units[i].words("after")) & fresh:
                    if len(word) > 3:
                        shared[word] += 1
            kind, name = "link", max(sorted(shared), key=lambda w: (shared[w], len(w)), default="")
        big.append((kind, name, found))
    big.sort(key=lambda g: -_functions(g[2]))
    return big, one


def _functions(units: list) -> int:
    return len({u.function["id"] for u in units})


# ---- 題 ---------------------------------------------------------------------

def _code(text: str, limit: int = 60) -> str:
    return f"<code>{comment_text(text, limit)}</code>"


def _title(kind: str, name, units: list) -> str:
    if kind == "order":
        return f"{_code(short(text_of(units[0].after[0], 'after')), 40)} の順序が変わった"
    added, removed = any(u.after for u in units), any(u.before for u in units)
    if kind == "swap":
        return f"変更 {_code(name[0], 24)} → {_code(name[1], 24)}"
    if kind == "guard":
        return f"{'🟩 追加' if units[0].after else '🟥 削除'} {_code(name, 24)} なら終わる"
    if name:
        removed = any(name in u.words("before") for u in units)
        added = any(name in u.words("after") for u in units)
        verb = "🟩 追加" if added and not removed else "🟥 削除" if removed and not added else "変更"
        return f"{verb} {_code(name, 34)}"
    first = next(iter(flat(units[0].after or units[0].before)))
    text = text_of(first, "after")
    condition = first["kind"] == "condition"
    verb = "変更" if added and removed and not condition else "🟩 追加" if added else "🟥 削除"
    return f"{verb} {_code(text if condition else short(text), 40)}"


def _heading(model: Model, kind: str, name, units: list) -> str:
    guards = Counter(g for u in units if (g := model.guard(u)))
    if guards:
        condition, count = guards.most_common(1)[0]
        if count == len(units):  # 1か所でも違えば、全体がそのビルドだけとは言えない
            return f"{_code(condition, 40)} のビルドでだけ動くようになった処理"
        return f"{_code(condition, 40)} のビルドだけに囲まれた処理（{count}か所）と、ほかの変更（{len(units) - count}か所）"
    if kind == "function":
        return f"{_code(name, 40)} の変更"
    return _title(kind, name, units)


def _same_title(name: str) -> str:
    return f"{_code(name)} の書き方は同じで、マクロの中身が変わった処理" if name \
        else "書き方は同じで、使っている型や呼び先が変わった処理"


# ---- 箱の中の文 -------------------------------------------------------------

def _differing(before: str, after: str) -> tuple[str, str]:
    """2つの文の違う部分の (旧, 新)。見つからなければ空。"""
    cut_short = before.endswith("…") or after.endswith("…")
    old, new = (TOKEN.findall(re.sub(r"\w*…$", "", t)) for t in (before, after))
    left, right = [], []
    codes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    if codes and codes[-1][0] != "equal" and len(codes) > 2 and cut_short:
        codes = codes[:-1]  # 途中で切れた文の、切れ目の違いは変更ではない
    for op, i, j, k, m in codes:
        if op != "equal":
            left.append("".join(old[i:j]).strip(" ,"))
            right.append("".join(new[k:m]).strip(" ,"))
    return tuple(cut("、".join(z for z in side if z), 18).strip("、") for side in (left, right))


def _two(before: str, after: str) -> tuple[list, list]:
    """1文どうしの変更。短くすると同じになるなら、違う部分も出す。"""
    x, y = short(before, 34), short(after, 34)
    if x != y:
        return [x], [y]
    left, right = _differing(before, after)
    left, right = left and left + ("" if right else " を渡す"), right and right + ("" if left else " を渡す")
    return [z for z in (x, left) if z], [z for z in (x, right) if z]


def _distinct(unit: Unit, old: list, new: list) -> tuple[list, list]:
    """赤と緑が同じ表示になるときは、違う部分を足す。それでも同じなら、見えないことを書く。"""
    if old != new or not old:
        return old, new
    texts = [[text_of(n, side) for n in flat(getattr(unit, side))] for side in ("before", "after")]
    for before, after in zip(*texts):
        if before != after:
            left, right = _differing(before, after)
            if left != right:
                return old + [left and f"違う部分: {left}" or "（この部分はない）"], \
                    new + [right and f"違う部分: {right}" or "（この部分はない）"]
            break
    truncated = any(truncated_same(b, a) or b.endswith("…") and a.endswith("…") for b, a in zip(*texts))
    note = TRUNCATED_NOTE if truncated else HIDDEN_NOTE
    return old + [note], new + [note]


def _says(nodes: list, side: str, name: str) -> list:
    """変わった処理を2つまで。題の名前が出る文と、条件とくり返しを先に選ぶ。"""
    found = []
    for n in flat(nodes):
        text = text_of(n, side)
        compound = n["kind"] in ("condition", "loop")
        shown = cut(strip_namespaces(text), 46) + (" なら" if n["kind"] == "condition" else "") if compound \
            else short(text, 34, name)
        found.append((bool(name) and name in text, compound, shown))
    picked = sorted(sorted(range(len(found)), key=lambda i: (not found[i][0], not found[i][1], i))[:2])
    more = [f"ほか {len(found) - 2}文"] if len(found) > 2 else []
    return [found[i][2] for i in picked] + more


def _grown(model: Model, line: str) -> list:
    """「X を追加」の X の型に、このPRで増えた・減った項目。"""
    described = line.removesuffix(" を追加")
    names = [name for name, t in model.sides["after"].types.items() if t["doc"] == described]
    if described == line or len(names) != 1:
        return []
    old = model.sides["before"].types.get(names[0], {}).get("members")
    new = model.sides["after"].types[names[0]]["members"]
    if old is None or new is None:
        return []
    out = []
    for title, found in (("増えた項目", [m for m in new if m not in old]),
                         ("なくなった項目", [m for m in old if m not in new])):
        if found:
            more = f" ほか{len(found) - 4}個" if len(found) > 4 else ""
            out.append(f"{title}: " + "、".join(found[:4]) + more)
    return out


def _new_function(model: Model, name: str) -> str:
    function = model.added[name]
    side = model.sides["after"]
    doc = side.functions.get(function["id"], {}).get("doc")
    if not doc:
        returned = reversed(re.findall(r"\w+", function.get("after_returns") or ""))
        described = next((side.types[w]["doc"] for w in returned if side.types.get(w, {}).get("doc")), None)
        doc = f"{described} を作る" if described else ""
    loops = any(n["kind"] == "loop" or "Each(" in text_of(n, "after") for n in flat(function["flow"]))
    note = f"（{doc}）" if doc else ""
    return f"{name} は新しい関数{note}、中のくり返し{'あり' if loops else 'なし'}"


# ---- 1枚の図 ----------------------------------------------------------------

def _bold(text: str) -> tuple:
    return text, True


def _plain_line(text: str) -> tuple:
    return text, False


@dataclass(eq=False)
class Node:
    kind: str  # root、fn、loop、if、chg
    lines: list = field(default_factory=list)
    kids: dict = field(default_factory=dict)
    line: int = 10 ** 12
    before: list = field(default_factory=list)  # 以下は kind が chg のとき
    after: list = field(default_factory=list)
    guard: str | None = None
    next: str = "関数の終わり"
    loops: list = field(default_factory=list)
    new: list = field(default_factory=list)  # このPRで増えた関数の名前
    pre: list = field(default_factory=list)  # まとめた くり返し・条件
    shared: bool = False
    key: tuple = ()  # 省略する前の文。表示が同じでも、文が違えば別の変更


class Chart:
    def __init__(self):
        self.lines: list = []
        self.classes: dict = {}
        self.count = 0
        self.seen: dict = {}
        self.links: list = []

    def box(self, lines: list, css: str) -> str:
        self.count += 1
        name = f"n{self.count}"
        shown = []
        for text, strong in lines:
            wrapped = "<br>".join(_label([part]) for part in _lines(text, WRAP))
            shown.append(f"<b>{wrapped}</b>" if strong else wrapped)
        opening, closing = SHAPES["box"]
        self.lines.append(f'{name}{opening}"{"<br>".join(shown)}"{closing}')
        self.classes.setdefault(css, []).append(name)
        return name

    def link(self, a, b: str) -> None:
        if a and (a, b) not in self.seen:
            self.seen[a, b] = True
            self.links.append((a, b))
            self.lines.append(f"{a} --> {b}")

    def once(self, key, lines: list, css: str) -> str:
        if key not in self.seen:
            self.seen[key] = self.box(lines, css)
        return self.seen[key]

    def _space(self) -> list:
        """右下に重なるボタンで箱が隠れないよう、いちばん右の列の最後に、見えない箱を置く。"""
        column = {f"n{i}": 1 for i in range(1, self.count + 1)}
        for _ in range(self.count):  # 循環があっても、箱の数だけで止まる
            before = dict(column)
            for a, b in self.links:
                column[b] = max(column[b], min(column[a] + 1, self.count))
            if column == before:
                break
        width = max(column.values(), default=0)
        rows = BUTTONS.get(min(width, max(BUTTONS)), 0)
        parents = [a for a, b in self.links if column[b] == width]
        if not rows or not parents:
            return []
        return [f'space["{"<br>".join(["#160;"] * rows)}"]', f"{parents[-1]} ~~~ space",
                "style space fill:none,stroke:none"]

    def text(self) -> str:
        used = [f"classDef {css} {STYLES[css]}" for css in self.classes]
        marks = [f"class {','.join(names)} {css}" for css, names in self.classes.items()]
        return "\n".join(["```mermaid", INIT, "flowchart LR", *self.lines, *self._space(), *used, *marks, "```"])


class Story:
    """1枚の図を作る。units は描く順に並べ、MAX_PLACES か所まで描く。"""

    def __init__(self, model: Model, units: list, name: str):
        self.model, self.name = model, name
        self.mine = {u.function["id"] for u in units}
        self.lost: set = set()  # 呼び出し元を特定できない関数
        self.undocumented: list = []
        order = sorted(units, key=lambda u: (not (name and name in u.words("before") | u.words("after")), -u.size()))
        first, rest, seen = [], [], set()
        for unit in order:
            (rest if unit.function["id"] in seen else first).append(unit)
            seen.add(unit.function["id"])
        self.taken = (first + rest)[:MAX_PLACES]
        self.left = (first + rest)[MAX_PLACES:]

    def _info(self, side: str, name: str, ident) -> dict:
        context = self.model.sides[side]
        found = context.functions.get(ident) if ident else context.outer.get(name)
        return found or {"doc": None, "callers": [], "unresolved": 0, "undocumented": False}

    def _steps(self, path: str, chain: list) -> list:
        out = []
        for step in chain:
            lines = [_bold(step["doc"])] if step["doc"] else []
            lines.append(_plain_line(("↻ " if step["kind"] == "loop" else "") + cut(step["text"], 46)))
            kind = "loop" if step["kind"] == "loop" else "if"
            out.append(((kind, path, step["text"]), kind, lines, step["count"]))
        return out

    def _route(self, side: str, full: str, ident, info: dict, depth: int = 0, seen: tuple = ()) -> list:
        """入口からこの関数までの道。要素は (まとめる鍵, 種類, 行, くり返す数)。ident は変更した関数の id。"""
        lines = [_bold(cut(info["doc"], 40))] if info["doc"] else []
        lines.append(_plain_line(cut(full, 36)))
        me = (("fn", ident or full), "fn", lines, None)
        if info["undocumented"]:
            self.undocumented.append(full)
        if info["callers"] is None:
            self.lost.add(full)
            if info["unresolved"]:
                lines.append(_plain_line(f"呼び出し元を特定できない呼び出し {info['unresolved']}か所"))
            return [me]
        sites = [s for s in info["callers"] if s["name"] != full]
        unknown = info["unresolved"]
        who = list(dict.fromkeys(s["name"] or s["path"].rsplit("/", 1)[-1] for s in sites))
        if not who:
            if unknown:
                lines.append(_plain_line(f"呼び出し元を特定できない呼び出し {unknown}か所"))
            return [me]
        main = [s for s in sites if not s["test"]] or sites  # 入口は本番のコードから選ぶ
        # 同じ名前の変更した関数が2つ以上なら、どれか決められないので、たどらない
        known = [s for s in main if len(self.model.ids.get(s["name"], ())) <= 1]
        changed = next((s for s in known if self.mine.intersection(self.model.ids.get(s["name"], ()))), None)
        single = len({s["name"] or s["path"] for s in main}) == 1
        pick = changed or (known[0] if known and single and known[0]["name"] and depth < 2 else None)
        if pick and pick["name"] not in seen and depth < MAX_DEPTH:
            if len(sites) > 1:
                lines.append(_plain_line(f"ほか{len(sites) - 1}か所からも呼ばれる"))
            if unknown:
                lines.append(_plain_line(f"ほか特定できない {unknown}か所"))
            caller = pick["name"]
            found = self.model.ids.get(caller, [None])[0]
            return (self._route(side, caller, found, self._info(side, caller, found), depth + 1, (*seen, full))
                    + self._steps(pick["path"], pick["chain"]) + [me])
        who = list(dict.fromkeys([s["name"] or s["path"].rsplit("/", 1)[-1] for s in main] + who))
        names = [cut("::".join(x.split("::")[-2:]), 34) for x in who[:2]]
        if len(who) > 2:
            names.append(f"ほか{len(who) - 2}関数")
        lines.append(_plain_line("呼び出し元: " + "、".join(names)))
        if unknown:
            lines.append(_plain_line(f"ほか特定できない {unknown}か所"))
        return [me]

    def _leaf(self, unit: Unit, loops: list) -> Node:
        model, side = self.model, unit.side
        if len(unit.before) == len(unit.after) == 1 and not (
                unit.before[0].get("children") and unit.before[0] is not unit.after[0]):
            old, new = _two(text_of(unit.before[0], "before"), text_of(unit.after[0], "after"))
        else:
            old, new = _says(unit.before, "before", self.name), _says(unit.after, "after", self.name)
        if unit.kind == "edit":
            old, new = _distinct(unit, old, new)
        described = {}
        for version, lines in (("before", old), ("after", new)):
            info = model.change(unit, version) if getattr(unit, version) else None
            docs = info["docs"] if info else []
            self.undocumented += info["undocumented"] if info else []
            found = docs[:2]
            if len(docs) > 2:
                found[-1] = docs[1] + " など"
            if found and len(lines) > 2 and lines[-1].startswith("ほか"):
                count = int(re.search(r"\d+", lines[-1])[0])
                lines[1:] = [f"ほか {count + 1}文"]
            described[version] = found
        described["after"] = [x for d in described["after"] for x in (d, *_grown(model, d))]
        if unit.kind == "order":
            described = {"before": [], "after": []}
            old, new = ["順序が変わる前", *old], ["順序が変わった後", *new]
        if old:
            old = [_bold(x) for x in described["before"]] + [_plain_line(x) for x in old]
        if new:
            new = [_bold(x) for x in described["after"]] + [_plain_line(x) for x in new]
        info = model.change(unit, side)
        used = sorted(n for n in unit.words("after") if n in model.added and n in model.sides["after"].single)
        node = Node("chg", before=old, after=new, guard=model.guard(unit), loops=loops, new=used,
                    next=(info and info["next"]) or "関数の終わり", line=unit.line())
        node.key = tuple(tuple(text_of(n, side) for n in flat(getattr(unit, side))) for side in ("before", "after"))
        if unit.kind == "order":  # 前後それぞれの次の文が、順序の違いを示す
            for version, lines in (("before", node.before), ("after", node.after)):
                found = model.change(unit, version)
                if found and found["next"] and found["next"] not in ENDS:
                    lines.append(_plain_line("そのあと: " + found["next"].removeprefix("// ")))
            node.next = "関数の終わり"
        return node

    def _tree(self) -> Node:
        built = []
        for unit in self.taken:
            side, path = unit.side, unit.function[unit.side]["path"]
            full = scope_name(unit.function)
            info = self.model.change(unit, side)
            ident = unit.function["id"]
            route = self._route(side, full, ident, self._info(side, full, ident)) \
                + self._steps(path, info["chain"] if info else [])
            built.append((path, unit.line(), unit, route))
        root = Node("root")
        for _, line, unit, route in sorted(built, key=lambda b: (b[0], b[1])):
            current, loops = root, []
            for key, kind, lines, count in route:
                if kind == "loop" and count:
                    loops.append(count)
                current = current.kids.setdefault(key, Node(kind, list(lines)))
                current.line = min(current.line, line)
            current.kids[("chg", unit)] = self._leaf(unit, loops)
        return root

    def draw(self) -> str:
        root = self._tree()
        leaves = []

        def walk(n: Node) -> None:
            for kid in n.kids.values():
                leaves.append(kid) if kid.kind == "chg" else walk(kid)

        walk(root)
        same = Counter((tuple(k.before), tuple(k.after), k.key) for k in leaves if not k.guard)
        for leaf in leaves:
            leaf.shared = not leaf.guard and same[tuple(leaf.before), tuple(leaf.after), leaf.key] > 1
        _pack(root)
        chart = Chart()
        self._paint(chart, root, None, set())
        return chart.text()

    def _paint(self, chart: Chart, n: Node, previous, told: set) -> None:
        if n.kind != "chg":
            me = previous
            if n.kind != "root":
                me = chart.box(n.lines, "plain")
                chart.link(previous, me)
            for kid in n.kids.values():
                self._paint(chart, kid, me, told)
            return
        old, new = list(n.before), list(n.after)
        for name in n.new:
            if name not in told:
                told.add(name)
                new.append(_plain_line(_new_function(self.model, name)))
        often = "↻ " + " × ".join(cut(x, 22) for x in n.loops) if n.loops else ""
        if often and not n.guard:
            (new if new else old).append(_plain_line(often))
        pre = n.pre
        if pre and sum(len(_lines(text, WRAP)) for text, _ in pre) > MAX_PRE:
            # 変わっていない条件が長いときは、赤・緑の外の白い箱にする
            box = chart.once((previous, tuple(pre)), pre, "plain")
            chart.link(previous, box)
            previous, pre = box, []
        if pre and not n.shared:
            if n.guard or not new:
                old = [*pre, *old]
            else:
                new = [*pre, *new]
                old = [*pre, *old] if old else old
        if n.shared:  # まったく同じ変更は、1組の箱を共有する
            at = previous
            key = (tuple(old), tuple(new), n.key)
            for lines, css in ((old, "removed"), (new, "added")):
                if lines:
                    box = chart.once((key, css), lines, css)
                    chart.link(at, box)
                    at = box
            return
        if n.next not in ENDS:
            after = _plain_line("そのあと: " + n.next.removeprefix("// "))
            (old if n.guard or not new else new).append(after)
        if n.guard:  # 削除ではなく、ほかのビルドに残っている
            sides = [([_plain_line(f"{n.guard} のビルドだけに"), *old], "added")]
        else:
            sides = [(old, "removed"), (new, "added")]
        for lines, css in sides:
            if lines:
                chart.link(previous, chart.box(lines, css))


def _pack(n: Node) -> None:
    """1本道の箱と、条件だけの箱をまとめて、段数と幅を抑える。"""
    while len(n.kids) == 1:
        kid = next(iter(n.kids.values()))
        if kid.kind in ("chg", "fn") or n.kind == "root" or len(n.lines) + len(kid.lines) > MAX_MERGED:
            break
        n.lines = n.lines + kid.lines
        n.kids = kid.kids
    for kid in n.kids.values():
        _pack(kid)
    for key, kid in list(n.kids.items()):
        if kid.kind in ("if", "loop") and len(kid.kids) == 1:
            next_ = next(iter(kid.kids.values()))
            if next_.kind == "chg":
                next_.pre = kid.lines + next_.pre
                next_.line = kid.line
                n.kids[key] = next_
            elif next_.kind == "fn" and len(kid.lines) + len(next_.lines) <= MAX_MERGED:
                next_.lines = kid.lines + next_.lines
                next_.line = kid.line
                n.kids[key] = next_


# ---- 全体 -------------------------------------------------------------------

def _names(names: list) -> str:
    shown = "、".join(comment_text(n, 80) for n in names[:MAX_NAMES])
    return shown + (f" ほか{len(names) - MAX_NAMES}個" if len(names) > MAX_NAMES else "")


def _count(units: list) -> str:
    return f"{_functions(units)}関数・{len(units)}か所"


def _block(model: Model, number: int, kind: str, name, units: list) -> tuple[list, Story]:
    story = Story(model, units, name if kind == "link" else "")
    chart = story.draw()
    out = [f"**{NUMBERS[number]} {_heading(model, kind, name, units)}（{_count(units)}）**", "", chart, ""]
    notes = []
    if story.left:
        left = list(dict.fromkeys(scope_name(u.function) for u in story.left))
        notes.append(f"図に出していない同じ変更がほか{len(story.left)}か所（{_functions(story.left)}関数）: {_names(left)}")
    if story.lost:
        notes.append(f"同じ名前の関数があり、呼び出し元を特定できていない: {_names(sorted(story.lost))}")
    undocumented = list(dict.fromkeys(story.undocumented))
    if undocumented:
        notes.append(f"ソースに説明コメントがない: {_names(undocumented)}")
    if notes:
        out += ["<sub>" + "。".join(notes) + "</sub>", ""]
    return out, story


def _build(report: dict, room: int):
    model = Model(report)
    if not model.units:
        return None
    present = {side: model.sides[side].present for side in model.sides}
    grouped = groups(model.units, model.news)
    big, one = join_groups(grouped, present)
    by_function: dict = {}
    for unit in one:
        by_function.setdefault(unit.function["id"], []).append(unit)
    singles = sorted(by_function.values(), key=lambda v: -sum(u.size() for u in v))
    candidates = [(True, kind, name, units) for kind, name, units in big]
    candidates += [(False, "function", scope_name(v[0].function), v) for v in singles]

    misses = 0
    out = [LEGEND, ""]
    room = min(room, MAX_LENGTH)
    used, charts, drawn, written = sum(len(x) + 1 for x in out), 0, 0, 0
    left_big, left_one = [], []
    for multiple, kind, name, units in candidates:
        if charts < MAX_CHARTS and misses < MAX_MISSES:
            block, story = _block(model, charts, kind, name, units)
            length = sum(len(x) + 1 for x in block)
            if used + length <= room:
                out += block
                used, charts = used + length, charts + 1
                drawn += len(story.taken)
                written += len(story.left)
                misses = 0
                continue
            misses += 1
        (left_big if multiple else left_one).append(units)

    rest = []
    if left_big:
        found = [u for units in left_big for u in units]
        rest.append(f"ほか{len(left_big)}種類（{_count(found)}）")
        written += len(found)
    if left_one:
        found = [u for units in left_one for u in units]
        rest.append(f"1つの関数だけで終わる変更（{_count(found)}）")
        written += len(found)
    same = sorted(((name, units) for kind, name, units in grouped if kind == "same"), key=lambda g: -len(g[1]))
    for name, units in same[:MAX_KINDS]:
        rest.append(f"{_same_title(name)}（{_count(units)}）")
    if same[MAX_KINDS:]:
        rest.append(f"ほか {len(same) - MAX_KINDS}種類（{sum(len(units) for _, units in same[MAX_KINDS:])}か所）")
    written += sum(len(units) for _, units in same)
    if rest:
        out += ["図にしていないもの: " + "、".join(rest), ""]
    covered = {u.function["id"] for u in model.units}
    still = [scope_name(f) for f in model.functions
             if f["match"] not in ("added", "removed") and f["id"] not in covered]
    if still:
        out += [f"処理の流れに差がないため図にしていない関数（宣言などの変更）: {len(still)}関数（{_names(still)}）", ""]
    _need(drawn + written == len(model.units))
    return Result(out, drawn, written)


def render(report: dict, room: int = MAX_LENGTH):
    """Result。context がない、壊れている、描く変更がないときは None（呼び出し側は今の表示にする）。"""
    if not report.get("context"):
        return None
    try:
        return _build(report, room)
    except Exception:  # 信頼できない入力で、投稿を止めない
        return None
