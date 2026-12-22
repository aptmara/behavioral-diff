"""Every token outside the function definitions, split into items (types, members, includes, ...).

Each such token belongs to exactly one item, so that no change can be left out of the items."""

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

import clang.cindex as ci

from .clangx import FUNCTION_KINDS, K, SCOPE_KINDS, usr
from .docs import lead, tidy
from .function import Span, sha
from .head import attribute_start

MAX_TEXT = 8000
MAX_DOC = 300
MAX_NAME = 500
TYPES = {K.CLASS_DECL, K.STRUCT_DECL, K.UNION_DECL, K.ENUM_DECL, K.CLASS_TEMPLATE,
         K.CLASS_TEMPLATE_PARTIAL_SPECIALIZATION}
RECORDS = TYPES - {K.ENUM_DECL}
WALKED = SCOPE_KINDS | {K.ENUM_DECL, K.LINKAGE_SPEC, K.UNEXPOSED_DECL}
USINGS = {K.USING_DIRECTIVE, K.USING_DECLARATION, K.NAMESPACE_ALIAS}
ALIASES = {K.TYPEDEF_DECL, K.TYPE_ALIAS_DECL, K.TYPE_ALIAS_TEMPLATE_DECL}
PARAMETERS = {K.PARM_DECL, K.TEMPLATE_TYPE_PARAMETER, K.TEMPLATE_NON_TYPE_PARAMETER, K.TEMPLATE_TEMPLATE_PARAMETER}
CONTAINERS = {"namespace", "type"}
GROUPED = {"member", "variable", "constant", "alias", "declaration", "macro"}  # what one heading may cover
# Declarators that start at the same token (`int a, b;`) are one item.
MERGED = {"variable", "member", "alias", "constant", "declaration", "macro_use", "other"}
NO_DOC = {"directive", "inactive", "other", "access", "using", "forward"}
COMMENT_RE = re.compile(rb"//(?:\\\r?\n|[^\n])*|/\*.*?\*/", re.S)
TRAILING_RE = re.compile(rb"[ \t]*(?://+[/!]?<?|/\*+[!<]*)[ \t]*([^\r\n]*)")
# Comments that describe the line before them, and instructions to tools.
BEHIND = (b"///<", b"//!<", b"/**<", b"/*!<")
TOOL_RE = re.compile(r"\b(?:NOLINT\w*|clang-format|clang-tidy)\b")


@dataclass
class Declaration:
    start: int
    end: int
    kind: str
    name: str = ""
    scope: str = ""
    access: str = None
    function: str = None


def bodies(source, functions):
    """The ranges that are function bodies. A `= default` one that the compiler gave a body in this unit is
    a declaration like in the units that do not use it."""
    return [(start, end) for start, end in functions
            if [t[2] for t in source.slice(start, end)[-2:]] != [b"=", b"default"]]


def collect(cursors, rel_of, wanted, functions):
    """({rel: [Declaration]}, files whose declarations could not be read) by the walk of Unit.visit.
    `functions` is {rel: bodies()}."""
    found, failed = {rel: [] for rel in wanted}, {}
    defined = {rel: {start for start, _ in ranges} for rel, ranges in functions.items()}

    def walk(cursor):
        rel = rel_of(cursor)
        if rel is None:
            return
        if rel in found:
            try:
                declaration = describe(cursor, rel, defined[rel])
                if declaration:
                    found[rel].append(declaration)
            except Exception as error:
                failed[rel] = f"{type(error).__name__}: {error}"
        if cursor.kind in WALKED:
            for child in cursor.get_children():
                walk(child)

    for cursor in cursors:
        walk(cursor)
    return found, failed


def name_of(cursor, spelling=None):
    name = cursor.spelling if spelling is None else spelling
    return "" if name.startswith("(") or " at " in name else name


