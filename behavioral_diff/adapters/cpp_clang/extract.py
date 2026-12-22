"""Parse the requested translation units (in parallel processes) and collect facts."""

import json
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache

import clang.cindex as ci

from . import outside
from .clangx import FUNCTION_KINDS, K, SCOPE_KINDS, skipped_ranges, top_level, type_name, usr
from .function import FileContext, FunctionWalker, sha
from .head import read_source, signature_parts, tokens_hash
from .project import Paths
from .source import Source

MAX_DIAGNOSTICS = 20
CONTAINERS = SCOPE_KINDS | {K.LINKAGE_SPEC, K.UNEXPOSED_DECL, K.FRIEND_DECL}


def run(project, request, jobs):
    wanted_ids = set(request.get("units", []))
    units = [u for u in project.units if u.id in wanted_ids]
    missing = wanted_ids - {u.id for u in units}
    if missing:
        raise ValueError(f"unknown units: {sorted(missing)}")
    tasks = [{"root": project.paths.root, "path": u.path, "directory": u.directory,
              "args": project.parse_args(u), "rel": u.rel, "id": u.id,
              "files": request.get("files", [])} for u in units]
    with tempfile.TemporaryDirectory(prefix="behavioral_diff_pch_", ignore_cleanup_errors=True) as folder:
        results = execute(tasks, precompile_specs(project, units, tasks, folder), max(1, jobs))

    out = {**project.header(), "units": [], "files": [], "functions": [], "declarations": []}
    outsides, known = {}, {}  # many units read the same headers
    for unit, result in zip(units, results):
        ok = result["status"] == "ok"
        out["units"].append({"id": unit.id, "key": unit.key, "config": unit.config,
                             "status": result["status"], "diagnostics": result["diagnostics"]})
        if ok:
            for file in result["files"]:
                items = file.pop("items", None)
                if items is not None:
                    content = json.dumps(items, sort_keys=True)
                    if content not in known:
                        known[content] = f"O{len(known) + 1}"
                        outsides[known[content]] = items
                    file["outside"] = known[content]
            out["files"] += result["files"]
            out["functions"] += result["functions"]
    out["outsides"] = outsides
    return out


def is_constructor_template(cursor):
    """A constructor template is a FUNCTION_TEMPLATE cursor named like its class."""
    if cursor.kind != K.FUNCTION_TEMPLATE:
        return False
    parent = cursor.semantic_parent
    return parent.kind in SCOPE_KINDS - {K.NAMESPACE} and cursor.spelling.split("<")[0] == parent.spelling.split("<")[0]


def precompile_specs(project, units, tasks, folder):
    """One precompiled header of the /FI files for each group of units with identical arguments.

    Only the forced includes: they are read before anything of the unit anyway, so the facts
    are the same as without it. Any other header would be read before the unit's own #defines."""
    groups = {}
    for unit, task in zip(units, tasks):
        if unit.path.lower().endswith((".cpp", ".cc", ".cxx")):
            groups.setdefault((task["directory"], *task["args"]), []).append((unit, task))
    specs = []
    for members in groups.values():
        unit, task = members[0]
        forced = project.forced_includes(unit)
        # A relative /FI could be found from another place when the main file is elsewhere.
        if len(members) < 2 or not forced or not all(map(os.path.isabs, forced)):
            continue
        spec = {"root": task["root"], "directory": task["directory"], "args": task["args"],
                "header": os.path.join(folder, f"{len(specs)}.h"),
                "pch": os.path.join(folder, f"{len(specs)}.pch"),
                "tasks": [t for _, t in members]}
        specs.append(spec)
    return specs


def without_forced_includes(args):
    kept, skip_next = [], False
    for arg in args:
        if skip_next:
            skip_next = False
        elif arg in ("/FI", "-FI", "-include"):
            skip_next = True
        elif not arg.startswith(("/FI", "-FI")):
            kept.append(arg)
    return kept


