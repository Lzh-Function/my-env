# コマンドとオプションの一覧

すべてのコマンドと主なオプションの早見表です。

[← 困ったとき・動作の確認](troubleshooting.md) ・ [← 目次](../USER_MANUAL.md)

## この章の内容

- [コマンド一覧](#コマンド一覧)
  - [主なオプション](#主なオプション)
  - [quick-start のオプション](#quick-start-のオプション)

<a id="command-reference"></a>

## コマンド一覧

```text
agentrun agents
agentrun validate
agentrun doctor [--agent NAME|--all]
agentrun auth login --agent NAME|--all [--run RUN_DIR]
agentrun auth import --agent NAME|--all [--run RUN_DIR]
agentrun auth status [--agent NAME]
agentrun auth reset --agent NAME
agentrun claude-trust [status|reset] [--repo PATH]  # Claude Code の作業フォルダの信頼を確認・解除する
agentrun dry-run MODE [options] PROMPT
agentrun assist [options] [PROMPT]
agentrun assist --submit [options] PROMPT
agentrun assist --overlap JOBID [options]
agentrun hold start [--partition NAME] [--time TIME] [--no-wait]
agentrun hold status
agentrun hold cancel RUN_ID|RUN_DIR
agentrun hold stop [JOBID] [--yes]
agentrun hold resume [--from JOBID|DIR] [--yes] [--no-attach]
agentrun quick-start [--partition P] [--time T] [--overseer AGENT|--no-overseer] [--group|--no-group] [--new|--continue] [--save] [--save-only] [--yes] [--no-attach]
                                     # 確保ジョブ・tmux・監督セッション・グループチャットをまとめて用意する
agentrun stop-all [--dry-run] [--yes] [--wait SECONDS]            # 動いているセッションを記録して、全部止める
agentrun resume-all [--dry-run] [--yes] [--no-attach] [--from RECORD | --scan]
                    [--role orchestrator|worker] [--agent RUN=AGENT]...
                                     # 全部再開する。--role は通常の対話全体に、--agent は指定したセッションに適用
agentrun attach [RUN_ID|RUN_DIR]     # agentrun の tmux に入る（RUN を付けると、そのセッションの窓へ）
agentrun tmux [on|off|status]        # 対話セッションを tmux の窓で起動するか（既定は on）
agentrun shared [set DIR | unset | scan | add FOLDER]
agentrun overseer [--agent NAME] [起動オプション]
agentrun overseer resume [RUN_ID] [--agent NAME] [起動オプション]
agentrun send RUN... "TEXT" | --all "TEXT" | --project NAME "TEXT" | RUN --file FILE
agentrun send --list | --status [RUN]
agentrun send RUN... "TEXT" --wait SECONDS
agentrun extension list | add FOLDER | remove NAME
agentrun NAME ...                    # 登録した拡張のコマンド（例: agentrun group）
agentrun group start|resume ... --link   # グループチャットの窓を agentrun の tmux にもつなぐ（v1.0.6。resume --or-start は、なければ新しく始める）
agentrun experiment|campaign [options] PROMPT
agentrun wizard [options] [PROMPT]
agentrun resume [RUN_ID|RUN_DIR] [起動オプション] [--no-binds] [--fresh-config] [--overlap JOBID]
agentrun resume --list
agentrun resume RUN_ID --preview
agentrun resume RUN_ID --agent NAME [起動オプション]   # エージェントを切り替え、設定はそのままで新しい会話を始める
agentrun smoke-test [--agent NAME] [--submit]
agentrun init-goal
agentrun sync-claude
agentrun sync-codex
agentrun skill-install SOURCE_DIR|GIT_URL [SKILL_NAME...] [--force]
agentrun status
agentrun logs [--follow]
agentrun tail
agentrun list-runs
agentrun open-run [RUN_DIR]
agentrun verify-run [RUN_DIR|--run-id RUN_ID]
agentrun history [RUN_ID|RUN_DIR] [--watch]
agentrun history list [--agent A] [--repo TEXT] [--limit N]
agentrun history search WORD... [--agent A] [--repo TEXT] [--limit N]
agentrun history report RUN_ID TASK_ID ATTEMPT [--agent A] [--repo TEXT]
agentrun history export-md DIR [--live] [--agent A] [--repo TEXT]
agentrun reviews [RUN_ID|RUN_DIR] [NO] [--follow] [--reviewer NAME]
agentrun delegations [RUN_ID|RUN_DIR]          # 別のエージェントに任せた作業（agent-delegate）。再開をまたいで保存した前の run の分も
agentrun delegations show RUN_ID|RUN_DIR ID     # 1 件のランタイムの記録と result.md
agentrun delegations cancel RUN_ID|RUN_DIR ID   # 動いているセッションの委任サービスに止めてもらう
```

### 主なオプション

| オプション | 内容 |
| --- | --- |
| `--agent NAME` | `codex` または `claude`。省略時は `claude` |
| `--repo PATH` | `/workspace` にマウントする作業リポジトリ。省略時は現在のディレクトリ |
| `--goal PATH` | 目標を記述した YAML ファイル |
| `--gpus N` | GPU 数。既定は 0 |
| `--mem SIZE` | メモリ量。例: `16000M`。省略時は実行プロファイルの既定値 |
| `--cpus N` | CPU コア数。省略時は実行プロファイルの既定値 |
| `--time HH:MM:SS` | 実行時間の上限。省略時は実行プロファイルの既定値 |
| `--partition NAME` | Slurm のパーティション。省略時は `AGENTRUN_SLURM_PARTITION`、未設定ならクラスタの既定値 |
| `--overlap JOBID` | 新しいジョブを作らず、実行中の自分のジョブ内で起動（`srun --jobid --overlap`）。資源は共有し、リポジトリ・マウントなどは別に指定。対話式の `assist` と `resume`。`--submit` では確保ジョブだけ指定可能 |
| `--no-hold` | [確保ジョブ](sessions.md#hold)があっても、専用の Slurm ジョブで起動 |
| `--no-tmux` | 対話セッションを tmux の窓ではなく、打った端末でそのまま起動（[tmux の窓で起動する](sessions.md#tmux)） |
| `--name TEXT` | セッションに名前を付ける（`assist`・`overseer`・`resume`。60 文字まで）。tmux のタブと会話履歴の名前になる。再開では前の名前を引き継ぎ、`--name ''` で外す。テンプレートには保存しない（[tmux の窓で起動する](sessions.md#tmux)） |
| `--bind SRC:DST[:OPTIONS]` | 追加マウント。複数回指定可能。権限は `ro` または `rw` |
| `--no-binds` | 保存済みの指定を含む追加マウントをすべて解除 |
| `--fresh-config` | `resume` 時、保存したエージェント設定を使わずリポジトリから生成 |
| `--agent NAME`（`resume`） | 元の run と違うエージェントを指定すると、会話は引き継がずに、ほかの設定はそのままで新しい会話を始める（[一括再開でエージェントを切り替える](sessions.md#switch-agent)）。元と同じなら普通の再開 |
| `--allow-fuse` | `/dev/fuse` を公開し、コンテナ内での追加の FUSE マウントを許可。既定は無効。`AGENTRUN_ALLOW_FUSE=1` でも有効化可能 |
| `--no-allow-fuse` | 環境変数で有効にしていても、その実行では FUSE を無効化 |
| `--secrets-file PATH` | `KEY=VALUE` 形式のファイルから環境変数を渡す。既定は `secrets/.env` があれば使用。`AGENTRUN_SECRETS_FILE` でも指定可能 |
| `--no-secrets` | 秘密情報の環境変数を渡さない |
| `--no-gh-broker` | `secrets/gh.env` に `GH_TOKEN` があっても GitHub 操作の仲介サービスを起動しない |
| `--gh-broker` | 保存済みの無効設定を上書きし、認証設定がある場合に仲介サービスを有効化 |
| `--show-mounts` | `dry-run` でエージェント固有のマウントも表示 |
| `--submit` | 準備後に `sbatch` でジョブを投入 |

<a id="quick-start-options"></a>

### quick-start のオプション

`agentrun quick-start`（[まとめて準備する](sessions.md#quick-start)）のオプションです。どれも省略すると、`~/.agentrun/quick-start.json` に保存した既定（なければ表の既定）を使います。

| オプション | 内容 |
| --- | --- |
| `--partition NAME` | 確保ジョブのパーティション。今ある確保ジョブも、このパーティションのものだけを使う |
| `--time TIME` | 新しく作る確保ジョブの時間。省略時はパーティションの上限 |
| `--overseer AGENT` | 監督セッションのエージェント（`claude`・`codex`・`antigravity`）。既定は `claude` |
| `--no-overseer` | 監督セッションを起動しない |
| `--group`・`--no-group` | グループチャットを起動するか。既定は、拡張 agent-groupchat を登録していれば起動する |
| `--continue`・`--new` | 監督セッションとグループチャットを、前回の続きから始めるか（既定）、新しく始めるか |
| `--save` | この回の選び方を、次回からの既定として保存してから実行する |
| `--save-only` | 保存だけして、何も起動しない |
| `--yes` | 確保ジョブを作るときの確認を省く（端末がないときは必要） |
| `--no-attach` | 最後に tmux に入らない（あとで `agentrun attach`） |

---

[← 困ったとき・動作の確認](troubleshooting.md) ・ [← 目次](../USER_MANUAL.md)
