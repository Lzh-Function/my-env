# セッションを起動する

エージェントのセッションを起動する方法です。対話・バッチ・確保ジョブ・ジョブへの相乗り・再開・テンプレート・目標ファイルを扱います。

[← 準備する（初回セットアップ）](setup.md) ・ [← 目次](../USER_MANUAL.md) ・ [ウィザードで操作する →](wizard.md)

## この章の内容

- [対話しながら作業する](#対話しながら作業する)
- [バッチで実行する](#バッチで実行する)
- [ノードを確保して、その中で動かす（確保ジョブ）](#ノードを確保してその中で動かす確保ジョブ)
- [実行中のジョブに重ねて起動する](#実行中のジョブに重ねて起動する)
- [起動設定のテンプレート](#起動設定のテンプレート)
- [目標ファイルの作成と指定](#目標ファイルの作成と指定)
  - [テンプレートの生成](#テンプレートの生成)
  - [--goal の使い方](#--goal-の使い方)
- [実験・継続作業の実行](#実験継続作業の実行)
- [セッションを再開する](#セッションを再開する)


<a id="assist"></a>

## 対話しながら作業する

対話式で起動する例:

```bash
agentrun assist --agent codex --partition <partition> --repo .
```

起動時の作業指示（`PROMPT`）は不要です。エージェントは「ユーザーの指示に従ってください」という最小限の初期コンテキストで起動し、その後はユーザーがインタラクティブに指示を与えます。`PROMPT` を指定した場合は無視され、警告が表示されます。

挙動:

- `srun --pty` を使う
- 実行ディレクトリを作成する
- 認証を実行ごとのホームディレクトリに一時配置する
- Apptainer 内で対話式エージェント CLI を起動する（初期プロンプトは最小システムコンテキストのみ）
- 終了時に `<run_dir>/home/` を削除する

TTY が必要です。TTY のない環境では `assist --submit` を使います。

`--repo` は省略可能です。省略時は現在のディレクトリが `/workspace` にマウントされます。

<a id="assist-submit"></a>

## バッチで実行する

```bash
agentrun assist --submit --agent codex --partition <partition> --repo . "実行してほしい作業の指示"
```

挙動:

- `.agent-runs/<run_id>/` を作成する
- `submit.sbatch` を生成する
- 認証を実行ごとのホームディレクトリに一時配置する
- `sbatch` で投入する
- ジョブ終了時に `<run_dir>/home/` を削除する
- `live/status.json` に `success` / `failed` を書く

エージェントが必須成果物を作らない場合、Slurm ジョブが成功しても `verify-run` は失敗することがあります。特に `artifacts/report.md` は、空でないことを検証します。

<a id="hold"></a>

## ノードを確保して、その中で動かす（確保ジョブ）

計算ノードを自分で占有して使う場合は、先に「確保ジョブ」を作ると便利です。確保ジョブは、パーティションのノードの CPU・メモリ・GPU を全部取り、何もせずに待つだけの Slurm ジョブ（`sbatch`）です。確保ジョブがある間、対話式の `assist`・`resume` と `--submit` のバッチ実行は、自動でその中の step として起動します。

```bash
agentrun hold start                         # 既定のパーティションのノード全体を、パーティションの上限時間まで確保
agentrun hold start --partition gpu --time 3-00:00:00   # パーティションと時間を指定
agentrun assist --agent codex --repo .      # 確保ジョブの中で起動（--overlap は不要）
agentrun assist --submit --repo ../exp "学習を回して"    # バッチも確保ジョブの中で実行
agentrun hold status                        # 確保ジョブ、残り時間、載っているセッション
agentrun hold cancel RUN_ID                 # セッションを 1 つだけ止める（ほかはそのまま）
agentrun hold stop                          # 確保を解放（載っているセッションがあれば確認）
agentrun hold resume                        # 終わった確保ジョブの対話セッションを、新しい確保ジョブでまとめて再開（tmux）
```

実行中のジョブに重ねる `--overlap`（次の節）と違い、どのセッションを閉じても、ほかのセッションは止まりません。確保ジョブは自分では何もしないので、終わるのは `hold stop` で解放したときか、確保した時間が切れたときだけです。

- **確保する資源**：`sinfo` で調べたパーティションのノードの CPU 数と GPU 数をすべて、メモリは全部（`--mem=0`）、`--exclusive` で取ります。時間は `--time` で指定し、省略するとパーティションの上限です（上限がなければ時間を指定しません）。パーティションを省略すると、`AGENTRUN_SLURM_PARTITION`、なければクラスタの既定のパーティションです。同じパーティションに確保ジョブを 2 つは作りません。
- **割り当てを待つ間**：`hold start` は確保ジョブが動き始めるまで待ちます。Ctrl+C で待つのをやめても、ジョブは待ち行列に残ります（`--no-wait` で待たずに戻ります）。
- **資源の共有**：確保ジョブの中のセッションは、CPU・メモリ・GPU・制限時間を共有します。セッションごとの上限は付けません。`--mem`・`--cpus`・`--time`・`--partition`・`--gpus` は使いません。
- **専用のジョブにしたいとき**：`--no-hold` を付けると、確保ジョブがあっても今までどおり専用のジョブで起動します。確保ジョブがないときは、何も指定しなくても専用のジョブで起動します。
- **確保ジョブが複数あるとき**：`--partition` で選ぶか、`--overlap JOBID` で指定します。どちらもなければ起動前に止めます。
- **確保ジョブがまだ割り当て待ちのとき**：対話式の起動は止めます（動き始めてから起動してください）。バッチは確保ジョブの待ち行列に入り、確保ジョブが動き始めると始まります。
- **バッチの実行のしくみ**：バッチ実行は、確保ジョブのフォルダの `queue/` に入ります。確保ジョブ自身がそれを見つけ、`srun --overlap` で step として起動します。ログインノードのプロセスに頼らないので、ログアウトしても止まりません。会話履歴は、その run が終わったとき（確保ジョブが動いたままでも）に保存します。
- **確保ジョブのフォルダ**：`hold start` を実行したディレクトリの `.agent-runs/.hold/<日時>/` に、投入スクリプト `hold.sbatch`、確保ジョブのログ `hold.out`、待ち行列 `queue/` などを置きます。計算ノードから見える場所である必要があります（run ディレクトリと同じです）。`AGENTRUN_HOLD_DIR` で場所を変えられます。
- **止める**：`hold cancel` は、起動前のバッチなら待ち行列から外し、動いているセッションなら、その step だけを `scancel JOB.STEP` で止めます。`hold stop` は確保ジョブを解放し、載っているセッションもすべて終わります。セッションが残っていると確認を求めます（`--yes` で省略）。
- **同じリポジトリ**：同じリポジトリでは、同時に 1 つのセッションしか動かせません（git の操作がぶつからないように）。別の作業は `git worktree` で作業ツリーを分けてください。
- `agentrun ps` は、確保ジョブを「確保ジョブ」として表示し、その下に載っているセッションを、対話かバッチか、step の番号または開始待ちと一緒に並べます。
- **Slurm の表示**：対話セッションの step には `agentrun-<run 名>` という名前を付けます（`squeue --steps` や `sacct` で見えます。確保ジョブの中でも、`--overlap` で重ねた場合も同じです）。確保ジョブのコメント欄には、載っているセッションの一覧を `agentrun sessions 2: myrepo(codex,interactive) exp(claude,batch)` の形で書き、30 秒ごとに更新します。`scontrol show job` や、コメント欄を表示するダッシュボードで見られます（英数字だけ、250 文字まで）。`scancel` や時間切れ、ノードの障害で後片付けができずに終わったセッションは、確保ジョブが終わるまで一覧に残ることがあります。コメントの更新に失敗しても（`scontrol` の応答が遅いときなど）、確保ジョブとセッションには影響しません。
- **終わった確保ジョブのセッションをまとめて再開する**：確保した時間が切れたり解放したりして確保ジョブが終わると、載っていた対話セッションも終わります。`agentrun hold resume` は、そのとき途中で切れた対話セッションを全部、それぞれ前と同じ設定（リポジトリ、マウント、シークレットなど。`agentrun resume` と同じ）で再開します。
  - 前の確保ジョブと同じパーティション・同じ時間で新しい確保ジョブを作り（同じフォルダの下）、動き始めたらその中で再開します。確保ジョブが既にあれば、それを使います。
  - 再開するセッションごとに、tmux の窓を 1 つ作ります。tmux のセッション名は `agentrun-resume`（既にあれば `agentrun-resume-2` など）、窓の名前は「リポジトリのフォルダ名-エージェント」（例：`tokenizer-claude`）です。作り終えたら、その tmux に入ります。窓は `Ctrl-b w` で一覧から選ぶか `Ctrl-b n` で次へ、tmux から抜けるのは `Ctrl-b d`、戻るのは `tmux attach -t agentrun-resume` です。セッションが終わっても窓は残る（シェルになる）ので、`exit` で閉じます。窓には、`hold resume` を実行した端末の環境変数を渡します（既に動いている tmux サーバーが持っている古い `SLURM_*` などは消します）。窓ごとの起動スクリプトは、確保ジョブのフォルダの `resume/` に置きます。
  - 再開するのは、確保ジョブが終わったときに動いていた対話セッションです。確保ジョブの中のディスパッチャが、載っているセッションを 30 秒ごとにフォルダの `sessions.json` に書いておき、そこに載っているか、それより後に終わったセッションを選びます。自分で終えた（終了コード 0 の）セッション、`hold cancel` などでそれより前に止めたセッション、起動に至らなかったもの、もう再開したもの（同じ会話の新しい run があるもの）は除きます。再開したものは確保ジョブのフォルダの `resumed.json` に記録し、同時に 2 つ実行しても待たせるので、同じセッションを二重には再開しません。
  - 一括実行（`--submit`）で途中で切れたものは再開せず、一覧に表示するだけです。必要なら `agentrun resume RUN_ID` で対話として続けられます。
  - 対象は、いちばん新しく終わった確保ジョブです（`~/.agentrun/hold-folders.txt` に記録した確保ジョブと、今のディレクトリの `.agent-runs/.hold/` から探します）。別のものは `--from JOBID` か `--from 確保ジョブのフォルダ` で指定します。`--yes` で確認を省き、`--no-attach` で tmux に入らずに終わります。ログインノードに tmux が必要です。
  - この版より前に作った確保ジョブには `sessions.json` がないので、その確保ジョブに入ったことのある対話セッションのうち、終了コードが 0 でないものをすべて再開の候補にします。
- ウィザードでは、起動時に「どこで起動しますか？」と尋ねます。確保ジョブがあればそれが最初の選択肢です。「確保ジョブを新しく作り、その中で起動する」を選ぶと、パーティションと時間を尋ね、起動の直前に確保ジョブを作ります。その他の機能のメニューの「確保ジョブ」から、作る・状態を見る・セッションを 1 つ止める・解放する・終わった確保ジョブのセッションをまとめて再開する、もできます。

<a id="overlap"></a>

## 実行中のジョブに重ねて起動する

`--overlap JOBID` を指定すると、新しい Slurm ジョブを作らず、実行中の自分のジョブの割り当て内で、エージェントコンテナをもう一つ起動します。内部では `srun --jobid=JOBID --overlap --pty` で、そのジョブに step を追加します。資源の割り当てを待たずに、同じ計算ノードで別の作業を並行できます。

```bash
agentrun ps                             # 重ねる先のジョブ ID と、既に重ねている run を確認
agentrun assist --overlap 123456 --agent codex --repo ../my-project-review --bind ~/data:/data:ro
agentrun resume RUN_ID --overlap 123456  # 保存した会話を、実行中のジョブ内で再開
agentrun dry-run assist --overlap 123456 # 起動せずに srun と Apptainer のコマンドを確認
```

ウィザードでも、対話式の `assist` または `resume` を選ぶと、「どこで起動しますか？」の選択肢に実行中のジョブが並びます。詳しくは[ウィザード](wizard.md#wizard-mode)を参照してください。

元のジョブと共有するもの、別々にするものは次のとおりです。

| 区分 | 内容 |
| --- | --- |
| 共有する | Slurm の割り当て（計算ノード、CPU、メモリ、GPU、制限時間）、ノード固有 SSD の `/node-scratch` |
| 別にする | 実行ディレクトリ（`/runs`・`/scratch`・`/cache`・一時ホーム）、エージェント種別、作業リポジトリ（`/workspace`）、追加マウント、FUSE、秘密情報ファイル、GitHub 仲介サービス、目標ファイル、会話履歴 |

- 新しい実行ディレクトリと Apptainer コンテナを作ります。追加マウントなどの設定は元のジョブから引き継がず、このコマンドの指定どおりにします。
- CPU 数と GPU 数は元のジョブの値を使い、GPU があれば `--nv` を付けます。`--mem`・`--cpus`・`--time`・`--partition`・`--gpus` は使いません。CPU・メモリ・GPU は元の作業と取り合いになります。
- 元のジョブが終了・時間切れ・取り消しになると、重ねたコンテナも同時に終了します。重ねたコンテナを終了しても、元のジョブやセッションには影響しません。
- 同じリポジトリでは起動できません。元のセッションが保持する `.agentrun.lock` を確認し、実行ディレクトリを作る前に中止します。同じリポジトリを扱う場合は `git worktree add` で作業ツリーを分け、それを `--repo` に指定してください。
- 重ねる先は、自分の `RUNNING` 状態のジョブに限ります。`agentrun` で起動したジョブ以外にも重ねられます。待機中・終了済み・他人のジョブは、起動前にエラーにします。
- 対話式の `assist` と `resume` で使えます。`--submit` のバッチ投入で指定できるのは確保ジョブだけです（[確保ジョブ](#hold)）。
- `capsule.yaml` と `launch.json` に重ねた先のジョブ ID を記録します。後でこの実行を `resume` すると、`--overlap` を指定しない限り新しいジョブで再開します。その際は、元のジョブの CPU・GPU 数とパーティションを使います。
- Slurm の版や設定によっては、元のジョブが資源をすべて使っている間、step の開始が待たされることがあります。

## 起動設定のテンプレート

エージェント、作業リポジトリ、追加マウント、計算資源などの起動設定に名前を付けて保存し、次の起動で呼び出せます。1つのジョブに複数のコンテナを overlap で重ねて、役割ごとに決まった設定で起動する場合に便利です。

```bash
# 起動オプションをそのまま保存する（既定の mode は assist。--mode で変更）
agentrun template save sim-a --agent codex --repo ../sim-a --bind ~/data:/data:ro
# 実行中または終了済みの run の設定を保存する（run ID か run ディレクトリ）
agentrun template save sim-b --from 20261113_120000_assist_claude
agentrun template list               # 一覧
agentrun template show sim-a         # 中身
agentrun template delete sim-a       # 削除（確認あり。--yes で確認を省略）

# テンプレートで起動する。後ろに書いたオプションはテンプレートより優先する
agentrun assist --template sim-a --overlap 123456
agentrun assist --template sim-a --cpus 8
```

- 保存するもの: mode、エージェント、起動方法（対話かバッチか）、作業リポジトリ、パーティション、GPU 数、メモリ、CPU 数、制限時間、追加マウント、FUSE、秘密情報ファイル、GitHub 仲介サービスの有無、目標ファイル、レビュー担当の一覧と対象、監査担当のモデル（`AGENT_REVIEW_*`）。
- 保存しないもの: overlap 先のジョブ ID と作業指示（prompt）。ジョブ ID は元のジョブが終わると使えなくなるため、起動のたびに選びます。
- `--from` は、その run が起動時に記録した `launch.json` を読みます。そのジョブが今も実行中かどうかは問いません。overlap で重ねた run も、それぞれ自分の run ディレクトリを持つので同じように保存できます。
- run ID は、まず今いるディレクトリの `.agent-runs` から探し、なければ起動時に記録する登録簿（`~/.agentrun/active-runs`）から探します。登録簿には、どのディレクトリから起動した run も記録されます。終了した run は次の `agentrun auth login` / `import` で登録簿から外れるため、別のディレクトリにある終了済みの run は、起動したディレクトリで打つか、`--from` に run ディレクトリのパスを渡してください。
- 保存先は `~/.agentrun/templates/NAME.json`（所有者だけが読み書き可）です。`AGENTRUN_TEMPLATE_DIR` で変更できます。名前には英数字と `.` `_` `-` を使えます。
- 同じ名前が既にある場合は保存しません。上書きするときは `--force` を付けます。
- 追加マウントは、テンプレートの分に後から指定した `--bind` を加えます。保存済みのマウントを外して起動する場合は `--no-binds` を後ろに付けてから必要なものを指定します。
- テンプレートの mode と異なるモードで起動すると、注意を表示してそのまま起動します。

ウィザードでの使い方は、[ウィザード](wizard.md#wizard-mode)の「起動までの流れ」を参照してください。

<a id="goal-ファイル"></a>

## 目標ファイルの作成と指定

`--goal` に渡す `goal.yaml` は、エージェントに与える目標の構造化定義です。

### テンプレートの生成

```bash
agentrun init-goal
```

現在のディレクトリに `goal.yaml` を生成します。`goal.yaml` が既に存在する場合はエラーになります。テンプレートの実体は `templates/goal.yaml` です。

生成されたファイルの主なフィールド:

```yaml
project: my-project          # 実行の識別名
mode: experiment             # assist / experiment / campaign
goal:
  objective: |               # エージェントへの目標説明（自由記述）
    ...
  success_criteria:          # 達成条件リスト（エージェントが参照する）
    - ...
budgets:
  walltime: "01:00:00"
  cpu_cores: 2
  memory: 8G
  max_trials: 1
  max_disk_gb: 10
outputs:
  required:                  # verify-run が期待するパス
    - artifacts/report.md
    - artifacts/metrics.json
    - live/command_log.jsonl
```

`agentrun` は `goal.yaml` の内容を検証しません。フィールドはエージェントが参照する情報であり、`outputs.required` に書いた一覧だけで `verify-run` の検証対象を変更できるわけではありません。現在は、agentrun が定めた必須ファイル一覧を使って検証します。

### --goal の使い方

`--goal` を指定すると、`goal.yaml` がコンテナ内の `/runs/goal.yaml` としてアクセスできます。エージェントはプロンプト内の `Goal file: /runs/goal.yaml` という記述を手がかりとしてファイルを読み込みます。

```bash
agentrun init-goal
# goal.yaml を編集してから投入
agentrun experiment --submit --agent codex --partition <partition> --goal goal.yaml "目標ファイルに従って作業してください"
```

<a id="experiment--campaign"></a>

## 実験・継続作業の実行

これらは、実行プロファイルごとに目標と必要な成果物を定めたバッチ実行です。一回の投入で起動する作業エージェントは一つです。

```bash
agentrun experiment --submit --agent codex --partition <partition> --goal tests/fixtures/goal_smoke.yaml --repo . "目標ファイルに従って作業してください"
agentrun campaign --submit --agent codex --partition <partition> --goal path/to/goal.yaml --repo . "目標に沿って継続的に実験してください"
```

重要:

- `--submit` を省略すると準備だけを行い、ジョブは投入しません。
- 作業の監査は、どのモードでも使える[相互監査](cross-review.md#対話による相互監査)で行います。以前の `review` / `multi-review` モードは、相互監査と重なるため廃止しました。これらのモードで起動した過去の run は再開できません。

すべての実行プロファイルで、次のファイルが必要です。パスは `/runs` からの相対パスです。

```text
live/status.json           live/heartbeat.txt
live/stdout.log            live/stderr.log
live/command_log.jsonl     live/events.jsonl
live/current_task.md
artifacts/report.md        artifacts/git_diff.patch
artifacts/metrics.json     artifacts/run_title.txt
```

`artifacts/report.md` と `artifacts/run_title.txt` は空にできません。作業名は、英小文字で約 5 語の一行にまとめます。バッチ実行用のプロンプト、実行プロファイル、共通ルール、`agentrun-contract` スキルは、いずれもこの出力要件に合わせています。`verify-run` は、これらの成果物に加えて実行情報とジョブの終了記録も確認します。

実行プロファイルごとの追加ファイルは次のとおりです。

```text
assist        追加ファイルなし
experiment    artifacts/proposed_next.yaml
campaign      artifacts/proposed_next.yaml, artifacts/proposed_train.sbatch
```

<a id="wizard-の戻るパス補完再開"></a>

<a id="セッションの再開と入力補完"></a>

## セッションを再開する

前の会話の続きから、新しい実行として起動し直します。

```bash
agentrun resume --list
agentrun resume RUN_ID --preview
agentrun resume RUN_ID --time 02:00:00 --mem 16000M --cpus 4
agentrun resume RUN_ID --bind /new/data:/data:ro  # 同じマウント先の指定を置き換える
agentrun resume RUN_ID --no-binds              # 追加マウントをすべて解除する
agentrun resume RUN_ID --fresh-config          # エージェント設定をリポジトリから作り直す
agentrun resume  # 対話的に選択
```

ウィザードのモードでも `resume` を選べます。会話データは `.agent-runs/.sessions` に保存し、元のログを残して新しい実行で再開します。保存前の旧実行は再開対象になりません。

`resume` は、次の設定を元の実行から引き継ぎ、内容を表示してから起動の確認を求めます。確認を断った場合は、新しい実行ディレクトリ、認証情報の配置、Slurm ジョブを作成しません。元がバッチ実行の場合も、再開は対話形式です。

| 対象 | 引き継ぐ内容 |
| --- | --- |
| 作業対象 | エージェント種別、モード、リポジトリ、目標ファイル |
| 計算資源 | メモリ、CPU、制限時間、GPU 数、パーティション |
| マウント | 追加 `--bind` のマウント元・マウント先・読み書き権限、FUSE の有無 |
| 外部サービス | 秘密情報ファイルの参照先、GitHub 仲介サービスの有無と設定ファイルの参照先 |
| エージェント設定 | Claude の `settings.json`、Codex の `config.toml`、Antigravity の `settings.json`。`/effort` や `/model` などによる実行中の変更も、ホーム削除前に保存 |
| 相互監査 | モデル・effort・単発 CLI の任意の時間制限。廃止した回数・期限設定は無視し、再開時に明示した環境変数を優先 |

同じ会話を繰り返し再開した場合、一覧には最新の実行だけを表示します。以前の実行記録は残り、run ID を直接指定すれば、その時点の起動設定で再開できます。

起動設定は `launch.json`、変更済みのエージェント設定は `saved_settings/` に保存します。認証ファイルは設定の保存対象に含めず、再開時に現在の認証ストアから配置します。秘密情報ファイルの本文も複製せず、同じファイルを参照し直します。`launch.json` と退避した設定ファイルは権限 600、`saved_settings/` は 700 で作成します。

`--mem`、`--cpus`、`--time`、`--partition`、`--gpus`、`--repo`、`--goal`、`--bind`、`--secrets-file` などを再開時に指定すると、その項目を上書きできます。新しいマウント先の `--bind` は追加し、既存のマウント先への指定は置き換えます。`--no-binds`、`--no-secrets`、`--no-allow-fuse`、`--no-gh-broker` でそれぞれ解除できます。マウント元や秘密情報ファイルがなくなった場合は、明示的に変更・解除してください。

この保存機能の導入前の実行は、残っている `submit.sbatch` と `apptainer_exec.sh` を実行せずに読み取り、復元できる設定を引き継ぎます。未記録の項目には既定値を使い、その旨を確認画面に表示します。削除済みの旧ホームにしか残っていなかった設定変更は復元できません。ノード固有の `/node-scratch` は再開先の計算ノードで確認するため、前回と同じ内容になるとは限りません。

再開は新しい実行ディレクトリを作るため、標準の `/runs`・`/scratch`・`/cache` は新しい実行の領域を使います。追加bindの参照先は引き継ぎます。コンテナイメージ、CLIの導入、共通フック・スキルには、再開時点の環境を使います。

起動時のインストーラログは `live/agent_install.log`、インストールした CLI の情報は `artifacts/agent-cli.json` に保存します。計算ノードから公式インストーラに接続できる必要があります。

<a id="host-conversations"></a>

## ホストで直接使った会話を続ける

agentrun を使わずに、このマシンで `claude`・`codex`・`agy` を直接起動して話した会話も、agentrun（コンテナの中）で続けられます。続けた分はホストに書き戻すので、その後はまたホストの CLI でそのまま続けられます。行き来しても会話は 1 本のままです。

```bash
cd ~/my-project                  # 会話をしたリポジトリで
agentrun resume --list           # agentrun の会話の後に「ホストで直接使った会話」も並ぶ
agentrun resume --host           # ホストの会話を一覧から選んで続ける
agentrun resume --host 3eee4816  # 会話 ID（先頭だけでよい）で指定
```

ウィザードでも、モードで `resume` を選ぶと、会話の一覧の最後に「＋ ホストの claude・codex・agy で直接使った会話から選ぶ」が出ます（そういう会話があるときだけ）。

**対象になる会話**：今いるリポジトリで始めた会話です。各 CLI の `--resume`（`claude --resume`、`codex resume`、`agy` の会話一覧）がそのフォルダで出すものと同じ範囲です。

**仕組み**

| いつ | 何が起きるか |
| --- | --- |
| 初めて選んだとき | 会話のファイルを `.agent-runs/.sessions/` に写し、run を 1 つ作ります（名前は `日時_import-assist_エージェント`）。会話の中に記録された作業フォルダは、ホストのパスからコンテナの `/workspace` に書き換えます |
| 起動する前 | ホスト側だけで会話が進んでいたら、その分を取り込みます |
| セッションが終わった後 | agentrun 側だけで会話が進んでいたら、ホストに書き戻します（作業フォルダはホストのパスに戻します）。「会話をホストに書き戻しました。ホストの … でも続きから再開できます」と表示します |
| 両方で進んでいたとき | どちらも上書きしません。agentrun 側はそこから別の続きとして残り、以後ホストとは同期しません。もう一度 `agentrun resume --host ID` とすると、ホストの会話を新しく取り込み直します |

2 回目からは、`agentrun resume --host ID` でも、`agentrun resume RUN_ID`（一覧に出る agentrun の会話として選ぶ）でも、同じように同期します。他の再開と同じく、マウントや資源などの起動オプションも指定できます。

**写すもの**

| エージェント | ホストのファイル |
| --- | --- |
| Claude Code | `~/.claude/projects/<リポジトリのパス>/<ID>.jsonl` と同名のフォルダ、`~/.claude/file-history/<ID>` |
| Codex | `~/.codex/sessions/…/rollout-…-<ID>.jsonl`（どのファイルかは `~/.codex/state_*.sqlite` で調べます） |
| Antigravity | `~/.gemini/antigravity-cli/` の `conversations/<ID>.db`（と `-wal`・`-shm`）、`brain/<ID>`、`annotations/<ID>.pbtxt`、`implicit/<ID>` |

認証ファイルや CLI の設定は写しません（今までどおり、認証ストアから配置します）。ホストの `~/.claude` などをコンテナにマウントすることもありません。

**注意**

- 同じ会話を、ホストと agentrun で同時に開かないでください。両方で進むと、上の「両方で進んでいたとき」になります。
- 最初に開いたとき、Claude Code と Codex は `/workspace` を信頼するか聞くことがあります（agentrun の普通の起動と同じです）。「はい」で進めてください。
- Antigravity は会話を「プロジェクト」（ふつうは `default-cli-project`）に紐づけていて、再開にはその設定ファイルが要ります。agentrun は、ホストの `~/.gemini/config/projects/*.json`（なければ既定のもの）を run のホームに置きます。
- Slurm 版でも使えます。会話の写しと書き戻しは、`agentrun` を実行したマシン（ログインノード）のホームとの間で行います。

---

[← 準備する（初回セットアップ）](setup.md) ・ [← 目次](../USER_MANUAL.md) ・ [ウィザードで操作する →](wizard.md)
