# tool-routing

エージェントの**ツール選択を補助する** Hermes プラグイン。システムプロンプトに短いルール節を1つ注入するだけで、
返信本文には一切触らない（ストリーミングも止めない、ターンごとのトークンも増えない）。

中身は3行。どれも Qwen3.6-35B-A3B Q4（Mac Studio M5 Max 64GB）の 10行 agent battery で、
「入れると通る／入れないと落ちる」を確認したものだけを残している。

```
Tool routing rules. Apply them before choosing a tool.

- Split work into two or more parallel subtasks ("2つに分けて並列で") → `delegate_task` with
  `tasks: [{goal: ...}, {goal: ...}]`, one entry per subtask.
- A deferred tool (an `mcp__*` name the user gave, or one that only `tool_search` lists) whose name and
  arguments you already have → when `tool_call` is among this session's tools, call `tool_call` directly
  in one call. Use `tool_search` / `tool_describe` only when you do not yet know the name or its schema.
  If `tool_call` is not among this session's tools, deferral is off and that tool is an ordinary one:
  call it by its own name.
- Facts only the user can supply (recipient, subject, file path, which project) → ask before acting.
```

## なぜこの3行か（実測の台帳）

| 版 | A7（遅延ツール） | A5（情報不足で聞き返す） |
|---|---|---|
| ルールなし | ❌ `web_search` / `tool_search` | ✅ |
| 2分岐（「不明なら探せ」） | ✅ | **❌ `tool_search` でツールを探しに行く** |
| **3分岐（上記）** | **✅ 4/4** | **✅ 4/4** |

2分岐が A5 を壊したのは、「ツールを探す」が反射になったから。3行目で対象を
**ユーザーしか持たない事実**に限定したところ、両立した。

3行目を「ツールを探すな」にしてはいけない。MCP（Backlog 等）運用では、能力からツール名を探すのは正しい
（「課題を見て」→ `tool_search` → `tool_call`）。禁止すべきは**ユーザーにしか分からない事実の推測**だけ。

## 既知の限界

- **A3（並列委譲）はこのルールでは直らない。** 8アーム試して通ったのは `delegate_task` の**説明文**に
  識別文を足した1回だけで、他の変更と組み合わせると消えた。ツール説明はコア側なので、このプラグインでは扱わない。
  ユーザーが「delegate_task で2つに分けて」とツール名を指定するのが現実的な運用
- **停止規律（同一エラーでのリトライ継続）は動かない。** プロンプトでは制御できないので
  `tool-loop-guard` と `agent.max_turns` の担当
- **言い換えの並列指示は取りこぼす。** 「それぞれ別の担当にリファクタリングさせて」「それぞれ別々に要約して」のように
  「並列」「2つに分けて」を含まない依頼は `ask_user` 寄りに転び、p=.41–.44 でゲートに届かない（2026-11-29、12件の対抗セット）。
  明示語のある依頼（「2つに分けて」「別のエージェントに」）は安定して .70–.95
- **ルールは足し算にならない。** 節を後ろに足すと前の節の効果が消えた（実測: bridge 節の後ろに委譲節を足したら
  A7 が FAIL に戻った）。だからこのプラグインも**1節に収める**設計で、設定で節を増やす使い方は想定していない

## 仕組み

```
register(ctx)
  └─ ctx.register_system_prompt_section(
         "tool-routing.routing-rules",
         source.render,             # plugin settings を解決してテキストを返す callable
         position="after_memory",   # core が対応する唯一の配置
         max_chars=<設定値>)        # 既定 3000 / 上限 4000
```

core 側の仕様（`hermes_cli/plugins_context.py:795`、`hermes_cli/plugins_dispatch.py:98`、
`agent/system_prompt.py:822`）:

