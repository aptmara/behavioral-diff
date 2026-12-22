# 受け渡し形式（実装の基準）

技術設計書 §1・§4 を実装用に確定したもの。文字コードはUTF-8。パスは作業ルートからの相対で `/` 区切り。JSONの知らない項目は無視する。

## 1. 言語アダプタの呼び出し

別プロセス。終了値0で成功、それ以外は全対象が解析不能。標準エラーは診断用。

```
python -m behavioral_diff.adapters.cpp_clang plan    --root DIR --settings FILE --out FILE
python -m behavioral_diff.adapters.cpp_clang extract --root DIR --settings FILE --request FILE --out FILE [--jobs N]
python -m behavioral_diff.adapters.cpp_clang context --root DIR --settings FILE --request FILE --out FILE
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

- `comment/action.yml` から、`workflow_run` か、`pull_request` の実行の中の別のジョブ（`.github/workflows/pr.yml`）で呼ぶ。標準ライブラリだけを使い、言語アダプタを読み込まない。
- 入力は環境変数 `GITHUB_EVENT_PATH`、`GITHUB_TOKEN`、`GITHUB_API_URL`、`GITHUB_REPOSITORY`、`GITHUB_SERVER_URL`、`BEHAVIORAL_DIFF_ARTIFACT`（成果物名）。`pull_request` では `GITHUB_RUN_ID` と `BEHAVIORAL_DIFF_RESULT`（解析のジョブの結果）も使う。
- PR 番号は、`workflow_run` では API で、`pull_request` ではイベントから求める。`pull_request` でフォークからの PR のときは、書き込めないので何もしない。成果物の `report.json` は `comparison.after` が `head_sha` と一致し、型と大きさ（zip 50MB、展開後 100MB）が規定内の場合だけ使う。題名と `repo_url` は使わない。
- 同じブランチの PR が複数あるとき、取り消し・時間切れのときは、結果を出さず短い通知にする。`skipped`、`action_required`、`neutral`、`stale` は何もしない。
- 関数が2,000件、flow の節が200,000件を超える場合は、件数とリンクだけにする。
- コメントは、先頭が `<!-- behavioral-diff -->` で `github-actions[bot]` が書いた最後のものを更新する。本文は60,000文字以内。
- 未確認の範囲の一覧は、同じ `message` の警告を1行にまとめ、件数と対象（`path（detail）`、1行20件まで）を出す。長さが足りなければ対象を減らし、入らない内容は「ほかN種類 M件」にする。件数は省かない。
- `context` があるときは、「変更の流れ」の図（下の「流れの図」）を「変更マップ」の位置に置き、関数ごとの折りたたみのフローチャートと変更マップは出さない（詳しいレポートには残る）。宣言が変わった関数の表、図に出ないプリプロセッサの変更の一覧、「動作差分」の表は残す。`context` がない、壊れている、描く変更がないときは、次の項の表示にする。
- 図は Mermaid で書く。変更マップ（ファイルごと、2関数以上のとき）と、変更した関数のフローチャート（最大30関数、合計 45,000 文字まで）を載せる。変更のない処理は1つにまとめ、変更は省かない。ラベルの記号は、英数字に挟まれた `_` などを除いて文字コードにする。
  - 箱が30個を超えるか、見積もった幅が広い図は、入れ子の並び（条件の枝、繰り返し、try、分岐先、ラムダの中など）を別の図に切り出し、元の図には「変更あり（変更した文 N件）図2に続く」の箱を置く（移動しただけの既存の文は「囲みが変わった既存の処理 M件」として別に数え、0件のほうは書かない）。入れ子でない長い並びは途中で区切り、「図1の続き」にする。下へ抜ける線と break の線は、切り出した先を描いた結果（通る版）に合わせる。どの版も下へ抜けない箱には、抜け方が1種類なら「■ この中で終了」（関数の終了）「■ 次の繰り返しへ」「■ 例外を投げる」（同じ関数で捕まる例外）「■ 指定の場所へ移る」、混ざるなら「■ この後の処理へは進まない」と書く（そこへ来る版がなければ何も書かない）。片方の版だけが break で抜けるときは点線で「変更前（変更後）は途中で抜ける」、必ず break するときは「繰り返し・分岐を抜ける」、それ以外は「途中で抜ける場合」と書く。関数1つの図は最大16枚。16枚に収まらなければ幅の目安を緩める（コメントでは縮んで表示される）。それでも収まらない関数と、深すぎる関数は描かず、名前を出して詳しいレポートに任せる。
  - 最初に開いて見せるのはレポートの順で最大2関数（図の合計が 3,000 文字以下のもの）。残りは関数ごとの折りたたみにする。件数や長さが足りなければ短いものから選び、表示はレポートの順にする。2枚目以降の図の前には、どの図のどの文の中かを書く。
- 終了値は `0`（投稿、または何もしない）、`1`（権限不足や API の失敗）。

### context の要求と出力

`capabilities` に `context` があるアダプタだけに、比較のあと版ごとに1回呼ぶ。C++ の読み取りはアダプタだけが行う。libclang と compile_commands は使わない。対象は `--root` 内の対応拡張子のファイル（git 管理下。git が使えなければ走査し、`.behavioral-diff` は除く）。同梱の外部ライブラリとみなすフォルダ（`thirdparty`、`third_party`、`3rdparty`、`external`、`extern`、`vendor`、`deps`、`_deps`）は除く。ただし要求した関数のあるファイルは読む。制限時間は1回300秒（`--timeout` がそれより短ければそちら）。

```json
{"functions":[{"id":"F001","scope":"Player","name":"CanJump","path":"src/a.cpp","start":27,"end":31,
    "inactive":[[40,44]],
    "changes":[{"id":"U1","lines":[28],"statements":[{"line":28,"kind":"condition","text":"a > 0"}],
                "replaced":true,"removed":[{"kind":"call","text":"Old()"}]}]}],
 "names":["MakeEvent"],"types":["CollisionEvent"]}
