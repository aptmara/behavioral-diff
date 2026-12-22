"""「変更の流れ」の図に使う、関数の外側の事実を集める（contracts.md の context）。

libclang も compile_commands も使わず、作業ツリーのソースを1回読んで索引を作る。
字句（コメントと文字列を除く）と、波かっこの入れ子だけを手がかりにする。
"""

import os
import re
import subprocess
from collections import Counter
from functools import lru_cache
from typing import NamedTuple

from ...core.labels import cut, short, strip_namespaces
from . import docs
from .project import EXTENSIONS, Paths
from .source import Source

MAX_DEPTH = 5  # 呼び出し元をたどる段数
CONTROL = frozenset("if for while switch catch else do try return".split())
NOT_NAMES = CONTROL | frozenset("decltype alignas __declspec __attribute__ noexcept sizeof static_assert".split())
NOT_DECLARATION = frozenset("return else co_return co_await co_yield throw case and or not delete new".split())
# 標準ライブラリにもある名前。「このリポジトリの新しい関数」とは言わない
STD_NAMES = frozenset("""at back begin clear close contains count data empty emplace emplace_back end erase find front get
insert length lock max merge min move open pop pop_back push push_back read release remove reserve reset resize size
sort swap unlock value write""".split())
# 同梱の外部ライブラリとみなすフォルダ名。変更されたファイルは除かない
VENDORED = frozenset("thirdparty third_party 3rdparty external extern vendor deps _deps".split())
TEST_PATH = re.compile(r"(?i)(?:^|/)(?:tests?|testing)/|(?:^|/)test_[^/]*$|_tests?\.\w+$")
# 数値は区切りの ' を文字の引用符と取り違えないために先に読み、そのまま残す
HIDDEN = re.compile(rb"""(?P<number>\b\d[\w.']*)"""
                    rb"""|//(?:\\\r?\n|[^\n])*|/\*.*?\*/"""
                    rb"""|R"(?P<delim>[^ ()\\\t\r\n]{0,16})\(.*?\)(?P=delim)\""""
                    rb"""|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'"""
                    rb"""|(?m:^)[ \t]*\#(?:/\*.*?\*/|\\\r?\n|[^\n])*""", re.S)
NAMESPACE = re.compile(r"^(?:inline )?namespace\b\s*([\w:]*)$|^extern$")
CLASS = re.compile(r"^(?:template\s*<.*>\s*)?(?:typedef\s+)?(?:class|struct|union)\s+"
                   r"(?:(?:alignas|__declspec)\s*\([^)]*\)\s*)?(\w+)(?:\s*<.*>)?(?:\s*final)?(?:\s*:\s*[^()]*)?$")
CALLABLE = re.compile(r"((?:\b\w+\s*(?:<[^<>()]*>)?\s*::\s*)*(?:\boperator\b\s*(?:\(\s*\)|[^\s(]+)|~?\b\w+))\s*\(")
CALL = re.compile(r"(\w+)\s*(?:<[^()]{0,200}>)?\s*\(")


class Function(NamedTuple):
    name: str
    owner: str  # クラス。なければ ""
    path: str
    line: int  # 名前のある行
    start: int  # 宣言の書き出しの行
    end: int  # 本体を閉じる行。宣言だけなら line
    space: str = ""  # 名前空間


