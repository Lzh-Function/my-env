# ローカル版と、共通部分の分離の設計

状態：実装済み（GPU と実際のクラスタでの確認は未実施）。作成日：2026-12-02。対象：`my-env/agent-sandbox`（旧 `one-node-slurm-agents-capsule`）、`agent-groupchat`、`agent-procwatch`。基準：タグ `v1.0.0`。

agentrun を、Slurm のない 1 台のマシン（家の WSL など）でも使えるようにします。コンテナの中のエージェントから見えるもの（`/workspace`・`/runs`、フック、共通の指示、伝言、相互監査）は変えず、コンテナを起動する部分だけを差し替えます。そのあと、Slurm にも 1 台のマシンにも依存しない共通部分（core）と、起動の部分（backend）を分けます。

## 決めたこと

| 項目 | 決定 |
| --- | --- |
| 進め方 | 1. ローカル版をブランチ `local-backend` で作る → 2. 全機能を確かめてコミット → 3. core と backend に分ける（同じフォルダの中で層に分ける）→ 4. v1.0.0 からの乗り換え文書。コミットとブランチへの push は都度行う。最後に main へはマージしない（ユーザーが判断） |
| 切り替え | 自動：`sbatch` があれば Slurm、なければローカル。`agentrun backend local\|slurm\|auto` でマシンごとに固定できる。環境変数 `AGENTRUN_BACKEND` が最優先 |
| v1.0.0 の利用者 | 何もしなければ今までどおり Slurm で動く（クラスタには `sbatch` がある） |
| ローカルの資源 | `--mem`・`--cpus`・`--time` は受け付けて記録するが、上限はかけない。`--partition` は使わない |
| GPU | 使う。`--gpus N`（N≥1）で `--nv` を付け、WSL では `/dev/dxg` と `/usr/lib/wsl/lib` も見せる。GPU のあるマシンでの確認が要る（この開発機には GPU がない） |
| 分け方 | 同じフォルダの中で層に分ける。`runtime/agentrun/` を core とし、`runtime/backends/slurm/` と `runtime/backends/local/` を作る。古いファイルの場所には薄い入口を残す |
| 名前 | `one-node-slurm-agents-capsule` を `agent-sandbox` に改名し、旧名は新名へのシンボリックリンクとして残す（乗り換えの手順で作る） |
| 試験の環境 | この WSL に Apptainer 1.5.3 を非特権で入れた（`~/.local/apptainer`）。イメージは Docker を使って作る |

## 1. backend の選び方

```
AGENTRUN_BACKEND（slurm / local / auto）
  └ なければ ~/.agentrun/backend.json の、このマシンのホスト名の値
      └ なければ auto
auto：sbatch があれば slurm、なければ local
```

- `agentrun backend` で今の選択と理由を表示し、`agentrun backend local|slurm|auto` でこのマシンの設定を変える。`~/.agentrun/backend.json` は `{"hosts": {"ホスト名": "local"}}` の形にする（ホームを複数のマシンで共有していても、マシンごとに決まる）。
- 選んだ backend は環境変数 `AGENTRUN_BACKEND` として、agentrun が呼ぶ Python の部品と拡張のコマンドに渡す。コンテナの中には `AGENTRUN_BACKEND` として渡す。
- 試験は環境に左右されないよう、既存の試験はすべて `AGENTRUN_BACKEND=slurm` で動かす（この開発機には `sbatch` がないので、自動だとローカルになってしまう）。

## 2. backend が受け持つこと

core は次の関数を backend に求めます。Slurm の命令（`srun`・`sbatch`・`squeue`・`scontrol`・`sinfo`・`scancel`・`sacct`）は backend の中にだけ書きます。