def scope_of(cursor):
    """(scope, whether an enclosing scope is unnamed)."""
    scopes, parent, anonymous = [], cursor.semantic_parent, False
    while parent is not None and parent.kind != K.TRANSLATION_UNIT:
        name = name_of(parent)
        if not name:
            anonymous = True
        elif parent.kind in SCOPE_KINDS or parent.kind == K.ENUM_DECL:
            scopes.append(name)
        parent = parent.semantic_parent
    return "::".join(reversed(scopes)), anonymous


def function_key(cursor, rel):
    """The key Unit.function gives to the definition, without the requires clauses."""
    key = usr(cursor)
    if scope_of(cursor)[1] or cursor.linkage in (ci.LinkageKind.INTERNAL, ci.LinkageKind.UNIQUE_EXTERNAL):
        key += "|" + rel
    return key


def describe(cursor, rel, defined):
    """The Declaration of a cursor, or None when it is no item of its own."""
    kind = cursor.kind
    name, key = None, None
    if kind in FUNCTION_KINDS:
        if cursor.extent.start.offset in defined:
            return None
        item, key = "declaration", function_key(cursor, rel)
    elif kind == K.FRIEND_DECL:
        children = list(cursor.get_children())
        target = next((c for c in children if c.kind in FUNCTION_KINDS), None)
        if target is not None:
            if target.extent.start.offset in defined:
                return None
            key, name = function_key(target, rel), target.spelling
        else:
            name = children[0].spelling.split()[-1] if children and children[0].spelling else ""
        item = "declaration"
    elif kind == K.NAMESPACE:
        item = "namespace"
    elif kind == K.LINKAGE_SPEC:
        item, name = "namespace", 'extern "C"'
    elif kind in TYPES:
        item = "type" if cursor.is_definition() else "forward"
        if kind in (K.CLASS_DECL, K.STRUCT_DECL, K.UNION_DECL):
            name = name_of(cursor, cursor.displayname)
    elif kind == K.FIELD_DECL:
        item = "member"
    elif kind == K.VAR_DECL:
        item = "member" if cursor.lexical_parent.kind in RECORDS else "variable"
    elif kind == K.ENUM_CONSTANT_DECL:
        item = "constant"
    elif kind in ALIASES:
        item = "alias"
    elif kind in USINGS:
        item = "using"
    elif kind == K.CXX_ACCESS_SPEC_DECL:
        item, name = "access", cursor.access_specifier.name.lower()
    elif kind == K.STATIC_ASSERT:
        item = "check"
    elif kind == K.UNEXPOSED_DECL:
        if any(c.kind.is_declaration() for c in cursor.get_children()):
            return None
        item = "other"
    elif kind.is_declaration() and kind not in PARAMETERS:
        item = "other"
    else:
        return None
    span = Span(cursor)
    access = None
    if item != "access" and kind != K.FRIEND_DECL:
        parent = cursor.lexical_parent
        if parent is not None and parent.kind in RECORDS:
            found = cursor.access_specifier.name.lower()
            access = found if found in ("public", "protected", "private") else None
    return Declaration(span.start, span.end, item, name_of(cursor) if name is None else name,
                       scope_of(cursor)[0], access, key)


def build(source, declarations, functions, inactive=(), macros=None):
    """The items of one file as dicts, parents before their children, in file order."""
    return assign(source, declarations, functions, inactive, macros)[0]


