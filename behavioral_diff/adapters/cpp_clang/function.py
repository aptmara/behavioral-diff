"""Facts of one function: shapes, statement tree, comparisons and state accesses."""

import hashlib
import posixpath
import re

from .clangx import (ANONYMOUS_AT, INTEGERS, K, SIGNED, T, binary_operator, evaluate, full_type_name, is_local, shape_usr,
                     spelling_offset, type_name, unary_operator)

TRANSPARENT = {K.UNEXPOSED_EXPR, K.PAREN_EXPR}
CASTS = {K.CSTYLE_CAST_EXPR, K.CXX_STATIC_CAST_EXPR, K.CXX_DYNAMIC_CAST_EXPR,
         K.CXX_REINTERPRET_CAST_EXPR, K.CXX_CONST_CAST_EXPR, K.CXX_FUNCTIONAL_CAST_EXPR}
NUMBER_LITERALS = {K.INTEGER_LITERAL, K.FLOATING_LITERAL, K.CHARACTER_LITERAL, K.CXX_BOOL_LITERAL_EXPR,
                   K.IMAGINARY_LITERAL}
RELATIONS = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "==", "!=": "!="}
EXITS = {K.RETURN_STMT, K.BREAK_STMT, K.CONTINUE_STMT, K.CXX_THROW_EXPR}
COMPOUND_OPERATOR = re.compile(r"operator(\+|-|\*|/|%|&|\||\^|<<|>>)=$|operator(\+\+|--)$")
DATE_TIME = re.compile(r'"([A-Z][a-z]{2}[ \d]\d\d{4}|\d\d:\d\d:\d\d)"$')
LOCATION_BUILTINS = {"__builtin_LINE", "__builtin_COLUMN", "__builtin_FILE", "__builtin_FUNCTION"}
LOCAL_DECLARATIONS = {K.STRUCT_DECL, K.CLASS_DECL, K.ENUM_DECL, K.UNION_DECL, K.CLASS_TEMPLATE,
                      K.TYPEDEF_DECL, K.TYPE_ALIAS_DECL, K.STATIC_ASSERT}
# libclang shows nothing of what these say, so their tokens are part of the shape.
OPAQUE_KINDS = {K.UNEXPOSED_DECL, K.ASM_STMT, K.MS_ASM_STMT, K.STATIC_ASSERT, K.CONCEPT_SPECIALIZATION_EXPR,
                K.REQUIRES_EXPR}


def sha(parts):
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def strip(cursor):
    """Skip parentheses and implicit conversions."""
    while cursor.kind in TRANSPARENT:
        children = list(cursor.get_children())
        if len(children) != 1:
            break
        cursor = children[0]
    return cursor


def is_void_cast_or_name(cursor):
    if cursor.kind != K.CSTYLE_CAST_EXPR or cursor.type.kind != T.VOID:
        return False
    children = list(cursor.get_children())
    return len(children) == 1 and strip(children[0]).kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR)


class Span:
    __slots__ = ("start", "end", "line", "end_line")

    def __init__(self, cursor):
        extent = cursor.extent
        first, last = extent.start, extent.end
        self.start, self.end = first.offset, last.offset
        self.line, self.end_line = first.line, last.line
        if self.end <= self.start:
            # Inside a macro argument the expansion range is empty: use the spelled one.
            self.start = spelling_offset(first)
            self.end = spelling_offset(last)


class FileContext:
    """What a function walk needs to know about the file that contains it."""

    def __init__(self, rel, source, macros, location_macros):
        self.rel = rel
        self.source = source
        self.macros = macros  # start offset -> (end offset, defined in a system header, definition)
        self.location_macros = location_macros  # definition -> {"line", "counter"} it depends on

    def in_system_macro(self, cursor):
        """True for a token that comes from the body of a system header macro."""
        offset = cursor.extent.start.offset
        if spelling_offset(cursor.extent.start) != offset:
            return False
        return any(system and start <= offset < end for start, (end, system, _) in self.macros.items())