```

- `changes` の1件は、並んだ追加・削除・変更の節のひとかたまり（単位）。`lines` と `statements` はその版の節。`replaced` は新旧の両方に節がある単位。`removed`（削除だけの単位の文の種類と表示。文字列だけも受け付け、呼び出しとみなす）と、関数の `inactive`（その関数を含む**すべての**解析単位で無効な行の範囲）は、変更後の版にだけ付ける。
- `names` は、要求した関数の中にあるか（コメントと文字列を除く）と、定義が1つかを調べる名前。

```json
{"functions":{"F001":{"doc":"…","callers":[{"name":"Game::Tick","path":"src/g.cpp","line":12,"test":false,"chain":[]}],
   "callers_unresolved":0,"undocumented":false,
   "changes":{"U1":{"chain":[{"kind":"loop","text":"bodies の1つごと","doc":null,"count":"bodies"}],
     "docs":["…"],"undocumented":["Foo"],"next":"// …","guard":null,"types":["CollisionEvent"]}}}},
 "outer":{"Game::Tick":{"doc":null,"callers":[]}},
 "types":{"CollisionEvent":{"doc":"衝突イベント","members":["entityA"]}},
 "present":["MakeEvent"],
 "single":["MakeEvent"]}
```

- `callers` は、呼び出し先がこの関数と言える呼び出しだけを返す（受け手の型が宣言から分かる、クラス内からの呼び出し、`クラス::` つきなど）。言えない呼び出しは捨てずに `callers_unresolved` に数える。`null` は「特定できない」で、同じ（所属, 名前）の定義が複数のファイルか名前空間にあるか、同じ名前の別の関数があって1つも決められないとき。空の配列は「見つからない」。`name` はファイルの直下からの呼び出しで `null`。`test` はテストのファイルからの呼び出しで、本番のコードより後に並べ、数には含める。
- `undocumented` は、定義が1つに決まり、説明コメントがないと言えるときだけ `true`。決められない・調べていないものは `false`（`changes[].undocumented` も同じ基準）。
- `single` は、`names` のうちリポジトリの定義が1つだけの名前（標準ライブラリにもある名前は含めない）。「新しい関数」と示すのはこれに限る。
- `outer` は、呼び出し元を最大5段たどるのに要る関数。名前は `クラス::関数`（名前空間は含めない）。
- `step.kind` は `loop` か `if`（`else` は「X でない」の `if`）。`text` は表示する文。
- `next` は、最後の変更の次にあるコメントか文の表示（関数の終わりは「関数の終わり」）。
- `guard` は、`removed` の文の全部が、同じ条件の無効な `#if` の中に残るときの条件（`ifdef X` は `X`、`ifndef X` は `X なし`、`#if 0` は付けない。`#elif B` は `A なし かつ B` で、前の条件を言葉にできなければ付けない）。文は始まり（直前が `;` `{` `}` か区切り）から `;` まで、条件は `if (` から対応する `)` までの全体が一致し、同じ文は個数分ないと付けない。`…` で切れた文を含む単位には付けない。
- `types[].members` は、型の定義が1つに決まらないか、読めない宣言が1つでもあるとき（型の中に括弧がある項目、`#if` などの指示行、関数ポインタなど）`null`。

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
  "files": [{"path":"src/a.cpp","unit":"U1","outside_shape":"hash","outside":"O1"}],
  "outsides": {"O1":[{"kind":"member","name":"speed","scope":"game::Player","text":"float speed = 1.0f","shape":"hash",
                      "line":12,"end_line":12,"parent":null,"access":"private","doc":"移動速度"}]},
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