def assign(source, declarations, functions, inactive=(), macros=None):
    """(items, the index of the item of each token; None for the tokens of functions)."""
    macros = macros or {}
    tokens = source.tokens
    starts = source.starts
    count = len(tokens)

    def index(offset):
        return bisect_left(starts, offset)

    masked = [False] * count
    for start, end in functions:
        for i in range(index(start), index(end)):
            masked[i] = True

    directive_of = [None] * count
    directives = source.directives(0, len(source.data))
    for number, (offset, line) in enumerate(directives):
        first = index(offset)
        for i in range(first, first + len(line)):
            directive_of[i] = number

    region_of = [None] * count
    for number, (start, end) in enumerate(regions(source, inactive, directives,
                                                  [d.start for d in declarations] + [s for s, _ in functions])):
        for i in range(index(start), index(end)):
            region_of[i] = number

    hidden = [region_of[i] is not None or directive_of[i] is not None for i in range(count)]
    found = prepare(source, declarations, macros, masked, hidden, index)

    owner = [None] * count  # index in `items`
    items = []  # [Declaration, parent index]
    ranges = sorted(found, key=lambda d: (d.start, -d.end, d.kind not in CONTAINERS))
    for declaration in ranges:
        span = [i for i in range(index(declaration.start), index(declaration.end)) if not masked[i]]
        if not span:
            continue
        items.append([declaration, owner[span[0]]])
        for i in span:
            owner[i] = len(items) - 1

    # Tokens inside the braces of a container that none of its children took are not the container's.
    free = [o is None for o in owner]
    for number, (declaration, _) in enumerate(items):
        if declaration.kind not in CONTAINERS:
            continue
        body = braces(tokens, hidden, index(declaration.start), index(declaration.end))
        if body:
            for i in range(body[0] + 1, body[1]):
                if owner[i] == number and not hidden[i]:
                    free[i] = True

    def add(declaration, parent, taken):
        items.append([declaration, parent])
        for i in taken:
            owner[i] = len(items) - 1
            free[i] = False

    # Macro calls at the place of a declaration that produce no declaration of their own.
    for start, (end, *_) in sorted(macros.items()):
        first, last = index(start), index(end)
        if first >= last or not all(free[i] and not masked[i] and not hidden[i] for i in range(first, last)):
            continue
        if last < count and tokens[last][2] == b";" and free[last] and not masked[last]:
            last += 1
        add(Declaration(start, tokens[last - 1][1], "macro_use", tokens[first][2].decode("utf-8", "replace")),
            owner[first], range(first, last))

    i = 0
    while i < count:
        if not free[i] or masked[i] or hidden[i]:
            i += 1
            continue
        parent, j = owner[i], i
        while j < count and free[j] and not masked[j] and not hidden[j] and owner[j] == parent:
            j += 1
        declaration = Declaration(tokens[i][0], tokens[j - 1][1], "other",
                                  scope=inner_scope(items, parent))
        add(declaration, parent, range(i, j))
        i = j

    # Inactive regions and directives take precedence over declarations.
    for kind, group in (("inactive", region_of), ("directive", directive_of)):
        i = 0
        while i < count:
            number = group[i]
            if number is None or masked[i] or (kind == "directive" and region_of[i] is not None):
                i += 1
                continue
            j = i
            while j < count and group[j] == number and not masked[j]:
                j += 1
            declaration = Declaration(tokens[i][0], tokens[j - 1][1], kind)
            if kind == "directive":
                describe_directive(source, declaration, tokens[i:j])
            add(declaration, owner[i], range(i, j))
            i = j

    return emit(source, items, owner, hidden)


def inner_scope(items, parent):
    """The scope of what is written directly inside items[parent]."""
    while parent is not None:
        declaration = items[parent][0]
        if declaration.kind in CONTAINERS and declaration.name and declaration.name != 'extern "C"':
            return f"{declaration.scope}::{declaration.name}" if declaration.scope else declaration.name
        parent = items[parent][1]
    return ""


def describe_directive(source, declaration, line):
    word = line[1][2] if len(line) > 1 else b""
    if word in (b"include", b"import", b"include_next") and len(line) > 2:
        declaration.kind = "import"
        declaration.name = " ".join(source.data[line[2][0]:line[-1][1]].decode("utf-8", "replace").split())
    elif word in (b"define", b"undef") and len(line) > 2:
        declaration.kind = "macro"
        declaration.name = line[2][2].decode("utf-8", "replace")


def regions(source, inactive, directives, compiled):
    """The merged #if'ed out regions. A region with a declaration inside, and the include guard of the
    whole file, come from reading a header twice: the first reading compiled them."""
    compiled = sorted(compiled)
    kept = []
    for start, end in sorted(set(inactive)):
        n = bisect_right(compiled, start)
        if n < len(compiled) and compiled[n] < end:
            continue
        if is_include_guard(source, directives, start, end):
            continue
        if kept and start <= kept[-1][1]:
            kept[-1][1] = max(kept[-1][1], end)
        else:
            kept.append([start, end])
    return kept


