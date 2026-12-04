# 準備する（初回セットアップ）

agentrun を使い始めるまでの準備です。コマンドの登録、コンテナイメージのビルド、認証、起動前の点検をします。

[← 目次](../USER_MANUAL.md) ・ [セッションを起動する →](sessions.md)

## この章の内容

- [初回セットアップ](#初回セットアップ)
  - [コマンドの登録](#コマンドの登録)
  - [コンテナイメージのビルド（初回必須）](#コンテナイメージのビルド初回必須)
  - [認証情報の登録と最初の実行](#認証情報の登録と最初の実行)
  - [使う機能に応じた設定](#使う機能に応じた設定)
- [実行前の確認](#実行前の確認)
  - [エージェントの一覧](#エージェントの一覧)
  - [設定ファイルの検証](#設定ファイルの検証)
  - [実行環境の診断](#実行環境の診断)
  - [実行計画の確認](#実行計画の確認)
- [コマンドの登録と削除](#コマンドの登録と削除)

<a id="quick-start"></a>

## 初回セットアップ

### コマンドの登録

このマニュアルを含むリポジトリのルートで、次のコマンドを実行します。

```bash
./install.sh          # 変更内容の確認のみ
./install.sh --apply  # コマンドと Bash 補完を登録
```

`install.sh --apply` は `$HOME/.local/bin/agentrun` にシンボリックリンクを作成します。`$HOME/.local/bin` を `PATH` に含めておけば、以後は作業したいディレクトリから `agentrun` を実行できます。

Bash の補完（`--bind` のマウント元、`--repo`、`--goal` のパス）も同時に登録します。今のシェルで有効にするには `source runtime/agentrun/agentrun.bash` を実行します。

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

実行中のセッションにも反映します。`auth login` と `auth import` は、保管場所を更新した後、Slurm ジョブが実行中の run を探し、その作業用 HOME と監査担当の HOME にある認証ファイル（Claude Code は `.claude/.credentials.json`、Codex は `.codex/auth.json`、Antigravity は `antigravity-oauth-token` と `installation_id`）を書き換えます。対象は、起動時に登録した run、実行中ジョブの作業ディレクトリとカレントディレクトリにある `.agent-runs/` の run です。見つからない run は `--run RUN_DIR` で指定してください（複数可）。`.claude.json` などの設定ファイルは書き換えません。監査担当は次の依頼のときに新しい認証を読み込むため、resume は不要です。ただし、セッションの中で CLI が自分で更新した認証ファイル（起動時に渡したものから変わっているもの）は上書きせず、`[KEPT]` の行で知らせます。保管場所の認証を使いたいときは、そのセッションを終えてから `agentrun resume` します。v1.0.0 以前に起動した run は、今までどおり上書きします。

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

### 使う機能に応じた設定

ふつうのセッション（`assist`・`resume`・一括実行・確保ジョブ）は、ここまでで使えます。次の機能は、設定するまで使えません。使うものだけ設定します。

| 使いたいもの | 必要な設定 | コマンド |
| --- | --- | --- |
| 監督セッション（`agentrun overseer`） | 共有フォルダ | `agentrun shared set DIR` |
| グループチャット（`agentrun group`） | 共有フォルダと、拡張 agent-groupchat の登録 | `agentrun shared set DIR` と `agentrun extension add ~/workspace/my-env/agent-groupchat` |
| procwatch（長時間のプロセスの起動と見守り） | 拡張 agent-procwatch の登録 | `agentrun extension add ~/workspace/my-env/agent-procwatch` |
| まとめて準備する（`agentrun quick-start`） | なし。監督セッションも用意するなら共有フォルダ、グループチャットも用意するなら加えて agent-groupchat の登録 | `agentrun quick-start --partition <partition> --save`（初回。次からは `agentrun quick-start` だけ） |

- 共有フォルダ（`DIR`）は、ログインノードと計算ノードから同じパスで見える、作業領域の中のフォルダにします。セッションがマウントするリポジトリの中には置きません。詳しくは [監督セッション](overseer.md#overseer) にあります。
- 拡張は 1 回登録すれば、次に起動するセッションから使われます。詳しくは [スキル・拡張](extending.md) にあります。
- 対話セッションは、既定で tmux の窓で開きます（[tmux の窓で起動する](sessions.md#tmux)）。打った端末で動かしたいときは `agentrun tmux off` を 1 回実行します。tmux を使ったことがなければ、[tmux の操作](sessions.md#tmux-keys) を見てください。
- 設定が済んだら、次からはログインのたびに `agentrun quick-start` で、確保ジョブ・tmux・監督セッション・グループチャットをまとめて用意できます（[まとめて準備する](sessions.md#quick-start)）。共有フォルダや拡張がなければ、その分だけを飛ばします。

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

FUSE のチェックは常に WARN 止まりで、実行を FAIL にはしません。コンテナ内でさらに `apptainer exec` を使う場合の確認項目だからです。使う場合は `--allow-fuse` の指定と、[問題が起きたとき](troubleshooting.md#troubleshooting)を参照してください。

秘密情報の環境変数と GitHub CLI 仲介サービスのチェックも WARN 止まりです。どちらも任意のためです。

ログインノード上で `apptainer` や `uv` が見つからない場合は WARN です。計算ノードやイメージ内で提供される構成もあるため、WARN は即失敗とは限りません。

`doctor` は計算ノードの中までは見ません。計算ノードのホスト側（コンテナの外）の `python3` は **3.7 以上**が必要です（監督セッションとグループチャットは 3.9 以上）。agentrun はコンテナを起動する前に、これで run の置き場所を隠す準備などをします。古いと「計算ノードの python3 が古いか見つからないので、起動しません」で止まります。初めて使う前に確かめてください。

```bash
srun -p <partition> -N1 -n1 -t 5 bash -lc 'command -v python3; python3 -V'
```

足りないときは、`~/.bashrc` で `module load …` するか、新しい `python3` を `PATH` の先頭に置きます（`srun`・`sbatch` は、ふつうはログインノードの `PATH` を引き継ぎます）。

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

`install.sh --apply` は、コマンドと Bash 補完のシンボリックリンクを登録し、未作成の秘密情報ファイルをテンプレートから用意します。`uninstall.sh --apply` は、コマンドと補完の登録を削除します。リポジトリ内の設定、秘密情報ファイル、`.agent-runs/` は削除しません。`~/.agentrun`（認証ストア、会話履歴、テンプレート、起動設定の記録 `launch-digests`、run の置き場所の記録 `runs-folders`、認証の受け渡しの記録 `auth-delivered/`、確保ジョブの鍵 `hold-keys/` など）も残ります。要らなければ手で消してください。

古い版（de3ffe2 など）から入れ替えるときは、[de3ffe2 から v1.0.6 に入れ替える](../UPGRADE_FROM_DE3FFE2.md) を見てください。同じフォルダで入れ替えるなら、`install.sh` の実行は要りません。

---

[← 目次](../USER_MANUAL.md) ・ [セッションを起動する →](sessions.md)