### outsides（関数の外の項目）

任意。出さないアダプタは `outsides` と `files[].outside` を省く。関数定義の範囲の外にある字句（コメントと空白以外）を、ちょうど1つの項目に割り当てる。

- 項目は `{"kind","name","scope","text","shape","line","end_line","parent","access","doc","function"}`。`access`、`doc`、`function` は任意。
- `parent` は同じ一覧の中の親の番号か null（親は子より前）。並びは開始位置の順。
- `text` は表示用（コメントなし、空白1つ、最大8000文字（`doc` は300文字、`name` は500文字まで））。入れ物（`namespace`、`type`）は `{` の手前まで（マクロで開閉する名前空間は、最初の子の手前まで）、子の範囲は `{…}`。末尾の `;` `,` は含めない。
- `shape` は、その項目が自分で持つ字句だけのハッシュ（子の字句は含めない）。`access` は含めない。列挙子の後の `,` は項目に入れるが `shape` には入れない。
- `access` はクラスのメンバーだけの `public`、`protected`、`private`。
- `doc` はソースのコメントから取れたときだけ（直前の行のコメント、または同じ行の末尾のコメント。`//` の1つのコメントの下に、同じ種類の説明のない宣言が空行なしで続くときは、全体の見出しかもしれないので使わない。`@file`、文字のない区切り線、前の宣言の末尾コメントとその続きの行、`;` `{` `}` で終わる行、NOLINT・clang-format・clang-tidy の指示は使わない。複数の宣言の見出しらしいコメントは、末尾コメントがあればそちらを使う）。
- `function` は `declaration` だけ。`functions[].key` と同じ作り方（`requires` は付けない）。
- `kind`: `import`、`macro`（`#define` `#undef`）、`directive`（ほかの指示行）、`inactive`（今の構成で無効な領域。中の指示行も含む）、`namespace`（`extern "C"` も。`namespace a::b` は1件）、`type`（定義）、`forward`（型の前方宣言）、`member`、`constant`（列挙子）、`variable`、`alias`、`using`（using 宣言、using namespace、名前空間の別名）、`declaration`（本体のない関数の宣言。`= default` `= delete` `= 0`、friend も）、`access`、`check`（static_assert）、`macro_use`（宣言の位置のマクロの呼び出し）、`other`。核は知らない `kind` を `other` として扱う。
- C++ アダプタは同じ内容の一覧を `O1` などの1つにまとめる。項目を作れなかったファイルは `outside` を付けず、標準エラーに1行出す。
- C++ アダプタは `plan` の `labels` に `outside_<kind>` を入れて、表示の名前を差し替える（`include`、`static_assert`）。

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

