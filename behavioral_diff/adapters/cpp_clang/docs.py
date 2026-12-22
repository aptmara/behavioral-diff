"""ソースの説明コメント（@brief、///<、宣言の直前の //）を、名前から引く。libclang は使わない。"""

import re

from ...core.labels import cut

HEADERS = (".h", ".hh", ".hpp", ".hxx", ".inl")
ACTIONS = {"push_back": "を追加", "emplace_back": "を追加", "push": "を追加", "insert": "を追加",
           "pop_back": "を1つ取り除く", "pop": "を1つ取り除く", "clear": "を空にする", "erase": "を取り除く"}
# 説明を探さない名前（標準ライブラリなど、どこにでも出る呼び出し）
SKIP = frozenset("""size empty get Get back front begin end data min max abs sqrt static_cast if for while return switch
XMStoreFloat3 XMLoadFloat3 Instance move c_str find at reserve capacity FAILED SUCCEEDED Each Query Has
GetGlobal assert static_assert""".split())
KEYWORDS = ("if", "for", "while", "switch", "return")
ENDS = re.compile(r"[;{}]")
TEMPLATE = re.compile(r"template\s*<[^{;]*?>\s*(?=\w)")
LOG = re.compile(r'LOG_(\w+)\s*\([^,]*,\s*"((?:\\.|[^"\\])*)"')
THROW = re.compile(r'throw\s+[\w:]+\s*\(\s*"((?:\\.|[^"\\])*)"')


# 「〜ます」を言い切りにする。活用が確実に決まる語だけを書き、ほかは原文のままにする
ENDINGS = dict(pair.split(":") for pair in """返し:返す 戻し:戻す 渡し:渡す 示し:示す 表し:表す 隠し:隠す 消し:消す 出し:出す
直し:直す 移し:移す 写し:写す 残し:残す 起こし:起こす 増やし:増やす 減らし:減らす 壊し:壊す 回し:回す 流し:流す 探し:探す
外し:外す 通し:通す 動かし:動かす 作り:作る 取り:取る 送り:送る 切り:切る 配り:配る 守り:守る 測り:測る 使い:使う
扱い:扱う 行い:行う 払い:払う 失い:失う 持ち:持つ 保ち:保つ 待ち:待つ 打ち:打つ 読み:読む 込み:込む 読み込み:読み込む
選び:選ぶ 呼び:呼ぶ 結び:結ぶ 書き:書く 描き:描く 開き:開く 置き:置く 引き:引く 除き:除く 変え:変える 加え:加える
与え:与える 揃え:揃える そろえ:そろえる 整え:整える 伝え:伝える 備え:備える 数え:数える 捨て:捨てる 立て:立てる
当て:当てる 調べ:調べる 並べ:並べる 比べ:比べる 替え:替える にし:にする くし:くする""".split())
ENDING = re.compile(f"(?:{'|'.join(sorted(ENDINGS, key=len, reverse=True))})ます$")


def plain_ending(text: str) -> str:
    """説明の語尾をそろえる。"""
    text = re.sub(r"行います$", "行う", text)
    found = ENDING.search(text)
    # 「表示します」「検出します」は、「示す」「出す」ではなく熟語。「見直す」「見渡す」は動詞
    if found and not re.search(r"(?<!見)(?<=[一-龥])[一-龥]します$", text):
        text = text[:found.start()] + ENDINGS[found[0].removesuffix("ます")]
    # 「初期化します」は「初期化」にする。漢字・カタカナ2文字以上の熟語のときだけ
    return re.sub(r"(?<=[一-龥ァ-ヶー]{2})します$", "", text)


def tidy(text: str) -> str:
    """説明の1文目。記号と書式の目印を除く。"""
    text = re.sub(r"\s+", " ", re.sub(r"[@\\](brief|details|note)\s*", "", text)).strip(" *-=")
    text = re.split(r"。|[@\\](?:param|return|tparam|file)", text)[0].strip()
    return plain_ending(text)


def lead(text: str) -> str:
    """@brief の1行目。文の途中で折り返しているときだけ、次の行もつなぐ。"""
    out = ""
    for line in text.split("\n"):
        out = (out + " " + line.strip()).strip()
        if not re.search(r"[、，・をにのはがとでへ(（]$", out):
            break
    return out


