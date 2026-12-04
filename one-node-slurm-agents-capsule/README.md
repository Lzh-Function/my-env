# agentrun（one-node-slurm-agents-capsule）

Claude Code・Codex・Antigravity（`agy`）を、Slurm の計算ノードの Apptainer コンテナの中で安全に動かすためのコマンド `agentrun` と、その設定一式です。3 つのエージェントはどれも同じ機能を使えます（省略時は Claude Code）。

- **使い方**：[利用マニュアル（docs/USER_MANUAL.md）](docs/USER_MANUAL.md) から始めてください。「やりたいことから探す」表で必要な章へ進めます。
- **開発する人**：先に [docs/HANDOVER.md](docs/HANDOVER.md) を読んでください。

**版：v1.0.5**（2026-12-04）。動いているセッションを記録して一括で止め（`agentrun stop-all`）、あとで一括で再開する（`agentrun resume-all`）機能を足した版です。[docs/RELEASE_v1.0.5.md](docs/RELEASE_v1.0.5.md) を見てください（一つ前の [v1.0.4](docs/RELEASE_v1.0.4.md) は、グループチャットに話し合いの形を変える機能を足した版）。いま動いている de3ffe2 からの入れ替えは [docs/UPGRADE_FROM_DE3FFE2.md](docs/UPGRADE_FROM_DE3FFE2.md) を見てください。計算ノードの `python3` は 3.7 以上が必要です。

## できること

| 機能 | 一言で | 詳しく |
| --- | --- | --- |
| 対話セッション | 計算ノードのコンテナの中で、画面で指示しながら作業させる | [セッションを起動する](docs/manual/sessions.md) |
| バッチ実行 | 指示を渡して任せ、報告書などの成果物を残させる | [バッチで実行する](docs/manual/sessions.md#バッチで実行する) |
| tmux の窓 | 対話セッションを tmux のタブに並べる。ssh が切れても止まらず、`agentrun attach` で戻れる | [tmux の窓で起動する](docs/manual/sessions.md#tmux) |
| 確保ジョブ | ノードを押さえ、その中で複数のセッションを独立に動かす | [確保ジョブ](docs/manual/sessions.md#hold) |
| 一括で止める・再開する | 動いているセッションを記録して全部止め（`agentrun stop-all`）、あとで全部再開する（`agentrun resume-all`） | [全部止める・全部再開する](docs/manual/sessions.md#stop-all) |
| 再開 | 前の会話の続きから、同じ設定で起動し直す | [セッションを再開する](docs/manual/sessions.md#セッションを再開する) |
| ウィザード | 質問に答えながら起動・操作する（`agentrun wizard`） | [ウィザードで操作する](docs/manual/wizard.md) |
| 監督セッション | 全プロジェクトのセッションの記録を読んで、進み具合などに答える | [監督セッション](docs/manual/overseer.md#overseer) |
| 伝言 | 動いているセッションに外から一言伝える（`agentrun send`） | [伝言を送る](docs/manual/overseer.md#messages) |
| グループチャット | 3 つのモデルに話し合わせ、代表が結論を返す（拡張 `agent-groupchat`） | [グループチャット](docs/manual/overseer.md#group-chat) |
| 相互監査 | 作業中のエージェントの成果を、別のエージェントに対話しながら監査させる | [エージェント同士で監査する](docs/manual/cross-review.md) |
| 会話履歴 | 会話を自動で保存し、一覧・検索・Obsidian への書き出しができる | [会話履歴を残す・探す](docs/manual/history.md) |
| 拡張 | agentrun の外のツールを、セッションやコマンドに足す | [スキル・拡張・道具を足す](docs/manual/extending.md) |

## 画面の様子

対話セッション（`assist`・`resume`・`overseer`）は、tmux のセッション `agentrun` の窓（タブ）で開きます。セッションを起動するたびに窓が 1 つ増えます。窓の名前は「リポジトリのフォルダ名-エージェント」で、監督セッションは `overseer-エージェント` です。

![agentrun の tmux のセッション。いちばん下の緑の行が窓のタブで、shell・overseer-claude・myproj-codex・myproj-claude が並ぶ](docs/images/tmux-windows.svg)

1. **窓 0 の `shell`**：ログインノードのふつうのシェルです。ここで `agentrun assist` などを打つと、新しい窓で開きます。
2. **セッションの窓**：`*` が今の窓、`-` が直前の窓です。`Ctrl-b n`・`Ctrl-b p` かタブのクリックで切り替え、`Ctrl-b d` で抜けます。抜けても ssh が切れても、セッションは動いたままです。`agentrun attach` で戻れます。

図では、エージェントの画面の代わりに説明の文を出しています。詳しくは [tmux の窓で起動する](docs/manual/sessions.md#tmux) を見てください。グループチャット（3 つのモデルの話し合い）の画面は、[agent-groupchat の README](../agent-groupchat/README.md) にあります。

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
runtime/agentrun/         agentrun 本体（ログインノードで動くランチャーと、その部品）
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
| [docs/RELEASE_v1.0.5.md](docs/RELEASE_v1.0.5.md) | v1.0.5 のリリースノート：一括で止める・再開する（`stop-all`・`resume-all`）、拡張の `lifecycle` |
| [docs/RELEASE_v1.0.4.md](docs/RELEASE_v1.0.4.md) | v1.0.4 のリリースノート：グループチャットの blind 回・/propose・/fuse・メモ・耳打ち・反対役・役割 |
| [docs/RELEASE_v1.0.3.md](docs/RELEASE_v1.0.3.md) | v1.0.3 のリリースノート：グループチャットの守り、返事のないターン、Codex の枠、名指し |
| [docs/RELEASE_v1.0.2.md](docs/RELEASE_v1.0.2.md) | v1.0.2 のリリースノート：tmux の窓で起動する、変わる動作、v1.0.1 からの入れ替え |
| [docs/TMUX_WINDOWS_DESIGN.md](docs/TMUX_WINDOWS_DESIGN.md) | tmux の窓で起動するしくみの設計 |
| [docs/RELEASE_v1.0.1.md](docs/RELEASE_v1.0.1.md) | v1.0.1 のリリースノート：直したこと、v1.0.0 から変わる動作、残る制約 |
| [docs/UPGRADE_FROM_DE3FFE2.md](docs/UPGRADE_FROM_DE3FFE2.md) | de3ffe2 から v1.0.5 に入れ替える手順（前後の確認、戻し方） |
| [docs/CROSS_AGENT_REVIEW_DESIGN.md](docs/CROSS_AGENT_REVIEW_DESIGN.md) | 相互監査の設計 |
| [docs/SESSION_MESSAGES_DESIGN.md](docs/SESSION_MESSAGES_DESIGN.md) | セッションへの伝言と端末の中継の設計 |
| [docs/GROUP_CHAT_DESIGN.md](docs/GROUP_CHAT_DESIGN.md) | グループチャットの設計 |
| [docs/RUNTIME_BACKPORTS.md](docs/RUNTIME_BACKPORTS.md) | 上流（agent-capsule）から取り込んだ修正の記録 |
