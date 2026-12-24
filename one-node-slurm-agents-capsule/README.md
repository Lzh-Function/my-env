# agentrun

オンプレミスクラスターで、Claude Code・Codex・Antigravity（`agy`）を Slurm の計算ノード上の Apptainer コンテナで動かすためのコマンドです。ログインノードで `agentrun` を打つと、計算ノードを確保し、コンテナの中でエージェントを起動し、終わったら会話を保存して後片付けをします。3 つのエージェントはどれも同じ機能を使えます（省略時は Claude Code）。

- エージェントには、作業するリポジトリと成果物の置き場所しか見せません。認証情報は、セッションごとの一時的なホームに置き、終わったら消します。
- 対話セッションは、ログインノードの tmux にタブとして並びます。ssh が切れても止まりません。
- 会話は自動で保存され、あとから一覧・検索・再開・Obsidian への書き出しができます。

![agentrun の tmux のセッション。いちばん下の緑の行が窓のタブで、shell・黄色の 監督·claude・myproj·codex・myproj·claude が並ぶ](docs/images/tmux-windows.svg)

図は `agentrun` の tmux です。いちばん下の帯がタブで、窓 0 の `shell` はログインノードのふつうのシェル、ほかがセッションです。タブの名前は「リポジトリのフォルダ名·エージェント」（`--name` で名前を付けたときはその名前）で、監督セッションは黄色、グループチャットは水色で表示します（図では、エージェントの画面の代わりに説明の文を出しています）。

## はじめかた

### 1. 最初に 1 回だけ

```bash
./install.sh --apply                                                   # agentrun コマンドを登録（./install.sh だけなら確認のみ）
srun --partition <partition> runtime/apptainer/build-images.sh --run   # コンテナイメージを作る（計算ノードで）
agentrun auth login --agent claude                                     # ログイン（codex・antigravity も同様。--all で全部）
agentrun doctor --agent claude                                         # 点検。[FAIL] がなければ準備完了
```

監督セッションやグループチャットも使うなら、続けて次も設定します（使わないなら要りません）。

```bash
agentrun shared set /work/USER/agentrun-shared               # 共有フォルダ。ログインノードと計算ノードから同じパスで見える場所
agentrun extension add ~/workspace/my-env/agent-groupchat    # グループチャット（agentrun group）を使う
agentrun extension add ~/workspace/my-env/agent-procwatch    # 長時間のプロセスの起動と見守り（procwatch）を使う
```

詳しくは [準備する](docs/manual/setup.md) にあります。

### 2. 毎日の始め方

ログインしたら、まずこれを実行します。

```bash
agentrun quick-start
```

確保ジョブ（ノードの確保）、tmux のセッション `agentrun`、監督セッション、グループチャット（登録していれば）を用意して、tmux の窓 0（`shell`）に入ります。確保ジョブや監督セッションがもう動いていれば、それを使います。

あとは窓 0 で、作業したいリポジトリに移ってセッションを起動します。起動するたびにタブが 1 つ増えます。

```bash
cd ~/work/myproj
agentrun assist --agent codex --name "損失の調査"   # 対話セッション（--name は省略可）
agentrun wizard                                    # 質問に答えながら起動したいとき
```

確保ジョブがあるので、待ち行列に並ばずに、その中ですぐ起動します。quick-start を使わずに、`agentrun assist --partition <partition>` で 1 セッションずつ専用のジョブを取ることもできます。

### 3. tmux の基本操作

tmux のキーは、`Ctrl-b` を押して離してから、次のキーを押します。

| したいこと | 操作 |
| --- | --- |
| タブを切り替える | `Ctrl-b n`（次）・`Ctrl-b p`（前）・`Ctrl-b 数字`、タブのクリック |
| タブの一覧から選ぶ | `Ctrl-b w` |
| ほかの tmux のセッション（グループチャットの各モデルの画面など）へ | `Ctrl-b s` |
| tmux から抜ける（セッションは動いたまま） | `Ctrl-b d` |
| 抜けたあと・ssh し直したあとに戻る | `agentrun attach` |
| 流れた表示をさかのぼる | マウスのホイール、または `Ctrl-b [` のあと PageUp（`q` で戻る） |
| 文字を選んでコピーする | Shift を押したままドラッグ |