def declared(statement: str):
    """宣言の (種類, 所属, 名前)。宣言でなければ None。"""
    s = " ".join((TEMPLATE.sub("", statement) if "template" in statement else statement).split())
    found = re.match(r"(?:typedef )?(?:enum class|enum|class|struct)\s+(?:alignas\([^)]*\)\s*)?(\w+)", s) \
        or re.match(r"using\s+(\w+)\s*=", s)
    if found:
        return "type", "", found[1]
    found = re.match(r"[^=(]*?((?:\w+::)*)(~?\w+)\s*\(", s)
    if found and found[2] not in KEYWORDS:
        return "func", found[1].strip(":").split("::")[-1], found[2]
    found = re.match(r"[^=({]*?\b(\w+)\s*(?:\[[^\]]*\]\s*)*(?:=|;|\{)", s)
    return ("var", "", found[1]) if found and " " in s else None


class Docs:
    """木全体の説明。owners は名前から、その名前の関数を持つクラスの集まりを返す。"""

    def __init__(self, files: dict, owners, clean: dict, single):
        self.files = files
        self.owners = owners
        self.clean = clean  # path -> (コメントと文字列と指示行を空白にした全文, 各行の先頭位置)
        self.single = single  # 名前の定義がちょうど1つか
        self.by_name: dict = {}  # 名前 -> {所属: (種類, 説明)}
        self.variables: dict = {}  # 名前 -> 宣言に書かれた型の集まり
        for path, lines in files.items():
            self._read(path, lines)

    def _read(self, path: str, lines: list) -> None:
        header = path.lower().endswith(HEADERS)
        classes: list = []  # (字下げ, クラス名)
        pending, formal, i = None, False, 0
        while i < len(lines):
            line = lines[i]
            s = line.strip()
            indent = len(line) - len(line.lstrip())
            if s.startswith("/*"):
                block = [s]
                while "*/" not in lines[i] and i + 1 < len(lines):
                    i += 1
                    block.append(lines[i].strip())
                body = "\n".join(block).replace("/**", "").replace("/*", "").replace("*/", "")
                body = re.sub(r"(?m)^\s*\*+ ?", "", body)
                brief = re.search(r"[@\\]brief\s+(.*?)(?=\n\s*\n|\n\s*[@\\]|\Z)", body, re.S)
                formal = True
                pending = None if re.search(r"[@\\]file", body) else \
                    tidy(lead(brief[1]) if brief else body.strip().split("\n")[0])
                i += 1
                continue
            if s.startswith("//"):
                text = re.sub(r"^//+[/!]?\s*", "", s)
                formal = s.startswith("///")
                pending = tidy(text) if re.search(r"\w", text) and not re.search(r"[;{}]$", text) else None
                i += 1
                continue
            if not s or s in ("public:", "private:", "protected:"):
                pending = None
                i += 1
                continue
            if s.startswith("#"):
                i += 1
                continue
            while classes and classes[-1][0] >= indent:
                classes.pop()
            owner = classes[-1][1] if classes else ""
            end, statement = i, s
            while not ENDS.search(lines[end].partition("//")[0]) and end + 1 < len(lines) and end < i + 6:
                end += 1
                statement += " " + lines[end].strip()
            if pending or header:
                self._declare(statement, s, owner, header, pending, formal)
            found = re.match(r"(?:template\s*<.*>\s*)?(?:class|struct)\s+(?:alignas\([^)]*\)\s*)?(\w+)[^;]*$", s)
            if found:
                classes.append((indent, found[1]))
            pending = None
            i += 1

    def _declare(self, statement, first, owner, header, pending, formal) -> None:
        clean = re.sub(r"//.*?(?=$)", "", statement) if "//" in statement else statement
        found = declared(clean)
        if not found:
            return
        kind, scope, name = found
        scope = scope or owner
        trailing = re.search(r"//[/!]<\s*(.+)$", first)
        text = (pending if formal or kind != "var" else None) or (
            tidy(trailing[1]) if trailing and kind == "var" else None)
        if text and len(text) > 1 and (header or kind != "var"):
            entries = self.by_name.setdefault(name, {})
            if header or scope not in entries:
                entries[scope] = (kind, text)
        if header and kind == "var":
            self.variables.setdefault(name, set()).add(re.split(rf"\b{re.escape(name)}\b", statement)[0].strip())

    def find(self, name: str, receiver: str = "", own: str = ""):
        """名前の説明。同じ名前がいくつもあり、どれか決められないときは None。"""
        entries = self.by_name.get(name)
        if not entries:
            return None
        key = receiver.removeprefix("m_").rstrip("_").lower()
        owners = self.owners(name) if any(k == "func" for k, _ in entries.values()) else set(entries)
        if receiver and len(key) > 4:
            matched = [o for o in entries if o and (key in o.lower() or o.lower() in key)]
            if len(matched) == 1:
                return entries[matched[0]][1]
        if not receiver and own in entries:
            return entries[own][1]
        if len(owners | set(entries)) <= 1 or len(entries) == 1 and len(owners) <= 1:
            return next(iter(entries.values()))[1]
        return None

    def type_in(self, text: str):
        """文字列に出る型の名前と説明。型が1つに決まるものだけ。後ろから探す。"""
        for word in reversed(re.findall(r"\w+", text)):
            entries = self.by_name.get(word)
            if entries and len(entries) == 1 and next(iter(entries.values()))[0] == "type":
                return word, next(iter(entries.values()))[1]
        return None

    def variable_type(self, name: str, container: bool = False):
        """変数の型の (名前, 説明)。型が1つに決まるときだけ。container は入れ物の中身の型。"""
        found = {t for t in self.variables.get(name, ()) if t and (not container or "<" in t)}
        return self.type_in(next(iter(found))) if len(found) == 1 else None

    def of_statement(self, text: str, own: str, condition: bool = False):
        """1つの文がしていることの (説明, 説明のなかった名前, 出てきた型の名前)。"""
        out, missing, types = [], [], []
        text = " ".join(text.split())
        for pattern, label in ((LOG, "ログ"), (THROW, "例外")):
            found = pattern.match(text)
            if found:
                return [f"{label}: {cut(found[found.lastindex], 40)}"], missing, types
        query = re.search(r"Query<([^()]*)>\s*\(\)\s*\.\s*Each", text)
        if query:
            names = [t for word in query[1].split(",") if (t := self.type_in(word))]
            types += [name for name, _ in names[:2]]
            return ([f"{'・'.join(d for _, d in names[:2])} を1つずつ見る"] if names else []), missing, types
        for receiver, name in top_calls(text):
            if name in ACTIONS and receiver:
                found = self.variable_type(receiver, True)
                if found:
                    types.append(found[0])
                    out.append(f"{found[1]} {ACTIONS[name]}")
                elif receiver.startswith("m_") and (described := self.find(receiver, "", own)):
                    out.append(f"{described} {ACTIONS[name]}")
                continue
            if name in SKIP or name.isupper():
                continue
            described = self.find(name, receiver, own)
            if described:
                out.append(described)
            elif name not in self.by_name and self.single(name) and name[:1].isupper():
                # 定義が1つに決まり、調べて説明がないと言えるものだけ
                missing.append(name)
        written = re.match(r"(?:\w+(?:\.|->))*(m_\w+)(?:\[[^\]]*\])?\s*=(?!=)", text)
        if written and not out and not condition:
            described = self.find(written[1], "", own)
            if described:
                out.append(f"{described} を書き換える")
        return out, missing, types

    def members(self, name: str):
        """型の項目名。型の定義が1つに決まらないか、読めない行が1つでもあるときは None。"""
        head = re.compile(rf"\b(?:struct|class)\s+{re.escape(name)}\b[^;{{}}()]*\{{")
        found = [(path, m) for path, (text, _) in self.clean.items() if name in text for m in head.finditer(text)]
        if len(found) != 1:
            return None
        path, match = found[0]
        text, _ = self.clean[path]
        close = _closing(text, match.end() - 1)
        if close is None:
            return None
        first = text.count("\n", 0, match.end())
        last = first + text.count("\n", match.end(), close)
        if any(line.lstrip().startswith("#") for line in self.files[path][first:last + 1]):
            return None  # 条件つきの項目は、あるとは言えない
        return read_members(text[match.end():close])


