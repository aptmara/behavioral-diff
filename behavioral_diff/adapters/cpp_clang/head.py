"""The tokens of one definition: its whole text and the part before the body (the signature)."""

from bisect import bisect_left
from functools import lru_cache

from .clangx import K, TEMPLATE_PARAMETERS
from .function import Span, sha
from .source import Source

# Written on the declaration or on the definition only, so they are merged from both.
SPECIFIERS = {b"virtual", b"static", b"inline", b"explicit", b"constexpr", b"consteval", b"override", b"final",
              b"friend", b"extern", b"__inline", b"__forceinline"}
ATTRIBUTES = {b"__declspec", b"__attribute__", b"alignas"}
OPENING = {b"(": 1, b"[": 1, b"{": 1, b")": -1, b"]": -1, b"}": -1}
CLASS_TEMPLATES = {K.CLASS_TEMPLATE, K.CLASS_TEMPLATE_PARTIAL_SPECIALIZATION}
RECORDS = {K.CLASS_DECL, K.STRUCT_DECL, K.UNION_DECL} | CLASS_TEMPLATES


@lru_cache(maxsize=256)
def read_source(path):
    with open(path, "rb") as f:
        return Source(f.read())


def closing(tokens, i):
    """Index after the bracket that matches tokens[i]."""
    depth = 0
    while i < len(tokens):
        depth += OPENING.get(tokens[i], 0)
        i += 1
        if depth == 0:
            break
    return i


def closing_angle(tokens, i):
    depth = 0
    while i < len(tokens):
        token = tokens[i]
        if token in OPENING and OPENING[token] > 0:
            i = closing(tokens, i)
            continue
        depth += {b"<": 1, b">": -1, b">>": -2}.get(token, 0)
        i += 1
        if depth <= 0:
            break
    return i


def function_range(source, cursor):
    """Offsets of the definition, including the attributes written before it."""
    span = Span(cursor)
    return attribute_start(source, span.start), span.end


def attribute_start(source, start):
    """`start`, moved back over the attributes written before it."""
    tokens = source.tokens
    i = bisect_left(source.starts, start)
    while i > 0:
        last = tokens[i - 1][2]
        if last not in (b"]", b")"):
            break
        depth, j = 0, i - 1
        while j >= 0:
            depth -= OPENING.get(tokens[j][2], 0)
            if depth == 0:
                break
            j -= 1
        if last == b"]" and j >= 0 and j + 1 < i and tokens[j + 1][2] == b"[":
            i = j
        elif last == b")" and j > 0 and tokens[j - 1][2] in ATTRIBUTES:
            i = j - 1
        else:
            break
    return min(start, tokens[i][0]) if i < len(tokens) else start


def tokens_hash(source, cursor):
    """Every token of the definition, inactive #if branches included."""
    start, end = function_range(source, cursor)
    return sha([t[2].decode("utf-8", "replace") for t in source.slice(start, end)])


def head_of(source, cursor):
    """(start, end) of the declaration: up to the body or the constructor initializers."""
    start, end = function_range(source, cursor)
    span = Span(cursor)
    for child in cursor.get_children():
        if child.kind in (K.COMPOUND_STMT, K.CXX_TRY_STMT):
            body = Span(child).start
            if span.start < body <= end:
                end = body
            break
    depth, seen_parameters = 0, False
    for t_start, _, token in source.slice(span.start, end):
        depth += OPENING.get(token, 0)
        if token == b")" and depth == 0:
            seen_parameters = True
        elif token == b":" and depth == 0 and seen_parameters:
            return start, t_start
    return start, end


def parameters_of(cursor):
    return [c for c in cursor.get_children() if c.kind == K.PARM_DECL or c.kind in TEMPLATE_PARAMETERS]


