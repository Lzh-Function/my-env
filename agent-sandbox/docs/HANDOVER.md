# 開発の引き継ぎ（WSL → 開発クラスタ）

2026-12-01 時点の引き継ぎです。これまで agentrun（このディレクトリ）と agent-history（`../agent-history`）は、研究室の WSL マシン（ホスト ID `mizuno-lab-wsl`）で開発してきました。これからは開発クラスタで、**agentrun で起動したセッションの中のエージェント**が開発を担当します（確保ジョブの中に常駐する想定）。つまり、開発担当は自分が開発しているツールの中で動きます。そのための注意を「[agentrun のセッションの中で開発するときの注意](#agentrun-のセッションの中で開発するときの注意)」にまとめました。引き継ぎ時点の最新コミットは、この文書を最後に更新したコミット（`git log -1 -- docs/HANDOVER.md`）で、CI（GitHub Actions の「Slurm capsule tests」）は通っています。

## 目次

- [作業のルール](#作業のルール)
- [最初に確かめること](#最初に確かめること)
- [agentrun のセッションの中で開発するときの注意](#agentrun-のセッションの中で開発するときの注意)
- [テストの回し方](#テストの回し方)
- [Obsidian の Vault との取り決め](#obsidian-の-vault-との取り決め)
- [最近の大きな変更](#最近の大きな変更)
- [主なファイル](#主なファイル)

## 作業のルール

ユーザーと決めてきたルールです。

- **応答は日本語で書く。** 人が読む CLI とウィザードの表示も日本語にする。機械が読む形式（JSON、frontmatter のキー、ログの書式）は変えない。
- **コミットと push は、ユーザーの許可を得てから行う。**
- リポジトリ直下の `tmp/` はコミットしない。
- `~/workspace/infra/agent-capsule`（上流）は、指示がない限り触らない。参考にした修正の記録は [RUNTIME_BACKPORTS.md](RUNTIME_BACKPORTS.md) にある。
- 必要な処理は省略せずに最後まで行う。テストが通らないときに、偽の実装に切り替えたりテストを外したりして通さない。
- テストのために、実際のモデル呼び出しやエージェントの起動をしてよい。
- ユーザーの個人情報（氏名、メールアドレスなど）は外部のサービスに送らない。
- 機能を足したら、ウィザード（`wizard.sh` と `wizard_tools.sh`）からも使えるようにし、利用マニュアル（入口の [USER_MANUAL.md](USER_MANUAL.md) と、`manual/` の該当する章）と README を更新する。

## 最初に確かめること

確保ジョブ（`agentrun hold`）は Docker の疑似クラスタと CI でしか動かしていません。実際のクラスタで次の点を確かめてください。コンテナの中からは Slurm のコマンドを使えないので、ほとんどの項目はユーザーにログインノードで実行してもらい、結果を貼ってもらいます。

1. **ステップから GPU が見えるか（いちばん怪しい点）**：確保ジョブの中のセッションは `srun --jobid=<確保ジョブ> --overlap` のステップとして起動します。このとき `--gres` を指定していません（`runtime/backends/slurm/backend.sh` の `interactive_srun_args`、`hold.py` の `dispatch`）。Slurm の版や cgroup の設定（`ConstrainDevices`）によっては、ステップから GPU が見えないことがあります。
   - 開発担当のセッションが GPU のあるパーティションの確保ジョブで動いているなら、**自分のセッションで `nvidia-smi` を実行すれば、対話のステップについてはその場で確かめられます**（実行前に `cat /runs/capsule.yaml` で `hold_job:` を見て、確保ジョブの中にいることを確かめます）。
   - バッチ（`--submit`）のステップは、ユーザーに `agentrun assist --submit --repo <別の作業ツリー> "nvidia-smi の出力を report.md に書いて"` などで確かめてもらいます。
   - 見えなければ、ステップにも `--gres=gpu:<GPU数>` を渡すように直します（どちらも `--overlap` 付きなので、確保ジョブの GPU を共有したまま使えます）。
2. **確保する資源**：ユーザーに `agentrun hold status` と `scontrol show job <ジョブID>` を実行してもらい、パーティションのノードの CPU・メモリ・GPU がすべて取れているかを確かめます。確保ジョブは `--exclusive --mem=0 --cpus-per-task=<ノードのCPU数> --gres=gpu:<GPU数>` で投入します（`runtime/agentrun/hold.py` の `script()`）。パーティションの設定によっては、`--exclusive` や `--mem=0` が拒否されることがあります。
3. **時間の上限**：`--time` を省略すると、パーティションの上限（`sinfo %l`）を使います。上限が `infinite` のパーティションでは時間を指定しません。どちらの場合も、意図どおりに投入されるかを確かめます。
4. **step の名前とコメント欄**：確保ジョブの中で対話セッションを 1 つ起動したあと、ユーザーに `squeue --steps -u $USER` と `scontrol show job <確保ジョブ> | grep Comment` を実行してもらい、step 名が `agentrun-<run 名>`、コメントが `agentrun sessions 1: …` になっているかを確かめます。コメントを書けないサイトでも、確保ジョブのフォルダの `hold.out` に「確保ジョブのコメントを更新できませんでした」が出るだけで、ほかは動きます。
5. **まとめて再開（`hold resume`）**：確保ジョブの中で対話セッションを 2 つ（別のリポジトリで）起動し、ユーザーに `scancel <確保ジョブ>` で終わらせてもらってから、`agentrun hold resume` を実行してもらいます。新しい確保ジョブができ、tmux に 2 つの窓が並んで、どちらも元の会話が再開するかを確かめます。ログインノードに tmux があること、ログインノードの既存の tmux サーバー（環境変数が古いことがある）でも動くことも見ます（窓には実行した端末の環境変数を渡し、古い `SLURM_*` は消しています）。セッションが切れたときの終了コードも見ます（`<run>/live/exit_code.txt`）。疑似クラスタでは 143 でした。0 になる環境だと、30 秒ごとの記録に載っていても「自分で終えた」とみなして再開しないので、`hold.py` の `stranded()` を直す必要があります。
6. **確保ジョブのフォルダ**：既定では、`hold start` を実行したディレクトリの `.agent-runs/.hold/<日時>/` に作ります。計算ノードから見える場所でないと、ディスパッチャが動きません。
7. **投入の署名**：`queue/`・`members/` の項目は、確保ジョブごとの鍵（`~/.agentrun/hold-keys/`）で署名し、鍵はディスパッチャに sbatch の環境（`AGENTRUN_HOLD_KEY`、既定の `--export=ALL`）で渡します。確保ジョブの中でバッチを 1 つ投入し、`hold.out` に「受け付けませんでした」が出ずに起動するかを確かめてもらいます。`SBATCH_EXPORT=NONE` などのサイトでは、計算ノードと共有のホームから鍵を読みます。どちらもなければバッチは起動しません。以前の版で作った確保ジョブは署名できない（警告が出る）ので、`hold stop` → `hold start` で作り直してもらいます。`group stop` と `hold cancel` は `squeue --steps` の step 名（`agentrun-<run 名>`、司会は `agentrun-group-<グループ名>`）で照合してから止めるので、実機の `squeue --steps -o '%i|%j'` が step 名を返すかも見ます。

ほかに、実機での確認がまだ少ない機能があります。

- 監督セッション（`agentrun overseer`）。疑似クラスタでは、parent のホームが計算ノードから見えない構成で、別プロジェクトの一括実行のセッションログ・会話・報告書を、3 種のエージェントのセッションから `agentrun-sessions` で読めること、セッションの終了でサービスが止まることを確かめました（エージェントは固定のテストデータ）。実際のクラスタでは、ユーザーに `agentrun shared set <作業領域の中のフォルダ>` を実行してもらい、いくつかのプロジェクトでセッションを使ったあと、`agentrun overseer` で「今週の進捗は？」と尋ねて、答えの出どころが正しいかを確かめてください。読み出しサービスは計算ノードの `python3`（3.9 以上）で動きます。srun はログインノードの `PATH` を引き継ぐので、ふつうはログインノードと同じ `python3` です。足りなければ起動時に版を表示して止まります（`SLURM_EXPORT_ENV=NONE` のサイトでは要確認）。

- **セッションへの伝言**（`agentrun send`、監督セッションの `agentrun-sessions send`、procwatch の終了の通知。設計は [SESSION_MESSAGES_DESIGN.md](SESSION_MESSAGES_DESIGN.md)）。手元では、3 種の CLI を tmux の中で端末の中継越しに動かし、入力待ちのときに伝言が貼り付けられて送信されること、書きかけの文があると待つことを確かめました。実際のクラスタ（`srun --pty` と Apptainer の中）では未確認です。ユーザーに次を頼んでください。
  - 対話セッションを起動し、別の端末から `agentrun send <run> "1+1 を答えて"` を送る。入力しないで 1 分待つと入力欄に貼り付けられて送信されるか。文字を打ちかけのままだと届かず、送信して返答が終わってから 1 分後に届くか。
  - その対話セッションで Ctrl+Z・Ctrl+C・端末の大きさの変更・`/exit` が今までどおりか。おかしければ `AGENTRUN_TERMINAL_RELAY=0` で中継を外せる（`live/terminal_relay.log` を見る）。
  - 監督セッションで「全部のセッションに進み具合を聞いて」と頼み、返答が集まるか。
  - agent-procwatch を入れた対話セッションで `procwatch start` したプロセスが終わったとき、通知が届くか。
  - 画面の入力欄の見分け方（`terminal-session.py`）は CLI の版に依存します。CLI を更新して届かなくなったら、そこを直します（届かない間も、伝言は作業中・返答の終わりにフックで届きます）。
- **グループチャット**（拡張 `../agent-groupchat`、`agentrun group`。設計は [GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md)）。疑似クラスタでは、確保ジョブの中で偽の CLI 3 つと司会を tmux から起動し、入力欄の発言から代表の結論までと、`group stop` → `group resume` で続きから話せることを確かめました。手元では、司会が組み立てる発言を実際の 3 つの CLI（画面なしの実行）に渡して、1 回の話し合いを通しました。実際のクラスタで、tmux・`srun --pty`・中継を通した形は未確認です。ユーザーに次を頼んでください。
  - `agentrun extension add ~/workspace/my-env/agent-groupchat` のあと `agentrun group start`。4 つの窓ができ、3 つのモデルが起動して入力待ちになるか。
  - 入力欄で短い質問をして、代表 → ほかの 2 つ → 代表の結論まで進むか（各モデルの窓に、文が貼り付けられて送信される様子が見えるか）。`/stop`・`/lead codex` が効くか。
  - `agentrun group stop` のあと `agentrun group resume` で、前の会話の続きから話せるか。
  - 再開した対話セッションは、起動直後から入力待ちとして扱うようにした（`live/.agent_stopped_at` を起動前に書く）。ふつうの `agentrun resume` のセッションにも、1 分後に伝言が届くかを見てください。
- **ローカル版**（`runtime/backends/local/`、`agentrun backend`。設計は [LOCAL_BACKEND_DESIGN.md](LOCAL_BACKEND_DESIGN.md)）。この開発機（WSL2、GPU なし）で、非特権の Apptainer 1.5.3 と偽の CLI 入りのイメージを使い、対話・再開・バッチ・停止・監督セッション・グループチャットを確かめました（`tests/local/test_local_e2e.py`、CI の `local-backend` ジョブ）。GPU（WSL の `/dev/dxg` と `/usr/lib/wsl/lib`）は未確認です。GPU のある WSL で `agentrun assist --gpus 1` を起動し、コンテナの中で `nvidia-smi` が動くかを確かめてください。
- `/clear` のあとの会話を別ノートに分ける処理（`history_index.py`）。
- 3 つのエージェントによる相互監査（cross-review）。`916860b` で受け付ける書き方を広げた（`reply_to` の省略、`answers` の直接指定、元のパスでの `evidence`、`agent-review wait`）。実際のエージェントで監査を 1 往復させ、エラーで呼び直すことが減ったかを見てください。
- セッションログの返答の途中の行（`common/hooks/session_log.py`）。Claude Code は実際に起動して確かめました。Codex（PostToolUse の `additionalContext`）と Antigravity（PreInvocation の `injectSteps`）は、単体テストと CLI の仕様の確認だけです。`AGENTRUN_SESSION_LOG_INTERVAL=1`（1 分）で起動し、数分かかる作業を頼んで、`/runs/live/session_log.md` に「（途中）」の行が増えるかを確かめてください。開発担当が Codex か Antigravity なら、自分のセッションのログでも確かめられます。
- 対話セッションの最初の返答（指示待ちの返事）にログの行を書かせない処理（`live/.session_log_waiting`）。単体テストだけです。3 種のエージェントで対話セッションを起動し、最初の返事のあとに `session_log.md` が空のままで、次の依頼から行が書かれるかを確かめてください。
- 拡張 agent-procwatch のフック。手元では 3 種のエージェントを実際に起動し（agentrun の外で、各 CLI の設定にフックを書いて）、PreToolUse のフックが `nohup … &` を拒むとエージェントが `procwatch start` に切り替えること、Stop フックが実行中のプロセスの終了までエージェントを待たせ、記録された終了コードを報告させることを確かめました。使い方の文をプロンプトに入れた Claude Code では、3 回とも最初から`procwatch start` を使い、拒否は起きませんでした。agentrun のコンテナの中での組み込み（Codex は run の `~/.codex/hooks.json` が `/etc/codex/requirements.toml` の管理フックと並んで読まれるか、Antigravity は run 用の `hooks.json` の写しが読まれるか）は、単体テストだけです。`agentrun extension add ~/workspace/my-env/agent-procwatch` で登録し、各エージェントで「`sleep 120` を `nohup … &` で起動したらすぐ終われ」という一括実行を投入して、拒否されて `procwatch start` に切り替わり、終わるまで待ってから終わるか（`live/processes/*.json` に終了コードがあるか）を確かめてください。

## agentrun のセッションの中で開発するときの注意

### コンテナの中でできること・できないこと

- 開発担当はコンテナ（`apptainer exec --containall`）の中で動きます。見えるのは `/workspace`（`--repo` で指定した作業ツリー）と `/runs`（自分の run ディレクトリ）だけです。`/workspace` の中の `.agent-runs` は、各 run の `artifacts/` だけを読み取り専用で並べた眺めに差し替わります。`/runs` の起動スクリプト・`launch.json`・`session.json` などは読み取り専用です（[TRUST_BOUNDARY_DESIGN.md](TRUST_BOUNDARY_DESIGN.md)）。
- **コンテナの中では、Slurm のコマンド（`sbatch`、`srun`、`squeue`、`scontrol`）、Apptainer、Docker を使えません。** そのため、`agentrun` を実際に起動するテスト、確保ジョブの操作、`tests/slurm/docker/run.sh` は、自分では実行できません。
  - 疑似クラスタのテストは、push して CI に任せます。
  - 実機での確認は、ユーザーにログインノードで実行してもらいます。そのときは、実行してほしいコマンドを、そのまま貼り付けられる形で示してください。
- ユニットテストはコンテナの中で実行できます（Slurm のコマンドは偽物に差し替えてあります）。共通ルールのとおり、Python は `uv run --no-project python ...` で実行します。
- `git push` は GitHub の仲介（gh broker）を通して行えます。ただし、push はユーザーの許可を得てから行います。

### 自分が動いている agentrun を壊さない

- 開発担当のセッションの外側では、次のものがホスト側の agentrun のチェックアウトから動いています。
  - ログインノードの `agentrun`（bash）。srun の終了を待ち、そのあと会話履歴の保存などの後片付けをします。
  - 確保ジョブのディスパッチャ（`hold.py dispatch`）。
  - コンテナに読み取り専用でバインドされる hooks、skills、`CLAUDE.md` など。
- `install.sh --apply` は、`~/.local/bin/agentrun` に、そのチェックアウトへのシンボリックリンクを作ります。**開発は、普段使いのチェックアウトとは別の clone で行います**（ユーザーと決めた運用。たとえば普段使いが `~/my-env` なら、開発用は `~/my-env-dev`）。開発担当から見ると、その開発用の clone が `/workspace` です。`/workspace` の変更は、push してユーザーが普段使いのチェックアウトで `git pull` するまで、動いている agentrun には効きません。
  - 普段使いのチェックアウトを `--repo` にして開発してはいけません。開発中の変更がすぐに、動いている自分のセッションに効いてしまいます。bash はスクリプトを少しずつ読みながら実行するので、`agentrun` や `wizard.sh` を書き換えると、自分のセッションの終了処理や履歴の保存が壊れることがあります。
  - 守りの面でも同じです。**開発担当の `--repo` は、launcher が動いているチェックアウト（`ROOT_DIR`）とは別の作業ツリーにします。** 同じだと、ホストの権限で動く `run_checked.sh`・`safe_files.py`・`hold.py` などを、コンテナの中から書き換えられてしまいます。launcher は `--repo` の場所を確かめません（[TRUST_BOUNDARY_DESIGN.md](TRUST_BOUNDARY_DESIGN.md#残る制約)）。`$HOME`、`~/.agentrun`、共有フォルダを含むフォルダも `--repo` にしません。
  - 開発用の clone は `main` のままで作業し、`main` に push します。
- 変更を普段使いの agentrun に入れるのは、push のあと、ユーザーがそのチェックアウトで `git pull` したときです。反映される時期は、変更したものによって違います。
  - `agentrun`（bash）と `wizard.sh` の変更は、次に起動したものから効きます。
  - hooks、skills、`common/AGENTS.md` の変更は、次に起動したセッションから効きます。
  - `hold.py` の変更は、確保ジョブを作り直すまで効きません（ディスパッチャは確保ジョブの中で動き続けるため）。キューの JSON の形式を変えるときは、古いディスパッチャが動いている場合のことも考えます。
  - 開発担当自身に変更を効かせるには、セッションを終えて `agentrun resume` し直してもらいます。
- 確保ジョブを解放する（`agentrun hold stop`）か、確保した時間が切れると、開発担当のセッションも終わります。作業の途中経過はこまめにコミットし、`/runs/live/current_task.md` を更新しておきます。終わったら、ユーザーに `agentrun resume` で再開してもらいます。
- 同じリポジトリでは、同時に 1 つのセッションしか動かせません（`.agentrun.lock`）。開発担当が使っている作業ツリーで、テスト用のセッションを起動することはできません。ユーザーにテストの起動を頼むときは、開発用の clone 以外のリポジトリか作業ツリーを `--repo` に指定してもらいます。
  - 変更を実機で試すには、ユーザーに開発用の clone の `runtime/agentrun/agentrun` を直接実行してもらいます。その場合、ほかのリポジトリを `--repo` に指定してもらいます。このとき launcher のチェックアウトは開発用の clone なので、開発担当のセッションから書けます。試すセッションは信頼の境界の確認には使えません（本当に確かめるときは、開発担当のセッションを止めるか、別の clone に写してから起動してもらいます）。
  - ただし、`.sif` と `secrets/` は git で管理していないので、開発用の clone にはありません。普段使いのチェックアウトの `runtime/apptainer/base-system.sif` と `secrets/gh.env` を、シンボリックリンクで用意してもらいます。
- 確保ジョブの CPU・メモリ・GPU は、ほかのセッションと共有しています。重いテストを何本も並べて走らせないでください。

### 互換性

- **以前の版で作った run を resume できるようにしておく。** run ディレクトリの形式（`capsule.yaml`、`live/` の中のファイル、制御ファイル）を変えるときは、古い run を resume できること（後方互換）を確かめます。開発担当のセッション自身も、古い版で作られた run です。確保ジョブを追加したときは、変更前の版で作った run を resume できることを確かめました。
- **run フォルダのものを信じない。** run フォルダ・session store・`/workspace` はコンテナから書けます。ホスト側でそこを読み書き・実行するコードを足すときは、`safe_files.py`（リンクをたどらない）を使い、実行するスクリプトは `lib/run_checked.sh` を通します。起動の設定として読み直すファイルを足すなら、`PROTECTED_RUN_FILES`（`lib/container.sh`）に加えます。考え方は [TRUST_BOUNDARY_DESIGN.md](TRUST_BOUNDARY_DESIGN.md) にあります。
- 修正前（v1.0.0 系）に作った run の `launch.json` は `~/.agentrun/launch-digests` に記録がないので、既定より広い設定があると、確認を省く経路でも確認を 1 回求めます。開発担当のセッションを `hold resume --yes` などで再開してもらうときは、その確認が出ることを伝えてください。
- 作業ログや一時ファイルは、リポジトリ直下の `tmp/` か `/runs` に置きます（`tmp/` はコミットしない）。

## テストの回し方

このディレクトリ（`install.sh` があるディレクトリ）で実行します。

```bash
python3 tests/run_parallel.py                             # ユニットテストを 1 件ずつ別のプロセスで並列に実行（約 1 分。順に回すと約 6 分）
uv run --no-project python -m unittest discover -s tests -p 'test_*.py'   # 同じテストを順に実行（引き継ぎ時点で 674 件。Python 3.9 でも、コンテナの中で動く `review_launch` 以外は通ることを確かめた）。コンテナの中で実行できる
tests/slurm/docker/run.sh                                 # Docker の疑似クラスタ（Slurm + Apptainer）と、全ユニットテスト（並列）。Docker が必要
tests/slurm/docker/run.sh ClusterTests.test_hold_job_keeps_sessions_independent_and_runs_batch_inside   # 1 件だけ
```

- テストは、ほかのテストの実行順や import に頼らずに単独で通るように書く（`run_parallel.py` は 1 件ずつ別のプロセスで動かす）。
- `mcp` パッケージがない Python では、MCP のテストは skip される。`jq` と `uv` がない場合も、一部のテストが skip される。
- 疑似クラスタには Docker が必要で、コンテナの中からは実行できない。push して CI に任せる。CI は `agent-sandbox/**`・`agent-groupchat/**`・`agent-procwatch/**` を変更したときに動く（`docs/` と README だけの変更では動かない。同じブランチに新しく push すると古い実行は止まる）。疑似クラスタのテストは、かかった秒数（`test_cluster.py` の `SECONDS`）で釣り合う 3 組に分けて別々の仕事で、ユニットテストはもう 1 つの仕事で並行に動く（約 5 分）。時間のかかるクラスタのテストを足したら `SECONDS` に秒数を足す（ないと 5 秒として数える）。ログは失敗した仕事のものだけ上げる。`gh run list -L 3` で結果を見る。CI のランナーは CPU が少ないので、CPU 数に依存するテストは、ランナーの CPU 数が少なくても通るように書く（`a9477fa` で直した）。
- 実際のクラスタで行う検査は `tests/slurm/` にある（ログインノードで実行するので、ユーザーに頼む）（[tests/slurm/README.md](../tests/slurm/README.md)）。
- ウィザードのテストは、質問の順番どおりに答えを並べる。質問を 1 つ足したら、`tests/test_wizard.py`、`tests/test_wizard_tools.py`、`tests/slurm/docker/test_cluster.py` の答えも足す。ウィザードの質問文は 1 行にする（テストが質問を行単位で見つけるため）。

## Obsidian の Vault との取り決め

`agentrun history export-md` と `agent-history export-md` が書き出すノートは、ユーザーの Obsidian の Vault に常駐するエージェントが読み取ります。ユーザーが両方のエージェントのやり取りを仲介しています。次のことを守ってください。

- frontmatter のキーを足したり名前を変えたりするときは、リリースの前にユーザー経由で Vault 側に知らせる。
- ノートを書き直すときも、`date`、`title`、`session_id`、`agent`、`project` の値と、ファイル名は変えない。
- ノートの形式を変えて FORMAT の番号を上げたら、push の知らせに新しい番号を書く（agent-history は現在 FORMAT=3、agentrun は FORMAT=8）。
- `host` が決まらないときは、キーもタグも書かない（空の値や `unknown` は書かない）。ホスト ID は `david02`、`miyabi`、`home-wsl`、`mizuno-lab-wsl` の 4 つ。`david02` は agentrun のノートにだけ使う。
- agentrun のノートの `host` は、`agentrun history host set david02` で登録した名前だけを使う（`~/.agentrun/history/config.json`）。クラスタで書き出す前に 1 回登録しておく。ログインノードのホスト名は使わない。
- 書き出し先は Vault の外に置く。Vault はフォルダの直下だけを読む（サブフォルダは読まない）ので、サブフォルダに分ける設定を足すなら既定はオフにする。
- agentrun のノートに `archive_host` を出すときは、先に Vault 側に知らせる。
- 書き出したノートは、内容で照合して更新する（agent-history は `session_id` と `agent`、agentrun は `archive_id`、`/clear` で分けたノートは加えて `conversation_id`）。Obsidian 側で名前を変えたり移動したりしたノートも、そのまま更新される。

## 最近の大きな変更

新しいものから順に並べます。詳しくは `git log` を見てください。

| コミット | 内容 |
| --- | --- |
| `v1.0.0` の次（ブランチ `local-backend`）、v1.0.0 のレビューの修正 | **v1.0.0 のレビューで見つかった 99 件の不具合を直した**。中心は、コンテナから書ける場所（run フォルダ、session store、`/workspace`、受信箱）をホストが信じていた問題で、[TRUST_BOUNDARY_DESIGN.md](TRUST_BOUNDARY_DESIGN.md) にまとめた。ホスト側の読み書きはリンクをたどらない（`safe_files.py`）。起動に使うファイル（`apptainer_exec.sh`・`submit.sbatch`・`launch.json`・`session.json`・`extensions.json`・`capsule.yaml`・`overseer.json`・`saved_settings/`）はコンテナの中で読み取り専用。スクリプトは書いたときの SHA-256 と一致するときだけ実行（`lib/run_checked.sh`）。リポジトリの中の `.agent-runs` は各 run の `artifacts/` だけの眺めに差し替える（`run_views.py`、`~/.agentrun/runs-folders`）。再開は記録のない `launch.json`（`~/.agentrun/launch-digests`）の広い設定を確認し、保存した設定のガードを今の定義から戻す。確保ジョブの投入に署名（`~/.agentrun/hold-keys/`）。ほかに、ガードのフック（`shell_words.py` でコマンド行を分ける、Grep・秘密ファイルのグロブ）、相互監査の取得と再監査、会話履歴（壊れた行・リンク・見出し）、グループチャットのフォルダの移動（`<shared>/groups/`）と stop の照合、procwatch のフック、オプションの値の検証、`install.sh`・`uninstall.sh`、`auth --all`、スキル（`pytest`・`uv`・`personal-slides`・`research-latex`、`natural-japanese` v2.0.0・`yomiyasu` v3.4.1）。テストは `tests/test_trust_boundary.py` と `tests/test_fix_g*.py`。乗り換えの注意は [MIGRATION_FROM_V1.md](MIGRATION_FROM_V1.md#注意が要ること) |
| `v1.0.0` の次（ブランチ `local-backend`）、ホストの会話 | **ホストで直接使った会話を agentrun で続ける**（`agentrun resume --host [ID]`、`runtime/agentrun/host_sessions.py`、wizard の再開の一覧の最後）。ホストの `~/.claude`・`~/.codex`・`~/.gemini/antigravity-cli` にある、このリポジトリの会話を session store に写し（作業フォルダを `/workspace` に書き換え）、起動前にホストだけの進みを取り込み、終了後に agentrun だけの進みを書き戻す。両方進んだら上書きせず分岐（`host-link.json` の `branched`）。3 つとも実際の CLI で往復を確かめた。あわせて、agy の再開に要る `~/.gemini/config/projects/*.json` を run のホームに置くようにした（ないと「Invalid Project」）。[sessions.md](manual/sessions.md#host-conversations) |
| `v1.0.0` の次（ブランチ `local-backend`） | **ローカル版、core と backend の分離、改名**。Slurm のないマシンで直接起動するローカル版（`runtime/backends/local/`）を足し、起動の部分を backend として分けた（`runtime/backends/slurm/` に `srun`・`sbatch`・確保ジョブ・`--overlap`・その wizard の手順）。core（`runtime/agentrun/`、入口 `agentrun` と `lib/*.sh`）は Slurm の命令を使わない。起動方法は `AGENTRUN_BACKEND`、`agentrun backend`、`sbatch` の有無の順で決まり、クラスタでは何もしなくても Slurm 版。`agentrun stop` を新設。フォルダを `one-node-slurm-agents-capsule` から `agent-sandbox` に改名し、乗り換えは `tools/migrate-from-v1.sh`（旧名は新しいフォルダへのリンク）。[LOCAL_BACKEND_DESIGN.md](LOCAL_BACKEND_DESIGN.md)・[MIGRATION_FROM_V1.md](MIGRATION_FROM_V1.md) |
| `8d18877` の次 | **グループチャットと、その部品**。拡張 `agent-groupchat`（`agentrun group`）で、ユーザーと 3 つの監督セッションが話し合う。司会は確保ジョブの step、各モデルは tmux の窓の対話セッションで、発言は受信箱の種類 `group` で届け、返答は会話の記録から読む。本体には汎用の部品を足した：拡張のコマンド（`commands`。`agentrun NAME` と wizard の「拡張の機能」）、`agentrun send --wait`（`overseer.wait_reply`）、`AGENTRUN_RUN_DIR_FILE`、監督セッションの印の `group`（伝言を送れない）、監督セッションはリポジトリのロックを取らない（同時に複数動かせる）、再開した対話セッションは起動直後から入力待ちとして扱う。あわせて利用マニュアルを `docs/manual/` の 11 の章に分け、`USER_MANUAL.md` を入口（やりたいことから探す表）にし、README を概要だけにした。[GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md) |
| `1de95ae`・`8d18877` | **セッションへの伝言**。実行中のセッションの受信箱（`live/inbox/`）に伝言を置き、作業中はフック（`session_log.py`）が、入力待ちの対話セッションには端末の中継（`terminal-session.py`）が届ける。送り手はユーザー（`agentrun send`、wizard）、監督セッション（`agentrun-sessions send`。ユーザーの直前の発言からの引用を照合し、頼まれたときしか送れない。`sent --wait` で返答を集める）、procwatch（対話セッションで、起動したプロセスの終了を知らせる。引き継ぎ文書にあった「プロセスの終了でエージェントを起こす」）。中継は人の入力が 60 秒なく、書きかけの文がない（キーの数と画面の両方で確かめる）ときだけ貼り付ける。[SESSION_MESSAGES_DESIGN.md](SESSION_MESSAGES_DESIGN.md)、[USER_MANUAL.md の伝言の節](manual/overseer.md#messages) |
| `2a095e5`〜 | **整理と高速化（機能は変えていない）**。起動 1 回で立ち上げる Python を減らした（dry-run 8→3、起動の準備 11→7。生成するスクリプトは 1 バイトも変わらないことを確かめた）。wizard の run メニュー、再開時の設定の読み込み、`doctor` の FUSE の確認、会話の書き出し（`export-md`）、監督セッションの読み出し、ファイル変更のフックも、同じ処理の繰り返しを減らした。3 つのエージェントのフック定義の検証・同期を 1 つの実装にまとめ、`validate`・`verify-run`・`doctor` の `[OK]`/`[FAIL]` の行も 1 つの関数で出す（出力は壊れた設定を含めて変更前と一致）。ホスト側の Python で何度も書かれていた Slurm への問い合わせ・起動の登録・ファイルの書き換えなどを `common_util.py` に集めた（古い名前でも import できる）。同じ内容だった `agents/codex/config.assist.toml`・`config.experiment.toml` を消した（置けば今までどおりそのモードで使う）。`tests/run_parallel.py` でテストを 1 件ずつ並列に回す（約 6 分→約 1 分）。`profiles/*.yaml` を実際の既定値（experiment・campaign は 8 時間）に合わせ、`git_push` の禁止を消した（テストで一致を確かめる）。 |
| `916860b` | **相互監査の呼び出しを失敗しにくくした**。過去のセッションの実際の呼び出し 434 回のうち 58 回の失敗を調べて直した。弾かれた回答の `include` が読み取り専用の写しを残し、以後同じファイルを付けた回答がすべて「Permission denied」→「completion is uncertain」になっていた不具合を直した（先に確かめてから書く）。回答の `evidence` に元のパスやリポジトリ内のパスも使える。`reply_to` を省略でき（待っている質問は 1 つ）、`answers` を直接渡せ、JSON の文字列も受け付ける。指摘のなかったラウンドの再監査は `response` なしでよい。エラーは次に何をすればよいかを言う。CLI に `agent-review wait`（質問が来るか終わるまで待って要約と次の操作を表示）、`reply --message --wait`、`recheck --response-json` を足した。スキル（`common/skills/cross-review/SKILL.md`）の冒頭に手順の表を置いた。 |
| `41c8098` の次 | **終わった確保ジョブのセッションをまとめて再開**（`agentrun hold resume`、`hold.py` の `resume_all`）。確保ジョブの時間切れや解放で途中で切れた対話セッションを、前と同じ条件の新しい確保ジョブの中で、それぞれ保存済みの設定で再開する。1 セッション 1 窓で tmux（セッション名 `agentrun-resume`、窓は「リポジトリ名-エージェント」）に並べる。ディスパッチャが 30 秒ごとに書く `sessions.json` と、`live/exit_code.txt` の時刻・値で対象を決め（どちらも共有ファイルシステムの時刻なので、ノード間の時計のずれに影響されない）、再開済みのもの（同じ `session_key` の新しい run があるもの、`resumed.json` にあるもの）は除く。同時実行はロックで防ぐ。一括実行は一覧に出すだけ。確保ジョブのフォルダを `~/.agentrun/hold-folders.txt` に記録する。[USER_MANUAL.md の確保ジョブの節](manual/sessions.md#hold) |
| `41c8098` の次 | 引き継ぎ前の点検で直したもの。確保ジョブのディスパッチャが、`scontrol` の応答の遅れ（10 秒超）や不在でコメントの更新に失敗しても落ちないようにした（落ちると確保ジョブとその中の全セッションが終わる）。監督セッションの読み出しで、読めないプロジェクトのフォルダを飛ばし、会話の変換結果のキャッシュに上限を付け、計算ノードの `python3` が 3.9 未満なら起動時に止めるようにした。共有フォルダに書けなくても起動のたびのエラー表示を出さない。拡張のフォルダのパスのカンマ・コロンと、環境変数の値のカンマを `add` で断る（Apptainer の区切り文字）。 |
| `41c8098` | **監督セッション**（`agentrun overseer`、`runtime/agentrun/overseer.py`）。全プロジェクトのセッションの記録を読んで「今週の進捗は？」などに答える対話セッション。共有フォルダ（`agentrun shared set DIR`、parent と計算ノードで同じパスに見える場所）にプロジェクトの一覧を置き、起動のたびに足す。記録は写さず、計算ノード上・コンテナの外の読み出しサービスが、聞かれたときに元の記録（セッションログ、CLI の会話記録、報告書）を読んで文字で返す。コンテナには `agentrun-sessions` コマンドとソケットだけを渡す。共有フォルダを設定しなければ何も変わらない。[USER_MANUAL.md の監督セッションの節](manual/overseer.md#overseer) |
| `ca11f3c` | 対話セッションの step に `agentrun-<run 名>` の名前を付け、確保ジョブのコメント欄に載っているセッションの一覧を書く（30 秒ごと）。 |
| `de3ffe2` の次 | **拡張**（`agentrun extension list/add/remove`、`runtime/agentrun/extensions.py`）。agentrun の外のツールを、フォルダの `agentrun-extension.json`（PATH・環境変数・フック・共通ルールに足す文）に従ってセッションに組み込む。最初の拡張は `my-env/agent-procwatch`（長時間のプロセスを `procwatch start` で起動・記録し、一括実行では終わるまで待たせる）。[USER_MANUAL.md の拡張の節](manual/extending.md#拡張) |
| `3a8058d`、`de3ffe2` | agentrun のノートに `host` と `host/<ID>` のタグを書く（FORMAT=8）。名前は `agentrun history host set david02`（ウィザードの会話履歴メニューからも可）で登録したものだけを使い、登録がなければ何も書かない。 |
| `6c67f75` の次 | 共通ルール（`common/AGENTS.md`）とスキル `agentrun-contract` を整理。`/runs/live` は agentrun とフックが書くのでエージェントは書かない。必須の出力は一括実行だけで、対話セッションでは頼まれたときだけ書く。対話の開始プロンプトにもその旨を 1 文足し、最初の指示待ちの返答にはセッションログを書かせない。 |
| `6c67f75` | **セッションログ**：返答の終わりに加え、長い返答の途中でも 20 分ごとに「（途中）」の行を書かせる（`AGENTRUN_SESSION_LOG_INTERVAL`）。履歴に取り込み、一覧・検索・ノート（「## セッションログ」節、FORMAT=7）で使う。[USER_MANUAL.md のセッションログの節](manual/history.md#セッションログ) |
| `9f51bc0`、`a9477fa` | **確保ジョブ**（`agentrun hold start/status/cancel/stop`）。`sbatch` でノード全体を確保し、対話のセッションは `--overlap` のステップとして、バッチは確保ジョブのキュー（`queue/*.json`）からステップとして起動する。確保ジョブがなければ今までどおり専用のジョブで動く（`--no-hold` を付けると、確保ジョブがあっても専用のジョブ）。ウィザードの「どこで起動しますか？」と、その他の機能の「確保ジョブ」から使える。[USER_MANUAL.md の確保ジョブの節](manual/sessions.md#hold) |
| `06760b5` | agent-history のノートに、どのマシンの会話かを示す `host` を書く（FORMAT=3）。 |
| `f113b41` | agentrun の履歴で、`/clear` のあとの会話を別の会話（`RUN~2` など）として一覧にし、別ノートに書き出す。サブエージェントの会話は元の会話に付け、相互監査の会話は時間が重なる会話に付ける。 |
| `9e73a6d` | 保存される形式の例（[history-examples/](history-examples/)）。 |
| `d4db278` | Obsidian で名前を変えたり移動したりしたノートも、内容で照合して更新する。 |

## 主なファイル

| ファイル | 役割 |
| --- | --- |
| `runtime/agentrun/agentrun` | 入口（bash）。起動方法（backend）を選び、core の `lib/*.sh` と backend の `backend.sh` を読み込んで各コマンドへ振り分ける |
| `runtime/agentrun/lib/` | core の bash（`basics`・`container`・`checks`・`launch`・`commands`）。Slurm の命令は使わない（`tests/test_backend_boundary.py`） |
| `runtime/agentrun/lib/run_checked.sh` | run フォルダのスクリプト（`apptainer_exec.sh`・`submit.sbatch`）を、書いたときの SHA-256 と一致するときだけ、1 ブロックとして実行する（違えば exit 126） |
| `runtime/agentrun/safe_files.py` | ホスト側が run フォルダや session store を読み書きするときに、シンボリックリンクをたどらない部品（`write`・`append`・`read`・`no_links`・`prepare_run`。bash からは `write`・`append`・`prepare-run`） |
| `runtime/agentrun/run_views.py` | コンテナの `/workspace` の中の run の置き場所を、各 run の `artifacts/` だけを読み取り専用で並べた眺め（`RUN/.runs-view/`）に差し替える bind を作る |
| `runtime/agentrun/host_sessions.py` | ホストで直接使った会話の一覧・取り込み・同期（`sync-in` は起動前、`sync-out` は終了後に `lib/launch.sh` から呼ぶ） |
| `runtime/agentrun/backend.py` | 起動方法の選択（`AGENTRUN_BACKEND`、`agentrun backend`、`sbatch` の有無）と、backend の Python の読み込み |
| `runtime/backends/` | 起動方法ごとの部品。境界と関数の一覧は [runtime/backends/README.md](../runtime/backends/README.md) |
| `runtime/backends/slurm/` | `srun`・`sbatch`・確保ジョブ（`hold.py`）・`--overlap`（`overlap.py`）・`srun` の見張り（`interactive-runner.py`）・キューへの問い合わせ・wizard の起動先の手順 |
| `runtime/backends/local/` | このマシンでの起動（`local_session.py`：端末の中継、切り離したバッチ、`live/local_job.json`、停止）と、その `ps`・wizard |
| `runtime/agentrun/hold.py`・`overlap.py`・`interactive-runner.py` | 移す前のパスを使うもの（実行中の確保ジョブ、拡張の import）のための入口。消さない |
| `runtime/agentrun/extensions.py` | 拡張の登録・解除と、run ごとの組み込み（マウント、PATH、環境変数、各 CLI のフック設定、共通ルールの写し） |
| `../agent-groupchat/` | 拡張。グループチャット（司会 `moderator.py`、起動と tmux `launch.py`、記録 `chat.py`）。`agentrun group` で動く |
| `../agent-procwatch/` | 拡張の 1 つ目。長時間のプロセスの起動・記録・待機と Stop フック（agentrun とは別のパッケージ） |
| `runtime/agentrun/overseer.py`、`overseer-client`、`overseer_guide.md` | 共有フォルダの設定とプロジェクトの一覧、監督セッションの読み出しサービス、コンテナの中の `agentrun-sessions`、監督セッションの指示 |
| `runtime/agentrun/active.py` | `agentrun ps`（一覧そのものは backend の `ps.py`） |
| `runtime/agentrun/inbox.py` | セッションへの伝言の受信箱（置く・取る・整形）と `agentrun send`。ホスト・コンテナ・フックで共用 |
| `runtime/agentrun/terminal-session.py`、`vendor/` | 対話セッションの端末の中継（Ctrl+Z の続行、入力待ちのセッションへの伝言の貼り付け）。画面を読む `pyte` と `wcwidth` を同梱 |
| `runtime/agentrun/common_util.py` | ホスト側の Python が共有する小さな部品（時間を区切った問い合わせ、起動の登録、ローカルの run の状態、ファイルの書き換え） |
| `common/hooks/shell_words.py` | ガード用のフック（`block_dangerous_command.py`・`check_pip_forbidden.py`・`check_sbatch_forbidden.py`）が使う、コマンド行をシェルと同じように分ける部品。フックではない（各 `hooks.manifest.json` の `ignored`） |
| `runtime/agentrun/history*.py`、`sessions.py`、`obsidian_note.py` | 会話履歴の回収、保存、一覧、書き出し |
| `runtime/agentrun/review*.py`、`agent-review` | 相互監査（設計は [CROSS_AGENT_REVIEW_DESIGN.md](CROSS_AGENT_REVIEW_DESIGN.md)） |
| `runtime/agentrun/wizard.sh`、`wizard_tools.sh` | ウィザード（起動までの流れと、その他の機能のメニュー） |
| `runtime/apptainer/` | コンテナイメージの定義とビルド |
| `common/`、`agents/`、`profiles/` | 全エージェント共通のルール、エージェントごとの設定、実行プロファイル |
| `tests/slurm/docker/` | Docker の疑似クラスタによる結合テスト（`agent-groupchat` も `compose.yaml` の `additional_contexts` で取り込む） |
| `tests/local/` | ローカル版の結合テスト（本物の Apptainer と偽の CLI 入りのイメージ。CI の `local-backend` ジョブ） |
| `tools/migrate-from-v1.sh` | v1.0.0（旧名 `one-node-slurm-agents-capsule`）からの乗り換え |
| `docs/USER_MANUAL.md`、`docs/manual/` | 利用マニュアルの入口と各章。機能を足したら該当する章と、入口の「やりたいことから探す」表を直す |
| `docs/TRUST_BOUNDARY_DESIGN.md` | コンテナから書ける場所と、ホストがそこから受け取るものの守り（残る制約も） |
| `tests/test_trust_boundary.py`、`tests/test_fix_g*.py` | 信頼の境界のテストと、v1.0.0 のレビューの指摘ごとのテスト |