def is_include_guard(source, directives, start, end):
    if not source.tokens or len(directives) < 2 or start > source.tokens[0][0] or end <= source.tokens[-1][0]:
        return False
    first, second = [t[2] for t in directives[0][1]], [t[2] for t in directives[1][1]]
    return (directives[0][0] == source.tokens[0][0] and first[1:2] == [b"ifndef"]
            and second[1:2] == [b"define"] and first[2:3] == second[2:3])


def prepare(source, declarations, macros, masked, hidden, index):
    """Declarations with their ranges completed: macro calls, `;`, attributes, shared starts."""
    tokens = source.tokens
    spans, reach = [], 0  # the outermost calls, so that both their starts and ends increase
    for start, end in sorted((start, end) for start, (end, *_) in macros.items()):
        if end > reach:
            spans.append((start, end))
            reach = end
    span_starts = [s for s, _ in spans]
    expanded = []
    for d in declarations:
        first = index(d.start)
        if first >= len(tokens) or masked[first] or hidden[first] or d.end <= d.start:
            continue
        if tokens[first][2] == b";":  # an empty declaration
            continue
        d = Declaration(**vars(d))
        n = bisect_right(span_starts, d.start) - 1
        if n >= 0 and d.end <= spans[n][1]:
            d = Declaration(spans[n][0], spans[n][1], "macro_use",
                            tokens[index(spans[n][0])][2].decode("utf-8", "replace"), d.scope)
        else:
            n = bisect_left(span_starts, d.end) - 1
            if n >= 0 and spans[n][0] > d.start and spans[n][1] > d.end:
                d.end = spans[n][1]
        expanded.append(d)

    merged = {}
    for d in expanded:
        key = (d.start, d.kind) if d.kind in MERGED else (d.start, d.kind, d.end, d.name)
        known = merged.get(key)
        if known is None:
            merged[key] = d
            continue
        known.end = max(known.end, d.end)
        names = known.name.split(", ")
        if d.name and d.name not in names:
            known.name = ", ".join(filter(None, [*names, d.name]))

    # `namespace a::b {` is one item: the inner names start at their `::`.
    for d in sorted((d for d in merged.values() if d.kind == "namespace"), key=lambda d: d.start, reverse=True):
        if tokens[index(d.start)][2] != b"::":
            continue
        outer = max((o for o in merged.values()
                     if o.kind == "namespace" and o.start < d.start and d.end <= o.end), key=lambda o: o.start)
        outer.name += "::" + d.name
        merged = {key: value for key, value in merged.items() if value is not d}

    taken = {index(d.start) for d in merged.values()}
    for d in merged.values():
        if d.kind not in CONTAINERS and d.kind != "access":
            d.end = source.close_brackets(d.start, d.end)
        i = index(d.end)
        if d.kind == "constant":
            if i < len(tokens) and tokens[i][2] == b",":
                d.end = tokens[i][1]
        elif d.kind == "access":
            if i < len(tokens) and tokens[i][2] == b":" and tokens[i - 1][2] != b":":
                d.end = tokens[i][1]
        elif tokens[i - 1][2] != b";":
            depth = 0
            while i < len(tokens) and not masked[i] and not hidden[i] and i not in taken:
                token = tokens[i][2]
                if token == b";" and depth == 0:
                    d.end = tokens[i][1]
                    break
                depth += {b"(": 1, b"[": 1, b")": -1, b"]": -1}.get(token, 0)
                # The `;` of a container follows its brace immediately.
                if d.kind in CONTAINERS or token in (b"{", b"}") or depth < 0:
                    break
                i += 1
        d.start = attribute_start(source, d.start)
    return list(merged.values())