class Head:
    """One declaration of a function, split so that moving it between a class and a file
    and renaming parameters change nothing."""

    def __init__(self, source, cursor):
        start, end = head_of(source, cursor)
        items = source.slice(start, end)
        tokens = [t[2] for t in items]
        offsets = [t[0] for t in items]
        removed = set()
        replaced = {}
        self.specifiers = set()
        self.defaults = {}
        parameters = parameters_of(cursor)
        outer, parent = [], cursor.semantic_parent
        while parent is not None and parent.kind != K.TRANSLATION_UNIT:
            if parent.kind in CLASS_TEMPLATES:
                outer.append(parent)
            parent = parent.semantic_parent

        # `template<...>` headers: those of enclosing classes are written only outside them.
        headers, i = [], 0
        while i + 1 < len(tokens) and tokens[i] == b"template" and tokens[i + 1] == b"<":
            after = closing_angle(tokens, i + 1)
            headers.append((i, after))
            i = after
        body_start = i
        own = cursor.kind == K.FUNCTION_TEMPLATE
        for first, after in headers[:len(headers) - 1 if own else len(headers)]:
            if outer:
                removed.update(range(first, after))

        # Default arguments and parameter names.
        names = {}
        for owner in outer:
            for n, child in enumerate(c for c in owner.get_children() if c.kind in TEMPLATE_PARAMETERS):
                if child.spelling:
                    names[child.spelling.encode()] = f"$C{n}"
        counts = {True: 0, False: 0}
        shared = 0
        for parameter in parameters:
            template = parameter.kind in TEMPLATE_PARAMETERS
            # An out-of-line definition also lists the parameters of its class, in the removed headers.
            if template and any(offsets[n] == parameter.location.offset for n in removed):
                if parameter.spelling:
                    names[parameter.spelling.encode()] = f"$C{shared}"
                shared += 1
                continue
            index = f"{'$T' if template else '$P'}{counts[template]}"
            counts[template] += 1
            span = Span(parameter)
            inside = [j for j, offset in enumerate(offsets) if span.start <= offset < span.end]
            if parameter.spelling:
                names[parameter.spelling.encode()] = index
                named = parameter.location.offset
                removed.update(j for j in inside if offsets[j] == named)
            depth = 0
            for j in inside:
                depth += OPENING.get(tokens[j], 0) + {b"<": 1, b">": -1, b">>": -2}.get(tokens[j], 0)
                if tokens[j] == b"=" and depth <= 0:
                    self.defaults[index] = b" ".join(tokens[j + 1:inside[-1] + 1])
                    removed.update(range(j, inside[-1] + 1))
                    break

        # The function's own `Class<T>::` qualifier.
        named = cursor.location.offset
        j = next((n for n, offset in enumerate(offsets) if offset == named), None)
        if j is not None:
            if j > 0 and tokens[j - 1] == b"~":
                j -= 1
            while j >= 2 and tokens[j - 1] == b"::":
                k = j - 2
                if tokens[k] in (b">", b">>"):
                    depth = 0
                    while k >= 0:
                        depth += {b">": 1, b">>": 2, b"<": -1}.get(tokens[k], 0)
                        k -= 1
                        if depth == 0:
                            break
                removed.update(range(k, j))
                j = k

        # Specifiers and attributes, outside of any brackets.
        i, depth = body_start, 0
        while i < len(tokens):
            token, after = tokens[i], i + 1
            if depth == 0 and i not in removed:
                if token in SPECIFIERS:
                    if after < len(tokens) and tokens[after] == b"(":
                        after = closing(tokens, after)
                    self.specifiers.add(b" ".join(tokens[i:after]))
                    removed.update(range(i, after))
                elif token in ATTRIBUTES and after < len(tokens) and tokens[after] == b"(":
                    after = closing(tokens, after)
                    self.specifiers.add(b" ".join(tokens[i:after]))
                    removed.update(range(i, after))
                elif token == b"[" and after < len(tokens) and tokens[after] == b"[":
                    after = closing(tokens, i)
                    self.specifiers.add(b" ".join(tokens[i:after]))
                    removed.update(range(i, after))
            for token in tokens[i:after]:
                depth += OPENING.get(token, 0)
            i = after

        for n, token in enumerate(tokens):
            if token in names and (n == 0 or tokens[n - 1] not in (b".", b"->", b"::")):
                replaced[n] = names[token].encode()
        self.core = [replaced.get(n, token) for n, token in enumerate(tokens) if n not in removed]


def signature_parts(cursor, source, source_of):
    """(parts for signature_shape, constraints that distinguish overloads).
    `source_of(cursor)` gives the Source of another declaration's file, or None."""
    head = Head(source, cursor)
    specifiers, defaults = set(head.specifiers), dict(head.defaults)
    canonical = cursor.canonical
    if canonical != cursor:
        other = source_of(canonical)
        if other is not None:
            declared = Head(other, canonical)
            specifiers |= declared.specifiers
            defaults.update(declared.defaults)
    if cursor.semantic_parent.kind in RECORDS:
        # Implied for a function defined inside its class, so moving it there is not a change.
        specifiers.discard(b"inline")
    parts = [b" ".join(head.core), *sorted(specifiers),
             *(name.encode() + b"=" + defaults[name] for name in sorted(defaults))]
    return [p.decode("utf-8", "replace") for p in parts], constraints(cursor, head.core, source_of)


def constraints(cursor, core, source_of):
    """requires clauses and constrained template parameters, which the USR leaves out."""
    found = requires_clauses(core)
    for parameter in parameters_of(cursor):
        source = source_of(parameter) if parameter.kind == K.TEMPLATE_TYPE_PARAMETER else None
        if source is not None:
            span = Span(parameter)
            tokens = [t[2] for t in source.slice(span.start, span.end)]
            if tokens and tokens[0] not in (b"class", b"typename"):
                found.append(tokens[0])
    parent = cursor.semantic_parent
    while parent is not None and parent.kind != K.TRANSLATION_UNIT:
        source = source_of(parent) if parent.kind in CLASS_TEMPLATES else None
        if source is not None:
            span = Span(parent)
            tokens = []
            for _, _, token in source.slice(span.start, span.end):
                if token == b"{":
                    break
                tokens.append(token)
            found += requires_clauses(tokens)
        parent = parent.semantic_parent
    return [f.decode("utf-8", "replace") for f in found]


def requires_clauses(tokens):
    found, i = [], 0
    while i < len(tokens):
        if tokens[i] != b"requires":
            i += 1
            continue
        j = i + 1
        while j < len(tokens):
            j = primary_end(tokens, j)
            if j < len(tokens) and tokens[j] in (b"&&", b"||"):
                j += 1
                continue
            break
        found.append(b" ".join(tokens[i:j]))
        i = j
    return found


def primary_end(tokens, i):
    """Index after the primary expression of a requires clause that starts at i."""
    if tokens[i] == b"(":
        return closing(tokens, i)
    if tokens[i] == b"requires":
        i += 1
        while i < len(tokens) and tokens[i] in (b"(", b"{"):
            i = closing(tokens, i)
        return i
    if tokens[i] == b"::":
        i += 1
    i += 1
    while i < len(tokens):
        if tokens[i] == b"<":
            i = closing_angle(tokens, i)
        elif tokens[i] == b"::":
            i += 2
        else:
            break
    return i
