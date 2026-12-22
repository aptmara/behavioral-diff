# 受け渡し形式（実装の基準）

技術設計書 §1・§4 を実装用に確定したもの。文字コードはUTF-8。パスは作業ルートからの相対で `/` 区切り。JSONの知らない項目は無視する。

## 1. 言語アダプタの呼び出し

別プロセス。終了値0で成功、それ以外は全対象が解析不能。標準エラーは診断用。

```
python -m behavioral_diff.adapters.cpp_clang plan    --root DIR --settings FILE --out FILE
python -m behavioral_diff.adapters.cpp_clang extract --root DIR --settings FILE --request FILE --out FILE [--jobs N]
```

`--settings` はアダプタ固有の設定JSON。核は中身を解釈しない。C++アダプタでは次を使う。

```json
{"compile_commands":"C:/path/compile_commands.json","resource_dir":"C:/.../lib/clang/18","system_includes":["C:/..."],"extra_args":["-D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH","-nobuiltininc"]}
```

準備に失敗した版は `{"error":"理由"}` だけを渡す。C++アダプタは理由を付けて異常終了し、理由はレポートの警告に出る。

### C++の準備（prepare）

```
python -m behavioral_diff.adapters.cpp_clang.prepare --tree DIR --out DIR [--resource-dir DIR] [--cmake-arg X ...] [--target NAME ...] [--ignore-define NAME ...] [--toolset 14.44]
```

- 指定した版の MSVC の環境で `cmake`（Ninja、Release）の設定だけを行う。ビルド先は `<tree>/.behavioral-diff`。
- `--out` に `compile_commands.json`（`arguments` の形）と `settings.json` を書く。失敗は終了値1。
- cmake には `-DCMAKE_CXX_SCAN_FOR_MODULES=OFF` を利用者の引数より前に渡し、`@…modmap` の引数は落とす。子プロセスの環境から `GITHUB_ENV`、`GITHUB_PATH`、`GITHUB_OUTPUT`、`GITHUB_STATE`、`GITHUB_STEP_SUMMARY`、`GITHUB_TOKEN`、`GH_TOKEN`、`ACTIONS_*`、`BEHAVIORAL_DIFF_*` を除く。
- settings の `notes`（文字列の一覧）は、解析していないものの説明。C++アダプタは plan の `notes` で返し、核は `not_analyzed` の警告にする。
- 作業ツリー外のソース（`notes` に書く）、`.behavioral-diff/_deps/` 配下、`cmake_pch.*` は除く。ほかの生成ソースは残す。
- `--target` は出力パスの `CMakeFiles/<target>.dir/` で選ぶ。指定の一部でも見つからなければ失敗（ci の変更前だけは `notes` にする）。残りが0件なら失敗。
- CMake の PCH の指定は消し、生成ヘッダーの `/FI` は、その中の `#include` ごとの `/FI` に置き換える（順序は保ち、見つかるものは絶対パスにする）。plan は相対の `/FI` をビルド先、探索フォルダの順で探し、なければ `unresolved_inputs` に載せる。
- `--ignore-define` のマクロの値は、文字列なら `"ignored"`、それ以外は `0` にする。
- `--resource-dir` を省くと、インストール済みの `clang_tidy` パッケージから探す。
- ヘッダーは、差し替え（`adapters/cpp_clang/msvc_headers`）、MSVC と Windows SDK、Clang の付属ヘッダーの順に探す（`-nobuiltininc`）。`__m128` の型や `__cpuid` の形を、実際のビルドと同じにするため。差し替えは DirectXMath だけで、読む間だけ `__clang__` を外し、MSVC でだけ定義される `XMVECTOR` の演算子を使えるようにする。

### CI（ci）

```
python -m behavioral_diff.ci --base REV --head REV --out DIR --work DIR [--repo DIR] [--title T] [--repo-url URL] [--resource-dir DIR] [--cmake-arg X ...] [--target NAME ...] [--ignore-define NAME ...] [--toolset V] [--jobs N] [--summary-file FILE] [--keep]
```

