"""文を図の箱に収まる表示にする。アダプタと描画の両方が使う（ソースは読まない）。"""

from __future__ import annotations

import re


def cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def strip_namespaces(text: str) -> str:
    """表示では、名前空間やクラスの修飾を省く。"""
    return re.sub(r"\b(?:\w+::)+(?=\w)", "", text)


def uncast(text: str) -> str:
    """static_cast<T>(x) を x にする。"""
    while found := re.search(r"\b(?:static|reinterpret|const)_cast<[^()]*?>\(", text):
        depth, i = 1, found.end()
        while i < len(text) and depth:
            depth += (text[i] == "(") - (text[i] == ")")
            i += 1
        text = text[:found.start()] + text[found.end():i - 1] + text[i:]
    return text


def short(text: str, limit: int = 40, name: str = "") -> str:
    """文を、呼び出しと代入先の名前だけにする（引数、型、名前空間を落とす）。name は落ちたら添える名前。"""
    full = text
    text = re.sub(r'"(?:\\.|[^"\\])*"', '"…"', uncast(text))
    lead = ""
    if re.match(r"(return|throw)\b", text):
        lead, _, text = text.partition(" ")
        lead += " "
    out, depth, opened = "", 0, []
    for i, char in enumerate(text):
        if depth == 0 and (char == "(" and not re.search(r"[\w>]$", text[:i]) or char == ")"):
            out += char  # 計算の括弧はそのまま
            continue
        if char in "([{":
            if depth == 0:
                out += char
                opened = [char]
            depth += 1
        elif char in ")]}":
            depth -= 1
            out += char if depth == 0 else ""
        elif depth == 0:
            out += char
    if depth > 0:  # 省略や lambda で閉じていない括弧は、閉じて見せる
        out += "…" + "".join(reversed([{"(": ")", "[": "]", "{": "}"}[c] for c in opened[:1]]))
    out = re.sub(r"<[\w:, *&]*>(?=\()", "", out)
    if "=" in out and not re.search(r"[=!<>]=", out):
        left, right = out.split("=", 1)
        out = (left.split() or [""])[-1].lstrip("*&") + " = " + right.strip()
    out = re.sub(r"(?:[\w\])(]+(?:->|\.))+(?=\w+(?:->|\.)\w+\()", "", strip_namespaces(out))
    out = (lead + out).strip()
    if name and name in full and name not in out:
        out = re.sub(r"\(\)$", "", out) + f"({name})"
    return cut(out, limit)
