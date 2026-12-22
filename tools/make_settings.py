"""CMakeが作ったvcxprojから、指定した作業ツリー用の compile_commands.json とC++アダプタの設定を作る。

使い方: python tools/make_settings.py --vcxproj X.vcxproj --project-root 元のルート --tree 作業ツリー --out 出力先 --resource-dir ClangのDIR
"""
import argparse, json, os, subprocess
import xml.etree.ElementTree as ET

VCVARS = r"C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
NS = {"m": "http://schemas.microsoft.com/developer/msbuild/2003"}

ap = argparse.ArgumentParser()
for name in ("vcxproj", "project-root", "tree", "out", "resource-dir"):
    ap.add_argument("--" + name, required=True)
ap.add_argument("--toolset", default="14.44")
a = ap.parse_args()
root, tree = os.path.abspath(a.project_root), os.path.abspath(a.tree)


def move(path):
    """作業ツリーに同じものがあれば、そちらを指す。ビルドで取得した依存先などは元の場所を使う。"""
    full = os.path.normpath(path)
    if full.lower().startswith(root.lower() + os.sep):
        candidate = os.path.join(tree, os.path.relpath(full, root))
        if os.path.exists(candidate):
            return candidate
    return full


text = subprocess.run(f'cmd /s /c ""{VCVARS}" -vcvars_ver={a.toolset} >nul 2>nul && set INCLUDE"',
                      capture_output=True, text=True, errors="replace").stdout
includes = next(l.split("=", 1)[1] for l in text.splitlines() if l.upper().startswith("INCLUDE="))
system = list(dict.fromkeys(os.path.normpath(i) for i in includes.split(";") if i))

proj = ET.parse(a.vcxproj).getroot()
group = next(g for g in proj.iterfind("m:ItemDefinitionGroup", NS) if "Release|x64" in g.get("Condition", ""))
cc = group.find("m:ClCompile", NS)
values = lambda tag: [v for v in cc.find("m:" + tag, NS).text.split(";") if v and not v.startswith("%")]
flags = ["/std:c++20", "/EHsc", "/MD", "/utf-8", "/Zc:__cplusplus", "/FI" + os.path.join(tree, "src", "pch.h")]
flags += ["/I" + move(i) for i in values("AdditionalIncludeDirectories")]
flags += ["/D" + d.replace('\\"', '"') for d in values("PreprocessorDefinitions")]

entries = []
for item in proj.iterfind(".//m:ItemGroup/m:ClCompile", NS):
    source = item.get("Include") or ""
    if not source.lower().endswith((".cpp", ".cc", ".cxx")) or "cmake_pch" in source:
        continue
    source = move(source)
    if source.lower().startswith(tree.lower() + os.sep):
        entries.append({"directory": tree, "file": source, "arguments": ["clang-cl", *flags, "/c", source]})

os.makedirs(a.out, exist_ok=True)
db = os.path.join(a.out, "compile_commands.json")
json.dump(entries, open(db, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
json.dump({"compile_commands": db, "resource_dir": a.resource_dir, "system_includes": system,
           "extra_args": ["-D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH"]},
          open(os.path.join(a.out, "settings.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(len(entries), "件の翻訳単位")