### 関数の外の変更の一覧（PR コメント・`summary.md`・`index.html`）

- `outside_changes` を、ファイルと所属（`scope`）ごとに、変更前を `-`、変更後を `+` の行で並べる。PR コメントと `summary.md` は diff のコードブロック、`index.html` は行番号の付いた一覧。順番の変化は名前だけを並べる。
- PR コメントと `summary.md` では、`import`・`namespace`・`using`・`forward`・`access` の追加・削除・移動・並び順の変化と、追加（削除）したファイルにある追加（削除）の `directive` は、行にせず種類ごとの件数にする（8件までは名前も書く）。`function_id` が `functions` の追加・削除した関数を指す宣言も件数だけにする。`index.html` には全部を並べる。
- 1つの所属で40件を超えた分と、長さ（PR コメントは12,000文字まで）に入らない分は、種類ごとの件数を書く（所属の単位で落とさず、入る件数まで減らす）。`outside_omitted`、`kind` が `other` の件数、表示した範囲では同じに見える変更も、その旨を書く。
- 追加・削除したファイルでは、`op` がすべて同じなら「関数の外の中身はすべて追加（削除）」、違うものや、ほかのファイルへ移動したものがあればその件数を書く。`outside_omitted` があれば「すべて」とは書かない。

### 流れの図（PR コメント）

- 1つの変更を、呼び出し元 → 関数（ソースの説明つき）→ くり返し・条件 → 赤（変更前）と緑（変更後）の順の1枚にする。色は赤・緑・白だけで、凡例は1行。
- このPRで初めて現れた（なくなった）名前を共有する変更は、関数をまたいで1枚にする。1つの関数だけで終わる変更も同じ形で描く。複数の関数の変更が先、次に単独を大きい順。図は最大6枚、合計45,000文字、1枚6か所。
- 描かなかった変更は、種類・関数・か所の数を必ず書く（「書き方は同じ」の種類は4つまで並べ、残りは「ほか N種類（Mか所）」）。説明コメントがないと言える名前は「ソースに説明コメントがない: …」とし、説明を作文しない。
- 同じ文が消えて増え、間に変わらない文があるか前後が入れ替わったものは、順序の変更（`order`）として図に出す。
- 「X のビルドでだけ動くようになった処理」の題は、まとまりの全部が同じ条件のときだけ。混ざるときは、囲まれた数とほかの数を分けて書く。
- 変わっていない条件が折り返して2行を超えるときは、赤・緑の箱に入れず白い箱にする。
- 描く側は flow から単位を作り直し、`context.units` と合わなければ図を出さない。
- `context` は信頼できない入力なので、型・長さ・件数を検査し、ラベルはすべてエスケープする。

## 2. report.json

```json
{
  "schema": 1,
  "title": "変更の題名",
  "comparison": {"before":"sha","after":"sha","before_label":"","after_label":"","repo_url":null},
  "adapters": [{"name":"cpp-clang","version":"0.1.0","language":"C++","facts_schema":1,"capabilities":[],"labels":{}}],
  "summary": {"changed":3,"added":1,"removed":0,"unchanged":40,"unclassified":0,"units_total":5,"units_ok":4,"units_failed":1,"unsupported_files":0,"outside_changed":1,"outside_items":1},
  "warnings": [{"kind":"unit_failed","path":"src/b.cpp","message":"解析できませんでした","detail":"最初の診断"}],
  "files": [{
    "path":"src/a.cpp","status":"modified","analyzed":true,"lines":{"added":31,"removed":8},
    "functions":["F001"],
    "unchanged_functions":[{"display":"game::Player::Tick()","short_name":"Tick","line":80}],
    "unclassified_functions":[],
    "outside_changed":false, "outside_omitted":0,
    "outside_changes":[{"op":"changed","kind":"member","label":"メンバ変数","scope":"game::Player","name":"speed",
      "scope_doc":"操作するプレイヤー","doc":"移動速度","function_id":null,"children":[],"text_same":false,
      "before":{"path":"src/a.h","line":12,"end_line":12,"text":"float speed = 1.0f","access":"private","label":"メンバ変数","scope":"game::Player"},
      "after":{"path":"src/a.h","line":12,"end_line":12,"text":"float speed = 2.0f","access":"private","label":"メンバ変数","scope":"game::Player"}}]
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
  "declarations":[], "config_changes":[],
  "context": null
}
```