| 役目 | Slurm | ローカル |
| --- | --- | --- |
| 起動前の点検（doctor） | `sinfo`・`squeue`・`srun`・`sbatch` | `apptainer`、ユーザー名前空間、`setsid` |
| 起動先の選択 | 確保ジョブ・`--overlap` | なし（`--overlap` と `hold` はエラー） |
| 対話の起動 | `interactive-runner.py` + `srun --pty` | `local_session.py run`（`srun --pty` の代わりの端末の中継） |
| バッチの起動 | `sbatch`、確保ジョブの待ち行列、ログインノードの回収係 | `local_session.py detach`（端末から切り離して動かし、終わったら会話を保存） |
| 動いているか | `slurm_job_id.txt` と `squeue` | `live/local_job.json`（ホスト名・起動時刻・pid）とプロセスの有無 |
| 止める | `scancel JOB.STEP` | プロセスの木に SIGTERM、30 秒後に SIGKILL |
| 一覧（`ps`） | ジョブごと | このマシンの動いている run |
| コンテナに渡す情報 | `SLURM_JOB_ID` など | `AGENTRUN_BACKEND=local` |
| 指示文の資源の行 | パーティション・ジョブ | 「このマシン。資源の上限はかけていない」 |
| 試運転（smoke-test） | `sbatch` | その場で実行 |

## 3. ローカルの起動の仕組み

**対話**：`srun --pty` が担っていたことを `local_session.py run` が行います。

- 新しい端末（pty）を作り、コンテナを新しいセッションの中で起動する。ユーザーの端末は raw にして、バイトをそのまま中継し、画面の大きさの変更も伝える。Ctrl+C・Ctrl+Z は今までどおりコンテナの中の CLI に届く。
- 起動したら `live/local_job.json`（ホスト名、起動 ID、pid、プロセスの開始時刻）を書く。
- 止めるときは、コンテナのプロセスの木全体に SIGTERM を送り、30 秒（クラスタの KillWait と同じ）待ってから SIGKILL を送る。
- 起動元の後片付け（会話の終了の記録、会話の保存、一時 home の削除）は、今の `run_interactive_session` をそのまま使う。

**バッチ**：`submit.sbatch` と同じ中身の起動スクリプトを、端末から切り離して動かします（`#SBATCH` の行は書かない）。出力は今までどおり `live/slurm.out`・`live/slurm.err` に書くので、`agentrun logs` もそのまま使えます。終わったら、同じプロセスが会話を保存します（Slurm 版の回収係の代わり）。

**run フォルダの信頼**：対話の `apptainer_exec.sh` とバッチの `submit.sbatch` は、Slurm 版と同じく `lib/run_checked.sh` を通して、準備したときの SHA-256 と一致するときだけ実行します。`live/local_job.json` の読み書き、終了の記録（`live/exit_code.txt`・`status.json`・`session_finished.txt`）、`live/` のログは、エージェントが置いたシンボリックリンク・フォルダ・FIFO をたどりません（`safe_files.py`、後片付けの前に `prepare_run`）。runner が異常終了して後片付けがされなかった run の一時 home は、回収係が消します。詳しくは [TRUST_BOUNDARY_DESIGN.md](TRUST_BOUNDARY_DESIGN.md)。

**ホストの Slurm の変数**：ローカルで起動するときは、`SLURM_*`・`SRUN_*`・`SBATCH_*`・`SALLOC_*` を消してから起動スクリプトを作る（Slurm のジョブの中でローカル版を使っても、自分のジョブを止めたり Slurm の run と取り違えたりしない）。

## 4. コンテナの中

- `AGENTRUN_BACKEND=local` を渡す。`check_login_node.py`（ログインノードで重い処理を止めるフック）は、これがあれば許可する。
- 共通の指示（`common/AGENTS.md`）の「実行の境界」の節を、Slurm 用とローカル用に書き分ける。run ごとの共通の指示の写しを毎回作り、その run の backend の節だけを残す（今は拡張や監督セッションがあるときだけ写しを作っている）。
- 起動の指示文の最初の文（`You are running inside an HPC agent capsule.`）は会話履歴の判定に使っているので変えない。資源の行だけ backend ごとに書く。

