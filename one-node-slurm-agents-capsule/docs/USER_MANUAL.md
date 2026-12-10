# agentrun 利用マニュアル

`agentrun` は、オンプレミスクラスターで、Claude Code・Codex・Antigravity（`agy`）を Slurm の計算ノード上の Apptainer コンテナで動かすためのコマンドです。3 つのエージェントは同じ扱いで、どれでも同じ機能を使えます。エージェントを省略すると Claude Code を使います。

この版は **v1.0.6** です（[リリースノート](RELEASE_v1.0.6.md)。一つ前は [v1.0.5](RELEASE_v1.0.5.md)）。de3ffe2 から入れ替える人は、先に[入れ替えの手順](UPGRADE_FROM_DE3FFE2.md)を読んでください。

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

## はじめての方へ

1. **コマンドを登録する**：リポジトリのルートで `./install.sh --apply`。→ [準備する](manual/setup.md#コマンドの登録)
2. **コンテナイメージを作る**（初回だけ）：`srun --partition <partition> runtime/apptainer/build-images.sh --run`。→ [イメージのビルド](manual/setup.md#コンテナイメージのビルド初回必須)
3. **ログインする**：`agentrun auth login --agent claude`（codex・antigravity も同様）。→ [認証](manual/setup.md#認証情報の登録と最初の実行)
4. **点検する**：`agentrun doctor --agent claude`。→ [実行前の確認](manual/setup.md#実行前の確認)
5. **起動する**：作業したいリポジトリで `agentrun assist`、または質問に答えながら進める `agentrun wizard`。→ [対話しながら作業する](manual/sessions.md#対話しながら作業する)・[ウィザード](manual/wizard.md)
6. **次からは**：ログインしたら `agentrun quick-start` で、確保ジョブ・tmux・監督セッション（共有フォルダを設定していれば）をまとめて用意できます。tmux を使ったことがなければ、先に [tmux の操作](manual/sessions.md#tmux-keys) を読んでください。→ [まとめて準備する](manual/sessions.md#quick-start)

迷ったら `agentrun wizard` を使ってください。ほとんどの機能をメニューから選べ、実行する CLI コマンドも表示されます。

## やりたいことから探す

| やりたいこと | コマンドの例 | 読む場所 |
| --- | --- | --- |
| ログインしたら作業の準備をまとめて済ませる | `agentrun quick-start` | [まとめて準備する](manual/sessions.md#quick-start) |
| 画面で指示しながら作業させる | `agentrun assist --agent codex` | [対話しながら作業する](manual/sessions.md#対話しながら作業する) |
| 指示を渡して任せる | `agentrun assist --submit "…"` | [バッチで実行する](manual/sessions.md#バッチで実行する) |
| ノードを押さえて、複数のセッションを並べる | `agentrun hold start` | [確保ジョブ](manual/sessions.md#hold) |
| セッションを一括で止め、あとで一括で再開する | `agentrun stop-all`・`agentrun resume-all` | [全部止める・全部再開する](manual/sessions.md#stop-all) |
| セッションをタブで並べる・ssh し直して戻る | `agentrun attach`・`agentrun tmux` | [tmux の窓で起動する](manual/sessions.md#tmux) |
| tmux のキー操作を知る（タブの切り替え、抜ける、さかのぼって読む） | `Ctrl-b n`・`Ctrl-b d` など | [tmux の操作](manual/sessions.md#tmux-keys)・[タブの見方](manual/sessions.md#tab-names) |
| セッションに名前を付ける（タブと会話履歴の名前） | `agentrun assist --name '損失の調査'` | [tmux の窓で起動する](manual/sessions.md#tmux) |
| 動いているジョブの中でもう 1 つ起動する | `agentrun assist --overlap JOBID` | [ジョブに重ねて起動する](manual/sessions.md#overlap) |
| 前の会話の続きから始める | `agentrun resume` | [セッションの再開](manual/sessions.md#セッションの再開と入力補完) |
| 同じ設定で何度も起動する | `agentrun template` | [起動設定のテンプレート](manual/sessions.md#起動設定のテンプレート) |
| 今動いているものを見る | `agentrun ps` | [状態・ログ・成果物の確認](manual/outputs.md#状態ログ成果物の確認) |
| 全プロジェクトの進み具合を聞く | `agentrun overseer` | [監督セッション](manual/overseer.md#overseer) |
| 動いているセッションに一言伝える | `agentrun send RUN "…"` | [伝言を送る](manual/overseer.md#messages) |
| 3 つのモデルに話し合わせる | `agentrun group` | [グループチャット](manual/overseer.md#group-chat) |
| 作業を別のエージェントに監査させる | （エージェントに「codex に監査して」と頼む） | [相互監査](manual/cross-review.md) |
| 作業の一部を別のエージェントに任せる | （エージェントに「この作業を codex に任せて」と頼む） | [作業を別のエージェントに任せる](manual/delegation.md) |
| 任せた作業をホストから見る・止める | `agentrun delegations`・`agentrun delegations cancel RUN ID` | [ホストから見る・止める](manual/delegation.md#ホストから見る止める) |
| 過去の会話を探す・書き出す | `agentrun history` | [会話履歴](manual/history.md) |
| エージェントの設定や共通の指示を変える | `agentrun sync-claude` など | [エージェントの設定を変える](manual/configuration.md) |
| API トークンや GitHub を使わせる | `secrets/.env`・`secrets/gh.env` | [外部サービスの認証情報](manual/configuration.md#外部サービスの認証情報) |
| スキルや外部ツールを足す | `agentrun skill-install`・`agentrun extension add` | [スキル・拡張](manual/extending.md) |
| うまく動かない | `agentrun doctor` | [困ったとき](manual/troubleshooting.md) |
| 新しく出たエラーの意味を知る | （「…は、準備したあとで書き換えられています」など） | [v1.0.1 から出るメッセージ](manual/troubleshooting.md#v101-から出るメッセージ) |
| コンテナの中から見えるもの・変えられないものを知る | — | [コンテナの中から変えられないもの](manual/outputs.md#コンテナの中から変えられないもの) |
| 古い版（de3ffe2）から入れ替える | `git pull --ff-only` | [de3ffe2 から v1.0.6 に入れ替える](UPGRADE_FROM_DE3FFE2.md) |
| この版で変わったことを知る | — | [v1.0.6 のリリースノート](RELEASE_v1.0.6.md)・[v1.0.5](RELEASE_v1.0.5.md)・[v1.0.4](RELEASE_v1.0.4.md)・[v1.0.3](RELEASE_v1.0.3.md)・[v1.0.2](RELEASE_v1.0.2.md)・[v1.0.1](RELEASE_v1.0.1.md) |
| コマンドとオプションを一覧で見る | `agentrun --help` | [コマンド一覧](manual/commands.md) |

## 章の一覧

| 章 | 内容 |
| --- | --- |
| [1. 準備する](manual/setup.md) | コマンドの登録、イメージのビルド、認証、起動前の点検、登録の削除 |
| [2. セッションを起動する](manual/sessions.md) | まとめて準備する（quick-start）・対話・tmux の操作・バッチ・確保ジョブ・ジョブへの相乗り・テンプレート・目標ファイル・実験・再開 |
| [3. ウィザードで操作する](manual/wizard.md) | `agentrun wizard` の流れ、その他の機能、入力と取り消し |
| [4. 全体を見渡す・セッションに話しかける](manual/overseer.md) | 監督セッション、伝言、グループチャット |
| [5. 作業場所と出力を確かめる](manual/outputs.md) | `/workspace`・`/runs` などの場所、実行ディレクトリ、コンテナの中から変えられないもの、状態・ログ・成果物 |
| [6. 会話履歴を残す・探す](manual/history.md) | 保存のタイミングと場所、セッションログ、検索、Obsidian への書き出し |
| [7. エージェント同士で監査する](manual/cross-review.md) | 監査の依頼、質疑応答、再監査、設定 |
| [8. 作業を別のエージェントに任せる](manual/delegation.md) | 委任の頼み方、作業させる場所と範囲（`in_place`・`paths` など）、結果の確かめ方と反映、自動の相互監査、状態、前の委任の続き、ホストから見る・止める、委任先ができないこと、セキュリティの境界ではないこと |
| [9. エージェントの設定を変える](manual/configuration.md) | エージェントごとの設定、共通の指示、フック、秘密情報、GitHub の仲介 |
| [10. スキル・拡張・道具を足す](manual/extending.md) | スキル、拡張、Rust と日本語 LaTeX |
| [11. 困ったとき・動作の確認](manual/troubleshooting.md) | よくある問題と対処、v1.0.1 から出るメッセージ（v1.0.6 の quick-start・タブの名前まで）、agentrun が守っていること、試験 |
| [12. コマンドとオプションの一覧](manual/commands.md) | すべてのコマンドと主なオプション |

## 関連する文書

- [README](../README.md)：リポジトリの構成と概要
- [HANDOVER.md](HANDOVER.md)：開発の引き継ぎ（開発する人向け）
- [RELEASE_v1.0.1.md](RELEASE_v1.0.1.md)：v1.0.1 で直したこと、変わる動作、残る制約
- [RELEASE_v1.0.6.md](RELEASE_v1.0.6.md)：v1.0.6 で足したこと（quick-start、タブの名前と色、`--name`）
- [UPGRADE_FROM_DE3FFE2.md](UPGRADE_FROM_DE3FFE2.md)：de3ffe2 から v1.0.6 に入れ替える手順
- 設計：[相互監査](CROSS_AGENT_REVIEW_DESIGN.md)・[作業の委任](DELEGATION_DESIGN.md)・[セッションへの伝言](SESSION_MESSAGES_DESIGN.md)・[グループチャット](GROUP_CHAT_DESIGN.md)・[上流から取り込んだ修正](RUNTIME_BACKPORTS.md)
