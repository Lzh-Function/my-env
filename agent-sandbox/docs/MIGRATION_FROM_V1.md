# v1.0.0 からの乗り換え

タグ `v1.0.0`（フォルダ名 `one-node-slurm-agents-capsule`）を `./install.sh --apply` で入れて使っている人が、この版（フォルダ名 `agent-sandbox`）に乗り換える手順です。

**結論**：乗り換えは `git pull` と、スクリプト 1 本（`agent-sandbox/tools/migrate-from-v1.sh`）だけです。保存した会話・設定・テンプレート・認証・拡張の登録はそのまま使え、クラスタでは今までどおり Slurm で起動します。

## 目次

- [何が変わるか](#何が変わるか)
- [変わらないもの](#変わらないもの)
- [乗り換える前に](#乗り換える前に)
- [手順](#手順)
- [確かめる](#確かめる)
- [そのままで動く理由（旧パスのリンク）](#そのままで動く理由旧パスのリンク)
- [注意が要ること](#注意が要ること)
- [元に戻す](#元に戻す)
- [家の WSL など、Slurm のないマシンで新しく使う](#家の-wsl-などslurm-のないマシンで新しく使う)

## 何が変わるか

| 項目 | v1.0.0 | この版 |
| --- | --- | --- |
| フォルダ名 | `my-env/one-node-slurm-agents-capsule` | `my-env/agent-sandbox`（旧名は新しいフォルダへのリンクとして残す） |
| 起動方法 | Slurm だけ | Slurm 版とローカル版（Slurm のないマシンで直接起動）。`sbatch` があれば自動で Slurm 版 |
| 新しいコマンド | ― | `agentrun backend`（起動方法を見る・決める）、`agentrun stop RUN`（セッションを 1 つ止める） |
| コードの置き場所 | `runtime/agentrun/` にすべて | `runtime/agentrun/`（共通部分。入口 `agentrun` と `lib/*.sh`）と `runtime/backends/slurm/`・`runtime/backends/local/`（起動方法ごとの部分） |
| `hold.py`・`overlap.py`・`interactive-runner.py` | `runtime/agentrun/` | `runtime/backends/slurm/`（元の場所には入口を残す） |
| 共通の指示（`common/AGENTS.md`） | 「Slurm の計算ノードで動いている」 | Slurm 版とローカル版の両方を書いた文（Slurm 版での意味は同じ） |
| 起動の記録 | ― | `capsule.yaml` に `backend: slurm` の行が増える。ローカル版の run には `live/local_job.json` ができる |

Slurm 版の動き（`srun`・`sbatch`・確保ジョブ・`--overlap`・wizard の質問・`dry-run` の表示）は v1.0.0 と同じです。

## 変わらないもの

| もの | 場所 |
| --- | --- |
| 認証 | `~/.agentrun/auth/` |
| 会話履歴 | `~/.agentrun/history/`（`AGENTRUN_HISTORY_DIR`）。Obsidian などへの書き出しのノートの形（frontmatter）も同じ |
| テンプレート・wizard の前回値・拡張の登録・共有フォルダの設定 | `~/.agentrun/templates/`・`wizard-last`・`extensions.json`・`shared.json` |
| 各プロジェクトの run | 各プロジェクトの `.agent-runs/`（`.sessions/` の会話を含む）。再開もそのまま |
| 共有フォルダ | `agentrun shared` で設定したフォルダ（監督セッション・グループチャット） |
| 環境変数 | `AGENTRUN_SLURM_PARTITION`・`AGENTRUN_SECRETS_FILE` など v1.0.0 のものはすべて同じ意味 |
| 秘密情報・イメージ・追加したスキル | フォルダごと新しい名前へ移す（乗り換えのスクリプトが行う） |

## 乗り換える前に

乗り換えの間は、旧フォルダのプログラムが動いていないことが必要です（スクリプトも確かめ、動いていれば止まります）。

```bash
agentrun ps              # 実行中のセッションがないこと
agentrun hold status     # 確保ジョブがないこと（あれば、使い終わってから agentrun hold stop）
```

- 実行中のセッション、確保ジョブ、確保ジョブの待ち行列に入れたバッチ、ログインノードで会話を回収しているプロセスがあれば、終わるのを待ちます。
- `git status` で、`one-node-slurm-agents-capsule` の中に自分で書き換えた管理対象のファイルがないかを見ます（あれば、コミットするか `git stash` で退避します）。`secrets/.env` などの管理外のファイルは、スクリプトが移すので、そのままで構いません。

## 手順

```bash
cd ~/workspace/my-env            # my-env の場所
git pull                         # 新しい版を取り込む（main に入る前に試すなら: git fetch && git checkout local-backend）
agent-sandbox/tools/migrate-from-v1.sh --dry-run   # 何をするかだけ表示
agent-sandbox/tools/migrate-from-v1.sh             # 確認のうえ実行（--yes で確認を省く）
```

`git pull` のあと、旧フォルダ `one-node-slurm-agents-capsule` には、git が管理していない自分のファイルだけが残っています。スクリプトは次のことをします。

1. 旧フォルダのプログラムが動いていないか、確保ジョブが残っていないかを確かめる。
2. 旧フォルダに残っているファイルを、同じ相対パスで新しいフォルダへ移す。たとえば次のものです。
   - `secrets/.env`・`secrets/gh.env`
   - `runtime/apptainer/base-system.sif`（作ったイメージ。作り直しは要りません）
   - `common/skills/<追加したスキル>`
   - `agents/*` に置いた自分用の設定（`config.assist.toml` など）
   - 旧フォルダの中で起動した run（`.agent-runs/`）
   - 新しいフォルダに同じ名前で別の内容のファイルがあるときは、何も移さずに止まり、そのファイルを示します。
3. 空になった旧フォルダを消し、`one-node-slurm-agents-capsule` を `agent-sandbox` への相対リンクとして作る。
4. `~/.local/bin/agentrun` が旧パスを指していれば、`install.sh --apply` で新しいフォルダを指すように登録し直す（Bash の補完も同じ）。

何度実行しても構いません。済んでいれば「乗り換え済み」と表示して終わります。

## 確かめる

```bash
agentrun backend                 # 「Slurm（srun・sbatch で計算ノードに起動）」になっていること
agentrun doctor --agent claude   # [FAIL] がないこと（v1.0.0 で出ていたものは同じに出ます）
agentrun validate
agentrun resume --list           # 前の会話が並ぶこと（作業していたプロジェクトで）
agentrun extension list          # 登録した拡張が「使えません」になっていないこと
agentrun wizard                  # いつものメニューが出ること
```

新しく開いた端末で `agentrun` の Tab 補完が効くことも確かめます（今の端末では `source agent-sandbox/runtime/agentrun/agentrun.bash`）。

## そのままで動く理由（旧パスのリンク）

v1.0.0 は、いくつかのファイルに旧フォルダの絶対パスを書き込んでいます。旧名を新しいフォルダへのリンクとして残すので、これらは書き換えなくても動きます。

| 旧パスを書き込んだもの | 例 |
| --- | --- |
| run の `launch.json` | 秘密情報ファイル（`…/one-node-slurm-agents-capsule/secrets/.env`）。再開でこのパスを読む |
| run の `apptainer_exec.sh`・`submit.sbatch` | 準備だけした run を、あとで手で投入するとき |
| 確保ジョブの `hold.sbatch` | `runtime/agentrun/hold.py dispatch`（入口を残してある） |
| crontab の会話履歴の書き出し | `runtime/agentrun/history_schedule.py` |
| `~/.local/bin/agentrun` | スクリプトが登録し直すが、そのままでもリンクを通して動く |
| 拡張の登録（`~/.agentrun/extensions.json`） | `agent-procwatch`・`agent-groupchat` は場所が変わらないので影響なし |

計算ノードからも、`my-env` は同じパスで見えている必要があります（v1.0.0 と同じ）。リンクは相対リンクなので、共有ファイルシステムの上でもそのまま使えます。

crontab の行を新しいパスにしたいときは、`agentrun history schedule <書き出し先>` をもう一度実行します（スクリプトが、旧パスの行があれば知らせます）。

## 注意が要ること

- **フォルダの中で起動した run**：`one-node-slurm-agents-capsule` の中の `.agent-runs`（agentrun を開発していた人だけ）は、会話履歴の保存先の名前がフォルダの場所から作られるため、移したあとで書き出し直すと、Obsidian などに別のノートとしてもう 1 つできます。今あるノートはそのまま使えます。ふつうのプロジェクト（自分のリポジトリの `.agent-runs`）は影響を受けません。
- **共通の指示の文が変わった**：エージェントへの共通の指示の「実行の境界」の文が、Slurm 版とローカル版の両方を書いた形になりました。Slurm 版での指示の中身（Slurm のジョブを投入しない、`srun` で包まない）は同じです。
- **`agentrun ps` などの部品の場所**：自分でスクリプトから `runtime/agentrun/hold.py`・`overlap.py` を import・実行していても動きます（入口を残してあります）。新しく書くときは `runtime/backends/slurm/` を使ってください。

## 元に戻す

```bash
cd ~/workspace/my-env
rm one-node-slurm-agents-capsule                  # 旧名のリンクを消す
git checkout v1.0.0                               # v1.0.0 に戻す（agent-sandbox が one-node-slurm-agents-capsule に戻る）
# agent-sandbox に残った自分のファイル（secrets、イメージ、追加したスキル）を戻す
mv agent-sandbox/secrets/.env agent-sandbox/secrets/gh.env one-node-slurm-agents-capsule/secrets/
mv agent-sandbox/runtime/apptainer/base-system.sif one-node-slurm-agents-capsule/runtime/apptainer/
one-node-slurm-agents-capsule/install.sh --apply
```

戻したあとに `agent-sandbox` に残ったものがあれば、`git status --ignored agent-sandbox` で確かめてから移してください。この版で作った `~/.agentrun/backend.json` は v1.0.0 では読まないので、残しても構いません。

## 家の WSL など、Slurm のないマシンで新しく使う

乗り換えではなく新しく入れる場合は、[利用マニュアル](USER_MANUAL.md)の「はじめての方へ」と、[ローカル版](manual/local.md)の章を見てください。`sbatch` のないマシンでは、何も設定しなくてもローカル版になります。
