# agent-procwatch

コーディングエージェント（Claude Code・Codex・Antigravity）や人が、学習・評価・ビルドのような長時間のプロセスを起動して見守るための小さなツールです。コマンド名は `procwatch` です。

エージェントに長時間のプロセスを任せると、次のことが起きがちです。

- `nohup … &` で起動したあと、どのログや pid を見ればよいかを推測で決め、古いログや別のプロセスを見てしまう。
- 終わったかどうかをログの見た目で判断し、異常終了を見落とす。
- `sleep` と `tail` を繰り返して待つうちに、ツールの時間制限で打ち切られる。
- 人が見ていない実行では、プロセスが動いている最中にエージェントが作業を終えてしまう。

procwatch は、起動したプロセスの pid・ログ・開始時刻・終了コードを記録します。エージェントは推測せずに、記録から状態と結果を読めます。フックを入れれば、記録の残らないバックグラウンド起動を拒み、procwatch を使うよう案内できます。

## 導入

```bash
./install.sh            # uv tool で procwatch コマンドを入れる（編集はそのまま反映）
./install.sh --remove   # 外す
```

入れなくても `bin/procwatch` をそのまま実行できます。Python 3.10 以上の標準ライブラリだけで動きます。

## 使い方

```bash
procwatch start train -- python train.py --epochs 50   # 切り離して起動し、記録する
procwatch run -- pytest -q         # 前面で実行。100 秒を過ぎても動いていたら、止めずに記録へ引き継ぐ
procwatch list                     # 記録したプロセスの一覧（実行中・終了・行方不明）
procwatch status train             # 詳しい状態とログの最後の 10 行
procwatch tail train -n 50         # ログの最後
procwatch wait train --timeout 540 # 終わるまで待つ（時間切れなら終了コード 124。もう一度実行して待ち続ける）
procwatch stop train               # プロセスグループごと止める（10 秒で終わらなければ SIGKILL）
```

- `run` は、どのくらいかかるか分からないコマンド向けです。出力をそのまま表示し、終われば元のコマンドの終了コードで戻ります。`--detach-after`（既定 100 秒、`PROCWATCH_DETACH_AFTER`）を過ぎても動いていれば、プロセスは止めずに記録に引き継ぎ、名前を表示して終了コード 124 で戻ります。名前は `--name` で付けるか、コマンドから自動で作ります（`eval-153012` など）。ツールの時間制限で打ち切られる前に手を離せます。
- 名前（`train` など）は自分で付けます。英数字と `.` `_` `-` の 64 文字までです。
- コマンドは、起動したときのフォルダで動きます。パイプや `&&` を使うときは `bash -c '…'` で包みます。
- 出力は記録フォルダの `NAME.log` に書きます。`--log FILE` で変えられます。
- 実行中の名前は使えません。終わった名前を使い直すと、前の記録とログは `old/` に移します。
- 状態は次のどれかです。
  - **実行中**
  - **終了（exit N）**
  - **シグナル N で停止**
  - **行方不明**：終了の記録がないまま、プロセスが見つかりません。ノードごと止まった場合などです。
  - **別のマシンで開始**：記録フォルダを共有していて、別のマシンで起動したものです。

### agentrun の確保ジョブで RAM・GPU を予約する

資源監視に対応した確保ジョブでは、Orchestrator の親や通常の worker は `agent-resources` で空きを確認し、重いコマンドを起動する前に必要量を宣言します。オプションは `--` の前に置きます。Orchestrator の委任先は実装と短い確認を行い、長時間の処理は実行コマンドと出力先を `parent_runs` に書いて親に戻します。

```bash
procwatch start train --ram 8G --gpu auto -- python train.py
procwatch run --name evaluate --ram 2G --gpu 0 -- python evaluate.py
procwatch start bounded --ram-limit 4G -- python preprocess.py
```

