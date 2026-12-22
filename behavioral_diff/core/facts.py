"""アダプタの plan / extract 出力の検証と読み込み。出力は信頼しない。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .outside import KINDS as OUTSIDE_KINDS

FACTS_SCHEMA = 1

MAX_CONFIGS = 10_000
MAX_UNITS = 100_000
MAX_INPUTS = 5_000_000
MAX_FUNCTIONS = 200_000
MAX_NODES = 3_000_000
MAX_NODES_PER_FUNCTION = 100_000
MAX_DEPTH = 300
MAX_ITEMS = 1_000_000
MAX_STRING = 10_000
MAX_TEXT = 200

SLOTS = ("body", "then", "else", "case", "catch", "lambda")
KINDS = frozenset({"condition", "loop", "switch", "case", "assign", "call", "declare", "exit", "try", "other"})
MODES = frozenset({"read", "write", "readwrite"})
_INTEGER = re.compile(r"-?[0-9]{1,40}\Z")


class FactsError(Exception):
    """形式・参照・件数の違反。"""


@dataclass
class Config:
    id: str
    identity: str
    fields: dict


@dataclass
class AdapterInfo:
    name: str
    version: str
    language: str
    facts_schema: int
    capabilities: list[str]
    labels: dict[str, str]


@dataclass
class Unit:
    id: str
    key: str
    config: str
    inputs: dict[str, str]
    unresolved_inputs: list[str]


@dataclass
class Plan:
    info: AdapterInfo
    extensions: list[str]
    configs: dict[str, Config]
    units: dict[str, Unit]
    notes: list[str] = field(default_factory=list)  # 解析していないものの説明


@dataclass
class Diagnostic:
    path: str
    line: int
    message: str


@dataclass
class UnitResult:
    id: str
    key: str
    status: str
    diagnostics: list[Diagnostic]


@dataclass
class FileFact:
    path: str
    unit: str
    outside_shape: str
    outside: str | None = None  # Extract.outsides の id。項目を出さないアダプタは None


@dataclass
class OutsideItem:
    """関数の外の1項目。parent は同じ一覧の中の番号。"""

    kind: str
    name: str
    scope: str
    text: str
    shape: str
    line: int
    end_line: int
    parent: int | None = None
    access: str | None = None
    doc: str | None = None
    function: str | None = None  # 宣言の関数の key


@dataclass
class Comparison:
    operand: str
    op: str
    constant: str
    min: str | None
    max: str | None
    certain: bool


@dataclass
class Node:
    id: str
    parent: str | None
    slot: str
    order: int
    kind: str
    shape: str
    text: str
    line: int
    end_line: int
    branches: int
    comparisons: list[Comparison] = field(default_factory=list)
    booleans: list[str] = field(default_factory=list)
    children: list["Node"] = field(default_factory=list)


@dataclass
class Access:
    name: str
    mode: str
    line: int


@dataclass
class Unresolved:
    text: str
    line: int
    reason: str


@dataclass
class Inactive:
    """今の構成で無効な部分。start と end が同じものは条件付きコンパイルの指示行。"""

    start: int
    end: int
    shape: str


@dataclass
class Function:
    key: str
    scope: str
    name: str
    display: str
    unit: str
    path: str
    start: int
    end: int
    signature_shape: str
    roots: list[Node]
    node_count: int
    branches: int
    accesses: list[Access]
    unresolved: list[Unresolved]
    tokens: str | None = None  # 関数範囲の字句列のハッシュ。出さないアダプタは None
    inactive: list[Inactive] = field(default_factory=list)
    returns: str | None = None  # 戻り値の型の表示


@dataclass
class Extract:
    info: AdapterInfo
    units: dict[str, UnitResult]
    files: list[FileFact]
    functions: list[Function]
    outsides: dict[str, list[OutsideItem]] = field(default_factory=dict)


# --- 基本の検査 -----------------------------------------------------------

def _obj(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise FactsError(f"{where}: オブジェクトではありません")
    return value


def _list(value, where: str, limit: int = MAX_ITEMS) -> list:
    if not isinstance(value, list):
        raise FactsError(f"{where}: 配列ではありません")
    if len(value) > limit:
        raise FactsError(f"{where}: 件数が上限 {limit} を超えています")
    return value


def _get(obj: dict, name: str, where: str):
    if name not in obj:
        raise FactsError(f"{where}: {name} がありません")
    return obj[name]


def _clean(text: str) -> str:
    # 対になっていないサロゲートは出力時に失敗するので置き換える
    return text.encode("utf-8", "replace").decode("utf-8")


def _str(value, where: str, empty: bool = True, limit: int = MAX_STRING) -> str:
    if not isinstance(value, str):
        raise FactsError(f"{where}: 文字列ではありません")
    if not empty and not value:
        raise FactsError(f"{where}: 空です")
    if len(value) > limit:
        raise FactsError(f"{where}: 文字列が長すぎます")
    return _clean(value)


def _int(value, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 2**31:
        raise FactsError(f"{where}: 0 以上の整数ではありません")
    return value


def is_safe_path(value: str) -> bool:
    """作業ルートからの相対で / 区切りのパスか。"""
    if not value or value.startswith("/") or "\\" in value or ":" in value:
        return False
    if any(ord(c) < 32 for c in value):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _path(value, where: str) -> str:
    text = _str(value, where, empty=False)
    if not is_safe_path(text):
        raise FactsError(f"{where}: 作業ルート内の相対パスではありません: {text[:200]!r}")
    return text


def _unique(table: dict, key: str, value, where: str) -> None:
    if key in table:
        raise FactsError(f"{where}: id が重複しています: {key[:200]!r}")
    table[key] = value


# --- 共通部分 -------------------------------------------------------------

def _header(data: dict) -> AdapterInfo:
    schema = _get(data, "facts_schema", "root")
    if schema != FACTS_SCHEMA or isinstance(schema, bool):
        raise FactsError(f"facts_schema {schema!r} には対応していません")
    adapter = _obj(_get(data, "adapter", "root"), "adapter")
    capabilities = [_str(c, "capabilities") for c in _list(_get(data, "capabilities", "root"), "capabilities", 100)]
    labels_in = _obj(data.get("labels", {}), "labels")
    if len(labels_in) > 100:
        raise FactsError("labels: 件数が多すぎます")
    labels = {_str(k, "labels"): _str(v, "labels") for k, v in labels_in.items()}
    return AdapterInfo(
        name=_str(_get(adapter, "name", "adapter"), "adapter.name", empty=False),
        version=_str(_get(adapter, "version", "adapter"), "adapter.version"),
        language=_str(_get(adapter, "language", "adapter"), "adapter.language"),
        facts_schema=FACTS_SCHEMA,
        capabilities=capabilities,
        labels=labels,
    )


def _configs(data: dict) -> dict[str, Config]:
    configs: dict[str, Config] = {}
    for item in _list(_get(data, "configs", "root"), "configs", MAX_CONFIGS):
        item = _obj(item, "configs[]")
        config = Config(
            id=_str(_get(item, "id", "configs[]"), "config.id", empty=False),
            identity=_str(_get(item, "identity", "configs[]"), "config.identity"),
            fields=_obj(item.get("fields", {}), "config.fields"),
        )
        _unique(configs, config.id, config, "configs")
    return configs


# --- plan -----------------------------------------------------------------

def parse_plan(data) -> Plan:
    data = _obj(data, "root")
    info = _header(data)
    configs = _configs(data)
    extensions = [_str(e, "extensions").lower() for e in _list(data.get("extensions", []), "extensions", 200)]
    units: dict[str, Unit] = {}
    total_inputs = 0
    for item in _list(_get(data, "units", "root"), "units", MAX_UNITS):
        item = _obj(item, "units[]")
        inputs_in = _obj(_get(item, "inputs", "units[]"), "unit.inputs")
        total_inputs += len(inputs_in)
        if total_inputs > MAX_INPUTS:
            raise FactsError("inputs: 件数が上限を超えています")
        unit = Unit(
            id=_str(_get(item, "id", "units[]"), "unit.id", empty=False),
            key=_str(_get(item, "key", "units[]"), "unit.key", empty=False),
            config=_str(_get(item, "config", "units[]"), "unit.config"),
            inputs={_path(k, "unit.inputs"): _str(v, "unit.inputs") for k, v in inputs_in.items()},
            unresolved_inputs=[_str(v, "unit.unresolved_inputs")
                               for v in _list(item.get("unresolved_inputs", []), "unit.unresolved_inputs")],
        )
        if unit.config not in configs:
            raise FactsError(f"unit {unit.id}: 構成 {unit.config} がありません")
        _unique(units, unit.id, unit, "units")
    notes = [_str(n, "notes") for n in _list(data.get("notes", []), "notes", 200)]
    return Plan(info, extensions, configs, units, notes)


# --- extract --------------------------------------------------------------

def _diagnostic(item) -> Diagnostic:
    item = _obj(item, "diagnostics[]")
    path = _str(item.get("path", ""), "diagnostic.path")
    if path and not is_safe_path(path.replace("\\", "/")):
        # 作業ルート外（システムヘッダーなど）の診断は、リンクに使えない名前だけを残す
        path = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        path = path if is_safe_path(path) else ""
    else:
        path = path.replace("\\", "/")
    return Diagnostic(path, _int(item.get("line", 0), "diagnostic.line"),
                      _clean(str(item.get("message", ""))[:MAX_STRING]))


def _integer_text(value, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _INTEGER.match(value):
        raise FactsError(f"{where}: 10 進整数の文字列ではありません")
    return value


def _comparison(item) -> Comparison:
    item = _obj(item, "comparisons[]")
    certain = item.get("certain", False)
    if not isinstance(certain, bool):
        raise FactsError("comparison.certain: 真偽値ではありません")
    constant = item.get("constant")
    if certain:
        constant = _integer_text(_get(item, "constant", "comparisons[]"), "comparison.constant")
        if constant is None:
            raise FactsError("comparison.constant: ありません")
    return Comparison(
        operand=_str(_get(item, "operand", "comparisons[]"), "comparison.operand"),
        op=_str(item.get("op", ""), "comparison.op"),
        constant=constant if isinstance(constant, str) else "",
        min=_integer_text(item.get("min"), "comparison.min"),
        max=_integer_text(item.get("max"), "comparison.max"),
        certain=certain,
    )


def _nodes(items: list, where: str) -> tuple[list[Node], int, int]:
    table: dict[str, Node] = {}
    branches = 0
    for item in items:
        item = _obj(item, "nodes[]")
        parent = item.get("parent")
        kind = _str(_get(item, "kind", "nodes[]"), "node.kind")
        slot = _str(_get(item, "slot", "nodes[]"), "node.slot")
        if kind not in KINDS:
            raise FactsError(f"{where}: 未知の kind {kind[:50]!r}")
        if slot not in SLOTS:
            raise FactsError(f"{where}: 未知の slot {slot[:50]!r}")
        text = _clean(" ".join(_str(_get(item, "text", "nodes[]"), "node.text", limit=1_000_000).split()))
        line = _int(_get(item, "line", "nodes[]"), "node.line")
        node = Node(
            id=_str(_get(item, "id", "nodes[]"), "node.id", empty=False),
            parent=None if parent is None else _str(parent, "node.parent"),
            slot=slot,
            order=_int(_get(item, "order", "nodes[]"), "node.order"),
            kind=kind,
            shape=_str(_get(item, "shape", "nodes[]"), "node.shape"),
            text=text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…",
            line=line,
            end_line=_int(item.get("end_line", line), "node.end_line"),
            branches=_int(item.get("branches", 0), "node.branches"),
            comparisons=[_comparison(c) for c in _list(item.get("comparisons", []), "comparisons", 1000)],
            booleans=[_str(b, "booleans") for b in _list(item.get("booleans", []), "booleans", 1000)],
        )
        branches += node.branches
        _unique(table, node.id, node, f"{where} nodes")

    roots: list[Node] = []
    for node in table.values():
        if node.parent is None:
            roots.append(node)
        elif node.parent in table:
            table[node.parent].children.append(node)
        else:
            raise FactsError(f"{where}: 親の節 {node.parent[:50]!r} がありません")

    def key(n: Node):
        return (SLOTS.index(n.slot), n.order, n.line)

    # 根からたどって深さを確かめる。たどれない節があれば循環している
    reached = 0
    stack = [(n, 1) for n in roots]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise FactsError(f"{where}: 入れ子が深すぎます")
        reached += 1
        node.children.sort(key=key)
        stack.extend((c, depth + 1) for c in node.children)
    if reached != len(table):
        raise FactsError(f"{where}: 節の親子関係が循環しています")
    roots.sort(key=key)
    return roots, len(table), branches


def _function(item) -> Function:
    item = _obj(item, "functions[]")
    where = "function"
    name = _str(_get(item, "name", where), "function.name", empty=False)
    where = f"function {name[:100]}"
    span = _obj(_get(item, "range", where), f"{where} range")
    start = _int(_get(span, "start", where), f"{where} range.start")
    end = _int(_get(span, "end", where), f"{where} range.end")
    if end < start:
        raise FactsError(f"{where}: range.end が start より前です")
    roots, count, branches = _nodes(_list(_get(item, "nodes", where), "nodes", MAX_NODES_PER_FUNCTION), where)
    accesses = []
    for access in _list(item.get("accesses", []), "accesses"):
        access = _obj(access, "accesses[]")
        mode = _str(_get(access, "mode", "accesses[]"), "access.mode")
        if mode not in MODES:
            raise FactsError(f"{where}: 未知の mode {mode[:50]!r}")
        accesses.append(Access(_str(_get(access, "name", "accesses[]"), "access.name"), mode,
                               _int(access.get("line", 0), "access.line")))
    unresolved = []
    for entry in _list(item.get("unresolved", []), "unresolved"):
        entry = _obj(entry, "unresolved[]")
        unresolved.append(Unresolved(_str(entry.get("text", ""), "unresolved.text"),
                                     _int(entry.get("line", 0), "unresolved.line"),
                                     _str(entry.get("reason", ""), "unresolved.reason")))
    inactive = []
    for entry in _list(item.get("inactive", []), f"{where} inactive", MAX_NODES_PER_FUNCTION):
        entry = _obj(entry, "inactive[]")
        first = _int(_get(entry, "start", "inactive[]"), "inactive.start")
        last = _int(_get(entry, "end", "inactive[]"), "inactive.end")
        if not start <= first <= end or last < first:
            raise FactsError(f"{where}: inactive の行の範囲が不正です")
        inactive.append(Inactive(first, last, _str(_get(entry, "shape", "inactive[]"), "inactive.shape")))
    return Function(
        key=_str(_get(item, "key", where), "function.key", empty=False),
        scope=_str(item.get("scope", ""), "function.scope"),
        name=name,
        display=_str(_get(item, "display", where), "function.display"),
        unit=_str(_get(item, "unit", where), "function.unit"),
        path=_path(_get(span, "path", where), f"{where} range.path"),
        start=start,
        end=end,
        signature_shape=_str(_get(item, "signature_shape", where), "function.signature_shape"),
        roots=roots,
        node_count=count,
        branches=branches,
        accesses=accesses,
        unresolved=unresolved,
        tokens=None if item.get("tokens") is None else _str(item["tokens"], "function.tokens"),
        inactive=inactive,
        returns=None if item.get("returns") is None else _str(item["returns"], "function.returns"),
    )


def _outsides(data) -> dict[str, list[OutsideItem]]:
    table = _obj(data, "outsides")
    if len(table) > MAX_UNITS:
        raise FactsError("outsides: 件数が上限を超えています")
    result: dict[str, list[OutsideItem]] = {}
    total = 0
    for key, value in table.items():
        items: list[OutsideItem] = []
        value = _list(value, "outsides")
        total += len(value)
        if total > MAX_ITEMS:
            raise FactsError("outsides: 項目の件数が上限を超えています")
        for item in value:
            item = _obj(item, "outsides[]")
            where = "outsides[]"
            kind = _str(_get(item, "kind", where), "outside.kind")
            parent = item.get("parent")
            if parent is not None and _int(parent, "outside.parent") >= len(items):
                raise FactsError("outside.parent: 自分より前の番号ではありません")
            optional = {name: None if item.get(name) is None else _str(item[name], f"outside.{name}")
                        for name in ("access", "doc", "function")}
            items.append(OutsideItem(
                kind=kind if kind in OUTSIDE_KINDS else "other",
                name=_str(_get(item, "name", where), "outside.name"),
                scope=_str(item.get("scope", ""), "outside.scope"),
                text=_str(_get(item, "text", where), "outside.text"),
                shape=_str(_get(item, "shape", where), "outside.shape"),
                line=_int(_get(item, "line", where), "outside.line"),
                end_line=_int(_get(item, "end_line", where), "outside.end_line"),
                parent=parent, **optional))
        result[_str(key, "outsides", empty=False)] = items
    return result


def parse_extract(data, plan: Plan) -> Extract:
    """plan と突き合わせて読む。failed の単位の関数とファイルは捨てる。"""
    data = _obj(data, "root")
    info = _header(data)
    _configs(data)
    units: dict[str, UnitResult] = {}
    for item in _list(_get(data, "units", "root"), "units", MAX_UNITS):
        item = _obj(item, "units[]")
        unit_id = _str(_get(item, "id", "units[]"), "unit.id", empty=False)
        if unit_id not in plan.units:
            raise FactsError(f"extract の単位 {unit_id[:100]!r} は plan にありません")
        status = _get(item, "status", "units[]")
        if status not in ("ok", "failed"):
            raise FactsError(f"unit {unit_id}: status が不正です")
        result = UnitResult(unit_id, plan.units[unit_id].key, status,
                            [_diagnostic(d) for d in _list(item.get("diagnostics", []), "diagnostics")])
        _unique(units, unit_id, result, "units")

    def unit_ok(unit_id: str, where: str) -> bool:
        if unit_id not in units:
            raise FactsError(f"{where}: 単位 {unit_id[:100]!r} がありません")
        return units[unit_id].status == "ok"

    outsides = _outsides(data.get("outsides", {}))
    files = []
    for item in _list(_get(data, "files", "root"), "files"):
        item = _obj(item, "files[]")
        unit_id = _str(_get(item, "unit", "files[]"), "file.unit")
        if unit_ok(unit_id, "files[]"):
            outside = item.get("outside")
            if outside is not None and _str(outside, "file.outside") not in outsides:
                raise FactsError(f"files[]: outsides に {outside[:100]!r} がありません")
            files.append(FileFact(_path(_get(item, "path", "files[]"), "file.path"), unit_id,
                                  _str(_get(item, "outside_shape", "files[]"), "file.outside_shape"), outside))

    functions = []
    total_nodes = 0
    for item in _list(_get(data, "functions", "root"), "functions", MAX_FUNCTIONS):
        unit_id = _str(_get(_obj(item, "functions[]"), "unit", "functions[]"), "function.unit")
        if unit_ok(unit_id, "functions[]"):
            function = _function(item)
            total_nodes += function.node_count
            if total_nodes > MAX_NODES:
                raise FactsError("nodes: 件数が上限を超えています")
            functions.append(function)
    return Extract(info, units, files, functions, outsides)
