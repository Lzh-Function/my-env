# agentrun 利用マニュアル

`agentrun` は、Claude Code・Codex・Antigravity（`agy`）を、Slurm の計算ノードの Apptainer コンテナの中で動かすためのコマンドです。3 つのエージェントは同じ扱いで、どれでも同じ機能を使えます。エージェントを省略すると Claude Code を使います。

Slurm のない 1 台のマシン（家の WSL など）でも、同じように使えます（[ローカル版](manual/local.md)）。

このページは入口です。まず「[はじめての方へ](#はじめての方へ)」で最初のセッションまで進み、あとは「[やりたいことから探す](#やりたいことから探す)」から必要な章を開いてください。

## 言葉の使い方

| 言葉 | 意味 |
| --- | --- |
| 投入元ホスト（ログインノード） | `agentrun` を実行して、ジョブを投入するマシン |
| 計算ノード | ジョブが実際に動くマシン。エージェントはここのコンテナの中で作業する |
| 実行（run） | 起動から終了までの 1 回の作業。記録は `.agent-runs/<run_id>/`（実行ディレクトリ）に残る |
| 対話セッション | あなたが画面で指示しながら進める実行（`agentrun assist`） |
| バッチ実行 | 指示を渡して任せきりにする実行（`agentrun assist --submit` など） |
| 確保ジョブ | 計算ノードを押さえておき、その中で複数のセッションを動かすためのジョブ（`agentrun hold`） |
| 起動方法（backend） | Slurm 版（計算ノードに起動）か、ローカル版（このマシンで起動）。`sbatch` があれば Slurm 版になる（`agentrun backend`） |

## はじめての方へ

1. **コマンドを登録する**：リポジトリのルートで `./install.sh --apply`。→ [準備する](manual/setup.md#コマンドの登録)
2. **コンテナイメージを作る**（初回だけ）：`srun --partition <partition> runtime/apptainer/build-images.sh --run`。→ [イメージのビルド](manual/setup.md#コンテナイメージのビルド初回必須)
3. **ログインする**：`agentrun auth login --agent claude`（codex・antigravity も同様）。→ [認証](manual/setup.md#認証情報の登録と最初の実行)
4. **点検する**：`agentrun doctor --agent claude`。→ [実行前の確認](manual/setup.md#実行前の確認)
5. **起動する**：作業したいリポジトリで `agentrun assist`、または質問に答えながら進める `agentrun wizard`。→ [対話しながら作業する](manual/sessions.md#対話しながら作業する)・[ウィザード](manual/wizard.md)

迷ったら `agentrun wizard` を使ってください。ほとんどの機能をメニューから選べ、実行する CLI コマンドも表示されます。

## やりたいことから探す

| やりたいこと | コマンドの例 | 読む場所 |
| --- | --- | --- |
| 画面で指示しながら作業させる | `agentrun assist --agent codex` | [対話しながら作業する](manual/sessions.md#対話しながら作業する) |
| 指示を渡して任せる | `agentrun assist --submit "…"` | [バッチで実行する](manual/sessions.md#バッチで実行する) |
| ノードを押さえて、複数のセッションを並べる | `agentrun hold start` | [確保ジョブ](manual/sessions.md#hold) |
| 動いているジョブの中でもう 1 つ起動する | `agentrun assist --overlap JOBID` | [ジョブに重ねて起動する](manual/sessions.md#overlap) |
| 前の会話の続きから始める | `agentrun resume` | [セッションの再開](manual/sessions.md#セッションの再開と入力補完) |
| ホストで直接 claude・codex・agy と話した会話を続ける | `agentrun resume --host` | [ホストで直接使った会話を続ける](manual/sessions.md#host-conversations) |
| 再開で確認を求められた・再開を断られた | `agentrun resume RUN_ID` | [セッションを再開する](manual/sessions.md#セッションを再開する) |
| 同じ設定で何度も起動する | `agentrun template` | [起動設定のテンプレート](manual/sessions.md#起動設定のテンプレート) |
| 今動いているものを見る | `agentrun ps` | [状態・ログ・成果物の確認](manual/outputs.md#状態ログ成果物の確認) |
| ほかの run の報告書をエージェントに読ませる・コンテナから何が見えるか知る | `/workspace/.agent-runs/<run_id>/artifacts/` | [コンテナの中から変えられないもの](manual/outputs.md#コンテナから変えられないもの) |
| 全プロジェクトの進み具合を聞く | `agentrun overseer` | [監督セッション](manual/overseer.md#overseer) |
| 動いているセッションに一言伝える | `agentrun send RUN "…"` | [伝言を送る](manual/overseer.md#messages) |
| 3 つのモデルに話し合わせる | `agentrun group` | [グループチャット](manual/overseer.md#group-chat) |
| 作業を別のエージェントに監査させる | （エージェントに「codex に監査して」と頼む） | [相互監査](manual/cross-review.md) |
| 過去の会話を探す・書き出す | `agentrun history` | [会話履歴](manual/history.md) |
| エージェントの設定や共通の指示を変える | `agentrun sync-claude` など | [エージェントの設定を変える](manual/configuration.md) |
| API トークンや GitHub を使わせる | `secrets/.env`・`secrets/gh.env` | [外部サービスの認証情報](manual/configuration.md#外部サービスの認証情報) |
| スキルや外部ツールを足す | `agentrun skill-install`・`agentrun extension add` | [スキル・拡張](manual/extending.md) |
| Slurm のないマシンで使う | `agentrun backend local` | [ローカル版](manual/local.md) |
| 動いているセッションを止める | `agentrun stop RUN` | [ローカル版](manual/local.md#実行中のセッションを見る止める)・[確保ジョブ](manual/sessions.md#hold) |
| うまく動かない | `agentrun doctor` | [困ったとき](manual/troubleshooting.md) |
| コマンドとオプションを一覧で見る | `agentrun --help` | [コマンド一覧](manual/commands.md) |

## 章の一覧

| 章 | 内容 |
| --- | --- |
| [1. 準備する](manual/setup.md) | コマンドの登録、イメージのビルド、認証、起動前の点検、登録の削除 |
| [2. セッションを起動する](manual/sessions.md) | 対話・バッチ・確保ジョブ・ジョブへの相乗り・テンプレート・目標ファイル・実験・再開 |
| [3. ウィザードで操作する](manual/wizard.md) | `agentrun wizard` の流れ、その他の機能、入力と取り消し |
| [4. 全体を見渡す・セッションに話しかける](manual/overseer.md) | 監督セッション、伝言、グループチャット |
| [5. 作業場所と出力を確かめる](manual/outputs.md) | `/workspace`・`/runs` などの場所、コンテナの中から変えられないもの、実行ディレクトリ、状態・ログ・成果物 |
| [6. 会話履歴を残す・探す](manual/history.md) | 保存のタイミングと場所、セッションログ、検索、Obsidian への書き出し |
| [7. エージェント同士で監査する](manual/cross-review.md) | 監査の依頼、質疑応答、再監査、設定 |
| [8. エージェントの設定を変える](manual/configuration.md) | エージェントごとの設定、共通の指示、フック、秘密情報、GitHub の仲介 |
| [9. スキル・拡張・道具を足す](manual/extending.md) | スキル、拡張、Rust と日本語 LaTeX |
| [10. 困ったとき・動作の確認](manual/troubleshooting.md) | よくある問題と対処、agentrun が守っていること、試験 |
| [11. コマンドとオプションの一覧](manual/commands.md) | すべてのコマンドと主なオプション |
| [12. Slurm のないマシンで使う（ローカル版）](manual/local.md) | 起動方法の選び方、準備、Slurm 版との違い、止め方、GPU |

## 関連する文書

- [README](../README.md)：リポジトリの構成と概要
- [HANDOVER.md](HANDOVER.md)：開発の引き継ぎ（開発する人向け）
- [MIGRATION_FROM_V1.md](MIGRATION_FROM_V1.md)：v1.0.0（旧フォルダ名 `one-node-slurm-agents-capsule`）からの乗り換え
- 設計：[コンテナから書ける場所とホストの信頼の境界](TRUST_BOUNDARY_DESIGN.md)・[相互監査](CROSS_AGENT_REVIEW_DESIGN.md)・[セッションへの伝言](SESSION_MESSAGES_DESIGN.md)・[グループチャット](GROUP_CHAT_DESIGN.md)・[ローカル版](LOCAL_BACKEND_DESIGN.md)・[上流から取り込んだ修正](RUNTIME_BACKPORTS.md)