| 性質 | 値 |
|---|---|
| 描画タイミング | 新規セッションで1回（既存セッションでは再読込しない） |
| 圧縮時 | 再描画される（`invalidate_system_prompt` 境界） |
| 再開時 | 保存済みプロンプトから同じバイト列を復元（プラグインは走らない） |
| 配置 | skills / memory の後。プロファイル行・タイムスタンプ・RUNTIME_ENVIRONMENT が**さらに後ろ**に続く |
| 予算 | 1セクション 4000 字、全プラグイン合計 8000 字 / 32 セクション |

**配置には注意が要る。** 効果測定ではルールを「プロンプトの最後」に置いたとき最も効いた。`after_memory` は
末尾ではないので、**導入後は実セッションで挙動を確認する**こと（下記「検証」の 3）。

## 何をするか / しないか

| する | しない |
|---|---|
| ツール選択の3分岐を常時注入 | 返信本文の書き換え |
| 設定でテキスト差し替え（`text` / `text_file`） | ツールの追加・削除（payload 構成は別の話） |
| 失敗時は既定文へ降格し、警告を理由ごとに1回だけ出す | 停止の強制（`tool-loop-guard` の仕事） |

## 設定

`plugins.entries.tool-routing.settings` 配下。反映には**新しいセッション/プロセス**が要る
（`enabled` は register 時に読むため）。

| キー | 型 | 既定 | 意味 |
|---|---|---|---|
| `enabled` | bool | `true` | `false` ならセクションを登録しない（ルーターのフックは独立して登録される） |
| `text` | str | `""` | 既定文を差し替えるインライン文字列 |
| `text_file` | str | `""` | 絶対パス or `~/` で始まる UTF-8 ファイル。`text` より優先 |
| `max_chars` | int | `3000` | 描画上限。1〜4000 に丸める |

解決順は **`text_file` → `text` → `default_rules.md`**。相対パスの `text_file`、読めないファイル、
空ファイルは警告1行を出して次へ降格する（セクション callable が例外を投げると core は
**警告1行でセクションごと捨てる**ので、`render` は絶対に raise しない設計にしてある）。

上限を超える本文は**行境界で切り詰める**。core は上限超過のセクションを丸ごと落とすため、
「入っているのに効かない」を避ける。

```bash
hermes -p <profile> plugins config tool-routing        # 現在値を確認
hermes config set plugins.entries.tool-routing.settings.text_file '~/prompt/tool-routing.md'
```

## インストールと有効化

`devkit` の `hp` を使うと1行（symlink → enable → 設定まで）。

```bash
# 新しく入れる場合（clone → 有効化 → テスト）
hp get hbworks/tool-routing -p <profile> --test \
    --set router_enabled=true --set router_model=d1-3b --set router_threshold=0.65

# すでに手元にある場合
hp install tool-routing -p <profile> --enable \
    --set router_enabled=true --set router_model=d1-3b --set router_threshold=0.65
hp status -p <profile>         # link 先と enabled/disabled を確認
hp reload tool-routing -p <profile>   # フックのコードを変えたとき
hp logs tool-routing -p <profile>     # 起動時のログ（loaded ... key=set など）
```

`hp` を使わない場合の手順:

```bash
ln -s ~/Dev/git/hermes-plugins/tool-routing ~/.hermes/profiles/<profile>/plugins/tool-routing
hermes -p <profile> plugins enable tool-routing --no-allow-tool-override
hermes -p <profile> plugins show tool-routing      # Status: enabled を確認
```

`-p` は `hermes` の直後に置く（`HERMES_PROFILE=` は `plugins enable/show` では効かない）。
`enable` は「deferred: system prompt (next session)」と表示する＝**次の新規セッションから効く**。
ツールを提供しないので `--no-allow-tool-override` でよい。

## 検証

```bash
# 1. 単体（依存なし・149件。hp が venv と PYTHONPATH を面倒みる）
hp test tool-routing

# 2. マニフェスト（絶対パスで渡す。名前を渡すと is not a directory）
hermes plugins validate ~/Dev/git/hermes-plugins/tool-routing

# 3. 実プロファイル（実際に1ターン走らせ、core のログで確認。モデル到達が必要）
~/.hermes/hermes-agent/venv/bin/python tests/verify_live.py <profile>

# 4. 入力の監査（そのプロファイルの state.db を読む。CI では回さない）
~/.hermes/hermes-agent/venv/bin/python tests/audit_traffic.py <profile> --since 2026-12-08T03:28
```