- 省いた引数は環境変数 `BEHAVIORAL_DIFF_*`（複数の値は1行1個）から読む。`--summary-file` の既定は `GITHUB_STEP_SUMMARY`。
- 変更前は base と head の merge-base。履歴の自動取得はせず、求まらなければ終了値2。
- `<work>/before`、`<work>/after` に作業ツリーを作る。すでにあれば失敗。自分が作ったものだけを片付ける。
- 準備に失敗した版は `error` の設定にして比較を続ける。終了値は compare と同じ。ただし変更後の準備に失敗した場合は、compare が0でも2にする。
- `summary.md` をジョブ要約に追記する。約1,000,000バイトを超える分は行の切れ目で切り、切ったことを書く。

### PR コメント（comment）

```
python -m behavioral_diff.comment
```

- `comment/action.yml` から `workflow_run` で呼ぶ。標準ライブラリだけを使い、言語アダプタを読み込まない。
- 入力は環境変数 `GITHUB_EVENT_PATH`、`GITHUB_TOKEN`、`GITHUB_API_URL`、`GITHUB_REPOSITORY`、`GITHUB_SERVER_URL`、`BEHAVIORAL_DIFF_ARTIFACT`（成果物名）。
- PR 番号は API で求める。成果物の `report.json` は `comparison.after` が `head_sha` と一致し、型と大きさ（zip 50MB、展開後 100MB）が規定内の場合だけ使う。題名と `repo_url` は使わない。
- 同じブランチの PR が複数あるとき、取り消し・時間切れのときは、結果を出さず短い通知にする。`skipped`、`action_required`、`neutral`、`stale` は何もしない。
- 関数が2,000件、flow の節が200,000件を超える場合は、件数とリンクだけにする。
- コメントは、先頭が `<!-- behavioral-diff -->` で `github-actions[bot]` が書いた最後のものを更新する。本文は60,000文字以内。
- 未確認の範囲の一覧は、同じ `message` の警告を1行にまとめ、件数と対象（`path（detail）`、1行20件まで）を出す。長さが足りなければ対象を減らし、入らない内容は「ほかN種類 M件」にする。件数は省かない。
- 図は Mermaid で書く。変更マップ（ファイルごと、2関数以上のとき）と、変更した関数のフローチャート（最大30関数、合計 45,000 文字まで）を載せる。変更のない処理は1つにまとめ、変更は省かない。ラベルの記号は、英数字に挟まれた `_` などを除いて文字コードにする。
  - 箱が30個を超えるか、見積もった幅が広い図は、入れ子の並び（条件の枝、繰り返し、try、分岐先、ラムダの中など）を別の図に切り出し、元の図には「変更あり（変更した文 N件）図2に続く」の箱を置く（移動しただけの既存の文は「囲みが変わった既存の処理 M件」として別に数え、0件のほうは書かない）。入れ子でない長い並びは途中で区切り、「図1の続き」にする。下へ抜ける線と break の線は、切り出した先を描いた結果（通る版）に合わせる。どの版も下へ抜けない箱には、抜け方が1種類なら「■ この中で終了」（関数の終了）「■ 次の繰り返しへ」「■ 例外を投げる」（同じ関数で捕まる例外）「■ 指定の場所へ移る」、混ざるなら「■ この後の処理へは進まない」と書く（そこへ来る版がなければ何も書かない）。片方の版だけが break で抜けるときは点線で「変更前（変更後）は途中で抜ける」、必ず break するときは「繰り返し・分岐を抜ける」、それ以外は「途中で抜ける場合」と書く。関数1つの図は最大16枚。16枚に収まらなければ幅の目安を緩める（コメントでは縮んで表示される）。それでも収まらない関数と、深すぎる関数は描かず、名前を出して詳しいレポートに任せる。
  - 最初に開いて見せるのはレポートの順で最大2関数（図の合計が 3,000 文字以下のもの）。残りは関数ごとの折りたたみにする。件数や長さが足りなければ短いものから選び、表示はレポートの順にする。2枚目以降の図の前には、どの図のどの文の中かを書く。
- 終了値は `0`（投稿、または何もしない）、`1`（権限不足や API の失敗）。

### plan の出力