def braces(tokens, hidden, first, last):
    """(index of the `{` of the body, index of its `}`) of a container, or None."""
    close = None
    for i in range(last - 1, first - 1, -1):
        if not hidden[i] and tokens[i][2] != b";":
            close = i if tokens[i][2] == b"}" else None
            break
    if close is None:
        return None
    depth = 0
    for i in range(close, first - 1, -1):
        if not hidden[i]:
            depth += {b"}": 1, b"{": -1}.get(tokens[i][2], 0)
            if depth == 0:
                return i, close
    return None


def emit(source, items, owner, hidden):
    tokens = source.tokens
    own = [[] for _ in items]
    for i, number in enumerate(owner):
        if number is not None:
            own[number].append(i)

    def kept_parent(number):
        while number is not None and not own[number]:
            number = items[number][1]
        return number

    children = {}
    for number, (_, parent) in enumerate(items):
        if own[number]:
            children.setdefault(kept_parent(parent), []).append(number)

    order, stack = [], [None]
    while stack:
        number = stack.pop()
        if number is not None:
            order.append(number)
        stack += sorted(children.get(number, ()), key=lambda n: (items[n][0].start, own[n][0]), reverse=True)
    position = {number: n for n, number in enumerate(order)}

    result, plain = [], {}  # plain: item -> docs_of
    for number in order:
        d, parent = items[number]
        first, last = own[number][0], own[number][-1]
        shaped = own[number]
        if d.kind == "constant" and tokens[last][2] == b",":
            shaped = shaped[:-1]
        inside = [items[n][0] for n in children.get(number, ())]
        parent = kept_parent(parent)
        item = {"kind": d.kind, "name": d.name, "scope": d.scope, "text": text_of(source, d, first, last, inside, hidden),
                "shape": sha([tokens[i][2].decode("utf-8", "replace") for i in shaped]),
                "line": source.line(tokens[first][0]), "end_line": source.line(tokens[last][1] - 1),
                "parent": None if parent is None else position[parent]}
        if d.kind == "using" and not d.name:  # `using namespace a::b`
            item["name"] = item["text"].split()[-1]
        item["name"] = cut(item["name"], MAX_NAME)
        if d.access:
            item["access"] = d.access
        if d.function:
            item["function"] = d.function
        if d.kind not in NO_DOC:
            above, trailing = docs_of(source, first, last, d.kind not in CONTAINERS)
            plain[len(result)] = above, trailing
            doc = (above[0] if above else None) or trailing
            if doc:
                item["doc"] = doc
        result.append(item)
    drop_headings(source, result, plain)
    for item in result:
        if "doc" in item:
            item["doc"] = cut(item["doc"], MAX_DOC)
    return result, [None if n is None else position[n] for n in owner]


def text_of(source, declaration, first, last, children, hidden):
    """The head of a container; the whole of anything else, with its children elided."""
    tokens = source.tokens
    if declaration.kind in ("inactive", "directive", "import", "macro", "other"):
        return source.text(tokens[first][0], tokens[last][1], limit=MAX_TEXT)
    start, end = declaration.start, declaration.end
    inside = source.slice(start, end)
    if declaration.kind == "namespace" and braces(tokens, hidden, bisect_left(source.starts, start),
                                                  bisect_left(source.starts, end)) is None:
        # Opened and closed by macros: what is written before the first child.
        end = min((child.start for child in children), default=end)
        return source.text(start, end, limit=MAX_TEXT)
    if declaration.kind in CONTAINERS:
        brace = next((t[0] for t in inside if t[2] == b"{"), None)
        end = end if brace is None else brace
        inside = source.slice(start, end)
    while inside and inside[-1][2] in (b";", b","):
        end = inside.pop()[0]
    holes = []
    for child in children:
        brace = next((t[0] for t in source.slice(child.start, child.end) if t[2] == b"{"), None)
        holes.append((child.start if brace is None else brace, child.end))
    return source.text(start, end, elided=holes, limit=MAX_TEXT)