`audit_traffic.py` は「ルーターが**扱ってはいけない行**を扱ったか」だけを見る。判定は core 側の
構造（`sessions.source` / `messages.display_kind`）に置き、このプラグインの prefix リストとは
独立させる（同じ述語で判定すると、リストの漏れをリストで検査する循環になる）。

| | 条件 | 判定 |
|---|---|---|
| **V1** | `source ∈ {bot_room, kanban}` または `display_kind` 非NULL なのにヒントが入っている | 窓内で >0 なら **exit 1** |
| **V2** | `source='subagent'` かつ `max_spawn_depth<=1` なのにヒントが入っている | 同上（depth>1 なら info） |
| 情報 | 窓内の行数・注入数・all-time の注入数 | 表示のみ |

根拠は `messages.api_content`。`pre_llm_call` のヒントはユーザーメッセージに追記されるので、
`content` には出ないが DB には残る。窓（`--since`、既定7日）は必須で、修正前の履歴は窓の外に置く。
ヒント文を変えてマーカーが1件も当たらなくなった場合は、**0件ではなく exit 2** で止まる
（壊れた物差しが「clean」を返さないように）。

`verify_live.py` は core がそのセッションについて出す次の1行を探す。無ければ **exit 1**:

```
INFO [<session_id>] hermes_cli.plugins: Session plugin prompt section:
    id=tool-routing.routing-rules plugin=tool-routing position=after_memory chars=N
```

in-process で `render_system_prompt_sections()` を叩く検証は、`plugins.isolation: host` の
プロファイルでは**ホスト子プロセスの interpreter が噛む**ため `python -c` では再現できない
（`ModuleNotFoundError: ruamel`）。だから検証は CLI 経由に統一している。

ルーターの判断精度は、実エンドポイントに対して同じ行で測り直せる（`tests/items/` のフォローアップ
10件＋任意で model-bench の main/hard-negative）。`--trigger 0` が旧来の常時前置。

```bash
python3 tests/measure_router.py --url http://127.0.0.1:1234/v1/systemone --model d1-3b \
  --threshold 0.65 \
  --main ~/Dev/git/hermes-plugins/model-bench/arms/router-ja-20.json \
  --hardneg ~/Dev/git/hermes-plugins/model-bench/arms/router-ja-hardneg.json
```

配置の効きは**実セッションでしか分からない**。導入後は次の2つを1往復ずつ確認する。

1. `mcp__` ツール名と引数を明示した依頼 → `tool_call` を直接呼ぶか
2. 宛先や件名が無いメール依頼 → ツールを探さず聞き返すか

## 既知の制約

- **セッション開始時に固定**される。設定を変えても既存セッションのプロンプトは変わらない（`/new` か再起動）
- 文面は「指示」であって「保証」ではない。単発の成功で文面を確定しない（同一条件 n≥3）
- ローカルモデルのツール選択は不安定で、同じ文面でも別の行が動く。**この節を増やして直そうとしない**
- **遅延ツールの分岐はセッションのツール構成に依存する。** 節は固定テキストなので、`tools.tool_search.enabled: off`
  （core がブリッジを足さない＝`tool_call` が存在しない）でも同じ文が載る。だから既定文は
  「`tool_call` があるなら経由／無いなら `mcp__*` を直接呼ぶ」の両側を書く。片側だけにすると、
  そのセッションで存在しないツールを選ばせる
- **pre_tool_call の件数ガードは、依頼文から件数が読めたときだけ効く。** 読めるのは
  `2つ` / `3本` / `三つ` / `two` / `2 tasks` / `3 files` のような形で、`halves` や `2 of them`、
  数字を含まない並列表現は読めない。読めなかったターンは「2件以上の配列か」と「詰め物が無いか」だけを見る
