# de3ffe2 から v1.0.1 に入れ替える

ログインノードで動いている agentrun（コミット `de3ffe2`）を、v1.0.1 に入れ替える手順です。チェックアウトのフォルダはそのままで、中身だけを入れ替えます。

- v1.0.1 で直したことと、変わる動作は [RELEASE_v1.0.1.md](RELEASE_v1.0.1.md) にあります。
- v1.0.2 に入れ替えるときも、手順は同じです（`git checkout v1.0.2`）。v1.0.2 では、加えて対話セッションが既定で tmux の窓で動きます。今までどおり打った端末で動かすなら、入れ替えたあとに `agentrun tmux off` を 1 回実行します（[RELEASE_v1.0.2.md](RELEASE_v1.0.2.md)）。
- v1.0.5 も、手順は同じです（`git checkout v1.0.5`。[RELEASE_v1.0.5.md](RELEASE_v1.0.5.md)）。
- v1.0.4 も、手順は同じです（`git checkout v1.0.4`。[RELEASE_v1.0.4.md](RELEASE_v1.0.4.md)）。
- v1.0.3 も、手順は同じです（`git checkout v1.0.3`）。v1.0.3 で変わるのはグループチャットと監督セッションの Claude の設定だけです（[RELEASE_v1.0.3.md](RELEASE_v1.0.3.md)）。
- de3ffe2 から v1.0.0 までに増えた機能（監督セッション、伝言、グループチャット、拡張、`hold resume` など）も一緒に入ります。一覧は [HANDOVER.md の「最近の大きな変更」](HANDOVER.md#最近の大きな変更) にあります。
- 下の例では、チェックアウトを `~/workspace/my-env`、agentrun のフォルダを `~/workspace/my-env/one-node-slurm-agents-capsule` としています。自分の場所に読み替えてください。

## 目次

- [全体の流れ](#全体の流れ)
- [1. 入れ替える前の確認](#1-入れ替える前の確認)
- [2. 入れ替える](#2-入れ替える)
- [3. 入れ替えた後の確認](#3-入れ替えた後の確認)
- [4. 実機で確かめてほしいこと](#4-実機で確かめてほしいこと)
- [5. 戻し方](#5-戻し方)

## 全体の流れ

1. 動いているものをすべて止め、自動の書き出しを止め、控えを取る。
2. `git pull --ff-only` で入れ替える。
3. 点検し、短いセッションで新しい守りが効いていることを確かめてから、自動の書き出しと確保ジョブを戻す。

いちばん大事なのは、**入れ替えるときに agentrun のジョブとプロセスが 1 つも動いていないこと**です。フォルダ名が同じなので、`git pull` した瞬間に、動いているセッションのフック・スキル・`/opt/agentrun` と、終わるときに呼ぶ後片付けが、新しい版に替わります。古い版と新しい版を混ぜた動きは試していません。

## 1. 入れ替える前の確認

### 1-1. 今の版と、手元の変更を確かめる

```bash
git -C ~/workspace/my-env rev-parse --short HEAD   # de3ffe2 であること
git -C ~/workspace/my-env branch --show-current    # main であること
git -C ~/workspace/my-env status --short           # 管理しているファイルに自分の変更がないこと
```

- `branch --show-current` が何も出さないときは、ブランチから外れた状態（`git checkout de3ffe2` などで止めている）です。このままでは `git pull` が失敗するので、先に `git checkout main` で main に戻します（main が de3ffe2 を指していることを `rev-parse` で確かめ直します）。
- 理由：自分の変更があると `git pull --ff-only` が止まるか、変更が新しい版と混ざります。`secrets/` と `runtime/apptainer/base-system.sif` は git で管理していないので、ここには出ません（出なくて正しいです）。

### 1-2. 自分のジョブが 0 件であること

```bash
squeue -u $USER -t PENDING,RUNNING,SUSPENDED,CONFIGURING,COMPLETING -o '%i %j %T %o'   # 自分のジョブ（開始待ちも含む）
squeue --steps -u $USER                                                              # 自分の step（--overlap で重ねたものも）
```

- 名前で絞らずに、出たジョブと step をすべて見ます。agentrun で起動したものが 1 つもなければ次へ進みます。
- 名前で見分けられるのは、確保ジョブ（`agentrun-hold`）と一括実行（`agentrun-assist-claude` など）だけです。de3ffe2 の対話セッションのジョブには名前を付けていないので、名前は `bash` になります。コマンドの欄（`%o`）も手がかりにして、agentrun の対話セッションが残っていないか確かめます。
- agentrun のものが残っていれば、終わるのを待つか止めます。
- 確保ジョブは、中のセッションを終えてから `agentrun hold stop` で解放します。
- 理由：
  - 動いているセッションの中身が途中から新しい版に替わり、終わるときの後片付け（会話の保存、認証の入った `home/` の削除）が新旧混ざって動きます。
  - 待ち行列のバッチは、古い起動スクリプトと新しい部品の組み合わせで始まります。
  - de3ffe2 の確保ジョブは古いディスパッチャのまま動き続けます。v1.0.1 の守り（投入の署名）が効かず、中の対話セッションは `hold resume` の候補にも出ません。de3ffe2 で起動した対話の step には名前がないので、`hold cancel` でも止められません。
  - de3ffe2 の `agentrun ps` は実行中のジョブしか見ないので、`squeue` で開始待ちも含めて確かめます。
  - ログインノードが落ちて残った対話セッションのジョブは、次の 1-3 の `pgrep` では見つかりません。ここで確かめます。

### 1-3. 各ログインノードで、agentrun のプロセスがないこと

使うログインノードのそれぞれで実行します。

```bash
pgrep -u "$USER" -af 'one-node-slurm-agents-capsule|\.local/bin/agentrun'   # 何も出ないこと
grep -l '"watching"' ~/.agentrun/history/jobs/*.json 2>/dev/null  # 何も出ないこと（下の注意も）
```

- `pgrep -u "$USER"` で自分のプロセスだけを見ます（付けないと、ほかの人の agentrun も出ます）。
- agentrun や `agentrun wizard` を開いたままの端末・tmux の窓も閉じます。
- 理由：一括実行の回収プロセス（`history.py watch`）は、ジョブが終わったあとも会話の保存のために残ります。開いたままの wizard は古い版をメモリに持っているので、入れ替えたあとにそこから起動すると、新旧が混ざったセッションになります。
- 回収プロセスが残っていて、もうジョブがないなら、止めてかまいません。入れ替えたあとに `agentrun history --watch RUN_ID` でやり直せます。
- 回収プロセスが途中で落ちると、`"watching"` の記録だけが残り、`grep` はいつまでも空になりません。`pgrep` が何も出さず、1-2 で agentrun のジョブも残っていなければ、この記録は残っていてかまいません。入れ替えたあとに、その run を `agentrun history --watch RUN_ID` で回収し直します。

### 1-4. 会話履歴の自動書き出しを止める

```bash
agentrun history schedule                 # 今の設定（書き出し先と時刻）を控える
crontab -l > ~/crontab.before-v1.0.1      # crontab の控え
agentrun history schedule --off           # 止める
```

- 理由：crontab の行は、チェックアウトの中のスクリプトをパスで呼びます。止めないと、入れ替えた夜に、新しい版の書き出しが確かめる前に Vault に入ります。

### 1-5. 控えを取る

```bash
cp -a ~/.agentrun ~/.agentrun.before-v1.0.1
cp -a ~/workspace/my-env/one-node-slurm-agents-capsule/secrets ~/secrets.before-v1.0.1
chmod 700 ~/.agentrun.before-v1.0.1 ~/secrets.before-v1.0.1
```

Obsidian への書き出し先のフォルダ（`.agentrun-export.json` を含む）も、丸ごと写しておきます。

- 理由：`~/.agentrun` には認証、会話履歴の DB、設定、テンプレートがあります。`secrets/` は git で管理していないので、消すと戻せません。書き出し先の写しは、あとでノートを比べる元にもなります。入れ替えでこれらを書き換えることはありませんが、念のためです。

### 1-6. 計算ノードの python3 を確かめる

```bash
srun -p <パーティション> -N1 -n1 -t 5 bash -lc 'command -v python3; python3 -V; command -v sha256sum flock timeout; echo $PATH; ls -d ~/.agentrun'
sbatch -p <パーティション> -t 5 --wrap 'command -v python3; python3 -V'   # 結果は slurm-<ジョブID>.out
```

- **3.7 以上**であること。監督セッションとグループチャットを使うなら **3.9 以上**です。
- `python3` という名前のものが 3.7 以上である必要があります。`python3.9` などが別にあっても、セッションはそれを使いません。
- `sha256sum`・`flock`・`timeout` の 3 つのパスが出ること。v1.0.1 は、起動スクリプトの照合（`run_checked.sh`）で、計算ノードの `sha256sum` を新しく使います。
- 理由：v1.0.1 は、コンテナを起動する前に、計算ノードのホスト側の `python3` で run の置き場所を隠す準備（`run_views.py`）をします。古いと、どのセッションも「計算ノードの python3 が古いか見つからないので、起動しません」で止まります。de3ffe2 では、ここで `python3` をほとんど使っていませんでした。
- 足りないときは、計算ノードからも見える新しい `python3` が `PATH` の先頭に来るようにします（`~/.bashrc` に `module load …` や `export PATH=…` を書く）。`srun` も `sbatch` も、ふつうはログインノードの `PATH` を引き継ぎます。
- `ls -d ~/.agentrun` が見つからないときは、計算ノードとホームを共有していません。そのときは「[残る制約](RELEASE_v1.0.1.md#残る制約)」の run の置き場所の項を読んでください。

### 1-7. run の多いリポジトリを控える

```bash
ls -1 <リポジトリ>/.agent-runs | grep -vc '^\.'
```

- いちばん多いリポジトリを、あとで起動の時間を測る対象として控えます。
- 理由：v1.0.1 は起動のたびに、リポジトリの中の run ごとに 1 本の読み取り専用のマウントを足します。run が数百あると、起動が遅くなる心配があります（実機では未確認）。

## 2. 入れ替える

```bash
cd ~/workspace/my-env
git pull --ff-only                           # main（= v1.0.1）にする
git log -1 --oneline                         # v1.0.1 になったことを確かめる
```

タグで指定したいときは `git fetch --tags && git checkout v1.0.1` でもかまいません（ブランチから外れた状態になるので、あとで `git checkout main` に戻します）。

- **`install.sh` は要りません**。フォルダ名が同じなので、`~/.local/bin/agentrun` と Bash 補完のリンクはそのまま使えます。`install.sh` 自体も de3ffe2 から変わっていません（実行しても、同じリンクを張り直すだけです）。
- **イメージの作り直しも要りません**。イメージの定義（`base-system.def`）は de3ffe2 から変わっていません。
- このあとの作業は、新しく開いた端末で行います（古い版を読み込んだ端末を使わないため）。

## 3. 入れ替えた後の確認

### 3-1. 点検する

```bash
agentrun validate
agentrun doctor --agent claude      # codex・antigravity も使うなら同じように
```

- `[FAIL]` がないこと。
- 理由：フックの定義と生成物が揃っていること、認証・イメージ・秘密情報ファイルが前と同じに見えていることを確かめます。

### 3-2. サブフォルダの `.agent-runs` を記録に足す

de3ffe2 が、リポジトリのサブフォルダ（`repo/sub` で agentrun を実行したときなど）に作った `.agent-runs` があれば、記録に足します。

```bash
find <作業領域> -type d -name .agent-runs -prune -exec realpath {} \; | grep -v '[,:]' | sort -u >> ~/.agentrun/runs-folders
chmod 600 ~/.agentrun/runs-folders
```

- 理由：v1.0.1 がコンテナから隠すのは、その run の置き場所、リポジトリ直下の `.agent-runs`、`~/.agentrun/runs-folders` に記録した置き場所です。記録は v1.0.1 で起動したときに増えるので、de3ffe2 がサブフォルダに作ったものは、そのままでは隠れません。そこには古い run の `home/`（認証の写しが残っていることがある）や `.sessions/` があります。
- 「,」「:」を含むパスは記録できません（Apptainer に渡せないため）。そうした場所の `.agent-runs` は、名前を変えるか、そのリポジトリでセッションを使わないでください。

### 3-3. 起動計画を見る

いつも使うリポジトリで実行します。

```bash
agentrun dry-run assist --show-mounts
```

- Apptainer のスクリプトの部分に、`python3` の版の確かめと `run_views.py` の行があることを見ます。
- `bind_mounts:` の一覧には、`/runs` の読み取り専用の重ねと、run の置き場所の眺めは出ません。どちらも計算ノードで起動する直前に決まるためです。効いているかどうかは 3-4 で確かめます。
- 理由：新しい起動の形になっていることを、何も起動せずに確かめられます。

### 3-4. 短い対話セッションで、新しい守りを確かめる

run の少ないリポジトリで、対話セッションを 1 つ起動します。

```bash
agentrun assist --agent claude --partition <パーティション>
```

エージェントに次のコマンドを順に実行させます。Claude Code の入力欄で先頭に `!` を付けて自分で打ってよいのは、`ls` と `touch` の行だけです。`!` で打ったコマンドはエージェントのツール呼び出しではないので、ガードのフックが動きません。`python -m pip list` の行は、必ずエージェントに実行させてください。

| コマンド | 期待する結果 | 理由 |
| --- | --- | --- |
| `ls -a /workspace/.agent-runs` | run の名前だけが並び、`latest`・`.sessions`・`.hold` がない | ほかの run の置き場所が隠れている |
| `ls /workspace/.agent-runs/<前の run の名前>` | `artifacts` だけ | 前の run は成果物だけが見える |
| `touch /runs/launch.json` | 失敗する（Read-only file system） | ホストが信用する起動用のファイルを書き換えられない |
| `touch /runs/artifacts/check && rm /runs/artifacts/check` | 成功する | 成果物の置き場所には今までどおり書ける |
| `python -m pip list` | ガードのフックに止められる | 新しいガードが効いている（`uv pip list` は通る） |

`/exit` で終えたら、ログインノードで後片付けを確かめます。

```bash
ls -d <その run>/home <その run>/.runs-view   # どちらも「ありません」と出ること
cat <その run>/live/home_cleanup.log          # エラーがないこと
```

- 理由：認証の入った `home/` と、置き場所を隠すために作った `.runs-view/` が、終わったあとに残らないことを確かめます。

### 3-5. 一括実行を 1 本流す

```bash
agentrun assist --submit --agent claude --partition <パーティション> --repo <小さいリポジトリ> "README.md を読んで、3 行の要約を report.md に書いて"
```

終わったら、`<run>/live/status.json` と `<run>/live/exit_code.txt` があり、`<run>/home` がないことを確かめます。

- 理由：一括実行のスクリプトは、照合（`run_checked.sh`）を通して動くようになりました。最後まで流れることを確かめます。

### 3-6. Vault の外に書き出して、ノートを比べる

```bash
mkdir -p /tmp/$USER-export-check
agentrun history export-md /tmp/$USER-export-check
diff <(ls <今の書き出し先>) <(ls /tmp/$USER-export-check)   # ファイル名の一覧
diff -r <今の書き出し先> /tmp/$USER-export-check | less       # 中身（.agentrun-export.json の差は気にしない）
```

- 比べるのは、ファイル名、frontmatter の `date`・`title`・`session_id`・`agent`・`project`・`host`、本文の「## アーカイブの注記」です。
- 差がなければ次へ進みます。差があれば、Vault 側のエージェントに先に知らせます（[HANDOVER.md の取り決め](HANDOVER.md#obsidian-の-vault-との取り決め)）。
- 理由：ノートの形（FORMAT=8）は変わっていませんが、ノートの元を作る会話の読み取りは変わっています（壊れた行を除いて保存する、など）。Vault に入る前に確かめます。

### 3-7. 自動書き出しを戻す

```bash
agentrun history schedule <書き出し先> --at <1-4 で控えた時刻>
agentrun history schedule                      # 戻ったことを確かめる
```

- 理由：3-6 で確かめるまで止めていたものを戻します。

### 3-8. 確保ジョブを作り直す

```bash
agentrun hold start --partition <パーティション>
agentrun assist --agent claude                   # 確保ジョブの中で対話セッションを 1 つ
```

対話セッションは、その端末で前面に動き続けます。次のコマンドは、別の端末（tmux の別の窓など）で実行します。

```bash
squeue --steps -u $USER -o '%i|%j'               # agentrun-<run 名> の step があること
agentrun assist --submit --repo <小さいリポジトリ> "pwd を report.md に書いて"   # 確保ジョブの中で一括実行を 1 つ
agentrun hold status                             # 「受け付けられませんでした」がないこと
```

一括実行の `--repo` には、対話セッションとは別のリポジトリを指定します。同じリポジトリでは同時に 1 つのセッションしか動かせないので、ロックで止まります。

確保ジョブのフォルダ（`hold status` に出ます）の `hold.out` に、「鍵が届いていません」「受け付けませんでした」が出ていないことも見ます。

- 理由：v1.0.1 の確保ジョブは、一括実行の投入に署名します。署名を確かめる鍵は、`sbatch` の環境変数（なければ計算ノードから見えるホーム）でディスパッチャに届きます。サイトの設定で届かないと、確保ジョブの中の一括実行が始まりません（対話セッションは動きます）。

### 3-9. 前の会話を再開する

```bash
agentrun resume --list
agentrun resume RUN_ID --preview   # 先に中身を見る
agentrun resume RUN_ID
```

- de3ffe2 で作った run のうち、既定から外れた設定（追加の `--bind`、FUSE、別のリポジトリ、既定以外の秘密情報ファイルなど）を持つものは、警告が出て確認が 1 回増えます。「別のリポジトリ」には、起動したフォルダ（`.agent-runs` のある場所）と違うリポジトリを `--repo` で指定した run も含みます。別の場所から `--repo /path/to/proj` で起動した run は、すべて確認が 1 回増えます。表示されたマウントや秘密情報ファイルを読んでから答えてください。
- 確保ジョブや `--overlap` で動いていた run は、CPU・GPU・パーティションを引き継ぎません。必要なら `--cpus`・`--gpus`・`--partition` を付けます。
- 理由：de3ffe2 の run の設定は、コンテナから書けた場所に保存されていたので、agentrun が保存したときのままだと確かめられないためです。

### 3-10. 残った一時ホームを片付ける

```bash
ls -d <リポジトリ>/.agent-runs/*/home 2>/dev/null
```

- 終わった run に `home/` が残っていたら、`agentrun history RUN_ID` で会話を保存し直してから、その `home/` を消します。
- 理由：de3ffe2 では、後片付けの前に止まった一括実行の `home/`（認証ファイルの写し）が残ることがありました。v1.0.1 はこれから止まるものは消しますが、前から残っているものは消しません。

## 4. 実機で確かめてほしいこと

疑似クラスタ（Docker）では確かめましたが、実際のクラスタでは確かめていないものです。結果がおかしければ、開発担当に知らせてください。

| 項目 | 確かめ方 | おかしいとき |
| --- | --- | --- |
| 計算ノードの python3 | 1-6 のコマンドを `srun`・`sbatch` の両方で。確保ジョブの中の step でも `srun --jobid=<確保ジョブ> --overlap -n1 python3 -V` | 3.7 未満なら、計算ノードに渡る `PATH` に新しい `python3` を入れる |
| 確保ジョブの鍵が届くか | 3-8 のとおり、確保ジョブに一括実行を 1 つ投入して `hold.out` と `hold status` を見る | 鍵が届かないなら、サイトが `sbatch` の環境の引き継ぎを制限していないか確かめる。ホームを計算ノードと共有していれば、そちらからも読む |
| ホームの共有 | `srun -p <パーティション> -t 5 ls ~/.agentrun` | 見えないなら、`~/.agentrun/runs-folders` に記録した置き場所は隠れない。確保ジョブのフォルダはリポジトリ直下の `.agent-runs/.hold`（既定）かリポジトリの外に置く |
| ログインノードと計算ノードのパス | ログインノードの `cd <リポジトリ>; pwd -P` と、`srun -p <パーティション> -t 5 bash -c 'cd <リポジトリ>; pwd -P'` が同じパスを出すか。3-4 の `ls -a /workspace/.agent-runs` で `latest`・`.sessions` が見えないことが、隠れていることの確かめになる | 3-4 で `latest`・`.sessions` が見えるなら、置き場所が隠れていない。そのリポジトリで信用できない文書を読ませず、知らせる（パスが違っても、置き場所は `/workspace` と同じパスから探すので隠れるはず。違うパスが出たことも知らせてほしい） |
| 読み取り専用の重ねと、置き場所の眺め | 3-4 の表を実行し、計算ノードで `apptainer --version` と、setuid 版かどうか（`ls -l $(dirname $(command -v apptainer))/../libexec/apptainer/bin/starter-suid`）を控える。NFS の `root_squash` の上でも同じか | `touch /runs/launch.json` が通る、`artifacts` が読めない、などがあれば、Apptainer の版と NFS の設定を添えて知らせる |
| run の多いリポジトリ | 1-7 で控えたリポジトリで対話セッションを起動し、起動までの秒数と、コンテナの中の `wc -l /proc/self/mountinfo` を見る | 遅すぎる・起動しないなら、`live/stderr.log` を見る。古い run は会話を保存してから整理する（`.sessions/` は再開に要るので残す） |
| 確保ジョブが終わったときの再開 | 確保ジョブの中で対話セッションを 2 つ（別のリポジトリで）起動し、`scancel <確保ジョブ>` で終える。各 run の `live/exit_code.txt` と、確保ジョブのフォルダの `sessions_at_end.json` を見てから `agentrun hold resume` | 2 つとも再開の候補に出ないなら知らせる（疑似クラスタでは終了コードは 143） |
| 伝言の届く速さ | 対話セッションに `agentrun send RUN "1+1 を答えて"` を送り、入力しないで待って、届くまでの秒数を測る。`mount \| grep nfs` で `acdirmax` なども見る | 1〜2 分を大きく超えるなら、NFS のキャッシュを疑う |
| 伝言のノートでの見え方 | 伝言を受けたセッションを保存して `export-md` し、ノートを見る | 伝言は「ユーザー」の発言として出る（既知）。それ以外の崩れがあれば知らせる |
| 後片付け | 3-4・3-5 のあと、`scancel` で止めたセッションのあとにも、`<run>/home` と `<run>/.runs-view` が消えていること | `live/home_cleanup.log` を添えて知らせる |

ほかに、確保ジョブの step から GPU が見えるかなど、前から残っている確認項目は [HANDOVER.md の「最初に確かめること」](HANDOVER.md#最初に確かめること) にあります。

## 5. 戻し方

v1.0.1 で困ったときは、de3ffe2 に戻せます。

1. **動いているものを止める**：1-2・1-3 と同じことを確かめます。とくに、v1.0.1 で作った確保ジョブは `agentrun hold stop` で解放し、待ち行列の一括実行も残さないでください。
   - 理由：v1.0.1 の確保ジョブのスクリプトは `hold.py dispatch … --signed` を呼びますが、de3ffe2 の `hold.py` はこれを知らないので、待っていた確保ジョブは始まった瞬間に終わります。de3ffe2 からの投入は署名がないので、動いている v1.0.1 の確保ジョブは受け付けません。v1.0.1 で投入した一括実行は `run_checked.sh` を呼びますが、de3ffe2 にはこのファイルがありません。
2. **自動の書き出しを止める**：`agentrun history schedule --off`。
3. **戻す**：

   ```bash
   cd ~/workspace/my-env
   git checkout de3ffe2      # もう一度 v1.0.1 にするときは git checkout main
   ```

   `install.sh` もイメージの作り直しも要りません（どちらも同じものです）。
4. **自動の書き出しを戻す**：`agentrun history schedule <書き出し先> --at <時刻>`。

`~/.agentrun` に v1.0.1（と v1.0.0）が作ったものは、消さずに残してかまいません。de3ffe2 はどれも読まないので、動きに影響しません。もう一度 v1.0.1 にするときに、そのまま使えます。

| v1.0.1・v1.0.0 が作るもの | 中身 |
| --- | --- |
| `~/.agentrun/launch-digests` | 起動設定（`launch.json`）の SHA-256。v1.0.1 に戻ったとき、再開の確認を増やさずに済む |
| `~/.agentrun/runs-folders` | 使った run の置き場所 |
| `~/.agentrun/auth-delivered/` | 起動時に渡した認証ファイルの SHA-256 |
| `~/.agentrun/hold-keys/`、`hold-resume/`、`hold-folders.txt` | 確保ジョブの鍵、`hold resume` の作業場所、確保ジョブのフォルダの一覧 |
| `~/.agentrun/shared.json`、`extensions.json` | 共有フォルダと拡張の登録（v1.0.0 から） |

v1.0.1 で作った run も、ふつうの run なら de3ffe2 で再開できます（`launch.json` の形は同じです）。監督セッション、拡張、グループチャットは de3ffe2 にない機能なので、それを使った run は同じようには続けられません。

戻すと、v1.0.1 で直した問題（コンテナから `.agent-runs` が見える、など）も戻ります。戻している間は、信用できない文書やリポジトリをエージェントに読ませないでください。
