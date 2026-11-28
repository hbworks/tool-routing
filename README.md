# tool-routing

エージェントの**ツール選択を補助する** Hermes プラグイン。システムプロンプトに短いルール節を1つ注入するだけで、
返信本文には一切触らない（ストリーミングも止めない、ターンごとのトークンも増えない）。

中身は3行。どれも Qwen3.6-35B-A3B Q4（会社機 64GB）の 10行 agent battery で、
「入れると通る／入れないと落ちる」を確認したものだけを残している。

```
Tool routing rules. Apply them before choosing a tool.

- Split work into two or more parallel subtasks ("2つに分けて並列で") → `delegate_task` with
  `tasks: [{goal: ...}, {goal: ...}]`, one entry per subtask.
- A deferred tool whose name and arguments you already have (an `mcp__*` tool the user named, or one you
  just used) → call `tool_call` directly in one call. Use `tool_search` / `tool_describe` only when you
  do not yet know the tool name or its schema.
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
| `enabled` | bool | `true` | `false` ならセクションを登録しない |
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
# 1. 単体（依存なし・24件）
PYTHONPATH=~/.hermes/hermes-agent ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests -v

# 2. マニフェスト（絶対パスで渡す。名前を渡すと is not a directory）
hermes plugins validate ~/Dev/git/hermes-plugins/tool-routing

# 3. 実プロファイル（実際に1ターン走らせ、core のログで確認。モデル到達が必要）
~/.hermes/hermes-agent/venv/bin/python tests/verify_live.py <profile>
```

`verify_live.py` は core がそのセッションについて出す次の1行を探す。無ければ **exit 1**:

```
INFO [<session_id>] hermes_cli.plugins: Session plugin prompt section:
    id=tool-routing.routing-rules plugin=tool-routing position=after_memory chars=N
```

in-process で `render_system_prompt_sections()` を叩く検証は、`plugins.isolation: host` の
プロファイルでは**ホスト子プロセスの interpreter が噛む**ため `python -c` では再現できない
（`ModuleNotFoundError: ruamel`）。だから検証は CLI 経由に統一している。

配置の効きは**実セッションでしか分からない**。導入後は次の2つを1往復ずつ確認する。

1. `mcp__` ツール名と引数を明示した依頼 → `tool_call` を直接呼ぶか
2. 宛先や件名が無いメール依頼 → ツールを探さず聞き返すか

## 既知の制約

- **セッション開始時に固定**される。設定を変えても既存セッションのプロンプトは変わらない（`/new` か再起動）
- 文面は「指示」であって「保証」ではない。単発の成功で文面を確定しない（同一条件 n≥3）
- ローカルモデルのツール選択は不安定で、同じ文面でも別の行が動く。**この節を増やして直そうとしない**

## 作者

author: hbworks。ライセンスは付与しない（`LICENSE` を置かない＝既定で全権利留保）。
利用条件を決めた時点で `LICENSE` を追加する。
