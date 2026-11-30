# AI Agent Environment

Claude Code / Codex / Antigravity を Slurm compute node 上の Apptainer sandbox 内で実行するための設定・ランタイムリポジトリです。

詳細な利用手順は **[docs/USER_MANUAL.md](docs/USER_MANUAL.md)** を参照してください。

開発を引き継ぐ場合は、先に [docs/HANDOVER.md](docs/HANDOVER.md) を読んでください。

## ディレクトリ構成

```text
common/AGENTS.md          全 agent 共通ルール
agents/                   Claude Code, Codex, Antigravity 固有の設定・shim
profiles/                 assist / experiment / campaign の runtime profile
runtime/agentrun/         login-node-safe agentrun shell launcher
runtime/apptainer/        Apptainer definition templates
tests/fixtures/           smoke-test goal ファイルおよびダミー repository
```

対応する agent は `codex`・`claude`・`antigravity`（CLI は `agy`）で、どれも同じ機能を使えます。省略時は `claude`（Claude Code）を使います。

共通skill `cross-review`により、作業agentの作業をほかのagent（Claude Code・Codex・Antigravity）に、同じallocation内で監査させられます。依頼ごとに監査担当と、各CLIが現在提供するモデルを選べ、2つの監査担当への同時依頼にも対応します。監査途中の質問・回答、指摘への返答、回数・全体時間の上限を設けない再監査をCLIとMCPの両方から扱い、対話はホストの別ターミナルで`agentrun reviews --follow`により確認できます。使う監査担当の認証を準備してください。[利用手順](docs/USER_MANUAL.md#対話による相互監査)と[設計書](docs/CROSS_AGENT_REVIEW_DESIGN.md)を参照してください。

## Quick Start

### インストール

```bash
./install.sh          # dry-run（確認のみ）
./install.sh --apply  # $HOME/.local/bin/agentrun に symlink を作成
```

### Image ビルド（初回必須）

`.sif` は git 管理外のため、各ユーザーが compute node でビルドする必要があります。`runtime/apptainer/base-system.sif` が存在しない場合、`doctor` は `[FAIL]` を出し、agent を起動できません。

```bash
runtime/apptainer/build-images.sh                                                   # dry-run（確認のみ）
srun --partition <partition> runtime/apptainer/build-images.sh --run                # system image をビルド
```

`base-system.sif` のみをビルドします。agent CLI は各ジョブの起動時に公式 installer から最新版をインストールします。バージョン更新に image の再ビルドは不要です。

### 認証情報のセットアップ（初回必須）

使用する agent CLI を host にインストールした後、`auth login` でログインと store へのインポートを一括実行します。

```bash
# 使用する agent ごとにログイン（ブラウザ / 対話認証）と store 登録をまとめて実行
agentrun auth login --agent claude
agentrun auth login --agent codex

# または全 agent を一括で
agentrun auth login --all
agentrun auth status
```

既に host 側でログイン済みの場合は `auth import` のみでも構いません。

```bash
agentrun auth import --agent claude
agentrun auth status --agent claude
```

### 動作確認

`doctor --agent NAME` は指定した agent の auth のみを検証します。`--all` は全 agent の auth を検証するため、使用しない agent のファイルが未設定だと FAIL になります。

```bash
agentrun validate
agentrun doctor --agent claude   # 使用する agent を指定する
```

### 実行例

```bash
# 対話式 assist（TTY が必要。PROMPT 不要 — agent 起動後にユーザーが指示を与える）
agentrun assist --agent codex --partition <partition>

# batch 投入（TTY 不要。PROMPT 必須）
agentrun assist --submit --agent codex --partition <partition> "Hello"

# dry-run（副作用なし、plan 表示のみ）
agentrun dry-run assist --agent codex --partition <partition> --show-mounts
```

`--partition` は環境変数 `AGENTRUN_SLURM_PARTITION` でも指定できます。

ノードを占有して使うときは、先に確保ジョブ（ノード全体を取って何もしないジョブ）を作ります。確保ジョブがある間、対話の起動も `--submit` のバッチも、その中で動きます。どのセッションを閉じても、ほかのセッションは止まりません。wizard でも、起動先として確保ジョブを選んだり、その場で作ったりできます。詳細は[マニュアル](docs/USER_MANUAL.md#hold)を参照してください。

```bash
agentrun hold start --partition <partition> --time 3-00:00:00   # ノードを確保（時間を省くとパーティションの上限）
agentrun assist --agent codex --repo .                          # 確保ジョブの中で起動
agentrun hold status                                            # 載っているセッションと残り時間
agentrun hold stop                                              # 解放
agentrun hold resume                                            # 時間切れなどで終わったあと、切れた対話セッションを新しい確保ジョブでまとめて再開（tmux）
```

実行中の自分のジョブに重ねて、別設定のエージェントコンテナをもう一つ起動することもできます。新しいジョブは作りません。資源は共有し、リポジトリや追加マウントなどは別に指定します。この場合は、元のジョブが終わると重ねたコンテナも終わります。詳細は[マニュアル](docs/USER_MANUAL.md#実行中のジョブに重ねて起動する)を参照してください。

```bash
agentrun assist --overlap <JOBID> --agent codex --repo ../worktree --bind ~/data:/data:ro
```

全プロジェクトのセッションの記録を読んで「今週の進捗は？」などに答える監督セッションもあります。parent と計算ノードの両方から同じパスで見える共有フォルダを先に設定します（設定しなければ何も変わりません）。wizard の最初のメニューからも起動できます。詳細は[マニュアル](docs/USER_MANUAL.md#overseer)を参照してください。

```bash
agentrun shared set /path/to/shared   # 共有フォルダ（これまで使ったプロジェクトを一覧に入れる）
agentrun overseer --agent claude      # 監督セッションを起動（再開は agentrun overseer resume）
```

## Conversation archives

Conversations are exported automatically on the host running `agentrun`: before
HOME cleanup for interactive runs, and after job completion for `--submit` runs.
Batch HOME cleanup still runs on the compute node. Markdown includes public
messages and expandable tool inputs/outputs. Native JSONL stays in `.agent-runs/.sessions/`.

```text
~/.agentrun/history/runs/<archive_id>/conversation.md  Markdown snapshot
~/.agentrun/history/runs/<archive_id>/metadata.json    run and transcript metadata
~/.agentrun/history/index.sqlite3                     shared index for all projects
```

Set `AGENTRUN_HISTORY_DIR` to override this common directory. Each run's
`live/history_export.json` records the archive paths. Metadata includes the host
directory where `agentrun` was invoked (`launcher_cwd`) separately from the
repository selected by `--repo` (`repo`).

Use `agentrun history RUN_ID` to export again. If the submission host restarts,
resume collection there with `agentrun history --watch RUN_ID`. See
[the manual](docs/USER_MANUAL.md#conversation-archives) for collection logs and limits.
No image rebuild or additional Python packages are required.

## コンテナ設定の仕組み

`agentrun` は run ごとに `.agent-runs/<run_id>/` を作成し、container 固有の config を生成してから bind-mount します。host `$HOME` は書き換えません。

## Image ビルド

Quick Start の「[Image ビルド（初回必須）](#image-ビルド初回必須)」を参照してください。

`build-images.sh` は `SLURM_JOB_ID` が設定されていない環境（login node）での実行を拒否します。`srun` または `sbatch` で compute node に投入してください。

```bash
runtime/apptainer/build-images.sh [--force]                                # dry-run
srun --partition <partition> runtime/apptainer/build-images.sh --run                      # system image をビルド
srun --partition <partition> runtime/apptainer/build-images.sh --run --force              # system image を強制再ビルド
```

`--force` なしでは、`base-system.def` より古い `.sif` だけを作り直します。

image には rustup のビルド時点の stable Rust（`rustc` / `cargo`）と、日本語 LuaLaTeX 環境（LuaTeX-ja、latexmk、Biber、Poppler、IPAex 明朝・ゴシック）を含みます。追加前の image は再ビルドしてください。使い方とビルド時の動作確認は [USER_MANUAL](docs/USER_MANUAL.md#rust--日本語-lualatex) を参照してください。

## ドキュメント

| ドキュメント                                   | 内容                                                                         |
| ---------------------------------------------- | ---------------------------------------------------------------------------- |
| [docs/USER_MANUAL.md](docs/USER_MANUAL.md)     | コマンドリファレンス、run directory 構造、agent 差分、トラブルシューティング |
| [docs/operations-ja.md](docs/operations-ja.md) | 検証済みステータス、mount レイアウト、認証バインディング詳細                 |

### Wizard の戻る・パス補完・再開

wizard の各ステップで「← 戻る」または `:back` を使うと前の入力へ戻れます。`:cancel`、Esc、Ctrl+C はキャンセルです。パス入力中は `Alt+←` で戻る、`Ctrl+G` でキャンセルの操作もでき、パス補完と操作案内を併せて表示します。
CLI の Bash 補完は `install.sh --apply` で登録されます。現在のシェルでは `source runtime/agentrun/agentrun.bash` で有効にできます（`--bind` の source、`--repo`、`--goal`）。

```bash
agentrun resume --list
agentrun resume RUN_ID --preview
agentrun resume RUN_ID --time 02:00:00 --mem 16000M --cpus 4
agentrun resume  # 対話的に選択
```

wizard の mode でも `resume` を選べます。会話データは `.agent-runs/.sessions` に保存し、元のログを残して新しい run で再開します。保存前の旧 run は再開対象になりません。
`resume` は追加bind、資源・GPU・partition、FUSE、秘密情報ファイルの参照先、エージェント設定（実行中に変更した effort など）を引き継ぎ、起動前に確認します。元がバッチでも対話で再開します。引数による上書き、`--no-binds` による追加マウントの解除、`--fresh-config` によるエージェント設定の初期化も可能です。
起動時の installer ログは `live/agent_install.log`、インストールした CLI の情報は `artifacts/agent-cli.json` に保存します。compute node から公式 installer に接続できる必要があります。
