"""Settings, compile database, translation units and the fast include scan (no parsing)."""

import ctypes
import hashlib
import json
import os
import re
import shlex

import clang.cindex as ci

from . import NAME, VERSION

LABELS = {
    "state": "メンバ変数",
    "outside_import": "include",
    "outside_check": "static_assert",
    "build_condition": "コンパイル条件",
    "state_note": "静的解析で検出した範囲。ポインタや参照経由は漏れる場合があります",
}
CAPABILITIES = ["statements", "paths", "typed_comparisons", "state_accesses", "context"]
EXTENSIONS = [".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl"]

INCLUDE_RE = re.compile(rb'^[ \t]*#[ \t]*include[ \t]*([<"])([^>"\r\n]+)[>"]', re.M)
DIR_OPTIONS = ("/external:I", "-external:I", "-imsvc", "/imsvc", "-isystem", "-iquote", "/I", "-I")
FORCE_OPTIONS = ("/FI", "-FI", "-include")
OUTPUT_OPTIONS = ("/Fo", "-Fo", "/Fd", "-Fd")


def split_command(command):
    if os.name != "nt":
        return shlex.split(command)
    shell32 = ctypes.WinDLL("shell32")
    split = shell32.CommandLineToArgvW
    split.restype = ctypes.POINTER(ctypes.c_wchar_p)
    split.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    count = ctypes.c_int()
    argv = split(command, ctypes.byref(count))
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(argv)


def libclang_version():
    lib = ci.conf.lib
    lib.clang_getClangVersion.restype = ci._CXString
    return ci._CXString.from_result(lib.clang_getClangVersion())


def digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


class Paths:
    """Maps any path to a root-relative '/' path (with the on-disk case), or None."""

    def __init__(self, root):
        self.root = os.path.realpath(root)
        self._prefix = os.path.normcase(self.root).rstrip("\\/") + os.sep
        self._cache = {}

    def rel(self, path, base=None):
        key = (path, base)
        if key not in self._cache:
            full = os.path.realpath(os.path.join(base or self.root, path))
            result = None
            if os.path.normcase(full).startswith(self._prefix):
                result = full[len(self._prefix):].replace("\\", "/")
            self._cache[key] = result
        return self._cache[key]


def read_settings(path):
    with open(path, encoding="utf-8-sig") as f:
        settings = json.load(f)
    if "error" in settings:  # 準備の失敗。呼び出し側は最終行だけを理由にするので、1行にする
        raise RuntimeError("準備に失敗しました: " + " ".join(str(settings["error"]).split()))
    return settings


class Unit:
    def __init__(self, path, directory, argv, rel):
        self.path = path
        self.directory = directory
        self.argv = argv
        self.rel = rel
        self.output = ""
        self.id = self.key = self.config = ""