def precompile(spec):
    """Build the precompiled header. Returns what the units need, or None."""
    previous = os.getcwd()
    try:
        os.chdir(spec["directory"])
        paths = Paths(spec["root"])
        # An empty header: the /FI arguments are applied by clang exactly as for a unit.
        with open(spec["header"], "w", encoding="utf-8"):
            pass
        options = (ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
                   | ci.TranslationUnit.PARSE_INCOMPLETE)
        tu = ci.Index.create().parse(spec["header"], args=spec["args"] + ["/TP"], options=options)
        if any(d.severity >= ci.Diagnostic.Error for d in tu.diagnostics):
            return None
        tu.save(spec["pch"])
        included = {paths.rel(i.include.name, spec["directory"]) for i in tu.get_includes()}
        return {"path": spec["pch"], "included": sorted(filter(None, included))}
    except Exception:
        return None  # Only an optimisation: every unit can be parsed without it.
    finally:
        os.chdir(previous)


def execute(tasks, specs, jobs):
    if jobs == 1 or len(tasks) <= 1:
        for spec in specs:
            attach(spec, precompile(spec))
        return [extract_unit(t) for t in tasks]
    results = [None] * len(tasks)
    with ProcessPoolExecutor(max_workers=min(jobs, len(tasks))) as pool:
        try:
            for spec, pch in zip(specs, pool.map(precompile, specs)):
                attach(spec, pch)
        except Exception:
            pass
        try:
            futures = [pool.submit(extract_unit, t) for t in tasks]
        except Exception:
            futures = []
        for i, future in enumerate(futures):
            try:
                results[i] = future.result()
            except Exception:
                pass
    for i, task in enumerate(tasks):
        if results[i] is None:
            # A crashed worker breaks the whole pool: retry each remaining unit on its own.
            try:
                with ProcessPoolExecutor(max_workers=1) as pool:
                    results[i] = pool.submit(extract_unit, {**task, "pch": None}).result()
            except Exception as error:
                results[i] = failed(task, f"worker crashed: {type(error).__name__}")
    return results


def attach(spec, pch):
    for task in spec["tasks"]:
        task["pch"] = pch


def failed(task, message, diagnostics=None):
    return {"status": "failed", "files": [], "functions": [],
            "diagnostics": diagnostics or [{"path": task["rel"], "line": 0, "message": message}]}


@lru_cache(maxsize=None)
def paths_of(root):
    return Paths(root)


def extract_unit(task):
    previous = os.getcwd()
    try:
        os.chdir(task["directory"])
        if task.get("pch"):
            result = parse(task)
            if result["status"] == "ok":
                return result
        # Without a precompiled header, so that errors are exactly the unit's own.
        return parse({**task, "pch": None})
    except Exception as error:
        return failed(task, f"{type(error).__name__}: {error}")
    finally:
        os.chdir(previous)


def parse(task):
    paths = paths_of(task["root"])
    args = task["args"]
    if task.get("pch"):
        args = without_forced_includes(args) + ["-Xclang", "-include-pch", "-Xclang", task["pch"]["path"]]
    tu = ci.Index.create().parse(task["path"], args=args,
                                 options=ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD)
    errors = []
    for d in tu.diagnostics:
        if d.severity >= ci.Diagnostic.Error:
            name = d.location.file.name if d.location.file else task["path"]
            errors.append({"path": paths.rel(name, task["directory"]) or name.replace("\\", "/"),
                           "line": d.location.line, "message": d.spelling})
    if errors:
        return failed(task, "", errors[:MAX_DIAGNOSTICS])
    return Unit(task, paths, tu).collect()