class Shapes:
    def __init__(self, context, in_template):
        self.context = context
        self.in_template = in_template

    def shape(self, *cursors, tag="", full=False):
        parts = [tag]
        for cursor in cursors:
            self.walk(cursor, parts, full)
        return sha(parts)

    def walk(self, cursor, parts, full):
        kind = cursor.kind
        if kind == K.NAMESPACE_REF:
            return
        if kind == K.PAREN_EXPR:
            for child in cursor.get_children():
                self.walk(child, parts, full)
            return
        children = list(cursor.get_children())
        implicit = False
        if kind == K.UNEXPOSED_EXPR and len(children) == 1:
            # An implicit conversion covers exactly the text of its operand.
            outer, inner = Span(cursor), Span(children[0])
            implicit = (outer.start, outer.end) == (inner.start, inner.end)
            if implicit and type_name(cursor.type) == type_name(children[0].type):
                self.walk(children[0], parts, full)
                return
        parts.append("(" + kind.name)
        if kind == K.STRING_LITERAL:
            # The array length of __FILE__ depends on where the sources are checked out.
            parts.append(re.sub(r"\[\d+\]", "[]", type_name(cursor.type)))
        elif kind.is_expression():
            parts.append(type_name(cursor.type))
        if kind in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
            parts.append(binary_operator(cursor))
        elif kind == K.UNARY_OPERATOR:
            parts.append(unary_operator(cursor))
        elif kind in NUMBER_LITERALS:
            parts.append(self.number(cursor))
        elif kind == K.STRING_LITERAL:
            parts.append(self.string(cursor))
        elif kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR, K.CALL_EXPR, K.MEMBER_REF):
            ref = cursor.referenced
            if ref is not None and cursor.spelling in LOCATION_BUILTINS:
                parts.append("<LOCATION>")
            elif ref is not None:
                # A constructor of an unnamed type is spelled with the path of its file.
                parts.append("local:" + ANONYMOUS_AT.sub(r"(\1)", ref.spelling) if is_local(ref) else shape_usr(ref))
            else:
                parts.append(cursor.spelling or self.tokens(cursor))
            if kind == K.MEMBER_REF_EXPR:
                children = [c for c in children if strip(c).kind != K.CXX_THIS_EXPR]
        elif kind == K.VAR_DECL:
            parts += [cursor.spelling, full_type_name(cursor.type), cursor.storage_class.name, cursor.tls_kind.name]
            children = [c for c in children if c.kind not in (K.TYPE_REF, K.TEMPLATE_REF)]
        elif kind in (K.TYPE_REF, K.PARM_DECL):
            parts += [cursor.spelling if kind == K.PARM_DECL else "", type_name(cursor.type)]
        elif kind in (K.TEMPLATE_REF, K.OVERLOADED_DECL_REF, K.LABEL_REF, K.LABEL_STMT):
            parts.append(cursor.spelling)
        elif kind in CASTS:
            parts.append(type_name(cursor.type))
        elif kind == K.LAMBDA_EXPR:
            # The capture list is not exposed by libclang.
            span = Span(cursor)
            introducer = []
            for _, _, token in self.context.source.slice(span.start, span.end):
                introducer.append(token.decode("utf-8", "replace"))
                if token == b"]":
                    break
            parts += introducer
            if not full:
                children = [c for c in children if c.kind != K.COMPOUND_STMT]
        elif kind in (K.CXX_UNARY_EXPR, K.CXX_NEW_EXPR, K.CXX_DELETE_EXPR) or (kind.is_expression() and not children) \
                or (kind == K.UNEXPOSED_EXPR and not implicit) or kind in OPAQUE_KINDS:
            if kind != K.CXX_THIS_EXPR:
                parts.append(self.tokens(cursor))
        if kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR, K.OVERLOADED_DECL_REF):
            parts += self.template_arguments(cursor)
        elif kind == K.CXX_FOR_RANGE_STMT:
            parts.append(self.range_init(cursor))
        for child in children:
            self.walk(child, parts, full)
        parts.append(")")

    def template_arguments(self, cursor):
        """The written template arguments: libclang does not list them for references."""
        span = Span(cursor)
        # From the name on: what a base expression spells is in the children.
        tokens = [t[2] for t in self.context.source.slice(spelling_offset(cursor.location), span.end)]
        if tokens[1:2] != [b"<"]:
            return []
        return [b" ".join(tokens[1:]).decode("utf-8", "replace")]

    def range_init(self, cursor):
        """The init statement of `for (init; x : range)`, which libclang does not list."""
        source, span = self.context.source, Span(cursor)
        parens = source.parens(span.start, span.end)
        cuts = source.semicolons(parens[0] + 1, parens[1]) if parens else []
        if not cuts:
            return ""
        return " ".join(t[2].decode("utf-8", "replace") for t in source.slice(parens[0] + 1, cuts[0]))

    def tokens(self, cursor):
        span = Span(cursor)
        return " ".join(t[2].decode("utf-8", "replace") for t in self.context.source.slice(span.start, span.end))

    def spelled(self, cursor):
        """The source bytes where the token was written (the macro name for macro bodies)."""
        start = spelling_offset(cursor.extent.start)
        data = self.context.source.data
        return data[start:start + 4096]

    def number(self, cursor):
        head = self.spelled(cursor)
        value = evaluate(cursor)
        if head.startswith((b"__LINE__", b"__COUNTER__")):
            return "<LINE>"
        direct = re.match(rb"\.?\d|'|[uUL]8?'|true\b|false\b", head)
        if not direct and cursor.kind == K.INTEGER_LITERAL:
            macro = self.context.macros.get(spelling_offset(cursor.extent.start))
            depends = self.context.location_macros(macro[2]) if macro else ()
            extent = cursor.extent
            # A macro using __LINE__ may also contain ordinary constants: only the line itself is one.
            if "counter" in depends or ("line" in depends and isinstance(value, int)
                                        and extent.start.line <= value <= extent.end.line):
                return "<LINE>"
        return repr(value) if value is not None else self.tokens(cursor)

    def string(self, cursor):
        value = cursor.spelling
        head = self.spelled(cursor)
        if head.startswith((b"__FILE__", b"__FILE_NAME__")):
            return "<FILE>"
        if head.startswith((b"__DATE__", b"__TIME__", b"__TIMESTAMP__")):
            return "<TIME>"
        if re.match(rb'(u8|[uUL])?R?"', head):
            return value
        body = value[value.find('"') + 1:-1].replace("\\\\", "/").replace("\\", "/").lower()
        if "/" in body:  # `#include "../x.h"` leaves the ".." in __FILE__
            body = posixpath.normpath(body)
        path = self.context.rel.lower()
        if body and (body == path or body.endswith("/" + path) or
                     (path.endswith("/" + body) and "." in body) or body == path.rsplit("/", 1)[-1]):
            return "<FILE>"
        if DATE_TIME.search(value):
            return "<TIME>"
        # Stringized macro arguments keep the author's spacing, which is only formatting.
        return "".join(value.split())