class Tree:
    """作業ツリーのソース。files は行、clean はコメントと文字列と指示行を空白にした全文。"""

    def __init__(self, root: str, changed: frozenset = frozenset()):
        self.paths = Paths(root)
        self.changed = changed  # 外部ライブラリのフォルダにあっても読むファイル
        self.files: dict = {}
        self.clean: dict = {}  # path -> (全文, 各行の先頭位置)
        self.declarations: dict = {}  # 名前 -> [Function]（定義と宣言）
        self.blocks: dict = {}  # path -> [Function]（定義だけ）
        self.namespaces: set = set()
        for path in self._list():
            try:
                with open(os.path.join(self.paths.root, path), "rb") as f:
                    data = f.read()
            except OSError:
                continue
            self.files[path] = [line.rstrip("\r") for line in data.decode("utf-8-sig", "replace").split("\n")]
            self.clean[path] = blank(data)
        for path in self.clean:
            self._scan(path)
        self.defined: dict = {}  # (所属, 名前) -> {(path, 名前空間)}
        self.definitions: Counter = Counter()  # 名前 -> 本体のある定義の数
        for functions in self.blocks.values():
            for f in functions:
                self.defined.setdefault((f.owner, f.name), set()).add((f.path, f.space))
                self.definitions[f.name] += 1
        self.calls: dict = {}  # 名前 -> [(path, 行)]
        for path, (text, _) in self.clean.items():
            number, seen, last = 1, 0, {}
            for found in CALL.finditer(text):
                number += text.count("\n", seen, found.start())
                seen = found.start()
                if last.get(found[1]) != number:  # 同じ行の同じ名前は1回
                    last[found[1]] = number
                    self.calls.setdefault(found[1], []).append((path, number))
        self.docs = docs.Docs(self.files, self.owners, self.clean, lambda name: self.definitions[name] == 1)

    def _list(self) -> list:
        try:
            done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", self.paths.root, "ls-files", "-z"],
                                  capture_output=True, check=True)
            names = done.stdout.decode("utf-8", "surrogateescape").split("\0")
        except (OSError, subprocess.CalledProcessError):
            names = [os.path.relpath(os.path.join(folder, file), self.paths.root).replace("\\", "/")
                     for folder, _, files in os.walk(self.paths.root) for file in files]
        return sorted(name for name in names
                      if name.lower().endswith(tuple(EXTENSIONS)) and ".behavioral-diff" not in name.split("/")
                      and (name in self.changed or not VENDORED.intersection(name.lower().split("/")[:-1]))
                      and self.paths.rel(name) is not None)

    # ---- 定義と宣言を集める ------------------------------------------------

    def _scan(self, path: str) -> None:
        text, _ = self.clean[path]
        stack: list = []  # (種類, 名前, 呼び出し前の括弧の深さ, 関数)
        depth, head, line, seen = 0, 0, 1, 0
        for found in re.finditer(r"[{}();]", text):
            line += text.count("\n", seen, found.start())
            seen = found.start()
            char = found[0]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "{":
                kind, name, function = self._open(path, text, head, found.start(), stack)
                stack.append((kind, name, depth, function, head))
                depth, head = 0, found.end()
            elif char == "}":
                if stack:
                    kind, name, depth, function, saved = stack.pop()
                    if function:
                        self._add(function._replace(end=line))
                        self.blocks.setdefault(path, []).append(function._replace(end=line))
                    head = saved if kind == "init" else found.end()
                else:
                    head = found.end()
            elif depth <= 0:
                if not any(entry[0] in ("function", "other") for entry in stack):
                    declaration = self._callable(path, text, head, found.start(), stack)
                    if declaration:
                        function, typed = declaration
                        if typed or (stack and stack[-1][0] == "class"):
                            self._add(function._replace(end=function.line))
                head = found.end()

    def _add(self, function: Function) -> None:
        self.declarations.setdefault(function.name, []).append(function)

    def _open(self, path, text, head, brace, stack):
        """波かっこの種類を、その前の書き出しから決める。"""
        header = " ".join(text[head:brace].split())
        header = re.sub(r"^(?:(?:public|private|protected)\s*:\s*)+", "", header)
        if any(entry[0] in ("function", "other") for entry in stack):
            return "other", "", None
        found = NAMESPACE.match(header)
        if found:
            self.namespaces.update(filter(None, (found[1] or "").split("::")))
            return "namespace", found[1] or "", None
        found = CLASS.match(header)
        if found:
            return "class", found[1], None
        if re.search(r"\)\s*(?:noexcept\s*)?:(?!:).*[\w>]$", header):
            return "init", "", None  # 初期化子の波かっこ。書き出しは続く
        declaration = self._callable(path, text, head, brace, stack)
        return ("function", "", declaration[0]) if declaration else ("other", "", None)

    def _callable(self, path, text, head, end, stack):
        """書き出しが関数の形なら (Function, 戻り値の型があるか)。"""
        written = text[head:end]
        header = re.sub(r"\[\[.*?\]\]|^\s*(?:(?:public|private|protected)\s*:(?!:)\s*)+",
                        lambda m: " " * len(m[0]), written)
        header = re.sub(r"\btemplate\s*<[^(){};]*>", lambda m: " " * len(m[0]), header)
        first = re.match(r"\s*(\w*)", header)[1]
        if first in CONTROL or first in ("typedef", "using"):
            return None
        for found in CALLABLE.finditer(header):
            parts = re.sub(r"<[^<>()]*>|\s(?=::)|(?<=::)\s", "", found[1]).split("::")
            name = parts[-1].strip()
            if name in NOT_NAMES:
                continue
            before = header[:found.start()]
            if "=" in before or "(" in before and not re.search(r"__declspec|__attribute__|alignas", before):
                return None
            qualifier = [p for p in parts[:-1] if p not in self.namespaces]
            space = "::".join([entry[1] for entry in stack if entry[0] == "namespace" and entry[1]]
                              + [p for p in parts[:-1] if p in self.namespaces])
            owner = qualifier[-1] if qualifier else next(
                (entry[1] for entry in reversed(stack) if entry[0] == "class"), "")
            start = self._line(path, head + len(written) - len(written.lstrip()))
            line = self._line(path, head + found.start())
            return Function(name, owner, path, line, start, line, space), bool(re.search(r"[\w>&*\]]\s*$", before))
        return None

    def _line(self, path: str, offset: int) -> int:
        text, at = self.clean[path]
        low, high = 0, len(at)
        while low < high:
            middle = (low + high) // 2
            if at[middle] <= offset:
                low = middle + 1
            else:
                high = middle
        return low

    # ---- 名前から引く ------------------------------------------------------

    def owners(self, name: str) -> set:
        """この名前の関数を持つクラス（なければ ""）。2つ以上なら、名前では特定できない。"""
        return {f.owner for f in self.declarations.get(name, ())} or {""}

    def enclosing(self, path: str, line: int):
        found = [f for f in self.blocks.get(path, ()) if f.start <= line <= f.end]
        return min(found, key=lambda f: f.end - f.start) if found else None

    @lru_cache(maxsize=None)
    def sites(self, name: str, own: str):
        """(呼び出している所, 呼び出し先を特定できない所の数)。

        所は (呼び出し元, ファイル, 呼び出し元の開始行, 行)。受け手の型などから own の呼び出しと言える所だけを返す。
        同じ (所属, 名前) の定義が複数のファイルか名前空間にあるか、同じ名前の別の関数があって1つも
        決められないときは、所を None にする。
        """
        owners = self.owners(name)
        written = {(f.path, f.line) for f in self.declarations.get(name, ())}
        pattern = re.compile(rf"(?:([\w\]\)]+)\s*(\.|->)\s*)?(?<!~)\b{re.escape(name)}\s*(?:<[^()]{0,200}>)?\s*\(")
        out, unresolved = [], 0
        for path, number in self.calls.get(name, ()):
            if (path, number) in written:
                continue
            text, at = self.clean[path]
            begin = at[number - 1]
            raw = text[begin:at[number] if number < len(at) else len(text)]
            line = raw.strip()
            found = pattern.search(line)
            if not found:
                continue
            caller = self.enclosing(path, number)
            before = line[:found.start()]
            if not found[1]:
                qualified = re.search(r"\b(\w+)::$", before)
                if not qualified and (re.fullmatch(r"(?:[\w:]+(?:<.*>)?[\s*&]+)+", before) and "&&" not in before
                                      and before.split()[0] not in NOT_DECLARATION):
                    continue  # 「型 名前(」は、宣言
                offset = begin + len(raw) - len(raw.lstrip()) + found.start()
                if not qualified and text[max(0, offset - 80):offset].rstrip().endswith((".", "->")):
                    verdict = None  # 受け手が前の行にある
                else:
                    verdict = self._unqualified(own, owners, caller, qualified[1] if qualified else None)
            elif not own:
                continue  # 受け手のある呼び出しは、クラスに属さない関数ではない
            elif found[1] == "this":
                verdict = True if caller and caller.owner == own else None
            else:
                kind = self._type_of(path, caller, begin + len(raw), found[1], found[2])
                verdict = None if kind is None else True if kind == own \
                    else False if kind == "std" or kind in owners else None
            if verdict is False:
                continue
            if verdict is None:
                unresolved += 1
                continue
            who = (f"{caller.owner}::{caller.name}" if caller.owner else caller.name) if caller else None
            out.append((who, path, caller.start if caller else 0, number))
        if len(self.defined.get((own, name), ())) > 1:
            return None, unresolved + len(out)
        if not out and unresolved and len(owners) > 1:
            return None, unresolved
        return out, unresolved

    def _unqualified(self, own: str, owners: set, caller, qualifier):
        """受け手のない呼び出しが own のものなら True、違えば False、分からなければ None。"""
        if qualifier and qualifier not in self.namespaces:
            return qualifier == own
        mine = caller.owner if caller else ""
        if not own:
            return not (mine and mine in owners)
        if qualifier or caller and (not mine or mine != own and mine in owners):
            return False  # 名前空間つき、クラス外の関数から、または同じ名前を持つ別のクラスの中から
        return True if mine == own else None  # ほかのクラスの中は、継承かもしれない

    def _type_of(self, path: str, caller, end: int, receiver: str, operator: str):
        """受け手の型の名前。標準ライブラリの型は "std"。分からなければ None。"""
        if not re.fullmatch(r"[A-Za-z_]\w*", receiver):
            return None
        text, at = self.clean[path]
        pattern = re.compile(r"((?:\b\w+\s*::\s*)*\b\w+(?:\s*<[^;(){}=]*>)?)(?:\s*const\b)?"
                             rf"(?:\s*(?:\*+|&(?!&))\s*|\s+){receiver}\b(?=\s*(?:[;,)=\[{{(]|:(?!:)))")
        local = [m[1] for m in pattern.finditer(text, at[caller.start - 1] if caller else 0, end)
                 if m[1] not in NOT_DECLARATION]
        if local:
            return plain_type(local[-1], operator)
        declared = self.docs.variables.get(receiver, ())
        kinds = {plain_type(written, operator) for written in declared}
        return kinds.pop() if len(kinds) == 1 else None

    # ---- 関数の中 ----------------------------------------------------------

    def chain(self, path: str, start: int, line: int) -> list:
        """関数の先頭から line 行目までで、まだ閉じていない くり返し・条件 の (種類, 文, 数, 開き括弧の行)。"""
        text, at = self.clean[path]
        i = at[max(0, min(start, len(at)) - 1)]
        end = at[max(0, min(line - 1, len(at) - 1))]
        stack: list = []
        head, depth = "", 0
        last: dict = {}  # 入れ子の深さ -> 直前の if の条件
        for i in range(i, end):
            char = text[i]
            if char == "{":
                found = classify(head)
                if found and found[0] == "else":
                    found = ("if", last.get(len(stack), "条件") + " でない", None)
                stack.append((found, depth, head, self._line(path, i)))
                head, depth = "", 0
            elif char == "}":
                if stack:
                    found, depth, parent, _ = stack.pop()
                    if found and found[0] == "if":
                        last[len(stack)] = found[1].removesuffix(" のとき").removesuffix(" でない")
                    head = parent + "{}" if depth > 0 else ""
            else:
                depth += 1 if char == "(" else -1 if char == ")" else 0
                head += char
                if char == ";" and depth <= 0:
                    head, depth = "", 0
        out = [(*found, number) for found, _, _, number in stack if found]
        found = classify(head)  # 波かっこのない if と for
        if found and found[0] != "else":
            out.append((*found, line))
        return out

    def steps(self, path: str, start: int, line: int, own: str) -> list:
        """chain を、出力の形にする。説明は直前のコメント、条件はなければ呼び出し先の説明。"""
        lines = self.files[path]
        out = []
        for kind, text, count, number in self.chain(path, start, line):
            doc = above(lines, number - 1, start - 1)
            doc = doc[3:] if doc else None
            if not doc and kind == "if":
                found, _, _ = self.docs.of_statement(text.removesuffix(" のとき"), own, True)
                doc = cut(found[0], 40) if found else None
            out.append({"kind": kind, "text": text, "doc": doc, "count": count})
        return out