タブを `Ctrl-b &` で閉じると、そのセッションは止まります。ほかの操作は [tmux の操作](docs/manual/sessions.md#tmux-keys) にあります。

### 4. nvim でファイルを編集する

ファイルツリー付きの LazyVim を使うなら、ログインノードのこのリポジトリで、初回に次を実行します。そのあと `agentrun quick-start` を実行すると、`nvim` タブが開きます。

```bash
bash runtime/agentrun/setup-nvim.sh
```

`Ctrl-b w` で `nvim` タブを選びます。`i` で入力を始め、`Esc` でノーマルモードに戻り、`:w` → Enter で保存します。ファイルツリーの表示・非表示は `Space e` で切り替えます。

1 画面上 / 下へのスクロールは `Space k` / `Space j`、半画面ずつなら `Ctrl-u` / `Ctrl-d` です。tmux のタブは `Ctrl-b n`・`Ctrl-b p`・`Ctrl-b w` で操作します。ファイル検索、編集中のファイルの切り替え、終了方法は [nvim の基本操作](docs/manual/sessions.md#nvim) にあります。

## よく使うコマンド

| したいこと | コマンド |
| --- | --- |
| 作業の準備をまとめてする | `agentrun quick-start` |
| 対話セッションを始める | `agentrun assist --agent claude` |
| 指示を渡して任せる（バッチ） | `agentrun assist --submit --agent claude --repo . "指示"` |
| 質問に答えながら操作する | `agentrun wizard` |
| 前の会話の続きから再開する | `agentrun resume --list`、`agentrun resume RUN_ID` |
| 動いているセッションを見る | `agentrun ps` |
| 動いているセッションに一言伝える | `agentrun send RUN_ID "伝えたいこと"` |
| 全プロジェクトの進み具合を尋ねる | `agentrun overseer`（quick-start で起動済みなら、そのタブで尋ねる） |
| 3 つのモデルに話し合わせる | `agentrun group` |
| 全部止める・あとで全部再開する | `agentrun stop-all`・`agentrun resume-all` |
| 会話を探す・書き出す | `agentrun history list`・`agentrun history search 語`・`agentrun history export-md DIR` |
| [監査中に図表を追加する](docs/manual/orchestration.md#監査に生成物を追加する) | 親がカプセル内で `agent-delegate task-control TASK_ID reply --message '図を確認' --evidence 'results/fig_*.png'`。画像は自動で分割監査 |
| [公開文献や追加マウントを調べる](docs/manual/orchestration.md#公開文献と手元のデータを調べる) | 公開文献・PDF は `--capability literature`、手元のデータや並列編集の追加資料は `--reference PATH` |
| [委任や監査の報告を読む](docs/manual/history.md#orchestrator-の履歴) | `agentrun history report RUN_ID TASK_ID 試行番号`（1 から） |
| 別のエージェントに任せた作業を見る・止める | `agentrun delegations`・`agentrun delegations cancel RUN_ID ID` |

すべてのコマンドとオプションは [コマンドとオプションの一覧](docs/manual/commands.md) にあります。

## できること

| 機能 | 一言で | 詳しく |
| --- | --- | --- |
| まとめて準備する | `agentrun quick-start` 1 つで、確保ジョブ・tmux・監督セッション・グループチャットを用意する | [まとめて準備する](docs/manual/sessions.md#quick-start) |
| 対話セッション | 計算ノードのコンテナの中で、画面で指示しながら作業させる | [セッションを起動する](docs/manual/sessions.md) |
| バッチ実行 | 指示を渡して任せ、報告書などの成果物を残させる | [バッチで実行する](docs/manual/sessions.md#バッチで実行する) |
| tmux のタブ | 対話セッションを tmux のタブに並べる。`--name` でタブに名前を付けられる | [tmux の窓で起動する](docs/manual/sessions.md#tmux) |
| 確保ジョブ | ノードを押さえ、その中で複数のセッションを独立に動かす | [確保ジョブ](docs/manual/sessions.md#hold) |
| 資源の共有 | `agentrun hold resources` で使用量を確認し、重い処理の RAM と GPU を procwatch で予約する | [メモリと GPU の取り合いを防ぐ](docs/manual/sessions.md#shared-resources) |
| 再開 | 前の会話の続きから、同じ設定で起動し直す | [セッションを再開する](docs/manual/sessions.md#セッションを再開する) |
| 全部止める・全部再開する | 動いているセッションを記録して全部止め、あとで全部再開する。クラスタの停止の前後に | [全部止める・全部再開する](docs/manual/sessions.md#stop-all) |
| ウィザード | 質問に答えながら起動・操作する | [ウィザードで操作する](docs/manual/wizard.md) |
| 監督セッション | 全プロジェクトのセッションの記録を読んで、進み具合などに答える | [監督セッション](docs/manual/overseer.md#overseer) |
| 伝言 | 動いているセッションに外から一言伝える | [伝言を送る](docs/manual/overseer.md#messages) |
| グループチャット | あなたと 3 つのモデルで話し合い、代表が結論を返す（拡張 agent-groupchat） | [グループチャット](docs/manual/overseer.md#group-chat) |
| 相互監査 | 作業中のエージェントの成果を、別のエージェントに監査させる | [エージェント同士で監査する](docs/manual/cross-review.md) |
| 複数 CLI への自動振り分け（試験機能） | 対話の親、担当モデル、独立監査を選ぶ | [起動と設定](docs/manual/orchestration.md) |
| 作業の委任 | 作業の一部を別のエージェントに任せ、その変更を確かめてから取り込む（`agent-delegate`）。変えてよい範囲の指定、パッチの自動の相互監査、セッションを再開したあとの続きの依頼、ホストからの確認と中止（`agentrun delegations`）もできる | [作業を別のエージェントに任せる](docs/manual/delegation.md) |
| 会話履歴 | 会話を自動で保存し、一覧・検索・Obsidian への書き出しができる | [会話履歴を残す・探す](docs/manual/history.md) |
| 拡張 | agentrun の外のツール（procwatch など）を、セッションやコマンドに足す | [スキル・拡張・道具を足す](docs/manual/extending.md) |

イメージには Rust と日本語 LuaLaTeX も入っています（[Rust と日本語 LaTeX](docs/manual/extending.md#rust--日本語-lualatex)）。

## 必要なもの

- Slurm のクラスタと、計算ノードの Apptainer
- ログインノードの tmux（なければ、対話セッションは打った端末でそのまま動きます）
- 計算ノードの `python3` が 3.7 以上（監督セッションとグループチャットを使うなら 3.9 以上）

## 利用マニュアル

[docs/USER_MANUAL.md](docs/USER_MANUAL.md) が入口です。「やりたいことから探す」表から、必要な章へ進めます。

| 章 | 内容 |
| --- | --- |
| [1. 準備する](docs/manual/setup.md) | コマンドの登録、イメージのビルド、認証、使う機能に応じた設定、起動前の点検 |
| [2. セッションを起動する](docs/manual/sessions.md) | quick-start、対話、tmux の操作、バッチ、確保ジョブ、テンプレート、再開、全部止める・再開する |
| [3. ウィザードで操作する](docs/manual/wizard.md) | `agentrun wizard` の流れ |
| [4. 全体を見渡す・セッションに話しかける](docs/manual/overseer.md) | 監督セッション、伝言、グループチャット |
| [5. 作業場所と出力を確かめる](docs/manual/outputs.md) | コンテナの中の場所、実行ディレクトリ、ログ・成果物 |
| [6. 会話履歴を残す・探す](docs/manual/history.md) | 保存、検索、Obsidian への書き出し |
| [7. エージェント同士で監査する](docs/manual/cross-review.md) | 相互監査 |
| [8. 作業を別のエージェントに任せる](docs/manual/delegation.md) | 作業の委任 |
| [9. エージェントの設定を変える](docs/manual/configuration.md) | 共通の指示、フック、秘密情報 |
| [10. スキル・拡張・道具を足す](docs/manual/extending.md) | スキル、拡張、Rust と日本語 LaTeX |
| [11. 困ったとき・動作の確認](docs/manual/troubleshooting.md) | よくある問題と対処、メッセージの意味 |
| [12. コマンドとオプションの一覧](docs/manual/commands.md) | すべてのコマンドと主なオプション |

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

## 開発・運用向けの文書

今の版は **v1.0.6**（2026-12-04）です。

| 文書 | 内容 |
| --- | --- |
| [docs/HANDOVER.md](docs/HANDOVER.md) | 開発の引き継ぎ：作業のルール、テスト、実機で確かめること |
| [docs/UPGRADE_FROM_DE3FFE2.md](docs/UPGRADE_FROM_DE3FFE2.md) | 古い版（de3ffe2）から入れ替える手順 |
| [docs/RELEASE_v1.0.6.md](docs/RELEASE_v1.0.6.md) | v1.0.6：まとめて準備する（`quick-start`）、タブの名前と色、`--name`、グループチャットの窓をつなぐ |
| [docs/RELEASE_v1.0.5.md](docs/RELEASE_v1.0.5.md) | v1.0.5：全部止める・全部再開する（`stop-all`・`resume-all`）、拡張の `lifecycle` |
| [docs/RELEASE_v1.0.4.md](docs/RELEASE_v1.0.4.md) | v1.0.4：グループチャットの話し合いの形を変える機能 |
| [docs/RELEASE_v1.0.3.md](docs/RELEASE_v1.0.3.md) | v1.0.3：グループチャットの守り、返事のないターン |
| [docs/RELEASE_v1.0.2.md](docs/RELEASE_v1.0.2.md) | v1.0.2：tmux の窓で起動する |
| [docs/RELEASE_v1.0.1.md](docs/RELEASE_v1.0.1.md) | v1.0.1：v1.0.0 の不具合の修正、残る制約 |
| [docs/TMUX_WINDOWS_DESIGN.md](docs/TMUX_WINDOWS_DESIGN.md) | tmux の窓で起動するしくみの設計 |
| [docs/SESSION_MESSAGES_DESIGN.md](docs/SESSION_MESSAGES_DESIGN.md) | セッションへの伝言と端末の中継の設計 |
| [docs/GROUP_CHAT_DESIGN.md](docs/GROUP_CHAT_DESIGN.md) | グループチャットの設計 |
| [docs/CROSS_AGENT_REVIEW_DESIGN.md](docs/CROSS_AGENT_REVIEW_DESIGN.md) | 相互監査の設計 |
| [docs/DELEGATION_DESIGN.md](docs/DELEGATION_DESIGN.md) | 作業の委任の設計（Phase 1〜3 実装済み、未リリース） |
| [docs/RUNTIME_BACKPORTS.md](docs/RUNTIME_BACKPORTS.md) | 上流から取り込んだ修正の記録 |