class Project:
    def __init__(self, root, settings):
        self.paths = Paths(root)
        self.settings = settings
        self.units, self.configs = self._load_units()

    @classmethod
    def load(cls, root, settings_path):
        return cls(root, read_settings(settings_path))

    def parse_args(self, unit):
        s = self.settings
        args = ["--driver-mode=cl", *unit.argv, "-w"]
        if s.get("resource_dir"):
            args += ["-resource-dir", s["resource_dir"]]
        for directory in s.get("system_includes", []):
            args += ["-imsvc", directory]
        return args + list(s.get("extra_args", []))

    def _load_units(self):
        with open(self.settings["compile_commands"], encoding="utf-8-sig") as f:
            entries = json.load(f)
        units = []
        for entry in entries:
            directory = entry.get("directory") or self.paths.root
            path = os.path.normpath(os.path.join(directory, entry["file"]))
            rel = self.paths.rel(path)
            if rel is None:
                continue
            argv = entry.get("arguments") or split_command(entry.get("command", ""))
            source = os.path.normcase(path)
            kept, output, skip_next = [], entry.get("output", ""), False
            for i, arg in enumerate(argv[1:]):
                if skip_next:
                    skip_next = False
                    continue
                if arg in ("/c", "-c", "--"):
                    continue
                if arg == "-o":
                    skip_next = True
                    output = output or (argv[i + 2] if i + 2 < len(argv) else "")
                    continue
                if arg.startswith(OUTPUT_OPTIONS):
                    if arg[1:3] == "Fo":
                        output = output or arg[3:]
                    continue
                if os.path.normcase(os.path.normpath(os.path.join(directory, arg))) == source:
                    continue
                kept.append(arg)
            unit = Unit(path, directory, kept, rel)
            unit.output = output
            units.append(unit)

        counts, seen = {}, {}
        for unit in units:
            counts[unit.rel] = counts.get(unit.rel, 0) + 1
        configs, by_identity = [], {}
        version = libclang_version()
        for number, unit in enumerate(units, 1):
            unit.id = f"U{number}"
            unit.key = unit.rel
            if counts[unit.rel] > 1:
                suffix = self._normalize(unit.output) if unit.output else ""
                unit.key = f"{unit.rel}#{suffix}"
                seen[unit.key] = seen.get(unit.key, 0) + 1
                if not suffix or seen[unit.key] > 1:
                    unit.key += str(seen[unit.key])
            normalized = [self._normalize(a) for a in self.parse_args(unit)]
            identity = digest(json.dumps([version, normalized]))
            if identity not in by_identity:
                by_identity[identity] = f"K{len(by_identity) + 1}"
                configs.append({"id": by_identity[identity], "identity": identity,
                                "fields": self._fields(unit, version)})
            unit.config = by_identity[identity]
        return units, configs

    def _normalize(self, arg):
        text = arg.replace("\\", "/")
        root = self.paths.root.replace("\\", "/").rstrip("/")
        return re.sub(re.escape(root) + r'(?=/|$|")', "<root>", text, flags=re.I)

    def _fields(self, unit, version):
        std, defines, includes, options = "", [], [], []
        for arg in [*unit.argv, *self.settings.get("extra_args", [])]:
            text = self._normalize(arg)
            if re.match(r"[/-]std[:=]", arg):
                std = re.split("[:=]", arg, maxsplit=1)[1]
            elif arg.startswith(("/D", "-D")):
                defines.append(text[2:])
            elif arg.startswith((*DIR_OPTIONS, *FORCE_OPTIONS)):
                includes.append(text)
            else:
                options.append(text)
        return {"std": std, "defines": " ".join(defines), "includes": " ".join(includes),
                "options": " ".join(options), "libclang": version}

    def _search_dirs(self, unit):
        dirs, forced = [], []
        argv = [*unit.argv, *self.settings.get("extra_args", [])]
        i = 0
        while i < len(argv):
            arg = argv[i]
            for options, target in ((FORCE_OPTIONS, forced), (DIR_OPTIONS, dirs)):
                option = next((o for o in options if arg.startswith(o)), None)
                if option:
                    value = arg[len(option):]
                    if not value and i + 1 < len(argv):
                        i += 1
                        value = argv[i]
                    # /FI は書かれたまま返し、_scan でビルド先から順に探す
                    target.append(value if target is forced else os.path.normpath(os.path.join(unit.directory, value)))
                    break
            i += 1
        dirs += self.settings.get("system_includes", [])
        return tuple(dirs), forced

    def _scan(self, units):
        """Follow #include lines (no parsing). Yields per unit the hashed inputs and the
        unresolved "..." names."""
        files, resolved = {}, {}

        def read(path):
            if path not in files:
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                    found = [(m[1] == b'"', m[2].decode("utf-8", "replace")) for m in INCLUDE_RE.finditer(data)]
                    files[path] = (hashlib.sha256(data).hexdigest(), found)
                except OSError:
                    files[path] = (None, [])
            return files[path]

        def resolve(name, quoted, folder, dirs):
            key = (name, folder if quoted else None, dirs)
            if key not in resolved:
                candidates = ([folder] if quoted else []) + list(dirs)
                resolved[key] = next((p for p in (os.path.normpath(os.path.join(d, name)) for d in candidates)
                                      if os.path.isfile(p)), None)
            return resolved[key]

        for unit in units:
            dirs, forced = self._search_dirs(unit)
            inputs, unresolved, visited = {}, set(), set()
            found_forced = []
            for name in forced:
                target = resolve(name, True, unit.directory, dirs)
                if target:
                    found_forced.append(target)
                else:
                    unresolved.add(name)
            stack = [unit.path, *reversed(found_forced)]
            while stack:
                path = stack.pop()
                if os.path.normcase(path) in visited:
                    continue
                visited.add(os.path.normcase(path))
                rel = self.paths.rel(path)
                if rel is None:
                    continue
                sha, includes = read(path)
                if sha is None:
                    continue
                inputs[rel] = sha
                found = []
                for quoted, name in includes:
                    target = resolve(name, quoted, os.path.dirname(path), dirs)
                    if target:
                        found.append(target)
                    elif quoted:
                        unresolved.add(name)
                stack += reversed(found)
            yield unit, inputs, sorted(unresolved)

    def forced_includes(self, unit):
        """The /FI values as written."""
        argv = [*unit.argv, *self.settings.get("extra_args", [])]
        found = []
        for i, arg in enumerate(argv):
            option = next((o for o in FORCE_OPTIONS if arg.startswith(o)), None)
            if option:
                found.append(arg[len(option):] or "".join(argv[i + 1:i + 2]))
        return found

    def plan(self):
        units = [{"id": unit.id, "key": unit.key, "config": unit.config,
                  "inputs": inputs, "unresolved_inputs": unresolved}
                 for unit, inputs, unresolved in self._scan(self.units)]
        return {**self.header(), "extensions": EXTENSIONS, "units": units,
                "notes": list(self.settings.get("notes", []))}

    def header(self):
        return {
            "facts_schema": 1,
            "adapter": {"name": NAME, "version": VERSION, "language": "C++"},
            "capabilities": CAPABILITIES,
            "labels": LABELS,
            "configs": self.configs,
        }