def plain_type(written: str, operator: str):
    """宣言に書かれた型を、クラスの名前にする。"""
    written = re.sub(r"\b(?:const|static|mutable|inline|volatile|constexpr|extern|struct|class)\b|[&*]+\s*$", "",
                     written).strip()
    smart = re.match(r"(?:std\s*::\s*)?(?:unique_ptr|shared_ptr|weak_ptr|optional)\s*<(.*)>", written)
    if smart:
        return plain_type(smart[1], ".") if operator == "->" else "std"
    if re.match(r"(?:::)?std\s*::", written):
        return "std"
    base = re.match(r"[\w:\s]+", written)
    name = base[0].strip().split("::")[-1].strip() if base else ""
    return None if name in ("", "auto", "decltype") else name


def blank(data: bytes):
    """(コメントと文字列と指示行を空白にした全文, 各行の先頭位置)。行と列の位置は保つ。"""
    def hide(found):
        return found[0] if found["number"] else re.sub(rb"[^\r\n]", b" ", found[0])

    text = HIDDEN.sub(hide, data.removeprefix(b"\xef\xbb\xbf")).decode("utf-8", "replace")
    at = [0] + [found.end() for found in re.finditer("\n", text)]
    return text, at


def classify(header: str):
    """波かっこの前の書き出しを、くり返し・条件に分ける。(種類, 表示する文, くり返す数) か None。"""
    header = " ".join(header.split())
    found = re.search(r"\b(for|while)\s*\((.*)\)\s*$", header)
    if found and "[" not in found[2].split("(")[0]:
        body = found[2]
        if found[1] == "for" and ";" in body:
            condition = body.split(";")[1].strip()
            count = re.sub(r"^.*?[<>]=?|^.*!=", "", condition).strip()
            return "loop", f"{strip_namespaces(condition)} の間", strip_namespaces(count) or "くり返し"
        if found[1] == "for":
            items = strip_namespaces(body.split(" : ", 1)[1] if " : " in body else body.split(":", 1)[-1]).strip()
            return "loop", f"{items} の1つごと", items
        return "loop", f"{strip_namespaces(body)} の間", strip_namespaces(body)
    found = re.search(r"([\w.>\-<:, ()]*?)\b(Each|ForEach|for_each|Query)\s*(?:<([^()]*)>)?"
                      r"\s*\(.*\[[^\]]*\]\s*(?:\([^{]*\))?[^{]*$", header)
    if found:
        query = re.search(r"Query<([^()]*)>", header)
        if query:
            items = strip_namespaces(query[1])
            return "loop", f"{items} の1つごと", items
        called = re.search(r"(\w+)(?:\.|->)" + found[2], header)
        items = called[1] if called else "見つかったもの"
        return "loop", f"{items} で見つかった1つごと", items
    found = re.search(r"\bif\s*(?:constexpr\s*)?\((.*)\)\s*$", header)
    if found:
        return "if", strip_namespaces(found[1]) + " のとき", None
    if re.search(r"\belse$", header):
        return "else", "", None
    return None


