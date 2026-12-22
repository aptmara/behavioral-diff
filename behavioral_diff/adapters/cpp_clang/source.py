"""Byte-offset based lexing of source files. libclang offsets are byte offsets."""

import hashlib
import re
from bisect import bisect_left, bisect_right

TOKEN_RE = re.compile(
    rb"""(?P<skip>(?:\s|\\\r?\n)+|//(?:\\\r?\n|[^\n])*|/\*.*?\*/)"""
    rb"""|(?:u8|[uUL])?R"(?P<delim>[^ ()\\\t\r\n]{0,16})\(.*?\)(?P=delim)\""""
    rb"""|(?:u8|[uUL])?(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')"""
    rb"""|\.?\d(?:[eEpP][+-]|[\w.'])*"""
    rb"""|[A-Za-z_\x80-\xff][\w\x80-\xff]*"""
    rb"""|>>=|<<=|\.\.\.|->\*|<=>|::|->|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\+=|-=|\*=|/=|%=|&=|\|=|\^=|##|.""",
    re.S)
NEWLINE_RE = re.compile(rb"\r\n|\r|\n")
# Comments and line continuations do not end a logical line.
JOINED_RE = re.compile(rb"/\*.*?\*/|//(?:\\\r?\n|[^\n])*|\\\r?\n", re.S)
MAX_TEXT = 200


class Source:
    def __init__(self, data):
        self.data = data
        begin = 3 if data.startswith(b"\xef\xbb\xbf") else 0
        self.tokens = [(m.start(), m.end(), m[0]) for m in TOKEN_RE.finditer(data, begin)
                       if m.lastgroup != "skip"]
        self.starts = [t[0] for t in self.tokens]
        self.breaks = [m.end() for m in NEWLINE_RE.finditer(data)]

    def slice(self, start, end):
        return self.tokens[bisect_left(self.starts, start):bisect_left(self.starts, end)]

    def line(self, offset):
        return bisect_right(self.breaks, offset) + 1

    def _starts_line(self, i):
        if i == 0:
            return True
        gap = JOINED_RE.sub(b" ", self.data[self.tokens[i - 1][1]:self.tokens[i][0]])
        return b"\n" in gap or b"\r" in gap

    def directives(self, start, end):
        """(offset, tokens of the logical line) of the preprocessor directives that begin in [start, end).
        The empty directive (a lone #) is left out."""
        found, count = [], len(self.tokens)
        for i in range(bisect_left(self.starts, start), bisect_left(self.starts, end)):
            if (self.tokens[i][2] == b"#" and i + 1 < count and self._starts_line(i)
                    and not self._starts_line(i + 1)):
                j = i + 2
                while j < count and not self._starts_line(j):
                    j += 1
                found.append((self.tokens[i][0], self.tokens[i:j]))
        return found

    def text(self, start, end, elided=(), limit=MAX_TEXT):
        """Source text without comments, whitespace runs collapsed to one space.
        `elided` are (start, end) ranges of lambda bodies, shown as {…}."""
        out, last_end, last = [], None, b""
        elided = sorted(elided)
        for t_start, t_end, token in self.slice(start, end):
            hole = next((h for h in elided if h[0] <= t_start < h[1]), None)
            if hole:
                if t_start != hole[0]:
                    last_end = t_end
                    continue
                token = "{…}".encode()
            if last_end is not None and t_start > last_end:
                wrapped = b"\n" in self.data[last_end:t_start]
                if not (wrapped and (last in (b"(", b"[") or token in (b")", b"]", b",", b".", b"->"))):
                    out.append(b" ")
            out.append(token)
            last_end, last = t_end, token
        text = b"".join(out).decode("utf-8", "replace")
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def parens(self, start, end):
        """Offsets of the first '(' in the range and of its matching ')', or None."""
        depth, opening = 0, None
        for t_start, _, token in self.slice(start, end):
            if token == b"(":
                if opening is None:
                    opening = t_start
                depth += 1
            elif token == b")" and opening is not None:
                depth -= 1
                if depth == 0:
                    return opening, t_start
        return None

    def initializer_colon(self, start, end):
        """Offset of the ':' that follows the parameter list, or None."""
        depth, closed = 0, False
        for t_start, _, token in self.slice(start, end):
            if token in (b"(", b"[", b"{"):
                depth += 1
            elif token in (b")", b"]", b"}"):
                depth -= 1
                closed = closed or (token == b")" and depth == 0)
            elif token == b":" and depth == 0 and closed:
                return t_start
        return None

    def semicolons(self, start, end):
        depth, found = 0, []
        for t_start, _, token in self.slice(start, end):
            if token in (b"(", b"[", b"{"):
                depth += 1
            elif token in (b")", b"]", b"}"):
                depth -= 1
            elif token == b";" and depth == 0:
                found.append(t_start)
        return found

    def close_brackets(self, start, end):
        """Extend `end` over the closing brackets still open in [start, end)."""
        depth = sum({b"(": 1, b"{": 1, b")": -1, b"}": -1}.get(t[2], 0) for t in self.slice(start, end))
        for t_start, t_end, token in self.tokens[bisect_left(self.starts, end):]:
            if depth <= 0 or token not in (b")", b"}"):
                break
            depth -= 1
            end = t_end
        return end

    def outside_shape(self, function_ranges, inactive=()):
        """Hash of the tokens outside functions, plus the #if'ed out parts inside them."""
        h = hashlib.sha256()
        ranges = sorted(function_ranges)
        i, covered = 0, 0
        for t_start, _, token in self.tokens:
            while i < len(ranges) and ranges[i][0] <= t_start:
                covered = max(covered, ranges[i][1])
                i += 1
            if t_start >= covered:
                h.update(token)
                h.update(b"\0")
        hidden = []
        for start, end in inactive:
            if any(first <= start < last for first, last in ranges):
                hidden.append(b"\0".join(t[2] for t in self.slice(start, end)))
        # Sorted, so that moving a function does not count.
        for region in sorted(hidden):
            h.update(b"\1")
            h.update(region)
        return h.hexdigest()[:16]
