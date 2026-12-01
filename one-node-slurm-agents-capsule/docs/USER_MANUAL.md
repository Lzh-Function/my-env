# agentrun 利用マニュアル

`agentrun` は、Claude Code・Codex・Antigravity（`agy`）を Slurm の計算ノード上の Apptainer コンテナで動かすためのコマンドです。対話しながらの作業、バッチ実行、会話の再開、会話履歴の保存、エージェント同士の相互監査に対応しています。3 つのエージェントは同じ扱いで、どれでも同じ機能を使えます。エージェントを省略すると Claude Code を使います。

本書では、`agentrun` を実行してジョブを投入するマシンを**投入元ホスト**、ジョブが実際に動くマシンを**計算ノード**と呼びます。また、起動から終了までの一回の作業を**実行**と呼び、その記録を保存する `.agent-runs/<run_id>/` を**実行ディレクトリ**と呼びます。

通常の作業は計算ノード上のコンテナで行います。投入元ホストでは、起動の準備、認証、終了後の会話履歴の保存などを行います。

## 目次

- [初回セットアップ](#初回セットアップ)
  - [コマンドの登録](#コマンドの登録)
  - [コンテナイメージのビルド（初回必須）](#コンテナイメージのビルド初回必須)
  - [認証情報の登録と最初の実行](#認証情報の登録と最初の実行)
- [実行前の確認](#実行前の確認)
  - [エージェントの一覧](#エージェントの一覧)
  - [設定ファイルの検証](#設定ファイルの検証)
  - [実行環境の診断](#実行環境の診断)
  - [実行計画の確認](#実行計画の確認)
- [実行方法](#実行方法)
  - [対話しながら作業する](#対話しながら作業する)
  - [バッチで実行する](#バッチで実行する)
  - [ノードを確保して、その中で動かす（確保ジョブ）](#hold)
  - [実行中のジョブに重ねて起動する](#実行中のジョブに重ねて起動する)
  - [起動設定のテンプレート](#起動設定のテンプレート)
  - [目標ファイルの作成と指定](#目標ファイルの作成と指定)
  - [実験・継続作業の実行](#実験継続作業の実行)
  - [ウィザードで起動する・ほかの機能を使う](#wizard-mode)
  - [セッションの再開と入力補完](#セッションの再開と入力補完)
  - [全プロジェクトを見渡す（監督セッション）](#overseer)
  - [実行中のセッションに伝言を送る](#messages)
- [作業領域と出力](#作業領域と出力)
  - [基本概念](#基本概念)
  - [投入場所と作業対象の指定](#投入場所と作業対象の指定)
  - [実行ディレクトリの構成](#実行ディレクトリの構成)
  - [状態・ログ・成果物の確認](#状態ログ成果物の確認)
- [会話履歴の保存](#会話履歴の保存)
  - [保存のタイミング](#保存のタイミング)
  - [保存先と実行場所の記録](#保存先と実行場所の記録)
  - [保存する会話と出力](#保存する会話と出力)
  - [セッションログ](#セッションログ)
  - [保存上の制限](#保存上の制限)
  - [手動保存と回収の再開](#手動保存と回収の再開)
  - [SQLite に保存した会話の検索](#sqlite-に保存した会話の検索)
- [対話による相互監査](#対話による相互監査)
  - [監査の依頼と質疑応答](#監査の依頼と質疑応答)
  - [修正・反論後の再監査](#修正反論後の再監査)
  - [対象ファイルと制限](#対象ファイルと制限)
  - [中止・追加ラウンド・一括実行](#中止継続一括実行)
  - [設定と保存先](#設定と保存先)
  - [相互監査の検証](#相互監査の検証)
- [Rust と日本語 LaTeX](#rust-と日本語-latex)
- [外部サービスの認証情報](#外部サービスの認証情報)
  - [秘密情報を環境変数で渡す（任意）](#秘密情報を環境変数で渡す任意)
  - [GitHub 操作の仲介サービス（任意）](#github-操作の仲介サービス任意)
- [設定の管理](#設定の管理)
  - [エージェントごとの設定](#エージェントごとの設定)
  - [共通の指示の変更](#共通の指示の変更)
  - [スキルの管理](#スキルの管理)
  - [フックの管理](#フックの管理)
  - [拡張（agentrun の外のツール）](#拡張)
- [コマンドの登録と削除](#コマンドの登録と削除)
- [実装範囲と終了処理](#実装範囲と終了処理)
  - [現在の実装範囲](#現在の実装範囲)
  - [実行時の保護と終了処理](#実行時の保護と終了処理)
- [基本動作のテスト](#基本動作のテスト)
  - [Dockerによる疑似クラスタの検査](#dockerによる疑似クラスタの検査)
  - [実クラスタでの基本動作の確認](#実クラスタでの基本動作の確認)
- [問題が起きたとき](#問題が起きたとき)
  - [`agentrun` が見つからない](#agentrun-が見つからない)
  - [`doctor` で認証の確認が失敗する](#doctor-で認証の確認が失敗する)
  - [トークンの期限切れ・認証エラーが出る](#トークンの期限切れ認証エラーが出る)
  - [コンテナ内での Apptainer 実行が失敗する](#コンテナ内での-apptainer-実行が失敗する)
  - [`dry-run` に表示されたディレクトリが存在しない](#dry-run-に表示されたディレクトリが存在しない)
  - [`status` が `{}` のまま](#status-が--のまま)
  - [`verify-run` が `artifacts/report.md` で失敗する](#verify-run-が-artifactsreportmd-で失敗する)
  - [Codex の信頼設定を保存できない](#codex-の信頼設定を保存できない)
  - [フックが動かない](#フックが動かない)
- [コマンド一覧](#コマンド一覧)
  - [主なオプション](#主なオプション)

<a id="quick-start"></a>

## 初回セットアップ

### コマンドの登録

このマニュアルを含むリポジトリのルートで、次のコマンドを実行します。

```bash
./install.sh          # 変更内容の確認のみ
./install.sh --apply  # コマンドと Bash 補完を登録
```

`install.sh --apply` は `$HOME/.local/bin/agentrun` にシンボリックリンクを作成します。`$HOME/.local/bin` を `PATH` に含めておけば、以後は作業したいディレクトリから `agentrun` を実行できます。

<a id="image-ビルド初回必須"></a>

### コンテナイメージのビルド（初回必須）

コンテナイメージの `.sif` は Git で管理していないため、初回は計算ノードでビルドします。`runtime/apptainer/base-system.sif` がないと、`doctor` の確認で `[FAIL]` になり、エージェントを起動できません。

```bash
runtime/apptainer/build-images.sh  # 実行する内容の確認のみ
srun --partition <partition> runtime/apptainer/build-images.sh --run

# 既存イメージを強制的に作り直す場合
srun --partition <partition> runtime/apptainer/build-images.sh --run --force
```

ビルドするイメージは `base-system.sif` の一つです。エージェントの CLI は各ジョブの起動時に公式インストーラから最新版を導入するため、CLI の更新だけならイメージの再ビルドは不要です。

`--force` を省略すると、イメージがない場合や、既存のイメージが定義ファイル `base-system.def` より新しくない場合にビルドします。既存イメージのほうが新しければ、`reusing existing ...` と表示して再利用します。内容ではなく更新日時による判定なので、確実に作り直したい場合は `--force` を指定してください。

実際のビルドには Slurm のジョブ割り当てが必要です。`SLURM_JOB_ID` が設定されていない環境では `--run` によるビルドを拒否します。確認だけなら投入元ホストでも実行できます。

`--run --force` でのビルドに成功すると、旧構成の `base-agent.sif` が残っていれば削除します。ビルドに失敗した場合や確認だけの場合は削除しません。

ビルド完了後、以下で状態を確認します。

```bash
agentrun agents
agentrun validate
agentrun doctor --agent <name>   # 使用するエージェントを指定する（claude, codex, antigravity）
```

`doctor` の `image:base-system.sif` が `[OK]` になればイメージの準備は完了です。

<a id="認証情報のセットアップ初回必須"></a>

### 認証情報の登録と最初の実行

`agentrun` は各エージェントの認証情報を `$HOME/.agentrun/auth/<agent>/`（認証ストア）に管理します。

初回は **`auth login` を使う方法を推奨します**。投入元ホストでのログインと、認証ストアへの登録を一括で行います。

```bash
agentrun auth login --agent claude
agentrun auth login --agent codex
agentrun auth login --agent antigravity
agentrun auth status
```

すべてのエージェントをまとめてログイン・登録する場合:

```bash
agentrun auth login --all
agentrun auth status
```

`auth login` を使うには、対象の CLI（`claude` / `codex` / `agy`）を投入元ホストにインストールし、`PATH` から呼び出せるようにしてください。インストール先の例は `$HOME/.local/bin/` です。`agy` にはログイン用のサブコマンドがないため、`auth login --agent antigravity` は `agy` を起動します。最初の画面でサインインし、終わったら `/exit` で戻ってください。

**既にホスト側でログイン済みの場合** は `auth import` のみ実行します。

```bash
agentrun auth import --agent claude
agentrun auth status --agent claude
```

`auth import` がコピーするファイルは以下の通りです。

```text
claude      $HOME/.claude/.credentials.json
            $HOME/.claude.json
codex       $HOME/.codex/auth.json
antigravity $HOME/.gemini/antigravity-cli/antigravity-oauth-token
            $HOME/.gemini/antigravity-cli/installation_id
```

以後のジョブは、認証ストアから認証情報を実行ごとの一時ホームへコピーします。認証ストアにない場合だけ、投入元ホストの元ファイルを参照します。

実行中のセッションにも反映します。`auth login` と `auth import` は、保管場所を更新した後、Slurm ジョブが実行中の run を探し、その作業用 HOME と監査担当の HOME にある認証ファイル（Claude Code は `.claude/.credentials.json`、Codex は `.codex/auth.json`、Antigravity は `antigravity-oauth-token` と `installation_id`）を書き換えます。対象は、起動時に登録した run、実行中ジョブの作業ディレクトリとカレントディレクトリにある `.agent-runs/` の run です。見つからない run は `--run RUN_DIR` で指定してください（複数可）。`.claude.json` などの設定ファイルは書き換えません。監査担当は次の依頼のときに新しい認証を読み込むため、resume は不要です。

認証ストアをリセットして再インポートする場合:

```bash
agentrun auth reset --agent codex
agentrun auth login --agent codex
```

Codex を対話式に起動する例:

```bash
agentrun dry-run assist --agent codex --partition <partition> --show-mounts
agentrun assist --agent codex --partition <partition>
```

TTY が不要なバッチ実行にする場合:

```bash
agentrun assist --submit --agent codex --partition <partition> "作業内容を説明してください"
```

`<partition>` は利用環境の Slurm パーティション名に置き換えてください。毎回 `--partition` を書きたくない場合は、環境変数 `AGENTRUN_SLURM_PARTITION` に設定できます。

```bash
export AGENTRUN_SLURM_PARTITION=<partition>
agentrun assist --agent codex
```

`AGENTRUN_SLURM_PARTITION` も `--partition` も指定しない場合、`agentrun` はパーティション指定を Slurm に渡しません。その場合はクラスタ側の既定のパーティションを使います。

実行時間の上限は、実行プロファイルごとに既定値が決まっています。

```text
assist        01:00:00
experiment    08:00:00
campaign      08:00:00
smoke-test    00:10:00
```

時間を変える場合は `--time HH:MM:SS` を指定します。

```bash
agentrun assist --agent codex --partition <partition> --time 02:00:00
```

## 実行前の確認

<a id="agent-一覧"></a>

### エージェントの一覧

```bash
agentrun agents
```

利用可能なエージェント CLI を表示します。対応するエージェントは `codex`・`claude`・`antigravity` で、省略時は `claude`（Claude Code）を使います。Antigravity の CLI のコマンド名は `agy` です。

`--agent` はこの 3 種類だけを受け付けます。CLI のコマンド名（`agy`）や未対応の名前はエラーになります。ウィザードに保存されたエージェントが未対応なら `claude` に戻します。

例:

```text
使えるエージェント:
  codex        あり  /home/li/.local/bin/codex
  claude       あり  /home/li/.local/bin/claude
  antigravity  あり  /home/li/.local/bin/agy
```

<a id="validate"></a>

### 設定ファイルの検証

```bash
agentrun validate
```

以下を検証します。

- 必須ファイルの存在
- JSON / TOML の形
- フックスクリプトの実行権限
- エージェント別シンボリックリンク
- フック定義ファイルと生成済み設定の一致
- `common/hooks/*.py` が各エージェントの定義ファイルで分類済みであること

`validate` がフックの不一致を報告した場合は、該当エージェントの `sync-*` を実行してから再度 `validate` します。

```bash
agentrun sync-claude
agentrun sync-codex
agentrun sync-antigravity
agentrun validate
```

<a id="doctor"></a>

### 実行環境の診断

```bash
agentrun doctor --agent claude   # 使用するエージェントを指定する
agentrun doctor --all            # すべてのエージェントの認証を検証する
```

以下を確認します。

- Slurm コマンド: `sinfo`, `squeue`, `srun`, `sbatch`
- `jq`
- エージェント CLI
- 認証ファイル
- イメージ: `runtime/apptainer/base-system.sif`
- FUSE 前提条件: ホストの `/dev/fuse` と、イメージ内の `libfuse3` / `liblzo2`
- 秘密情報のファイル: 存在、アクセス権限（600 か）、設定済みの変数名、現在のディレクトリ配下に無いか
- GitHub CLI 仲介サービス: `secrets/gh.env` の `GH_TOKEN` とアクセス権限、`secrets/.env` に `GH_TOKEN` が書かれていないか
- `.agent-runs` の書き込み可否
- Git リポジトリ / ブランチ / 未コミットの変更

FUSE のチェックは常に WARN 止まりで、実行を FAIL にはしません。コンテナ内でさらに `apptainer exec` を使う場合の確認項目だからです。使う場合は `--allow-fuse` の指定と、[問題が起きたとき](#troubleshooting)を参照してください。

秘密情報の環境変数と GitHub CLI 仲介サービスのチェックも WARN 止まりです。どちらも任意のためです。

ログインノード上で `apptainer` や `uv` が見つからない場合は WARN です。計算ノードやイメージ内で提供される構成もあるため、WARN は即失敗とは限りません。

**`--all` を指定するとすべてのエージェントの認証を検証します。** 使用しないエージェントの認証ファイルが未設定の場合、そのエージェントの認証チェックが `[FAIL]` になります。使用するエージェントだけを確認する場合は `--agent NAME` を使ってください。

認証ファイルは次の場所を確認します。認証ストアになければ、投入元ホストの元ファイルを参照します。

```text
claude      $HOME/.agentrun/auth/claude/.claude/.credentials.json
            $HOME/.agentrun/auth/claude/.claude.json
codex       $HOME/.agentrun/auth/codex/.codex/auth.json
antigravity $HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/antigravity-oauth-token
```

認証ストアにもホストにも存在しない場合のみ `[FAIL]` になります。認証ストアには `agentrun auth import --agent NAME` でインポートしてください。

<a id="dry-run"></a>

### 実行計画の確認

```bash
agentrun dry-run assist --agent codex --partition <partition> --show-mounts
```

`dry-run` はエージェントを起動せず、以下を表示します。

- 実行 ID
- 実行プロファイル
- エージェント
- リポジトリパス
- 投入元ホストに作成する予定の実行ディレクトリ
- 起動方法
- Slurm の起動コマンド、または `sbatch` に渡す引数
- Apptainer コマンド
- バインドマウント
- プロンプト
- 必要な成果物

`dry-run` は `.agent-runs/<run_id>/` を作成しません。表示される `host_run_directory` は予定パスです。

## 実行方法

<a id="assist"></a>

### 対話しながら作業する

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

### バッチで実行する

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

### ノードを確保して、その中で動かす（確保ジョブ）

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

### 実行中のジョブに重ねて起動する

`--overlap JOBID` を指定すると、新しい Slurm ジョブを作らず、実行中の自分のジョブの割り当て内で、エージェントコンテナをもう一つ起動します。内部では `srun --jobid=JOBID --overlap --pty` で、そのジョブに step を追加します。資源の割り当てを待たずに、同じ計算ノードで別の作業を並行できます。

```bash
agentrun ps                             # 重ねる先のジョブ ID と、既に重ねている run を確認
agentrun assist --overlap 123456 --agent codex --repo ../my-project-review --bind ~/data:/data:ro
agentrun resume RUN_ID --overlap 123456  # 保存した会話を、実行中のジョブ内で再開
agentrun dry-run assist --overlap 123456 # 起動せずに srun と Apptainer のコマンドを確認
```

ウィザードでも、対話式の `assist` または `resume` を選ぶと、「どこで起動しますか？」の選択肢に実行中のジョブが並びます。詳しくは[ウィザード](#wizard-mode)を参照してください。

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

### 起動設定のテンプレート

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

ウィザードでの使い方は、[ウィザード](#wizard-mode)の「起動までの流れ」を参照してください。

<a id="goal-ファイル"></a>

### 目標ファイルの作成と指定

`--goal` に渡す `goal.yaml` は、エージェントに与える目標の構造化定義です。

#### テンプレートの生成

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

#### --goal の使い方

`--goal` を指定すると、`goal.yaml` がコンテナ内の `/runs/goal.yaml` としてアクセスできます。エージェントはプロンプト内の `Goal file: /runs/goal.yaml` という記述を手がかりとしてファイルを読み込みます。

```bash
agentrun init-goal
# goal.yaml を編集してから投入
agentrun experiment --submit --agent codex --partition <partition> --goal goal.yaml "目標ファイルに従って作業してください"
```

<a id="experiment--campaign"></a>

### 実験・継続作業の実行

これらは、実行プロファイルごとに目標と必要な成果物を定めたバッチ実行です。一回の投入で起動する作業エージェントは一つです。

```bash
agentrun experiment --submit --agent codex --partition <partition> --goal tests/fixtures/goal_smoke.yaml --repo . "目標ファイルに従って作業してください"
agentrun campaign --submit --agent codex --partition <partition> --goal path/to/goal.yaml --repo . "目標に沿って継続的に実験してください"
```

重要:

- `--submit` を省略すると準備だけを行い、ジョブは投入しません。
- 作業の監査は、どのモードでも使える[相互監査](#対話による相互監査)で行います。以前の `review` / `multi-review` モードは、相互監査と重なるため廃止しました。これらのモードで起動した過去の run は再開できません。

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

<a id="wizard-mode"></a>

### ウィザードで起動する・ほかの機能を使う

`agentrun wizard` は、CLI のサブコマンドをメニューから使うためのウィザードです。表示はすべて日本語です。起動処理や各機能は、通常の `agentrun` のサブコマンドと共通です。

```bash
agentrun wizard                  # 最初に「起動する」か「その他の機能」かを選ぶ
agentrun wizard --agent codex    # 起動用のオプションを付けると、最初のメニューを飛ばして起動の質問へ進む
```

最初のメニューでは、次の 3 つから選びます。最初のメニューで「← 戻る」を選ぶと、wizard を終了します。

1. **agentrun を起動する（新規・会話の再開）**：下の「[起動までの流れ](#起動までの流れ)」のとおりに質問します。最初の質問で「← 戻る」を選ぶと、最初のメニューに戻ります。
2. **その他の機能**：下の「[その他の機能](#その他の機能)」のメニューを開きます。
3. **監督セッションを起動・再開する**：[監督セッション](#overseer)を、新しく起動するか前の会話を再開するかを選び、新しく起動するならエージェントを選びます。共有フォルダがまだなければ、先にその場所を尋ねます。

入力と出力の両方に端末（TTY）が必要です。端末を使えない環境では、質問を始めずにエラーで終了します。

画面表示には、利用可能なツールを次の順で使います。

1. `gum`
2. `whiptail` または `dialog`
3. Bash の `read` / `select`

次のツールへ切り替えるときは、理由を標準エラー出力へ一行表示します。インストール方法は表示しません。

#### 起動までの流れ

1. 実行モードを選びます。メニュー末尾の「テンプレートを管理する」からは、実行中・過去の run の設定をテンプレートとして登録する、テンプレートを削除する（確認あり）、一覧と中身を見る、の操作ができます。登録元の run は、今いるディレクトリの `.agent-runs` と起動中の run の登録簿から集め、実行中のものを先頭に並べます。別のディレクトリから起動した overlap の run も一覧に出ます。
   - 選んだモードのテンプレートがある場合は「テンプレートから始めますか？」と尋ねます。テンプレートを選ぶと中身を表示し、「このテンプレートの設定を変更しますか？」と確認します。No（既定）なら、overlap 先の選択（該当する場合）と作業指示（必要な場合）だけを尋ね、要約の確認へ進みます。Yes なら、テンプレートの値を既定値として以下の項目を順に尋ねます。
   - 次にエージェントを選びます。
2. 起動方法を選びます。`assist` は対話実行かバッチ投入、それ以外はその場でバッチ投入するか準備だけにするかを選びます。
3. 対話実行（`assist` の対話式と `resume`）とバッチ投入では、「どこで起動しますか？」と尋ねます。選択肢は次のとおりです。
   - **確保ジョブに載せる**：[確保ジョブ](#hold)があれば、これが既定です。対話実行では動いている確保ジョブだけ、バッチ投入では割り当て待ちの確保ジョブも並びます。
   - **確保ジョブを新しく作り、その中で起動する**：確保するパーティション（既定はクラスタの既定）と時間（空ならパーティションの上限）を尋ねます。その際、確保するノードの CPU・メモリ・GPU を表示します。確保ジョブは起動の確認のあとに作り、対話実行では動き始めるまで待ってから起動します。
   - **専用の Slurm ジョブを起動する**：確保ジョブがなければ、これが既定です。確保ジョブがあっても `--no-hold` を付けて専用のジョブにします。
   - **実行中のジョブに overlap する**（対話実行だけ）：自分の実行中のジョブ（確保ジョブ以外）に [overlap して起動します](#実行中のジョブに重ねて起動する)。ジョブ ID、ジョブ名、パーティション、ノード、CPU 数、経過時間と制限時間を表示し、このプロジェクトの `agentrun` 実行に対応するジョブには run ID も表示します。
4. 作業リポジトリ、パーティション、GPU 数、メモリ、CPU 数、制限時間を指定します。確保ジョブや overlap を選んだ場合、資源の項目は尋ねずにそのジョブのものを使います。リポジトリには、ほかのセッションと別のものを指定します。
5. 追加マウント、FUSE の使用、秘密情報の環境変数、GitHub 操作の仲介を設定します。秘密情報と仲介の質問は、設定がある場合だけ表示します。overlap の場合も、元のジョブとは別に指定します。
6. 目標ファイルと作業指示を指定します。
7. 「この設定をテンプレートとして保存しますか？」と尋ねます。既定は保存しないです。保存する場合は名前を入力し、既存の名前なら上書きするか確認します。テンプレートから始めて値を変えた場合は、「保存しない」「そのテンプレートを上書きする」「新しい名前で保存する」から選びます。保存は起動の確認より前に行うため、最後に起動を取りやめてもテンプレートは残ります。
8. 設定の要約と CLI コマンドを確認します。テンプレートを使った場合は、その名前と変更の有無も表示します。確保ジョブや overlap の場合は、載せる先のジョブと `--overlap JOBID` を含むコマンドを表示します。確保ジョブを新しく作る場合は、`agentrun hold start …` の行も表示します。最後の起動確認で 「はい」を選ぶと実行し、「いいえ」を選ぶと起動せずに終了します。

#### その他の機能

最初のメニューで「その他の機能」を選ぶと、次のメニューを表示します。各機能は対応するサブコマンドを呼び、その出力をそのまま表示します。終わると「Enter でメニューに戻る」と表示するので、結果を読んでから次の操作へ進めます。コマンドが失敗しても wizard は終了せず、終了コードを表示してメニューに戻ります。ログの追いかけ表示など終わらない表示は、Ctrl+C でそのコマンドだけを止めてメニューに戻れます。

| メニュー | できること | 対応するコマンド |
| --- | --- | --- |
| 実行中の agentrun を見る | ジョブごとの一覧と overlap の関係 | `ps` |
| 確保ジョブ | 状態と載っているセッションの確認、作る（パーティションと時間を尋ね、確保するノードの資源を表示して確認）、セッションを 1 つ止める、解放する、終わった確保ジョブの対話セッションをまとめて再開する（tmux） | `hold status`・`hold start`・`hold cancel`・`hold stop`・`hold resume` |
| run を選んで見る | run を選び（今いるディレクトリの run と、別の場所から起動した実行中の run）、概要を見たうえで、会話の再開（セッションが終わっていて会話が保存されている run だけ。再開前に設定を表示して確認します）、ログ（末尾 200 行か追いかけ表示）、`status.json`、成果物の点検、相互監査の一覧と追いかけ表示、会話履歴の保存し直し、バッチの履歴回収（`--submit` で投入し、まだ回収が終わっていない run だけ）、設定のテンプレート登録を行う | `resume`・`logs`・`tail`・`status`・`verify-run`・`reviews`・`history`・`history --watch`・`template save --from`・`list-runs`・`open-run` |
| 会話履歴 | 一覧（作業リポジトリで絞り込み可）、キーワード検索、会話の名前の変更（新しい順に 40 件から選び、今の名前を直す。空にするとエージェントが付けた名前に戻す）、Markdown への書き出し（書き出し先は次回の既定値になります）、毎日の自動書き出しの登録と解除（cron）、書き出すノートに入れるマシンの名前（host）の登録と解除 | `history list`・`history search`・`history rename`・`history export-md`・`history schedule`・`history host` |
| テンプレートの管理 | run からの登録、中身の確認、削除（確認あり） | `template` |
| 認証 | 状態の確認、ログイン、取り込み、保存した認証の削除（確認あり） | `auth status`・`auth login`・`auth import`・`auth reset` |
| 起動内容だけ確認する | 起動と同じ質問に答えたあと、何も起動せずにマウントやコマンドを表示します。結果を見てから「この設定で実際に起動する」「設定を変更する」「wizard を終了する」を選べます。会話の再開は対象外です | `dry-run --show-mounts` |
| 環境の点検と設定 | 起動に必要なものの点検（エージェントを選択）、エージェント CLI の確認、設定ファイルの検証、テストジョブ（投入か準備のみかを選択）、フックとスキルの設定の同期（確認あり）、[共有フォルダ](#overseer)の設定と解除 | `doctor`・`agents`・`validate`・`smoke-test`・`sync-claude`・`sync-codex`・`sync-antigravity`・`shared` |
| スキル・拡張の追加と目標ファイル | フォルダか Git の URL からのスキル追加（入れる名前と上書きを選択）、今いるディレクトリへの `goal.yaml` の作成、[拡張](#拡張)の一覧・登録・解除 | `skill-install`・`init-goal`・`extension` |

各機能が表示する結果（`doctor` の `[OK]` 行など）は、サブコマンドの出力そのものです。

#### 入力と取り消し

入力欄には既定値が入り、そのまま編集できます。Enter で採用し、値を消すと空欄になります。Bash の標準入力を使う場合も同じです。

「← 戻る」または `:back` で前の項目へ戻れます。Ctrl+C、Esc、Cancel ボタン、Ctrl+D、`:cancel` はウィザード全体の中止です。何も起動せず、終了コード 130 で終了します。`whiptail` は Ctrl+C のキー入力を受け付けないため、Esc か Cancel ボタンを使ってください。

入力値は、その場で検証します。不正な場合は入力を残して修正を求めます。

| 項目 | 入力条件 |
| --- | --- |
| 作業リポジトリ | 存在するディレクトリ。`~` と相対パスは絶対パスへ展開します。Git リポジトリでなければ注意を表示します。 |
| GPU 数 | 0 以上の整数。選んだパーティションに `sinfo` 上の GPU がなければ注意を表示します。 |
| メモリ | 数値と、任意の `K` / `M` / `G` / `T`。例: `16000M`、`64G` |
| CPU 数 | 1 以上の整数 |
| 制限時間 | Slurm の時間形式。例: `HH:MM:SS`、`MM`、`D-HH:MM:SS` |
| 目標ファイル | 空欄、または存在するファイル |
| 作業指示 | 対話式の `assist` 以外では必須 |

追加マウントは、1 つずつ「マウント元（ホスト側のパス）」と「コンテナ内のマウント先」に分けて入力します。マウント元は存在するパスで、Tab で補完できます。マウント先は絶対パスで、末尾に `:ro`（読み取り専用）か `:rw` を付けられます（例: `/data:ro`）。追加マウントがある場合は、「このまま次へ」「bind を追加する」「bind を1つ除く（一覧から選択）」「bind を全て除く」から選びます。

<a id="partition-の選択"></a>

#### パーティションの選択

パーティション名を入力します。空欄なら `--partition` を付けず、クラスタの既定のパーティションを使います。今使える名前は `sinfo` で確認できます。

#### 前回の値の再利用

起動した実行の回答は `~/.agentrun/wizard-last` に保存し、次回の既定値に使います。

- モード、エージェント、起動方法、パーティション、GPU 数、追加マウント、FUSE、秘密情報・仲介サービスの有無は、前回の値を使います。
- メモリ、CPU 数、制限時間は、前回と同じモードを選んだ場合だけ使います。
- リポジトリ、目標ファイル、作業指示は、前回と同じディレクトリで起動した場合だけ使います。別のプロジェクトで前回の作業対象を引き継ぐことを防ぐためです。
- `agentrun wizard --agent claude` のように指定した値は、保存済みの値より優先します。質問は省略せず、既定値として表示します。
- 中止した場合や、起動確認で「いいえ」を選んだ場合は保存しません。
- どこで起動するか（確保ジョブ・overlap・専用のジョブ）は保存しません。ジョブは毎回 `squeue` で確認します。

#### 表示される CLI コマンド

「wizard を使わずに同じ起動をするコマンド:」の後に表示するコマンドは、コピーして同じ条件で実行できます。資源、パーティション、GPU、追加マウント、FUSE、秘密情報の参照先などを明示します。再開の場合は `--no-binds` の後に選択した追加マウントを列挙し、元の実行にあるマウントを解除した場合も再現できるようにします。

<a id="wizard-の戻るパス補完再開"></a>

### セッションの再開と入力補完

ウィザードの各ステップで「← 戻る」または `:back` を使うと前の入力へ戻れます。`:cancel`、Esc、Ctrl+C はキャンセルです。パス入力には案内を別行で表示し、`Alt+←` で前へ戻る、`Ctrl+G` でキャンセルの操作もできます。これらのキーは入力済みの既定値を消さずに使えます。リポジトリ、目標ファイル、追加マウントのホスト側パスは Tab で補完できます。
CLI の Bash 補完は `install.sh --apply` で登録されます。現在のシェルでは `source runtime/agentrun/agentrun.bash` で有効にできます（`--bind` のマウント元、`--repo`、`--goal`）。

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

<a id="overseer"></a>

### 全プロジェクトを見渡す（監督セッション）

プロジェクトごとにセッションを起動していると、「今週は何をしたか」「あのバッチは終わったか」を確かめるのに、プロジェクトを 1 つずつ見て回ることになります。監督セッションは、すべてのプロジェクトのセッションの記録を読んで、こうした質問に答える対話セッションです。自分ではプロジェクトの作業をしません。

```bash
agentrun shared set /work/USER/agentrun-shared   # 最初に 1 回。parent と計算ノードから同じパスで見える場所
agentrun overseer --agent claude                 # 監督セッションを起動（対話）
agentrun overseer resume                         # 前の会話を再開（run を選ぶ）
```

起動したら、「今週の進捗は？何をしたっけ」「プロジェクト X の昨日の作業は？」「昨夜のバッチは終わった？」のように尋ねます。

**共有フォルダ**

監督セッションには、parent と計算ノードの両方から**同じパスで見えるフォルダ**が 1 つ必要です（計算ノードからは parent のホームが見えない構成でも使えるようにするためです）。run のフォルダや確保ジョブのフォルダと同じく、作業領域の中に置きます。

- `agentrun shared set DIR` で設定します。設定は `~/.agentrun/shared.json` に入り、環境変数 `AGENTRUN_SHARED_DIR` があればそちらを優先します。`agentrun shared` で今の設定を表示し、`agentrun shared unset` で外します（フォルダの中身は消しません）。wizard では「その他の機能」→「環境の点検と設定」→「共有フォルダを設定する」です。
- フォルダには、プロジェクトの一覧（`projects/`）と、監督セッションの作業フォルダ（`overseer/`）を置きます。会話の記録などをここに写すことはありません。
- **プロジェクトの一覧**：設定したあとは、`agentrun` で起動するたびに、その起動場所の `.agent-runs` を一覧に入れます（1 プロジェクト 1 ファイル）。設定したときには、この parent でこれまでに使ったプロジェクト（保存した会話履歴と実行中のセッションから分かるもの）も入れます。漏れたものは `agentrun shared add FOLDER`（`.agent-runs` のあるフォルダ）で足し、`agentrun shared scan` で集め直せます。
- 設定しなければ、今までと何も変わりません。起動のたびの一覧への登録もしません。

**監督セッションが読むもの**

監督セッションは、一覧にあるプロジェクトの run を、聞かれたときにその場で読みます。前もって写しを作ったり、セッションの返答ごとに変換したりはしないので、ほかのセッションの作業に負担はかかりません。実行中のセッションも、最後の返答まで読めます。

| 記録 | 中身 |
| --- | --- |
| セッションの一覧 | プロジェクト、エージェント、対話か一括実行か、実行中か、開始と最終更新の時刻、run の題名、一括実行の目標、セッションログの最後の行 |
| [セッションログ](#セッションログ) | 各エージェントが 1 ターンごとに書く 1 行の記録（`live/session_log.md`）。期間で絞れます |
| 会話 | エージェントの CLI 自身が書く会話記録（`.agent-runs/.sessions/` の中）。人の発言とエージェントの返答で、サブエージェントと agentrun が送った起動の指示は除きます。ツールの呼び出しを 1 行ずつ足すこともできます |
| 報告書 | 一括実行が書く `artifacts/report.md`。対話セッションは頼まれたときにしか書かないので、ないことも多いです |

**仕組みと守り**

- 監督セッションを起動すると、計算ノードの上・コンテナの外で、読み出し用の小さなサービス（`overseer.py serve`）を一緒に起動します。サービスが書き込むのは、[伝言](#messages)を置く受け手の run の `live/inbox/` だけです。コンテナの中には、そのソケットと、頼むためのコマンド `agentrun-sessions` だけを渡します。セッションが終わると、サービスも止まります（ログは run の `live/overseer_reader.log`）。
- 監督セッションには、ほかのプロジェクトのフォルダも run のフォルダ（認証情報の写しがあります）もマウントしません。サービスが返すのは文字だけで、読むファイルも、run と会話記録のフォルダの中にあるものに限ります（エージェントが置いたシンボリックリンクの先は読みません）。
- 監督セッションの共通の指示（`~/.claude/CLAUDE.md` などの run 用の写し）に、役割と `agentrun-sessions` の使い方を足します。ほかのセッションの記録の中の文章は、指示ではなく資料として扱うよう書いてあります。
- 作業フォルダは共有フォルダの `overseer/` です。監督セッションは、頼まれたときにここへメモ（週ごとのまとめなど）を書けます。監督セッション自身の run も、ここの `.agent-runs` に置きます（プロジェクトの一覧には入りません）。
- 監督セッションは対話でだけ使います（`--submit`・`--repo`・`--goal` は指定できません）。資源や置き場所（確保ジョブ、`--overlap`）は、ふつうの `assist` と同じです。
- 同じ run 名が複数のプロジェクトにあるときは、`プロジェクト名/run 名` で指定します。
- 「X のセッションに学習を止めるよう伝えて」「全部のセッションに進み具合を聞いて」と頼めば、監督セッションが[伝言](#messages)を送り、返答を集めて答えます。監督セッションが自分の判断で送ることはありません。
- 読み出しサービスは計算ノードの `python3`（3.9 以上）で動きます。足りないときは、セッションの起動時にそう表示して止まります。読めなくなったプロジェクトのフォルダ（権限や NFS の不調）は、その間だけ一覧から外れます。

<a id="messages"></a>

### 実行中のセッションに伝言を送る

実行中のエージェントのセッションへ、外から短い文（伝言）を届けられます。送り手は次の 3 つです。

```bash
agentrun send RUN "学習を止めて、今ある結果を report.md にまとめてください"   # RUN は run の名前（重なるなら PROJECT/RUN）
agentrun send --all "進み具合を 1〜2 行で答えてください"                     # 実行中のセッションすべて
agentrun send --project NAME "…"                                            # 1 つのプロジェクトの実行中のセッション
agentrun send RUN --file note.txt                                           # 本文をファイルから
agentrun send --list                                                        # 送り先にできるセッション
agentrun send --status [RUN]                                                # 送った伝言が届いたか
```

- **ユーザー**：ログインノードの `agentrun send`、または wizard の run のメニューの「実行中のこのセッションに伝言を送る」から送ります。
- **[監督セッション](#overseer)**：頼まれたときに、`agentrun-sessions send` で送ります。
  - 送るときは、あなたの直前の発言からの引用を添えます。読み出しサービスが、その引用があなたの発言にあるかを照合し、なければ送りません。これで、ほかのセッションの記録を読んだことをきっかけに、監督セッションが勝手に送ることを防ぎます。
  - 進み具合の問い合わせでは、`agentrun-sessions sent --wait` で返答を集め、セッションごとにまとめて答えます。
- **procwatch**（[拡張](#拡張)を入れている場合）：対話セッションで `procwatch start` で起動したプロセスが終わると、「プロセス NAME が終了しました（exit N）。ログ: …」を送ります。エージェントが結果を既に見ていれば送りません。

**届き方**

伝言は受け手の run の `live/inbox/` に置かれ、次のどれか早いときに届きます。受け手のエージェントには、前置き（`［監督セッション経由のユーザーの依頼 日時］`・`［ユーザーからの伝言 日時］`・`［プロセス終了の通知 日時］`）付きで見え、ユーザーの依頼として扱うよう共通の指示に書いてあります。

| 受け手の状態 | 届くとき |
| --- | --- |
| 作業中（ツールを使っている） | 次のツール呼び出しの直後に、追加の情報として渡す（作業は止めない） |
| 返答を終えようとしている | 終了を 1 回止めて、伝言に対応させる |
| 一括実行 | 上の 2 つと同じ。長いツール呼び出しの最中は、それが終わったところで届く |
| 対話セッションで入力待ち | 端末の中継が、入力欄に本文を貼り付けて Enter を送る（下の条件を満たしたとき） |
| 終わったセッション | 送れない（`agentrun send` は断る）。届く前に終わった伝言は「未配達」のまま残る |

入力待ちの対話セッションには、次の条件をすべて満たしたときに届きます。あなたが打っている途中の文と混ざらないようにするためです。

- エージェントが返答を終えている（あなたが最後に Enter を押したあとに、返答を終えている）。
- 最後のキー入力から 60 秒たった（`AGENTRUN_INBOX_QUIET` で秒数を変えられます。ログインノードで設定すればコンテナに渡ります）。
- 入力欄に書きかけの文がない。押したキーを数えて推定し、画面の入力欄も読んで確かめます。矢印キーや補完などで推定できなくなったら、次に Enter を押すまで届けません。

届かなかった伝言は消えず、エージェントが次にツールを使うか返答を終えたときに届きます。

**端末の中継**

対話セッションでは、CLI を端末とのあいだの中継（`terminal-session.py`）の中で動かします。キー入力と画面はそのまま受け渡し、Ctrl+Z・Ctrl+C・画面サイズの変更・終了の扱いは今までどおりです。おかしな動きをするときは、`AGENTRUN_TERMINAL_RELAY=0` を設定して起動すると、中継を使わない今までの形に戻ります（このとき、入力待ちの対話セッションには伝言が届きません。作業中には届きます）。中継の記録は run の `live/terminal_relay.log` です。

詳しい設計は [SESSION_MESSAGES_DESIGN.md](SESSION_MESSAGES_DESIGN.md) を見てください。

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

`reviews/` は相互監査の記録置き場です。ラウンドごとに `reviews/THREAD_ID/REVIEW_ID/` を作ります（[相互監査](#対話による相互監査)を参照）。

`home/` はコンテナの `/home/sandbox` です。認証ファイルや書き込み可能設定はここに一時配置されます。`submit.sbatch` には終了時の後片付け処理があり、ジョブ終了時に `<run_dir>/home/` は削除されます。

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

- [確保ジョブ](#hold)は「（確保ジョブ。agentrun hold stop で解放）」と表示し、その下のセッションを「対話（step 3）」「バッチ（開始待ち）」のように示します。セッションのない確保ジョブは、最後に別にまとめます。
- 各 run について、エージェント・モード、ジョブ本体か overlap か、作業リポジトリ、最終更新（`live/` のファイルが最後に書かれてからの時間）、`live/current_task.md` の 1 行目、run ディレクトリを表示します。
- run は、起動時の登録簿（`~/.agentrun/active-runs`）、今いるディレクトリ、各ジョブの作業ディレクトリの `.agent-runs` から探します。ほかの場所の run は `--scan DIR`（複数可）で追加できます。
- 表示するのは、ジョブが `squeue` で実行中で、セッションがまだ終わっていない run です。投入済みで開始待ちのバッチジョブは表示しません。
- セッションが異常終了して後始末されなかった run は、ジョブが動いている間は残って見えることがあります。「最終更新」が古いものは確認してください。
- 何も変更しない、表示だけのコマンドです。

<a id="conversation-archives"></a>

## 会話履歴の保存

会話履歴は、`agentrun` を実行した投入元ホストで Markdown と SQLite に保存します。変換にはシステム Python の標準ライブラリを使います。モデルの呼び出し、追加の Python パッケージ、イメージの再ビルドは不要です。

保存した会話と、Obsidian 向けに書き出したノートが実際にどんな形になるかは、[`docs/history-examples/`](history-examples/) に見本があります。

### 保存のタイミング

| 実行方法 | 終了時の処理 |
| --- | --- |
| 対話式の `assist` / `resume` | `srun` が戻った後、投入元ホストでセッションの終了を記録し、会話履歴を保存してから一時ホームを削除します。 |
| `--submit` によるバッチ実行 | 計算ノード側でセッションの終了を記録し、一時ホームを削除します。投入元ホストの回収プロセスがジョブの終了を待ち、永続化済みの履歴を保存します。ジョブの投入コマンド自体は、終了を待たずに戻ります。 |
| 確保ジョブの中のバッチ実行 | 上と同じですが、回収プロセスはジョブではなく、その run の終了の印（`live/session_finished.txt`）を待ちます。確保ジョブが動いたままでも、run が終われば保存します。 |

対話式の場合、`/exit` の後に後片付けの進み具合を 1 手順ずつ端末に表示します。Ctrl+C は効かないので、終わるまでお待ちください。どの手順にも上限時間があり、上限を過ぎた手順は打ち切って次へ進みます。

```text
agentrun: エージェントが終了しました。後片付けをしています（Ctrl+C は効きません。数十秒お待ちください）
  相互監査サービスを停止しています（最大 15 秒）… 完了（0.4 秒）
  コンテナと Slurm のジョブを閉じています…   （確保ジョブや overlap の中では「Slurm のステップを閉じています（ジョブはそのまま）」）
  …Slurm のジョブが閉じるのを待っています（15 秒経過）
  Slurm のジョブが閉じました（エージェント終了から 18 秒）

  会話の終了を記録しています（最大 10 秒）… 完了（0.2 秒）
  会話履歴を保存しています（最大 10 分）… 完了（3.1 秒）
  一時 home を削除しています（最大 15 秒）… 完了（0.8 秒）
agentrun: 後片付けが終わりました。対話セッション終了（exit=0）。実行記録: …
```

Slurm のジョブを閉じる段階では、15 秒ごとに経過時間を表示します。この段階では Slurm の状態を 5 秒ごとに確認し、ジョブの終了を確認できたのに `srun` が戻らない場合は、`srun` を止めて次へ進みます。失敗した手順の詳細は、`live/post_exit.log`、`live/history_export.log`、`live/home_cleanup.log` に残ります。

回収プロセスは、5 秒ごとに `squeue` で状態を確認します。終了済みのジョブ ID が `squeue` に拒否された場合は、`sacct` でも確認します。照会に失敗しただけでは終了と判定しません。

実行ディレクトリ名に作業の要約が追加されても、元の実行 ID を使って追跡します。また、実行ごとのロックにより回収プロセスの重複起動を防ぎます。

### 保存先と実行場所の記録

全プロジェクトの履歴を、投入元ホストの `~/.agentrun/history/` に集約します。

| パス | 内容 |
| --- | --- |
| `.agent-runs/<run>/live/history_export.json` | 保存状態、ホスト名、保存先、警告 |
| `.agent-runs/<run>/live/history_export.log` | 対話実行の保存処理の診断ログ |
| `.agent-runs/<run>/live/session_finished.txt` | バッチ実行の終了処理完了を示すファイル |
| `~/.agentrun/history/runs/<archive_id>/conversation.md` | 閲覧用の Markdown |
| `~/.agentrun/history/runs/<archive_id>/metadata.json` | 実行情報と元の会話履歴の情報。セッションログの行（`session_log`）も入ります |
| `~/.agentrun/history/runs/<archive_id>/session_log.md` | その run のセッションログ（`live/session_log.md`）の写し。ログがなければ作りません |
| `~/.agentrun/history/index.sqlite3` | 全プロジェクト共通の会話データベース |
| `~/.agentrun/history/jobs/<archive_id>.json` | バッチのジョブ ID、投入元、回収状態 |
| `~/.agentrun/history/jobs/<archive_id>.log` | バッチ履歴の回収ログ |

保存先を変える場合は、起動前に次を設定してください。手動保存や回収の再開時にも同じ設定を使います。バックグラウンドの回収プロセスにも、この保存先が引き継がれます。

```bash
export AGENTRUN_HISTORY_DIR=/absolute/path/to/history
```

保存用 ID の `archive_id` は、元の実行 ID と `.agent-runs` の親ディレクトリの絶対パスから作るハッシュを組み合わせます。別プロジェクトで実行 ID が重なっても、履歴を上書きしません。Markdown は共通の保存先にのみ作成し、各実行の `live/history_export.json` からその場所を確認できます。以前のプロジェクト内に保存された履歴は移動しません。共通の索引に追加したい場合は、その実行の履歴を再保存してください。

実行情報には、次の二つの場所を区別して記録します。

| 項目 | 記録する場所 |
| --- | --- |
| `launcher_cwd` | `agentrun` を実行した投入元ホスト上のディレクトリの絶対パス |
| `repo` | `--repo` で指定した作業対象。コンテナでは `/workspace` に対応 |

後から別のディレクトリで履歴を保存し直しても、これらの値は変わりません。古い実行記録に `launcher_cwd` がない場合は `null` として保存します。作業対象や、コンテナ内の会話履歴に残る `cwd` から元の投入場所を推定して埋めることはしません。

### 保存する会話と出力

Markdown には、ユーザーの発言と、画面に表示されるアシスタントの応答を会話順に保存します。ツールの入力・結果、コマンド出力、モデルの思考、記録されていれば終了情報やファイルの変更内容も、折りたたみ表示で収録します。

- Codex に標準出力・標準エラーの区別がない場合は、結合された出力を保存します。
- Claude のツール結果は、構造化されたデータとエラー文字列の両方に対応します。ツール結果をユーザーの発言として表示することはありません。
- Antigravity は、会話ごとの記録（`brain/<会話 ID>/.system_generated/logs/` の `transcript_full.jsonl`、なければ `transcript.jsonl`）を読みます。ユーザーの発言は、agy が付け足す時刻などの情報を除いた本文だけを保存します。ツールの呼び出しと結果は呼んだ順に対応付け、失敗した呼び出しはエラーとして残します。agy が自分で挟む注意書き（システムメッセージ）は、別の折りたたみ表示にします。
- サブエージェントの履歴と、`/clear`・`/new` で追加されたセッションは、別の節として収録します（一覧と書き出しでは、`/clear` 後を別の会話として扱います。「保存した会話の一覧と検索」を参照）。
- 元の履歴に含まれる `source` / `originator` は実行情報に残します。オブジェクト形式の `source` にも対応します。

モデルの思考（thinking）は、元の記録に読める形で残っているものを、会話とは別の折りたたみ表示で保存します。Claude Code は `thinking` ブロック、Antigravity は `thinking` の項目、Codex は分析用のメッセージと推論の要約（`summary`）です。Codex は推論そのものを暗号化して保存し、Claude Code も多くの思考を中身のない形で残すため、そうしたものは保存されません。システム指示・開発者指示、暗号化された推論、画像のバイナリデータ、重複した API リクエスト本体は保存対象から除きます。Codex の同じ発言が複数のイベントに現れても、Markdown には重複して表示しません。

保存時には会話ファイル全体を読みます。末尾だけを読む `resume --preview` とは別の処理です。JSONL の最終行だけが途中で切れている場合は、その行を飛ばして注記します。途中の行が壊れている場合は、黙って欠落させず保存処理を失敗させます。

<a id="セッションログ"></a>

### セッションログ

エージェントは、作業の要約を run の `live/session_log.md` に 1 行ずつ書きます。書かせるのはフック（`session_log.py`）で、Claude Code・Codex・Antigravity のどれでも同じです。

```text
- 2026-11-20 10:20 （途中）凡例の位置を調べた
- 2026-11-20 10:30 図2の凡例を枠の外に移した
```

- **返答の終わり**：返答が終わって止まるたびに、その返答でしたことを 1 行書かせます。
- **長い返答の途中**：1 回の返答が長く続くとき（/goal や長い実験など）は、返答の途中でも「（途中）」の付いた行を書かせます。判定は機械的で、ツールを使うたびに（Antigravity ではモデルを呼ぶ前に）時刻を比べるだけです。最後の行と、その返答を始めた時刻の新しいほうから 20 分たったときだけ、1 行書くよう指示します。作業はそのまま続きます。短い返答が続く作業では、返答の終わりの行が先に書かれるので、この指示はほとんど出ません。返答と返答の間の待ち時間は数えません。
  - 間隔は `AGENTRUN_SESSION_LOG_INTERVAL`（分。既定は 20）で変えられ、`0` にすると返答の途中の行は書かせません。起動するときに設定しておくと、コンテナの中のフックに渡します（`AGENTRUN_TIMEZONE` も同じです）。
  - Claude Code のサブエージェントと、相互監査のレビュー担当には書かせません。
  - 対話セッションの最初の返答（指示待ちの返事）には書かせません。起動時に agentrun が `live/.session_log_waiting` を置き、フックはそれを消すだけで止まらせます。
- 行は日本語で 40 字以内、時刻はフックが日本時間（`AGENTRUN_TIMEZONE` で変更可）で埋めます。
- **会話履歴への取り込み**：run を保存するとき、ログの行も一緒に保存します（アーカイブの `session_log.md` と `metadata.json`）。一覧では最後の行を「最後の作業」として表示し、検索ではログの行も探します。書き出すノートには、最初の節「## セッションログ」として入れます。resume した会話は、各 run のログをまとめて時刻の順に並べます（同じ行は 1 回だけ）。`/clear` で分けた会話には、時刻で振り分けます。

### 保存上の制限

Claude の長い出力は、永続化されたプロジェクト履歴や実行ごとの一時領域にある補助テキストファイルからも取り込みます。Claude の一時ディレクトリは `/scratch/claude` に設定し、投入元ホストから出力を回収できるようにしています。永続化対象外のパスは読みません。

補助ファイルの欠落やテキスト以外のデータ、分割・分岐前の履歴への参照は注記します。CLI が既に破棄した出力や、保存されていない過去の会話までは復元できません。元の JSONL と永続化された補助ファイルは、`.sessions/` や `scratch/` に残ります。

一回の実行につき、保存時点の Markdown 一式と SQLite の `conversations` テーブルの一行を作成します。再保存すると同じ行を更新します。再開した実行には新しい保存データを作り、セッションキーで以前の実行と関連付けます。以前の実行の保存データは変更しません。

共通の保存先にある Markdown と SQLite は、実行ディレクトリの改名やプロジェクトの削除後も残ります。ただし、再保存にはプロジェクト側の実行記録と元の会話履歴が必要です。履歴の保存ディレクトリは本人だけが利用できる権限とし、ファイルは `0600` で作成します。

### 手動保存と回収の再開

```bash
agentrun history                         # 最新の実行を保存
agentrun history RUN_ID                  # 指定した実行を再保存。改名後も指定可能
agentrun history /absolute/path/to/run
agentrun history --watch RUN_ID          # 投入元ホストで終了を待ち、履歴を回収
agentrun history list                    # 保存した会話の一覧（どこからでも。下記参照）
agentrun history search 語...            # 保存した会話の全文検索
agentrun history export-md DIR            # 1 会話 1 ファイルで書き出し（Obsidian 向け）
agentrun history export-md DIR --live     # 実行中のセッションも今の内容で保存してから書き出し
agentrun history host set david02          # 書き出すノートに host を入れる（host で表示、host unset で解除）
agentrun history schedule DIR [--at 04:00]  # 毎日の自動書き出しを cron に登録（--off で解除、引数なしで状態表示）
```

投入元ホストの再起動などで回収プロセスが止まった場合は、元の投入元ホストで `history --watch` を実行してください。

準備だけを行った後で `submit.sbatch` を手動投入した場合は、`live/slurm_job_id.txt` にジョブ ID が書かれてから回収したいホストで `history --watch` を実行するか、終了後に `history` を実行します。元のセッション記録が必要なため、会話の永続化に対応する前の実行は保存対象にできません。

保存に失敗すると、`live/history_export.json` と診断ログに記録します。エージェントの終了コードは変えず、一時ホームの削除も続行します。元の永続化済み履歴は残るため、後から再保存できます。

対話実行の終了処理では、履歴保存を最大 120 秒で打ち切ります。時間切れを記録して一時ホームの削除へ進むため、時間のかかる履歴は `agentrun history` で再保存してください。手動保存には、この終了処理用の制限時間はありません。回収時には `SQUEUE_PARTITION` などの表示用フィルタを無視し、実行中のジョブを見失わないようにします。

### 保存した会話の一覧と検索

どのディレクトリからでも、保存した全プロジェクトの会話を、最後に動いた会話から順に一覧・検索できます。

```bash
agentrun history list                      # 最後に動いた順に 20 件
agentrun history list --repo chem --limit 50
agentrun history search 学習率 loss         # すべての語を含む会話（大文字小文字は区別しない）
agentrun history search OOM --agent codex
agentrun history rename 20261113_120000 発表用の再学習   # 会話に名前を付ける（ID は一覧の「ID:」）
agentrun history rename 20261113_120000 --clear          # エージェントが付けた名前に戻す
```

1 件が 1 つの会話です。resume した run は元の run と同じ会話の続きなので、何回 resume しても 1 件にまとめます。中身は最後の run で保存したもの（それまでの全文を含みます）を使います。中のセッションは、始まった時刻の古い順（最初の会話、1 回目の resume、2 回目の resume…）に並べます。以前の版で保存した履歴も、読み出すときにこの順へ並べ直します。

run の中で `/clear`（Codex では `/new` も）を実行すると、その後は別の会話として 1 件に数えます。CLI が `/clear` のたびに新しい会話 ID で記録し直すためです。
- 区切りは次のとおりです。Codex と Antigravity は、サブエージェント以外の新しいセッションが現れたところで区切ります（resume や会話の圧縮では同じセッションが続くため）。Claude Code は、`/clear` で始まるセッションのところでだけ区切ります（古い Claude Code は resume や圧縮でも新しいファイルを作っていたため、それらは同じ会話として扱います）。
- サブエージェントは、呼び出した会話に入れます。相互監査のレビュー担当とその結果は、レビューの時刻にしていた会話（その時刻までに最後に始まった会話）に入れます。
- セッションログの行は、行の時刻で振り分けます。会話の始まった分（秒は切り捨て）から、次の会話が始まる分の前までの行が、その会話の行です。
- run の `run_title.txt` は、その run の最後の会話のタイトルとして使います。それより前の会話は、`history rename` で名前を付けない限り、最初の依頼をノートの名前にします。
- 2 つ目以降の会話の ID は、`20261113_120000_assist_codex~2` のように最初の run の ID に `~番号` を付けたものです。一覧では「（/clear 後の 2 つ目の会話）」と表示し、始めた日時はその会話の最初の発言の時刻です。`~番号` なしの run の ID は、その run の最初の会話を指します。
- `/clear` 前に書き出していたノートは、最初の会話のノートとしてそのまま更新します。`/clear` 後の会話は新しいノートになります。分かれた会話のノートには、プロパティ `conversation_id`（CLI の会話 ID）が付きます。
- アーカイブ（`conversation.md`）は今までどおり run ごとに 1 つで、分けるのは一覧・検索・書き出しのときだけです。以前に保存した履歴にもそのまま効きます。

1 件ごとに、会話を始めた日時・エージェント・モード・作業リポジトリ名・タイトル、最終更新（会話の最後の発言の時刻。日本時間で、`AGENTRUN_TIMEZONE` で変えられます）と resume の回数、最初の依頼、セッションログの最後の行（「最後の作業」）、検索語に一致したセッションログの行と会話の前後の文、会話の ID（最初の run の ID）と Markdown のパスを表示します。タイトルは、`history rename` で付けた名前があればそれを、なければ最後の run から順にさかのぼって最初に見つかった `run_title.txt` を使います（resume ではタイトルが書かれないことがあるためです）。どの run にもタイトルがない場合は、一覧では空欄にし、書き出すノートの名前には最初の依頼を使います。

```text
2026-11-13 12:00  codex  assist  chem-model  retrained chem model
    最終更新: 2026-11-17 22:40（resume 2 回）
    最初の依頼: 学習率を下げて再学習して
    最後の作業: 2026-11-17 22:40 学習率 1e-4 で再学習し loss 0.31 を確認した
    一致: …### Assistant · loss は 0.31 まで下がった
    ID: 20261113_120000_assist_codex    ~/.agentrun/history/runs/20261113_120000_assist_codex-58327cfed3fda308/conversation.md
```

「最初の依頼」は、ユーザーが書いた最初の発言です。バッチ実行では、起動時に渡した依頼（`User goal:` の中身）を表示します。

対話式の起動では、agentrun が開幕に自動のプロンプト（「Wait for the user's first instruction」で終わるもの）を送ります。ユーザーがそのあと何も依頼しなかった会話は、一覧・検索・書き出しのどれにも出しません。エージェントがその自動のプロンプトに返事をしていても同じです。`/exit` や `/model` のような CLI の操作だけの会話もここに含みます。引数付きのコマンドやスキルの呼び出しは依頼として数えます。アーカイブ自体は残すので、`~/.agentrun/history/runs/` には残っています。

`history rename` で付けた名前は `~/.agentrun/history/titles.json` に保存します。アーカイブや run の `run_title.txt` は書き換えません。ID は一覧の「ID:」の値で、resume した会話ならどの run の ID でも指定できます。前方一致でも、1 件に決まれば受け付けます。

`--repo` は作業リポジトリのパスの一部で絞り込みます。検索対象は Markdown の全文とセッションログで、ツールの出力と実行情報も含みます。データベースは読み取り専用で開くので、一覧や検索で履歴が変わることはありません。

### Obsidian などへの書き出し

`agentrun history export-md DIR` は、保存済みの会話を 1 会話 1 ファイルの Markdown として `DIR` に書き出します。会話を作り直すのではなく、保存済みのデータから読みやすい形のコピーを作ります。`~/.agentrun/history/` の中身は変わりません。

```bash
agentrun history export-md ~/vault/agent-history            # 全プロジェクトの会話
agentrun history export-md ~/vault/agent-history --repo chem # 作業リポジトリで絞り込み
agentrun history export-md ~/vault/agent-history --live      # 実行中のセッションも含める
```

`--live` を付けると、書き出しの前に、まだ終わっていないセッションをその時点の内容で保存します（`agentrun history RUN` で 1 つずつ保存するのと同じです）。対象は、今いるディレクトリの run と、別の場所から起動して登録されている run のうち、Slurm のジョブが実行中のものです。Slurm に問い合わせできないときは、ジョブを投入済みで終了の記録がない run を実行中とみなします。保存されるのはその時点までの内容で、書きかけの最後の 1 行は飛ばします。セッションを終えると終了時の保存が全文で上書きし、次の書き出しで同じノートが更新されます。ウィザードの書き出しでも、書き出し前に「実行中のセッションも保存するか」を尋ねます（既定は「はい」）。

#### 毎日の自動書き出し

```bash
agentrun history schedule ~/vault/agent-history            # 毎日 04:00（東京時間）に書き出す
agentrun history schedule ~/vault/agent-history --at 05:30 # 時刻を変える（登録し直すと置き換わります）
agentrun history schedule                                  # 登録内容と前回の結果を表示
agentrun history schedule --off                            # 解除
```

自分の `crontab` に 1 行だけ登録し、毎日決まった時刻に `history export-md DIR --live` と同じ処理をします。実行中のセッションをその時点の内容で保存したうえで、保存済みの全会話を書き出します。変わった会話のノートだけが書き直されます。

- 時刻は東京時間（`AGENTRUN_TIMEZONE` を設定していればその時間帯）で指定します。登録時にサーバーの時計の時刻に直して書き込みます。サーバーの時間帯が違えば、その時刻も表示します。
- 登録時の `PATH` と、`AGENTRUN_HISTORY_DIR`・`AGENTRUN_TIMEZONE` を cron の行に書き込みます。cron の最小限の環境でも `squeue` や同じ履歴の保存先を使えます。
- 自分で書いた crontab の行には触れません。agentrun の行には `# agentrun-history-export` の印が付いていて、置き換えや解除はこの印の行だけを対象にします。
- ログは `~/.agentrun/history/auto-export.log`（大きくなったら古い半分を捨てます）、前回の結果は `~/.agentrun/history/auto-export.json` です。
- 前回の書き出しが失敗していると、`history list` の先頭に注意を表示します。
- 前回の書き出しがまだ続いているうちに次の時刻になった場合は、二重に動かさず前回の方に任せます。
- ウィザードでは「その他の機能」→「会話履歴」→「毎日の自動書き出しを設定する（cron）」から登録・解除できます。

- ファイル名は `2026-11-13 1200 retrained chem model.md` のように、会話を始めた日時とタイトル（一覧と同じ決め方）にします。Obsidian やファイル同期で使えない文字（`/ : # [ ]` など）は空白に置き換えます。
- 冒頭は Obsidian のプロパティ（YAML フロントマター）で、`date`（会話を始めた日時）、`agent`、`mode`、`repo`、`title`、`run_id`（最初の run）、`archive_id`、`archived_at`、`tags: [agentrun]` を持ちます。`last_active`（最終更新）も入ります。`agentrun history host set NAME` でマシンの名前を登録してあれば、`host: NAME` と `host/NAME` のタグも入ります（登録していなければ、どちらも書きません。ログインノードのホスト名は使いません）。resume した会話には、`runs`（経由した run の一覧）と `resumes`（回数）も入ります。
- resume しても同じノートを更新します。ファイル名の日時は会話を始めた日時のままです。以前の版が resume ごとに書き出した重複ノートは、次の書き出しで削除して 1 つにまとめます。
- 依頼のない会話（上記）のノートを以前に書き出していた場合は、次の書き出しで削除します。名前を変えた会話は、次の書き出しでノートの名前も変わります。
- 本文の最初の節は「## セッションログ」で、その会話のセッションログの行を古い順に並べます（開いたままの箇条書き）。ログのない会話（以前の版の run など）には、この節を書きません。
- 本文は保存済みの `conversation.md` を Obsidian で読みやすい形に直したものです。
  - 発言の見出しは `### 🧑 ユーザー · 11/18 14:30`、`### 🤖 Claude · 11/18 14:31` のように、日本時間の短い時刻を付けます（`AGENTRUN_TIMEZONE` で変えられます）。
  - ツールの呼び出しと結果、コマンドの実行、ファイルの変更、セッション情報、CLI が自動で挿入したメッセージは、閉じた状態の callout（`> [!example]-` など）に入れます。エラーになったツール結果は `[!failure]` で表示します。
  - 発言の中の見出しは太字の行に変えて、アウトラインには発言の見出しだけが並ぶようにします。発言の中の `#単語`、`[[`、`%%` はタグ・リンク・コメントとして扱われないようにエスケープします。コードブロックとインラインコードの中は変えません。
  - 閉じた callout にしたブロック（ツール・コマンド・ファイル変更・モデルの思考・セッション情報・自動で挿入されたメッセージ・相互監査の詳細）は、行頭の `%% agentrun:begin <種類> %%` の行と `%% agentrun:end %%` の行で囲みます。種類は `tool`、`thinking`、`session`、`injected`、`review` です。思考は `> [!abstract]- 💭 思考` として表示します。この 2 行は Obsidian のコメントなので表示されません。エージェントに要約させるときなど、会話だけが必要なら次のように除けます。ノートの先頭にも、同じ説明を HTML コメント（表示されません）で書いてあるので、ノートを渡されたエージェントが自分で気づけます。

    ```bash
    sed '/^%% agentrun:begin /,/^%% agentrun:end %%$/d' "2026-11-13 1200 retrained chem model.md"
    ```

    発言の中の `%%` はエスケープするので、会話の文が区切りの行に見えることはありません。発言の中のコードブロックに `%% agentrun:` で始まる行があるときだけ、その行の先頭に空白を 1 つ足します。
- 2 回目以降は、前回から保存し直された会話と新しい会話だけを書き直します。書き出し形式が変わったときは、このコマンドが前に書いたノートもすべて書き直します。タイトルが変わった会話はファイル名も変わり、古いファイルは削除します。
- 書き出した記録は `DIR/.agentrun-export.json` に残します。このコマンドが書いていないファイルは上書きも削除もしません。同じ名前のファイルが既にあれば、` (2)` のような番号を付けた名前で書き出します。
- ノートの名前を Obsidian で変えたり、`DIR` の中の別のフォルダへ移したりしても、そのまま使えます。記録した名前のノートが見つからないときは、`DIR` の中（`.` で始まるフォルダを除く）のノートを冒頭のプロパティの `archive_id` で照合し、見つかったノートをその名前と場所のまま更新します。名前を変えたノートは、そのあと会話の名前が変わっても付け直しません。移しただけのノートは、移した先のフォルダの中で名前を付け直します。`.agentrun-export.json` を消した場合も同じ照合で元のノートを見つけるので、重複したノートはできません。
- 照合に使うので、プロパティの `archive_id` の行は消さないでください。ノートは毎回まるごと書き直すため、ノートの中に書き足した内容は残りません。
- ファイルは本人だけが読める権限（`0600`）で作ります。会話にはコマンドの出力も含まれるので、共有する保管庫に書き出すときは中身に注意してください。

サーバーで書き出したフォルダを手元にコピーする（`scp -r`、`rsync` など）か、同期しているフォルダを書き出し先にしてください。

### SQLite に保存した会話の検索

SQLite には、`archive_id`（主キー）、`run_id`、`run_parent`、`agent`、`repo`、`launcher_cwd`、`session_key`、`markdown_path`、`metadata_json`、`markdown`、`updated_at` を保存します。Markdown 本文もデータベース内に含まれます。

次は本文を検索する例です。SQLite のコマンドや追加の Python パッケージは不要で、Python の標準ライブラリ `sqlite3` を使います。

```python
import os
from pathlib import Path
import sqlite3

root = Path(os.environ.get("AGENTRUN_HISTORY_DIR", "~/.agentrun/history")).expanduser()
with sqlite3.connect(root / "index.sqlite3") as db:
    rows = db.execute(
        "SELECT archive_id, agent, repo, launcher_cwd, markdown_path "
        "FROM conversations WHERE markdown LIKE ?",
        ("%experiment%",),
    ).fetchall()
```

## 対話による相互監査

作業エージェント（Claude Code・Codex・Antigravity のどれか）の作業を、ほかのエージェントに監査させられます。依頼ごとに監査担当を選べ、2 つの監査担当へ同時に依頼することもできます。共通スキルの `cross-review` が、監査依頼、質問への回答、修正・反論後の再監査を案内します。監査は作業中の Slurm ジョブに割り当てられた資源で実行し、追加のジョブは投入しません。

監査担当の認証情報を投入元ホストで準備してください。既にログイン済みなら `agentrun auth import --all` で登録できます。Antigravity の場合は、ホストの `agy` でログインしてから `agentrun auth import --agent antigravity` を実行します（`agentrun auth login --agent antigravity` は `agy` を起動します。ログイン後に `/exit` で終了してください）。保存するのは `~/.gemini/antigravity-cli/` の `antigravity-oauth-token` と `installation_id` だけです。監査担当の認証がなくても通常の作業は開始できますが、その監査担当への依頼は認証不足（`missing_authentication`）として失敗します。実行中にホストで `agentrun auth login` か `agentrun auth import` を実行すると、実行中の run にも反映され、次の監査依頼から新しい認証を使います（[認証情報の登録](#認証情報のセットアップ初回必須) を参照）。

作業エージェントには `cross-review` の MCP サーバーを自動登録します。MCP は、エージェントから監査用のツールを呼び出すための接続方式です。監査用 CLI は最初の依頼時に導入し、その実行中は再利用します。監査側で更新された認証情報は、変更があった場合だけ既存の認証保存経路へ戻します。会話履歴の保存領域には認証情報を含めません。

### 監査の依頼と質疑応答

コンテナ内の作業エージェントに、例えば「cross-review を使って、この変更と研究上の主張を監査して」と依頼します。監査エージェントから質問が届くと、作業エージェントが理由と証拠を回答し、同じ監査会話を続けます。

監査担当を省略すると、Claude Code の作業は Codex、Codex の作業は Claude Code、Antigravity の作業は Codex が監査します。MCP の `reviewers`、CLI の `--reviewers codex,antigravity` で依頼先を指定できます。複数を指定した場合は監査担当ごとに別の `review_id` と `review_thread_id` が返り、それぞれ独立に回答・再監査します。同じ監査担当で同時に進められる会話は 1 つです。一方の認証切れや中止は、もう一方を止めません。

質疑応答の途中では対象ファイルを変更せず、判定が返ってから修正や反論を行います。ラウンド数・質疑応答数に上限はありません。現在の変更について合意するか、ユーザーが中止するまで質問・回答・修正・再監査を続けられます。承認後にさらに変更した場合は、その変更も再監査してください。

CLI と MCP は同じ監査状態を扱います。CLI では、コンテナ内で次のように操作します。

```bash
agent-review run --request-id initial-review --kind research \
  --brief /runs/artifacts/review-brief.md --include /runs/artifacts/metrics.json
agent-review wait REVIEW_ID          # 質問が来るか終わるまで待ち、短い要約と次の操作を表示
agent-review events REVIEW_ID --after 0
agent-review reply REVIEW_ID --request-id answer-1 \
  --message '{"answers":[{"question_id":"q1","answer":"..."}]}' --wait
agent-review recheck REVIEW_ID --request-id recheck-1 \
  --response /runs/artifacts/review-response.json --wait
agent-review status REVIEW_ID
```

回答と応答は、ファイル（`--message-file`・`--response`）でも、その場の JSON（`--message`・`--response-json`）でも渡せます。`--reply-to`（質問の `message_id`）は省略でき、そのとき待っている質問への回答になります。指摘のなかったラウンドの再監査では、応答を省略できます。`events` は既定で新しい出来事を最大 20 秒待ちます（MCP と同じ）。

作業フォルダが git のリポジトリでない（またはコミットが 1 つもない）ときは、brief と `include` に書いたファイルだけを写して監査します（差分はありません）。このとき `include` は必須です。

`--brief` / MCP の `brief` は、本文ではなく既存の UTF-8 ファイルのパスです。本文を渡した場合、存在しないパス、空ファイル、文字コードやサイズの不適合は、レビュワー起動前に検証して理由を返します。

イベント取得で返された `cursor` を、次回の `--after` に指定します。新しい操作には新しい `request_id` を使い、同じ操作を再送する場合だけ同じ ID を使います。形式や中身の誤りで弾かれた操作は記録に残らないので、直して同じ ID のまま送り直せます。エラーには、どの項目（例: `message.answers[0]: missing field(s) answer`）やどの ID・パスが悪いかが入ります。回答（`review_reply`）で必須なのは `answers` の `question_id` と `answer` だけで、`evidence`・`include`・`questions` は省略できます。`evidence` には、スナップショット内のパス（`source/train.py`）のほか、元のパスやリポジトリ内のパス（`train.py`）、同じ回答の `include` に書いたパスも使えます。`include` にはファイルを指定します（フォルダは指定できません）。弾かれた回答の `include` は取り込まれずに残らないので、同じファイルをそのまま付け直せます。再監査（`review_recheck`）の各応答の `evidence` も省略できます。MCP で開始した監査に CLI で回答することもできます。MCP の接続が切れても、実行管理サービスが動いていれば CLI から同じ会話を続けられます。

回答ファイルの例です。`evidence` には、進行中のラウンドの `/runs/reviews/workspace/<監査担当>/manifest.json` に記録されたコピー内の相対パスを指定します。新しい証拠を追加する場合は、`include` に元のファイルを明示します。取得したパスとハッシュは、追加の取得対象一覧に記録します。

環境や読み取りの障害について監査エージェントが質問する場合は、`evidence` を空配列にし、質問本文と `limitations` に原因を記します。根拠欄に説明文や元の `/workspace/...` のパスを書くと、不正な参照として拒否されます。監査エージェントの質問・結果では、`manifest.json` や `diff.patch` など、実行管理側が取得した文脈ファイルも根拠として参照できます。

```json
{
  "answers": [
    {
      "question_id": "q1",
      "answer": "回答と根拠",
      "evidence": ["source/evaluation.py"]
    }
  ],
  "questions": [],
  "include": []
}
```

### 監査担当のモデル

利用できるモデルは CLI の更新で変わるため、作業エージェントは依頼の前に `review_models`（CLI では `agent-review models --reviewers codex`）で現在の一覧を取得します。各監査担当 CLI から、モデルの `id`・説明・対応する effort と、起動時に設定された値（`configured`）が返ります。初回は監査担当 CLI の導入を伴うため数分かかる場合があります。一覧は 10 分間キャッシュします。一覧の取得はモデルを呼び出しません。

| 監査担当 | 一覧の取得元 | effort |
| --- | --- | --- |
| Codex | `codex debug models`（一覧表示用のモデルだけ） | モデルごとの対応値から選ぶ |
| Claude Code | SDK の初期化応答 | モデルごとの対応値から選ぶ。`opus` などの別名と正式名のどちらも指定できる |
| Antigravity | `agy models` | モデル ID に effort が含まれるため指定しない |

モデルと effort は、次の優先順位で決まります。

1. ユーザーが会話で指定した値（作業エージェントは `model_source: "user"` を付ける）
2. 起動時の環境変数 `AGENT_REVIEW_<監査担当>_MODEL` / `_EFFORT`
3. 作業エージェントが一覧の説明から選んだ値
4. 各 CLI の既定値

環境変数を設定した項目を、作業エージェントの判断で上書きすることはできません。MCP では `review_start(..., reviewers=["codex"], models={"codex": "<id>"}, efforts={"codex": "<effort>"})`、CLI では `agent-review run ... --reviewers codex --model codex=<id> --effort codex=<effort>` のように監査担当ごとに指定します。再監査（`recheck`）は前ラウンドの選択を引き継ぎ、変える場合だけ `model` / `effort` を渡します。

一覧にないモデルや対応していない effort は、監査担当 CLI を起動する前に `error_kind: invalid_model` で失敗します。`recovery.available_models` から選び直し、`review_retry` / `agent-review retry REVIEW_ID --request-id ID --model MODEL` で同じラウンドを再試行できます。取得済みのスナップショットと未送信の回答は保持します。一覧を取得できない場合はモデルの存在判定を CLI に任せ、CLI が拒否した場合も同じく `invalid_model` になります。

選択値とその出典は `model_selection`、実際に使われたモデルは `model_used` に記録し、`report.md` にも出力します。

### ホストから対話を確認する

監査担当と作業エージェントのやり取りは、ホストの別ターミナルで読めます。読み取り専用の表示で、実行中の監査には影響しません。

```bash
agentrun reviews                       # latest run の監査一覧（番号付き）
agentrun reviews 1                     # 1 番のスレッドの対話全体
agentrun reviews --follow              # 進行中のスレッドだけを追跡
agentrun reviews --follow --reviewer antigravity
agentrun reviews RUN_ID 2              # run を指定する場合
```

```text
run-20261031-201955 の相互監査（1スレッド、進行中 0）
 No  reviewer     state              rounds  latest                   started         model
  1  antigravity  終了                    1  approve                  10-31 20:20:09  gemini-3.8-flash-low (agent)
```

`--follow` は、開始時に進行中のスレッドと、その後に始まった監査を追跡します。2 つの監査担当へ同時に依頼した場合は、各行に `codex#2` のような監査担当と番号を付け、時刻順に表示します。各スレッドの終了時には判定を表示します。Ctrl+C で終了します。番号の代わりに `thread-` / `review-` で始まる ID の先頭も指定できます。表示前に端末制御文字を取り除きます。

### 修正・反論後の再監査

監査担当ごとに会話を 1 つだけ使います。再監査も、新しく `review_start` した監査も、同じ監査担当の直前の会話を再開するため、監査担当は以前の確認内容を覚えています。会話を再開できない場合（削除された、長すぎる、古い形式など）は、自動で新しい会話に切り替えて続行し、`new_session` イベントを記録します。同じ作業の次の対象は、新しいスレッドを立てずに `review_recheck` に新しい `brief` / `include` を渡して依頼できます。

認証切れ・認証不足（`missing_authentication`）・利用制限・時間切れ・一時的な CLI の失敗・入力読み取りの準備失敗で止まったラウンドは、新しい監査を始めずに `review_retry` / `agent-review retry REVIEW_ID --request-id ID` で同じラウンドを再試行できます。ホストで `agentrun auth login` した後の再開もこの方法で行います。これらの失敗には、理由と再試行コマンドを示す `recovery` が付きます。

再監査は同じ `review_thread_id` の中で、新しい `review_id` を発行します。`recheck` / `review_recheck` の返り値から新しい `review_id` と `cursor` を受け取り、以後の状態確認・イベント取得・回答にはその ID を使ってください。以前の ID を参照すると、前ラウンドの確定済みの結果が返ります。

以前のすべての `finding_id` に対して、次のいずれかと理由・証拠を記録します。

| 値 | 意味 |
| --- | --- |
| `fixed` | 指摘を受けて修正した |
| `disputed` | 指摘に反論する |
| `deferred` | 対応を保留する |

```json
{
  "responses": [
    {
      "finding_id": "f1",
      "action": "disputed",
      "reason": "反論と根拠",
      "evidence": ["source/evaluation.py"]
    }
  ]
}
```

監査エージェントは、各指摘を `resolved`（解消）、`withdrawn`（撤回）、`unresolved`（未解消）、`insufficient_evidence`（証拠不足）で再判定します。作業エージェントが対応済みと宣言しただけでは、指摘を解消した扱いにしません。

### 対象ファイルと制限

Git で追跡しているファイル、`.gitignore` で除外されていない未追跡ファイル、作業開始時のコミットからの差分を取得します。`.gitignore` で除外したファイルや `/runs` 以下の成果物が必要な場合は `--include` で明示してください。`--base COMMIT` で比較元を、`--exclude 'path/pattern/*'` で対象外のファイルを指定できます。作業開始時にコミットがなかったリポジトリでは、`--base` を省略すると最初のコミットを比較元にします。

除外したファイルは取得対象一覧に記録します。画像や PDF などのバイナリも取得します。Claude Code はファイルの読み取り機能で画像と PDF を確認します。Codex は PNG・JPEG・GIF・WebP の画像を確認し、PDF は `poppler-utils` で 1 ページずつ本文の文字または PNG 画像に変換して確認します。Antigravity は、そのファイル読み取り機能が対応する形式だけを読めます（画像・PDF への対応は確認していません）。変換は取得済みのコピーに対してだけ行います。確認できないバイナリが主張の裏付けに必要な場合、監査担当は網羅性を不完全として扱います。秘密情報、キャッシュ、シンボリックリンクを経由する入力は受け付けません。Git で追跡しているシンボリックリンクはたどらずに除外し、`excluded` に記録して続行します。上限は 1 ファイル 64 MiB、入力全体で 512 MiB、1 万ファイルです。メタデータと差分の領域を確保するため、コピーするファイル本文は通常 448 MiB までです。

ブリーフと `include` で明示した資料を先に取得し、次に変更ファイル、残りの追跡ファイルを取得します。自動取得するファイルが単体・合計のサイズ上限を超えた場合は、パス・理由・サイズを `manifest.json` の `omitted` に記録して続行します。明示した資料のサイズ超過、シンボリックリンク、存在しないパス、コミットでない `--base` は、監査担当を起動する前に依頼の時点でエラーとして返します。上限を超える成果物は、その元になる LaTeX や CSV を指定してください。差分も最大 64 MiB と全体の残容量で制限し、バイナリの完全な Git パッチは生成しません。取得漏れがある状態での完全な承認は拒否します。監査担当には取得漏れの一覧と前回の指摘 ID を渡し、承認できない条件を伝えます。

監査担当の返答が書式や規則（前回の指摘への判定の漏れ、条件に合わない承認、存在しない根拠ファイルなど）に違反した場合は、作業エージェントに失敗を返す前に、理由を添えて同じ会話で 2 回まで修正を求めます。`agentrun reviews` では「出力の修正を依頼」として表示します。

### 中止・継続・一括実行

監査を中止する場合は `agent-review cancel REVIEW_ID --request-id cancel-1` を使います。

ラウンド数と質問往復数の上限、返信待ち期限、監査全体の期限、累計実行時間の上限はありません。`recheck` で第 3 ラウンド以降も続けられます。互換用の `extend` / `review_extend` は残しますが、上限の変更や追加承認は不要です。残り回数の項目 `remaining_rounds` / `remaining_exchanges` は `null`（無制限）を返します。

ジョブが途中で延長される場合に備え、起動時の `SLURM_JOB_END_TIME` を監査の固定期限には使いません。Slurm ジョブや親セッションの終了、明示的なキャンセルでは監査も停止します。

`agent-review run --one-shot --wait ...` は、質疑応答なしでまとめて監査する形式です。対話が使えない場合に自動で切り替わることはありません。

### 設定と保存先

起動前に投入元ホストで次の環境変数を設定すると、コンテナへ引き継ぎます。

| 変数 | 内容・既定値 |
| --- | --- |
| `AGENT_REVIEW_CODEX_MODEL` / `AGENT_REVIEW_CLAUDE_MODEL` / `AGENT_REVIEW_ANTIGRAVITY_MODEL` | 監査担当ごとのモデル。設定するとユーザーの指定として扱い、作業エージェントは上書きできない。未指定なら作業エージェントの選択、それもなければ各 CLI の既定値 |
| `AGENT_REVIEW_CODEX_EFFORT` / `AGENT_REVIEW_CLAUDE_EFFORT` / `AGENT_REVIEW_ANTIGRAVITY_EFFORT` | 監査時の推論強度。導入された CLI が対応する値を指定。Antigravity はモデル ID に effort が含まれるため通常は不要 |
| `AGENT_REVIEW_ACTIVE_TIMEOUT` | CLI を 1 回呼び出す際の任意の時間制限（秒）。既定は `0`（無制限）。累計時間には適用しない |

`AGENT_REVIEW_MAX_EXCHANGES` / `AGENT_REVIEW_REPLY_TIMEOUT` / `AGENT_REVIEW_THREAD_TIMEOUT` は廃止しました。以前の `launch.json` に残っていても、resume 時に無視します。有効なモデル・effort・単発 CLI の時間制限は保存済み設定から復元するため、コンテナの `--cleanenv` で失われません。

状態や判定は、次のように区別します。

| 値 | 読み方 |
| --- | --- |
| `success` | 判定を受け取れたという意味で、承認されたとは限らない |
| `approve` | 承認の判定。ただし、適用可否が `stale` や `incomplete` なら完了の根拠にはできない |
| `waiting_reply` | 質問への回答待ち |

初期版の監査は静的な確認です。学習やテストを独立に実行した保証は含みません。

各ラウンドの記録はスレッドごとにまとめ、`/runs/reviews/THREAD_ID/REVIEW_ID/` に保存します（以前の版で作った `/runs/reviews/REVIEW_ID/` もそのまま読めます）。`conversation.md`、`events.jsonl`、`review_findings.json`、`report.md`、`response.json` と、発言ごとのログが含まれます。監査担当が読む入力は `/runs/reviews/workspace/<監査担当>/` に置き、次のラウンドが始まると前ラウンドの入力をそのラウンドの `input/` へ移します。

CLI が保存する元の履歴は、既存のセッション保存領域の `reviewers/PROVIDER/` に分け、作業セッションの再開対象には含めません。終了後は、ホスト側の履歴保存処理で作業エージェントと監査担当の会話（Antigravity を含む）と監査対話を `~/.agentrun/history/` の Markdown・SQLite に集約します。監査対話は `/runs/reviews/THREAD_ID/REVIEW_ID/conversation.md` と `events.jsonl` にも記録されます。

MCP に必要なパッケージは、`mcp==1.26.0` を指定した uv 環境に取得し、`/cache/uv` を使います。初回は配布先への接続が必要です。イメージの再ビルドは不要です。詳細は[相互監査の設計書](CROSS_AGENT_REVIEW_DESIGN.md)を参照してください。

Codex のレビュワーには、スナップショット内だけを対象にした `capsule-input` MCP を渡します。利用できる操作はファイル一覧、UTF-8 テキストの行指定読み取り、文字列検索です。元の作業領域へのアクセス、範囲外のパス、シンボリックリンク、書き込みは受け付けません。`sandbox_mode="read-only"` は維持するため、内側の `bwrap` が起動できない環境でも、この読み取り経路を使って監査できます。

モデルを呼ぶ前に読み取りMCPを検査し、失敗時は `input_reader_unavailable` として停止します。モデルによる判定は開始しません。シェルの sandbox の検査結果は `input_access`、詳細は `/runs/reviews/runtime/codex/probe-inputs/` と `probe-sandbox/` に保存します。`bwrap` の起動失敗を検出した場合はシェルを使わずMCPで読み取り、無制限実行へ切り替えることはありません。sandbox が書き込みを許してしまうなど、制限を検証できない異常は停止します。

Antigravity の監査担当は、スナップショットのディレクトリ内の読み取りだけを許可した設定で起動します。コマンド実行、書き込み、URL の読み取り、MCP は設定で拒否し、さらに PreToolUse hook（`runtime/agentrun/review_hook.py`）が読み取り系ツールと回答提出用の `finish` 以外を拒否します。読み取り系ツールでも、スナップショット外のパスは拒否します。hook が判定できない入力も拒否します。`agy` 自体は監査用の HOME に最新版を導入するため、イメージの再ビルドは不要です。

新しいシステムイメージには Ubuntu の `bubblewrap` パッケージを追加し、起動時は `/dev/full` を明示的に渡します。これらはシェルの sandbox の互換性を改善する変更です。専用MCPによる読み取り経路は既存イメージでも利用でき、システム版 `bubblewrap` の追加にはイメージの再ビルドが必要です。

### 相互監査の検証

外部モデルを呼ばないローカルテストは、このリポジトリのルートから実行します。MCP の標準入出力による通信も検証します。

```bash
uv run --no-project --with mcp==1.26.0 python -m unittest discover -s tests -p 'test_cross_review*.py' -v
uv run --no-project python -m unittest discover -s tests -p test_review_launch.py -v
```

実環境では、監査担当の認証を準備し、`agentrun assist --agent claude`・`--agent codex`・`--agent antigravity` をそれぞれ起動します。小さな Git リポジトリの変更について `cross-review` を依頼し、どの組み合わせでも質問への回答、修正・反論後の再監査まで進めてください。会話 ID、権限制限、作業エージェントの成果物、終了後の集約履歴を確認します。この試験では、実際のモデルの利用枠を消費します。

<a id="rust--日本語-lualatex"></a>

## Rust と日本語 LaTeX

`runtime/apptainer/base-system.def` に以下を含めています。追加前にビルドした `.sif` は計算ノードで再ビルドしてください。

| 用途 | 導入内容 |
| --- | --- |
| Rust | ビルド時点の最新安定版を rustup の最小構成で導入（`rustc` / `cargo` / 標準ライブラリ）。加えて `build-essential`、`pkg-config` |
| LaTeX 組版 | `texlive-luatex`、`texlive-latex-extra`、`texlive-fonts-recommended`、`texlive-science`（`siunitx` など） |
| 日本語組版 | `texlive-lang-japanese`（LuaTeX-ja、`ltjsarticle` を含む） |
| 自動ビルド | `latexmk` |
| 文献処理 | `biber`、`texlive-bibtex-extra`（`biblatex` を含む） |
| PDF 検証・画像化 | `poppler-utils`（`pdfinfo`、`pdffonts`、`pdftotext`、`pdftoppm` など） |
| 日本語フォント | `fonts-ipaexfont`（IPAex 明朝・ゴシック）、`fontconfig` |

Rust のコンパイラや標準ライブラリは `/opt/rustup`、rustup と cargo の実行ファイルは `/opt/cargo/bin` に配置します。コンテナ起動時に `PATH` と `RUSTUP_HOME` が設定されます。

cargo のキャッシュと `cargo install` で導入したファイルは、実行ごとの `$HOME/.cargo` に保存します。`$HOME/.cargo/bin` も `PATH` に含まれます。イメージ内の Rust を更新する場合は `build-images.sh --run --force` で再ビルドしてください。導入されるバージョンは、ビルド時点の最新安定版です。

コンテナ内での確認・利用例:

```bash
rustc --version
cargo --version
cargo build --release

# LuaLaTeX を指定する。biblatex で backend=biber を使う文書では Biber も自動実行される。
latexmk -lualatex -interaction=nonstopmode -halt-on-error main.tex
pdfinfo main.pdf
pdffonts main.pdf
pdftotext main.pdf main.txt
pdftoppm -f 1 -singlefile -png -r 150 main.pdf main-page1
```

日本語文書では、例えば次のように IPAex フォントを指定できます。

```latex
\documentclass{ltjsarticle}
\usepackage[ipaex]{luatexja-preset}
\begin{document}
日本語の本文。\textsf{ゴシック体の本文。}
\end{document}
```

イメージ内では `en_US.UTF-8` を生成し、実行時のロケールにも設定します。投入元ホストのロケール設定に左右されず、日本語を含む UTF-8 の文書を処理できます。この設定を含まない既存イメージは再ビルドしてください。

定義ファイルの `%test` は、イメージのビルド時に次を自動検証します。

- UTF-8 ロケールを実際に読み込めることを確認する。
- 空の書き込み可能なホームディレクトリを使い、Rust 2024 エディションのプログラムをオフラインでコンパイル・実行する。
- `cargo install` の保存先を確認する。
- 日本語の明朝体・ゴシック体と文献を含む文書を、latexmk、LuaLaTeX、Biber でビルドする。
- Poppler で PDF 情報、IPAex フォントの使用と埋め込み、日本語と文献のテキスト抽出、PNG への変換を確認する。

既存イメージに対して再検証する場合も、計算ノードで実行してください。

```bash
srun --partition <partition> apptainer test --cleanenv --containall runtime/apptainer/base-system.sif
```

## 外部サービスの認証情報

<a id="secretsトークン系の環境変数のセットアップ任意"></a>

### 秘密情報を環境変数で渡す（任意）

Hugging Face のトークンなど、コンテナ内で環境変数として使いたい値は `secrets/.env` に書きます。GitHub のトークンはここには書かず、[GitHub 操作の仲介サービス](#github-cli-broker任意) を使ってください。

```bash
./install.sh --apply        # secrets/.env と secrets/gh.env が無ければテンプレートから作成（chmod 600）
$EDITOR secrets/.env        # 使う行のコメントを外して値を入れる
agentrun doctor --agent claude
```

`secrets/.env` は Git の管理対象から除外しています。テンプレート（`secrets/.env.example`）は全行コメントアウトされた状態で、以下の入力欄があります。`agentrun` の初回実行時にも、無ければ自動で作成されます。

```text
# HF_TOKEN=     huggingface_hub / hf CLI が自動で使用（hf auth login 不要）
```

書式は `KEY=VALUE` を 1 行に 1 つです。上記以外の変数も同じ書式で追加できます。

渡し方と見え方:

- 値は `apptainer exec --env-file <path>` で渡されます。ファイルはジョブ実行時に計算ノード上で Apptainer が読みます。
- この指定によって認証ファイル自体をコンテナへマウントすることはありません。
- `apptainer_exec.sh`、`submit.sbatch`、`capsule.yaml`、`dry-run` の出力には、ファイルのパスと変数名だけが出て、値は書かれません。
- **環境変数になった値はエージェントから読めます**（`env`、`/proc/self/environ` など）。隠せるのはファイルと実行の記録だけです。トークンは権限を絞り、有効期限を付けてください。
  - Hugging Face では、権限を細かく指定できる読み取り専用トークンを使います。利用申請が必要な公開モデルを取得する場合も、必要なリポジトリの読み取り権限に絞ってください。申請不要の公開モデルやデータセットの取得には、トークンは不要です。
- `secrets/.env` に `GH_TOKEN` を書くと、トークンがエージェントに直接渡るため警告が出ます。`secrets/gh.env` に移してください。

別のファイルを使う場合や、秘密情報の環境変数を渡さない場合:

```bash
agentrun assist --agent claude --secrets-file /path/to/other.env
agentrun assist --agent claude --no-secrets
export AGENTRUN_SECRETS_FILE=/path/to/other.env   # 常に別ファイルを使う
```

注意:

- ファイルがグループ / その他のユーザーから読める場合は警告が出ます（`chmod 600` してください）。
- `--repo` や `--bind` のマウント元に秘密情報のファイルが含まれると、`/workspace` などからエージェントに見えてしまうため警告が出ます。この設定リポジトリ自体を `--repo` に指定して起動する場合（`--repo` を省略してこのディレクトリで実行した場合も含む）が該当します。

<a id="github-cli-broker任意"></a>

### GitHub 操作の仲介サービス（任意）

エージェントに GitHub の認証情報を渡さず、許可した `gh` コマンドと `git push`（強制pushとブランチ削除を含む）・`git fetch`・`git pull` を使えるようにする仕組みです。

```bash
./install.sh --apply        # secrets/gh.env が無ければテンプレートから作成（chmod 600）
$EDITOR secrets/gh.env      # GH_TOKEN= のコメントを外して値を入れる
agentrun doctor --agent claude   # gh-broker:token が [OK] になることを確認
```

`secrets/gh.env` に `GH_TOKEN` が設定されていると、すべての実行で仲介サービスが起動します。実行ごとに止める場合は `--no-gh-broker` を付けます。

仕組み:

- `apptainer_exec.sh` はエージェントのコンテナより先に、**別の Apptainer コンテナ** で仲介サービス（`runtime/gh-broker/gh_broker.py`）を起動します。`GH_TOKEN` は `--env-file secrets/gh.env` でこのコンテナにだけ渡ります。
- エージェントのコンテナでは `/usr/local/bin/gh` が `runtime/gh-broker/gh-client` に置き換わります。クライアントはコマンドを Unix ソケット（計算ノードの `/tmp/agentrun-gh.*`、コンテナ内では `/opt/gh-broker/gh.sock`）で仲介サービスに送り、結果を受け取るだけです。
- `git push`・`git fetch`・`git pull`・`git clone` は専用のGit通信経路を使います。一時ホームのGit設定（`url.agentrun://github.com/.insteadOf`）により、GitHubとの通信を `git-remote-agentrun` へ送り、`/opt/gh-broker/git.sock` を通じて仲介サービスが認証します。HTTPS形式、`git@github.com:OWNER/REPO.git`、`ssh://git@github.com/OWNER/REPO.git` のoriginに対応し、リポジトリの `remote.origin.url` 自体は変更しません（`git remote get-url` は書き換え後の `agentrun://` 形式を表示します）。`gh auth setup-git` やトークンの取得は不要です。
- `--containall` により 2 つのコンテナは PID 名前空間が分かれているため、エージェントから仲介サービスのプロセスや環境変数は見えません。`secrets/gh.env` もどちらのコンテナにもマウントされません。
- 仲介サービスは `runtime/gh-broker/allowlist.txt` に書かれたコマンドだけを、書かれた位置引数と長形式のオプションだけで実行します。それ以外（未記載のサブコマンド・オプション、短形式のオプション、URL、余分な位置引数）はすべて拒否します。既定の許可リストは research-harness（RDH）が発行する gh 呼び出しの全体に `pr close` を加えたものです。

  ```text
  --version
  auth status
  repo view [repo]: --json
  issue create: --title --body-file --label --repo
  issue view <number>: --json --repo
  issue list: --state --limit --json --repo
  issue comment <number>: --body-file --repo
  issue close <number>: --comment --repo
  pr create: --title --body-file --head --base --draft --repo
  pr view <number|branch>: --json --repo
  pr list: --head --state --limit --json --repo
  pr edit <number|branch>: --body-file --repo
  pr close <number|branch>: --comment --delete-branch --repo
  ```

  書式は `<subcommand> [位置引数] : --flag ...` です。位置引数は `<number>`（Issue/PR 番号）、`<number|branch>`、`[repo]`（`OWNER/NAME`）のいずれかで、`<>` は必須、`[]` は省略可です。URL は受け付けないため、位置引数から別のリポジトリに届くことはありません。オプションの値も検証します（`--body-file` は `-` のみ、`--repo` と `repo view` の引数は `OWNER/NAME`、`--head`/`--base` はブランチ名、`--state`/`--limit`/`--json` は形式）。値を取らないオプションは `gh_broker.py` の `BOOLEAN_FLAGS`（既定は `--draft` と `--delete-branch`）に登録されたものだけです。
- `api`（任意の GitHub API をトークン付きで呼べるため）、`auth token`・`--show-token`、`issue edit`、`pr comment`、`pr merge`、`--attach` などローカルファイルを読むオプションは許可しません。Issue のコメントの読み出しは `gh issue view <番号> --json comments` を使います（100 件を超えるコメントも全件返ることを確認済み）。
- **書き込み先リポジトリの固定**: `secrets/gh.env` の `GH_BROKER_REPOS=owner/name[,owner/name]` を設定すると、`--repo`、`repo view` の引数、クライアントが推定したリポジトリはこのリストに含まれる必要があります。1 つだけ書いた場合はそれが既定の対象になり、推定したリポジトリが違っていても（フォーク先の `origin` など）固定したリポジトリに向けます。未設定の場合はトークンが届く全リポジトリが対象になるため、`doctor` が WARN を出します。
- 対象リポジトリは `--repo`、`GH_REPO`、またはコンテナ内 Git リポジトリの `origin` リモートからクライアントが推定し、仲介サービスに渡します。仲介サービスは空の作業ディレクトリで `gh` を実行し、エージェントが書き換えられる Git の設定を読みません。
- `--body-file FILE` はクライアント（コンテナ内）がファイルを読み、`--body-file -` に置き換えて標準入力で送ります。仲介サービス側でパスを開くことは一切ありません。そのため仲介サービス側で読めるパスを制限する必要はありません（エージェントはコンテナ内で読めるファイルなら `--body-file` を使わなくても本文に書けるため、クライアント側でのパス制限は防御になりません）。
- `pr create` で `--head` を省略すると、クライアントがコンテナ内の現在のブランチを `--head` として付けます（仲介サービスは Git リポジトリの外で `gh` を実行するため）。
- `gh` コマンドの返す出力と仲介ログからは、トークン文字列を `***` に置き換えます。実行・拒否したコマンドとGit通信のHTTP状態は `live/gh_broker.log` に記録します。Gitの通信データはそのまま中継し、仲介サービスが付けた認証ヘッダーはエージェントへ返しません。`issue close`・`pr close` の `--comment` の本文と `--title` はログに文字数だけを残します。
- 実行が終わると仲介サービスは停止し、ソケットディレクトリは削除されます。

制限と注意:

- 対話的な操作（プロンプト、`--web`、`--editor`）は使えません。Issue / PR 番号は明示してください（現在のブランチからの推定は仲介サービス側ではできません）。`pr create --fill` のようにローカルの Git リポジトリを参照する使い方もできません。
- `git push` はすべての形（強制push、`--delete`、タグ、`--mirror` など）を許可し、`git fetch`・`git pull` も許可します。既存の `GH_TOKEN` には対象リポジトリへの **Contents: Read and write** が必要です。`GH_BROKER_REPOS` が設定されている場合、push先もその範囲に限定します。範囲外のリポジトリからのfetch・cloneはトークンを付けずに中継するため、公開リポジトリだけが取得できます（ログには `(anonymous)` と残ります）。`gh` の既定対象とは異なり、許可していないpush先を別のリポジトリへ自動で置き換えることはありません。`--no-gh-broker` の実行では、この認証経路も無効になります。
- Gitのデータはストリームで転送し、仲介サービスはGitHubのpush・fetch用エンドポイント（`git-receive-pack`・`git-upload-pack`）だけへ接続します。GitHubトークンをコンテナのGitへ返すことはありません。転送上限は[GitHubの上限](https://docs.github.com/en/get-started/using-git/troubleshooting-the-2-gb-push-limit)に合わせて1回2 GiBです。明示的な `remote.NAME.pushurl` がある場合はGit側でその設定が優先されるため、pushurlを解除するか `agentrun://github.com/OWNER/REPO.git` を指定してください。
- エージェントは許可リストの範囲内でなら `gh` を自由に使えます（Issue の大量作成など）。許可リストとトークンの権限（例: Issue・プルリクエストの読み書きとメタデータの読み取りだけを許可し、対象リポジトリも限定する）の両方で絞ってください。
- コンテナ内の `/usr/bin/gh` を直接呼ぶことはできますが、認証情報が無いため認証の必要な操作は失敗します。
- `gh` はイメージ（`base-system.def`）に入っています。`gh` 追加前にビルドした `.sif` の場合は再ビルドしてください。`git pull` で `base-system.def` が更新されていれば `build-images.sh --run` でシステムイメージが作り直されます。確実に作り直す場合は `--run --force` を使います。
- 隔離は Apptainer の名前空間と「トークンファイルをマウントしない」ことに依存しています。同じ UID で動くため、カーネルの脆弱性などによるコンテナからの脱出までは防げません。
- Claude・Codex・Antigravityの設定と共通フックでは、強制pushを含むpush・fetch・pull・mergeを禁止しません。GitHubが受け付けるかは、トークンの権限とリモート側のブランチ保護で決まります。保護したいブランチ（`main` など）はGitHubのブランチ保護で強制pushと削除を禁止してください。既存runをresumeする際は、保存済みClaude設定にある旧 `Bash(git push *)` 拒否だけを取り除き、ほかの設定は保持します。

## 設定の管理

<a id="agent-差分"></a>

### エージェントごとの設定

#### Claude Code

コンテナパス:

```text
/home/sandbox/.claude/settings.json
/home/sandbox/.claude/CLAUDE.md
/home/sandbox/.claude/hooks/
/home/sandbox/.claude/skills/
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `../../common/AGENTS.md` |
| `agents/claude/skills` | → `../../common/skills` |
| `agents/claude/settings.json` | 基本設定 |
| `agents/claude/settings.assist.json` | assist 用の追加設定 |
| `agents/claude/settings.experiment.json` | experiment 用の追加設定 |
| `agents/claude/hooks.manifest.json` | フックの定義ファイル |

起動コマンド:

```text
対話式 assist        cd /workspace && claude --dangerously-skip-permissions
バッチ実行           cd /workspace && claude --print --dangerously-skip-permissions
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/claude/.claude/.credentials.json
$HOME/.agentrun/auth/claude/.claude.json
```

マウント:

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `/home/sandbox/.claude/CLAUDE.md:ro` |
| `container_config/settings.json` | → `<run_dir>/home/.claude/settings.json` へコピー（書き込み可能） |
| `common/hooks` | → `/home/sandbox/.claude/hooks:ro` |
| `agents/claude/skills` | → `/home/sandbox/.claude/skills:ro` |

Claude Code の設定は実行専用ホーム内の通常ファイルなので、`/effort` などによる設定の保存が可能です。終了時に `saved_settings/settings.json` へ退避し、`resume` で引き継ぎます。`--fresh-config` を指定した再開では、リポジトリの設定から作り直します。

#### Codex

コンテナパス:

```text
/home/sandbox/.codex/config.toml
/home/sandbox/.codex/AGENTS.md
/home/sandbox/.codex/rules/
/home/sandbox/.codex/skills/
/etc/codex/requirements.toml
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/codex/AGENTS.md` | → `../../common/AGENTS.md` |
| `agents/codex/skills` | → `../../common/skills` |
| `agents/codex/config.toml` | 基本設定（現在は [tui] のみ）。assist か experiment だけ設定を変えたいときは、`config.assist.toml` か `config.experiment.toml` を置くと、そのモードではそちらを使います |
| `agents/codex/hooks.manifest.json` | フックの定義ファイル |
| `agents/codex/requirements.toml` | 定義ファイルから生成した管理対象フックの設定 |
| `agents/codex/rules/` | コマンド実行ルール。通常の `git push` を禁止するルールはありません。共通フックによる制限は別途適用します |

起動コマンド:

```text
対話式 assist        cd /workspace && codex --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --cd /workspace
バッチ実行           cd /workspace && codex exec --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --skip-git-repo-check --cd /workspace
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/codex/.codex/auth.json
```

マウントと一時配置するファイル:

| パス | 内容 |
| --- | --- |
| `agents/codex/requirements.toml` | → `/etc/codex/requirements.toml:ro` |
| `agents/codex/AGENTS.md` | → `/home/sandbox/.codex/AGENTS.md:ro` |
| `agents/codex/rules` | → `/home/sandbox/.codex/rules:ro` |
| `container_config/config.toml` | → `<run_dir>/home/.codex/config.toml` |
| `common/skills/*` | → `<run_dir>/home/.codex/skills/*`（シンボリックリンク） |

Codex の設定は、実行ごとのホームディレクトリへコピーするため書き込み可能です。終了時に `saved_settings/config.toml` へ退避し、`resume` で引き継ぎます。信頼設定の保存エラーが出る場合は `/home/sandbox/.codex/config.toml` がファイル単位のバインドマウントになっていないか確認してください。

#### Antigravity

CLI のコマンド名は `agy` です。

コンテナパス:

```text
/home/sandbox/.gemini/GEMINI.md                        全体ルール（共通の指示）
/home/sandbox/.gemini/config/skills/                   スキル
/home/sandbox/.gemini/config/hooks.json                フック
/home/sandbox/.gemini/config/mcp_config.json           MCP サーバー（cross-review）
/home/sandbox/.gemini/antigravity-cli/settings.json    CLI の設定
/home/sandbox/.gemini/antigravity-cli/statusline.sh    ステータスライン
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/antigravity/GEMINI.md` | → `../../common/AGENTS.md` |
| `agents/antigravity/skills` | → `../../common/skills` |
| `agents/antigravity/settings.json` | 基本設定 |
| `agents/antigravity/settings.assist.json` | assist 用の追加設定 |
| `agents/antigravity/settings.experiment.json` | experiment 用の追加設定 |
| `agents/antigravity/hooks.manifest.json` | フックの定義ファイル |
| `agents/antigravity/hooks.json` | 定義ファイルから生成したフックの設定（`agentrun sync-antigravity`） |
| `agents/antigravity/statusline.sh` | ステータスライン（モデル、作業ディレクトリ、コンテキスト使用率、費用、利用枠） |

起動コマンド:

```text
対話式 assist        cd /workspace && agy --dangerously-skip-permissions -i "<開始の指示>"
バッチ実行           cd /workspace && agy --dangerously-skip-permissions --print-timeout 0 --print "<指示>"
再開                 cd /workspace && agy --conversation <会話 ID> --dangerously-skip-permissions
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/antigravity-oauth-token
$HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/installation_id
```

マウントと一時配置するファイル:

| パス | 内容 |
| --- | --- |
| `agents/antigravity/GEMINI.md` | → `/home/sandbox/.gemini/GEMINI.md:ro` |
| `agents/antigravity/skills` | → `/home/sandbox/.gemini/config/skills:ro` |
| `agents/antigravity/hooks.json` | → `/home/sandbox/.gemini/config/hooks.json:ro` |
| `agents/antigravity/statusline.sh` | → `/home/sandbox/.gemini/antigravity-cli/statusline.sh:ro` |
| `container_config/settings.json` | → `<run_dir>/home/.gemini/antigravity-cli/settings.json` へコピー（書き込み可能） |
| `container_config/mcp_config.json` | → `<run_dir>/home/.gemini/config/mcp_config.json` へコピー（書き込み可能） |

設定は次のとおりです。
- `toolPermission` は `always-proceed`、端末の sandbox（`enableTerminalSandbox`）は使いません。Codex の `--dangerously-bypass-approvals-and-sandbox`、Claude Code の `--dangerously-skip-permissions` と同じ扱いです。
- ワークスペース外（`/runs`、`/scratch` など）にも書き込めるよう `allowNonWorkspaceAccess` を有効にし、`/workspace` を信頼済みにしています。
- 実装計画などの成果物で確認待ちにならないよう、`artifactReviewPolicy` は `always-proceed` です。
- 禁止の規則（`permissions.deny`）は、Claude Code の設定と同じ対象を agy の書式（`command(...)`、`read_file(...)`）で並べています。

フックは、共通フック（`common/hooks/*.py`）を `worker_hook.py --antigravity <イベント>` 経由で呼びます。agy のフックは `toolCall.name` / `toolCall.args`（例: `run_command` の `CommandLine`、`read_file` の `Path`）を渡し、標準出力の JSON（`{"decision": "deny", "reason": ...}`）で止めるため、`worker_hook.py` が Claude Code / Codex の形に変換して共通フックを動かし、答えを agy の形に戻します。止めた理由は、そのまま agy に表示されます。

設定は実行専用ホーム内の通常ファイルなので、`/model` などによる設定の保存が可能です。終了時に `saved_settings/settings.json` へ退避し、`resume` で引き継ぎます。`--fresh-config` を指定した再開では、リポジトリの設定から作り直します。

会話は `~/.gemini/antigravity-cli/` の `conversations/`（会話ごとのデータベース）と `brain/`（会話ごとの記録 `transcript.jsonl`）に保存し、セッション保存領域に残します。最初の起動で表示されるテーマ選択などの初期設定は、セッション保存領域の `cache/onboarding.json` に完了済みとして記録してから起動するため、表示されません。サブエージェントの会話は再開の対象にしません。

<a id="common-instructions"></a>

### 共通の指示の変更

共通の指示を変更する場合は、次のファイルを編集します。

```text
common/AGENTS.md
```

各エージェントの指示ファイルは共通ファイルへのシンボリックリンクです。

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `../../common/AGENTS.md` |
| `agents/codex/AGENTS.md` | → `../../common/AGENTS.md` |

編集後:

```bash
agentrun validate
```

<a id="skills-maintenance"></a>

### スキルの管理

共通スキルは以下に置きます。

```text
common/skills/
```

既存スキルの中身だけを編集する場合、通常同期は不要です。

```bash
agentrun validate
```

スキルディレクトリを追加・削除した場合は、シンボリックリンク更新のため同期します。

```bash
agentrun sync-claude
agentrun sync-codex
agentrun sync-antigravity
agentrun validate
```

<a id="公開-skills-の取り込み"></a>

#### 外部スキルの取り込み

`skills/<name>/SKILL.md` というレイアウトを持つ外部リポジトリ（ローカルパス、または GitHub URL）から、`common/skills/` へ一括で取り込めます。

```bash
# ローカルの取り込み元ディレクトリから: SOURCE_DIR/skills/ 配下の全サブディレクトリを取り込み（SKILL.md がないものはスキップ）
agentrun skill-install ../some-skills-repo

# GitHub URL を直接渡す場合: 一時ディレクトリに履歴を浅く複製 -> skills/* だけ common/skills/ へコピー -> 複製したリポジトリを削除
agentrun skill-install https://github.com/softaworks/agent-toolkit.git

# 特定のスキルだけ選んで取り込み（ローカル/URL どちらでも可）
agentrun skill-install https://github.com/softaworks/agent-toolkit.git react-dev mui

# 既に common/skills/<name> が存在する場合は上書きしない（--force で上書き）
agentrun skill-install ../some-skills-repo react-dev --force
```

URL 判定は `http(s)://`・`git@`・`ssh://`・`git://`・`*.git` のいずれかにマッチした場合で、この場合のみ `git clone --depth 1` を一時ディレクトリに対して行い、コピー完了後に即座に削除します（`common/skills/` にはクローン全体ではなく `skills/*` の中身だけが残ります）。取り込みに成功したスキルが1件以上あれば、内部で `sync-claude` / `sync-codex` を自動実行します。取り込み後は `agentrun validate` で確認してください。

<a id="デフォルト-skill-の解説"></a>

#### 標準搭載スキルの一覧

`common/skills/` に含まれるスキルとその役割を以下に示します。各スキルは `SKILL.md` として格納されており、冒頭の定義 (`name:` / `description:`) によってエージェントがいつ参照すべきかを判断します。

| スキル | 説明 |
| ----- | ---- |
| `uv` | Python プロジェクト・パッケージ・スクリプトの管理に使う `uv` コマンドのガイドです。`uv add`/`uv run`/`uvx` の使い分けや、仮想環境の作成・管理方法を説明します。 |
| `agentrun-contract` | agentrun コンテナ内でエージェントが書くべき出力ファイル・フォーマット・書き込みタイミングの一覧です。`live/status.json`・`artifacts/report.md` などの必須ファイルとモード別の追加要件、`verify-run` が何をチェックするかを記述します。 |
| `ruff` | Python ファイルを編集した後の静的検査・整形手順です。`record_file_changes.py` フックは変更の記録だけでフォーマッタを自動実行しないため、`uvx ruff check --fix` と `uvx ruff format` を手動実行する必要があることを説明します。 |
| `experiment-report` | `experiment`・`campaign` の各モードで書くべきモード固有ファイルのスキーマです。`artifacts/proposed_next.yaml`・`artifacts/proposed_train.sbatch` のフォーマットを記述します。 |
| `pytest` | `uv run pytest` によるテスト実行と、結果を `/runs/live/stdout.log`、`artifacts/metrics.json` に記録する方法を説明します。プロジェクトのテストには uv を使い、システム Python はコンテナの起動やフックなどの基盤処理に使います。 |
| `research-latex` | 学術論文・技術報告書・モノグラフのテンプレートを使い、日英の研究文書を PDF にします。LuaLaTeX、Biber、構造検証、目視確認用のページ画像生成に対応します。付属の例は架空のデータです。 |
| `personal-slides` | 自分のテンプレートと過去に手作りしたスライドを「スライド置き場」に取り込み、作り方（構成・タイトルの書き方・情報量・配色・図の置き方）を学んだうえで、似た過去スライドを複製・差し替えして新しい資料を作ります。 |
| `yomiyasu` | 意味を保ちながら日本語を推敲します。文章の点検と修正前後の比較に使うツールを含みます。数値や研究上の主張の正しさは、別途検証します。名前を出して頼んだときだけ使います。 |
| `natural-japanese` | 議事録・レポート・ガイド・PR の説明文などの仕事の日本語文書を、自然で読みやすく書く・直すためのスキルです。AI らしさの診断（書き換えなし）や文体の学習にも対応します。 |
| `cross-review` | もう一方のエージェントや Antigravity に監査を依頼し、監査担当のモデル選択、質問への回答、修正・反論の記録、再監査を進めます。 |

標準搭載のスキルは、この 9 種類です。

#### research-latex による研究文書の作成

`research-latex` は、読み取り専用でマウントされた共通スキルを通じて Claude Code・Codex・Antigravity のどれでも使えます。スキルの更新だけならイメージの再ビルドは不要で、次に起動した実行から反映されます。ただし、テンプレートが使う `siunitx` には `texlive-science` が必要です。導入前のイメージを使っている場合は、先に再ビルドしてください。

システム Python は、フック、エージェント起動時の情報取得、GitHub 操作の仲介などの基盤処理用に残しています。`research-latex` のツールは `uv run --no-project python` で動かし、追加の Python パッケージは使いません。TeX Live と Poppler は OS パッケージとして導入しています。

コンテナ内で次のように実行します。スキルのディレクトリは読み取り専用なので、生成する文書は `/runs/artifacts` など別の場所に置いてください。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/research-latex
REPORT_DIR=/runs/artifacts/research-report
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" doctor
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" init --template technical --output "$REPORT_DIR"
# 提出前に、架空のサンプルを実際の研究内容に置き換える
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" build --project "$REPORT_DIR"
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" render --project "$REPORT_DIR" --all --dpi 150
```

提出前に、生成したすべてのページ画像を目視で確認してください。構造検証だけでは、文字の重なりや改ページなどの見た目は確認できません。

地の文に書いた数値は、次の 2 つのコマンドで確かめます。

- `verify`：`$REPORT_DIR/scripts/verify_claims.py` に登録した検査を動かします。検査は一次データから値を計算し直し、本文に書くべき文字列を返します。本文にその文字列がなければ失敗します。あわせて、数値を含むのに `\cite`・`\ref`・`\label` のない文と、引用先の位置（`\cite[表3]{key}`）のない引用を一覧にします。`build` の最後にも自動で実行されます（`--no-verify` で外せます）。時間のかかる検査は `slow=True` を付けて登録し、`verify --all` のときだけ動かします。
- `crosscheck`：要旨の数値のうち、本文のどこにもないものを一覧にします。本文だけ直して要旨を直し忘れた箇所が見つかります。要旨は `abstract` 環境、なければ `% research-latex: summary-begin` と `% research-latex: summary-end` の行で囲んだ範囲です（academic と monograph のテンプレートには入っています）。結論や限界の節は `--region ファイル[:開始行-終了行]` で追加できます。

長い文書では、修正のたびに `render --changed` を使うと、前回の画像化から変わったページとその前後 1 ページだけを画像にします。全ページの確認は、最初と提出前に `--all` で行ってください。同じ文書の `build` を 2 つ同時に動かすと中間ファイルが壊れるので、2 つ目は止まります。

#### personal-slides による自分流のスライド作成

`personal-slides` は、利用者のテンプレートと過去のスライド資料をまとめた「スライド置き場」（ライブラリ）を使います。ライブラリはスキルの外の、残しておけるディレクトリに置きます。コンテナ内で使う場合は、そのディレクトリを bind mount し、環境変数 `PERSONAL_SLIDES_LIBRARY` にパスを設定しておくと、エージェントが毎回尋ねずに使えます。

1. 初回は「テンプレートは〜、過去資料は〜にある。personal-slides に取り込んで」と依頼します。エージェントが `ingest` で取り込みます。取り込みでは python-pptx に頼らず `.pptx` の XML を直接すべて読みます。レイアウト・マスター・テーマから受け継いだ実際の文字サイズ・フォント・色、数式、表の結合とセルの書式、グラフの種類と値、SmartArt、図形の形・線・効果、背景、アニメーション、画面切り替え、セクション、コメント、スピーカーノートまで取り出します。解釈できなかった要素も XML のまま残すので、読み落としが黙って消えることはありません（`raw` で元の XML も確認できます）。エージェントは統計・本文の一覧・ページ画像を見て `style-profile.md`（作り方の規則と根拠）と `roles.json`（各スライドの役割と、手本にしてよいか）を書きます。内容を確認して直してほしい点を伝えると、`feedback.md` に記録され、以後はそれが最優先になります。
2. 資料を頼むと、エージェントは各スライドの手本になる過去スライドを選び、`plan.json` にまとめます。手本を複製して文字・図・表・グラフ・スピーカーノートを差し替えるので、書式や配置は自分の資料のものが保たれます。
3. 作成後に、置き忘れた文字、はみ出し、空のプレースホルダー、普段より小さい文字や多すぎる文字量、使ったことのないフォントを自動で点検し、全ページを画像にして目視で確認します。はみ出しの判定は、自分の過去スライドを基準に較正します。
4. 出力の隣に `<出力名>-report.md` を書き出します。点検結果と、作成時に起きたことを記録します。たとえば、別のテーマの過去資料から複製したため元のフォントと文字サイズを各文字に固定したスライド、テンプレートに同名のレイアウトがなく別のレイアウトを使ったスライド、持ち込んだ埋め込みフォントです。エージェントは資料を渡すときに、この内容を利用者に伝えます。

フォントは次のように保ちます。複製したスライドは元のフォントのままです。差し替えた文字は、手本の同じ階層の段落の書式を引き継ぎます。1 つの段落の中でフォントを使い分ける場合は、文字ごとに手本のどの文字の書式を使うかを指定できます。過去資料のテーマやマスターがテンプレートと違う場合は、元の表示どおりのフォントとサイズを書き込んで固定します。過去資料の埋め込みフォントは出力に持ち込みます。

ページ画像の作成には LibreOffice（`libreoffice-impress`）を使います。導入前のイメージでは画像化と目視確認ができないため、イメージを再ビルドしてください。テンプレートのフォントがコンテナにない場合は、画像では代わりのフォントで表示されます（保存される `.pptx` には影響しません）。ライセンスのあるフォントファイルを `ライブラリ/fonts/` に置くと、画像にもそのフォントを使います。`.ppt` や Keynote の資料は、先に `.pptx` に変換してください。

<a id="japanese-prose-editing-with-yomiyasu"></a>

#### yomiyasu による日本語の推敲

`yomiyasu` も Claude Code・Codex・Antigravity で共有します。[nanaism/yomiyasu v2.5.0](https://github.com/nanaism/yomiyasu/tree/29d67ccb05e370b5958d72920a9cd1aa829dee80/skills/yomiyasu) から取り込み、MIT ライセンス、Unicode のライセンス告知、参考資料、文章確認用のスクリプトを含めています。取り込み元のコミットとローカル変更は `UPSTREAM.json` に記録しています。変更は、`SKILL.md` の冒頭にこの環境向けの説明を加えたことだけで、スクリプトは取り込み元のままです。

`yomiyasu` は、利用者が名前を出して頼んだとき（`/yomiyasu`、「yomiyasu で推敲して」など）だけ使われます。v2 からは、最終稿の lint と原文との差分検査を `yomiyasu_check.py run` でまとめて実行し、提出直前に `verify` で記録と照合します。コンテナ内では検査の記録を `/runs` に残すため、`--state-dir` を指定します。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/yomiyasu
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_lint.py" /runs/artifacts/report.md
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_check.py" run --state-dir /runs/yomiyasu \
  --source /runs/before.md --final /runs/after.md --stance=説明 --fact-gaps
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_check.py" verify --state-dir /runs/yomiyasu --final /runs/after.md
```

日本語の執筆や推敲に使います。指定された報告書の形式や、構造化された出力の仕様は維持してください。点検結果は修正候補であり、自動的に正しい修正と判断するものではありません。研究の数値、単位、数式、引用、主張の強さは、元の資料と照合して別途確認します。

LaTeX 文書では、TeX コマンドや数式を変えずに本文を推敲し、その後 `research-latex` でビルドして PDF を確認します。

ツールは Python の標準ライブラリだけを使います。追加の OS・Python パッケージやイメージの再ビルドは不要で、新しく起動したコンテナから利用できます。付属の任意フック `yomiyasu_hook.py` は登録していません。

<a id="japanese-writing-with-natural-japanese"></a>

#### natural-japanese による日本語文書の作成と推敲

`natural-japanese` も Claude Code・Codex・Antigravity で共有します。[coji/natural-japanese v1.6.4](https://github.com/coji/natural-japanese/tree/25a8638b780037a2012e2bb3f624a0b1710666fb/skills/natural-japanese) から取り込み、リポジトリ直下の MIT ライセンスを同梱しています。取り込み元のコミットとローカル変更は `UPSTREAM.json` に記録しています。`SKILL.md` の冒頭にこの環境向けの説明を加えた以外は、取り込み元のままです。

議事録、調査レポート、社内ガイド、PR の説明文、スライド構成など、仕事の日本語文書を書く・直す依頼で使われます。`natural-japanese score` で、文書を書き換えずに AI らしさを診断できます。名前を出して頼んだときだけ動く `yomiyasu` と違い、日本語の文書作成や「読みやすくしたい」「AI っぽい」といった依頼でも使われます。

検出用のスクリプトは、作業ディレクトリが `/workspace` なので、絶対パスで実行します。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/natural-japanese
uv run "$SKILL_ROOT/scripts/lint.py" /runs/artifacts/report.md
uv run "$SKILL_ROOT/scripts/newfacts.py" /runs/before.md /runs/after.md
```

スクリプトは形態素解析に SudachiPy と辞書を使います。初回の実行時に、uv が実行ごとのキャッシュへ導入するため、計算ノードからパッケージ配布先に接続できる必要があります。イメージの再ビルドは不要です。話題の平板さを測る `semantic.py` は約 1 GB のモデルを取得するため、頼まれたときだけ実行します。

<a id="hooks-maintenance"></a>

### フックの管理

フック実装は共通です。

```text
common/hooks/
```

ただし、どのフックをどのエージェントで使うかはエージェントごとの定義ファイルで管理します。

```text
agents/claude/hooks.manifest.json
agents/codex/hooks.manifest.json
agents/antigravity/hooks.manifest.json
```

既存フックの中身だけを編集する場合:

```bash
agentrun validate
```

フックを追加・削除・リネームした場合:

```bash
agentrun sync-claude
agentrun sync-codex
agentrun sync-antigravity
agentrun validate
```

全ての `common/hooks/*.py` は、各エージェントの定義ファイルで `active`（有効）または `ignored`（対象外） に分類されている必要があります。未分類フックがあると `validate` は失敗します。

3 つのエージェントの定義ファイルは同一のイベント × 照合条件形式を使います。照合条件は各 CLI のツール名で書きます（Claude Code / Codex は `Bash` など、Antigravity は `run_command`・`read_file`・`write_file`・`edit_file` など）。

<a id="デフォルト-hook-の解説"></a>

#### 標準搭載フックの一覧

`common/hooks/` に含まれるフックとその役割を以下に示します。

<a id="pretooluse-コマンド実行フィルタ"></a>

##### 実行前のコマンド検査（PreToolUse）

これらはエージェントがコマンド実行ツール（Claude / Codex の `Bash`、Antigravity の `run_command`）を呼ぶ前に発火します。

| フック | 役割 |
| ---- | ---- |
| `block_dangerous_command.py` | `rm -rf /`・`rm -rf ~`、`mkfs`、`ssh`、`sudo` と、秘密ファイル（`.ssh/`、`id_rsa`/`id_ed25519`、`auth.json`、`.credentials.json`、`.env`/`.env.*`、`secrets/`、`.bashrc` など）へのアクセスをブロックします。判定はファイル名・パスだけで、`token`・`secret` といった単語（`AutoTokenizer`、`--max-new-tokens` など）では止めません。環境変数の値は対象外です。コマンド実行ツールとファイル系ツール（`Read` / `Edit` / `Write` / `apply_patch`、Antigravity の `read_file` / `write_file` / `edit_file` など）の両方に適用されます。Codex の `apply_patch` はパッチ本文ではなく、対象ファイルのパス（`*** Update File:` などの行）だけを判定します。 |
| `check_login_node.py` | Slurm ログインノード上での計算用コマンド（`python`、`pytest`、`jupyter`、`torchrun` 等）をブロックします。`SLURM_JOB_ID` が設定されていない場合のみ動作するため、計算ノード内では処理を制限しません。 |
| `check_pip_forbidden.py` | `pip` の直接呼び出しと `uv pip install`/`uninstall`/`sync`/`compile` をブロックします。パッケージ管理は `uv add`/`uv remove` を使います。`uv pip list`/`show`/`freeze`/`check` は許可されます。 |
| `check_sbatch_forbidden.py` | Slurm ジョブ割り当ての内部（`SLURM_JOB_ID` が設定されている環境）での `sbatch`/`salloc` 呼び出しをブロックします。ネストしたジョブ投入を防ぎます。 |
| `git_branch_guard.py` | `git rebase` と `.git` ディレクトリへの直接操作をブロックします。`git push`（強制pushを含む）・`git fetch`・`git pull`・`git merge` は許可します。Claude では定義ファイルの `if: "Bash(git *)"` フィルタにより、git コマンド以外では発火しません。 |

<a id="posttooluse-コマンド実行後"></a>

##### コマンド実行後の処理（PostToolUse）

コマンド実行ツールが完了した後に発火します。

| フック | 役割 |
| ---- | ---- |
| `git_worktree_auto_create.py` | `git checkout -b <branch>` または `git switch -c <branch>` の直後に、`../<branch>` に作業ツリーを自動作成します。 |
| `update_run_status.py` | 実行されたコマンドのツール名とコマンド文字列を `live/command_log.jsonl` に追記し、`live/status.json` を更新します。Claude Code と Codex では、セッションログの返答の途中の確認（`session_log.py` の判定）もここで行います。コマンドの出力は記録しません（`env` の結果などから秘密情報の値が実行ディレクトリに残るのを防ぐため）。書き込み先は `AGENTRUN_DIR`、未設定なら `/runs` です。 |
| `record_file_changes.py` | 下の「ファイル編集後の処理」と同じフックです。`sed -i`、リダイレクト、スクリプト、`git checkout` などコマンド経由の変更も記録するため、コマンドの後にも動かします。 |

<a id="posttooluse-ファイル編集後"></a>

##### ファイル編集後の処理（PostToolUse）

ファイル編集ツール（Claude の `Edit` / `Write`、Codex の `apply_patch`、Antigravity の `write_file` / `edit_file` など）が完了した後に発火します。

| フック | 役割 |
| ---- | ---- |
| `record_file_changes.py` | 作業リポジトリ（`/workspace`）で変わったファイルと変わった行数を、時刻とともに 1 ファイル 1 行で `live/events.jsonl` に書きます（例: `{"ts": "2026-11-20T16:40:01+09:00", "event": "file_change", "file": "src/train.py", "added": 3, "removed": 1}`。新規・削除・バイナリのファイルには `created` / `deleted` / `binary` が付きます）。ツールの引数は読まず、前回見たときの内容（初めてのファイルは Git の `HEAD`）と今のファイルを比べるため、どの方法で書き換えても記録されます。エージェントには何も返さないので、トークンを使いません。前回の内容は `scratch/.file-changes/` に置きます。Git 管理外の作業ディレクトリでは記録しません。`.gitignore` で除外したファイルは対象外です。フォーマッタは自動実行しません。 |

<a id="stop"></a>

##### セッション終了時の処理（Stop）

エージェントが返答を終えて止まるたびに発火します（対話では返答ごと、バッチでは作業の最後）。

| フック | 役割 |
| ---- | ---- |
| `stop_notify.py` | Slack Incoming Webhook で完了通知を送ります。スクリプト内の `SLACK_WEBHOOK_URL` に実際の URL を設定してください。未設定のままでもフックは失敗せず、通知をスキップします。エージェント種別（Claude / Codex / Antigravity）を受信データから自動検出し、最後の応答の冒頭を要約として載せます。1 回の返答につき、最初に止まったときだけ送ります。 |
| `session_log.py` | 作業の要約を `live/session_log.md` に 1 行ずつ残させます（行は会話履歴にも取り込みます。「[セッションログ](#セッションログ)」を参照）。止まるたびに一度だけ止まるのを保留し、「`- 2026-11-20 16:40 <この返答でしたこと（日本語で 40 字以内）>` を 1 行追記し、そのあとの返答は `.` の 1 文字だけにする」ようエージェントに短く指示します（「返答しない」と指示しても、モデルは書き込んだことを報告したり答えを繰り返したりするため、返答の中身を決めています）。時刻はフックが日本時間（`AGENTRUN_TIMEZONE` で変更可）で埋めるため、エージェントは時刻を調べずに済み、使うのは短い書き込み 1 回分です。書き込んで再び止まったときは保留しません（Claude Code / Codex の `stop_hook_active`、Antigravity の `continuationActive`）。Antigravity では、中断・エラー・上限で止まったときも保留しません。Antigravity では、返答の途中の確認（次の行）のため、モデルを呼ぶ前（`PreInvocation`）にも動きます。受信箱に[伝言](#messages)があれば、止まるときには止まるのを保留して伝言を渡し、返答の途中（コマンドの後か、Antigravity ではモデルを呼ぶ前）には追加の情報として渡します。止まるたびに時刻を `live/.agent_stopped_at` に書きます（端末の中継が、エージェントが返答を終えたかの判断に使います）。 |

<a id="拡張"></a>

### 拡張（agentrun の外のツール）

agentrun とは別に作ったツールを、セッションで使えるように登録できます。登録した拡張は、次に起動するセッションから使われます。外せば、次のセッションからは何も残りません。実行中のセッションは変わりません。

```bash
agentrun extension add ~/workspace/my-env/agent-procwatch   # 登録（同じ名前なら登録し直し）
agentrun extension list                                     # 一覧（使えなくなったものは「使えません」と表示）
agentrun extension remove agent-procwatch                   # 外す
```

ウィザードでは「その他の機能」→「スキル・拡張の追加と目標ファイル」→「拡張」から同じ操作ができます。登録先は `~/.agentrun/extensions.json`（`AGENTRUN_EXTENSIONS_FILE` で変更可）です。

拡張は、フォルダの直下に `agentrun-extension.json` を置いたものです。セッションに必要なものを、拡張の側が書きます。

```json
{
  "name": "agent-procwatch",
  "description": "一覧に表示する説明",
  "path": ["bin"],
  "env": {"PROCWATCH_DIR": "/runs/live/processes"},
  "env_batch": {"PROCWATCH_ON_STOP": "block"},
  "env_interactive": {},
  "hooks": [{"event": "Stop", "command": "bin/procwatch hook stop"}],
  "rules": "agent_procwatch/AGENT_GUIDE.md"
}
```

| 項目 | セッションでの扱い |
| --- | --- |
| フォルダ | コンテナの `/opt/agentrun-extensions/<name>` に読み取り専用でマウントします。 |
| `path` | フォルダの中の指定したフォルダを、エージェントの `PATH` に足します。 |
| `env`・`env_batch`・`env_interactive` | 環境変数を渡します。`env_batch` は一括実行だけ、`env_interactive` は対話セッションだけです。`PATH`・`HOME`・`AGENTRUN_*` の一部は変えられません。 |
| `hooks` | フックを、その run のエージェントの設定に agentrun のフックと並べて足します。Claude Code は `~/.claude/settings.json`、Codex は `~/.codex/hooks.json`、Antigravity は `~/.gemini/config/hooks.json` の run 用の写しです。使えるイベントは `PreToolUse`・`PostToolUse`（`matcher` を指定できます）・`Stop` です。フックには各 CLI の入力がそのまま渡り、答えも各 CLI の形式で返します（agentrun の `worker_hook.py` は通りません）。 |
| `rules` | 指定したファイルの中身を、エージェントの共通ルールに足します。その run 用に、エージェントのルールファイル（`agents/claude/CLAUDE.md`・`agents/codex/AGENTS.md`・`agents/antigravity/GEMINI.md`）の後ろに足した写しを作り、元のファイルの代わりにマウントします。共通ルールなので、`/clear` や会話の要約のあとも効き続けます。開始プロンプトには足しません。 |

- 相互監査のレビュー担当には、拡張は届きません。レビュー担当は別の home と、絞った環境変数で動くためです。
- run が使った拡張は `RUN/extensions.json` に記録します。起動スクリプトはこの記録に従います。resume したときは、そのときに登録されている拡張を使います。
- 登録した拡張のフォルダが消えたり定義が壊れたりしていると、起動時に「拡張を使えないので、今回は外して起動します」と表示して、その拡張なしで起動します。登録時の `add` は、定義を確かめて誤りがあれば登録しません。
- 拡張のフォルダは、計算ノードからも同じパスで読める場所に置いてください（`ROOT_DIR` と同じ扱いです）。計算ノードからホームが見えない構成では、ホームの下に置いた拡張ではセッションが起動しません（コンテナへのマウントに失敗します）。作業領域の中に置きます。
- 拡張のフォルダのパスにはカンマ・コロンを、環境変数の値にはカンマを使えません（Apptainer の `--bind` と `--env` が区切りとして扱うため）。`add` で断ります。

今ある拡張は [agent-procwatch](../../agent-procwatch/README.md) です。エージェントが長時間のプロセスを `procwatch start NAME -- COMMAND`（長さが分からないものは `procwatch run -- COMMAND`）で起動し、記録された終了コードで結果を判断するようにします。`nohup` や末尾の `&` などのバックグラウンド起動は拒みます。一括実行では、実行中のプロセスが終わるまでエージェントを終わらせません。

<a id="install--uninstall"></a>

## コマンドの登録と削除

登録内容の確認のみ:

```bash
./install.sh
```

実際にシンボリックリンクを作成:

```bash
./install.sh --apply
```

削除内容の確認のみ:

```bash
./uninstall.sh
```

実際にシンボリックリンクを削除:

```bash
./uninstall.sh --apply
```

`install.sh --apply` は、コマンドと Bash 補完のシンボリックリンクを登録し、未作成の秘密情報ファイルをテンプレートから用意します。`uninstall.sh --apply` は、コマンドと補完の登録を削除します。リポジトリ内の設定、秘密情報ファイル、`.agent-runs/` は削除しません。

## 実装範囲と終了処理

### 現在の実装範囲

実装済み:

- 単一エージェントによる `assist`
- 単一エージェントによる `assist --submit`
- 単一エージェントによる `experiment --submit`
- 単一エージェントによる `campaign --submit`
- `dry-run`
- `validate`
- `doctor`
- `sync-claude`・`sync-codex`・`sync-antigravity`
- 実行状態・ログ・一覧・保存先・成果物の確認
- 基本動作確認用のひな型
- `resume` による会話の再開と、Markdown・SQLite への履歴保存
- `cross-review` による対話式の相互監査（Antigravity を監査担当に含む複数同時依頼、モデル選択、`agentrun reviews` での確認）
- 計算ノードの SSD 領域の条件付きマウント
- `--overlap` による、実行中のジョブ内での別設定のエージェントコンテナの追加起動（対話式）
- 確保ジョブ（`hold`）：ノードを確保して対話・バッチを載せる、切れたセッションの一括再開（`hold resume`）
- 監督セッション（`overseer`）：全プロジェクトのセッションの記録を読んで答える
- 拡張（`extension`）：登録したフォルダのコマンド・フック・ルールをセッションに足す
- テンプレート：run の設定を保存して再利用する

未実装またはひな型段階:

- 複数の作業エージェントの一括起動と自動管理（`--overlap` による手動の追加起動は実装済み）
- すべての作業に対する相互監査の強制実行（依頼に基づく対話監査は実装済み）
- `campaign` の提案を実際の学習ジョブに接続する自動制御

<a id="runtime-fixes-from-agent-capsule"></a>

### 実行時の保護と終了処理

同じ秒に複数回起動しても、実行ディレクトリは別々に作成します。バッチ実行・対話実行・再開は `--nodes=1 --ntasks=1` を明示し、同じリポジトリでの同時実行は `.agentrun.lock` で防ぎます。ロック用のファイル記述子は `srun` やコンテナへ渡しません。

投入元ホストの監視処理は、30 秒間隔で Slurm ジョブの終了を確認します。終了済みなのに `srun` が応答しない場合はローカルクライアントを停止して端末とロックを解放します。照会障害や実行中のジョブは終了済みと扱いません。端末復元、セッション確定、一時ホームの削除にも時間制限があります。

GitHub 仲介サービスと相互監査サービスには対話用端末の入出力を渡しません。診断出力はそれぞれ `live/gh_broker.log` と `live/review_service.log` に保存し、補助プロセスの終了通知がシェルのプロンプトに混ざることを防ぎます。GitHub 仲介サービスを強制停止した場合も、終了の回収は有限時間で行います。対話セッションの終了後には、終了コードと実行記録の場所を表示します。

対話セッション内で Ctrl+Z などによって CLI が停止した場合は、計算ノード側の監督処理が停止を検出して続行します。`fg` は不要です。Ctrl+C による現在の応答の中断、終了コード、終了時の端末設定の復元は維持します。

一時ホームの削除は最大 5 回再試行し、NFS の `.nfs*` などによる失敗を `live/home_cleanup.log` に記録します。15 秒の削除制限後も失敗する場合は警告します。Codex の実行中の補助プログラムはコンテナ内 `/tmp/agentrun-codex.*` に置いて終了時に削除し、大きいインストーラの圧縮ファイルは実行ごとのキャッシュ内に置きます。

エージェントと既存の GitHub 仲介サービスは計算ノードの `/etc/resolv.conf`・`/etc/hosts` を読み取り専用でバインドします。明示したバインドを使い、ホストの `APPTAINER_BIND*` 等による意図しない追加マウントと、GitHub トークンのエージェント側への環境変数注入を除きます。仲介サービスの認証は従来どおり `secrets/gh.env` です。仲介サービスが起動できない場合はエージェント起動前に失敗します。

`artifacts/environment.txt` は Slurm の割り当て資源、`PATH`・`PWD`・`HOME`・言語・地域設定などの許可した項目だけを記録し、認証情報を含む環境全体は保存しません。

取り込み元と採否は [不具合修正の取り込み記録](RUNTIME_BACKPORTS.md) に記録しています。

<a id="smoke-tests"></a>

## 基本動作のテスト

### Dockerによる疑似クラスタの検査

手元の Docker 上に投入元ホストと計算ノードを作り、実際の Slurm と Apptainer で主要機能を確認できます。本番の認証情報やモデルの呼び出しは不要です。カプセルのルート（`install.sh` があるディレクトリ）で実行してください。

```bash
tests/slurm/docker/run.sh
```

対話・バッチ起動、時間切れ後の再開、マウント、履歴保存、CLI・MCP による相互監査などの結合テストと、既存の Python 回帰テストを実行します。必要な Docker 環境、検証範囲、ログの保存先は[疑似クラスタのテスト手順](../tests/slurm/docker/README.md)を参照してください。

### 実クラスタでの基本動作の確認

`agentrun smoke-test` は、実行ディレクトリと `submit.sbatch` を生成する基本動作を確認するための軽量なひな型です。

準備のみ:

```bash
agentrun smoke-test --agent codex --partition <partition>
```

Slurm に投入:

```bash
agentrun smoke-test --agent codex --partition <partition> --submit
```

この基本動作テストでは、認証済みのモデルから応答を得られるかまでは確認しません。Creator 計算ノード向けには、追加の `assist-pty`、`codex-assist-pty`、`codex-auth` もあります。これらは、コンテナ内でのファイルの見え方、Codex の設定への書き込み、認証済みの `codex exec`、管理対象フックの起動を確認する開発者向けの Slurm テストです。

<a id="troubleshooting"></a>

## 問題が起きたとき

### `agentrun` が見つからない

```bash
./install.sh --apply
which agentrun
```

`$HOME/.local/bin` が `PATH` に入っていない場合はシェルの設定を確認してください。

<a id="doctor-が-auth-を-fail-にする"></a>

### `doctor` で認証の確認が失敗する

認証ストア (`$HOME/.agentrun/auth/`) とホスト両方にファイルが存在しない場合に FAIL になります。

```bash
agentrun auth status
agentrun auth login --agent NAME
agentrun doctor --agent NAME
```

認証ファイルはリポジトリに保存しません。認証ストアから `<run_dir>/home/` へ一時配置され、ジョブ終了後に削除されます。

<a id="token-が期限切れ認証エラーが出る"></a>

### トークンの期限切れ・認証エラーが出る

ジョブの途中や次回実行時に認証エラーになった場合は、再ログインして認証ストアを更新します。

```bash
agentrun auth login --agent NAME
```

`auth login` はホスト CLI でのログイン（`claude auth login` / `codex login --device-auth` / Antigravity は `agy` を起動してログイン後に `/exit`）と認証ストアへのインポートを一括で実行し、実行中のセッションの認証も更新します。見つからない run は `--run RUN_DIR` で指定します。

<a id="capsule-の中で-apptainer-exec-が失敗するnested-apptainer--squashfuse_ll-エラー"></a>

### コンテナ内での Apptainer 実行が失敗する

既定の構成では、コンテナ内から FUSE を使えません。`--containall` により `/dev` が最小構成に置き換わるため、計算ノードに `/dev/fuse` があってもコンテナからは見えません。この状態でコンテナ内からさらに `apptainer exec` を実行すると、内側の `.sif` をマウントできず、`squashfuse_ll` のエラーになります。

必要な条件は 3 つで、どれが欠けても同じような失敗になります。

1. **計算ノードに `/dev/fuse` があること** — `agentrun doctor` が `fuse:/dev/fuse` として表示します。
   通常は `crw-rw-rw-` で全ユーザーが開けます。
2. **コンテナに `/dev/fuse` がバインドされていること** — `--allow-fuse` を付けます。

   ```bash
   agentrun assist --agent claude --gpus 1 --allow-fuse
   ```

   毎回付けたくない場合は `export AGENTRUN_ALLOW_FUSE=1` をシェル設定に入れてください。
   個別の実行で無効化したいときは `--no-allow-fuse` を使います。
3. **イメージに `libfuse3` / `liblzo2` が入っていること** — squashfuse_ll がこれらに動的にリンクしています。
   `runtime/apptainer/base-system.def` に `libfuse3-3` `liblzo2-2` `squashfuse` `fuse3` を含めてあるので、
   イメージを再ビルドすれば満たされます。

   ```bash
   srun --partition <partition> runtime/apptainer/build-images.sh --run
   agentrun doctor        # fuse:image-libs が [OK] になることを確認
   ```

`base-system.def` を変更した場合はシステムイメージを再ビルドしてください。
更新日時の判定で作り直されない場合（`.def` を更新日時を保持してコピーした場合など）は `--run --force` を使ってください。

なお `--allow-fuse` はコンテナに FUSE マウント能力を与えるため、隔離をやや緩めます。
入れ子のコンテナを実際に必要とする実行だけで有効化してください。

<a id="dry-run-の-directory-が存在しない"></a>

### `dry-run` に表示されたディレクトリが存在しない

正常です。`dry-run` は副作用なしの実行計画表示だけを行います。実体を作るには `assist`, `assist --submit`, `experiment --submit` などを実行してください。

### `status` が `{}` のまま

`.agent-runs/latest` が準備済みの実行または未完了実行を指している可能性があります。

```bash
agentrun open-run .agent-runs/latest
agentrun verify-run .agent-runs/latest
```

### `verify-run` が `artifacts/report.md` で失敗する

エージェントが必須成果物を作っていない状態です。Slurm ジョブの終了コードが 0 でも、出力要件を満たしていなければ `verify-run` は失敗します。

<a id="codex-trust-persistence-error"></a>

### Codex の信頼設定を保存できない

`/home/sandbox/.codex/config.toml` は、実行ごとのホームに置かれた書き込み可能なファイルである必要があります。読み取り専用の `:ro` でマウントされていると、信頼設定を保存できません。

`codex-assist-pty` 基本動作テストで書き込み可能設定を確認できます。

<a id="hooks-が発火しない"></a>

### フックが動かない

まずマウントと生成された設定を確認します。

```bash
agentrun dry-run assist --agent codex --show-mounts "フックの設定確認"
agentrun validate
```

Codex の実効フック経路は `/etc/codex/requirements.toml` です。Claude は `/home/sandbox/.claude/hooks/` を使います。

<a id="command-reference"></a>

## コマンド一覧

```text
agentrun agents
agentrun validate
agentrun doctor [--agent NAME|--all]
agentrun auth login --agent NAME|--all [--run RUN_DIR]
agentrun auth import --agent NAME|--all [--run RUN_DIR]
agentrun auth status [--agent NAME]
agentrun auth reset --agent NAME
agentrun dry-run MODE [options] PROMPT
agentrun assist [options] [PROMPT]
agentrun assist --submit [options] PROMPT
agentrun assist --overlap JOBID [options]
agentrun hold start [--partition NAME] [--time TIME] [--no-wait]
agentrun hold status
agentrun hold cancel RUN_ID|RUN_DIR
agentrun hold stop [JOBID] [--yes]
agentrun hold resume [--from JOBID|DIR] [--yes] [--no-attach]
agentrun shared [set DIR | unset | scan | add FOLDER]
agentrun overseer [--agent NAME] [起動オプション]
agentrun overseer resume [RUN_ID] [起動オプション]
agentrun send RUN... "TEXT" | --all "TEXT" | --project NAME "TEXT" | RUN --file FILE
agentrun send --list | --status [RUN]
agentrun experiment|campaign [options] PROMPT
agentrun wizard [options] [PROMPT]
agentrun resume [RUN_ID|RUN_DIR] [起動オプション] [--no-binds] [--fresh-config] [--overlap JOBID]
agentrun resume --list
agentrun resume RUN_ID --preview
agentrun smoke-test [--agent NAME] [--submit]
agentrun init-goal
agentrun sync-claude
agentrun sync-codex
agentrun skill-install SOURCE_DIR|GIT_URL [SKILL_NAME...] [--force]
agentrun status
agentrun logs [--follow]
agentrun tail
agentrun list-runs
agentrun open-run [RUN_DIR]
agentrun verify-run [RUN_DIR|--run-id RUN_ID]
agentrun history [RUN_ID|RUN_DIR] [--watch]
agentrun reviews [RUN_ID|RUN_DIR] [NO] [--follow] [--reviewer NAME]
```

### 主なオプション

| オプション | 内容 |
| --- | --- |
| `--agent NAME` | `codex` または `claude`。省略時は `claude` |
| `--repo PATH` | `/workspace` にマウントする作業リポジトリ。省略時は現在のディレクトリ |
| `--goal PATH` | 目標を記述した YAML ファイル |
| `--gpus N` | GPU 数。既定は 0 |
| `--mem SIZE` | メモリ量。例: `16000M`。省略時は実行プロファイルの既定値 |
| `--cpus N` | CPU コア数。省略時は実行プロファイルの既定値 |
| `--time HH:MM:SS` | 実行時間の上限。省略時は実行プロファイルの既定値 |
| `--partition NAME` | Slurm のパーティション。省略時は `AGENTRUN_SLURM_PARTITION`、未設定ならクラスタの既定値 |
| `--overlap JOBID` | 新しいジョブを作らず、実行中の自分のジョブ内で起動（`srun --jobid --overlap`）。資源は共有し、リポジトリ・マウントなどは別に指定。対話式の `assist` と `resume`。`--submit` では確保ジョブだけ指定可能 |
| `--no-hold` | [確保ジョブ](#hold)があっても、専用の Slurm ジョブで起動 |
| `--bind SRC:DST[:OPTIONS]` | 追加マウント。複数回指定可能。権限は `ro` または `rw` |
| `--no-binds` | 保存済みの指定を含む追加マウントをすべて解除 |
| `--fresh-config` | `resume` 時、保存したエージェント設定を使わずリポジトリから生成 |
| `--allow-fuse` | `/dev/fuse` を公開し、コンテナ内での追加の FUSE マウントを許可。既定は無効。`AGENTRUN_ALLOW_FUSE=1` でも有効化可能 |
| `--no-allow-fuse` | 環境変数で有効にしていても、その実行では FUSE を無効化 |
| `--secrets-file PATH` | `KEY=VALUE` 形式のファイルから環境変数を渡す。既定は `secrets/.env` があれば使用。`AGENTRUN_SECRETS_FILE` でも指定可能 |
| `--no-secrets` | 秘密情報の環境変数を渡さない |
| `--no-gh-broker` | `secrets/gh.env` に `GH_TOKEN` があっても GitHub 操作の仲介サービスを起動しない |
| `--gh-broker` | 保存済みの無効設定を上書きし、認証設定がある場合に仲介サービスを有効化 |
| `--show-mounts` | `dry-run` でエージェント固有のマウントも表示 |
| `--submit` | 準備後に `sbatch` でジョブを投入 |