# ---- 文の表示 ---------------------------------------------------------------

def remark(line: str):
    """行がコメントだけなら、その内容。"""
    found = re.match(r"\s*//+[/!<]*\s*(.*\w.*)", line)
    if not found:
        return None
    text = docs.plain_ending(re.sub(r"[@\\]brief\s*", "", found[1]).strip(" -=*"))
    return text if text and not re.search(r"[;{}]$|^TODO|^@", text) else None


def above(lines: list, i: int, start: int):
    """i 行目（0始まり）のすぐ上のコメント。"""
    j = i - 1
    while j > start and not lines[j].strip():
        j -= 1
    text = remark(lines[j]) if start < j < len(lines) else None
    return "// " + cut(text, 30) if text else None


def sentence(lines: list, i: int):
    """i 行目から始まる文を、次の ; { } までつなぐ。(文, 次の行)"""
    text, j = "", i
    while j < len(lines) and j < i + 8:
        line = re.sub(r"\s*//.*", "", lines[j]).strip()
        text += " " + line
        j += 1
        if line.endswith((";", "{", "}")):
            break
    return text.strip(), j


def label(text: str) -> str:
    found = re.match(r"(?:\}\s*)?(if|for|while)\s*(?:constexpr\s*)?\((.*)\)\s*\{?$", text)
    if found:
        return ("もし " if found[1] == "if" else "くり返し ") + cut(strip_namespaces(found[2]), 44)
    found = re.match(r"if\s*\((.*)\)\s*(return\b[^;]*|continue|break);$", text)
    if found:
        return cut(strip_namespaces(found[1]), 34) + " なら " + found[2]
    return short(text.rstrip(";{ "))