- `--ram` はプロセス群のピーク RAM を予約します。正の整数に `K`・`M`・`G`・`T` を付けます（1024 倍ずつ）。宣言を超えても、この指定だけでコマンドを停止することはありません。
- `--gpu auto` は利用可能な GPU 1 枚を予約します。`--gpu 0` のように、起動元から見える CUDA の 0 始まりの番号でも指定できます。選んだ 1 枚を今回のコマンドにだけ公開します。
- `--ram-limit` は RAM 予約に加えて、このコマンドを上限超過時に停止します。エージェントは利用者が停止を明示的に求めた場合のみ使います。`--ram` との併用はできません。同じセッション・プロセスグループに属するプロセスの PSS（共有ページを按分した常駐メモリ）を約 1 秒間隔で確認し、超過するとそのグループに SIGTERM、1 秒後も残るプロセスに SIGKILL を送ります。ログと記録に超過を残します。SIGTERM を処理したコマンドが 0 を返しても、procwatch は 125 で終了を報告し、元のコードは `command_exit_code` に残します。Linux の `/proc` が必要です。計測間の急増、`smaps_rollup` を読めないプロセス、別グループへ離脱した子は見逃すことがあります。
- `--ram` または `--ram-limit` の指定時は、監督プロセスが約 5 秒ごとにそのグループの匿名メモリ使用量（`Pss_Anon` の合計バイト数）だけを確保ジョブに報告します。すでに使用中の RAM と未使用の予約枠を区別するためです。計測や送信の失敗でコマンドを止めることはありません。
- 予約は起動からコマンド終了まで監督プロセスが保持します。`run` が 124 を返したあとも維持されます。予約できない場合は以前の記録とログを残して起動を見送ります。予約は対応するセッション間の調整用であり、Slurm の割り当て量は増えません。
- 資源指定を省いても、対応する確保ジョブでは起動前に RAM の余裕を確認します。圧迫時は同時数やバッチサイズを減らし、見積もりを見直してください。確認用の `status`・`tail`・`stop` は予約不要です。単独での利用や古い環境では、指定を省くと従来どおりに動きます。予約機能のない環境で明示指定があれば起動前にエラーを返します。

### 記録の場所

`PROCWATCH_DIR` があればそこを、なければ `~/.local/state/agent-procwatch`（`XDG_STATE_HOME` に従います）を使います。1 プロセス 1 ファイルの JSON です。

### 仕組み

- `start` は小さな監督プロセスを切り離して起動し、監督プロセスがコマンドを子として動かします。子が終わると、監督プロセスが終了コード（またはシグナル）と終了時刻を書き込みます。エージェントのツール呼び出しが終わっても、プロセスは止まりません。
- 動いているかどうかは `/proc` の pid と開始時刻で確かめます。pid が別のプロセスに再利用されても、取り違えません。
- `stop` や監督プロセスへの SIGTERM は、子のプロセスグループ全体に送ります。

## エージェントに使わせる

```bash
procwatch prompt
```

エージェント向けの使い方（英語）を表示します。`AGENTS.md`・`CLAUDE.md`・`GEMINI.md` などの共通ルールに貼ってください。ルールファイルに書いておけば、`/clear` や会話の要約のあとも効き続けます。対話セッションでは、プロセスを起動したら名前を伝えて会話を返し、頼まれたときに確認するよう書いてあります。

### バックグラウンド起動を拒む（PreToolUse フック）

`procwatch hook pretool` は、エージェントがコマンドを実行する前に呼ばれ、記録の残らないバックグラウンド起動を拒みます。

- コマンドは、シェルと同じように分けて読みます。コマンドとして実行される位置の語は、引用やバックスラッシュを外した名前で判断します（`"tmux" new -d`、`'bash' -c 'a &'`、`\nohup`、`env`・`nice`・`timeout`・`command`・`exec` の後ろの `"nohup"` も拒みます）。
- 拒むもの：`nohup`、`setsid`、`disown`、末尾の `&`（数字のすぐ後ろの `sleep 600&` も）、`tmux new -d`・`tmux new -ds`、`screen -dm`、Claude Code の `run_in_background`（すべてが procwatch のコマンドのときだけ許します）。`bash -c`・`sh -c`・`eval` の中の `&` も見ます。procwatch 自身をバックグラウンドで動かす `procwatch start NAME -- cmd &` も拒みます。
- 拒まないもの：`2>&1`、`&>`、`&&`、`|&`、引用符の中の `&`、後ろに単独の `wait` コマンドがある `&`（`cmd & procwatch wait x` のように `wait` の語があるだけでは免除しません）、procwatch 自身のコマンド（同じ行のほかのコマンドは見ます。`procwatch list; nohup x &` は拒みます）、`procwatch start NAME -- bash -c 'a &'`、引数に引用付きで書いた語（`echo "nohup"`、`grep 'tmux new -d' f`）。
- 引用のない `grep nohup file` のような語は、これまでどおり拒みます。
- `cat <<'EOF'` や `<<-` で渡す本文には、表の列区切りの `&` やコマンド例を書けます。本文にある `wait` は外側のジョブを待つ命令には数えません。区切りを引用しないときは本文中の `$(...)` などのコマンド置換も調べます。`bash <<'EOF'` や `cat <<'EOF' | sh` のようにシェルが実行する本文と、区切りの後に続くコマンドも検査します。
- 拒むときは、`procwatch start` と `procwatch run` を案内します。
- `PROCWATCH_GUARD=off` で無効になります。対話セッションでも入れて構いません。
- 前面で長く走るコマンド（`python train.py` を普通に実行するなど）は、実行前には見分けられないので拒みません。そのためにエージェント向けの使い方で `procwatch run` を勧めています。

