# 開発の引き継ぎ（WSL → 開発クラスタ）

2026-12-04（v1.0.6）時点の、WSL での開発の最終版の引き継ぎです。これまで agentrun（このディレクトリ）と agent-history（`../agent-history`）は、研究室の WSL マシン（ホスト ID `mizuno-lab-wsl`）で開発してきました。これからは開発クラスタで、**agentrun で起動したセッションの中のエージェント**が開発を担当します（確保ジョブの中に常駐する想定）。つまり、開発担当は自分が開発しているツールの中で動きます。そのための注意を「[agentrun のセッションの中で開発するときの注意](#agentrun-のセッションの中で開発するときの注意)」にまとめました。引き継ぎ時点の最新コミットは、この文書を最後に更新したコミット（`git log -1 -- docs/HANDOVER.md`）で、CI（GitHub Actions の「Slurm capsule tests」）は通っています。

WSL での開発は v1.0.6 で終わりです。各版の内容はリリースノート（[v1.0.1](RELEASE_v1.0.1.md)：v1.0.0 の不具合の修正、[v1.0.2](RELEASE_v1.0.2.md)：tmux の窓、[v1.0.3](RELEASE_v1.0.3.md)・[v1.0.4](RELEASE_v1.0.4.md)：グループチャット、[v1.0.5](RELEASE_v1.0.5.md)：全部止める・全部再開する、[v1.0.6](RELEASE_v1.0.6.md)：まとめて準備する（quick-start）・タブの名前と色・`--name`）と「[最近の大きな変更](#最近の大きな変更)」にあり、ユーザーが使っている de3ffe2 からの入れ替えは [UPGRADE_FROM_DE3FFE2.md](UPGRADE_FROM_DE3FFE2.md) にあります。どの版も実際のクラスタでは確かめていないので、まず「[最初に確かめること](#最初に確かめること)」を進めてください。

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

1. **ステップから GPU が見えるか（いちばん怪しい点）**：確保ジョブの中のセッションは `srun --jobid=<確保ジョブ> --overlap` のステップとして起動します。このとき `--gres` を指定していません（`agentrun` の `interactive_srun_args`、`hold.py` の `dispatch`）。Slurm の版や cgroup の設定（`ConstrainDevices`）によっては、ステップから GPU が見えないことがあります。
   - 開発担当のセッションが GPU のあるパーティションの確保ジョブで動いているなら、**自分のセッションで `nvidia-smi` を実行すれば、対話のステップについてはその場で確かめられます**（実行前に `cat /runs/capsule.yaml` で `hold_job:` を見て、確保ジョブの中にいることを確かめます）。
   - バッチ（`--submit`）のステップは、ユーザーに `agentrun assist --submit --repo <別の作業ツリー> "nvidia-smi の出力を report.md に書いて"` などで確かめてもらいます。
   - 見えなければ、ステップにも `--gres=gpu:<GPU数>` を渡すように直します（どちらも `--overlap` 付きなので、確保ジョブの GPU を共有したまま使えます）。
2. **確保する資源**：ユーザーに `agentrun hold status` と `scontrol show job <ジョブID>` を実行してもらい、パーティションのノードの CPU・メモリ・GPU がすべて取れているかを確かめます。確保ジョブは `--exclusive --mem=0 --cpus-per-task=<ノードのCPU数> --gres=gpu:<GPU数>` で投入します（`runtime/agentrun/hold.py` の `script()`）。パーティションの設定によっては、`--exclusive` や `--mem=0` が拒否されることがあります。
3. **時間の上限**：`--time` を省略すると、パーティションの上限（`sinfo %l`）を使います。上限が `infinite` のパーティションでは時間を指定しません。どちらの場合も、意図どおりに投入されるかを確かめます。
4. **step の名前とコメント欄**：確保ジョブの中で対話セッションを 1 つ起動したあと、ユーザーに `squeue --steps -u $USER` と `scontrol show job <確保ジョブ> | grep Comment` を実行してもらい、step 名が `agentrun-<run 名>`、コメントが `agentrun sessions 1: …` になっているかを確かめます。コメントを書けないサイトでも、確保ジョブのフォルダの `hold.out` に「確保ジョブのコメントを更新できませんでした」が出るだけで、ほかは動きます。
5. **まとめて再開（`hold resume`）**：確保ジョブの中で対話セッションを 2 つ（別のリポジトリで）起動し、ユーザーに `scancel <確保ジョブ>` で終わらせてもらってから、`agentrun hold resume` を実行してもらいます。新しい確保ジョブができ、tmux に 2 つの窓が並んで、どちらも元の会話が再開するかを確かめます。ログインノードに tmux があること、ログインノードの既存の tmux サーバー（環境変数が古いことがある）でも動くことも見ます（窓には実行した端末の環境変数を渡し、古い `SLURM_*` は消しています）。セッションが切れたときの終了コードも見ます（`<run>/live/exit_code.txt`）。疑似クラスタでは 143 でした。v1.0.1 からは、ディスパッチャが確保ジョブの終わりを告げられた時点で `sessions_at_end.json` を書き、ここに載っているセッションは終了コードが 0 でも再開します。0 になる環境でも、2 つとも候補に出るかを確かめてください。
6. **確保ジョブのフォルダ**：既定では、`hold start` を実行したディレクトリの `.agent-runs/.hold/<日時>/` に作ります。計算ノードから見える場所でないと、ディスパッチャが動きません。v1.0.1 からは、セッションのコンテナからは見えません（リポジトリの中なら空に見えます）。
7. **v1.0.1 の守りが実機で効くか**：起動スクリプトの照合（`run_checked.sh`）、`/runs` の起動用ファイルの読み取り専用の重ね、`.agent-runs` の眺め（`run_views.py`）、確保ジョブの鍵の受け渡しは、疑似クラスタ（非特権の Apptainer 1.5.3、ローカルのファイルシステム、計算ノードとホームを共有しない）でしか確かめていません。[UPGRADE_FROM_DE3FFE2.md の「実機で確かめてほしいこと」](UPGRADE_FROM_DE3FFE2.md#4-実機で確かめてほしいこと) の表を、ユーザーに実行してもらってください。とくに、計算ノードの `python3` の版（3.7 以上が必要）、setuid 版の Apptainer や `root_squash` の NFS での読み取り専用の重ね、run の多いリポジトリでの起動時間（run ごとに 1 本の bind が増える）、確保ジョブの鍵が `sbatch` の環境で届くか、です。
8. **tmux の窓で起動する（v1.0.2）**：ログインノードの tmux（3.0 以上の想定）で、ユーザーに次を頼みます。tmux の外で `agentrun assist` を打つと tmux `agentrun` に入り、窓 0 がシェル、窓 1 がセッションになるか。窓 0 からもう 1 つ起動すると窓が増えて移るか。セッションを終えると「Enter で窓を閉じます」が出て閉じるか。`Ctrl-b d` で抜けたあと `agentrun attach` と `agentrun attach RUN_ID` で戻れるか、`agentrun ps` に窓が出るか。ssh を切ってつなぎ直してもセッションが動いているか。タブのクリック（`mouse on`）が手元の端末で効くか。窓を `Ctrl-b &` で閉じたとき、セッションのジョブ（または step）が止まり、`<run>/live/post_exit.log` に後片付けが書かれて `home/` が消えるか。疑似クラスタでは、専用のジョブで起動したセッションの窓を閉じて、ジョブが終わり後片付けが済むことを確かめた。
9. **全部止める・全部再開する（v1.0.5）**：確保ジョブの中のセッション 1 つ、専用のジョブのセッション 1 つ、グループチャット 1 つを動かした状態で、ユーザーに `agentrun stop-all --dry-run` で一覧を見てもらい、`agentrun stop-all` で止めてもらいます。止める順（グループの司会 → モデル → 確保ジョブ → 専用のジョブ）、後片付けを待つこと、`~/.agentrun/stop-all/` の記録を確かめます。続けて `agentrun resume-all` で、グループが先に確保ジョブの中で再開し、残りが tmux `agentrun` の窓で再開するか、グループのモデルが単独の監督セッションとして二重に再開しないかを見ます。stop-all をしないで止まったとき（`scancel` で確保ジョブと専用のジョブを止め、ログインノードのランチャーを `kill -9` する）に、`agentrun resume-all` が途中で切れたものを探して出すかも見ます。疑似クラスタでは、専用のジョブのセッションを止めて再開するところまで確かめた（ノードが 1 つで確保ジョブが `--exclusive` なので、確保ジョブのセッションと専用のジョブのセッションを同時には動かせない）。
10. **まとめて準備する・タブの名前（v1.0.6）**：疑似クラスタでは確かめておらず、単体テスト（自前の tmux サーバーと偽の Slurm）だけです。ユーザーに次を頼みます。
    - 確保ジョブがない状態で、tmux の外から `agentrun quick-start`。ノードの資源が出て確認を求められ、確保ジョブが PENDING から RUNNING になるまで待つか。待っている間の Ctrl+C で「取り消しますか？」が出て、`y` で `scancel` されるか。
    - 動き始めたあと、tmux `agentrun` に `shell`・黄色の `監督·claude`・水色の `group·chat`（agent-groupchat を登録しているとき）が並び、窓 0 に入るか。監督セッションが前回の会話の続きか（前回がなければ新しく）、`agentrun ps` で確保ジョブの中に出るか。
    - もう一度 `agentrun quick-start` を実行して、窓が増えないか。`agentrun group stop` で `group·chat` のタブも消え、司会と入力欄のプロセスがログインノードに残らないか（`ps -u $USER -f | grep agentgroup`）。
    - `agentrun stop-all` → `agentrun resume-all` で、監督セッションが確保ジョブのセッションとして、グループが `group·chat` のタブをつなぎ直して再開するか。
    - タブの色が、ユーザーの tmux（版と `~/.tmux.conf`）で読めるか。中黒 `·` と日本語の名前（`agentrun assist --name '損失の調査'`）が、手元の端末で崩れずに出るか。名前が `agentrun history` の一覧に出るか。

ほかに、実機での確認がまだ少ない機能があります。

- 監督セッション（`agentrun overseer`）。疑似クラスタでは、parent のホームが計算ノードから見えない構成で、別プロジェクトの一括実行のセッションログ・会話・報告書を、3 種のエージェントのセッションから `agentrun-sessions` で読めること、セッションの終了でサービスが止まることを確かめました（エージェントは固定のテストデータ）。実際のクラスタでは、ユーザーに `agentrun shared set <作業領域の中のフォルダ>` を実行してもらい、いくつかのプロジェクトでセッションを使ったあと、`agentrun overseer` で「今週の進捗は？」と尋ねて、答えの出どころが正しいかを確かめてください。読み出しサービスは計算ノードの `python3`（3.9 以上）で動きます。srun はログインノードの `PATH` を引き継ぐので、ふつうはログインノードと同じ `python3` です。足りなければ起動時に版を表示して止まります（`SLURM_EXPORT_ENV=NONE` のサイトでは要確認）。

- **セッションへの伝言**（`agentrun send`、監督セッションの `agentrun-sessions send`、procwatch の終了の通知。設計は [SESSION_MESSAGES_DESIGN.md](SESSION_MESSAGES_DESIGN.md)）。手元では、3 種の CLI を tmux の中で端末の中継越しに動かし、入力待ちのときに伝言が貼り付けられて送信されること、書きかけの文があると待つことを確かめました。実際のクラスタ（`srun --pty` と Apptainer の中）では未確認です。ユーザーに次を頼んでください。
  - 対話セッションを起動し、別の端末から `agentrun send <run> "1+1 を答えて"` を送る。入力しないで 1 分待つと入力欄に貼り付けられて送信されるか。文字を打ちかけのままだと届かず、送信して返答が終わってから 1 分後に届くか。
  - v1.0.1 から：起動したばかりで何も打っていない対話セッションと、`/model` のメニューを開いて閉じただけのセッションにも、画面が 120 秒静かなら届くか（`AGENTRUN_RELAY_IDLE_AFTER_ENTER`）。
  - その対話セッションで Ctrl+Z・Ctrl+C・端末の大きさの変更・`/exit` が今までどおりか。おかしければ `AGENTRUN_TERMINAL_RELAY=0` で中継を外せる（`live/terminal_relay.log` を見る）。
  - 監督セッションで「全部のセッションに進み具合を聞いて」と頼み、返答が集まるか。
  - agent-procwatch を入れた対話セッションで `procwatch start` したプロセスが終わったとき、通知が届くか。
  - 画面の入力欄の見分け方（`terminal-session.py`）は CLI の版に依存します。CLI を更新して届かなくなったら、そこを直します（届かない間も、伝言は作業中・返答の終わりにフックで届きます）。
- **グループチャット**（拡張 `../agent-groupchat`、`agentrun group`。設計は [GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md)）。疑似クラスタでは、確保ジョブの中で偽の CLI 3 つと司会を tmux から起動し、入力欄の発言から代表の結論までと、`group stop` → `group resume` で続きから話せることを確かめました。手元では、司会が組み立てる発言を実際の 3 つの CLI（画面なしの実行）に渡して、1 回の話し合いを通しました。実際のクラスタで、tmux・`srun --pty`・中継を通した形は未確認です。ユーザーに次を頼んでください。
  - `agentrun extension add ~/workspace/my-env/agent-groupchat` のあと `agentrun group start`。4 つの窓ができ、3 つのモデルが起動して入力待ちになるか。
  - 入力欄で短い質問をして、代表 → ほかの 2 つ → 代表の結論まで進むか（各モデルの窓に、文が貼り付けられて送信される様子が見えるか）。`/stop`・`/lead codex` が効くか。
  - `agentrun group stop` のあと `agentrun group resume` で、前の会話の続きから話せるか。
  - 再開した対話セッションは、起動直後から入力待ちとして扱うようにした（`live/.agent_stopped_at` を起動前に書く）。ふつうの `agentrun resume` のセッションにも、1 分後に伝言が届くかを見てください。
  - v1.0.3 から（[RELEASE_v1.0.3.md](RELEASE_v1.0.3.md)）：
    - グループの claude の窓で「ほかのセッションを一覧して」と頼み、`ListAgents` と `SendMessage` が拒否されるか（監督セッションの Claude の `permissions.deny`）。ふつうのセッションではサブエージェントが今までどおり使えるか。
    - 入力欄で `@codex 一言で` と書くと codex だけが答えるか。「了解」だけでは誰も答えないか。代表が `→ codex` と書いたとき、次の周が codex だけになるか。
    - Codex のターンのあと、チャット窓に「codex の利用枠：…」が出るか（出なければ、うちの Codex の版は rollout に `rate_limits` を書いていない。`/quota` で「分かりません」と出る）。
    - 利用枠の上限やログイン切れのとき、そのモデルが「返事なし」になって休むか。Claude なら 30 分待たずに分かるか（`StopFailure` フックが `live/.agent_failed_at` を書く）。Codex と agy の、利用枠の上限のときの返答の文言と、会話の記録に何が残るかを見て、`agent_groupchat/replies.py` の `ERRORS` を合わせてください。
    - v1.0.4 から（[RELEASE_v1.0.4.md](RELEASE_v1.0.4.md)）：`/blind on` で 3 つのモデルが同時に動くこと（確保ジョブの CPU とメモリが足りるか）と、互いの答えを見ずに答えるか。`/propose` で案が名前を伏せて並び、`/pick` で明かされるか。各モデルが `【メモ】` を使うか、使ったときにほかのモデルの窓に出ないか。
    - モデルの窓で確認のダイアログを出したまま待たせ、5 分で「記録が動いていません」が出るか、`/skip` で次に進めるか、あとでダイアログに答えると、その返事が「遅れて届いた返事」として残るか。
- `/clear` のあとの会話を別ノートに分ける処理（`history_index.py`）。
- 3 つのエージェントによる相互監査（cross-review）。`916860b` で受け付ける書き方を広げた（`reply_to` の省略、`answers` の直接指定、元のパスでの `evidence`、`agent-review wait`）。実際のエージェントで監査を 1 往復させ、エラーで呼び直すことが減ったかを見てください。
- セッションログの返答の途中の行（`common/hooks/session_log.py`）。Claude Code は実際に起動して確かめました。Codex（PostToolUse の `additionalContext`）と Antigravity（PreInvocation の `injectSteps`）は、単体テストと CLI の仕様の確認だけです。`AGENTRUN_SESSION_LOG_INTERVAL=1`（1 分）で起動し、数分かかる作業を頼んで、`/runs/live/session_log.md` に「（途中）」の行が増えるかを確かめてください。開発担当が Codex か Antigravity なら、自分のセッションのログでも確かめられます。
- 対話セッションの最初の返答（指示待ちの返事）にログの行を書かせない処理（`live/.session_log_waiting`）。単体テストだけです。3 種のエージェントで対話セッションを起動し、最初の返事のあとに `session_log.md` が空のままで、次の依頼から行が書かれるかを確かめてください。
- 拡張 agent-procwatch のフック。手元では 3 種のエージェントを実際に起動し（agentrun の外で、各 CLI の設定にフックを書いて）、PreToolUse のフックが `nohup … &` を拒むとエージェントが `procwatch start` に切り替えること、Stop フックが実行中のプロセスの終了までエージェントを待たせ、記録された終了コードを報告させることを確かめました。使い方の文をプロンプトに入れた Claude Code では、3 回とも最初から`procwatch start` を使い、拒否は起きませんでした。agentrun のコンテナの中での組み込み（Codex は run の `~/.codex/hooks.json` が `/etc/codex/requirements.toml` の管理フックと並んで読まれるか、Antigravity は run 用の `hooks.json` の写しが読まれるか）は、単体テストだけです。`agentrun extension add ~/workspace/my-env/agent-procwatch` で登録し、各エージェントで「`sleep 120` を `nohup … &` で起動したらすぐ終われ」という一括実行を投入して、拒否されて `procwatch start` に切り替わり、終わるまで待ってから終わるか（`live/processes/*.json` に終了コードがあるか）を確かめてください。

## agentrun のセッションの中で開発するときの注意

### コンテナの中でできること・できないこと

- 開発担当はコンテナ（`apptainer exec --containall`）の中で動きます。見えるのは `/workspace`（`--repo` で指定した作業ツリー）と `/runs`（自分の run ディレクトリ）だけです。
- v1.0.1 から、`/runs` の起動用のファイル（`apptainer_exec.sh`・`submit.sbatch`・`launch.json`・`session.json`・`extensions.json`・`capsule.yaml`・`overseer.json`・`saved_settings/`）は読み取り専用です。`/workspace` の中の `.agent-runs` は、各 run の `artifacts/` だけが読み取り専用で見えます（`latest`・ほかの run の `live/`・`.sessions/`・`.hold/` は見えません）。ほかの run の様子は、ユーザーにログインノードで見てもらうか、監督セッションに聞きます。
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
  - 開発用の clone は `main` のままで作業し、`main` に push します。
- 変更を普段使いの agentrun に入れるのは、push のあと、ユーザーがそのチェックアウトで `git pull` したときです。反映される時期は、変更したものによって違います。
  - `agentrun`（bash）と `wizard.sh` の変更は、次に起動したものから効きます。
  - hooks・skills のフォルダの中のファイルと `runtime/agentrun`（コンテナの `/opt/agentrun`）の変更は、`git pull` した時点で、動いているセッションにも効きます。フォルダごと読み取り専用で bind しているためです。
  - `common/AGENTS.md`（`CLAUDE.md` などの実体）の変更と、フックの登録（どのフックを呼ぶか。起動のときに run ごとの `settings.json` を作ります）の変更は、次に起動したセッションから効きます。ファイル単位の bind は、起動したときのファイルを見続けるためです。
  - `hold.py`・`hold_entries.py` の変更は、確保ジョブを作り直すまで効きません（ディスパッチャは確保ジョブの中で動き続けるため）。キューの JSON の形式を変えるときは、古いディスパッチャが動いている場合のことも考えます。
  - 開発担当自身に変更を効かせるには、セッションを終えて `agentrun resume` し直してもらいます。
- 確保ジョブを解放する（`agentrun hold stop`）か、確保した時間が切れると、開発担当のセッションも終わります。作業の途中経過はこまめにコミットし、`/runs/live/current_task.md` を更新しておきます。終わったら、ユーザーに `agentrun resume` で再開してもらいます。
- 同じリポジトリでは、同時に 1 つのセッションしか動かせません（`.agentrun.lock`）。開発担当が使っている作業ツリーで、テスト用のセッションを起動することはできません。ユーザーにテストの起動を頼むときは、開発用の clone 以外のリポジトリか作業ツリーを `--repo` に指定してもらいます。
  - 変更を実機で試すには、ユーザーに開発用の clone の `runtime/agentrun/agentrun` を直接実行してもらいます。その場合、ほかのリポジトリを `--repo` に指定してもらいます。
  - ただし、`.sif` と `secrets/` は git で管理していないので、開発用の clone にはありません。普段使いのチェックアウトの `runtime/apptainer/base-system.sif` と `secrets/gh.env` を、シンボリックリンクで用意してもらいます。
- 確保ジョブの CPU・メモリ・GPU は、ほかのセッションと共有しています。重いテストを何本も並べて走らせないでください。

### 互換性

- **以前の版で作った run を resume できるようにしておく。** run ディレクトリの形式（`capsule.yaml`、`live/` の中のファイル、制御ファイル）を変えるときは、古い run を resume できること（後方互換）を確かめます。開発担当のセッション自身も、古い版で作られた run です。確保ジョブを追加したときは、変更前の版で作った run を resume できることを確かめました。
- 作業ログや一時ファイルは、リポジトリ直下の `tmp/` か `/runs` に置きます（`tmp/` はコミットしない）。

## テストの回し方

このディレクトリ（`install.sh` があるディレクトリ）で実行します。

```bash
python3 tests/run_parallel.py                             # ユニットテストを 1 件ずつ別のプロセスで並列に実行（約 1 分。順に回すと約 6 分）
uv run --no-project python -m unittest discover -s tests -p 'test_*.py'   # 同じテストを順に実行（v1.0.6 の時点で 705 件、v1.0.5 では 676 件、v1.0.4 では 651 件、v1.0.3 では 643 件、v1.0.2 では 635 件、v1.0.1 では 622 件。v1.0.1 で、Python 3.9 でも、コンテナの中で動く `review_launch`（`tomllib` を使う）と、それを読み込む `test_v101_g5_review` 以外は通ることを確かめた）。コンテナの中で実行できる
tests/slurm/docker/run.sh                                 # Docker の疑似クラスタ（Slurm + Apptainer）と、全ユニットテスト（並列）。Docker が必要
tests/slurm/docker/run.sh ClusterTests.test_hold_job_keeps_sessions_independent_and_runs_batch_inside   # 1 件だけ
```

- テストは、ほかのテストの実行順や import に頼らずに単独で通るように書く（`run_parallel.py` は 1 件ずつ別のプロセスで動かす）。
- v1.0.2 から対話セッションは既定で tmux の窓で動く。`run_parallel.py` と疑似クラスタの `test_cluster.py` は `AGENTRUN_TMUX=off` にし、`TMUX` を外してから動かす（既存のテストはその場で起動する前提）。`python -m unittest` で直接回すときに、tmux の中で、端末を使うテストを動かすなら `AGENTRUN_TMUX=off` を付ける。窓のテスト（`tests/test_tmux_windows.py`）は、自前の tmux サーバー（`TMUX_TMPDIR`）で動かす。
- v1.0.1 の修正のテストは `tests/test_v101_g*.py`（グループチャットと procwatch の分は、それぞれのフォルダの `tests/test_v101_g7_extensions.py`）。多くは、v1.0.0 のコードに当てると失敗する（修正前の問題が起きる）ことを確かめてある。実際の Apptainer を使うテスト（`RealContainerTests`）は、`apptainer` と環境変数 `AGENTRUN_LOCAL_E2E_IMAGE`（使う `.sif`）がなければ skip される。
- 計算ノードのホスト側で動く Python（`safe_files.py`・`run_views.py`・`common_util.py`・`hold.py`・`hold_entries.py`・`all_sessions.py`・`quick_start.py`・`run_names.py`・`tmux_windows.py`（この 4 つはログインノードだけで動くが、同じ部品を使う）・`run_settings.py`・`overseer.py`・`history_index.py` など）は、Python 3.7 でも構文エラーにならないように書く（`from __future__ import annotations` を使い、3.8 以降の構文を避ける）。
- `mcp` パッケージがない Python では、MCP のテストは skip される。`jq` と `uv` がない場合も、一部のテストが skip される。
- 疑似クラスタには Docker が必要で、コンテナの中からは実行できない。push して CI に任せる。CI は `one-node-slurm-agents-capsule/**`・`agent-groupchat/**`・`agent-procwatch/**` を変更したときに動く（`docs/` と README だけの変更では動かない。同じブランチに新しく push すると古い実行は止まる）。疑似クラスタのテストは、かかった秒数（`test_cluster.py` の `SECONDS`）で釣り合う 3 組に分けて別々の仕事で、ユニットテストはもう 1 つの仕事で並行に動く。時間のかかるクラスタのテストを足したら `SECONDS` に秒数を足す（ないと 5 秒として数える）。ログは失敗した仕事のものだけ上げる。`tests/test_v106_quick_start.py` は本物の agent-groupchat（隣のフォルダ）を動かすが、疑似クラスタにはこのディレクトリしか写さないので、そこでは該当のテストを skip し、ユニットテストの仕事でランナーの上でも直接動かす。`gh run list -L 3` で結果を見る。CI のランナーは CPU が少ないので、CPU 数に依存するテストは、ランナーの CPU 数が少なくても通るように書く（`a9477fa` で直した）。
- 実際のクラスタで行う検査は `tests/slurm/` にある（ログインノードで実行するので、ユーザーに頼む）（[tests/slurm/README.md](../tests/slurm/README.md)）。
- ウィザードのテストは、質問の順番どおりに答えを並べる。質問を 1 つ足したら、`tests/test_wizard.py`、`tests/test_wizard_tools.py`、`tests/slurm/docker/test_cluster.py` の答えも足す。ウィザードの質問文は 1 行にする（テストが質問を行単位で見つけるため）。

## Obsidian の Vault との取り決め

`agentrun history export-md` と `agent-history export-md` が書き出すノートは、ユーザーの Obsidian の Vault に常駐するエージェントが読み取ります。ユーザーが両方のエージェントのやり取りを仲介しています。次のことを守ってください。

- frontmatter のキーを足したり名前を変えたりするときは、リリースの前にユーザー経由で Vault 側に知らせる。
- ノートを書き直すときも、`date`、`title`、`session_id`、`agent`、`project` の値と、ファイル名は変えない。
- ノートの形式を変えて FORMAT の番号を上げたら、push の知らせに新しい番号を書く（agent-history は現在 FORMAT=3、agentrun は FORMAT=10）。agentrun の FORMAT 10 は Orchestration の件数とタスクごとの折りたたみを追加。frontmatter と既存の `delegate` マーカーはそのまま。
- `host` が決まらないときは、キーもタグも書かない（空の値や `unknown` は書かない）。ホスト ID は `david02`、`miyabi`、`home-wsl`、`mizuno-lab-wsl` の 4 つ。`david02` は agentrun のノートにだけ使う。
- agentrun のノートの `host` は、`agentrun history host set david02` で登録した名前だけを使う（`~/.agentrun/history/config.json`）。クラスタで書き出す前に 1 回登録しておく。ログインノードのホスト名は使わない。
- 書き出し先は Vault の外に置く。Vault はフォルダの直下だけを読む（サブフォルダは読まない）ので、サブフォルダに分ける設定を足すなら既定はオフにする。
- agentrun のノートに `archive_host` を出すときは、先に Vault 側に知らせる。
- 書き出したノートは、内容で照合して更新する（agent-history は `session_id` と `agent`、agentrun は `archive_id`、`/clear` で分けたノートは加えて `conversation_id`）。Obsidian 側で名前を変えたり移動したりしたノートも、そのまま更新される。

## 最近の大きな変更

新しいものから順に並べます。詳しくは `git log` を見てください。

| コミット | 内容 |
| --- | --- |
| v1.0.6 の後（未リリース） | **止めるときの後片付け**（2026-12-09 にクラスタで、`stop-all` が 15 分待ち続けた件）。(1) 対話セッションの一時 home の削除（`process-cleanup.sh` の `_agentrun_cleanup_home`）は、ホスト側のランチャーからは `AGENTRUN_HOME_CLEANUP_DETACH=1` で呼び、home を `RUN/.home-removing` に改名してすぐ消えたことにし、`setsid rm -rf` を 8 秒だけ待って、終わらなければ裏で続ける（uv や torch のキャッシュで数 GB になった home は共有ファイルシステムで 15 秒では消えなかった）。消せなければ home に戻して exit 1。ジョブの中の後片付け（バッチ・smoke test）は step の終わりで rm が殺されるので、今までどおりその場で消す。(2) 消せなかったとき、ランチャーが `live/home_cleanup_failed.txt`（`safe_files.py write`）を書き、`common_util.live` はそれを終わったものと見る（`home_left` で一覧にし、`stop-all` が「rm -rf で消してください」と出す）。(3) agent-groupchat の `group stop` は、後片付けの終わっていないメンバーがいれば tmux セッションを閉じない（閉じるとランチャーが途中で切れ、codex の home が残った）。`group.json` の `tmux` は残すので、もう一度 `group stop` すると閉じる。テスト：`tests/test_v107_cleanup.py`、agent-groupchat `test_v105_lifecycle` に 1 件 |
| v1.0.6 | **まとめて準備する・タブの名前**（`agentrun quick-start`。`runtime/agentrun/quick_start.py`・`run_names.py`。[RELEASE_v1.0.6.md](RELEASE_v1.0.6.md)、[manual/sessions.md](manual/sessions.md#quick-start)）。quick-start は、確保ジョブ（今ある RUNNING・PENDING のものを使うか、`hold.start` で作って `hold.wait_running` で待つ。待つ間の Ctrl+C で取り消すかを尋ねる）、tmux `agentrun`（`agentrun tmux off` でも作る）、監督セッションの窓（`overseer resume` で、共有フォルダの作業フォルダの、同じエージェントのいちばん新しい、グループに属さない監督セッションの続き。窓の属性 `@agentrun_active` と `hold.runs_on` で二重に起動しない）、グループチャット（`agentrun group resume --or-start --link`）を用意し、窓 0 に入る。既定は `~/.agentrun/quick-start.json`。タブの名前を `tmux_windows.window_label` にまとめた（`<フォルダ>·<エージェント>`、同じフォルダ名の別リポジトリは `<親>/<フォルダ>·…`、`監督·…`、`group·chat`。`clean_name` は表示できる Unicode を残し、制御文字と `#` を除いて 40 桁まで）。窓に `@agentrun_kind`（`session`・`overseer`・`group`）と `@agentrun_repo` を付け、監督とグループの窓だけ `window-status-format` に色を付ける。窓の見分けは今までどおり `@agentrun_run` だけ。`--name`（`assist`・`overseer`・`resume`）の名前は `~/.agentrun/run-names.json`（run の実パス → 名前）と、会話履歴の名前（`history_index` の `archive_key(run.parent, session_key)`、`/clear` で分かれた会話の再開ならその部分の `~ID` 付きの鍵。`history rename` と同じ形）に書く。再開は元の run の名前を引き継ぐ（終わりに `<run ID>_<題>` に改名された run も、`session.json` の `run_id` で元の鍵に当てる）。quick-start は、会話の保存がない監督セッションの run を続きに選ばず、「まだ動いている」は `sessions.running_with`（Slurm）で決め、動いているグループがあれば `--new` でも `group start` を呼ばない。tmux がなければ確保ジョブを作る前に止まる。agent-groupchat は `--link`（`tmux link-window` で、印 `@agentrun_group_window` の付いたチャットの窓を `agentrun` につなぐ）と `--or-start`。`kill-session` はほかのセッションにつないだ窓を残すので、`stop` と `forget_session` が `kill-window`（窓の ID で）でつないだ窓も閉じる。wizard は最初のメニューに「作業を始める（quick-start）」を足し（最後に足したので、前からある番号は変わらない）、対話セッションの起動・再開のたびに名前を尋ねる（質問が 1 つ増えた）。README は、初めて使う人が上から読めるように組み直した（はじめかた → 毎日の始め方（quick-start）→ tmux の基本操作 → よく使うコマンド → できること → マニュアルの章）。引き継ぎ・入れ替え手順・リリースノート・設計の文書は、末尾の「開発・運用向けの文書」にまとめた |
| v1.0.5 | **全部止める・全部再開する**（`agentrun stop-all`・`agentrun resume-all`。`runtime/agentrun/all_sessions.py`。[RELEASE_v1.0.5.md](RELEASE_v1.0.5.md)、[manual/sessions.md](manual/sessions.md#stop-all)）。stop-all は、動いているもの（拡張の項目、確保ジョブ、専用のジョブ・重ねたジョブの対話セッション）を `~/.agentrun/stop-all/<日時>.json` に記録してから、その順に止め、後片付けを待つ。対象は起動の登録（`~/.agentrun/active-runs`）にあり、Slurm がその run の名前のジョブ・step として示すものだけ（run のフォルダはコンテナから書けるため）。resume-all は、まだ再開していない記録を全部まとめ、拡張の項目 → 確保ジョブのセッション（`hold resume` と同じ窓、パーティションごとに 1 つの確保ジョブ）→ それ以外（`resume RUN --no-hold`）の順に、tmux `agentrun` の窓で再開する。記録がないか `--scan` なら、終わった確保ジョブの `hold.stranded`、後片付けの前に止まった登録済みの run、拡張の `stranded` から探す。`stop-all/resume.lock` を一覧を作る前から記録を書くまで持ち、`hold.resume_lock` の中で再開済みかを確かめ直すので、`hold resume` と同時でも二重に再開しない。拡張に `lifecycle`（`running`・`stranded`・`stop`・`resume`）を足し、グループチャットが使う（`agent_groupchat/lifecycle.py`）。項目の `runs` は本体が単独では再開しない。`hold.py` は `ensure_hold_job`・`open_resume_windows`・`resume_lock` などに分けた（`hold resume` の動きは同じ）。あわせて、`group stop` が別のグループの tmux を閉じることがあった不具合（`@agentrun_group` の印で持ち主を見分け、閉じたら `group.json` の `tmux` を消す）と、深く入れ子の JSON で `sessions.read_json` が落ちる問題を直した。 |
| v1.0.4 | **グループチャットの話し合いの形と、コードの整理**（[RELEASE_v1.0.4.md](RELEASE_v1.0.4.md)、[GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md)）。`/blind`（全員が互いを見ずに同時に答える回。`SessionAsker.send`/`receive` で全員に送ってから順に待つ）、`/propose` と `/pick`（名前を伏せた案、`votes.jsonl`）、`/fuse`（まとめ方）、`【メモ】`（ユーザーだけへの本音、種類 `memo`）、`/whisper`（種類 `whisper`）、`/devil`、`/role`。司会の 1 ターンを `prepare`・`outcome`・`record` に分け、`together()` で同時に尋ねる。。あわせて、機能を変えずにコードを整理した（`moderator.py` を 7 つのモジュールに分ける、`overseer_shared.py`・`history_notes.py`・`hold_entries.py`・`review_schema.py`・procwatch の `shellscan.py` を分ける、`agentrun` の重複（認証ファイルの一覧、`#SBATCH` の見出し、`capsule.yaml` の行、ロックの確かめ）を関数にまとめ、埋め込みの Python を `run_settings.py container-config`・`safe_files.py copy-goal` へ移す、使われていない関数を消す、テストの `write_jsonl` を `tests/support.py` に共有）。動きの変わる直しは 2 つ：`agentrun send --wait` が、ターンがエラーで終わったセッションでトレースバックを出して止まっていたのを、ほかの終わり方と同じく表示して終了コード 1 にした。計算ノードでも動く `run_settings.py` と `history_index.py` の `str.removeprefix`（Python 3.9 から）を、3.7 でも動く書き方にした |
| v1.0.3 | **グループチャットの守りと、返事のないターン・Codex の枠・名指し**（[RELEASE_v1.0.3.md](RELEASE_v1.0.3.md)、[GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md)）。エージェント同士の会話を扱う他のシステム（約 80 件）を調べ、取り入れたもの。A：監督セッションの Claude に `SendMessage`・`ListAgents` の deny と `isolatePeerMachines`（`generate_container_config`、`run_settings.GUARDS`）。司会が発言の本文の行を `│ ` で始めて渡す（ユーザーの行のなりすまし防止）、表示の前に制御文字を除く（`chat.printable`）、受信箱の `clean()` が bidi 制御文字などを除く、結論は代表だけ、省くときにユーザーの発言を残す。B：返事のないターンを種類 `missing` で記録（空・エラーの文言・`Failed`・時間切れ・`/skip`）、休ませる（`resting`）と `/rejoin`、Claude の `StopFailure` フック（`session_log.py` → `live/.agent_failed_at` → `overseer.TurnFailed`）、遅れて届いた返事（`late`、`pending`）、記録が 5 分動かない知らせ（`overseer.activity`）、中継の `live/.delivery_unconfirmed`、Codex の rollout の `rate_limits`（`overseer.rate_limits`、`/quota`）。C：`@名前`、相づち、代表の `→ codex`、`/mute`、`/budget`、結論の見出し（`fields`）、指示の改善。あわせて、tmux の窓のテストの後片付けが、負荷の高いときにシェルの履歴の書き込みと競合して失敗することがあったのを直した。 |
| v1.0.2 | **対話セッションを tmux の窓で起動する**（`runtime/agentrun/tmux_windows.py`。[TMUX_WINDOWS_DESIGN.md](TMUX_WINDOWS_DESIGN.md)、[RELEASE_v1.0.2.md](RELEASE_v1.0.2.md)）。`run_interactive_session` の入口で `tmux_windows.py want` に尋ね、窓で動かすなら、残り（ロック・srun・後片付け）を `agentrun __window-session` として tmux セッション `agentrun` の新しい窓で動かす。メニュー・確認・run フォルダの準備は打った端末で済ませる。窓の属性 `@agentrun_run`（ホストが書く）で `agentrun attach RUN` と `agentrun ps` が窓を探す。`--no-tmux`・`AGENTRUN_TMUX`・`agentrun tmux on|off`。`hold resume` の窓も `agentrun` に並べ、Enter で閉じる。コマンドで始まった窓（`hold resume`・グループチャット・利用者のスクリプト）の中ではその場で動かす（グループチャットは `AGENTRUN_TMUX=off` も付ける）。あわせて、端末が切れた（SIGHUP）ときの後片付けが、端末への書き込みの失敗で途中で止まり `home/`（認証情報）が残っていた不具合を直した（後片付けの表示を `live/post_exit.log` に書く）。テストは既定で窓を使わない（`run_parallel.py` と `test_cluster.py` が `AGENTRUN_TMUX=off` にする）。 |
| v1.0.1 | **v1.0.0 の不具合の修正**（[RELEASE_v1.0.1.md](RELEASE_v1.0.1.md)）。中心は、コンテナから書ける場所（`/runs`・`/workspace`）のファイルをホストが信用していた問題。起動スクリプトを SHA-256 で照合して一度に読んでから実行する（`run_checked.sh`。合わなければ終了コード 126）、`/runs` の起動用ファイルを読み取り専用で重ねる、リポジトリの中の `.agent-runs` を各 run の `artifacts/` だけの眺めに差し替える（`run_views.py`。置き場所は `~/.agentrun/runs-folders` に記録）、`launch.json` の SHA-256 を `~/.agentrun/launch-digests` に記録して記録のない run の再開では確認を増やす、ホストが run のフォルダを読み書きするときリンクをたどらない（`safe_files.py`）、確保ジョブの投入に HMAC で署名する（鍵は `~/.agentrun/hold-keys/`）、`hold resume` の窓のスクリプトとグループチャットの環境変数をコンテナから見えない場所に置いてすぐ消す、グループのフォルダを共有フォルダの `groups/` に移す。ほかに、ガードのフック（`shell_words.py` でコマンドを分けて調べる）、`record_file_changes.py`、再開（実行中の会話を止める、確保ジョブ・overlap の資源を引き継がない、ガードを今の定義に戻す）、受信箱の検査と中継の制御文字、監督セッションの読み取りと送信記録、会話履歴の壊れた行、相互監査のスナップショット、procwatch のフック、2 つのスキルを直した。計算ノードのホスト側 `python3` は 3.7 以上が必要。de3ffe2 から入れ替える手順は [UPGRADE_FROM_DE3FFE2.md](UPGRADE_FROM_DE3FFE2.md)。レビューの low の指摘は見送った |
| `8d18877` の次 | **グループチャットと、その部品**。拡張 `agent-groupchat`（`agentrun group`）で、ユーザーと 3 つの監督セッションが話し合う。司会は確保ジョブの step、各モデルは tmux の窓の対話セッションで、発言は受信箱の種類 `group` で届け、返答は会話の記録から読む。本体には汎用の部品を足した：拡張のコマンド（`commands`。`agentrun NAME` と wizard の「拡張の機能」）、`agentrun send --wait`（`overseer.wait_reply`）、`AGENTRUN_RUN_DIR_FILE`、監督セッションの印の `group`（伝言を送れない）、監督セッションはリポジトリのロックを取らない（同時に複数動かせる）、再開した対話セッションは起動直後から入力待ちとして扱う。あわせて利用マニュアルを `docs/manual/` の 11 の章に分け、`USER_MANUAL.md` を入口（やりたいことから探す表）にし、README を概要だけにした。[GROUP_CHAT_DESIGN.md](GROUP_CHAT_DESIGN.md) |
| `1de95ae`・`8d18877` | **セッションへの伝言**。実行中のセッションの受信箱（`live/inbox/`）に伝言を置き、作業中はフック（`session_log.py`）が、入力待ちの対話セッションには端末の中継（`terminal-session.py`）が届ける。送り手はユーザー（`agentrun send`、wizard）、監督セッション（`agentrun-sessions send`。ユーザーの直前の発言からの引用を照合し、頼まれたときしか送れない。`sent --wait` で返答を集める）、procwatch（対話セッションで、起動したプロセスの終了を知らせる。引き継ぎ文書にあった「プロセスの終了でエージェントを起こす」）。中継は人の入力が 60 秒なく、書きかけの文がない（キーの数と画面の両方で確かめる）ときだけ貼り付ける。[SESSION_MESSAGES_DESIGN.md](SESSION_MESSAGES_DESIGN.md)、[USER_MANUAL.md の伝言の節](manual/overseer.md#messages) |
| `2a095e5`〜 | **整理と高速化（機能は変えていない）**。起動 1 回で立ち上げる Python を減らした（dry-run 8→3、起動の準備 11→7。生成するスクリプトは 1 バイトも変わらないことを確かめた）。wizard の run メニュー、再開時の設定の読み込み、`doctor` の FUSE の確認、会話の書き出し（`export-md`）、監督セッションの読み出し、ファイル変更のフックも、同じ処理の繰り返しを減らした。3 つのエージェントのフック定義の検証・同期を 1 つの実装にまとめ、`validate`・`verify-run`・`doctor` の `[OK]`/`[FAIL]` の行も 1 つの関数で出す（出力は壊れた設定を含めて変更前と一致）。ホスト側の Python で何度も書かれていた Slurm への問い合わせ・起動の登録・ファイルの書き換えなどを `common_util.py` に集めた（古い名前でも import できる）。同じ内容だった `agents/codex/config.assist.toml`・`config.experiment.toml` を消した（置けば今までどおりそのモードで使う）。`tests/run_parallel.py` でテストを 1 件ずつ並列に回す（約 6 分→約 1 分）。`profiles/*.yaml` を実際の既定値（experiment・campaign は 8 時間）に合わせ、`git_push` の禁止を消した（テストで一致を確かめる）。 |
| `916860b` | **相互監査の呼び出しを失敗しにくくした**。過去のセッションの実際の呼び出し 434 回のうち 58 回の失敗を調べて直した。弾かれた回答の `include` が読み取り専用の写しを残し、以後同じファイルを付けた回答がすべて「Permission denied」→「completion is uncertain」になっていた不具合を直した（先に確かめてから書く）。回答の `evidence` に元のパスやリポジトリ内のパスも使える。`reply_to` を省略でき（待っている質問は 1 つ）、`answers` を直接渡せ、JSON の文字列も受け付ける。指摘のなかったラウンドの再監査は `response` なしでよい。エラーは次に何をすればよいかを言う。CLI に `agent-review wait`（質問が来るか終わるまで待って要約と次の操作を表示）、`reply --message --wait`、`recheck --response-json` を足した。スキル（`common/skills/cross-review/SKILL.md`）の冒頭に手順の表を置いた。 |
| `41c8098` の次 | **終わった確保ジョブのセッションをまとめて再開**（`agentrun hold resume`、`hold.py` の `resume_all`）。確保ジョブの時間切れや解放で途中で切れた対話セッションを、前と同じ条件の新しい確保ジョブの中で、それぞれ保存済みの設定で再開する。1 セッション 1 窓で tmux（セッション名は当時 `agentrun-resume`。v1.0.2 から `agentrun`。窓は「リポジトリ名-エージェント」）に並べる。ディスパッチャが 30 秒ごとに書く `sessions.json` と、`live/exit_code.txt` の時刻・値で対象を決め（どちらも共有ファイルシステムの時刻なので、ノード間の時計のずれに影響されない）、再開済みのもの（同じ `session_key` の新しい run があるもの、`resumed.json` にあるもの）は除く。同時実行はロックで防ぐ。一括実行は一覧に出すだけ。確保ジョブのフォルダを `~/.agentrun/hold-folders.txt` に記録する。[USER_MANUAL.md の確保ジョブの節](manual/sessions.md#hold) |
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
| `runtime/agentrun/agentrun` | 本体（bash）。引数の解釈、srun や sbatch での起動、各コマンドの入口 |
| `runtime/agentrun/hold.py` | 確保ジョブ（作成、選択、キュー、ディスパッチャ、状態の表示、停止、`hold resume`） |
| `runtime/agentrun/hold_entries.py` | 確保ジョブのフォルダの中でディスパッチャが信用するもの：署名付きのキュー・参加者・開始の記録と HMAC の鍵（`~/.agentrun/hold-keys`）、`hold-folders.txt`、セッションの記録（`sessions.json`）。名前はすべて `hold.py` からも読める |
| `runtime/agentrun/overlap.py` | 実行中のジョブに重ねて起動する `--overlap` |
| `runtime/agentrun/extensions.py` | 拡張の登録・解除と、run ごとの組み込み（マウント、PATH、環境変数、各 CLI のフック設定、共通ルールの写し）、`stop-all`・`resume-all` から呼ぶ `lifecycle` |
| `../agent-groupchat/` | 拡張。グループチャット。`agentrun group` で動く。司会 `moderator.py`（`Moderator`：話し合い・ターン・結論）、入力欄のコマンド `commands.py`、`/propose` と `/pick` の `proposals.py`（どちらも `Moderator` に混ぜるクラス）、指示の文 `texts.py`、返答とユーザーの行の読み取り `replies.py`（PASS・【結論】・エラーの行・`@名前`・`→` の指名・メモ）、画面の表示 `render.py`、`agentrun stop-all`・`resume-all` への答え `lifecycle.py`（拡張の `lifecycle`）、agentrun の受信箱と `wait_reply` へのつなぎ `asker.py`（`SessionAsker`）、記録と状態 `chat.py`、起動と tmux `launch.py`（v1.0.6 から、チャットの窓を `agentrun` につなぐ `link_chat` も）。v1.0.4 で分けるまで `moderator.py` にあった名前は、すべて `moderator` からも読める。テストは `python3 -m unittest discover -s tests`（v1.0.6 の時点で 168 件、v1.0.5 では 163 件、v1.0.4 では 126 件、v1.0.3 では 75 件。Python 3.9 でも通る） |
| `../agent-procwatch/` | 拡張の 1 つ目。長時間のプロセスの起動・記録・待機と Stop フック（agentrun とは別のパッケージ）。バックグラウンド起動の見分けは `shellscan.py`（`cli.py` からも読める） |
| `runtime/agentrun/overseer.py`、`overseer_shared.py`、`overseer-client`、`overseer_guide.md` | 監督セッションの読み出しサービスと `wait_reply`（`overseer.py`）、共有フォルダの設定・プロジェクトの一覧・監督セッションの作業フォルダと印（`overseer_shared.py`。名前は `overseer` からも読める）、コンテナの中の `agentrun-sessions`、監督セッションの指示 |
| `runtime/agentrun/active.py` | `agentrun ps` |
| `runtime/agentrun/all_sessions.py` | `agentrun stop-all`・`agentrun resume-all`（動いているものの見分けと記録、止める順、再開の計画と窓、拡張の `lifecycle` の呼び出し）。記録は `~/.agentrun/stop-all/` |
| `runtime/agentrun/run_names.py` | `--name` の名前の整え方と記録（`~/.agentrun/run-names.json`、会話履歴の名前）。再開で名前を引き継ぐ（v1.0.6。ログインノードだけで動く。Python 3.7） |
| `runtime/agentrun/quick_start.py` | `agentrun quick-start`（v1.0.6）：確保ジョブ（今あるものか、作って待つ）、tmux の `agentrun`、監督セッションの窓（前回の会話の続き。窓の属性 `@agentrun_active` で動いているかを見る）、グループチャット（`agentrun group resume --or-start --link`）をまとめて用意する。既定は `~/.agentrun/quick-start.json`。ログインノードだけで動く（Python 3.7） |
| `runtime/agentrun/tmux_windows.py` | 対話セッションを tmux セッション `agentrun` の窓で起動する（窓で動かすかの判定、窓の作成と移動、`agentrun attach`・`agentrun tmux`、`ps` 用の窓の一覧）。タブの名前（`window_label`）と、窓の種類・リポジトリ・色（`set_kind`）も（v1.0.6）。`hold.py` の `hold resume` も使う |
| `runtime/agentrun/inbox.py` | セッションへの伝言の受信箱（置く・取る・整形）と `agentrun send`。ホスト・コンテナ・フックで共用 |
| `runtime/agentrun/terminal-session.py`、`vendor/` | 対話セッションの端末の中継（Ctrl+Z の続行、入力待ちのセッションへの伝言の貼り付け）。画面を読む `pyte` と `wcwidth` を同梱 |
| `runtime/agentrun/common_util.py` | ホスト側の Python が共有する小さな部品（Slurm への問い合わせ、起動の登録、ファイルの書き換え、`running_steps()`・`queued_jobs()`） |
| `runtime/agentrun/safe_files.py` | ホストが run のフォルダを読み書きするときの部品。リンクをたどらずに開き（`O_NOFOLLOW`、`dir_fd`）、一時ファイルから置き換える。`prepare-run` で一括実行の終了記録の前に `live/` を確かめる。計算ノードでも動く（Python 3.7 以上） |
| `runtime/agentrun/run_views.py` | コンテナから見える `.agent-runs` の眺め（各 run の `artifacts/` だけ、読み取り専用）の bind を作る。`apptainer_exec.sh` がコンテナの起動直前に計算ノードで実行する |
| `runtime/agentrun/run_checked.sh` | run のフォルダの起動スクリプト（`apptainer_exec.sh`・`submit.sbatch`）を、記録した SHA-256 と照らし合わせ、一度に読み込んでから実行する（合わなければ終了コード 126） |
| `common/hooks/shell_words.py` | 3 つのガードのフックが読み込む部品（フックではない。マニフェストの `ignored`）。コマンドを行・パイプ・`$( )`・`bash -c` などに分け、前置きを外した先頭の語と、引用を外した語を返す |
| `runtime/agentrun/history*.py`、`sessions.py`、`obsidian_note.py` | 会話履歴の回収、保存、一覧、書き出し（Obsidian のノートの書き出しと `history host` は `history_notes.py`。名前は `history_index` からも読める） |
| `runtime/agentrun/review*.py`、`agent-review` | 相互監査（設計は [CROSS_AGENT_REVIEW_DESIGN.md](CROSS_AGENT_REVIEW_DESIGN.md)） |
| `runtime/agentrun/delegate.py` | 作業の委任のサービス（Phase 1〜3、未リリース。設計は [DELEGATION_DESIGN.md](DELEGATION_DESIGN.md)、使い方は [manual/delegation.md](manual/delegation.md)）。コンテナの中で動き、`agent-delegate` が必要になったときに起動する。ソケット `/tmp/agentrun-delegate/delegate.sock`、記録は `/runs/delegations/<id>/`、利用者向けの写しは `/runs/artifacts/delegations/<id>/`、ログは `/runs/delegations/service.log`。委任先の CLI は `agent_cli.Delegate`（HOME は `/home/sandbox/.delegate/<p>`、会話は `/reviewer-sessions/delegate-<p>`）。`startup_hang`・`stalled`・`guards_inactive`・ジョブの終わりの検知、対話セッションへの受信箱の通知（種類 `delegate`）。セッションの終わりには `review_launch.py` が `end_session()` でサービスを止め、終わっていない委任を `interrupted` にして `/runs/delegations/session_end.json` に書く。Phase 2・3 で、`in_place`・`include_ignored`・`paths`・`gpu`、完全性の警告、直させるやり取り、`retry_after`、`verbose` と出来事（`events`）、プロジェクトの決まり、再開をまたぐ保存（`/reviewer-sessions/delegates/`）と `continue_from`、残ったプロセスの片付けとディスクの下限、途中のパッチ、ホストからの中止（`cancel-request`）、Codex の sandbox の判定、自動の相互監査（`review`）を足した |
| `runtime/agentrun/agent-delegate` | 委任の CLI とソケットのクライアント（`agents`・`start`・`wait`（`--follow`・`--verbose`）・`status`・`result`・`reply`・`retry`・`apply`・`cancel`・`discard`・`mcp`）。ソケットが応えなければサービスを起動する。`wait` は終われば 0、動いていれば 124。監督セッションと、委任先・監査担当の中からの呼び出しは、サービスが動いているかによらず終了コード 3 で断る |
| `runtime/agentrun/delegate_mcp.py` | 委任の MCP サーバー（FastMCP、`mcp==1.26.0`。ツールは `delegate_agents`・`delegate_start`・`delegate_wait`・`delegate_events`・`delegate_status`・`delegate_result`・`delegate_reply`・`delegate_retry`・`delegate_apply`・`delegate_cancel`・`delegate_discard`）。`agent-delegate mcp` が起動する薄い中継で、状態はサービスが持つ。登録は `run_settings.py`（監督セッションを除く） |
| `runtime/agentrun/delegate_tree.py` | 委任の git とファイルの部品：スナップショット（`/workspace/.git` に書かない）、作業コピー、無視されたファイルの写し、差分（`result.patch`・`changes.json`・途中のパッチ）、`/workspace` の指紋、完全性の検査に使うハッシュ、プロジェクトの決まりの読み込み、ファイルごとの 3-way マージによる反映（全部か何もしないか）、成果物の回収 |
| `runtime/agentrun/delegate_config.py` | 委任先の CLI の設定（ガードのフックの登録、Claude・agy の設定ファイル、Codex の `config.toml`）を、コンテナの中でターンのたびに書き直す。共有の委任先の HOME にあるユーザー全体の指示ファイル（`CLAUDE.md`・`AGENTS.md`・`GEMINI.md`）もターンのたびに消す。完全性の検査に使う設定の指紋と、Codex の sandbox の `-c` の設定も作る。`agent_cli.py` から読み込まれるので Python 3.7 の文法 |
| `common/hooks/delegate_guard.py` | 委任先だけに効く PreToolUse のガード（`AGENTRUN_ROLE=delegate`）。ほかのエージェントやバックグラウンドの起動（procwatch は、拡張があるとき委任ごとの記録フォルダでだけ許す）、git の履歴を変える操作、`/workspace`・`/runs`・ほかの HOME・自分の HOME の指示と設定のファイルへの書き込み、元のリポジトリを指す git（`-C`・`GIT_DIR` など）、そのまま書いたパス以外や守っているフォルダへの `cd` を拒み（行の中の `cd` を追う）、カナリア（`agentrun-guard-canary-<hex>`）を見たら記録する。`in_place`（`AGENTRUN_DELEGATE_WORKDIR=/workspace`）では、`/workspace` の `.git` とエージェントの設定と指示、`.git` を書く git の操作を拒む。セッションの保存場所（`/reviewer-sessions`）への書き込みも拒む。作業用の設定には登録しない（マニフェストの `ignored`） |
| `runtime/agentrun/delegations_view.py` | ホストから委任を見る：`agentrun delegations`（一覧・`show`・`cancel`）、ウィザードの選択肢、対話セッションの終わりのまとめ（`session-end`）、`agentrun doctor` の `delegate:canary`。読むものはすべてコンテナが書いたものなので、リンクをたどらず上限付きで読み、型を確かめ、制御文字を除く。ログインノードで動く（Python 3.7） |
| `tests/test_delegate_*.py`、`tests/test_delegations_view.py`、`tests/test_history_delegation.py` | 委任のテスト。`test_delegate_tree.py`（git の部品、3-way マージによる反映、完全性の検査に使うハッシュ）、`test_delegate_cli.py`（`agent_cli.Delegate` と `delegate_config`、偽の CLI で 3 種の起動引数、`confine()`、sandbox の判定）、`test_delegate_hooks.py`（ガード、`in_place` と procwatch の規則、`worker_hook` の役割 `delegate`、受信箱の種類、一括実行の Stop の待機）、`test_delegate_service.py`（偽の CLI でサービスの開始から反映まで、Phase 2・3 の指定と動き、`agent-delegate`、`run_settings`・`auth_sync`）、`test_delegations_view.py`（ホストの一覧・中身・中止・終わりのまとめ・doctor）、`test_history_delegation.py`（会話の書き出しと Obsidian の委任の節）。受信箱の注記は `test_inbox.py`・`test_terminal_relay.py` |
| `runtime/agentrun/wizard.sh`、`wizard_tools.sh` | ウィザード（起動までの流れと、その他の機能のメニュー） |
| `runtime/apptainer/` | コンテナイメージの定義とビルド |
| `common/`、`agents/`、`profiles/` | 全エージェント共通のルール、エージェントごとの設定、実行プロファイル |
| `tests/slurm/docker/` | Docker の疑似クラスタによる結合テスト（`agent-groupchat` も `compose.yaml` の `additional_contexts` で取り込む） |
| `docs/USER_MANUAL.md`、`docs/manual/` | 利用マニュアルの入口と各章。機能を足したら該当する章と、入口の「やりたいことから探す」表を直す |
| `docs/images/screens.py` | README の tmux の画面の図（`docs/images/tmux-windows.svg`、`agent-groupchat/docs/images/group-chat.svg`）を作り直す。自前の tmux サーバー（一時フォルダの `TMUX_TMPDIR`・`HOME`）で、本物の `tmux_windows.py`・`launch.open_windows`・司会の表示と入力欄を動かし、もう 1 つの tmux の中から画面を取り込んで SVG にする（エージェントは動かさない）。窓の名前・分割・表示の文を変えたら `python3 docs/images/screens.py` を実行する |