## 5. ローカルで変わる機能

| 機能 | ローカルでの扱い |
| --- | --- |
| `hold`・`--overlap`・`--partition` | 使えない（`--partition` は記録だけ。テンプレートや再開で渡されても止めない） |
| `ps` | このマシンの動いている run を一覧にする |
| `agentrun stop RUN`（新設） | 動いている run を止める。Slurm では `hold cancel` と同じ（step を止める） |
| 監督セッション | 共有フォルダを設定していなければ `~/.agentrun/shared` を使う（設定なしで使える）。Slurm 版は今までどおり設定が要る |
| グループチャット | 確保ジョブを使わず、このマシンで 3 つのセッションと司会を動かす。止めるのは `agentrun stop` |
| 会話履歴 | 対話は今までどおり終了時に保存。バッチは終わった直後に同じプロセスが保存。`history --watch` もローカルの run を扱う |
| イメージのビルド | `build-images.sh --run` を Slurm のジョブの外でも許す（ローカル版のとき） |
| wizard | 「どこで起動しますか？」とパーティションを尋ねない。表示から Slurm の言葉を消す |
| GPU | `--nv`。WSL なら `/dev/dxg`・`/usr/lib/wsl` も渡す |

## 6. 互換性の守り

- 保存先（`~/.agentrun/*`、`.agent-runs/`、`.sessions/`、共有フォルダ）と、そこに書くファイルの形は変えない。追加するのは `~/.agentrun/backend.json` と、run の `live/local_job.json`・`launch.json` の `backend` だけ。
- `live/slurm_job_id.txt` などの Slurm の名前のファイルは、ローカルでも空のまま作る（読む側の形を変えない）。
- 実行中のセッションの中で古いフックと新しいフックが混ざっても困らないよう、フックは「新しい印があるときだけ緩める」形にする。

## 7. 共通部分の分離（ローカル版が動いてから）

```
agent-sandbox/                    ← 旧 one-node-slurm-agents-capsule（旧名はリンクで残す）
  runtime/agentrun/               ← core。今と同じ場所（コンテナの /opt/agentrun）
    agentrun                      入口：backend を選び、core と backend を読み込む
    lib/*.sh                      core の bash の部品（今の agentrun を分けたもの）
    *.py                          core の Python。hold.py などは backend への薄い入口だけ
  runtime/backends/slurm/         backend.sh、hold.py、overlap.py、interactive-runner.py など
  runtime/backends/local/         backend.sh、local_session.py など
  agents/ common/ profiles/ templates/ runtime/apptainer/ runtime/gh-broker/   core の設定（今の場所のまま）
  tests/                          core の試験。tests/local/ と tests/slurm/ に backend の試験
```

- core のファイルに Slurm の命令が出てこないことを、試験で確かめる。
- 古い場所を指す絶対パスを動かし続けるため、次を残す。
  - `runtime/agentrun/agentrun` の場所（`~/.local/bin/agentrun` のリンク先）
  - `runtime/agentrun/hold.py`（実行中の確保ジョブの `hold.sbatch` が呼ぶ）
  - `history_schedule.py`（crontab が呼ぶ）
  - 拡張が import する `inbox`・`overseer`・`common_util`・`hold`
  - 記録済みの run の `apptainer_exec.sh`・`submit.sbatch` が参照する `process-cleanup.sh`・`node-scratch.sh`・`sessions.py`
- 改名：`git` でフォルダを `agent-sandbox` に移し、旧名のリンクは乗り換えの手順（`tools/migrate-from-v1.sh`）で作る。`git pull` の時点では、旧フォルダに残る自分のファイル（`secrets/.env`、`secrets/gh.env`、`runtime/apptainer/base-system.sif`、追加したスキル、旧フォルダの中の `.agent-runs`）があるので、リンクを git に入れると更新が止まるため。