```json
{
  "facts_schema": 1,
  "adapter": {"name":"cpp-clang","version":"0.1.0","language":"C++"},
  "capabilities": ["statements","paths","typed_comparisons","state_accesses"],
  "extensions": [".c",".cc",".cpp",".cxx",".h",".hh",".hpp",".hxx",".inl"],
  "labels": {"state":"メンバ変数","build_condition":"コンパイル条件","state_note":"静的解析で検出した範囲。ポインタや参照経由は漏れる場合があります"},
  "configs": [{"id":"K1","identity":"hash","fields":{"std":"c++20"}}],
  "units": [{"id":"U1","key":"src/a.cpp","config":"K1","inputs":{"src/a.cpp":"sha256","src/a.h":"sha256"},"unresolved_inputs":[]}]
}
```

`inputs` は作業ルート内のファイルだけ。

### extract の要求

```json
{"units":["U1"],"files":["src/a.cpp","src/a.h"]}
```

`files` は事実がほしいファイル。各単位の主ファイルは `files` になくても常に返す。

### extract の出力

plan の `facts_schema`、`adapter`、`capabilities`、`labels`、`configs` に加えて次を返す。

```json
{
  "units": [{"id":"U1","key":"src/a.cpp","config":"K1","status":"ok","diagnostics":[]}],
  "files": [{"path":"src/a.cpp","unit":"U1","outside_shape":"hash"}],
  "functions": [{
    "key":"opaque", "scope":"game::Player", "name":"CanJump", "display":"game::Player::CanJump(int, bool)",
    "unit":"U1", "range":{"path":"src/a.cpp","start":27,"end":40}, "signature_shape":"hash",
    "tokens":"hash", "returns":"bool",
    "inactive": [{"start":31,"end":35,"shape":"hash"}],
    "nodes": [],
    "accesses":[{"name":"Player::stamina","mode":"read","line":28}],
    "unresolved":[{"text":"Fill(&m_x)","line":30,"reason":"address_passed"}]
  }],
  "declarations": []
}
```

- `status` は `ok` か `failed`。`failed` の単位の `functions` と `files` は出さない。`diagnostics` は `{"path","line","message"}`。
- `files` には、要求されたファイルのうちその単位が実際に読み込んだものだけを返す（主ファイルを含む）。核はこれで、変更ファイルの中身を解析できたかを判定する。`plan` の `inputs` は文字上の `#include` をたどったものでよく、判定には使わない。
- `returns` は任意の文字列で、戻り値の型の表示。コンストラクタとデストラクタには出さない。
- `inactive` は任意の一覧で、`{"start":行,"end":行,"shape":ハッシュ}`。関数の範囲内で始まる、今の構成で無効な領域（`shape` はその字句列のハッシュ）と、その領域に含まれない前処理の指示行（行頭の `#` で始まるすべての指示。`#if`、`#pragma`、`#define`、`#include` など。`#` だけの空の指示と `_Pragma` は除く）を出す。指示行は1行に1件で、`start` と `end` は指示の最初の行（行の継続があっても同じ値）。無効な領域は指示行で囲まれるので、`end` は `start` より大きい。
- 同じヘッダーの関数は、使った単位ごとに重複して出してよい。集約は核が行う。
- `mode` は `read`、`write`、`readwrite`。
- `tokens` は任意の文字列で、関数の範囲の字句列のハッシュ（空白とコメントは含まない）。新旧で対応した関数のシグネチャと flow に差がなく、両方に `tokens` があって値が違うときは「変更なし」にせず、`unclassified_changed` の警告を出す。

### nodes（文の木）

経路は、構造化された文の木で表す。

```json
{"id":"N1","parent":null,"slot":"body","order":0,"kind":"condition","shape":"hash","text":"grounded && stamina >= 10",
 "line":28,"end_line":31,"branches":2,
 "comparisons":[{"operand":"stamina","op":">=","constant":"10","min":"-2147483648","max":"2147483647","certain":true}],
 "booleans":["grounded"]}
```

| 項目 | 規則 |
|---|---|
| parent, slot, order | 親と、親の中の位置。slot は `body`、`then`、`else`、`case`、`catch`、`lambda` |
| kind | `condition`（if）、`loop`、`switch`、`case`、`assign`、`call`、`declare`、`exit`、`try`、`other` |
| shape | **子を含まない**、その文自身の構造ハッシュ。if は条件式だけ。位置と書式に依存しない |
| text | 表示用。空白を1つに詰め、最大200文字。ifは条件式、ラムダ本体は `{…}` |
| branches | その節の分岐数。if・ループ・case は1、式の中の `&&` `\|\|` `?:` を各1で加える |
| comparisons, booleans | condition・loop の条件と、exit・assign・declare の式。後者の booleans は、式に整数の比較がある場合だけ付ける。なければ空配列。整数は10進文字列 |