class FunctionWalker:
    def __init__(self, context, cursor, in_template):
        self.context = context
        self.source = context.source
        self.cursor = cursor
        self.in_template = in_template
        self.shapes = Shapes(context, in_template)
        self.nodes = []
        self.orders = {}
        self.accesses = {}
        self.unresolved = {}

    # ---- statement tree -------------------------------------------------

    def run(self):
        for child in self.cursor.get_children():
            if child.kind in (K.COMPOUND_STMT, K.CXX_TRY_STMT):
                for ref, expr in self.initializers():
                    self.initializer(ref, expr)
                self.statement(child, None, "body")
                self.access(child, "read")
        unresolved = sorted(self.unresolved.values(), key=lambda u: (u["line"], u["text"], u["reason"]))
        accesses = [{"name": name, "mode": mode, "line": line}
                    for (name, mode), line in self.accesses.items()]
        accesses.sort(key=lambda a: (a["line"], a["name"], a["mode"]))
        return self.nodes, accesses, unresolved

    def initializers(self):
        """(member or base reference, value) of the constructor initializers."""
        if self.cursor.kind not in (K.CONSTRUCTOR, K.FUNCTION_TEMPLATE):
            return []
        children = list(self.cursor.get_children())
        body = next(Span(c).start for c in children if c.kind in (K.COMPOUND_STMT, K.CXX_TRY_STMT))
        colon = self.source.initializer_colon(self.cursor.location.offset, body)
        if colon is None:
            return []
        refs, values = [], []
        for child in children:
            span = Span(child)
            # The value initialization of `m()` has no extent at all.
            if span.end and span.start <= colon:
                continue
            if child.kind in (K.MEMBER_REF, K.TYPE_REF, K.TEMPLATE_REF):
                refs.append(child)
            elif child.kind.is_expression() and refs:
                values.append((child, len(refs)))
        found = []
        for expr, count in values:
            span = Span(expr)
            # A template argument of a base (`B<3>(1)`) lies inside the initializer itself.
            if any(other is not expr and Span(other).start <= span.start and span.end <= Span(other).end
                   for other, _ in values):
                continue
            named = [r for r in refs[:count] if span.end and Span(r).start >= span.start]
            found.append((named[0] if named else refs[count - 1], expr))
        return found

    def initializer(self, ref, expr):
        span, first = Span(expr), Span(ref)
        if span.end:
            start = min(first.start, span.start)
            end = self.source.close_brackets(start, max(span.end, first.end))
            end_line = span.end_line
        else:
            start, end_line = first.start, first.end_line
            # `m` and the following `(` or `{`.
            end = self.source.close_brackets(start, self.source.slice(first.end, len(self.source.data))[0][1])
        lambdas = self.lambdas(expr)
        node = self.add(None, "body", "assign", self.shapes.shape(ref, expr, tag="init"),
                        self.source.text(start, end, self.holes(lambdas)), first.line, end_line,
                        branches=self.branches(expr), **self.value_facts(expr))
        self.lambda_children(node, lambdas)
        if ref.kind == K.MEMBER_REF and ref.referenced is not None:
            self.record(ref.referenced, "write", first.line)
        self.access(expr, "read")

    def add(self, parent, slot, kind, shape, text, line, end_line, branches=0, comparisons=(), booleans=()):
        order = self.orders.get((parent, slot), 0)
        self.orders[(parent, slot)] = order + 1
        node_id = f"N{len(self.nodes) + 1}"
        self.nodes.append({"id": node_id, "parent": parent, "slot": slot, "order": order, "kind": kind,
                           "shape": shape, "text": text, "line": line, "end_line": end_line,
                           "branches": branches, "comparisons": list(comparisons), "booleans": list(booleans)})
        return node_id

    def lambdas(self, *cursors):
        found = []

        def visit(c):
            if c.kind == K.LAMBDA_EXPR:
                body = next((x for x in c.get_children() if x.kind == K.COMPOUND_STMT), None)
                if body is not None:
                    found.append(body)
                return
            for child in c.get_children():
                visit(child)

        for cursor in cursors:
            visit(cursor)
        return found

    def holes(self, lambdas):
        return [(s.start, s.end) for s in map(Span, lambdas)]

    def lambda_children(self, node, lambdas):
        for body in lambdas:
            self.statement(body, node, "lambda")

    def branches(self, *cursors):
        count = 0

        def visit(c):
            nonlocal count
            if c.kind == K.LAMBDA_EXPR:
                return
            if (c.kind == K.CONDITIONAL_OPERATOR or
                    (c.kind == K.BINARY_OPERATOR and binary_operator(c) in ("&&", "||"))):
                if not self.context.in_system_macro(c):
                    count += 1
            for child in c.get_children():
                visit(child)

        for cursor in cursors:
            visit(cursor)
        return count

    def is_macro_statement(self, span):
        macro = self.context.macros.get(span.start)
        return macro is not None and macro[0] >= span.end

    def statement(self, c, parent, slot):
        kind = c.kind
        if kind == K.COMPOUND_STMT:
            for child in c.get_children():
                self.statement(child, parent, slot)
            return
        if kind == K.NULL_STMT or is_void_cast_or_name(c):
            return
        span = Span(c)
        if self.is_macro_statement(span):
            self.opaque(c, span, parent, slot)
        elif kind == K.IF_STMT:
            self.if_statement(c, span, parent, slot)
        elif kind in (K.FOR_STMT, K.CXX_FOR_RANGE_STMT, K.WHILE_STMT, K.DO_STMT):
            self.loop(c, span, parent, slot)
        elif kind == K.SWITCH_STMT:
            self.switch(c, span, parent, slot)
        elif kind in (K.CASE_STMT, K.DEFAULT_STMT):
            # A case label nested inside another statement of a switch body.
            self.case_labels(c, parent, slot)
        elif kind == K.CXX_TRY_STMT:
            self.try_statement(c, span, parent, slot)
        elif kind == K.LABEL_STMT:
            # Where a goto lands is part of the flow.
            self.add(parent, slot, "other", sha(["label", c.spelling]), f"{c.spelling}:", span.line, span.line)
            for child in c.get_children():
                self.statement(child, parent, slot)
        elif kind == K.DECL_STMT:
            self.declaration(c, span, parent, slot)
        else:
            self.simple(c, span, parent, slot)

    def opaque(self, c, span, parent, slot):
        def exits(x):
            return x.kind in (K.RETURN_STMT, K.CXX_THROW_EXPR) or any(map(exits, x.get_children()))

        self.add(parent, slot, "exit" if exits(c) else "call", self.shapes.shape(c, tag="macro", full=True),
                 self.source.text(span.start, span.end), span.line, span.end_line, branches=self.branches(c))

    def simple(self, c, span, parent, slot):
        inner = strip(c)
        kind = "other"
        if c.kind in EXITS or inner.kind == K.CXX_THROW_EXPR:
            kind = "exit"
        elif inner.kind == K.COMPOUND_ASSIGNMENT_OPERATOR:
            kind = "assign"
        elif inner.kind == K.BINARY_OPERATOR:
            if binary_operator(inner) == "=":
                kind = "assign"
        elif inner.kind == K.UNARY_OPERATOR:
            if unary_operator(inner).removeprefix("post") in ("++", "--"):
                kind = "assign"
        elif inner.kind == K.CALL_EXPR:
            name = inner.spelling
            kind = "assign" if name == "operator=" or COMPOUND_OPERATOR.match(name) else "call"
        lambdas = self.lambdas(c)
        node = self.add(parent, slot, kind, self.shapes.shape(c),
                        self.source.text(span.start, span.end, self.holes(lambdas)),
                        span.line, span.end_line, branches=self.branches(c),
                        **self.value_facts(self.value_of(kind, c)))
        self.lambda_children(node, lambdas)

    def value_of(self, kind, c):
        """The returned value of an exit, or the right hand side of an assignment."""
        if kind == "exit":
            return next(c.get_children(), None) if c.kind == K.RETURN_STMT else None
        inner = strip(c)
        if kind != "assign" or inner.kind == K.UNARY_OPERATOR:
            return None
        children = list(inner.get_children())
        if inner.kind == K.CALL_EXPR:
            # operator calls: object, callee, argument (none for ++ and --).
            arguments = list(inner.get_arguments())
            return arguments[-1] if len(children) >= 3 and arguments else None
        return children[-1]

    def value_facts(self, expr):
        """Candidate values of a non-condition node: only if it compares an integer."""
        comparisons, booleans = [], []
        while expr is not None:
            expr = strip(expr)
            if expr.kind != K.INIT_LIST_EXPR:
                self.decompose(expr, comparisons, booleans)
                break
            items = list(expr.get_children())
            expr = items[0] if len(items) == 1 else None
        return {"comparisons": comparisons, "booleans": booleans if comparisons else []}

    def declaration(self, c, span, parent, slot):
        previous, first = None, None
        for decl in c.get_children():
            if decl.kind not in (K.VAR_DECL, K.UNEXPOSED_DECL):
                if decl.kind in LOCAL_DECLARATIONS:
                    d = Span(decl)
                    shape = sha([self.shapes.shape(decl, full=True), self.shapes.tokens(decl)])
                    self.add(parent, slot, "other", shape,
                             self.source.text(d.start, d.end), d.line, d.end_line)
                continue
            d = Span(decl)
            lambdas = self.lambdas(decl)
            holes = self.holes(lambdas)
            if previous is None:
                text = self.source.text(d.start, d.end, holes)
                first = (d.start, decl.location.offset)
            else:
                # Later declarators share the type written before the first name.
                tail = self.source.text(previous, d.end, holes).lstrip(", ")
                text = f"{self.source.text(*first)} {tail}"
            value = None
            for child in decl.get_children():
                if child.kind.is_expression():
                    value = child
            node = self.add(parent, slot, "declare", self.shapes.shape(decl), text,
                            d.line if previous else span.line, d.end_line, branches=self.branches(decl),
                            **self.value_facts(value))
            self.lambda_children(node, lambdas)
            previous = d.end

    def split_head(self, c, span):
        """Children before and after the statement's closing parenthesis."""
        children = list(c.get_children())
        parens = self.source.parens(span.start, span.end)
        if parens:
            head = [x for x in children if Span(x).start < parens[1]]
            body = children[len(head):]
            if body:
                return head, body, parens
        return None, children, parens

    def condition(self, c, span, parent, slot, kind, head, parens, tag, condition):
        lambdas = self.lambdas(*head)
        if c.kind == K.CXX_FOR_RANGE_STMT:
            tag += self.shapes.range_init(c)
        if parens:
            text = self.source.text(parens[0] + 1, parens[1], self.holes(lambdas))
        elif condition is not None:
            s = Span(condition)
            text = self.source.text(s.start, s.end, self.holes(lambdas))
        else:
            text = ""
        comparisons, booleans = [], []
        if condition is not None:
            self.decompose(condition, comparisons, booleans)
        node = self.add(parent, slot, kind, self.shapes.shape(*head, tag=tag), text, span.line, span.end_line,
                        branches=1 + self.branches(*head), comparisons=comparisons, booleans=booleans)
        self.lambda_children(node, lambdas)
        return node

    def if_statement(self, c, span, parent, slot):
        head, body, parens = self.split_head(c, span)
        if head is None:
            count = 2 if len(body) >= 3 else 1
            head, body = body[:-count], body[-count:]
        condition = head[-1] if head else None
        tag = "if constexpr" if any(t[2] == b"constexpr" for t in
                                    self.source.slice(span.start, parens[0] if parens else span.start)) else "if"
        node = self.condition(c, span, parent, slot, "condition", head, parens, tag, condition)
        for branch, statement in zip(("then", "else"), body):
            self.statement(statement, node, branch)

    def loop(self, c, span, parent, slot):
        children = list(c.get_children())
        if not children:
            return
        tag = c.kind.name
        condition = None
        if c.kind == K.DO_STMT:
            body, head = children[0], children[1:]
            condition = head[-1] if head else None
            parens = self.source.parens(Span(body).end, span.end) or self.source.parens(span.start, span.end)
        else:
            head, rest, parens = self.split_head(c, span)
            if head is None:
                head, rest = rest[:-1], rest[-1:]
            body = rest[-1]
            if c.kind == K.WHILE_STMT:
                condition = head[-1] if head else None
            elif c.kind == K.FOR_STMT and parens:
                cuts = self.source.semicolons(parens[0] + 1, parens[1])
                # Which of init; condition; increment are present is part of the shape.
                sections = [sum(Span(x).start >= cut for cut in cuts) for x in head]
                if len(cuts) == 1:
                    # The init statement's own semicolon belongs to its extent only at depth 0.
                    sections = [0 if Span(x).start < cuts[0] else 1 for x in head]
                tag += "".join(map(str, sections))
                condition = next((x for x, s in zip(head, sections) if s == 1), None)
        node = self.condition(c, span, parent, slot, "loop", head, parens, tag, condition)
        self.statement(body, node, "body")

    def switch(self, c, span, parent, slot):
        head, body, parens = self.split_head(c, span)
        if head is None:
            head, body = body[:-1], body[-1:]
        lambdas = self.lambdas(*head)
        text = self.source.text(parens[0] + 1, parens[1], self.holes(lambdas)) if parens else ""
        node = self.add(parent, slot, "switch", self.shapes.shape(*head, tag="switch"), text,
                        span.line, span.end_line, branches=self.branches(*head))
        self.lambda_children(node, lambdas)
        current = None
        for block in body:
            statements = list(block.get_children()) if block.kind == K.COMPOUND_STMT else [block]
            for statement in statements:
                if statement.kind in (K.CASE_STMT, K.DEFAULT_STMT):
                    current = self.case_labels(statement, node, "case")
                else:
                    self.statement(statement, current or node, "body")

    def case_labels(self, c, parent, slot):
        """`case A: case B: stmt` is nested in the AST; make sibling case nodes."""
        while True:
            children = list(c.get_children())
            span = Span(c)
            if c.kind == K.CASE_STMT:
                values, statement = children[:-1], children[-1]
                value = Span(values[0])
                text = "case " + self.source.text(value.start, Span(values[-1]).end)
                shape = self.shapes.shape(*values, tag="case")
            else:
                statement, text, shape = children[-1], "default", sha(["default"])
            node = self.add(parent, slot, "case", shape, text, span.line, span.end_line, branches=1)
            if statement.kind not in (K.CASE_STMT, K.DEFAULT_STMT):
                self.statement(statement, node, "body")
                return node
            c = statement

    def try_statement(self, c, span, parent, slot):
        node = self.add(parent, slot, "try", sha(["try"]), "try", span.line, span.end_line)
        for child in c.get_children():
            if child.kind == K.CXX_CATCH_STMT:
                s = Span(child)
                parts = list(child.get_children())
                parens = self.source.parens(s.start, s.end)
                declared = [x for x in parts if x.kind == K.VAR_DECL]
                text = self.source.text(s.start, parens[1] + 1) if parens else "catch"
                handler = self.add(node, "catch", "other", self.shapes.shape(*declared, tag="catch"), text,
                                   s.line, s.end_line)
                for x in parts:
                    if x.kind == K.COMPOUND_STMT:
                        self.statement(x, handler, "body")
            else:
                self.statement(child, node, "body")

    # ---- comparisons ----------------------------------------------------

    def decompose(self, c, comparisons, booleans):
        c = strip(c)
        if c.kind == K.BINARY_OPERATOR:
            operator = binary_operator(c)
            sides = list(c.get_children())
            if operator in ("&&", "||"):
                for side in sides:
                    self.decompose(side, comparisons, booleans)
            elif operator in RELATIONS and len(sides) == 2:
                found = (self.comparison(sides[0], sides[1], operator) or
                         self.comparison(sides[1], sides[0], RELATIONS[operator]))
                if found:
                    comparisons.append(found)
        elif c.kind == K.UNARY_OPERATOR and unary_operator(c) == "!":
            for child in c.get_children():
                self.decompose(child, comparisons, booleans)
        elif c.kind == K.VAR_DECL:
            return
        elif c.type.get_canonical().kind == T.BOOL and self.is_simple_boolean(c):
            span = Span(c)
            booleans.append(self.source.text(span.start, span.end))

    def is_simple_boolean(self, c):
        if c.kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR):
            return True
        ref = c.referenced if c.kind == K.CALL_EXPR else None
        return ref is not None and ref.kind == K.CXX_METHOD and not list(c.get_arguments())

    def constant(self, c):
        inner = strip(c)
        if inner.type.get_canonical().kind not in INTEGERS:
            return None
        if self.in_template:
            # Evaluating a value dependent expression can crash libclang.
            literal = inner
            if literal.kind == K.UNARY_OPERATOR:
                literal = strip(next(literal.get_children()))
            if literal.kind not in NUMBER_LITERALS:
                return None
        value = evaluate(inner)
        return value if isinstance(value, int) else None

    def comparison(self, operand, constant, operator):
        value = self.constant(constant)
        original = strip(operand)
        kind = original.type.get_canonical().kind
        if value is None or kind not in INTEGERS or self.constant(operand) is not None:
            return None
        bits = original.type.get_canonical().get_size() * 8
        signed = kind in SIGNED
        low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        converted = operand.type.get_canonical()
        certain = True
        if converted.kind in INTEGERS:
            converted_signed = converted.kind in SIGNED
            widened = converted_signed and converted.get_size() * 8 > bits
            certain = (converted_signed == signed or widened) and (converted_signed or value >= 0)
        span = Span(original)
        return {"operand": self.source.text(span.start, span.end), "op": operator, "constant": str(value),
                "min": str(low), "max": str(high), "certain": certain}

    # ---- state accesses -------------------------------------------------

    def record(self, field, mode, line):
        owners = []
        parent = field.semantic_parent
        while parent is not None and parent.kind not in (K.TRANSLATION_UNIT, K.NAMESPACE) \
                and parent.kind not in (K.FUNCTION_DECL, K.CXX_METHOD):
            if parent.spelling and not parent.spelling.startswith("("):
                owners.append(parent.spelling)
            parent = parent.semantic_parent
        key = ("::".join([*reversed(owners), field.spelling]), mode)
        self.accesses[key] = min(line, self.accesses.get(key, line))

    def flag(self, c, reason):
        span = Span(c)
        text = self.source.text(span.start, span.end, self.holes(self.lambdas(c)))
        current = self.unresolved.get((text, reason))
        if current is None or span.line < current["line"]:
            self.unresolved[(text, reason)] = {"text": text, "line": span.line, "reason": reason}

    def field_base(self, c):
        """(is a field access, base expression, base is this/local/parameter)."""
        ref = c.referenced if c.kind == K.MEMBER_REF_EXPR else None
        if ref is None or ref.kind != K.FIELD_DECL:
            return False, None, False
        base = next(c.get_children(), None)
        if base is None:
            return True, None, True
        inner = strip(base)
        if inner.kind == K.UNARY_OPERATOR and unary_operator(inner) == "*":
            inner = strip(next(inner.get_children()))
        direct = inner.kind == K.CXX_THIS_EXPR
        if inner.kind == K.DECL_REF_EXPR and inner.referenced is not None:
            direct = inner.referenced.kind in (K.VAR_DECL, K.PARM_DECL) and is_local(inner.referenced)
        return True, base, direct

    def member_of(self, c):
        """The tracked member that writing through this lvalue would modify, or None."""
        c = strip(c)
        is_field, base, direct = self.field_base(c)
        if is_field:
            if direct:
                return c
            if strip(base).type.get_canonical().kind == T.POINTER:
                return None
            return self.member_of(base)
        if c.kind == K.ARRAY_SUBSCRIPT_EXPR:
            base = strip(next(c.get_children()))
            if base.type.get_canonical().kind == T.CONSTANTARRAY:
                return self.member_of(base)
        return None

    def access(self, c, mode):
        kind = c.kind
        if kind == K.CXX_UNARY_EXPR:
            return
        if kind == K.MEMBER_REF_EXPR:
            is_field, base, direct = self.field_base(c)
            if is_field:
                if direct:
                    self.record(c.referenced, mode, c.location.line)
                elif strip(base).type.get_canonical().kind == T.POINTER:
                    self.access(base, "read")
                else:
                    self.access(base, mode)
                return
        children = list(c.get_children())
        if kind == K.BINARY_OPERATOR and len(children) == 2:
            self.access(children[0], "write" if binary_operator(c) == "=" else "read")
            self.access(children[1], "read")
        elif kind == K.COMPOUND_ASSIGNMENT_OPERATOR and len(children) == 2:
            self.access(children[0], "readwrite")
            self.access(children[1], "read")
        elif kind == K.UNARY_OPERATOR and children:
            operator = unary_operator(c).removeprefix("post")
            if operator == "&" and self.member_of(children[0]) is not None:
                self.flag(c, "address_taken")
            else:
                self.access(children[0], "readwrite" if operator in ("++", "--") else "read")
        elif kind == K.ARRAY_SUBSCRIPT_EXPR and len(children) == 2:
            array = strip(children[0]).type.get_canonical().kind == T.CONSTANTARRAY
            self.access(children[0], mode if array else "read")
            self.access(children[1], "read")
        elif kind == K.CALL_EXPR:
            self.call(c, children)
        elif kind in TRANSPARENT or kind == K.CONDITIONAL_OPERATOR:
            for i, child in enumerate(children):
                self.access(child, "read" if kind == K.CONDITIONAL_OPERATOR and i == 0 else mode)
        elif kind == K.VAR_DECL:
            t = c.type.get_canonical()
            binds = t.kind == T.LVALUEREFERENCE and not t.get_pointee().is_const_qualified()
            for child in children:
                if binds and child.kind.is_expression() and self.member_of(child) is not None:
                    self.flag(c, "nonconst_ref")
                else:
                    self.access(child, "read")
        elif kind == K.CXX_FOR_RANGE_STMT:
            variable = next((x for x in children if x.kind == K.VAR_DECL), None)
            t = variable.type.get_canonical() if variable is not None else None
            binds = t is not None and t.kind == T.LVALUEREFERENCE and not t.get_pointee().is_const_qualified()
            for child in children:
                if binds and child.kind.is_expression() and self.member_of(child) is not None:
                    span = Span(c)
                    parens = self.source.parens(span.start, span.end)
                    text = self.source.text(parens[0] + 1, parens[1]) if parens else ""
                    self.unresolved.setdefault((text, "nonconst_ref"),
                                               {"text": text, "line": span.line, "reason": "nonconst_ref"})
                else:
                    self.access(child, "read")
        else:
            for child in children:
                self.access(child, "read")

    def call(self, c, children):
        ref = c.referenced
        if ref is None:
            for child in children:
                self.access(child, "read")
            return
        mutating = ref.kind in (K.CXX_METHOD, K.FUNCTION_TEMPLATE, K.CONVERSION_FUNCTION) \
            and not ref.is_const_method() and not ref.is_static_method() \
            and ref.semantic_parent.kind not in (K.NAMESPACE, K.TRANSLATION_UNIT)
        arguments = list(c.get_arguments())
        name = ref.spelling
        callee = None
        if name.startswith("operator") and ref.kind != K.CONVERSION_FUNCTION:
            for child in children:
                inner = strip(child)
                if inner.kind == K.DECL_REF_EXPR and inner.referenced == ref:
                    callee = child
        if callee is not None:
            operands = [x for x in children if x is not callee]
            if ref.kind == K.CXX_METHOD and operands:
                target, arguments = operands[0], operands[1:]
                if name == "operator=":
                    self.access(target, "write")
                elif COMPOUND_OPERATOR.match(name):
                    self.access(target, "readwrite")
                elif mutating and self.member_of(target) is not None:
                    self.flag(c, "nonconst_call")
                else:
                    self.access(target, "read")
            else:
                arguments = operands
        elif children:
            function = strip(children[0])
            if function.kind == K.MEMBER_REF_EXPR and function.referenced == ref:
                target = next(function.get_children(), None)
                if target is not None:
                    if mutating and strip(target).type.get_canonical().kind != T.POINTER \
                            and self.member_of(target) is not None:
                        self.flag(c, "nonconst_call")
                    else:
                        self.access(target, "read")
            elif not arguments or children[0] != arguments[0]:
                if ref.kind != K.CONSTRUCTOR:
                    self.access(children[0], "read")
        if not arguments and ref.kind == K.CONSTRUCTOR:
            for child in children:
                self.access(child, "read")
            return
        parameters = list(ref.type.argument_types()) if ref.type.kind == T.FUNCTIONPROTO else []
        for i, argument in enumerate(arguments):
            t = parameters[i].get_canonical() if i < len(parameters) else None
            writable = t is not None and t.kind in (T.LVALUEREFERENCE, T.POINTER) \
                and not t.get_pointee().is_const_qualified()
            if writable and t.kind == T.LVALUEREFERENCE and self.member_of(argument) is not None:
                self.flag(c, "nonconst_ref")
            elif writable and t.kind == T.POINTER and self.member_of(argument) is not None \
                    and strip(argument).type.get_canonical().kind == T.CONSTANTARRAY:
                self.flag(c, "address_taken")
            else:
                self.access(argument, "read")