## 8. 試験

- **既存の試験**：すべて `AGENTRUN_BACKEND=slurm` で、変更前と同じ結果になること。
- **ローカルの単体試験**：偽の apptainer と、呼ばれたら失敗する偽の Slurm の命令（`srun`・`sbatch` など）を置き、ローカルの対話・バッチ・停止・`ps`・doctor・wizard・再開・監督セッション・伝言・グループチャットで、Slurm の命令が一度も呼ばれないことを確かめる。
- **ローカルの結合試験**：本物の Apptainer で、疑似クラスタと同じ偽の CLI 入りのイメージを使い、対話・バッチ・再開・停止・監督セッション・グループチャットを通す。手元（この WSL）と CI の両方で動かす。
- **実物**：手元で本物のイメージを作り、実際の 3 つの CLI を対話で起動して、伝言と相互監査まで確かめる。
- **疑似クラスタ**：Slurm 版が変わらないこと（全試験）。

## 9. ホストで直接使った会話（`agentrun resume --host`）

ローカル版を使い始める前に、同じマシンで CLI を直接起動して話した会話も続けられるようにする。ホストの `~/.claude` などをコンテナにマウントすると、認証情報や CLI の設定まで見えてしまい、run ごとのホームという作りとも合わないので、マウントはしない。代わりに「写して、終わったら書き戻す」（`runtime/agentrun/host_sessions.py`）。

- **取り込み**：会話を構成するファイルを session store（`.agent-runs/.sessions/KEY/`）の、そのエージェントが普段使う場所に写す。JSONL（Claude・Codex）の中の `"cwd"` は、リポジトリのホストのパスから `/workspace` に書き換える（Claude は加えて、フォルダ名をホストのパスから `-workspace` にする）。run を 1 つ作り（`日時_import-assist_エージェント`、`session.json` に `native_id`・`imported_from: host`）、以後は普通の再開と同じ経路で起動する。
- **結び付き**：store の `host-link.json` に、エージェント、会話 ID、ファイルの対応（ホスト側・store 側）、前回同期したときの両側のダイジェストを持つ。同じ会話を再開した run は同じ store を使うので、どの run から再開しても同期する。
- **同期**：起動前（`sync-in`）は、ホスト側だけ変わっていれば取り込む。終了後（`sync-out`、`_cleanup_interactive_session` の最後、最大 60 秒）は、store 側だけ変わっていれば書き戻す（`/workspace` をホストのパスに戻す）。両側とも変わっていたら、どちらも上書きせず `branched` にして、以後は同期しない。`--host ID` を再び指定すると、ホストの会話を新しい run として取り込み直す。
- **Codex**：会話のファイル（rollout）の場所は `~/.codex/state_*.sqlite` の `threads`（`cwd`・`rollout_path`）で調べ、store では同じ相対パスに置く。
- **Antigravity**：会話の一覧は `conversation_summaries.db` の `workspace_uris`（`file://` の URI の JSON）で絞る。会話は `conversations/<ID>.db`（SQLite。`-wal`・`-shm` があれば一緒に、なければ相手側でも消す）、`brain/<ID>`、`annotations/<ID>.pbtxt`、`implicit/<ID>`。agy は会話を `default-cli-project` などのプロジェクトに紐づけ、再開時に `~/.gemini/config/projects/<ID>.json` を読むので、run のホームにはホストのその設定（なければ既定のもの）を置く（`stage_agy_projects`。agentrun 自身が作った会話も同じプロジェクトに紐づくので、その再開にも効く）。
- **試験**：`tests/test_host_sessions.py`（3 つのエージェントの取り込み・書き戻し・取り込み直し・衝突・ランチャーとの連携）。実物の claude・codex・agy で、ホストの会話をコンテナで続け、書き戻した会話をホストの CLI で続けられることを確かめた。
