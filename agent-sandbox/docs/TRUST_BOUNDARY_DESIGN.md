# コンテナから書ける場所とホストの信頼の境界

状態：実装済み（v1.0.0 のレビューの指摘の修正、ブランチ `local-backend`）。作成日：2026-12-02。対象：`agent-sandbox`（core と backend）、`agent-groupchat`、`agent-procwatch`。

エージェントはコンテナ（`apptainer exec --containall`）の中で動き、ホストの権限は持ちません。ところが、コンテナの中から書ける場所のいくつかは、コンテナの外の agentrun（ログインノードの launcher、`submit.sbatch` の後始末、確保ジョブのディスパッチャ、会話履歴の回収係、監督セッションの読み出しサービス）が、あとで読んだり実行したりします。そこを素直に信じると、エージェントが置いたファイルやシンボリックリンクを通して、ホストの権限で何かが動いてしまいます。v1.0.0 のレビューでは、この形の指摘が多く出ました。この文書は、どこが書けて、ホストがそこから何を受け取るか、それぞれどう守るかをまとめたものです。

利用者向けの説明は [作業場所と出力を確かめる](manual/outputs.md#コンテナから変えられないもの) にあります。

## 前提

- エージェントは、指示に反して、または誤って、書ける場所の何でも書き換えうるものとして扱う。ファイル、シンボリックリンク、名前付きパイプ、フォルダの差し替え、実行中のスクリプトへの追記を含む。
- ホスト側で信じてよいのは、コンテナから見えない場所だけ：`~/.agentrun`（認証ストア、登録簿、記録）、agentrun のチェックアウト（コンテナには読み取り専用で個別に渡す）、`secrets/`。`~/.agentrun` は、リポジトリの中にあれば（`--repo $HOME` など）`/workspace` から隠す。agentrun のチェックアウトと `secrets/` は、利用者が `--repo` や `--bind` でそれらを含むフォルダを見せないときに限る（下の「残る制約」）。
- 守りたいのは、ホストの権限で動くもの（スクリプトの実行、ファイルの読み書き、`scancel`、認証の配布）が、エージェントの書いた内容で別のことをしないこと。コンテナの中でエージェントが自分の run を壊すことは防がない。
- フック（`block_dangerous_command.py` など）は事故を防ぐ層で、この境界の根拠にはしない。実行中に組み立てた文字列やスクリプトの中は見ないため。

## コンテナから書ける場所

| 場所（コンテナでの見え方） | ホストがそこから受け取るもの | 守り |
| --- | --- | --- |
| run フォルダ（`/runs`） | 起動スクリプト（`apptainer_exec.sh`・`submit.sbatch`）、再開の設定（`launch.json`・`saved_settings/`）、会話の記録（`session.json`）、拡張の記録、終了の印、ログ、成果物 | 起動に使うファイルを読み取り専用で重ねる。スクリプトは SHA-256 を確かめて実行する。後始末はリンクをたどらない。下の各節 |
| session store（CLI のホームの中、`~/.claude/projects` など） | 会話の記録（履歴の保存、監督セッションの読み出し、`resume --host` の書き戻し、`--quote` の照合） | リンクをたどらずに読む。通常のファイルだけを読む |
| 作業リポジトリ（`/workspace`） | 中にある run の置き場所（`.agent-runs`）、確保ジョブのフォルダ | run の置き場所を「成果物だけの読み取り専用の眺め」に差し替える |
| 自分の受信箱（`/runs/live/inbox`） | 伝言（フックと中継がエージェントに渡す） | 読むときに形を確かめる。差出人は確かめられない（残る制約） |
| 追加マウント（`--bind`）、`--repo` に選んだフォルダ | 利用者が選んだもの | 守りの外。`.agent-runs`・`~/.agentrun`・共有フォルダ・agentrun のチェックアウトを含むフォルダを見せると、上の守りが効かない |

## 部品

### リンクをたどらない読み書き（`runtime/agentrun/safe_files.py`）

ホスト側が run フォルダや session store を読み書きするときの共通の部品です。標準ライブラリだけで、Python 3.9 以上で動きます。

- 根元から 1 段ずつ `O_NOFOLLOW` で開き、途中にリンクがあれば `UnsafePath` にする。
- 書き込みは、同じフォルダの新しい一時名に書いてから名前を変える（`write`・`append`）。読み込みは通常のファイルだけ（`read`・`read_text`、上限つき）。`no_links` は途中にリンクがないかを確かめる。
- `prepare_run RUN`：セッションのあと、後始末が書く前に呼ぶ。`live/`・`artifacts/` がリンクやファイルなら `*.untrusted-XXXX` に退けて作り直し、後始末が書く名前（`CLEANUP_FILES`：`live/exit_code.txt`・`status.json`・`session_finished.txt` など）にあるリンク・フォルダ・FIFO を退ける。
- bash からは `safe_files.py write|append ROOT REL [--mode 600]`（標準入力を書く）と `safe_files.py prepare-run RUN` で使う。
- 使っているところ：`submit.sbatch` の後始末（`live/exit_code.txt`・`status.json`・`session_finished.txt` を mode 644 で書く）、対話の後始末、ローカル版（`local_session.py`）、`sessions.py`・`run_settings.py`・`history*.py`・`overseer.py`・`hold.py`・`auth_sync.py`・`host_sessions.py`・`review_view.py`・`inbox.py`。

### 起動に使うファイルを読み取り専用にする（`lib/container.sh` の `PROTECTED_RUN_FILES`）

`apptainer_exec.sh`、`submit.sbatch`、`launch.json`、`session.json`、`extensions.json`、`capsule.yaml`、`overseer.json`、`saved_settings/` を、`/runs` の上にファイル単位（`saved_settings/` はフォルダ）で `:ro` に重ねます。ファイルの bind はコンテナの中から書き換え・削除・改名ができません。`apptainer_exec.sh` は起動の直前に、その時点にあるものだけを集めます（`protected_run_lines`）。`container_config/` は監査サービスが起動時に `review-mcp.json` を書くので対象外です。

### 書いたとおりにだけ実行する（`runtime/agentrun/lib/run_checked.sh`）

bash はスクリプトを少しずつ読みながら実行するので、コンテナが動いている間に `apptainer_exec.sh` や `submit.sbatch` に足された行は、コンテナが終わったあとにホストで動きます。そこで launcher は、書いたときの SHA-256 を記録し（`EXEC_SHA256`・`SUBMIT_SHA256`）、`bash run_checked.sh SHA256 SCRIPT` で実行します。

- スクリプトを 1 回だけメモリに読み、SHA-256 が記録と一致しなければ「…は、準備したあとで書き換えられています（SHA-256 が記録と一致しません）」と出して exit 126。リンクや通常でないファイルも実行しない。
- 一致したら、本文を `{ … ; exit $? }` の 1 ブロックとして、プロセス置換（`exec bash <(printf …)`）で bash に渡す。bash はブロック全体を読んでから実行するので、そのあとに足された行は読まない。
- `submit.sbatch` の本体も `{ … }` の 1 ブロックにした（`#SBATCH` の行、変数名、`exec 200>>"$repo/.agentrun.lock"` などの文字列は以前のまま）。
- 使う場所：Slurm 版の対話の `srun`（`interactive_srun_args`）、`submit.sbatch` の中からの `apptainer_exec.sh`、ローカル版の対話とバッチ、確保ジョブのディスパッチャ（署名つきの投入）。コマンド行の最後の引数は以前と同じく `RUN/apptainer_exec.sh`（`argv[-1]` を読む偽の srun もそのまま動く）。
- 以前の版で用意・投入した run のスクリプトは中身を変えないので、以前のまま動く。

### リポジトリの中の run の置き場所を隠す（`runtime/agentrun/run_views.py`）

run の置き場所（`.agent-runs`）は、ふつうリポジトリの中にあり、`/workspace` から見えます。そこには、ほかの run のスクリプト・設定・認証の写し（動いている run の `home/`）・session store・確保ジョブのフォルダがあります。

- `hidden_runs_lines`（`lib/container.sh`）が、隠す置き場所を集める：この run の置き場所、リポジトリ直下の `.agent-runs`、`~/.agentrun/runs-folders`（launcher が使った置き場所の一覧。新規）にあるもののうちリポジトリの中にあるもの。`~/.agentrun/hold-folders.txt` の確保ジョブのフォルダがリポジトリの中にあれば、それも隠す。
- `apptainer_exec.sh` が起動の直前に `run_views.py` を呼び、`RUN/.runs-view/` に眺めを作る。置き場所ごとに「各 run の空の `artifacts/` だけがあるフォルダ」を読み取り専用で重ね、その上に各 run の本物の `artifacts/` を読み取り専用で重ねる。確保ジョブのフォルダは空のフォルダで隠す。ドットで始まるフォルダ（`.sessions`・`.hold`）とリンクは載せない。
- 結果：`/workspace/.agent-runs/<run_id>/artifacts/` でほかの run の報告書などを読めるが、`home/`、`launch.json`、起動スクリプト、`live/`、`.sessions/`、`.hold/` は見えない。眺めに並ぶ run の一覧は起動の時点（`apptainer_exec.sh` が `run_views.py` を呼んだとき）のもの。隠す置き場所の一覧（`~/.agentrun/runs-folders` と `hold-folders.txt`）も、同じく起動の時点で読む（投入して待っていたバッチも、始まったときの一覧を使う）。`~/.agentrun` がリポジトリの中にあれば（`--repo $HOME` など）、それも何も見えない形で隠す。
- 眺めを作れなければ起動しない（`run の置き場所を隠せなかったので、起動しません`）。眺めは後始末で消す。500 run でも起動が約 0.35 秒延びるだけ。
- 「,」「:」を含むパスは apptainer の bind に渡せないので、起動前に止める（`bind_paths_ok`）。

### 再開の設定を確かめる（`~/.agentrun/launch-digests`）

`launch.json` はコンテナから書けた場所にあります（修正前の版では読み取り専用でもなかった）。launcher は書いた `launch.json` の SHA-256 を `~/.agentrun/launch-digests` に足します。`agentrun resume` は、記録にない `launch.json`（または `launch.json` のない古い run）で、次のどれかに当たると警告を出し、確認を省く経路（wizard、`hold resume --yes`、グループチャット）でも確認を 1 回求めます：bind、FUSE、run の置き場所の親とも会話の repo とも違う作業リポジトリ、run 自身の `goal.yaml` 以外の目標ファイル、既定以外の秘密情報ファイルや `gh.env`。

あわせて、`run_settings.py` は次を確かめます。

- `launch.json` と `session.json` の作業リポジトリが違う run は再開しない（どちらも launcher が realpath で書くので、一致しないのは書き換えられたとき）。
- 保存した Claude・agy の `settings.json` は、利用者の変更（`/model`、`/effort`、`/permissions` の許可、`statusLine` など）を引き継ぎ、ガードだけを今の定義から戻す（Claude の `hooks`・`disableAllHooks`・`allowManagedHooksOnly`、agy の `enableTerminalSandbox`・`disableAllHooks`、両方の `permissions.deny` の今の項目）。以前の版の `Bash(git push *)` の禁止は引き継がない。Codex のガードは `/etc/codex/requirements.toml`（読み取り専用）にあるので、`config.toml` は丸ごと引き継ぐ。
- 保存した `goal.yaml` はリンクをたどらずに写す。通常のファイルでなければ警告して目標ファイルなしで再開する。
- 拡張の記録（`RUN/extensions.json`）は起動の前に検証し直し、不正な項目は外す。

### 確保ジョブの投入に署名する（`runtime/backends/slurm/hold.py`）

確保ジョブのフォルダ（既定は `.agent-runs/.hold/<日時>/`）は、`--bind` や以前の版のコンテナからは見えることがあります。ディスパッチャは確保ジョブの中（ホストの権限）で `queue/` のバッチを起動するので、ここにも信頼の境界があります。

- `hold start` が確保ジョブごとの鍵を `~/.agentrun/hold-keys/<hash>.key` に作り、ディスパッチャには sbatch の環境（`AGENTRUN_HOLD_KEY`、既定の `--export=ALL`）で渡す。渡らなければ、計算ノードと共有のホームから読む。どちらもなければ、確保ジョブはバッチを起動しない（`hold.out` に記録。対話セッションには影響しない）。
- `queue/` と `members/` の項目に、ログインノードで HMAC を付ける。launcher が記録した `submit.sbatch` の SHA-256（`AGENTRUN_SUBMIT_SHA256`）と違えば、投入を断る。ディスパッチャは署名のないもの、合わないものを起動せず `failed/` に移す。起動は `run_checked.sh` を通す。
- requeue でディスパッチャが起動し直しても、一度始めた投入（`started/` に同じ nonce か同じ run がある、または run に `slurm_step_id.txt` か `session_finished.txt` がある）は始めない。
- ファイル名は `<run 名>-<8 文字のハッシュ>.json`。`cancel`・`stop`・`status` は古い `<run>.json` も探す。
- `hold cancel` は `live/slurm_job_id.txt`・`slurm_step_id.txt`（エージェントが書ける）を信じず、動いている確保ジョブで `squeue --steps` がそのステップをこの run の名前（`agentrun-<run 名>`）で出すときだけ `scancel` する。
- `hold resume` が使うのは `~/.agentrun/hold-folders.txt` にある（または鍵のある）フォルダだけ。窓のスクリプトと記録は `~/.agentrun/hold-resume/<hash>/` に置く（以前はフォルダの `resume/` と `resumed.json`）。

### そのほか

| どこ | 何をしたか |
| --- | --- |
| 後始末（`submit.sbatch`、対話、ローカル版） | 先に `prepare-run`。`.agentrun.lock` がリンクなら起動しない（`>>` で開くので、リンクの先を作ってしまうため）。始まらなかったバッチは `live/status.json` に `reason`（`repository_in_use`・`lock_file_is_a_link`）を書く。`process-cleanup.sh` はログを書けなくても home を消す |
| 回収係（`history.py`） | ジョブが後始末なしに終わった run（待機中の取り消し、ノード障害、ローカル版の runner の異常終了）の home（認証入り）を、設定を退避してから消す。会話の記録と run フォルダのファイルはリンクをたどらずに読み、壊れた行やリンクは外して注記する |
| 認証の配布（`auth_sync.py`） | 実行中の run の home には、リンクをたどらずに書く。配った内容を `~/.agentrun/auth-delivered/` に記録し、セッションの中で CLI が更新したファイルは上書きしない（`[KEPT]`） |
| ホストの会話（`host_sessions.py`） | session store 側はリンクをたどらずに読み書きし、リンクは写さない。store の途中にリンクがあれば同期しない（分岐扱い）。`host-link.json` のパスが CLI の会話フォルダの外を指していたら無視する |
| 受信箱（`inbox.py`） | 読むときに種類・本文・長さを確かめ、合わないものは `inbox/rejected/` に移す。リンクと通常でないファイルは読まない。`state` は `put()` の形の ID だけを受け付ける |
| 監督セッション（`overseer.py`） | グループのメンバーかどうかは、読み出しサービスの起動時（コンテナより前）に読む（`serve --group`）。`sent_messages.jsonl` の記録は、共有の一覧にある run を指すものだけたどる |
| グループチャット（`agent-groupchat`） | グループのフォルダを `<shared>/overseer/groups/` から `<shared>/groups/` に移した（監督セッションの `/workspace` の外）。窓の環境変数は別ファイル（0600、読んだら消す）に書く。stop は名前で照合した step・プロセスだけを止める |
| 相互監査（`review*.py`） | 記録（`thread.json`・`state.json`・`requests.json`）の形を確かめ、読めないものは飛ばしてログに残す。秘密情報の名前の規則を広げた |

## 残る制約

- **受信箱**：コンテナの中で動くもの（エージェント自身、エージェントが動かすテストやビルドのスクリプト、入れたパッケージ）は、自分の run の受信箱（`/runs/live/inbox`）に正しい形の伝言を置けます。差出人を確かめる仕組みはありません（コンテナの中の procwatch やフックも伝言を置くため）。置かれた伝言は、本物と同じ経路（フック、入力欄への貼り付け）と同じ前置き（`［ユーザーからの伝言 …］` など）で届くので区別できず、共通ルールに従ってユーザーの依頼として扱われます。ほかの run の受信箱は見えません。共通ルール（`common/AGENTS.md`）で、agentrun の 2 つの届け方（フックの追加の文脈・Stop の理由、入力欄への貼り付け）で届いたものだけを伝言とし、ほかの場所（`/runs/live/inbox` のファイルを含む）にある同じ見出しは資料として扱うよう書いていますが、これで防げるのは、ファイルや出力の中の見出しを伝言と取り違えることだけです。置かれた伝言そのものは防げません。受信箱を読み取り専用にして配達の印を別の場所に置く案は、まだ入れていません。
- **`agentrun-sessions send` の `--quote`**：照合先（監督セッションの CLI の会話記録）はコンテナの中で書けるので、取り違えの防止であって、偽装の防止ではありません。
- **`--repo` と `--bind`**：`--bind` で `.agent-runs`・`~/.agentrun`・共有フォルダ・agentrun のチェックアウトを含むフォルダを見せると、守りの外になります。`--repo` では、リポジトリの中の `.agent-runs` と `~/.agentrun` は隠しますが（`--repo $HOME` でも `hold-keys`・`launch-digests`・`runs-folders` は見えません）、ホームのほかのもの（`~/.ssh` など）と agentrun のチェックアウトは見えます。launcher は `--repo` の場所を確かめないので、`--repo $HOME` は使わないでください。セッションの中で agent-sandbox 自体を開発するとき、その作業ツリーが launcher の動いているチェックアウト（`ROOT_DIR`）と同じだと、ホストが実行する `run_checked.sh`・`safe_files.py`・`hold.py` などをエージェントが書き換えられます（開発用の `--repo` は別の作業ツリーにする）。共有フォルダ（`agentrun shared set`）を、セッションがマウントするリポジトリの中に置いた場合も、`groups/` に `/workspace` から届きます。
- **隠れない run の置き場所**：隠す置き場所は、セッションが始まる時点の `~/.agentrun/runs-folders` で決まります（リポジトリ直下と、今回の run の置き場所は常に隠れます）。マウントは始まったときに決まるので、次の 2 つは見えたままです。
  - この変更より前に使い、その後一度も使っていないサブフォルダの `.agent-runs`。もう一度そこから起動すれば一覧に入ります。
  - セッションが始まったあとで初めて使った、リポジトリの中の run の置き場所。たとえば、リポジトリ直下でセッション A が動いているあいだに、`repo/sub` から既定の `--repo` で初めて起動すると（ロックは `repo/sub/.agentrun.lock` で別なので同時に動けます）、A からは `/workspace/sub/.agent-runs/<run>/home`（認証の写し）が見えます。A のあとに始まるセッションからは隠れます。
- **修正前に作った run**：`launch.json` が書き換えられていないかを確かめられません（`launch-digests` に記録がない）。既定より広い設定があれば、確認を省く経路でも確認を 1 回求めます。
- **以前の版で作った確保ジョブ**：鍵がないので、投入に署名できません（警告を出して以前の形で投入する）。`hold stop` のあと `hold start` で作り直すことを勧めます。
- **同じ UID**：コンテナはユーザーと同じ UID で動きます。カーネルの脆弱性などによる脱出は防げません。

## 互換

- 以前の版で用意・投入した run（`submit.sbatch`、`apptainer_exec.sh`）は中身を変えないので、以前のまま動く。新しく作る run だけが `run_checked.sh` を使う。
- `session.json` に `finalized_at`・`resolved_at`、`live/status.json` に `reason`、`launch.json` に `hold_job`（任意）が増える。どれも追加のキーだけ。
- 既定の設定の run と、`host_sessions` が取り込んだ会話は、以前と同じく確認なしで再開する。

## テスト

- `tests/test_trust_boundary.py`：境界そのもの。`safe_files.py`、後始末と回収係がリンクをたどらないこと、回収係が残った home を消すこと、`host_sessions.py` のリンク、生成したスクリプトの読み取り専用の重ねと眺め、`.agentrun.lock`、`run_views.py`（本物の Apptainer があれば、コンテナの中から成果物だけが読めること）、読み取り専用のファイル bind が書き換えられないこと。
- `run_checked.sh`、再開の確認（`launch-digests`）、確保ジョブの署名は、`tests/test_fix_g1_launcher_bash.py`・`test_fix_g3_hold_terminal.py` にある。
- `tests/test_fix_g*.py`（各班）：各指摘の修正。`agent-groupchat/tests/test_fix_g7_extensions.py`、`agent-procwatch/tests/test_fix_g7_extensions.py` も同じ。
