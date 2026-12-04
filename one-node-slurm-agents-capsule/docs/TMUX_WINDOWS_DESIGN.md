# tmux の窓で起動する（設計）

v1.0.2 で足した、対話セッションを tmux セッション `agentrun` の窓で動かすしくみの設計です。使い方は [利用マニュアル](manual/sessions.md#tmux)、変わる動作は [RELEASE_v1.0.2.md](RELEASE_v1.0.2.md) にあります。

## 目的

- 今までは、セッションごとに自分で tmux を作り、その中で `agentrun` を打っていました。これを agentrun が受け持ち、ログインノードのシェル（窓 0）を残したまま、起動するたびにタブが 1 つ増える形にします。
- `hold resume` がしていた「セッションごとに窓を作る」使い方を、ふつうの起動の既定にします。
- 今まで動いていた使い方（自分の tmux のスクリプト、`hold resume`、グループチャット、端末のないスクリプト）を壊しません。

## 決めたこと

ユーザーと相談して、次のように決めました（2026-12-03）。

| 問い | 決めたこと |
| --- | --- |
| 既定 | 有効。`--no-tmux`（1 回）、`AGENTRUN_TMUX=on\|off`、`agentrun tmux on\|off`（保存）で切れる。強い順もこの順 |
| 自分で作った別の tmux の中で起動したら | `agentrun` の tmux に窓を足して切り替える（セッションは 1 か所に集める） |
| 窓を作ったあと | すぐ新しい窓へ移る |
| セッションが終わった窓 | 後片付けのあと Enter で閉じる |
| ログインノード | 1 台。ノードをまたぐ仕組みは作らない |
| `hold resume`・グループチャット | `hold resume` は `agentrun` に並べ、Enter で閉じる形に揃える。グループチャットは今の `agentrun-group` のまま |
| wizard | tmux に入るのは、セッションを起動する瞬間（wizard を開いた瞬間ではない） |
| 補助 | `agentrun attach [RUN]`、`agentrun ps` に窓を出す、`agentrun` の tmux だけ `mouse on` |
| tmux の版 | 3.0 以上を想定 |
| 接頭キー | Ctrl-b のまま（二重の tmux は `Ctrl-b Ctrl-b` をマニュアルに書く） |

## しくみ

### どこで分けるか

対話セッションは、`assist`・`resume`・`overseer` のどれも、最後に `run_interactive_session RUN_DIR REPO SRUN_ARGS...` を呼びます。ここより前の処理（引数の解釈、再開する run のメニュー、設定の確認、確保ジョブの選択、`write_plan` による run フォルダと `apptainer_exec.sh` の作成）は、打った端末で今までどおり行います。`run_interactive_session` の入口で窓に移るかを決め、移るなら残り（ロック、認証の配置、`interactive-runner.py` 経由の `srun`、後片付け）を窓の中で行います。

```text
打った端末                                   tmux セッション agentrun の新しい窓
agentrun assist …
  parse / 確認 / write_plan（run フォルダ）
  run_interactive_session
    session_window_wanted?  ─ はい ─▶ tmux_windows.py session
                                       ├ 窓のスクリプトを ~/.agentrun/tmux-windows/ に書く
                                       ├ （なければ）new-session agentrun（窓 0 = shell）
                                       ├ new-window → bash スクリプト ──────▶ rm -f "$0"、端末の環境変数
                                       ├ @agentrun_run = run フォルダ           _AGENTRUN_IN_WINDOW=1 agentrun __window-session
                                       └ select-window ＋ attach / switch-client     RUN REPO EXEC_SHA256 SRUN_ARGS...
                                                                                  └ run_interactive_session（その場で）
                                                                                     ロック・srun・後片付け
                                                                                  「Enter で窓を閉じます」
```

- `__window-session` は、`write_plan` が記録した `apptainer_exec.sh` の SHA-256（`EXEC_SHA256`）を引数で受け取ります。窓の中でも `run_checked.sh` が照合するので、窓を待つ間に run フォルダの起動スクリプトが書き換えられても動きません。引数は本人だけが読める窓のスクリプトに書かれ、スクリプトは起動直後に消えます。
- 窓を作れなかったとき（`tmux_windows.py session` が終了コード 3）は、打った端末でそのまま起動します。窓を作ったあとの失敗（画面の切り替えなど）は、セッションが窓で動いているので、その場では起動しません。
- 窓に移る前に、リポジトリのロック（監督セッションは run のロック）が取られているか、リンクになっていないかを確かめます。取られていれば窓を作らず、その場で今までどおりのエラーで止まります（失敗した窓が残らないように）。

### 窓で動かすかの判定（`tmux_windows.py want`）

1. 窓の中で動いている launch（`_AGENTRUN_IN_WINDOW=1`）なら、その場。agentrun は起動時にこの変数を読んで消すので、子プロセスやコンテナには渡りません。
2. `--no-tmux`・`AGENTRUN_TMUX`・`~/.agentrun/tmux.json` の順で off なら、その場。
3. 標準入力か標準出力が端末でなければ、その場。
4. `tmux` コマンドがなければ、一行知らせて、その場。
5. tmux の中（`TMUX` がある）なら、今の窓を調べます（`display-message -t $TMUX_PANE`）。
   - 窓に `@agentrun_shell`（agentrun が作った窓 0 の印）があるか、窓の開始コマンド（`pane_start_command`）が空か、シェルだけ（`bash`、`-zsh`、`bash -l` など）なら、人が打っている窓なので窓を作る。
   - それ以外（`bash /…/hold-resume/x.sh`、`tmux new-window 'agentrun resume X'` などのコマンドで始まった窓）は、その場。`hold resume` とグループチャットの窓はこれに当たります。さらにグループチャットは `AGENTRUN_TMUX=off` を、`hold resume` は `_AGENTRUN_IN_WINDOW=1` を付けて呼びます。
6. ほかは窓を作る。

### 窓と tmux セッション

- 対象は `=agentrun`（完全一致。`agentrun-group` などに前方一致しないように）。tmux の中から呼ばれたときは、その tmux サーバー（`TMUX` が指すソケット）を使います。
- セッションがなければ `new-session -d -s agentrun -n shell` で作ります。窓 0 は、端末の環境変数を書いたスクリプトで、打ったディレクトリに移ってから `exec "$SHELL" -l` します。窓に `@agentrun_shell 1` を付けます。セッションの `mouse` を `on` にします（作ったときだけ。あとで利用者が変えたら、そのまま）。
- セッションの窓は `new-window -d` で作り、名前は「リポジトリのフォルダ名-エージェント」（監督セッションは `overseer-エージェント`）を英数字と `._-` にして 40 文字までに切り、重なれば `-2` などを付けます。`-n` で名前を付けるので、tmux の自動の名前付けは働きません。
  - v1.0.6 から、名前は `tmux_windows.window_label` が付けます：「フォルダ名·エージェント」（`·` は U+00B7）、同じフォルダ名の別のリポジトリの窓があれば「親/フォルダ名·エージェント」、`--name` があれば「名前·エージェント」、監督セッションは「監督·エージェント」（名前があれば「監督·名前」）、つないだグループチャットの窓は `group·chat`。`clean_name` は表示できる文字（日本語を含む）を残し、制御文字と `#` だけを除いて、40 桁（全角は 2 桁）までに切ります。窓には `@agentrun_kind`（`session`・`overseer`・`group`）と `@agentrun_repo` を付け、`overseer` と `group` の窓だけ、`window-status-format`・`window-status-current-format` を窓の設定として、利用者の全体の書式を黄色・水色の地で包んだものにします。窓の見分け（`attach`・`ps`・`stop-all`）は今までどおり `@agentrun_run` だけで、名前は使いません。
- 移り方：`select-window` のあと、tmux の中なら `switch-client -t =agentrun`、外なら `attach-session -t =agentrun`（打った端末の agentrun はここで待ち、`Ctrl-b d` で抜けると「tmux から抜けました」を出して終わる）。画面を映すクライアントがない tmux の中（スクリプトから）では切り替えられないので、「agentrun attach で開けます」と出して終わります。

### 窓のスクリプトと環境変数

- 動いている tmux サーバーは、自分が起動したときの環境変数を持っています（古い割り当ての中で起動していれば、その `SLURM_*` も）。そこで窓のスクリプトに、打った端末の環境変数を `export` で書き、先に `SLURM_*`・`SRUN_*`・`SBATCH_*`・`SALLOC_*` を消します。`TMUX`・`TERM` など端末のものと、`_AGENTRUN_` で始まる内部の印は書きません。
- 端末の環境変数（`GH_TOKEN` など）が入るので、スクリプトは `~/.agentrun/tmux-windows/`（`0700`、本人だけ）に `0700` で書き、`rm -f -- "$0"` で起動直後に消します（bash は開いたファイルから読み続けます）。`hold resume` の窓のスクリプトは、今までどおり `~/.agentrun/hold-resume/` です。

### どの窓がどの run か

- 窓の属性 `@agentrun_run` に run フォルダ（実パス）を書きます。書くのはログインノードの agentrun（`tmux_windows.py` の窓の作成と、`run_interactive_session` の `mark_tmux_window`）だけで、run フォルダ（`/runs`、コンテナから書ける）には書きません。コンテナの中のエージェントが、`attach` を別の窓に向けることはできません。
- 窓の中でセッションが始まると印を付け、後片付けの最後に外します。`hold resume` の窓（再開で新しい run ができる）や、自分の tmux でその場で動かしたセッションにも付きます。
- `agentrun attach RUN` は、`list-windows -a` の `@agentrun_run` から、実パスか run 名が一致する窓を探します。`agentrun ps` は同じ一覧を表示に使います（tmux がなければ何も足しません）。

### 窓を閉じたとき

窓を閉じる（`kill-window`、`Ctrl-b &`）と、窓の端末がなくなり、agentrun は SIGHUP を受けます。v1.0.1 までの後片付けは、端末への表示に失敗すると（`set -e` のため）途中で終わり、一時 home（認証情報の写し）が残ることがありました。ssh が切れたときも同じです。v1.0.2 では、SIGHUP を受けたら標準出力とエラー出力を `<run>/live/post_exit.log` に向けてから後片付けをします。端末の状態を戻す処理は、もともと失敗しても続けるようにしてあります。

## テスト

- `tests/test_tmux_windows.py`：判定の優先順位、シェルの窓とコマンドの窓の見分け、端末や tmux がないとき、窓のスクリプトの中身と権限、`--no-tmux` の受け付け、`ps` の表示。自前の tmux サーバー（`TMUX_TMPDIR`）と偽の `srun` で、tmux の外から起動して窓 0 とセッションの窓ができ、印が付き、後片付けまで窓の中で進み、Enter で閉じ、`Ctrl-b d` で打った端末に戻ること。tmux の中のシェルの窓からは窓が増え、コマンドで始まった窓ではその場で動くこと。`--no-tmux` と `agentrun tmux off`。動いているセッションの窓を `attach RUN` で見つけ、窓を閉じると srun が止まり、後片付けが `post_exit.log` に書かれて home が消えること。
- `tests/test_hold.py`：`hold resume` の窓が `agentrun` の窓 0 のあとに並び、`_AGENTRUN_IN_WINDOW=1` で呼ばれ、終わると Enter で閉じること。
- 疑似クラスタ（`test_cluster.py`）：実際の Slurm で、tmux の中から起動したセッションが `agentrun` の窓で動き、`ps` に窓が出て、窓を閉じるとジョブが終わり後片付けが済むこと。`hold resume` の窓が `agentrun` に並び、再開した run の印が付くこと。
- ほかのテストは、その場で起動する前提なので、`run_parallel.py` と `test_cluster.py` が `AGENTRUN_TMUX=off` にし、`TMUX` を外します。テストを回す人の tmux には触りません。