複合文の波かっこ自体は節にしない。

## 2. report.json

```json
{
  "schema": 1,
  "title": "変更の題名",
  "comparison": {"before":"sha","after":"sha","before_label":"","after_label":"","repo_url":null},
  "adapters": [{"name":"cpp-clang","version":"0.1.0","language":"C++","facts_schema":1,"capabilities":[],"labels":{}}],
  "summary": {"changed":3,"added":1,"removed":0,"unchanged":40,"unclassified":0,"units_total":5,"units_ok":4,"units_failed":1,"unsupported_files":0,"outside_changed":1},
  "warnings": [{"kind":"unit_failed","path":"src/b.cpp","message":"解析できませんでした","detail":"最初の診断"}],
  "files": [{
    "path":"src/a.cpp","status":"modified","analyzed":true,"lines":{"added":31,"removed":8},
    "functions":["F001"],
    "unchanged_functions":[{"display":"game::Player::Tick()","short_name":"Tick","line":80}],
    "unclassified_functions":[],
    "outside_changed":false
  }],
  "functions": [{
    "id":"F001","adapter":"cpp-clang","display":"game::Player::CanJump(int, bool)","short_name":"Player::CanJump",
    "match":"same_signature","status":"static_only","reason":"execution_not_enabled",
    "before":{"path":"src/a.cpp","start":27,"end":29},"after":{"path":"src/a.cpp","start":27,"end":31},
    "configs":["C001"],
    "changes":[{
      "id":"D001","kind":"condition_changed",
      "before":{"path":"src/a.cpp","line":28,"text":"stamina >= 10"},
      "after":{"path":"src/a.cpp","line":28,"text":"stamina > 10"},
      "context":["grounded"],
      "candidates":{"stamina":["9","10","11"],"grounded":["true","false"]}
    }],
    "flow":[],
    "structure":{
      "lines":{"added":3,"removed":1},
      "branches":{"before":1,"after":2},
      "state_accesses":[{"name":"Player::velocity","before":[],"after":["write"]}],
      "unresolved_accesses":[]
    },
    "observations":[]
  }],
  "declarations":[], "config_changes":[]
}
```