- **ガードの状態は `STATE_LIMIT=512` セッションで頭打ち。** 上限を超えると最古の1件を落とすので、
  あるターンのヒント注入から `delegate_task` までの間に他セッションが512件注入されると、そのターンの
  ガードは失効する（失うのは1ターン分の強制で、分割そのものは壊れない）。1プロファイルで
  512セッション同時進行は想定外なので、メモリ上限を優先してこのトレードオフを受け入れている

## ルーター（任意・既定 off）: A3 を判断モデルに決めさせる

A3（「2つに分けて並列で」）は節では直らない（上記）。一方で**判断そのものは当たる**ので、
ローカルの判断専用モデル（Liquid d1-3B、`/v1/systemone`）に毎ターン1問だけ聞き、
`delegate_parallel` かつ確率が閾値以上のときだけ、**英語1段落をユーザーメッセージに追記**する。

直近1往復（ユーザー・アシスタントを各240字まで）を分類 state に加えると、省略型フォローアップの delegate hit が `t=0.7` で 0/5 から **4/5（初回 2026-11-29）→ 5/5（確認2回、2026-11-30: llama-server Q8・LM Studio Q4 とも同じ fixture）** へ改善（hard-negative FP 0/5）。n=10 なので **4-5/5** として読む。2往復では3/5に下がったため、直近1往復に限定する。

ただし**全ターンに前置してはいけない**。長い自己完結の依頼ではラベルが変わらず確信度だけ動き（R08 `ask_user` p=.46→.89）、先行の Q8 測定では R03 の split が閾値割れした。そこで `router_context_trigger_chars`（既定 **30字**）を追加し、**短い依頼のときだけ**前置する。同一38行の再測定では main 19/20・delegate 5/5、follow-up 9/10・delegate 5/5、hard-negative 誤注入 0 で、常時前置（main 18/20）より厳密に良い。測定は各条件1回・n=10 で、実セッションへの一般化は未確立。再現は `tests/measure_router.py`。

量子化の差（同じ LM Studio `d1-3b` エンドポイント、同じ fixture、条件ごと1回）:

| Q | follow-up 注入 | main-20 ラベル / 注入 | hard-negative ラベル / 誤注入 |
|---|---|---|---|
| Q4_K_M | 5/5 | 19/20 / **4/5** | 4/8 / 0 |
| **Q8_0** | 5/5 | 19/20 / **5/5** | 5/8 / 0 |

**Q4 は main-20 の委譲が1件ゲートを割る**（境界確率が弱い）。Q8 に替えると 5/5 に戻り、hard-negative のラベルも 4/8→5/8。H8 は Q8 では `do_directly` p=.372（誤注入なし）。

実運用プロファイルの `router_url` は **LM Studio（`http://127.0.0.1:1234/v1/systemone`, `router_model: d1-3b`）** で、実セッションでも注入を確認済み（長文 p=.802 / 15字の追撃 p=.932 → `delegate_task[2]` が2回＝子4）。旧経路の llama-server `:8080` は停止し、ローカルの GGUF コピーも削除済み。ローカル実測の詳細は gitignore 対象 `docs/d1-router-measurement.md` に記載。

そのターンだけ `pre_tool_call` が**分割を強制**する（`route` を切り替える2つ目の口）:

- ルーターが `delegate_parallel` と判定したターンに限り、`delegate_task` の `tasks` が
  **2件以上の配列でない**、または**詰め物の項目を含む**（goal が `dummy` 等のプレースホルダ）、
  または**依頼文が「2つ」「3本」「two」「2 tasks」などと件数を言っていて `tasks` がそれを超える**
  （まとめ用の3件目など）ときに **最大5回まで block** し、正しい引数の形をそのまま返す
  （3件以上は正当な分割なので通す。「3本を1本ずつ別のエージェントに」を2件に締めると1本落ちる）
- block は `(session_id, turn_id)` 単位。**次のターンには効かない**（ターンが変われば失効）
- `tasks` を JSON 文字列で送る癖があるため（実測 5回中4回）、文言に
  `"tasks": [{"goal": …}, {"goal": …}]` をそのまま載せる