def _closing(text: str, opening: int):
    """opening の括弧と対になる括弧の位置。"""
    pairs = {"{": "}", "(": ")"}
    left, right = text[opening], pairs[text[opening]]
    depth = 0
    for found in re.finditer(f"[{re.escape(left + right)}]", text[opening:]):
        depth += 1 if found[0] == left else -1
        if not depth:
            return opening + found.start()
    return None


def _split(text: str, separator: str) -> list:
    """括弧の外の区切りで分ける。"""
    out, depth, start = [], 0, 0
    for found in re.finditer(rf"[(\[{{<)\]}}>]|{separator}", text):
        if found[0] in "([{<":
            depth += 1
        elif found[0] in ")]}>":
            depth -= 1
        elif depth <= 0:
            out.append(text[start:found.start()])
            start = found.end()
    return out + [text[start:]]


def _items(body: str):
    """クラスの本体を、宣言の1つずつに分ける。分けられなければ None。"""
    items, i, start = [], 0, 0
    marks = re.compile(r"[;{(]")
    while found := marks.search(body, i):
        if found[0] == ";":
            items.append(body[start:found.start()])
            start = i = found.end()
            continue
        end = _closing(body, found.start())
        if end is None:
            return None
        i = end + 1
        if found[0] == "{":
            header = body[start:found.start()]
            nested = re.match(r"\s*(?:(?:public|private|protected)\s*:\s*)*(?:template\s*<.*>\s*)?"
                              r"(?:enum|struct|class|union)\b", header)
            function = "(" in header and "=" not in header.split("(")[0]
            if nested or function:
                rest = body[i:].lstrip()
                if nested and not rest.startswith(";"):
                    return None  # 入れ子の型の直後に宣言子がある
                items.append(header if function else "")
                i = start = len(body) - len(rest) + (1 if rest.startswith(";") else 0)
    return items + [body[start:]]