- `context`: 流れの図の材料。`null` か、`{"units":[…],"before":{…},"after":{…}}`。`before`・`after` は `context` の出力（対象がない版は `{}`）。`units` の1件は `{"id":"U1","function":"F001","kind":"edit|added|removed|same|guard|order","before":[経路…],"after":[経路…]}` で、経路は `flow` の子の添字の列（`[2,0]` は3番目の節の1番目の子）。追加・削除の関数と、`flow` が空の関数は単位を持たない。アダプタが `context` を申告しないとき、呼び出しが失敗・時間切れのとき、出力が違反のときは `null` にし、`context_failed` の警告を1件出す（比較は続け、終了値は変えない。単位がなければ呼ばず、警告も出さない）。
- `changes[].guard` と `flow` の節の `guard`: 削除された文が、今の構成で無効な `#if` の中に残っている条件。あるものだけに付ける。表示では「削除」ではなく「X のビルドだけに」と示す。件数は変えない。
- `before_display`・`after_display`: 新旧それぞれの表示名。ない側は null。
- `before_returns`・`after_returns`: 新旧それぞれの戻り値の型の表示。ない側と、アダプタが `returns` を出さない関数は null。
- `inactive_changes`: `{"side":"before"|"after","start":行,"end":行}` の一覧。`inactive` の `shape` の列を新旧で順に組にし、相手にないものと、順序や前後の文との位置関係が変わったものを載せる。相手がある項目でも、対応した文との前後関係（項目の開始行が、文の開始行・終了行の前か後か）が変わったものは新旧の両方を載せる。比較は新旧に共通する解析単位ごとに行って和をとる（共通の単位がなければ代表の関数どうし）。新旧の `tokens` が同じ関数は空にする。項目や節が多すぎて比べられない場合は全項目を載せる。同じ側で隣り合う・重なる範囲はまとめる。追加・削除の関数は、ある側の無効な領域をすべて載せる（指示行は除く）。差がなければ空。`changes` の件数には数えない。
- `files.status`: added、modified、deleted、renamed。
- `configs`（最上位）: `{id, adapter, before, after}`。`functions.configs` の参照先。
- `unresolved_accesses` の要素は、どちらの版にあるかを `side`（`before`・`after` の配列）で持つ。
- `match`: same_signature、signature_changed、added、removed、ambiguous。added と removed では、ない側の `before`・`after`・`branches` の値を null にする。
- `warnings.kind`: unit_failed、before_failed、unsupported_language、config_changed、outside_changed、unresolved_file、outside_unknown、input_unchecked、unit_one_sided、file_one_sided、unclassified_changed、not_analyzed、context_failed。
  - `context_failed`: 流れの図の材料を作れなかった。比較の結果は欠けていないので、「未確認の範囲」と欠落の判定には数えない。PR コメントには「変更の流れの図は作れませんでした（理由）」の1行を出す。
  - `outside_changed`: 関数外、または今の構成で無効な部分（C++の無効な `#if` 側など）の変更で、内訳を示せないもの。追加・削除されたファイルは、ある側の `outside_shape` があれば出す。比べた組のどれかに項目のない版があるファイルは出す。項目のあるファイルは出さない（内訳は `outside_changes`）。ただし `outside_shape` が違うのに項目の差がないときは、違いは関数の中の無効な部分にある。そのファイルに `inactive_changes` のある関数、分類できない関数、追加・削除の関数があれば何も出さず `outside_changed` は false、なければ出す。
  - `outside_unknown`: 新旧にパスがあるのに `outside_shape` が片方にしかなく、関数外を比較できない。解析の失敗を示したファイルには重ねない。
  - `outside_unknown` は、同じ `key` の単位が複数の構成にあり、対応を `identity` と `fields` で決められず、そのファイルの `outside_shape` が構成で違う場合にも出す（message が違う）。
  - `file_one_sided`: ファイルは両版にある（改名を含む）のに、相手の版ではどの単位も読み込んでいないファイルの関数。追加・削除に数えず、ファイルごとに1件（`detail` は件数と最大20の名前）。相手の版の解析の失敗で読めなかった場合は出さず、数えもしない。
  - `input_unchecked`: 選んだ単位の `inputs` に、新旧で内容が違うか片方の版にしかないパスがあり、`files` にも他の警告にも現れない（Git の差分に出ない作業ツリーの変更、対象外の拡張子、生成ヘッダーなど）。内容が同じ改名は除く。件数が多くても種類ごとに1件にまとめる。`path` は1件のときだけ。
  - `unresolved_file`: 変更ファイルを使う解析単位が見つからない。また、解析できた単位の `inputs` には新旧どちらかのパスがあるのに、どちらの版の `files` にも現れない（無効な `#ifdef` の中でだけ include されるヘッダーなど）。変更前か変更後の全体が解析できない場合と、そのファイルを入力に持つ単位がすべて失敗した場合は、この警告を重ねない。`files[].analyzed` は、存在する版のすべてで `files` に現れる場合だけ true。
  - `unit_one_sided`: ファイルは両版にあるのに、片方の版の plan にしか解析単位がない。その単位だけから来た関数は追加・削除に数えない。版ごとに1件にまとめる。
  - `unclassified_changed`: 関数内に分類できない変更がある（`tokens` の項）。`path` は変更後、`detail` は関数の `display`。同じ関数は1件。その関数は `summary.unchanged` と `unchanged_functions` に含めず、`summary.unclassified` と `files[].unclassified_functions` に入れる。別の構成で変更した関数に数えたものも、この件数に含むことがある。`inactive_changes` が空でない場合は、`message` をプリプロセッサの行か無効な部分の変更の文にする。
