# コマンドとオプションの一覧

すべてのコマンドと主なオプションの早見表です。

[← 困ったとき・動作の確認](troubleshooting.md) ・ [← 目次](../USER_MANUAL.md)

## この章の内容

- [コマンド一覧](#コマンド一覧)
  - [主なオプション](#主なオプション)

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
agentrun dry-run MODE [options] PROMPT
agentrun assist [options] [PROMPT]
agentrun assist --submit [options] PROMPT
agentrun assist --overlap JOBID [options]
agentrun hold start [--partition NAME] [--time TIME] [--no-wait]
agentrun hold status
agentrun hold cancel RUN_ID|RUN_DIR
agentrun hold stop [JOBID] [--yes]
agentrun hold resume [--from JOBID|DIR] [--yes] [--no-attach]
agentrun stop RUN_ID|RUN_DIR             # 動いているセッションを 1 つ止める（Slurm 版・ローカル版）
agentrun backend [local | slurm | auto]  # このマシンの起動方法（ローカル版）を見る・決める
agentrun shared [set DIR | unset | scan | add FOLDER]
agentrun overseer [--agent NAME] [起動オプション]
agentrun overseer resume [RUN_ID] [起動オプション]
agentrun send RUN... "TEXT" | --all "TEXT" | --project NAME "TEXT" | RUN --file FILE
agentrun send --list | --status [RUN]
agentrun send RUN... "TEXT" --wait SECONDS
agentrun extension list | add FOLDER | remove NAME
agentrun NAME ...                    # 登録した拡張のコマンド（例: agentrun group）
agentrun experiment|campaign [options] PROMPT
agentrun wizard [options] [PROMPT]
agentrun resume [RUN_ID|RUN_DIR] [起動オプション] [--no-binds] [--fresh-config] [--overlap JOBID]
agentrun resume --list
agentrun resume --host [ID] [起動オプション]   # ホストで直接使った会話を、ホストと同期したまま続ける
agentrun resume RUN_ID --preview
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
agentrun reviews [RUN_ID|RUN_DIR] [NO] [--follow] [--reviewer NAME]
```

### 主なオプション

| オプション | 内容 |
| --- | --- |
| `--agent NAME` | `claude`・`codex`・`antigravity`。省略時は `claude` |
| `--repo PATH` | `/workspace` にマウントする作業リポジトリ。省略時は現在のディレクトリ |
| `--goal PATH` | 目標を記述した YAML ファイル |
| `--gpus N` | GPU 数（0 以上の整数）。既定は 0 |
| `--mem SIZE` | メモリ量。数と単位（`K`・`M`・`G`・`T`）で書く。例: `32000M`、`64G`。省略時は実行プロファイルの既定値 |
| `--cpus N` | CPU コア数（1 以上の整数）。省略時は実行プロファイルの既定値 |
| `--time HH:MM:SS` | 実行時間の上限。Slurm の時間の形で書く（例: `01:00:00`、`90`、`1-12:00:00`、`UNLIMITED`）。省略時は実行プロファイルの既定値 |
| `--partition NAME` | Slurm のパーティション（英数字と `_` `.` `,` `-` だけ）。省略時は `AGENTRUN_SLURM_PARTITION`、未設定ならクラスタの既定値 |
| `--overlap JOBID` | 新しいジョブを作らず、実行中の自分のジョブ内で起動（`srun --jobid --overlap`）。資源は共有し、リポジトリ・マウントなどは別に指定。対話式の `assist` と `resume`。`--submit` では確保ジョブだけ指定可能 |
| `--no-hold` | [確保ジョブ](sessions.md#hold)があっても、専用の Slurm ジョブで起動 |
| `--bind SRC:DST[:OPTIONS]` | 追加マウント。複数回指定可能。権限は `ro` または `rw`。`DST` を省くと、`SRC` を書いたパスのまま（リンクを解決せずに）マウントする。パスに「,」は使えない |
| `--no-binds` | 保存済みの指定を含む追加マウントをすべて解除 |
| `--fresh-config` | `resume` 時、保存したエージェント設定を使わずリポジトリから生成 |
| `--allow-fuse` | `/dev/fuse` を公開し、コンテナ内での追加の FUSE マウントを許可。既定は無効。`AGENTRUN_ALLOW_FUSE=1` でも有効化可能 |
| `--no-allow-fuse` | 環境変数で有効にしていても、その実行では FUSE を無効化 |
| `--secrets-file PATH` | `KEY=VALUE` 形式のファイルから環境変数を渡す。既定は `secrets/.env` があれば使用。`AGENTRUN_SECRETS_FILE` でも指定可能 |
| `--no-secrets` | 秘密情報の環境変数を渡さない |
| `--no-gh-broker` | `secrets/gh.env` に `GH_TOKEN` があっても GitHub 操作の仲介サービスを起動しない |
| `--gh-broker` | 保存済みの無効設定を上書きし、認証設定がある場合に仲介サービスを有効化 |
| `--show-mounts` | `dry-run` でエージェント固有のマウントも表示 |
| `--submit` | 準備後に `sbatch` でジョブを投入 |

値の決まり:

- 値を取るオプションに値がないと「`--mem` には値が必要です」のように表示して止まります（exit 2）。
- `--mem`・`--time`・`--partition`・`--gpus`・`--cpus` の値が上の形でなければ、何も準備せずに止まります（exit 2）。ローカル版でも同じです。
- 作業リポジトリ、`.agent-runs` の場所、agentrun の置き場所、ホームフォルダのパスに「,」か「:」があると、起動前に止まります。Apptainer が bind の区切りと読むためです。`AGENT_REVIEW_*` などコンテナに渡す環境変数の値の「,」も同じです。

---

[← 困ったとき・動作の確認](troubleshooting.md) ・ [← 目次](../USER_MANUAL.md)