class Unit:
    def __init__(self, task, paths, tu):
        self.task = task
        self.paths = paths
        self.tu = tu
        self.names = {}
        self.contexts = {}
        self.macros = {}
        self.definitions = []  # MACRO_DEFINITION cursors, indexed by name when first needed
        self.definition_names = None
        self.dependences = {}
        included = {task["rel"]}
        # Headers inside the precompiled header are not listed again by get_includes.
        included.update((task.get("pch") or {}).get("included", []))
        included.update(filter(None, (self.rel(i.include.name) for i in tu.get_includes())))
        self.wanted = included & ({task["rel"]} | set(task["files"]))
        self.ranges = {rel: [] for rel in self.wanted}
        self.inactive = {}  # rel -> [(start, end)] removed by #if
        self.functions = []  # (key, (path, offset), facts)

    def rel_of(self, cursor):
        file = cursor.location.file
        return None if file is None else self.rel(file.name)

    def rel(self, name):
        if name not in self.names:
            self.names[name] = self.paths.rel(name, self.task["directory"])
        return self.names[name]

    def context(self, rel):
        if rel not in self.contexts:
            with open(os.path.join(self.paths.root, rel), "rb") as f:
                source = Source(f.read())
            self.contexts[rel] = FileContext(rel, source, self.macros.get(rel, {}), self.location_macros)
        return self.contexts[rel]

    def collect(self):
        declarations = []
        for cursor, rel in top_level(self.tu, self.rel, self.definitions):
            if cursor.kind == K.MACRO_INSTANTIATION:
                if rel in self.wanted:
                    self.macro(cursor, rel)
            else:
                declarations.append(cursor)
        for name, start, end in skipped_ranges(self.tu):
            self.inactive.setdefault(self.rel(name), []).append((start, end))
        for cursor in declarations:
            self.visit(cursor, False)
        files = [{"path": rel, "unit": self.task["id"],
                  "outside_shape": self.context(rel).source.outside_shape(self.ranges[rel], self.inactive.get(rel, ()))}
                 for rel in sorted(self.wanted)]
        self.add_items(files, declarations)
        return {"status": "ok", "diagnostics": [], "files": files, "functions": self.numbered()}

    def add_items(self, files, declarations):
        """What is outside the functions, item by item. A file where this fails is left without them."""
        ranges = {}
        try:
            ranges = {rel: outside.bodies(self.context(rel).source, self.ranges[rel]) for rel in self.wanted}
            found, failed = outside.collect(declarations, self.rel_of, self.wanted, ranges)
        except Exception as error:
            found, failed = {}, dict.fromkeys(self.wanted, f"{type(error).__name__}: {error}")
        for file in files:
            rel = file["path"]
            try:
                if rel not in failed:
                    file["items"] = outside.build(self.context(rel).source, found[rel], ranges[rel],
                                                  self.inactive.get(rel, ()), self.macros.get(rel, {}))
                    continue
            except Exception as error:
                failed[rel] = f"{type(error).__name__}: {error}"
            print(f"{rel}: no items outside functions ({failed[rel]})", file=sys.stderr)

    def inactive_of(self, rel, source, start, end):
        """The #if'ed out regions that begin in [start, end), and the preprocessor directives outside them.

        A region covers at least two lines; a directive is reported with its first line as start and end."""
        regions = sorted(set(self.inactive.get(rel, ())))
        found = [(s, source.line(s), source.line(max(s, e - 1)), source.slice(s, e))
                 for s, e in regions if start <= s < end]
        # Only the regions found above: a header read twice is skipped as a whole from before the function.
        hidden = [(first, last) for first, last in regions if start <= first < end]
        found += [(s, source.line(s), source.line(s), tokens) for s, tokens in source.directives(start, end)
                  if not any(first <= s < last for first, last in hidden)]
        return [{"start": first, "end": last, "shape": sha([t[2].decode("utf-8", "replace") for t in tokens])}
                for _, first, last, tokens in sorted(found, key=lambda item: item[0])]

    def numbered(self):
        """In file order, with keys that are unique in the unit."""
        functions, seen, used = [], set(), {}
        for key, position, facts in sorted(self.functions, key=lambda item: item[1]):
            if (key, position) in seen:
                continue
            seen.add((key, position))
            used[key] = used.get(key, 0) + 1
            facts["key"] = key if used[key] == 1 else f"{key}#{used[key]}"
            functions.append(facts)
        return functions

    def macro(self, cursor, rel):
        definition = cursor.referenced
        system = False
        if definition is not None and definition.location.file is not None:
            system = self.rel(definition.location.file.name) is None
        start, end = cursor.extent.start.offset, cursor.extent.end.offset
        # Nested expansions report the same start: keep the outermost one.
        known = self.macros.setdefault(rel, {}).get(start)
        if known is None or end > known[0]:
            self.macros[rel][start] = (end, system, definition)

    def location_macros(self, definition):
        """Which of __LINE__ and __COUNTER__ the expansion of a macro can produce."""
        if definition is None:
            return ()
        name = definition.spelling
        if name not in self.dependences:
            if self.definition_names is None:
                self.definition_names = {}
                for cursor in self.definitions:
                    cursor._tu = self.tu
                    self.definition_names[cursor.spelling] = cursor
            found, pending, seen = set(), [definition], {name}
            while pending:
                for token in pending.pop().get_tokens():
                    word = token.spelling
                    if word in ("__LINE__", "__builtin_LINE"):
                        found.add("line")
                    elif word == "__COUNTER__":
                        found.add("counter")
                    elif word not in seen and word in self.definition_names:
                        seen.add(word)
                        pending.append(self.definition_names[word])
            self.dependences[name] = found
        return self.dependences[name]

    def source_of(self, cursor):
        """The Source of the file a cursor is in, for files under the root."""
        rel = self.rel_of(cursor)
        return None if rel is None else read_source(os.path.join(self.paths.root, rel))

    def visit(self, cursor, in_template):
        rel = self.rel_of(cursor)
        if rel is None:
            return
        kind = cursor.kind
        if kind in CONTAINERS:
            in_template = in_template or kind in (K.CLASS_TEMPLATE, K.CLASS_TEMPLATE_PARTIAL_SPECIALIZATION)
            for child in cursor.get_children():
                self.visit(child, in_template)
        elif kind in FUNCTION_KINDS and rel in self.wanted and cursor.is_definition():
            if any(c.kind in (K.COMPOUND_STMT, K.CXX_TRY_STMT) for c in cursor.get_children()):
                self.function(cursor, rel, in_template or kind == K.FUNCTION_TEMPLATE)

    def function(self, cursor, rel, in_template):
        context = self.context(rel)
        start, end = cursor.extent.start, cursor.extent.end
        self.ranges[rel].append((start.offset, end.offset))
        nodes, accesses, unresolved = FunctionWalker(context, cursor, in_template).run()

        scopes, parent, anonymous = [], cursor.semantic_parent, False
        while parent is not None and parent.kind != K.TRANSLATION_UNIT:
            name = parent.spelling
            if not name or name.startswith("("):
                anonymous = True
            elif parent.kind in SCOPE_KINDS:
                scopes.append(name)
            parent = parent.semantic_parent
        scope = "::".join(reversed(scopes))
        name = cursor.spelling
        parameters = [c for c in cursor.get_children() if c.kind == K.PARM_DECL]
        types = ", ".join(c.type.spelling for c in parameters)
        const = cursor.kind in (K.CXX_METHOD, K.FUNCTION_TEMPLATE, K.CONVERSION_FUNCTION) \
            and cursor.is_const_method()
        display = f"{scope + '::' if scope else ''}{name}({types}){' const' if const else ''}"

        key = usr(cursor)
        if anonymous or cursor.linkage in (ci.LinkageKind.INTERNAL, ci.LinkageKind.UNIQUE_EXTERNAL):
            key += "|" + rel
        written, constraints = signature_parts(cursor, context.source, self.source_of)
        if constraints:
            key += "|requires:" + sha(constraints)
        signature = sha([cursor.kind.name, type_name(cursor.result_type), str(const),
                         *(type_name(c.type) for c in parameters), *written])
        facts = {
            "key": key, "scope": scope, "name": name, "display": display, "unit": self.task["id"],
            "range": {"path": rel, "start": start.line, "end": end.line},
            "signature_shape": signature, "tokens": tokens_hash(context.source, cursor),
            "nodes": nodes, "accesses": accesses, "unresolved": unresolved}
        inactive = self.inactive_of(rel, context.source, start.offset, end.offset)
        if inactive:
            facts["inactive"] = inactive
        if cursor.kind not in (K.CONSTRUCTOR, K.DESTRUCTOR) and not is_constructor_template(cursor):
            facts["returns"] = cursor.result_type.spelling
        self.functions.append((key, (rel, start.offset), facts))