- 改名された解析単位（Git の改名で `key` が変わったもの）は、新旧で同じ単位として失敗の判定と件数に使う。
- `files[].outside_changes`: 関数の外の項目の差。`op` は added、removed、changed、moved、reordered。同じ親の下の順序の変化（別の親の下へ移ったものも）を reordered にする。追加・削除された `type` の子は1件にまとめ、`children`（`{kind,label,count}`）に数える。`namespace` はまとめない。`before`・`after` は added なら `after` だけ、removed なら `before` だけ、ほかは両方。各側の `scope` はその版の所属。`text` は最大300文字で、長いときは新旧の違う所が見えるように前を `…` で切る（切る前の text が同じなら先頭から）。`text_same` は、changed で新旧の `text`、`access`、`label` が同じとき true（違いは表示した範囲の外）。`scope_doc` は囲んでいる型の説明。`function_id` は、`declaration` の added・removed で同じ関数が `functions` で added・removed のときの id。並びは変更後（なければ変更前）の行の順で、1ファイル500件を超えた分は `outside_omitted`。`summary.outside_items` は省いた分を含む全件数。`outside_shape` が違うファイルだけに出す。 moved は、別のファイルの削除と追加で `kind`・`scope`・`name`（`declaration` は `function` も）が同じ組が1つずつのとき。`type` だけは、直接の子の (`kind`,`name`) が1つ以上あり共通が両側とも半分以上なら、`scope` が違ってもよい（同じファイルの中でも）。移動した項目の中の違いは別の件として出す。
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
