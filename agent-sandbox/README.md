# agentrun（agent-sandbox）

旧名 `one-node-slurm-agents-capsule`。v1.0.0 から乗り換えるときは [docs/MIGRATION_FROM_V1.md](docs/MIGRATION_FROM_V1.md) を見てください。

Claude Code・Codex・Antigravity（`agy`）を、Slurm の計算ノードの Apptainer コンテナの中で安全に動かすためのコマンド `agentrun` と、その設定一式です。Slurm のない 1 台のマシン（家の WSL など）でも、同じように使えます（ローカル版）。3 つのエージェントはどれも同じ機能を使えます（省略時は Claude Code）。

- **使い方**：[利用マニュアル（docs/USER_MANUAL.md）](docs/USER_MANUAL.md) から始めてください。「やりたいことから探す」表で必要な章へ進めます。
- **開発する人**：先に [docs/HANDOVER.md](docs/HANDOVER.md) を読んでください。

## できること

| 機能 | 一言で | 詳しく |
| --- | --- | --- |
| 対話セッション | 計算ノードのコンテナの中で、画面で指示しながら作業させる | [セッションを起動する](docs/manual/sessions.md) |
| バッチ実行 | 指示を渡して任せ、報告書などの成果物を残させる | [バッチで実行する](docs/manual/sessions.md#バッチで実行する) |
| 確保ジョブ | ノードを押さえ、その中で複数のセッションを独立に動かす | [確保ジョブ](docs/manual/sessions.md#hold) |
| 再開 | 前の会話の続きから、同じ設定で起動し直す。ホストで直接 claude・codex・agy と話した会話も、ホストと同期したまま続けられる（`--host`） | [セッションを再開する](docs/manual/sessions.md#セッションを再開する) |
| ウィザード | 質問に答えながら起動・操作する（`agentrun wizard`） | [ウィザードで操作する](docs/manual/wizard.md) |
| 監督セッション | 全プロジェクトのセッションの記録を読んで、進み具合などに答える | [監督セッション](docs/manual/overseer.md#overseer) |
| 伝言 | 動いているセッションに外から一言伝える（`agentrun send`） | [伝言を送る](docs/manual/overseer.md#messages) |
| グループチャット | 3 つのモデルに話し合わせ、代表が結論を返す（拡張 `agent-groupchat`） | [グループチャット](docs/manual/overseer.md#group-chat) |
| 相互監査 | 作業中のエージェントの成果を、別のエージェントに対話しながら監査させる | [エージェント同士で監査する](docs/manual/cross-review.md) |
| 会話履歴 | 会話を自動で保存し、一覧・検索・Obsidian への書き出しができる | [会話履歴を残す・探す](docs/manual/history.md) |
| 拡張 | agentrun の外のツールを、セッションやコマンドに足す | [スキル・拡張・道具を足す](docs/manual/extending.md) |
| ローカル版 | Slurm のないマシンで、同じ機能をそのマシンだけで使う（`agentrun backend`） | [ローカル版](docs/manual/local.md) |

## はじめる

```bash
./install.sh --apply                                                   # agentrun コマンドを登録（./install.sh だけなら確認のみ）
srun --partition <partition> runtime/apptainer/build-images.sh --run   # コンテナイメージを作る（初回だけ、計算ノードで）
agentrun auth login --agent claude                                     # ログイン（codex・antigravity も同様。--all で全部）
agentrun doctor --agent claude                                         # 点検
agentrun assist --agent claude --partition <partition>                 # 対話セッションを起動（迷ったら agentrun wizard）
```

詳しくは [準備する](docs/manual/setup.md) を見てください。イメージには Rust と日本語 LuaLaTeX も入っています（[Rust と日本語 LaTeX](docs/manual/extending.md#rust--日本語-lualatex)）。

## ディレクトリ構成

```text
common/AGENTS.md          すべてのエージェントに効く共通の指示
common/hooks/             共通のフック（セッションログ、伝言の受け渡し、コマンドの検査など）
common/skills/            共通のスキル
agents/                   Claude Code・Codex・Antigravity ごとの設定
profiles/                 assist / experiment / campaign の実行プロファイル
runtime/agentrun/         agentrun 本体（ランチャーと、起動方法によらない部品）
runtime/backends/         起動方法ごとの部品（slurm/：srun・sbatch・確保ジョブ、local/：このマシンで起動）
runtime/apptainer/        コンテナイメージの定義とビルド
templates/                目標ファイルなどのひな形
tests/                    単体テストと、Docker の疑似クラスタでの結合テスト
docs/                     利用マニュアル（docs/manual/）と設計・引き継ぎの文書
```

## 文書

| 文書 | 内容 |
| --- | --- |
| [docs/USER_MANUAL.md](docs/USER_MANUAL.md) | 利用マニュアルの入口（章は `docs/manual/`） |
| [docs/HANDOVER.md](docs/HANDOVER.md) | 開発の引き継ぎ：作業のルール、テスト、実機で確かめること |
| [docs/MIGRATION_FROM_V1.md](docs/MIGRATION_FROM_V1.md) | v1.0.0 からの乗り換え（改名と、旧パスの扱い） |
| [docs/TRUST_BOUNDARY_DESIGN.md](docs/TRUST_BOUNDARY_DESIGN.md) | コンテナから書ける場所とホストの信頼の境界（run フォルダ・`/workspace`・受信箱の守りと、残る制約） |
| [docs/CROSS_AGENT_REVIEW_DESIGN.md](docs/CROSS_AGENT_REVIEW_DESIGN.md) | 相互監査の設計 |
| [docs/SESSION_MESSAGES_DESIGN.md](docs/SESSION_MESSAGES_DESIGN.md) | セッションへの伝言と端末の中継の設計 |
| [docs/GROUP_CHAT_DESIGN.md](docs/GROUP_CHAT_DESIGN.md) | グループチャットの設計 |
| [docs/LOCAL_BACKEND_DESIGN.md](docs/LOCAL_BACKEND_DESIGN.md) | ローカル版と、起動方法（backend）の切り替えの設計 |
| [docs/RUNTIME_BACKPORTS.md](docs/RUNTIME_BACKPORTS.md) | 上流（agent-capsule）から取り込んだ修正の記録 |