def following(lines: list, i: int, end: int):
    """i 行目（0始まり）以降で、最初のコメントか文。else の枝は飛ばす。"""
    end = min(end, len(lines))
    while i < end:
        line = lines[i].strip()
        if re.match(r"\}?\s*else\b", line):
            depth = 0
            while i < end:
                closes = lines[i].strip().startswith("}") and "else" in lines[i]
                depth += lines[i].count("{") - lines[i].count("}") + (1 if closes else 0)
                i += 1
                if depth <= 0:
                    break
            continue
        if not line or re.fullmatch(r"[{}();,\s]+", line) or line.startswith("#"):
            i += 1
            continue
        text = remark(lines[i])
        if text:
            return "// " + cut(text, 30)
        if line.startswith("//"):
            i += 1
            continue
        return label(sentence(lines, i)[0])
    return None


# ---- 無効な #if に残った文 ---------------------------------------------------

def condition_of(directive: str, argument: str):
    """(有効になる条件, 有効にならない条件)。言葉にできないものは None。"""
    if directive == "ifdef":
        return argument, f"{argument} なし"
    if directive == "ifndef":
        return f"{argument} なし", argument
    if argument == "0":
        return None, None
    simple = re.fullmatch(r"\w+|defined\(\s*\w+\)", argument)
    return argument, f"{argument} なし" if simple else None


