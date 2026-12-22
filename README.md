# Behavioral Diff

C++ の PR を変更前後で静的に解析し、コード構造の変化をレポート（`report.json`、`summary.md`、`index.html`）にします。コードは実行しません。

## 導入

次のファイルを `.github/workflows/behavioral-diff.yml` に置くと、PR に結果のコメントが付きます。ファイルを追加した PR から動きます。

```yaml
name: Behavioral Diff
on: pull_request

permissions:
  contents: read
  actions: read
  pull-requests: write

jobs:
  behavioral-diff:
    uses: aptmara/behavioral-diff/.github/workflows/pr.yml@v1
```

コメントは PR ごとに1件で、push のたびに同じコメントを更新します。CMake の設定に引数が要るときなどは、`uses` の下に `with` を足します。

```yaml
    with:
      targets: MyApp
      cmake-args: -DBUILD_TESTING=OFF
```

| 入力 | 内容 |
|---|---|
| `targets` | 解析する CMake のターゲット（1行1個）。既定はすべて。絞ると速くなります |
| `cmake-args` | cmake に足す引数（1行1個） |
| `ignore-defines` | コミット番号など、毎回変わる値を持つマクロの名前（1行1個） |
| `toolset` | MSVC の版（既定 14.44） |
| `timeout-minutes` | 解析の制限時間（既定 60 分） |

1つの PR で呼ぶのは1回だけにしてください（2回呼ぶと、先の実行が取り消されます）。ターゲットが複数あるときは、`targets` に改行で並べます。

動かないときは次を確かめてください。

- **ワークフローが始まらない**: 上の `permissions` の3行が必要です。Actions の利用を制限しているリポジトリでは、`aptmara/behavioral-diff` と `actions/*` を許可してください。
- **「比較できませんでした」と出る**: 実行ログの cmake の出力を見てください。必要な引数は `cmake-args` で渡します。
- **コメントが付かない**: フォークからの PR には書き込めません。結果は実行のページの要約に出ます。コメントも付けたい場合は「フォークからの PR にもコメントする」を見てください。

## 制限

- Windows / MSVC と CMake（Ninja）のプロジェクトのみです。`CMakeLists.txt` はリポジトリの直下に置いてください。
- cmake の設定だけを行い、ビルドはしません。ビルドで生成するヘッダーに依存するコードは解析できないことがあります。
- サブモジュールと Git LFS の実体は取りません。
- GitHub Enterprise Server では、上の1ファイルの形は使えません。

解析は PR のコード（CMake の設定を含む）を実行します。そのジョブには読み取り権限だけを渡し、コメントは PR のコードを取らない別のジョブが書きます。解析の結果は PR のコードが動いた後のものなので、改ざんは防げません。自動承認やマージの根拠に使わないでください。

`@v1` は更新で動くタグです。版を固定したい場合は、コミットの SHA（40桁）を指定してください。中で使う Action も同じ版になります。

## フォークからの PR にもコメントする

上のファイルの代わりに、次の2つを `.github/workflows/` に置きます。投稿のファイルは既定ブランチに入るまで動きません。

- [examples/fork/behavioral-diff.yml](examples/fork/behavioral-diff.yml): 解析。読み取り権限だけで動きます。
- [examples/fork/behavioral-diff-comment.yml](examples/fork/behavioral-diff-comment.yml): 投稿。解析の完了（`workflow_run`）で起動します。

解析の `artifact-name` を変えた場合は、投稿側の `artifact-name` も合わせてください。`token` を別のトークンにすると、前のコメントを見つけられず、毎回新しく投稿します。

## Action を直接使う

自分のジョブに組み込む場合は `aptmara/behavioral-diff@v1` を使います。Windows のランナーと、`fetch-depth: 0` の checkout が必要です。入力は上の表の `timeout-minutes` 以外と、次のものです。

| 入力 | 内容 |
|---|---|
| `base`、`head`、`title` | 既定は PR の base（マージコミットの第1親）・head・題名。`pull_request` では checkout の `ref` を指定しないでください |
| `artifact-name`、`retention-days` | 成果物の名前と保存日数 |

出力は `report-dir` と `exit-code`。ジョブ要約に `summary.md` を追記し、レポートを成果物にします。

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

## ライセンス

[MIT](LICENSE)
