"""宣言の変更と、図に出ないプリプロセッサの行や無効な部分の変更の書き方。HTML、ジョブ要約、PR コメントで共通に使う。"""

from __future__ import annotations

SAME_DISPLAY = "関数の宣言（修飾子、既定引数、型の別名など）が変わっています。表示名は同じです"
MAX_RANGES = 5


def signature_texts(function: dict) -> tuple | None:
    """(変更前の表示, 変更後の表示)。シグネチャの変更でなければ None。表示に違いがなければ2つは同じになる。"""
    if not (function.get("before") and function.get("after")):
        return None
    old, new = function.get("before_display") or "", function.get("after_display") or ""
    if old == new and function["match"] != "signature_changed":
        return None
    returns = [function.get(k) for k in ("before_returns", "after_returns")]
    if None not in returns and returns[0] != returns[1]:
        old, new = f"{returns[0]} {old}", f"{returns[1]} {new}"
    return old, new


def inactive_text(function: dict) -> str:
    """プリプロセッサの行か、今の構成で無効な部分の違い。なければ空。`…` はコードとして表示する。"""
    changes = function.get("inactive_changes") or []
    parts, side = [], None
    for change in changes[:MAX_RANGES]:
        start, end = int(change["start"]), int(change["end"])
        name = ""
        if change["side"] != side:
            side = change["side"]
            name = "変更前 " if side == "before" else "変更後 "
        parts.append(f"{name}{start}行" if start == end else f"{name}{start}〜{end}行")
    if not parts:
        return ""
    rest = f"、ほか{len(changes) - MAX_RANGES}件" if len(changes) > MAX_RANGES else ""
    return f"プリプロセッサの行（`#ifdef` など）か、今の構成で無効な部分の{'、'.join(parts)}{rest}"