def inactive_streams(source: Source, start: int, end: int, inactive: list) -> dict:
    """関数の中の無効な行の字句を、囲んでいる条件ごとに集める。区切りは None。"""
    directives = {source.line(offset): [t[2].decode("utf-8", "replace") for t in tokens]
                  for offset, tokens in source.directives(0, len(source.data))}
    directive_tokens = {t[0] for _, tokens in source.directives(0, len(source.data)) for t in tokens}
    by_line: dict = {}
    for offset, _, token in source.tokens:
        if offset not in directive_tokens:
            by_line.setdefault(source.line(offset), []).append(token)
    streams: dict = {}
    stack: list = []  # (今の枝の条件, ここまでの枝が有効にならない条件の列)。条件が言えなければ None
    for number in range(start, end + 1):
        words = directives.get(number)
        if words:
            directive, argument = words[1], " ".join(words[2:]).replace("defined ( ", "defined(").replace(" )", ")")
            if directive in ("if", "ifdef", "ifndef"):
                now, other = condition_of(directive, argument)
                stack.append((now, [other]))
            elif directive == "elif" and stack:
                before = stack[-1][1]
                now, other = condition_of("if", argument)
                stack[-1] = (" かつ ".join([*before, now]) if now and all(before) else None, [*before, other])
            elif directive == "else" and stack:
                before = stack[-1][1]
                stack[-1] = (" かつ ".join(before) if all(before) else None, before)
            elif directive == "endif" and stack:
                stack.pop()
            for stream in streams.values():
                stream.append(None)
            continue
        if number not in by_line or not any(a <= number <= b for a, b in inactive):
            continue
        if stack and all(current for current, _ in stack):
            streams.setdefault(" かつ ".join(current for current, _ in stack), []).extend(by_line[number])
    return streams


