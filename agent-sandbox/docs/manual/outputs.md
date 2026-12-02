# 作業場所と出力を確かめる

セッションがどこで何を読み書きし、何を残すか、状態・ログ・成果物をどう確かめるかです。

[← 全体を見渡す・セッションに話しかける](overseer.md) ・ [← 目次](../USER_MANUAL.md) ・ [会話履歴を残す・探す →](history.md)

## この章の内容

- [作業領域と出力](#作業領域と出力)
  - [基本概念](#基本概念)
  - [投入場所と作業対象の指定](#投入場所と作業対象の指定)
  - [実行ディレクトリの構成](#実行ディレクトリの構成)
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

<a id="コンテナから変えられないもの"></a>

#### コンテナの中から変えられないもの

`/runs` と `/workspace` はエージェントが書き込める場所です。一方で、`agentrun` はコンテナの外で、run フォルダのファイルを実行したり読み直したりします。そこでエージェントが書き換えた内容が、コンテナの外で効いてしまわないよう、次のようにしています。

- **起動に使うファイルは読み取り専用**：`/runs` のうち `apptainer_exec.sh`、`submit.sbatch`、`launch.json`、`session.json`、`extensions.json`、`capsule.yaml`、`overseer.json`、`saved_settings/` は、コンテナの中から書き換え・削除・改名ができません。どれも、起動スクリプトや、`resume` で読み直す設定や会話の記録です。
- **ほかの run は成果物だけが見える**：`.agent-runs` がリポジトリの中にある（ふつうの使い方）とき、`/workspace/.agent-runs` には、各 run の `artifacts/` だけが読み取り専用で並びます。`/workspace/.agent-runs/<run_id>/artifacts/report.md` のように、ほかの run の報告書などは読めます。`home/`（認証の写し）、`launch.json`、起動スクリプト、`live/`、`.sessions/`（会話の保存領域の根元）、`.hold/`（確保ジョブのフォルダ）は見えません。並ぶのは起動した時点の run です。リポジトリ直下の `.agent-runs` と、リポジトリのサブフォルダから起動して使った `.agent-runs`（`~/.agentrun/runs-folders` に記録します）も同じように見えます。どの置き場所を隠すかも、セッションが始まる時点で決まります。リポジトリの中に置いた確保ジョブのフォルダと、`--repo` がホームを含むときの `~/.agentrun` は、空のフォルダに見えます。自分の会話の保存領域は、これまでどおり CLI のホームの中に見えます。
- **起動スクリプトは書いたとおりにだけ動く**：`apptainer_exec.sh` と `submit.sbatch` は、準備したときの中身（SHA-256）と一致するときだけ実行します。一致しなければ「…は、準備したあとで書き換えられています（SHA-256 が記録と一致しません）」と出して止まります（exit 126）。
- **シンボリックリンクをたどらない**：セッションの後始末（終了コード・状態の記録、会話の記録、一時ホームの削除）、会話履歴の保存、監督セッションの読み出しは、エージェントが `/runs` や会話の記録に置いたシンボリックリンクをたどりません。リンクになっている `live/` などは `live.untrusted-XXXX` のような別名に退けてから書きます。`.agentrun.lock` がリンクになっていたら、起動しません。

気をつけること:

- 追加マウント（`--bind`）で、`.agent-runs`・`~/.agentrun`・共有フォルダ・agentrun のチェックアウトを含むフォルダを見せると、この守りの外になります。`--repo` では、リポジトリの中の `.agent-runs` と `~/.agentrun` は隠しますが、ホームのほかのもの（`~/.ssh` など）は見えるので、`--repo $HOME` は使わないでください。セッションの中で agentrun 自体を直すときは、`--repo` に、いま動いている agentrun とは別の作業ツリーを渡してください。
- 次の `.agent-runs` は、一覧にないので見えたままです。
  - この変更より前に使い、その後一度も起動に使っていないサブフォルダのもの。気になるときは、そのフォルダからもう一度起動すると一覧に入ります。
  - セッションが始まったあとで初めて使った、リポジトリの中のもの（そのあとに始まるセッションからは隠れます）。たとえば、リポジトリ直下でセッションが動いているあいだに、サブフォルダから初めて起動すると、先のセッションからはそのサブフォルダの `.agent-runs`（動いている run の認証の写しを含む）が見えます。初めて使うサブフォルダからの起動は、同じリポジトリのほかのセッションが動いていないときにしてください。
- コンテナの中で動くもの（エージェント、エージェントが動かすテストやビルドのスクリプト、入れたパッケージ）は、自分の受信箱（`/runs/live/inbox`）に、形の合う伝言を置けます。置かれた伝言は本物と区別できずに届き、ユーザーの依頼として扱われます。差出人を確かめる仕組みはありません。形の合わないものは届けずに `inbox/rejected/` に移します。共通ルールで防げるのは、ファイルや出力の中の伝言の見出しを、伝言と取り違えることだけです（[伝言](overseer.md#messages)）。
- この変更より前に起動した run の `launch.json` は、当時コンテナから書き換えられた可能性があります。再開するときの確認は「[セッションを再開する](sessions.md#セッションを再開する)」を見てください。

設計は [TRUST_BOUNDARY_DESIGN.md](../TRUST_BOUNDARY_DESIGN.md) にまとめています。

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
| `.agent-runs/<run_id>/saved_settings/` | ホーム削除前に退避したエージェント設定 |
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
| `live/status.json` | 実行状態。初期値は `{}`。リポジトリのロックを取れずに始まらなかったバッチは `failed` と理由（`reason`：`repository_in_use` は同じリポジトリで別のセッションが動いている、`lock_file_is_a_link` は `.agentrun.lock` がリンク）を書く |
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

`home/` はコンテナの `/home/sandbox` です。認証ファイルや書き込み可能設定はここに一時配置されます。`submit.sbatch` には終了時の後片付け処理があり、ジョブ終了時に `<run_dir>/home/` は削除されます。ジョブが後片付けをせずに終わったとき（開始待ちのうちの取り消し、ノードの障害、ローカル版の異常終了）は、会話履歴の回収係が設定を退避してから `home/` を消します。

`.runs-view/` は、`/workspace` の中の run の置き場所を成果物だけに見せるための、起動時に作るフォルダです（[コンテナの中から変えられないもの](#コンテナから変えられないもの)）。後片付けで消します。

`scratch/` と `cache/` は実行ごとに独立したディレクトリで、それぞれ `/scratch` と `/cache` にマウントします。内容は実行ディレクトリ内に残り、削除するまで保持されます。同じ計算ノードであっても、別の実行には自動で引き継がれません。

`/node-scratch` は計算ノードの `/scratch/<投入元ユーザー名>` を条件付きでマウントする別の領域です。実行ディレクトリの一部ではなく、履歴保存や終了時の一時ホームの削除の対象にも含まれません。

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

`.agent-runs/latest` は最後に準備した実行を指します。未完了実行や準備のみの実行を指す場合があります。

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
- 何も変更しない、表示だけのコマンドです。

---

[← 全体を見渡す・セッションに話しかける](overseer.md) ・ [← 目次](../USER_MANUAL.md) ・ [会話履歴を残す・探す →](history.md)
