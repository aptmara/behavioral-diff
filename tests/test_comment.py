"""PR コメントの本文と投稿。GitHub の API はローカルの HTTP サーバーで代える。"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from behavioral_diff import comment
from behavioral_diff.report import comment_md
from behavioral_diff.report.comment_md import MARKER, MAX_LENGTH, render_comment

REPO = Path(__file__).resolve().parents[1]
NAME = "owner/game"
HEAD = "a" * 40
BASE = "b" * 40
TOKEN = "secret-token"
RUN_URL = "https://github.com/owner/game/actions/runs/7"


# ---- レポートの組み立て


def node(text, op="added", kind="call", children=None, line=3):
    value = {"text": text, "line": line}
    return {"op": op, "kind": kind, "slot": "body", "before": None if op == "added" else value,
            "after": None if op == "removed" else value, "children": children or []}


def function(name="Judge", flow=None, match="same_signature"):
    where = {"path": "src/a.cpp", "start": 1, "end": 9}
    return {"id": name, "short_name": name, "match": match, "changes": [], "flow": flow or [node("Jump()")],
            "before": None if match == "added" else where, "after": None if match == "removed" else where}


def conditions(count, rows=1, text="x", call=""):
    return [function(flow=[{**node(f"{text} > {i}", "same", "condition"),
                            "children": [{**node(f"Do{i}_{j}({call})", kind="other"), "slot": "then"} for j in range(rows)]}])
            for i in range(count)]


def report(functions=None, warnings=(), **summary):
    functions = [function()] if functions is None else functions
    counts = dict.fromkeys(comment.COUNTS, 0) | {"changed": len(functions), "units_total": 2, "units_ok": 2} | summary
    return {"schema": 1, "title": "成果物の題名", "summary": counts, "functions": functions,
            "comparison": {"before": BASE, "after": HEAD, "repo_url": "https://evil.example"},
            "warnings": list(warnings)}


def warning(path="a.cpp", kind="unit_failed", detail="理由"):
    return {"kind": kind, "path": path, "message": "解析できませんでした", "detail": detail}


# ---- 本文


def test_folds_conditions_and_counts_rows():
    body = render_comment(report(conditions(5, rows=12)), RUN_URL)
    opened, folded = body.split("<summary>ほかの条件 2件</summary>")
    assert body.startswith(MARKER + "\n## Behavioral Diff\n")
    assert opened.count("#### ") == 3 and folded.count("#### ") == 2
    assert body.count("ほか2件") == 5 and "Do0\\_9" in body and "Do0\\_10" not in body
    assert "</summary>\n\n#### " in body and body.count("<details>") == body.count("</details>")
    assert f"]({RUN_URL})" in body and "コードは実行していません。比較: `bbbbbbb` → `aaaaaaa`" in body
    assert "成果物の題名" not in body and "evil.example" not in body
    assert not re.search("品質|複雑さ|共通処理", body)


@pytest.mark.parametrize("count, rows", [(400, 10), (12, 10)])
def test_stays_within_limit(count, rows):
    long = "@#|" * 60 if count == 12 else "value" * 20
    value = report(conditions(count, rows, long, long if count == 12 else ""), [warning("@" * 500, detail="#" * 500)] * 60)
    body = render_comment(value, RUN_URL)
    assert len(body) <= MAX_LENGTH
    dropped = re.search(r"条件 (\d+)件を省略", body)
    assert dropped and body.count("#### ") + int(dropped[1]) == count
    assert body.count("<details>") == body.count("</details>") and body.count("<code>") == body.count("</code>")
    assert re.search(r"ほか\d+件\n\n</details>", body) and body.rstrip().endswith("`aaaaaaa`")
    assert all(line.endswith("|") for line in body.splitlines() if line.startswith("|"))


def test_hostile_strings():
    evil = "@user #12 GH-3 --> </details> a|b\n<img src=x> http://x.example www.x.example [l](u) ![i](u) `q` $x$"
    value = report([function(evil, [{**node(evil, "same", "condition"), "children": [{**node(evil), "slot": "then"}]}])],
                   [warning(evil, detail=evil)])
    body = render_comment(value, RUN_URL).replace(MARKER, "").replace(f"]({RUN_URL})", "")
    body = re.sub(r"&#\d+;", "", body)  # 実体参照の番号は参照リンクにならない
    for raw in ("@user", "#12", "GH-3", "-->", "<img", "http://", "www.x", "[l](", "![i](", "$x$", "a|b"):
        assert raw not in body, raw
    assert body.count("</details>") == body.count("<details>") == 1
    table = [line for line in body.splitlines() if line.startswith("| ")]
    assert table and all(line.count("|") == 4 for line in table)


@pytest.mark.parametrize("extra, warnings, expected", [
    ({"units_failed": 1}, [warning()], "差分なしとは判断できません"),
    ({}, [], "構造差分は 0件"),
    ({"units_total": 0, "units_ok": 0}, [], "対象なし"),
    ({}, [warning(kind="config_changed")], "構造差分は 0件"),
])
def test_empty_states(extra, warnings, expected):
    body = render_comment(report([], warnings, **extra), RUN_URL)
    assert expected in body
    assert ("未確認の範囲 1件" in body) == ("units_failed" in extra)
    assert "変更なし" not in body


def test_missing_is_shown_above_differences():
    body = render_comment(report(warnings=[warning()] * 25), RUN_URL)
    assert body.index("未確認の範囲 25件") < body.index("### 動作差分")
    assert "差分の有無を判断できません" in body and "ほか5件" in body


# ---- 投稿


def archive(value, name="report.json", method=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as z:
        z.writestr(name, value if isinstance(value, (str, bytes)) else json.dumps(value))
    return out.getvalue()


class Fake:
    """API と成果物の置き場の代わり。"""

    def __init__(self):
        self.pull = {"number": 5, "state": "open", "head": {"sha": HEAD, "repo": {"id": 2}},
                     "base": {"repo": {"full_name": NAME}}}
        self.pulls = None
        self.comments: list = []
        self.zip = archive(report())
        self.artifacts = [{"id": 9, "name": "behavioral-diff", "expired": False}]
        self.writes, self.requests, self.errors = [], [], {}
        self.current = None  # 投稿直前の head

    def respond(self, method, path, query, headers, data):
        self.requests.append((method, path, query, headers.get("Authorization")))
        if self.errors.get(method, []) and path != "/blob":
            return self.errors[method].pop(0)
        page = int(query.get("page", ["1"])[0])
        root = f"/repos/{NAME}"
        if path == "/blob":
            return 200, {}, self.zip
        if path == f"{root}/pulls":
            return 200, {}, self.pulls or [self.pull]
        if path in (f"{root}/pulls/5", f"{root}/pulls/6"):
            return 200, {}, self.current or self.pull
        if path == f"{root}/actions/runs/7/artifacts":
            return 200, {}, {"artifacts": self.artifacts}
        if path == f"{root}/actions/artifacts/9/zip":
            return 302, {"Location": self.blob}, b""
        if method == "GET" and path in (f"{root}/issues/5/comments", f"{root}/issues/6/comments"):
            return 200, {}, self.comments[(page - 1) * 100:page * 100]
        if method in ("POST", "PATCH"):
            self.writes.append((method, path, data["body"]))
            return 201, {}, {}
        return 404, {}, {}


def own(body, number=1, login=comment.BOT, kind="Bot"):
    return {"id": number, "body": body, "user": {"login": login, "type": kind}}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_any(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length)) if length else None
            status, headers, body = state.respond(self.command, url.path, parse_qs(url.query), self.headers, data)
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = handle_any

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    state.blob = f"http://127.0.0.1:{port}/blob"
    state.run = {"id": 7, "event": "pull_request", "conclusion": "success", "head_sha": HEAD, "head_branch": "topic",
                 "head_repository": {"id": 2, "owner": {"login": "forker"}}}
    state.waits = []
    monkeypatch.setattr(comment, "_sleep", state.waits.append)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    def run(**env):
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"workflow_run": state.run}), encoding="utf-8")
        return comment.main({"GITHUB_EVENT_PATH": str(event), "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": NAME,
                             "GITHUB_API_URL": f"http://127.0.0.1:{port}", **env})

    state.main = run
    yield state
    server.shutdown()
    server.server_close()


def test_posts_for_fork_without_leaking_token(fake, capsys):
    assert fake.main() == 0
    ((method, path, body),) = fake.writes
    assert (method, path) == ("POST", f"/repos/{NAME}/issues/5/comments")
    assert body.startswith(MARKER) and "Judge" in body and RUN_URL in body
    pulls = next(q for _, p, q, _ in fake.requests if p.endswith("/pulls"))
    assert pulls["head"] == ["forker:topic"] and pulls["state"] == ["open"]
    auth = {p: a for _, p, _, a in fake.requests}
    assert auth["/blob"] is None and auth[f"/repos/{NAME}/actions/artifacts/9/zip"] == f"Bearer {TOKEN}"
    assert TOKEN not in "".join(capsys.readouterr()) + body


def test_updates_own_last_comment_only(fake):
    fake.comments = [own("x", n) for n in range(100)] + [
        own(MARKER + " 古い", 200), own(MARKER + " 古い", 201),
        own(MARKER, 300, "someone", "User"), own("引用 " + MARKER, 301)]
    assert fake.main() == 0
    ((method, path, body),) = fake.writes
    assert (method, path) == ("PATCH", f"/repos/{NAME}/issues/comments/201")
    fake.comments, fake.writes = [own(body, 201)], []
    assert fake.main() == 0 and fake.writes == []


def test_does_not_overwrite_others(fake):
    fake.comments = [own(MARKER, 1, "someone", "User"), own(MARKER, 2, comment.BOT, "User")]
    assert fake.main() == 0 and [w[0] for w in fake.writes] == ["POST"]


@pytest.mark.parametrize("change", [{"sha": "c" * 40}, {"repo": {"id": 3}}, {"repo": None}])
def test_ignores_other_pulls(fake, change):
    fake.pull["head"].update(change)
    assert fake.main() == 0 and fake.writes == []


def test_head_changed_before_posting(fake):
    fake.current = {"state": "open", "head": {"sha": "c" * 40}}
    assert fake.main() == 0 and fake.writes == []


@pytest.mark.parametrize("change", [{"event": "push"}, {"conclusion": "skipped"}, {"conclusion": "action_required"},
                                    {"conclusion": "neutral"}, {"conclusion": "stale"}, {"head_repository": None}])
def test_does_nothing(fake, change, capsys):
    fake.run.update(change)
    assert fake.main() == 0 and fake.requests == [] and "何もしません" in capsys.readouterr().err


def broken(value):
    value["functions"][0]["flow"][0]["after"] = {"text": "秘密の内容", "line": "x"}
    return value


@pytest.mark.parametrize("data", [
    archive("{ 秘密の内容"), archive(broken(report())), archive({**report(), "comparison": {"after": "c" * 40}}),
    archive(report([function("秘密の内容")], changed="秘密の内容")), b"not a zip",
    archive(report(), method=zipfile.ZIP_BZIP2), archive("[" * 100_000),
], ids=["json", "type", "sha", "count", "zip", "bzip2", "deep"])
def test_unreadable_result(fake, data, capsys):
    fake.zip = data
    assert fake.main() == 0
    ((_, _, body),) = fake.writes
    assert comment.UNREADABLE in body and "秘密の内容" not in body + capsys.readouterr().err


@pytest.mark.parametrize("limit", ["MAX_ZIP", "MAX_JSON"])
def test_too_large(fake, monkeypatch, limit):
    fake.zip = archive(json.dumps(report()) + " " * 100_000)
    monkeypatch.setattr(comment, limit, 100)
    assert fake.main() == 0 and comment.UNREADABLE in fake.writes[0][2]


@pytest.mark.parametrize("case", ["no_artifact", "expired", "other_name", "no_report"])
def test_no_result_replaces_old_comment(fake, case):
    fake.run["conclusion"] = "failure"
    fake.comments = [own(MARKER + " 前の成功", 8)]
    if case == "no_artifact":
        fake.artifacts = []
    elif case == "no_report":
        fake.zip = archive("x", "summary.md")
    else:
        fake.artifacts[0].update({"expired": True} if case == "expired" else {"name": "other"})
    assert fake.main() == 0
    ((method, _, body),) = fake.writes
    assert method == "PATCH" and comment.NO_RESULT in body and RUN_URL in body


def test_retries(fake):
    fake.errors = {"GET": [(502, {}, {}), (429, {"Retry-After": "7"}, {})], "POST": [(500, {}, {})]}
    assert fake.main() == 0 and len(fake.writes) == 1 and 7 in fake.waits
    posts = [i for i, r in enumerate(fake.requests) if r[0] == "POST"]
    between = fake.requests[posts[0] + 1:posts[1]]
    assert any(p.endswith("/issues/5/comments") for _, p, _, _ in between)  # 投稿の前に一覧を取り直す


@pytest.mark.parametrize("headers, expected", [({}, "pull-requests: write と actions: read"),
                                               ({"x-ratelimit-remaining": "0"}, "回数制限")])
def test_forbidden(fake, headers, expected, capsys):
    fake.errors = {"POST": [(403, headers, {})] * comment.ATTEMPTS}
    assert fake.main() == 1 and fake.writes == []
    err = capsys.readouterr().err
    assert expected in err and TOKEN not in err and "topic" not in err


def test_token_is_not_logged_on_unexpected_error(fake, capsys):
    assert fake.main(GITHUB_TOKEN="secret\nvalue") == 1
    assert "secret" not in capsys.readouterr().err


def test_imports_only_standard_library():
    code = ("import sys; before = set(sys.modules); sys.path.insert(0, sys.argv[1]); import behavioral_diff.comment\n"
            "new = {m.split('.')[0] for m in set(sys.modules) - before}\n"
            "print(sorted(new - set(sys.stdlib_module_names) - {'behavioral_diff'}))\n"
            "print([m for m in sys.modules if m.startswith('behavioral_diff.adapters')])")
    done = subprocess.run([sys.executable, "-I", "-c", code, str(REPO)], capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["[]", "[]"], done.stdout


def test_action_command_runs(tmp_path):
    """comment/action.yml の run の Python を、cwd に同名のモジュールを置いて実行する。"""
    text = (REPO / "comment" / "action.yml").read_text(encoding="utf-8")
    code = re.search(r"python3 -I -X utf8 -c '([^']+)'", text)[1]
    (tmp_path / "behavioral_diff.py").write_text("raise SystemExit(9)", encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text("{}", encoding="utf-8")
    env = {**os.environ, "BD_ROOT": str(REPO / "comment" / ".."), "GITHUB_EVENT_PATH": str(event),
           "GITHUB_EVENT_NAME": "workflow_run"}
    done = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, encoding="utf-8")
    assert done.returncode == 0 and "何もしません" in done.stderr, done.stderr


def test_causes_are_listed_and_capped():
    cause = node("Play(Kind::Fast)")
    target = {**node("kind == Kind::Fast", "same", "condition"), "children": [{**node("Jump()"), "slot": "then"}]}
    callers = [function(f"Caller{i}", [cause]) for i in range(12)]
    body = render_comment(report([function("Judge", [target]), *callers]), RUN_URL)
    assert body.count("- きっかけ: ") == 10 and "きっかけはほか2件" in body and "推定です" in body


@pytest.mark.parametrize("conclusion", ["success", "cancelled"])
def test_several_pulls_get_notice_only(fake, conclusion):
    fake.run["conclusion"] = conclusion
    fake.pulls = [fake.pull, {**fake.pull, "number": 6}]
    assert fake.main() == 0
    assert [w[1].split("/")[-2] for w in fake.writes] == ["5", "6"]
    assert all(comment.AMBIGUOUS in body and RUN_URL in body and "Judge" not in body for _, _, body in fake.writes)
    assert not any("artifacts" in path for _, path, _, _ in fake.requests)


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_cancelled_run_replaces_old_result(fake, conclusion):
    fake.run["conclusion"] = conclusion
    fake.comments = [own(MARKER + " 前の成功", 8)]
    assert fake.main() == 0
    ((method, _, body),) = fake.writes
    assert method == "PATCH" and comment.NO_RESULT in body and "Judge" not in body
    fake.writes, fake.current = [], {"state": "open", "head": {"sha": "c" * 40}}
    assert fake.main() == 0 and fake.writes == []


def test_values_that_decide_condition():
    old = node("lim = 3", "changed", "assign")
    old["before"] = {"text": "lim = 3", "line": 3}
    old["after"] = {"text": "lim = 9", "line": 3}
    condition = {**node("x > lim", "same", "condition"), "children": [{**node("J()"), "slot": "then"}]}
    body = render_comment(report([function("Judge", [old, condition])]), RUN_URL)
    assert "条件の値が決まるところ\n\n- Judge: <code>lim = 3</code> → <code>lim = 9</code>" in body
    assert "<code>J</code>" in body and "推定です" in body
    added = node("lim = 9", "added", "assign")
    many = [function(f"Set{i}", [added]) for i in range(7)]
    body = render_comment(report([function("Judge", [condition]), *many]), RUN_URL)
    assert body.count(": <code>lim = 9</code>") == 5 and "- ほか2件" in body and "→ <code>" not in body


def test_config_change_without_functions():
    value = report([], [{"kind": "config_changed", "path": None, "message": "構成", "detail": ""}])
    value["config_changes"] = [{"units": [f"u{i}.cpp" for i in range(7)]}]
    comment.check_report(value, HEAD)
    body = render_comment(value, RUN_URL)
    assert "構造差分は 0件" in body and "未確認" not in body
    assert "コンパイル条件などの構成が変わりました（影響する解析単位 7件: u0.cpp, " in body


def test_new_and_removed_functions_are_listed_by_name():
    added = [function(f"New{i}", [node("Secret()")], "added") for i in range(35)]
    body = render_comment(report([*added, function("Old", match="removed")], [warning()]), RUN_URL)
    assert "解析できた範囲では、既存の関数に変更はありません。新規関数 35件、削除した関数 1件" in body
    assert "<summary>新規関数 35件</summary>" in body and "ほか5件" in body and "- Old（src/a.cpp）" in body
    assert "未確認の範囲 1件" in body and "Secret" not in body and "| どこで" not in body
    body = render_comment(report([function("Judge"), *added]), RUN_URL)
    table = [line for line in body.splitlines() if line.startswith("| ")]
    assert any("Judge" in line for line in table) and not any("New" in line for line in table)


@pytest.mark.parametrize("limit, size", [("MAX_FUNCTIONS", 1), ("MAX_NODES", 3)])
def test_too_large_to_draw(fake, monkeypatch, limit, size):
    monkeypatch.setattr(comment, limit, size)
    fake.zip = archive(report(conditions(2), [warning()]))
    assert fake.main() == 0
    body = fake.writes[0][2]
    assert "変更が大きすぎてコメントには表示できません" in body and "変更した関数 2" in body
    assert "未確認の範囲 1件" in body and RUN_URL in body and "Do0" not in body