### 人が見ていない実行では、終わるまで待たせる（Stop フック）

`claude -p` や `codex exec` のように人が見ていない実行では、プロセスが動いている間にエージェントが作業を終えてしまうことがあります。Stop フックを入れると、それを防げます。

```bash
procwatch hooks show            # 3 種の CLI それぞれの設定例
procwatch hooks show claude     # 1 つだけ
```

- フックは `procwatch hook stop --on-stop block` です。`--on-stop` を省くと、環境変数 `PROCWATCH_ON_STOP`（`block` か `off`）に従います。どちらもなければ何もしません。
- **実行中のプロセスがある**と、エージェントの終了を止めて「`procwatch wait NAME --timeout 540` で待ってから続けよ」と返します。
- **終わったのに結果を見ていない**プロセス（`wait`・`status`・`tail` で見ていないもの）があると、1 回だけ確認を促します。
- 対象は、エージェントの作業フォルダの中で起動したプロセスです。`PROCWATCH_SCOPE=all` にすると、記録フォルダのすべてが対象になります。
- 対話で使うセッションには入れないでください。プロセスが終わるまで返答が返ってこなくなります。
- 入力も出力も、各 CLI の形式（Claude Code と Codex は `{"decision": "block"}`、Antigravity は `{"decision": "continue"}`）で扱います。フックが壊れた記録などで失敗しても、エージェントは止めません。

## agentrun で使う

agentrun の拡張として登録できます（定義は `agentrun-extension.json`）。

```bash
agentrun extension add ~/workspace/my-env/agent-procwatch
agentrun extension remove agent-procwatch   # 外す
```

登録すると、次に起動するセッションから、次のようになります。

- コンテナに `/opt/agentrun-extensions/agent-procwatch` として読み取り専用でマウントし、`procwatch` を `PATH` に足します。
- 記録フォルダは run の `live/processes` です（`PROCWATCH_DIR=/runs/live/processes`、`PROCWATCH_SCOPE=all`）。
- エージェントの共通ルール（`~/.claude/CLAUDE.md` など）の run 用の写しに、エージェント向けの使い方を足します。
- 3 種のエージェントに PreToolUse フック（バックグラウンド起動を拒む）と Stop フックを入れます。procwatch の Stop フックが終了まで待たせるのは一括実行だけです（`PROCWATCH_ON_STOP=block`）。
- 対話中の親は独立した作業がなくなったら応答を終えて通知を待ちます。通知経路が正常なら変化のない間に親モデルを定期的に呼び出しません。自動復帰が使えない場合には `agent-delegate wait-any --timeout 300` を単独で前面実行できます。Claude Code、Codex、agy ともに委任・監査・procwatch のいずれかの更新で返ります。終了時にも agentrun のフックが未取得の結果や実行中の仕事を確認します。カプセル内で約5秒ごとに終了記録と通知を照合し、通常通知が欠落したときに補います。受け渡し後も結果が未取得なら約60秒後に1回だけ再通知します。この環境で `procwatch wait` の `--timeout` を省略した場合も300秒で一度戻ります。時間切れの終了コードは124で、実行中のジョブはそのまま続きます。確認方法は [agentrun のマニュアル](../one-node-slurm-agents-capsule/docs/manual/orchestration.md#結果を待つ間の動作)を参照してください。
- 対話セッションでは、`procwatch start` で起動したプロセス（`run` から引き継いだものを含む）が終わると、「プロセス NAME が終了しました（exit N）。ログ: …」という伝言を run の受信箱に置きます（`PROCWATCH_NOTIFY_INBOX=/runs/live/inbox`）。結果の記録から3秒待ち、その間に親が結果を見れば通知を省きます。Claude Code の対話セッションでは、agentrun のフックが入力待ちの親を起こし、終了コードまたはシグナルを短く表示します。端末の中継を使う場合は、端末でキー操作をしたときだけ最後の入力から1分たつのを待ちます（起動したばかりでまだ返答していないセッションや、`/model` などで Enter のあと返答が始まらなかったセッションには、画面が 120 秒静かになってから届けます）。仕組みは agentrun の [docs/SESSION_MESSAGES_DESIGN.md](../one-node-slurm-agents-capsule/docs/SESSION_MESSAGES_DESIGN.md) を見てください。

## テスト

```bash
python3 -m unittest discover -s tests
```
