# 作業場所と出力を確かめる

セッションがどこで何を読み書きし、何を残すか、状態・ログ・成果物をどう確かめるかです。

[← 全体を見渡す・セッションに話しかける](overseer.md) ・ [← 目次](../USER_MANUAL.md) ・ [会話履歴を残す・探す →](history.md)

## この章の内容

- [作業領域と出力](#作業領域と出力)
  - [基本概念](#基本概念)
  - [投入場所と作業対象の指定](#投入場所と作業対象の指定)
  - [実行ディレクトリの構成](#実行ディレクトリの構成)
  - [コンテナの中から変えられないもの](#コンテナの中から変えられないもの)
  - [状態・ログ・成果物の確認](#状態ログ成果物の確認)

## 作業領域と出力

### 基本概念

`agentrun` は、エージェントごとに CLI、設定、認証、フックを切り替えます。実行ディレクトリの作成、Slurm スクリプトや Apptainer 起動コマンドの生成、状態・ログ・成果物の確認は共通の処理です。

共通のコンテナ内パス:

| パス | 内容 |
| --- | --- |
| `/home/sandbox` | コンテナのホーム |
| `/workspace` | 作業対象のリポジトリ |
| `/runs` | 実行記録と成果物 |
| `/scratch` | 実行ごとの一時作業領域 |
| `/node-scratch` | 計算ノードの SSD（存在する場合のみ） |
| `/cache` | 実行ごとのキャッシュ |
| `/home/sandbox/ai-agent-config/common/hooks` | 共通フック（読み取り専用） |
| `/home/sandbox/ai-agent-config/common/skills` | 共通スキル（読み取り専用） |

設定リポジトリからは、共通スキル、共通ルール、エージェント別の設定、起動用の補助プログラムなど、必要なものを個別に渡します。ただし、この設定リポジトリ自体を `--repo` や追加マウントで指定した場合は、その範囲もコンテナから見えます。

ホスト側の実行ディレクトリ:

```text
.agent-runs/<run_id>/
```

`dry-run` は `host_run_directory` を表示しますが、実際のディレクトリは作成しません。副作用なしで実行計画を確認するためのコマンドです。

`assist` は例外的に `--submit` なしで対話式実行します。`experiment` / `campaign` は `--submit` なしでは起動に必要なファイルを準備するだけで、ジョブは投入しません。

<a id="任意ディレクトリで実行した場合の挙動"></a>

### 投入場所と作業対象の指定

`agentrun` は、コマンドを実行した投入元ホストの現在のディレクトリを基準に実行ディレクトリを作ります。`--repo` を省略した場合は、その現在のディレクトリ自体がコンテナ内の `/workspace` に読み書き可能な状態でマウントされます。

例えばホスト側で `/path/to/my-project` にいる状態で以下を実行した場合:

```bash
cd /path/to/my-project
agentrun assist --agent codex --partition <partition>
```

主な対応関係は以下です。

```text
ホスト: /path/to/my-project                         -> コンテナ: /workspace:rw
ホスト: /path/to/my-project/.agent-runs/<run_id>    -> コンテナ: /runs:rw
ホスト: /path/to/my-project/.agent-runs/<run_id>/home    -> コンテナ: /home/sandbox
ホスト: /path/to/my-project/.agent-runs/<run_id>/scratch -> コンテナ: /scratch:rw
ホスト: /path/to/my-project/.agent-runs/<run_id>/cache   -> コンテナ: /cache:rw
計算ノード: /scratch/<submission-user>          -> コンテナ: /node-scratch:rw（存在する場合のみ）
ホスト: <ai-agent-env repository>/common/hooks      -> コンテナ: /home/sandbox/ai-agent-config/common/hooks:ro
ホスト: <ai-agent-env repository>/common/skills     -> コンテナ: /home/sandbox/ai-agent-config/common/skills:ro
```

`--repo` を指定した場合、`/workspace` にマウントされる対象だけが変わります。実行ディレクトリは引き続き `agentrun` を実行したディレクトリの `.agent-runs/<run_id>/` に作られます。

`/workspace` の中にある run の置き場所（上の例の `/workspace/.agent-runs`）は、そのままは見せません。コンテナからは、各 run の `artifacts/` だけが読み取り専用で見えます（[コンテナの中から変えられないもの](#コンテナの中から変えられないもの)）。

計算ノードの SSD 領域は **`/node-scratch`** で利用します。投入元ホストで `id -un` から取得したユーザー名を固定し、`srun` / `sbatch` で計算ノードに入った後、`/scratch/<ユーザー名>` がディレクトリとして存在する場合だけ自動で読み書き可能にマウントします。投入元ホストからこのパスが見える必要はありません。通常起動・再開・バッチ起動に共通の動作です。

マウントされるとコンテナ内の `AGENTRUN_NODE_SCRATCH=/node-scratch` が設定されます。存在しない場合は空文字になり、SSD のマウントを省略して通常どおり起動します。ディレクトリの自動作成や終了時の削除はしません。同じユーザーが同じノードで動かす実行からは同じ内容が見えるため、必要に応じて作業ごとのサブディレクトリを作成してください。別ノードからは同じ内容が見えるとは限らず、投入元への自動コピーや履歴保存にも含まれないので、残す成果物は `/runs/artifacts` へコピーしてください。

既存の `/scratch` は引き続き実行ディレクトリ内の `scratch/` を指します。`/node-scratch` は別のマウントであり、既存の一時ファイルやキャッシュの配置は変わりません。この追加のためのイメージ再ビルドは不要です。

```bash
cd /path/to/run-ledger
agentrun assist --agent codex --partition <partition> --repo /path/to/my-project
```

この場合:

```text
ホスト: /path/to/my-project                         -> コンテナ: /workspace:rw
ホスト: /path/to/run-ledger/.agent-runs/<run_id>    -> コンテナ: /runs:rw
```

エージェントは全て `/workspace` に移動してから起動します。したがって、エージェントの作業ディレクトリは `/workspace` です。Codex では CLI 側にも `--cd /workspace` を渡します。

<a id="run-directory"></a>

### 実行ディレクトリの構成

`dry-run` を除く実行は `.agent-runs/<run_id>/` を作成します。

主な構成:

| パス | 内容 |
| --- | --- |
| `.agent-runs/<run_id>/home/` | 認証情報と設定を一時配置するホーム |
| `.agent-runs/<run_id>/container_config/` | 実行専用の設定コピー |
| `.agent-runs/<run_id>/saved_settings/` | ホーム削除前に退避したエージェント設定（起動時に空で作る） |
| `.agent-runs/<run_id>/.runs-view/` | セッションの間だけある、run の置き場所を隠すための空のフォルダ。後片付けで消す |
| `.agent-runs/<run_id>/prompt.txt` | エージェントに渡す初期プロンプト |
| `.agent-runs/<run_id>/goal.yaml` | 目標の定義 |
| `.agent-runs/<run_id>/apptainer_exec.sh` | コンテナの起動コマンド |
| `.agent-runs/<run_id>/submit.sbatch` | Slurm に投入するスクリプト |
| `.agent-runs/<run_id>/live/` | 実行状態、ログ、生存確認、コマンド履歴 |
| `.agent-runs/<run_id>/artifacts/` | 報告書、変更差分、評価指標 |
| `.agent-runs/<run_id>/reviews/` | レビューの成果物 |

`.agent-runs/<run_id>/` 直下の主なファイル:

| パス | 内容 |
| --- | --- |
| `capsule.yaml` | 実行 ID、モード、エージェント、リポジトリ、目標などの実行情報 |
| `launch.json` | 再開に使う起動オプション、追加マウント、外部設定ファイルの参照先 |
| `prompt.txt` | 初期プロンプト。対話式の assist では最小限の環境説明のみ |
| `goal.yaml` | `--goal` で指定した目標ファイルのコピー。未指定ならモードとエージェントだけを記録 |
| `apptainer_exec.sh` | コンテナを起動するコマンド |
| `submit.sbatch` | `sbatch` 用スクリプト。`--submit` 時に投入する |

`live/` は実行中状態とログの置き場です。

| パス | 内容 |
| --- | --- |
| `live/status.json` | 実行状態。初期値は `{}` |
| `live/heartbeat.txt` | 最後に生存確認を書き込んだ時刻 |
| `live/current_task.md` | 現在の作業内容。初期値は `initialized` |
| `live/stdout.log` | エージェントの標準出力用。バッチ実行では空のまま残る場合がある |
| `live/stderr.log` | コンテナ起動スクリプトの標準エラー出力 |
| `live/slurm.out` | Slurm の標準出力。投入したジョブの出力は主にここで確認する |
| `live/slurm.err` | Slurm の標準エラー出力 |
| `live/command_log.jsonl` | ツール名とコマンド文字列の履歴。出力本文は含めない。空でも異常とは限らない |
| `live/events.jsonl` | 実行イベントの履歴。空でも異常とは限らない |
| `live/exit_code.txt` | ジョブ内で実行したコマンドの終了コード |
| `live/slurm_job_id.txt` | Slurm のジョブ ID。準備だけの場合は空のことがある |

`artifacts/` はエージェントが最終成果物を書く場所です。

| パス | 内容 |
| --- | --- |
| `artifacts/report.md` | 最終報告書。`verify-run` では空でないことを確認する |
| `artifacts/git_diff.patch` | エージェントが作った変更差分。変更がなければ空 |
| `artifacts/metrics.json` | 評価指標と結果の要約。初期値は `{}` |
| `artifacts/run_title.txt` | 必須の作業名。空にせず、英小文字で約 5 語の一行にする |
| `artifacts/environment.txt` | 投入したジョブの環境情報。記録を許可した項目のみ |
| `artifacts/container.txt` | Apptainer のバージョンなどのコンテナ情報 |
| `artifacts/data_manifest.txt` | 入出力データの一覧。未使用なら空 |
| `artifacts/proposed_next.yaml` | experiment / campaign での次の作業の提案 |
| `artifacts/proposed_train.sbatch` | campaign での学習ジョブの提案 |

`reviews/` は相互監査の記録置き場です。ラウンドごとに `reviews/THREAD_ID/REVIEW_ID/` を作ります（[相互監査](cross-review.md#対話による相互監査)を参照）。

`home/` はコンテナの `/home/sandbox` です。認証ファイルや書き込み可能設定はここに一時配置されます。`submit.sbatch` には終了時の後片付け処理があり、ジョブ終了時に `<run_dir>/home/` は削除されます。開始前に取り消されたジョブやノードの障害などで後片付けが動かなかったときは、投入元ホストの回収プロセスが、エージェント設定を `saved_settings/` に保存してから `home/` を削除します。

`scratch/` と `cache/` は実行ごとに独立したディレクトリで、それぞれ `/scratch` と `/cache` にマウントします。内容は実行ディレクトリ内に残り、削除するまで保持されます。同じ計算ノードであっても、別の実行には自動で引き継がれません。

`/node-scratch` は計算ノードの `/scratch/<投入元ユーザー名>` を条件付きでマウントする別の領域です。実行ディレクトリの一部ではなく、履歴保存や終了時の一時ホームの削除の対象にも含まれません。

#### 成果物・環境・一時ファイルの置き場所

再開後も使う仮想環境やツールは、プロジェクトで使っている保存先を確認して再利用します。新しく用意する場合は、`/workspace/.venv` や `/workspace/.cache` など、Git 管理外の場所に置きます。仮想環境が参照する Python 本体も、再開後に同じパスで使える場所に置いてください。

| 用途 | 置き場所 |
| --- | --- |
| 報告書、図、評価結果、保存が必要なチェックポイント | `/runs/artifacts` |
| 再利用する仮想環境・ツール・キャッシュ | プロジェクトの既存の保存先。新設する場合は `/workspace` 内の Git 管理外の場所 |
| 一時的な検証環境、ダウンロード、ビルド途中のファイル | 利用可能なら `/node-scratch` の作業専用ディレクトリ。それ以外は `/scratch` |

環境を再現するために、依存定義、ロックファイル、バージョン、セットアップ手順を `/runs/artifacts` に記録します。再開時は、過去の成果物と利用可能な環境を確認し、互換性がある環境をそのまま使います。

`/scratch` と `/cache` は再開のたびに新しく用意され、以前の内容もディスクに残ります。容量を抑えるため、エージェントは処理が終わった時点で、自分が作った一時ファイルを片付けます。再利用する環境・キャッシュと、実行中のプロセスが使うファイルは保持します。

初期作成直後や準備のみの実行では、空ファイル、`{}`、`initialized` だけのファイルが多く残ります。これは異常ではありません。`--submit` したジョブが進むにつれて `live/` と `artifacts/` が更新されます。

#### 認証ストアの仕組み

エージェント認証ファイルは `$HOME/.agentrun/auth/<agent>/`（認証ストア）から `<run_dir>/home/` に一時配置され、コンテナには `/home/sandbox` として渡されます。ホスト `$HOME` の認証ファイルを直接読み書き可能な状態でマウントする構成ではありません。認証ストアにファイルがない場合だけ、投入元ホストの `$HOME` にある元ファイルを参照します。

一時配置対象の認証ファイル:

```text
claude      $HOME/.agentrun/auth/claude/.claude/.credentials.json
            $HOME/.agentrun/auth/claude/.claude.json
codex       $HOME/.agentrun/auth/codex/.codex/auth.json
antigravity $HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/antigravity-oauth-token
            $HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/installation_id
```

`auth login --all`・`auth import --all`・`auth status` は、3 つのエージェントすべてを対象にします。作業エージェントとして起動するときも、相互監査の監査担当として呼ばれるときも、同じ認証を使います。

各エージェント CLI は、更新用トークン（`refresh_token`）が利用できれば、ジョブ実行中に期限切れになったアクセストークンを自動更新します。更新できない場合や認証が失われた場合は、再ログインして認証ストアを更新します。

```bash
agentrun auth login --agent NAME
```

`auth login`・`auth import` は、実行中のセッションの認証ファイルも書き換えます。ただし、そのセッションの中で CLI が自分で更新した認証ファイルは上書きしません（新しいトークンを古いもので戻さないため）。そのときは `[KEPT]` の行で知らせます。認証ストアの方を使いたいときは、そのセッションを終えてから `agentrun resume` します。起動時に渡した認証ファイルの SHA-256 は `~/.agentrun/auth-delivered/` に記録します。

`.agent-runs/latest` は最後に準備した実行を指します。未完了実行や準備のみの実行を指す場合があります。コンテナの中からは見えません。

<a id="protected-in-container"></a>

### コンテナの中から変えられないもの

エージェントはコンテナの中で `/runs` と `/workspace` に書けます。一方、コンテナの外（計算ノードのホストとログインノード）の agentrun は、run の中のいくつかのファイルを読んだり実行したりします。エージェントが書き換えたものをホストが信用しないよう、次のようにしています。

**`/runs` の中の起動用のファイルは読み取り専用**

| コンテナから書き換え・削除・改名できないもの | ホストでの使い道 |
| --- | --- |
| `apptainer_exec.sh`・`submit.sbatch` | ホストが実行する起動スクリプト |
| `launch.json`・`capsule.yaml`・`extensions.json`・`overseer.json` | 再開・テンプレート・監督セッションで読む起動設定 |
| `session.json` | 会話の記録の場所（再開と会話履歴で使う） |
| `saved_settings/` | 再開で引き継ぐエージェント設定 |

読み取り専用になるのは、起動のときにあるファイルだけです。たとえば、ふつうの run には `overseer.json` がないので、エージェントが作れます（作っても、`capsule.yaml` と合わないので、再開のときに監督セッションとしては扱いません）。`artifacts/`・`live/`・`container_config/`・`reviews/` などは、これまでどおり書けます。

**起動スクリプトは、準備したときの中身でしか動かない**

`apptainer_exec.sh` と `submit.sbatch` は、準備したときに SHA-256 を記録します。ホストは `runtime/agentrun/run_checked.sh` を通して、記録と同じときだけ実行します。中身は一度に読み込んでから動かすので、あとから足した行は動きません。書き換えられていれば「…は、準備したあとで書き換えられています」と表示して、終了コード 126 で止まります。

**リポジトリの中の run の置き場所は、成果物だけが見える**

| コンテナから見えるもの | 見えないもの |
| --- | --- |
| `/workspace/.agent-runs/<run_id>/artifacts/`（読み取り専用） | `latest`、ほかの run の `home/`・`live/`・`prompt.txt`・`goal.yaml` など、`.sessions/`（会話の記録）、`.hold/`（確保ジョブのフォルダ） |

- 前の run の報告書や指標は、同じパス（`/workspace/.agent-runs/<run_id>/artifacts/…`）で読めます。エージェントへの指示で `/workspace/.agent-runs/latest/…` やほかの run の `live/` を読ませていたら、run 名の `artifacts/` に直してください。
- 対象は、その run の置き場所、リポジトリ直下の `.agent-runs`、そして agentrun が使ったことを `~/.agentrun/runs-folders` に記録したリポジトリの中の置き場所です。確保ジョブのフォルダ（`~/.agentrun/hold-folders.txt`）と `~/.agentrun`（`--repo ~` のとき）は、リポジトリの中にあれば空に見えます。
- 隠す準備は、計算ノードでコンテナを起動する直前に、ホスト側の `python3`（3.7 以上）で行います。準備に失敗したとき（`python3` が動かない、`.runs-view` を作れない、など）は「リポジトリの中の run の置き場所（.agent-runs）を隠せなかったので、起動しません」と表示して、セッションを始めません。
- 置き場所は、`/workspace` に渡すのと同じリポジトリのパスから、計算ノードの上で探します。ログインノードと計算ノードで実体のパスが違う環境（ログインノードだけ `/home` がリンク、autofs など）でも、`/workspace` に見えている置き場所は隠れます。念のため、コンテナの中で `ls -a /workspace/.agent-runs` を実行し、`latest`・`.sessions` が見えないことを一度確かめてください。
- 隠す置き場所はセッションが始まるときに決めます。そのあとでリポジトリのサブフォルダに初めてできた `.agent-runs` は、動いているセッションからは見えます。`--bind` で追加したフォルダも隠しません。ほかのリポジトリの `.agent-runs` や `~/.agentrun` を含む場所はマウントしないでください。
- 作業リポジトリの `.gitignore` に `.agent-runs/` を入れておくことをおすすめします（必須ではありません。ファイル変更の記録は `.agent-runs/` の下を自分で外します）。

<a id="run-確認"></a>

### 状態・ログ・成果物の確認

```bash
agentrun status
agentrun logs
agentrun logs --follow
agentrun tail
agentrun list-runs
agentrun open-run .agent-runs/latest
agentrun verify-run .agent-runs/latest
```

挙動:

- `status`: `.agent-runs/latest/live/status.json` を表示
- `logs`: `.agent-runs/latest/live/stdout.log` を表示
- `logs --follow`: 標準出力ログを `tail -f`
- `tail`: `logs --follow` と同等
- `list-runs`: `.agent-runs/` 直下の実行を列挙
- `open-run`: シンボリックリンクを解決した実行パスを表示
- `verify-run`: 必須ファイル、JSON / JSONL の形式、終了状態を検証

`latest` が未完了実行を指している場合、`status` が `{}` のまま正常終了したり、`verify-run` が失敗したりします。これは検出として正常です。

#### 実行中の agentrun の一覧（`agentrun ps`）

`agentrun ps` は、今動いている agentrun を、Slurm のジョブごとにまとめて表示します。どのディレクトリから打っても使えます。overlap で重ねた run は、重ねた先のジョブの下に並びます。

```text
job 9001  agentrun-assist-claude  partition=gpu  node=node01  CPU=64 GPU=8  経過 1:00:00/2-00:00:00
├─ 20261117_090000_assist_claude  claude assist  ジョブ本体  repo=~/main  最終更新 1分前
│    作業: training baseline
│    ~/main/.agent-runs/20261117_090000_assist_claude
└─ 20261117_100000_assist_codex  codex assist  overlap  repo=~/sim-a  最終更新 5分前
     ~/sim-a/.agent-runs/20261117_100000_assist_codex
job 9003  hold-node  partition=gpu  node=node01  CPU=16  経過 1:00:00/2-00:00:00（agentrun 以外で起動したジョブ）
└─ 20261117_110000_assist_claude  claude assist  overlap  repo=~/sim-c  最終更新 2分前
     ~/sim-c/.agent-runs/20261117_110000_assist_claude

agentrun が動いていない実行中ジョブ（--overlap の重ね先に使えます）:
  job 9004  spare  partition=gpu  node=node01  CPU=4  経過 1:00:00/2-00:00:00
```

- [確保ジョブ](sessions.md#hold)は「（確保ジョブ。agentrun hold stop で解放）」と表示し、その下のセッションを「対話（step 3）」「バッチ（開始待ち）」のように示します。セッションのない確保ジョブは、最後に別にまとめます。
- 各 run について、エージェント・モード、ジョブ本体か overlap か、作業リポジトリ、最終更新（`live/` のファイルが最後に書かれてからの時間）、`live/current_task.md` の 1 行目、run ディレクトリを表示します。
- run は、起動時の登録簿（`~/.agentrun/active-runs`）、今いるディレクトリ、各ジョブの作業ディレクトリの `.agent-runs` から探します。ほかの場所の run は `--scan DIR`（複数可）で追加できます。
- 表示するのは、ジョブが `squeue` で実行中で、セッションがまだ終わっていない run です。投入済みで開始待ちのバッチジョブは表示しません。
- セッションが異常終了して後始末されなかった run は、ジョブが動いている間は残って見えることがあります。「最終更新」が古いものは確認してください。
- [tmux の窓](sessions.md#tmux)で動いている対話セッションには、`tmux の窓: agentrun:2（sim-a·codex。agentrun attach RUN_ID で移れます）` の行と、その窓のリポジトリのフルパス（`窓の repo: /home/…/sim-a`）を足します（窓の属性 `@agentrun_run`・`@agentrun_repo` から調べます）。`--name` で名前を付けたセッションには `名前: …` の行も出します。
- 何も変更しない、表示だけのコマンドです。

---

[← 全体を見渡す・セッションに話しかける](overseer.md) ・ [← 目次](../USER_MANUAL.md) ・ [会話履歴を残す・探す →](history.md)
