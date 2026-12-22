"""解析の結果を PR のコメントに出す。書き込み権限のある、解析とは別のジョブで動かす。

workflow_run で起動するか、pull_request の実行の中で解析のジョブの後に動かす。

標準ライブラリだけを使い、言語アダプタは読み込まない。PR のコードは取得も実行もしない。
成果物は PR のコードが動いた後のものなので、投稿先はイベントと API から求め、中身は検査してから本文を作り直す。
"""

from __future__ import annotations

import http.client
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from .report.comment_md import MARKER, render_comment, render_notice, render_too_large

MAX_ZIP = 50 * 1024 * 1024
MAX_JSON = 100 * 1024 * 1024
MAX_RESPONSE = 20 * 1024 * 1024
MAX_PAGES = 100
MAX_FUNCTIONS = 2_000
MAX_NODES = 200_000
MAX_INACTIVE = 10_000
MAX_OUTSIDE = 50_000
ATTEMPTS = 4
MAX_WAIT = 20
TIMEOUT = 60
BOT = "github-actions[bot]"
NO_RESULT = "比較できませんでした。実行ログを確認してください。"
UNREADABLE = "結果を読めませんでした。実行ログを確認してください。"
AMBIGUOUS = "同じブランチから複数のPRがあり、どのPRの結果か特定できません。"
NO_PERMISSION = ("権限がありません（403）。ワークフローの permissions に pull-requests: write と actions: read "
                 "を指定してください")
COUNTS = ("changed", "added", "removed", "unchanged", "units_total", "units_ok", "units_failed",
          "unsupported_files", "outside_changed")
_sleep = time.sleep


class CommentError(Exception):
    pass


class TooLarge(Exception):
    """描画に時間がかかりすぎる大きさ。件数などの検査は済んでいる。"""