def _is_method(item: str) -> bool:
    opening = item.index("(")
    before, close = item[:opening], _closing(item, opening)
    if close is None or "=" in before and "operator" not in before or re.match(r"\s*\*", item[opening + 1:]):
        return False
    if not re.search(r"(?:\b\w+|operator\s*[^\w\s]*)\s*$", before):
        return False
    rest = item[close + 1:]
    return bool(re.fullmatch(r"(?:\s|const\b|noexcept(?:\s*\([^()]*\))?|override\b|final\b|&|=\s*(?:0|default|delete)\b"
                             r"|->\s*[\w:<>*& ]+|:(?!:).*|\(\s*\))*", rest, re.S))


def read_members(body: str):
    """クラスの本体の項目名。読めない宣言があれば None。"""
    items = _items(body)
    if items is None:
        return None
    out = []
    for item in items:
        item = re.sub(r"\b(?:public|private|protected)\s*:(?!:)|\balignas\s*\([^()]*\)|\[\[.*?\]\]", " ", item)
        item = " ".join(item.split())
        if not item or re.match(r"(?:using|typedef|friend|static_assert|template|enum|struct|class|union)\b"
                                r"(?![^;]*\}\s*\w)", item):
            continue
        flat = item
        while (reduced := re.sub(r"<[^<>]*>", "", flat)) != flat and "operator" not in flat:
            flat = reduced
        if "(" in flat.split("=")[0].split("{")[0]:
            if not _is_method(flat):
                return None
            continue
        if "(" in item.split("=")[0].split("{")[0]:
            return None  # 型の中に括弧がある（std::function<void()> など）
        for number, part in enumerate(_split(flat, ",")):
            part = re.sub(r"\s*(?:=.*|\{.*\})$", "", part.strip())
            part = re.sub(r"\s*\[[^\]]*\]|\s*(?<!:):(?!:)\s*\d+$", "", part)
            declared_name = re.fullmatch(r"[\s*&]*(\w+)" if number else r"(?:[\w:]+[\s*&]+)+(\w+)", part)
            if not declared_name:
                return None
            out.append(declared_name[1])
    return out


def top_calls(text: str) -> list:
    """一番外側の呼び出しの (相手, 名前)。引数の中は見ない。"""
    depth, out = 0, []
    for found in re.finditer(r"(?:(\w+)(?:\(\))?\s*(?:\.|->)\s*)?(~?\w+)\s*(?:<[^()]*>)?\s*\(|[()]", text):
        if found[0] == ")":
            depth -= 1
            continue
        if found[0] != "(" and depth <= 0:
            out.append((found[1] or "", found[2]))
        depth += 1
        if found[0] != "(" and found[2] in ("static_cast", "if", "return"):
            depth -= 1
    return out