def pieces(text: str) -> list:
    """文の表示を、ソースの字句列にする。lambda の本体を省いた所（{…}）で分ける。"""
    out = [[t[2] for t in Source(part.encode("utf-8", "replace")).tokens] for part in text.split("{…}")]
    while out[-1] and out[-1][-1] == b";":
        out[-1].pop()
    return out


def _skip_block(stream: list, i: int):
    """i の { と対になる } の次の位置。"""
    if i >= len(stream) or stream[i] != b"{":
        return None
    depth = 0
    for j in range(i, len(stream)):
        depth += (stream[j] == b"{") - (stream[j] == b"}")
        if not depth:
            return j + 1
    return None


def _whole_condition(stream: list, begin: int, end: int) -> bool:
    """begin から end の手前までが、if (…) などの条件の全体か。"""
    if begin < 2 or stream[begin - 1] != b"(" or end >= len(stream) or stream[end] != b")":
        return False
    if stream[begin - 2] not in (b"if", b"while", b"for", b"switch", b"constexpr"):
        return False
    depth = 0
    for token in stream[begin:end]:
        depth += (token == b"(") - (token == b")")
        if depth < 0:
            return False
    return depth == 0


def take(stream: list, used: set, parts: list, kind: str, since: int):
    """since から後ろの、まだ使っていない所に文があれば、使ったことにして始まりの位置を返す。

    文は始まりから終わりまで一致しなければならない。
    """
    first = parts[0]
    if not first:
        return None
    for begin in range(since, len(stream) - len(first) + 1):
        if stream[begin] != first[0]:
            continue
        position, taken = begin, []
        for number, part in enumerate(parts):
            if number:
                position = _skip_block(stream, position)
                if position is None:
                    break
            if stream[position:position + len(part)] != part:
                break
            taken += range(position, position + len(part))
            position += len(part)
        else:
            if kind in ("condition", "loop", "switch"):
                whole = _whole_condition(stream, begin, position)
            else:
                whole = ((begin == 0 or stream[begin - 1] in (None, b";", b"{", b"}"))
                         and position < len(stream) and stream[position] == b";")
            if whole and not used.intersection(taken):
                used.update(taken)
                return begin
    return None


def guard(source: Source, start: int, end: int, inactive: list, removed: list):
    """削除された文の全部が、同じ条件の無効な #if に残っていれば、その条件。"""
    removed = [r if isinstance(r, dict) else {"kind": "call", "text": r} for r in removed]
    if not removed or any(r["text"].endswith("…") for r in removed):  # 省略された文は、確かめられない
        return None
    wanted = [(pieces(r["text"]), r.get("kind", "call")) for r in removed]
    for condition, stream in inactive_streams(source, start, end, inactive).items():
        used: set = set()
        position = 0
        for parts, kind in wanted:  # 順序が変わっていれば、残っているだけとは言えない
            position = take(stream, used, parts, kind, position)
            if position is None:
                break
        else:
            return condition
    return None


# ---- 出力 --------------------------------------------------------------------

