# Behavioral Diff

C++ の PR を変更前後で静的に解析し、コード構造の変化をレポート（`report.json`、`summary.md`、`index.html`）にします。コードは実行しません。

## 制限

- Windows / MSVC と CMake（Ninja）のプロジェクトのみです。`CMakeLists.txt` はリポジトリの直下に置いてください。
- cmake の設定だけを行い、ビルドはしません。ビルドで生成するヘッダーに依存するコードは解析できないことがあります。
- サブモジュールと Git LFS の実体は取りません。
- 解析は PR のコード（CMake の設定を含む）を実行します。書き込み権限や秘密情報を与えないジョブで動かしてください。

## GitHub Action

例は [examples/behavioral-diff.yml](examples/behavioral-diff.yml)。checkout には `fetch-depth: 0` が必要です。

| 入力 | 内容 |
|---|---|
| `base`、`head`、`title` | 既定は PR の base（マージコミットの第1親）・head・題名。`pull_request` では checkout の `ref` を指定しないでください |
| `cmake-args`、`targets`、`ignore-defines` | 1行1個 |
| `toolset` | MSVC の版（既定 14.44） |
| `artifact-name`、`retention-days` | 成果物の名前と保存日数 |

出力は `report-dir` と `exit-code`。ジョブ要約に `summary.md` を追記し、レポートを成果物にします。

## PR のコメントに出す

利用側のリポジトリの `.github/workflows/` に2つのファイルを置きます。

- [examples/behavioral-diff.yml](examples/behavioral-diff.yml): 解析。読み取り権限だけで PR のコードを扱います。
- [examples/behavioral-diff-comment.yml](examples/behavioral-diff-comment.yml): 投稿。解析の完了（`workflow_run`）で起動し、`pull-requests: write` を持ちます。PR のコードは取得も実行もしません。

コメントには、変更マップ、変更した関数のフローチャート、条件ごとの動作差分が載ります。コメントは PR ごとに1件で、再実行すると同じコメントを更新します。投稿のファイルは既定ブランチに入るまで動きません。解析の `artifact-name` を変えた場合は、投稿側の `artifact-name` も合わせてください。`token` を別のトークンにすると、前のコメントを見つけられず、毎回新しく投稿します。

解析の結果は PR のコードが動いた後の成果物なので、改ざんは防げません。自動承認やマージの根拠に使わないでください。

## 手元での実行

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
.venv\Scripts\python -m behavioral_diff.ci --repo C:\path\to\repo --base main --head HEAD `
  --out C:\temp\bd-report --work C:\temp\bd-work --target MyApp
```

`--cmake-arg=-DNAME=値`、`--ignore-define NAME`、`--toolset`、`--jobs` も指定できます。`--keep` は作業ツリーを残します（次に実行する前に `git worktree remove` で消してください）。

準備と比較を分けて実行する場合は、版ごとに次を実行し、できた `settings.json` を `python -m behavioral_diff compare` に渡します。

```powershell
.venv\Scripts\python -m behavioral_diff.adapters.cpp_clang.prepare --tree C:\path\to\tree --out C:\temp\bd-before
```

## 終了値

`0` 解析完了（変更前だけの失敗を含む）、`2` 比較基準が不明・変更後の全対象が解析不能・変更後の準備失敗（ci のみ）、`3` 成果物の生成失敗。
