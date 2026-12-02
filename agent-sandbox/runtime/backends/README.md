# 起動方法（backend）

agentrun は、コンテナの外側を 2 つの層に分けています。

- **core**（`runtime/agentrun/`）：コンテナの設定、起動の指示文、認証の写し、run のフォルダ、対話セッションの後片付け、会話履歴、伝言、監督セッション、相互監査、wizard の大部分。Slurm の命令は使いません（`tests/test_backend_boundary.py` が確かめます）。コンテナの中では `/opt/agentrun` として見えます。
- **backend**（`runtime/backends/<name>/`）：コンテナをどこでどう起動するか。今あるのは `slurm`（`srun`・`sbatch`・確保ジョブ・`--overlap`）と `local`（このマシンで直接 `apptainer`）です。

どちらを使うかは `runtime/agentrun/backend.py` が決めます（環境変数 `AGENTRUN_BACKEND`、このマシンの設定 `agentrun backend`、`sbatch` の有無の順）。ランチャーは選んだ backend の `backend.sh` を読み込み、`AGENTRUN_BACKEND` として Python の部品と拡張のコマンドに渡します。

## backend.sh が定義する関数

| 関数 | 役目 |
| --- | --- |
| `backend_label` | `agentrun backend` などに出す名前 |
| `backend_check_options MODE` | この backend で使えない指定を断る（例：ローカルの `--overlap`） |
| `backend_prepare MODE KIND [dry]` | 起動先を決める（Slurm：確保ジョブ・`--overlap`）。KIND は `interactive`・`batch`・`none` |
| `backend_resources MEM CPUS GPUS TIME PARTITION` | 起動の指示文の Resources の行 |
| `backend_gpu_flags GPUS` | `apptainer exec` に足す GPU の指定 |
| `backend_job_lines RUN` | `apptainer_exec.sh` に書く、ジョブの記録の行 |
| `backend_container_env GPUS` | `apptainer_exec.sh` に書く、コンテナへの環境変数の行 |
| `backend_batch_header RUN …`・`backend_smoke_header RUN …` | バッチの起動スクリプト（`submit.sbatch`）の先頭 |
| `backend_run_interactive RUN REPO MODE` | 対話セッションを起動する（core の `run_interactive_session` に起動の命令を渡す）。`apptainer_exec.sh` は `bash runtime/agentrun/lib/run_checked.sh "$EXEC_SHA256" RUN/apptainer_exec.sh` で実行する（準備したときの中身と一致するときだけ動く。最後の引数は以前と同じくスクリプト） |
| `backend_submit RUN` | バッチを起動する（終わったら会話を保存する）。失敗しても投入された可能性があるときは `SUBMIT_MAY_HAVE_STARTED=1` にする（launcher は認証ファイルを残す） |
| `backend_smoke_submit RUN`・`backend_smoke_note` | `agentrun smoke-test --submit` |
| `backend_prepared_note` | 準備だけのときの案内 |
| `backend_dry_run_launch MODE` | `agentrun dry-run` の起動方法の行 |
| `backend_node_scratch_note` | `/node-scratch` の説明 |
| `backend_resume_resources MODE`・`backend_resume_note` | `agentrun resume` の確認の表示 |
| `backend_doctor_tools`・`backend_doctor_gpu` | `agentrun doctor` の点検 |
| `backend_hold ARGS` | `agentrun hold`（ローカルでは断る） |
| `backend_stop RUN` | `agentrun stop` |
| `wizard_overlap_available`・`wizard_uses_job_resources`・`wizard_start_hold`・`wizard_hold` | wizard の、起動先と確保ジョブの手順（`wizard.sh`） |

## Python の部品

| ファイル | 役目 |
| --- | --- |
| `<name>/ps.py` | `agentrun ps` の一覧（`main(scan)`） |
| `slurm/hold.py`・`overlap.py`・`interactive-runner.py`・`slurm_util.py`・`slurm_history.py` | 確保ジョブ（投入の署名、`~/.agentrun/hold-keys/`）、ジョブへの相乗り、`srun` の見張り（`PREEMPTED`・`REVOKED`・`SPECIAL_EXIT` もジョブの終わりとみなす）、キューへの問い合わせ、`sbatch` での投入と回収 |
| `local/local_session.py` | 端末の中継（`srun --pty` の代わり）、切り離したバッチ、`live/local_job.json`、停止 |

run フォルダはコンテナの中から書ける場所です。backend の部品も、そこを読み書きするときは core の `runtime/agentrun/safe_files.py`（リンクをたどらない）を使い、スクリプトは `lib/run_checked.sh` を通して実行します（[TRUST_BOUNDARY_DESIGN.md](../../docs/TRUST_BOUNDARY_DESIGN.md)）。

core は `backend.module(name, module)` で backend の Python を読み込みます。run が動いているかは、その run を起動した backend に尋ねます（`live/local_job.json` があればローカル、なければ Slurm）。

## 互換のための入口

`runtime/agentrun/hold.py`・`overlap.py`・`interactive-runner.py` は、`runtime/backends/slurm/` に移したファイルへの入口です。分ける前に投入した確保ジョブ（`hold.sbatch` が `runtime/agentrun/hold.py dispatch` を実行する）や、`runtime/agentrun` から `hold` を import する拡張（agent-groupchat）のために残しています。
