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
- [v1.0.1 から出るメッセージ](#v101-から出るメッセージ)
- [v1.0.2：tmux の窓](#v102tmux-の窓)
- [v1.0.3：グループチャット](#v103グループチャット)
  - [起動・再開で止まる](#起動再開で止まる)
  - [確保ジョブ](#確保ジョブ)
  - [そのほか](#そのほか)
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

<a id="v101-messages"></a>

## v1.0.1 から出るメッセージ

v1.0.1 で、コンテナから書き換えられたものをホストが使わないようにしました（[リリースノート](../RELEASE_v1.0.1.md)）。そのために、次のメッセージで止まることがあります。

### 起動・再開で止まる

| メッセージ | 意味と対処 |
| --- | --- |
| `agentrun: …/apptainer_exec.sh は、準備したあとで書き換えられています（SHA-256 が記録と一致しません）。安全のため実行しません。`（終了コード 126。`submit.sbatch` のこともある） | run を準備したあとで、起動スクリプトが書き換えられました。コンテナの中のエージェントが書き換えた可能性があります。その run は使わず、何が書き足されたかを確かめてください（`live/stderr.log`）。新しく起動し直します。`…が通常のファイルではないので、実行しません` も同じ扱いです |
| `agentrun: 計算ノードの python3 が古いか見つからないので、起動しません（必要: Python 3.7 以上、今: …、ノード: …）` | 計算ノードのホスト側の `python3` が 3.7 未満です。`~/.bashrc` の `module load` や `PATH` で、計算ノードから 3.7 以上が使えるようにします（[実行環境の診断](setup.md#実行環境の診断)）。一括実行では `live/status.json` の `reason` が `python_too_old` になります |
| `agentrun: リポジトリの中の run の置き場所（.agent-runs）を隠せなかったので、起動しません` | コンテナから run の置き場所を隠す準備（`run_views.py`）に失敗しました。計算ノードの `python3`、`.agent-runs` の権限、空き容量を確かめます。詳細は `live/stderr.log` にあります |
| `… のパスに「,」か「:」があり、apptainer の bind に渡せません` | 作業リポジトリ、起動したディレクトリ、agentrun の置き場所のどれかのパスに「,」か「:」があります。名前を変えたフォルダで実行します |
| `--bind に「,」は使えません` ／ `環境変数 … の値に「,」か改行があり、apptainer の --env に渡せません` | Apptainer が区切りとして読む文字です。値を変えます |
| `作業リポジトリのフォルダがありません` ／ `目標ファイル（--goal）がありません` | `--repo` と `--goal` のパスを確かめます。何も準備していません（`dry-run` も同じです） |
| `ロックファイル …/.agentrun.lock がシンボリックリンクになっているので、起動しません` | ロックファイルを消してから起動し直します。一括実行では `reason` が `lock_file_is_a_link` になります。同じリポジトリで agentrun が動いているときは `repository_in_use` です |
| `この会話はまだ実行中の run で使われています: …` | 同じ会話の run が動いているか、ジョブの開始を待っています。その run が終わってから再開します（`agentrun ps`、`squeue -u $USER`） |
| `保存された起動設定（launch.json）の作業リポジトリ … が、セッション情報（session.json）の … と一致しません` | run のフォルダが書き換えられた可能性があるので、再開しません。その run の中身を確かめてください |
| `警告: この run の起動設定（launch.json、無ければ apptainer_exec.sh）は、agentrun が保存したときのままだと確かめられません` | v1.0.0 以前に作った run か、保存のあとで書き換えられた run です。表示された作業リポジトリ・目標ファイル・マウント・秘密情報ファイルを読んでから答えます。v1.0.1 で作った run では出ません |
| `警告: この run の overseer.json は起動時の記録（capsule.yaml）と合わないので、監督セッションとしては再開しません` | 普通の run として再開します。監督セッションは `agentrun overseer` で新しく始めます |

### 確保ジョブ

| メッセージ | 意味と対処 |
| --- | --- |
| `hold status` に「受け付けられませんでした（hold.out を確認し、agentrun hold cancel で取り消せます）」 | 確保ジョブが投入を始めませんでした（署名が合わない、投入のあとで起動スクリプトが書き換えられた、など）。理由は確保ジョブのフォルダの `hold.out` にあります。`agentrun hold cancel RUN_ID` で取り消して、投入し直します |
| `hold.out` に「投入の署名を確かめる鍵が届いていません」 | 鍵が確保ジョブに届いていません。サイトが `sbatch` の環境の引き継ぎを制限していないか確かめます。計算ノードとホームを共有していれば、`~/.agentrun/hold-keys/` からも読みます。対話セッションは動きます |
| `hold.out` に「計算ノードに Python 3.7 以上の python3 が見つからないので、確保ジョブを終えます」 | `PATH` の先頭に新しい `python3` を置いてから `agentrun hold start` をやり直します |
| `[WARN] 確保ジョブ … は以前の版の agentrun で作られたため、投入に署名できません` | v1.0.0 や de3ffe2 で作った確保ジョブです。動きますが、`agentrun hold stop` で解放し、`hold start` で作り直してください |
| `job … の step … は … のステップとして Slurm に見つからないので、止めません` | `hold cancel` が、Slurm の上で `agentrun-<run 名>` という名前の step を見つけられませんでした（de3ffe2 で起動した対話セッションなど）。表示に従って `squeue --steps --jobs JOB` で確かめ、`scancel JOB.<STEP>` で止めます |
| `[WARN] agentrun が記録していない確保ジョブのフォルダです` | `hold resume --from` に、記録にないフォルダを指定しました。一覧のセッションを確かめてから再開します |

### そのほか

| メッセージ・症状 | 意味と対処 |
| --- | --- |
| `[KEPT] AGENT -> RUN: …`（`auth login`・`auth import` のあと） | 実行中のセッションの中で CLI が更新した認証ファイルを、上書きしませんでした。保管場所の認証を使うなら、そのセッションを終えてから再開します |
| `セッションの終了記録を完了できませんでした` | 終了の記録に失敗しました。`live/` がシンボリックリンクに替わっているときも出ます。保存済みの会話は再開のときに見つけ直します |
| コンテナの中で `/runs/launch.json` などに書けない（Read-only file system） | 仕様です。[コンテナの中から変えられないもの](outputs.md#コンテナの中から変えられないもの)を見てください |
| `/workspace/.agent-runs/latest` やほかの run の `live/` が見えない | 仕様です。前の run の成果物は `/workspace/.agent-runs/<run 名>/artifacts/` で読めます |
| ガードのフックに止められる（`grep ".ssh" …` など） | v1.0.1 から止める書き方が増えました（[実行前のコマンド検査](configuration.md#pretooluse-コマンド実行フィルタ)）。`.ssh` という語を含む検索も止まるので、検索語を変えるか、人がログインノードで調べます |
| 届くはずの伝言が `live/inbox/rejected/` にある | 形の合わないファイルなので届けませんでした。`agentrun send` で送り直します |

<a id="v102-tmux"></a>

## v1.0.2：tmux の窓

v1.0.2 から、対話セッションは tmux の窓で動きます（[tmux の窓で起動する](sessions.md#tmux)）。

| メッセージ・症状 | 意味と対処 |
| --- | --- |
| 起動したら端末が tmux の画面になった | 仕様です。`Ctrl-b d` で抜けてもセッションは動いたままで、`agentrun attach` で戻れます。今までどおりその場で動かすなら `--no-tmux`（1 回だけ）か `agentrun tmux off`（ずっと） |
| `tmux が見つからないので、この端末でそのまま起動します` | ログインノードに tmux がありません。今までどおりその場で起動します。表示を消すには `agentrun tmux off` |
| `tmux の窓を作れませんでした: …` のあと `この端末でそのまま起動します` | tmux の窓を作れなかったので、打った端末で起動しました。`agentrun tmux` で状態を、`~/.agentrun/tmux-windows/` がシンボリックリンクになっていないかを確かめます |
| `この tmux の画面を切り替えられませんでした。agentrun attach で開けます。` | 窓は作りましたが、画面を映している tmux のクライアントがないので切り替えられませんでした（スクリプトや、誰も見ていない tmux の中から起動したとき）。`agentrun attach` で開きます |
| `RUN の tmux の窓が見つかりません` | そのセッションは tmux の外で起動したか、もう終わって窓が閉じています。`agentrun ps` で窓のあるセッションを確かめます |
| 窓を閉じたらセッションも終わった | 窓を閉じるのは、端末が切れるのと同じです。セッションの中を残したまま離れるときは `Ctrl-b d` で tmux から抜けます。閉じたときの後片付けの様子は `<run>/live/post_exit.log` にあります |
| tmux の中で自分のスクリプトから `agentrun assist` を呼ぶと、窓が増えずにその場で動く | 仕様です。コマンドで始まった窓（`tmux new-window 'スクリプト'`）の中では、窓を作らずにその場で起動します |
| タブのクリックで窓が切り替わらない／文字を選べない | `agentrun` の tmux だけ `mouse on` にしています。文字を選ぶときは Shift を押しながら選びます。マウスを使わないなら、窓 0 で `tmux set -t agentrun mouse off` |

<a id="v103-group"></a>

## v1.0.3：グループチャット

v1.0.3 から、グループチャットの司会が返事のないターンを見分け、誰が話すかを絞れるようになりました（[グループチャット](overseer.md#group-chat)）。

| メッセージ・症状 | 意味と対処 |
| --- | --- |
| `codex（返事なし：利用枠の上限に達したようです）` と `codex を休ませます（…）。戻すときは /rejoin codex` | そのモデルの利用枠が尽きたようなので、順番を回すのをやめました。枠が戻ったら入力欄で `/rejoin codex` |
| `（返事なし：ログインが切れているようです）` | そのモデルの窓でログインし直し（Claude は `/login`）、`/rejoin MODEL` |
| `（返事なし：返事の本文がありませんでした）` | 返答が空でした。Codex は利用枠の上限などのエラーを会話の記録に残さないので、こう見えます。そのモデルの窓で何が起きたかを確かめます。2 回続くと休ませます |
| `… の記録が 5 分動いていません。/skip で次に進めます` | 答えているモデルの会話の記録が動いていません。窓を見て、確認のダイアログで止まっていれば答え、固まっていれば `/skip`。長い作業中なら待ちます |
| `… の入力欄に、送ったはずの発言が残っているかもしれません` | 中継が貼り付けた発言が、送信されずに入力欄に残っているかもしれません。そのモデルの窓を見て、残っていれば Enter を押します |
| `代表の … は休んでいます。/rejoin … か /lead で代表を替えてください` | 代表が休んでいるので話し合いを始められません |
| `代表の … が話せなくなったので、話し合いを終えます` | 話し合いの途中で代表が休むか、セッションが終わりました。`/rejoin` か `/lead` のあと、もう一度発言します |
| `名指しの質問の途中で止まっていました。もう一度発言してください` | `@codex …` の質問の途中で司会が止まり（`group stop`・時間切れ）、再開しました。名指しの質問は、代表にまとめを頼まずに終えます |
| `/quota 90` にしたあと、`/rejoin codex` しても codex がすぐ休む | v1.0.3 では、`/rejoin codex` のあと 1 回は枠を見ずに話させ、戻る時刻を過ぎた枠も数えません。それでも休むなら、Codex の記録の数字がまだ上限を超えています（`/quota` で確かめる） |
| `相づちとして受け取りました（誰にも回しません）` | 「了解」「ありがとう」だけの発言には誰も答えません。続けるなら、問いを書きます |
| 名指し（`@codex`）したのに全員が答えた | `@` の前後に英数字が続くと（`mail@codex`、`@codexes`）、またはコードの中（`` ` ``）だと名指しになりません。`@codexは`・`これ@codex` のように日本語が続くのは名指しです。`@all` は全員です |
| `… はこの話し合いで話せる回数（N 回）を使い切りました` | `/budget` で決めた上限です。`/budget MODEL off` でなくします |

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

コンテナの中のエージェントが書ける場所（`/runs` と `/workspace`）にあるものを、ホストはそのまま信用しません。起動スクリプトは準備したときの SHA-256 と照らし合わせてから実行し、`/runs` の起動用のファイルは読み取り専用にし、リポジトリの中の run の置き場所は成果物だけを見せます。ホストが run のフォルダを読み書きするときは、シンボリックリンクをたどりません（[コンテナの中から変えられないもの](outputs.md#コンテナの中から変えられないもの)）。

同じ秒に複数回起動しても、実行ディレクトリは別々に作成します。バッチ実行・対話実行・再開は `--nodes=1 --ntasks=1` を明示し、同じリポジトリでの同時実行は `.agentrun.lock` で防ぎます。ロック用のファイル記述子は `srun` やコンテナへ渡しません。

投入元ホストの監視処理は、30 秒間隔で Slurm ジョブの終了を確認します。終了済みなのに `srun` が応答しない場合はローカルクライアントを停止して端末とロックを解放します。照会障害や実行中のジョブは終了済みと扱いません。端末復元、セッション確定、一時ホームの削除にも時間制限があります。

GitHub 仲介サービスと相互監査サービスには対話用端末の入出力を渡しません。診断出力はそれぞれ `live/gh_broker.log` と `live/review_service.log` に保存し、補助プロセスの終了通知がシェルのプロンプトに混ざることを防ぎます。GitHub 仲介サービスを強制停止した場合も、終了の回収は有限時間で行います。対話セッションの終了後には、終了コードと実行記録の場所を表示します。

対話セッション内で Ctrl+Z などによって CLI が停止した場合は、計算ノード側の監督処理が停止を検出して続行します。`fg` は不要です。Ctrl+C による現在の応答の中断、終了コード、終了時の端末設定の復元は維持します。

一時ホームの削除は最大 5 回再試行し、NFS の `.nfs*` などによる失敗を `live/home_cleanup.log` に記録します。15 秒の削除制限後も失敗する場合は警告します。Codex の実行中の補助プログラムはコンテナ内 `/tmp/agentrun-codex.*` に置いて終了時に削除し、大きいインストーラの圧縮ファイルは実行ごとのキャッシュ内に置きます。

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