def change(tree: Tree, function: dict, own: str, unit: dict, source: Source) -> dict:
    path, start, end = function["path"], function["start"], function["end"]
    lines = tree.files[path]
    numbers = sorted({n for n in unit.get("lines", []) if 0 < n <= len(lines)})
    statements = unit.get("statements", [])
    result = {"chain": [], "docs": [], "undocumented": [], "next": None, "guard": None, "types": []}
    if unit.get("removed"):
        result["guard"] = guard(source, start, end, function.get("inactive", []), unit["removed"])
    if not numbers:
        return result
    result["chain"] = tree.steps(path, start, numbers[0], own)
    found = []
    if len(statements) > 1 or not unit.get("replaced"):
        found = [text[3:] for n in numbers if (text := above(lines, n - 1, start - 1))]  # 文のすぐ上のコメントだけ
    for statement in statements:
        described, missing, types = tree.docs.of_statement(
            statement["text"], own, statement.get("kind") in ("condition", "loop"))
        found += described
        result["undocumented"] += missing
        result["types"] += types
    result["docs"] = list(dict.fromkeys(cut(text, 40) for text in found))
    result["undocumented"] = list(dict.fromkeys(result["undocumented"]))
    result["types"] = list(dict.fromkeys(result["types"]))
    _, after = sentence(lines, numbers[-1] - 1)
    result["next"] = following(lines, after, end - 1) or "関数の終わり"
    return result


def run(root: str, request: dict) -> dict:
    requested = request.get("functions", [])
    tree = Tree(root, frozenset(function["path"] for function in requested))
    sources: dict = {}
    functions, outer, pending, types, present = {}, {}, [], set(request.get("types", [])), set()
    wanted = set(request.get("names", []))

    def own_of(scope: str) -> str:
        last = scope.split("::")[-1]
        return "" if last in tree.namespaces else last

    def describe(name: str, own: str, depth: int) -> dict:
        found, unresolved = tree.sites(name, own)
        callers = None
        if found is not None:
            me = f"{own}::{name}" if own else name
            # 本番のコードを先にする。テストからの呼び出しは、数には入れる
            found = sorted((s for s in found if s[0] != me), key=lambda s: bool(TEST_PATH.search(s[1])))
            callers = [{"name": who, "path": path, "line": line, "test": bool(TEST_PATH.search(path)),
                        "chain": tree.steps(path, begin, line, who.rpartition("::")[0]) if who else []}
                       for who, path, begin, line in found]
            main = [s for s in found if not TEST_PATH.search(s[1])] or found
            names = {who or path for who, path, _, _ in main}
            if depth < MAX_DEPTH and len(names) == 1 and main[0][0]:
                pending.append((main[0][0], depth + 1))
        # 定義が複数ある名前は、どの説明か決められない
        several = len(tree.defined.get((own, name), ())) > 1
        doc = None if several else tree.docs.find(name, "", own)
        undocumented = (not several and doc is None and (own, name) in tree.defined
                        and own not in tree.docs.by_name.get(name, {}))
        return {"doc": doc, "callers": callers, "callers_unresolved": unresolved, "undocumented": undocumented}

    for function in requested:
        path = function["path"]
        if path not in tree.files:
            continue
        if path not in sources:
            with open(os.path.join(tree.paths.root, path), "rb") as f:
                sources[path] = Source(f.read())
        text, at = tree.clean[path]
        first, last = max(function["start"], 1), function["end"]
        if first <= len(at):
            present |= wanted & set(re.findall(r"\w+", text[at[first - 1]:at[last] if last < len(at) else len(text)]))
        own = own_of(function.get("scope", ""))
        entry = describe(function["name"], own, 0)
        entry["changes"] = {u["id"]: change(tree, function, own, u, sources[path])
                            for u in function.get("changes", [])}
        types.update(t for c in entry["changes"].values() for t in c["types"])
        functions[function["id"]] = entry

    known = {f"{own}::{f['name']}" if (own := own_of(f.get("scope", ""))) else f["name"] for f in requested}
    while pending:
        display, depth = pending.pop(0)
        if display in outer or display in known:
            continue
        own, _, name = display.rpartition("::")
        outer[display] = describe(name, own, depth)

    described = {}
    for name in sorted(types):
        found = tree.docs.type_in(name)
        described[name] = {"doc": found[1] if found and found[0] == name else None, "members": tree.docs.members(name)}
    single = sorted(name for name in wanted - STD_NAMES if tree.definitions[name] == 1)
    return {"functions": functions, "outer": outer, "types": described, "present": sorted(present), "single": single}
