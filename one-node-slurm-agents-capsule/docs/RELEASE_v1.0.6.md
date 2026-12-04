# agentrun v1.0.6

ログインしたら 1 つのコマンドで作業の準備を済ませる `agentrun quick-start` と、tmux のタブを見分けやすくする変更（タブの名前と色、`--name`）を足した版です（2026-12-04）。

- 使い方は [利用マニュアルの「まとめて準備する（quick-start）」](manual/sessions.md#quick-start) と「[tmux の窓で起動する](manual/sessions.md#tmux)」にあります。tmux を使ったことがない人向けの操作の説明は「[tmux の操作](manual/sessions.md#tmux-keys)」です。
- 出るメッセージは [困ったときの v1.0.6 の節](manual/troubleshooting.md#v106-quick-start) にあります。
- 一つ前の版は [v1.0.5](RELEASE_v1.0.5.md) です。

## 足したこと

| コマンド・機能 | 内容 |
| --- | --- |
| `agentrun quick-start` | 確保ジョブ（今あるものを使うか、作って動き始めるまで待つ）、tmux のセッション `agentrun`、監督セッションの窓（既定は claude で、前回の会話の続き）、グループチャット（拡張を登録しているとき。前回の続き）をまとめて用意し、窓 0（`shell`）に入る。もう一度実行しても、足りないものだけを用意する。`--partition`・`--time`・`--overseer AGENT`・`--no-overseer`・`--group`・`--no-group`・`--new`・`--continue`・`--save`・`--save-only`・`--yes`・`--no-attach`。既定は `~/.agentrun/quick-start.json` |
| タブの名前 | 「リポジトリのフォルダ名·エージェント」（例：`sim-a·codex`）、監督セッションは `監督·claude`、グループチャットは `group·chat`。フォルダ名が同じ別のリポジトリは `exp2/sim·codex` のように親フォルダも付ける。日本語などの文字もそのまま出す（v1.0.5 までは `sim-a-codex`・`overseer-claude` で、英数字以外は `_` になった） |
| タブの色 | 監督セッションのタブは黄色、グループチャットのタブは水色（`agentrun` の tmux のその窓だけの設定。`~/.tmux.conf` は変えない） |
| `--name TEXT` | `assist`（`--submit` も）・`overseer`・`resume`・`overseer resume` で、セッションに名前を付ける。タブはフォルダ名の代わりにその名前になり（`損失の調査·codex`、`監督·損失の調査`）、会話履歴の名前（`history rename` と同じ）と `agentrun ps` にも出る。再開では前の名前を引き継ぎ、`--name ''` で外す。60 文字まで。テンプレートには保存しない |
| グループチャットの窓をつなぐ | `agentrun group start --link`・`group resume --link` は、チャットの窓を `agentrun` の tmux にもつなぐ（`tmux link-window`。同じ 1 つの窓を 2 つのセッションに並べるので、コピーではない）。`group resume --or-start` は、グループがなければ新しく始める。`group stop` は、つないだ窓も閉じる |
| `agentrun ps`・`agentrun tmux status` | 窓ごとに、そのリポジトリのフルパスを出す。名前を付けたセッションには `名前: …` も出す |

- ウィザード：最初のメニューの最後に「作業を始める（quick-start）」（拡張のコマンドがなければ 4 番目、あれば 5 番目。前からある項目の番号は変わらない）。対話セッションを起動・再開するたびに「セッションの名前（空なら付けない）」と尋ねる（空のままでよい。再開では今の名前が入っていて、Enter でそのまま）。新しい監督セッションでも尋ねる。
- 利用マニュアル：「[tmux の操作](manual/sessions.md#tmux-keys)」（キーの表、抜ける・戻る、画面をさかのぼる、文字を選ぶ、タブを閉じる、二重の tmux）、「[タブの見方](manual/sessions.md#tab-names)」、「[グループチャットのタブ（つないだ窓）](manual/sessions.md#linked-window)」を足した。準備の章に「[使う機能に応じた設定](manual/setup.md#使う機能に応じた設定)」、入れ替えの手順に「[3-11. 新しい機能を使えるようにする](UPGRADE_FROM_DE3FFE2.md#3-11-新しい機能を使えるようにする)」を足した。

## 注意

- **タブの名前が変わります**。tmux のタブの名前を手がかりにした自分のスクリプト（`tmux select-window -t agentrun:sim-a-codex` など）があれば直してください。agentrun 自身は、タブの名前ではなく窓の印（`@agentrun_run`）でセッションを見分けます。
- quick-start の監督セッションとグループチャットには、共有フォルダ（`agentrun shared set DIR`）が必要です。設定していないと、この 2 つは理由を表示して飛ばします。
- quick-start が続きから始める監督セッションは、共有フォルダの作業フォルダの、同じエージェントのいちばん新しい監督セッションのうち、再開できる会話が保存されているものです（グループチャットのモデルは除きます。すぐに終えて会話が残らなかった run は飛ばし、1 つもなければ新しく始めます）。別の会話を続けたいときは `agentrun overseer resume RUN` を使います。
- 前回の監督セッションが「まだ動いている」かは、Slurm に尋ねて決めます（そのステップかジョブが動いているか）。ログインノードの再起動などで後片付けをしないまま終わった run は、動いているとは見なしません。
- グループチャットがもう動いているときは、`--new`（や保存した「新しく始める」）でも、もう 1 つは始めません。動いているグループのチャットの窓をつないでいなければ、`agentrun group resume --link` でつなげます。
- quick-start は、`agentrun tmux off` にしていても tmux のセッション `agentrun` を作ります（`hold resume` と同じ）。
- 名前は `~/.agentrun/run-names.json`（本人だけが読める）に記録します。run のフォルダには書きません（コンテナから書けるため）。`--name ''` で外したときは、会話履歴の名前も、`history rename` で自分で付け直していなければ外します。
- `agentrun group resume` を `--link` なしで動いているグループに実行したときの答えは、前と同じです（「まだ動いています」と出して終了コード 1。窓もつなぎません）。
- 名前は、run のフォルダが終わりに `<run ID>_<題>` に改名されても（`run_title.txt`）、元のフォルダの名前で引き当てます。`/clear` のあとの会話を再開して `--name` を付けたときは、履歴のその会話（`ID~2` など）の名前になります。`-` で始まる名前も使えます。
- つないだグループチャットのタブを `Ctrl-b &` で閉じると、窓そのものが消え、司会と入力欄が止まります。グループは `agentrun group stop` で閉じてください。

## 変わった内部

- 新しいモジュール `runtime/agentrun/quick_start.py`（`agentrun quick-start`）と `runtime/agentrun/run_names.py`（名前の整え方と、`~/.agentrun/run-names.json`・会話履歴の名前への記録）。どちらもログインノードで動き、Python 3.7 でも動く。
- `tmux_windows.py`：`window_label`（タブの名前の付け方）、`set_kind`（窓の印 `@agentrun_kind`・`@agentrun_repo` と色）、`window_repos`。`windows()` は窓ごとのリポジトリも返す。
- `hold.py`：`hold resume`・`resume-all` の窓の名前を、ふつうに起動したときと同じ付け方にした（記録した名前、監督セッション、同じフォルダ名の見分け）。窓の起動スクリプトのファイル名は、窓の名前とは別に英数字だけで作る。
- `overseer_shared.py`：共有フォルダの用意を `prepare_folder` に分けた（動きは同じ）。
- agent-groupchat：`launch.py` に `link_chat`（チャットの窓を `agentrun` につなぐ）と、印 `@agentrun_group_window` でチャットの窓を探して閉じる部分。`stop` と `forget_session` が、つないだ窓も閉じる。`group.json` に `link`（つないだかどうか）を足した。v1.0.5 の agent-groupchat は、このキーを使わない。
- `docs/images/screens.py`：タブの名前を `window_label` で付けるようにし、README の図（`docs/images/tmux-windows.svg`）を新しい名前と色で作り直した。
- テスト：本体は `tests/test_v106_names.py`・`tests/test_v106_quick_start.py` など（705 件）、agent-groupchat は `tests/test_v106_link.py`（168 件）。

## v1.0.5 から入れ替える

1. `git pull --ff-only`（または `git checkout v1.0.6`）。イメージの作り直しと `install.sh` は要りません。
2. 動いているセッション・確保ジョブ・グループチャットは、そのまま動き続けます。今あるタブの名前は変わらず、次に開くタブから新しい名前になります。
3. 動いているグループチャットを `agentrun` の tmux につなぐなら、`agentrun group resume --link`（動いているグループなら、つなぐだけ）か `agentrun quick-start` です。
4. 戻すときは `git checkout v1.0.5` です。`~/.agentrun/quick-start.json`・`run-names.json` は残っても害はありません（v1.0.5 は読みません）。つないだチャットの窓があるグループは、戻す前に `agentrun group stop` で止めてください（v1.0.5 の `group stop` は、つないだ窓を閉じません）。

## 残る制約

- 実際のクラスタではまだ動かしていません。単体テスト（自前の tmux サーバーと偽の Slurm）で確かめました。Docker の疑似クラスタのテストは足していません。
- 確保ジョブが動き始めるのを待つ間に Ctrl+C して「取り消さない」と答えると、確保ジョブは待ち行列に残ります。動き始めてから、もう一度 `agentrun quick-start` を実行してください。
- quick-start で新しく起動する監督セッションには、名前を付けられません（あとで `agentrun overseer resume RUN --name …` で付けられます）。