- `before_display`・`after_display`: 新旧それぞれの表示名。ない側は null。
- `before_returns`・`after_returns`: 新旧それぞれの戻り値の型の表示。ない側と、アダプタが `returns` を出さない関数は null。
- `inactive_changes`: `{"side":"before"|"after","start":行,"end":行}` の一覧。`inactive` の `shape` の列を新旧で順に組にし、相手にないものと、順序や前後の文との位置関係が変わったものを載せる。相手がある項目でも、対応した文との前後関係（項目の開始行が、文の開始行・終了行の前か後か）が変わったものは新旧の両方を載せる。比較は新旧に共通する解析単位ごとに行って和をとる（共通の単位がなければ代表の関数どうし）。新旧の `tokens` が同じ関数は空にする。項目や節が多すぎて比べられない場合は全項目を載せる。同じ側で隣り合う・重なる範囲はまとめる。追加・削除の関数は、ある側の無効な領域をすべて載せる（指示行は除く）。差がなければ空。`changes` の件数には数えない。
- `files.status`: added、modified、deleted、renamed。
- `configs`（最上位）: `{id, adapter, before, after}`。`functions.configs` の参照先。
- `unresolved_accesses` の要素は、どちらの版にあるかを `side`（`before`・`after` の配列）で持つ。
- `match`: same_signature、signature_changed、added、removed、ambiguous。added と removed では、ない側の `before`・`after`・`branches` の値を null にする。
- `warnings.kind`: unit_failed、before_failed、unsupported_language、config_changed、outside_changed、unresolved_file、outside_unknown、input_unchecked、unit_one_sided、unclassified_changed、not_analyzed。
  - `outside_changed`: 関数外、または今の構成で無効な部分（C++の無効な `#if` 側など）の変更。追加・削除されたファイルは、ある側の `outside_shape` があれば出す。
  - `outside_unknown`: 新旧にパスがあるのに `outside_shape` が片方にしかなく、関数外を比較できない。解析の失敗を示したファイルには重ねない。
  - `input_unchecked`: 選んだ単位の `inputs` に、新旧で内容が違うか片方の版にしかないパスがあり、`files` にも他の警告にも現れない（Git の差分に出ない作業ツリーの変更、対象外の拡張子、生成ヘッダーなど）。内容が同じ改名は除く。件数が多くても種類ごとに1件にまとめる。`path` は1件のときだけ。
  - `unresolved_file`: 変更ファイルを使う解析単位が見つからない。また、解析できた単位の `inputs` には新旧どちらかのパスがあるのに、どちらの版の `files` にも現れない（無効な `#ifdef` の中でだけ include されるヘッダーなど）。変更前か変更後の全体が解析できない場合と、そのファイルを入力に持つ単位がすべて失敗した場合は、この警告を重ねない。`files[].analyzed` は、存在する版のすべてで `files` に現れる場合だけ true。
  - `unit_one_sided`: ファイルは両版にあるのに、片方の版の plan にしか解析単位がない。その単位だけから来た関数は追加・削除に数えない。版ごとに1件にまとめる。
  - `unclassified_changed`: 関数内に分類できない変更がある（`tokens` の項）。`path` は変更後、`detail` は関数の `display`。同じ関数は1件。その関数は `summary.unchanged` と `unchanged_functions` に含めず、`summary.unclassified` と `files[].unclassified_functions` に入れる。別の構成で変更した関数に数えたものも、この件数に含むことがある。`inactive_changes` が空でない場合は、`message` をプリプロセッサの行か無効な部分の変更の文にする。
- 改名された解析単位（Git の改名で `key` が変わったもの）は、新旧で同じ単位として失敗の判定と件数に使う。
- 同じ `key` の関数が複数の構成にある場合は、同じ解析単位の中で、構成の `identity` が一致するもの、内容が完全に一致するもの、順番、の優先で組にする。
- `changes.kind`: `<節のkind>_<added|removed|changed>`。`context` は変更点を囲む条件の文を外側から並べる。slot が `lambda` の子には、親の条件を `context` に足さない。追加・削除は最上位の節だけを1件とし、`"descendants"` に子孫の追加・削除された文の数を付ける（`moved` の文は数えない）。囲まれた、または囲みが外れた既存の文の数は `"moved"` に付ける。
- `files` はGitで変更されたファイルのうち対応する拡張子のもの。変更関数の並びは、条件・経路の変更、その他、行番号の順。

### flow（新旧を重ねた木）

```json
[{"op":"fold","slot":"body","count":6},
 {"op":"changed","kind":"condition","slot":"body","before":{"line":28,"text":"a"},"after":{"line":28,"text":"b"},
  "children":[{"op":"added","kind":"call","slot":"then","before":null,"after":{"line":29,"text":"Jump()"},"children":[]}]}]
```

- `op`: same、added、removed、changed、fold。same は、子に変更を含む節か、単独の未変更の節。
- `paths` を申告しないアダプタでは `flow` を空にし、`changes` だけを出す。
- 同じ slot で連続し、内側にも変更のない same は、2件以上なら fold にまとめる。count は子孫も含む文の数。必ず終了する節（exit、すべての経路が exit で終わる条件と try）は、終了が見えなくなるので fold に含めない。
- 条件・ループ・try で囲んだ（外した）だけの文は、追加（削除）された節の子を `op:"same"` にして `"moved":true` を付け、`before` に旧位置、`after` に新位置を入れる。元の位置の削除（外側の追加）は出さない。`moved` の節は fold にまとめない。
- 移動とみなすのは、対応の取れた節をまたがず、移動どうしと旧側・新側の相対順序が保たれるものだけ。まるごと移動した囲みは、その子を使った対応を同時に持たない。条件に合わない文は削除と追加で示す。
- 並びは旧側と新側の順の両方に合わせる（移動した文を持つ削除された囲みは、移動先の位置に置く）。移動した文の間に追加がある場合は、片方の順を表せない。