class Retryable(CommentError):
    def __init__(self, message: str, wait: float | None = None):
        super().__init__(message)
        self.wait = wait


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _pause(error: Retryable, attempt: int) -> None:
    _sleep(min(error.wait if error.wait is not None else 2 ** attempt, MAX_WAIT))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib は転送先にも Authorization を送るので、自動では追わない。"""

    def redirect_request(self, *args, **kwargs):
        return None


def _read(response, limit: int) -> bytes:
    """宣言された長さは信じず、実際に読んだ量で止める。limit を超えた分は1バイトだけ読む。"""
    chunks, size = [], 0
    while size <= limit:
        chunk = response.read(min(65536, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _failure(error: urllib.error.HTTPError, where: str) -> CommentError:
    status, headers = error.code, error.headers
    wait = headers.get("Retry-After", "")
    limited = status == 403 and (wait or headers.get("x-ratelimit-remaining") == "0")
    if status == 429 or status >= 500 or limited:
        reason = "API の回数制限です" if status == 429 or limited else "API がエラーを返しました"
        return Retryable(f"{reason}（{status} {where}）", int(wait) if wait.isdigit() else None)
    if status == 403:
        return CommentError(f"{NO_PERMISSION}（{where}）")
    return CommentError(f"API が失敗しました（{status} {where}）")


class GitHub:
    def __init__(self, api_url: str, repo: str, token: str):
        self.base = f"{api_url.rstrip('/')}/repos/{repo}"
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "behavioral-diff"}
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _send(self, method: str, path: str, data: dict | None = None):
        """(本文, 転送先) を返す。"""
        where = f"{method} {path.partition('?')[0]}"  # query にはブランチ名が入るので、ログに出さない
        body = None if data is None else json.dumps(data).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=body, headers=self._headers, method=method)
        try:
            with self._opener.open(request, timeout=TIMEOUT) as response:
                return _read(response, MAX_RESPONSE), None
        except urllib.error.HTTPError as error:
            if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                return b"", error.headers["Location"]
            raise _failure(error, where) from None
        except (OSError, http.client.HTTPException) as error:
            raise Retryable(f"通信に失敗しました（{type(error).__name__} {where}）") from None

    def request(self, method: str, path: str, data: dict | None = None):
        """JSON の API。POST は二重に投稿しないよう、ここでは再試行しない。"""
        for attempt in range(ATTEMPTS):
            try:
                body, location = self._send(method, path, data)
                if location or len(body) > MAX_RESPONSE:
                    raise CommentError(f"API の応答を扱えません（{method} {path.partition('?')[0]}）")
                return json.loads(body)
            except Retryable as error:
                if method == "POST" or attempt == ATTEMPTS - 1:
                    raise
                _pause(error, attempt)

    def pages(self, path: str, key: str | None = None) -> list:
        items: list = []
        joint = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            result = self.request("GET", f"{path}{joint}per_page=100&page={page}")
            batch = result[key] if key else result
            items += batch
            if len(batch) < 100:
                break
        return items

    def download(self, path: str, limit: int) -> bytes:
        for attempt in range(ATTEMPTS):
            try:
                body, location = self._send("GET", path)
                if not location:
                    return body[:limit + 1]
                scheme = urllib.parse.urlsplit(location).scheme
                if scheme != "https" and not (scheme == "http" and self.base.startswith("http://")):
                    raise CommentError("成果物の転送先が https ではありません")
                # 転送先（別ホスト）には Authorization を送らない
                request = urllib.request.Request(location, headers={"User-Agent": "behavioral-diff"})
                try:
                    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                        return _read(response, limit)
                except (OSError, http.client.HTTPException) as error:  # 転送先の URL は署名を含むので出さない
                    raise Retryable(f"成果物を取得できません（{type(error).__name__}）") from None
            except Retryable as error:
                if attempt == ATTEMPTS - 1:
                    raise
                _pause(error, attempt)


# ---- 成果物の検査 ----------------------------------------------------------

def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError(what)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 12


def _check_text(value) -> None:
    _need(value is None or (isinstance(value, dict) and isinstance(value.get("text"), str)), "text")


def _check_node(node, total: list) -> None:
    total[0] += 1
    if total[0] > MAX_NODES:
        raise TooLarge
    _need(isinstance(node, dict) and isinstance(node.get("op"), str), "flow")
    if node["op"] == "fold":
        _need(_is_int(node.get("count")), "count")
        return
    _need(isinstance(node.get("kind"), str) and isinstance(node.get("slot"), (str, type(None))), "kind")
    for side in ("before", "after"):
        _need(side in node, side)
        _check_text(node[side])
        _need(node[side] is None or _is_int(node[side].get("line")), "line")
    _need(node["before"] is not None or node["after"] is not None, "flow")
    children = node.get("children")
    _need(children is None or isinstance(children, list), "children")
    for child in children or []:
        _check_node(child, total)


def _check_outside_side(side) -> None:
    if side is None:
        return
    _need(isinstance(side, dict) and all(isinstance(side.get(k), str) for k in ("path", "text", "label"))
          and _is_int(side.get("line")) and _is_int(side.get("end_line"))
          and isinstance(side.get("access"), (str, type(None))) and isinstance(side.get("scope", ""), str),
          "outside_changes")


def _check_outside(files) -> None:
    """関数の外の変更。古い report.json にはない。"""
    _need(isinstance(files, list), "files")
    total = 0
    for file in files:
        _need(isinstance(file, dict), "files")
        changes = file.get("outside_changes", [])
        _need(isinstance(changes, list) and _is_int(file.get("outside_omitted", 0)), "outside_changes")
        if changes or file.get("outside_omitted"):
            _need(isinstance(file.get("path"), str) and isinstance(file.get("status"), str), "files")
        total += len(changes)
        if total > MAX_OUTSIDE:
            raise TooLarge
        for change in changes:
            _need(isinstance(change, dict)
                  and all(isinstance(change.get(k), str) for k in ("op", "kind", "label", "scope", "name"))
                  and all(isinstance(change.get(k), (str, type(None))) for k in ("doc", "scope_doc", "function_id")),
                  "outside_changes")
            children = change.get("children")
            _need(isinstance(children, list) and all(
                isinstance(c, dict) and isinstance(c.get("kind"), str) and isinstance(c.get("label"), str)
                and _is_int(c.get("count")) for c in children), "outside_changes")
            total += len(children)
            if total > MAX_OUTSIDE:
                raise TooLarge
            _need(isinstance(change.get("text_same", False), bool), "outside_changes")
            for side in ("before", "after"):
                _need(side in change, "outside_changes")
                _check_outside_side(change[side])
            _need(change["op"] in ("added", "removed", "changed", "moved", "reordered")
                  and (change["before"] is None) == (change["op"] == "added")
                  and (change["after"] is None) == (change["op"] == "removed"), "outside_changes")


def check_report(report, head_sha: str) -> None:
    """描画に使う項目の型と、対象のコミットを確かめる。"""
    _need(isinstance(report, dict) and report.get("schema") == 1, "schema")
    comparison, summary = report.get("comparison"), report.get("summary")
    _need(isinstance(comparison, dict) and comparison.get("after") == head_sha, "comparison.after")
    _need(isinstance(comparison.get("before"), str), "comparison.before")
    _need(isinstance(summary, dict) and all(_is_int(summary.get(k)) for k in COUNTS), "summary")
    _need(_is_int(summary.get("unclassified", 0)) and _is_int(summary.get("outside_items", 0)), "summary")
    _check_outside(report.get("files", []))
    _need(isinstance(report.get("warnings"), list), "warnings")
    for warning in report["warnings"]:
        _need(isinstance(warning, dict) and isinstance(warning.get("kind"), str)
              and isinstance(warning.get("message"), str)
              and all(isinstance(warning.get(k), (str, type(None))) for k in ("path", "detail")), "warnings")
    changes = report.get("config_changes", [])
    _need(isinstance(changes, list) and all(
        isinstance(c, dict) and isinstance(c.get("units"), list) and all(isinstance(u, str) for u in c["units"])
        for c in changes), "config_changes")
    _need(isinstance(report.get("functions"), list), "functions")
    if len(report["functions"]) > MAX_FUNCTIONS:
        raise TooLarge
    total, inactive = [0], 0
    for function in report["functions"]:
        _need(isinstance(function, dict)
              and all(isinstance(function.get(k), str) for k in ("id", "short_name", "match")), "functions")
        for side in ("before", "after"):
            where = function.get(side)
            _need(where is None or (isinstance(where, dict) and isinstance(where.get("path"), str)), "path")
        _need(isinstance(function.get("flow"), list) and isinstance(function.get("changes"), list), "functions")
        # 以下は古い report.json にはない
        _need(all(isinstance(function.get(k), (str, type(None)))
                  for k in ("before_display", "after_display", "before_returns", "after_returns")), "signature")
        hidden = function.get("inactive_changes", [])
        _need(isinstance(hidden, list), "inactive_changes")
        inactive += len(hidden)
        if inactive > MAX_INACTIVE:
            raise TooLarge
        _need(all(isinstance(c, dict) and c.get("side") in ("before", "after") and _is_int(c.get("start"))
                  and _is_int(c.get("end")) and c["start"] <= c["end"] for c in hidden), "inactive_changes")
        for node in function["flow"]:
            _check_node(node, total)
        for change in function["changes"]:
            _need(isinstance(change, dict), "changes")
            for side in ("before", "after"):
                _need(side in change, side)
                _check_text(change[side])
            context = change.get("context")
            _need(context is None or (isinstance(context, list) and all(isinstance(t, str) for t in context)),
                  "context")


def _report_bytes(data: bytes) -> bytes | None:
    """zip から report.json だけをメモリに読む。ファイルは作らない。"""
    _need(len(data) <= MAX_ZIP, "zip が大きすぎます")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        try:
            info = archive.getinfo("report.json")
        except KeyError:
            return None
        # ほかの圧縮方式は、展開する量を区切れない
        _need(info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), "圧縮方式")
        with archive.open(info) as f:
            content = _read(f, MAX_JSON)
    _need(len(content) <= MAX_JSON, "report.json が大きすぎます")
    return content


def build_body(github: GitHub, run_id: int, head_sha: str, name: str, run_url: str) -> str:
    artifacts = [a for a in github.pages(f"/actions/runs/{run_id}/artifacts", "artifacts")
                 if a["name"] == name and not a["expired"]]
    if not artifacts:
        return render_notice(NO_RESULT, run_url, head_sha)
    newest = max(int(a["id"]) for a in artifacts)  # 再実行で同じ名前が並ぶときは新しい方
    data = github.download(f"/actions/artifacts/{newest}/zip", MAX_ZIP)
    try:
        content = _report_bytes(data)
        if content is None:
            return render_notice(NO_RESULT, run_url, head_sha)
        report = json.loads(content.decode("utf-8-sig"))
        try:
            check_report(report, head_sha)
        except TooLarge:
            return render_too_large(report, run_url)
        return render_comment(report, run_url)
    except Exception as error:  # 内容はコメントにもログにも出さない
        _log(f"[警告] report.json を読めません（{type(error).__name__}）")
        return render_notice(UNREADABLE, run_url, head_sha)


# ---- 投稿 ------------------------------------------------------------------

def find_pulls(github: GitHub, repo: str, run: dict) -> list:
    """投稿先は成果物ではなく API から求める。"""
    head = run["head_repository"]
    query = urllib.parse.urlencode({"state": "open", "head": f"{head['owner']['login']}:{run['head_branch']}"})
    return [p["number"] for p in github.pages(f"/pulls?{query}")
            if p["head"]["sha"] == run["head_sha"] and (p["head"]["repo"] or {}).get("id") == head["id"]
            and p["base"]["repo"]["full_name"].lower() == repo.lower()]


def _own(comment: dict) -> bool:
    user = comment.get("user") or {}
    return ((comment.get("body") or "").startswith(MARKER)
            and user.get("login") == BOT and user.get("type") == "Bot")


def publish(github: GitHub, number: int, head_sha: str, body: str) -> None:
    for attempt in range(ATTEMPTS):
        # 再試行のたびに一覧を取り直し、失敗に見えた投稿が届いていても重ねないようにする
        found = [c for c in github.pages(f"/issues/{int(number)}/comments") if _own(c)]
        if found and found[-1]["body"].replace("\r\n", "\n") == body:
            _log(f"PR #{number}: 内容が同じなので更新しません")
            return
        pull = github.request("GET", f"/pulls/{int(number)}")
        if pull["state"] != "open" or pull["head"]["sha"] != head_sha:
            _log(f"PR #{number}: 閉じたか更新されたので投稿しません")
            return
        try:
            if found:
                github.request("PATCH", f"/issues/comments/{int(found[-1]['id'])}", {"body": body})
            else:
                github.request("POST", f"/issues/{int(number)}/comments", {"body": body})
            _log(f"PR #{number}: コメントを{'更新' if found else '投稿'}しました")
            return
        except Retryable as error:
            if found or attempt == ATTEMPTS - 1:  # PATCH は request の中で再試行済み
                raise
            _pause(error, attempt)


def _same_run(env, event: dict) -> dict | None:
    """pull_request の実行の中で動くとき、workflow_run の run と同じ形にする。投稿できない PR なら None。"""
    pull = event["pull_request"]
    source = pull["head"]["repo"]
    if not source or source["full_name"].lower() != env["GITHUB_REPOSITORY"].lower():
        return None
    return {"id": env["GITHUB_RUN_ID"], "event": "pull_request", "head_sha": pull["head"]["sha"],
            "conclusion": env.get("BEHAVIORAL_DIFF_RESULT") or "success", "head_repository": source,
            "number": int(pull["number"])}


def _run(env) -> None:
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        event = json.load(f)
    name = env.get("GITHUB_EVENT_NAME", "workflow_run")
    if name == "pull_request":
        run = _same_run(env, event)
        if run is None:
            return _log("フォークからの PR には書き込めないので何もしません。結果はジョブの要約にあります")
        return _post(env, run)
    run = event.get("workflow_run")
    if name != "workflow_run" or not isinstance(run, dict):
        return _log("workflow_run か pull_request のイベントではないので何もしません")
    _post(env, run)


def _post(env, run: dict) -> None:
    if run.get("event") != "pull_request":
        return _log("pull_request の実行ではないので何もしません")
    if run.get("conclusion") in ("skipped", "action_required", "neutral", "stale"):
        return _log("解析が実行されていないので何もしません")
    if not run.get("head_repository"):
        return _log("PR 元のリポジトリがないので何もしません")

    token = env.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise CommentError("GITHUB_TOKEN がありません")
    repo, run_id, head_sha = env["GITHUB_REPOSITORY"], int(run["id"]), str(run["head_sha"])
    github = GitHub(env.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
    pulls = [run["number"]] if "number" in run else find_pulls(github, repo, run)
    if not pulls:
        return _log("対象の PR がありません（閉じたか、更新されています）")
    server = (env.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    run_url = f"{server}/{repo}/actions/runs/{run_id}"
    if len(pulls) > 1:  # 取り違えないように、結果は出さない
        body = render_notice(AMBIGUOUS, run_url, head_sha)
    elif run.get("conclusion") in ("cancelled", "timed_out"):  # 前の結果を残さない
        body = render_notice(NO_RESULT, run_url, head_sha)
    else:
        body = build_body(github, run_id, head_sha, env.get("BEHAVIORAL_DIFF_ARTIFACT") or "behavioral-diff", run_url)
    for number in pulls:
        publish(github, number, head_sha, body)


def main(env=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        _run(os.environ if env is None else env)
        return 0
    except CommentError as error:
        _log(f"[エラー] {error}")
    except Exception as error:  # 例外の文にはヘッダーの値が入ることがあるので、種類だけを出す
        _log(f"[エラー] コメントを投稿できません（{type(error).__name__}）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
