# 困ったとき・動作の確認

よくある問題と対処、agentrun が守っていること、動作を確かめる試験です。

[← スキル・拡張・道具を足す](extending.md) ・ [← 目次](../USER_MANUAL.md) ・ [コマンドとオプションの一覧 →](commands.md)

## この章の内容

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
  - [パスに「,」か「:」があって起動できない](#パスにかがあって起動できない)
  - [「準備したあとで書き換えられています」と出る](#準備したあとで書き換えられていますと出る)
  - [再開が「まだ実行中の run で使われています」で断られる](#再開がまだ実行中の-run-で使われていますで断られる)
- [実装範囲と終了処理](#実装範囲と終了処理)
  - [現在の実装範囲](#現在の実装範囲)
  - [実行時の保護と終了処理](#実行時の保護と終了処理)
- [基本動作のテスト](#基本動作のテスト)
  - [Dockerによる疑似クラスタの検査](#dockerによる疑似クラスタの検査)
  - [実クラスタでの基本動作の確認](#実クラスタでの基本動作の確認)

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

- ログインのコマンドが失敗すると「ログインが完了しませんでした」と表示し、そのエージェントは取り込みません。
- `--all` は、失敗したエージェントがあっても残りを続け、最後に失敗した名前を表示して終了コード 1 で終わります。
- 実行中のセッションの中で CLI がトークンを更新していれば、上書きせず `[KEPT]` と表示します。新しい認証で続けたいときは、セッションを終えて `agentrun resume` してください（[認証情報の登録](setup.md#認証情報の登録と最初の実行)）。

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

`agentrun sync-claude` などや `skill-install` で、フックの生成か `jq` が失敗したときは、`agents/` のファイルを置き換えずに失敗で終わります（「…は変えていません」と表示します）。原因を直してから、もう一度実行してください。

### パスに「,」か「:」があって起動できない

作業リポジトリ、今いるディレクトリの `.agent-runs`、agentrun の置き場所、ホームフォルダのパスに「,」か「:」があると、何も準備せずに止まります。Apptainer が bind の指定の区切りと読むためです（以前の版では、起動しても別の場所をマウントしていました）。名前を変えたフォルダで実行してください。`--bind` の「,」と、`AGENT_REVIEW_*` などコンテナに渡す環境変数の値の「,」も同じです。

### 「準備したあとで書き換えられています」と出る

`apptainer_exec.sh` や `submit.sbatch` が、準備したときの中身（SHA-256）と違うと、agentrun は実行せずに止まります（exit 126）。run フォルダはコンテナの中から書ける場所なので、書き換えられたスクリプトがホストで動かないようにしています（[コンテナの中から変えられないもの](outputs.md#コンテナから変えられないもの)）。run のファイルを手で直した場合もこうなります。新しく起動し直すか、`agentrun resume` で続けてください。

### 再開が「まだ実行中の run で使われています」で断られる

同じ会話を使う run がまだ動いていると、`resume` は断ります。セッションが終わってからやり直してください。確保ジョブや `--overlap` のジョブに載った run は、ジョブが動いている間は実行中とみなされます。確保ジョブが終わるのを待つか、セッションが終わっていることを確かめてから、その run の `home/` を消して再開してください（[セッションを再開する](sessions.md#セッションを再開する)）。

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

エージェントが書ける場所（`/runs`、会話の保存領域、`/workspace`）を、コンテナの外の agentrun が読み書き・実行するときは、書き換えやシンボリックリンクで別のことが起きないようにしています。起動に使うファイルを読み取り専用にする、起動スクリプトを書いたとおりにだけ実行する、リンクをたどらない、ほかの run は成果物だけを見せる、などです（[コンテナの中から変えられないもの](outputs.md#コンテナから変えられないもの)、設計は [TRUST_BOUNDARY_DESIGN.md](../TRUST_BOUNDARY_DESIGN.md)）。

エージェントと既存の GitHub 仲介サービスは計算ノードの `/etc/resolv.conf`・`/etc/hosts` を読み取り専用でバインドします。明示したバインドを使い、ホストの `APPTAINER_BIND*` 等による意図しない追加マウントと、GitHub トークンのエージェント側への環境変数注入を除きます。仲介サービスの認証は従来どおり `secrets/gh.env` です。仲介サービスが起動できない場合はエージェント起動前に失敗します。

`artifacts/environment.txt` は Slurm の割り当て資源、`PATH`・`PWD`・`HOME`・言語・地域設定などの許可した項目だけを記録し、認証情報を含む環境全体は保存しません。

取り込み元と採否は [不具合修正の取り込み記録](../RUNTIME_BACKPORTS.md) に記録しています。

<a id="smoke-tests"></a>

## 基本動作のテスト

### Dockerによる疑似クラスタの検査

手元の Docker 上に投入元ホストと計算ノードを作り、実際の Slurm と Apptainer で主要機能を確認できます。本番の認証情報やモデルの呼び出しは不要です。カプセルのルート（`install.sh` があるディレクトリ）で実行してください。

```bash
tests/slurm/docker/run.sh
```

対話・バッチ起動、時間切れ後の再開、マウント、履歴保存、CLI・MCP による相互監査などの結合テストと、既存の Python 回帰テストを実行します。必要な Docker 環境、検証範囲、ログの保存先は[疑似クラスタのテスト手順](../../tests/slurm/docker/README.md)を参照してください。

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

---

[← スキル・拡張・道具を足す](extending.md) ・ [← 目次](../USER_MANUAL.md) ・ [コマンドとオプションの一覧 →](commands.md)