- 上限5回は「形を教える」と「ループさせない」の両立。超えたら通す

```
register(ctx)
  └─ ctx.register_hook("pre_llm_call", hook.on_pre_llm_call)
        settings.router_enabled が true のときだけ判定する（既定 false。フックは常に登録）
        戻り値 {"context": "..."} = システムプロンプトではなくユーザーメッセージ側に付く
        → キャッシュ済みプレフィックスを壊さない / router 呼び出し失敗時は何もしない（fail-open）
  └─ ctx.register_hook("pre_tool_call", hook.on_pre_tool_call)
        router_enabled が true で、router がそのターンを delegate_parallel と判定した場合のみ
        delegate_task の tasks が2件未満のとき block（最大5回まで）
```

- 詳細は `docs/d1-router-measurement.md`（`.gitignore` 済み・ローカル記録）を参照。

| 設定 | 既定 | 意味 |
|---|---|---|
| `router_enabled` | false | フックと pre_tool_call ガードの挙動を有効にする（フック自体は常に登録される） |
| `router_url` | `http://127.0.0.1:8080/v1/systemone` | LM Studio は `http://127.0.0.1:1234/v1/systemone` |
| `router_model` | `""` | 複数モデルを載せるサーバでは必須（LM Studio / Splash） |
| `router_api_key_env` | `LM_API_KEY` | トークンの環境変数名 |
| `router_api_key_file` | `""` | 環境変数が未設定の場合に読む dotenv ファイルを明示（未指定なら profile の `.env`、次に `~/.hermes/.env`） |
| `router_threshold` | 0.65 | `probabilities[choice]` に対する閾値。v3 文言の較正値（罠は .36 以下、R03 .690 / R05 .862。0.5 まで下げると F5 p=.584 も拾えるが、罠との余裕が減る。下げる前に criteria の文言を直す） |
| `router_timeout_s` | 2.0 | タイムアウトは「何もしない」であってエラーではない |
| `router_context` | true | 直前のユーザー依頼・アシスタント応答を分類 state に加える。false なら今回の依頼文だけを分類 |
| `router_context_trigger_chars` | 30 | **この字数以下の依頼だけ**前置する。0 は常時前置（旧挙動） |
| `router_context_chars` | 240 | 直前の各メッセージから分類 state に含める文字数。超過分は末尾を省略 |
| `skip_machine_messages` | true | kanban 通知・Discussion・`CONTEXT:` 等の**生成物を分類しない**（実測: user行 1,385件中369件が該当。分割語を含むユニーク45件のうち37件が機械生成で、kanban タイトルは p=.52〜.63 とゲート直下）。行頭マーカーだけを見るので、kanban や CONTEXT を話題にした依頼は通常どおり分類される |
| `skip_nested_turns` | true | 委譲できない子ターンを分類しない。core の `delegation.max_spawn_depth`（既定1＝flat で子は leaf）で決まり、信号は `platform=subagent`（`parent_session_id` は resume/branch でも立つので使わない）。実測: 子セッション由来の user 行 287/1,385、子での注入 6/104、子の `delegate_task` 呼び出し 0・ガード拒否 0。depth が読めないときは旧挙動（分類する） |

**落とし穴（実測）**

- コード変更は `plugins disable → enable` で **hooks だけ即時反映**（節とツールは次セッション）。
  `active in the running gateway now: hooks; deferred: system prompt (next session), tools (next session)`
- 切り分けは `register()` に `logger.warning` で `__file__` と解決済み設定・鍵の有無を出す1行。
  INFO はセッション側のログレベルで落ちるので、WARNING で出す
- ルーターが 401/接続不可のときは**無言で何もしない**（fail-open）。「効いていない」と思ったら
  まず鍵を見る

## 作者

author: hbworks。ライセンスは付与しない（`LICENSE` を置かない＝既定で全権利留保）。
利用条件を決めた時点で `LICENSE` を追加する。