def clean_comment(comment):
    text = comment.decode("utf-8", "replace")
    if text.startswith("//"):
        return re.sub(r"^//+[/!]?\s*", "", text).strip()
    body = text[2:-2].lstrip("*!")
    return re.sub(r"(?m)^\s*\*+ ?", "", body).strip()


def cut(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def drop_headings(source, items, above):
    """A plain comment above several like items that follow each other without a blank line may be the heading
    of them all. The first is then described by the comment at its end, or, when the next has no comment of its
    own either, by nothing."""
    lines = source.data.split(b"\n")
    siblings = {}
    for number, item in enumerate(items):
        siblings.setdefault(item["parent"], []).append(number)
    for numbers in siblings.values():
        for this, following in zip(numbers, numbers[1:]):
            comment, item, after = above.get(this), items[this], items[following]
            if not (comment and comment[0] and not comment[0][1] and item["kind"] in GROUPED
                    and after["kind"] == item["kind"]
                    and all(line.strip() for line in lines[item["end_line"]:after["line"] - 1])):  # no blank line
                continue
            if comment[1]:
                item["doc"] = comment[1]
            elif after["line"] - item["end_line"] <= 1 and "doc" not in after:
                del item["doc"]


def sentence(text):
    """The first sentence. One that ends inside a parenthesis is cut before it."""
    found = tidy(text)
    opening = max(found.rfind("（"), found.rfind("("))
    if opening > 0 and not re.search("[）)]", found[opening:]):
        found = tidy(found[:opening])
    return found


def summary_of(text):
    """The sentence of a comment, or None when it says nothing about what follows it."""
    if re.search(r"[@\\]file\b", text):
        return None
    brief = re.search(r"[@\\]brief\s+(.*?)(?=\n\s*\n|\n\s*[@\\]|\Z)", text, re.S)
    lines = [line.strip() for line in (brief[1] if brief else text).split("\n") if re.search(r"\w", line)]
    lines = [line for line in lines if not line.endswith((";", "{", "}")) and not TOOL_RE.search(line)]
    found = sentence(lead("\n".join(lines))) if lines else ""
    return found if re.search(r"\w", found) else None


def docs_of(source, first, last, trailing):
    """((the comment on the lines directly above, whether it is a formal one) or None,
    the comment at the end of the last line)."""
    tokens, data = source.tokens, source.data
    begin, above = tokens[first - 1][1] if first else 0, None
    gap = data[begin:tokens[first][0]]
    comments = list(COMMENT_RE.finditer(gap))
    if first:  # A comment on the line of the previous token belongs to that token.
        same = [c for c in comments if b"\n" not in gap[:c.start()]]
        comments = comments[len(same):]
        if same and same[-1][0].startswith(b"//"):
            # So do the `//` lines that go on below it in the same column.
            def column(comment):
                offset = begin + comment.start()
                return offset - data.rfind(b"\n", 0, offset)

            previous = same[-1]
            while (comments and comments[0][0].startswith(b"//") and column(comments[0]) == column(same[-1])
                   and gap[previous.end():comments[0].start()].count(b"\n") == 1):
                previous = comments.pop(0)
    block, below = [], len(gap)
    for comment in reversed(comments):
        between = gap[comment.end():below]
        if between.strip() or between.count(b"\n") > 1:  # a blank line, or code
            break
        line = comment[0].startswith(b"//")
        if block and (not line or not block[0].startswith(b"//")):
            break
        if comment[0].startswith(BEHIND):
            break
        block.insert(0, comment[0].rstrip())
        below = comment.start()
    if block:
        found = summary_of("\n".join(map(clean_comment, block)))
        if found:
            above = found, block[0].startswith((b"///", b"//!", b"/**", b"/*!"))
    if not trailing:
        return above, None
    rest = data[tokens[last][1]:].split(b"\n", 1)[0]
    match = TRAILING_RE.match(rest)
    if not match:
        return above, None
    return above, summary_of(match[1].split(b"*/")[0].decode("utf-8", "replace").strip())
