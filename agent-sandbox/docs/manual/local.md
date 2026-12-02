# Slurm のないマシンで使う（ローカル版）

家の WSL のように Slurm のない 1 台のマシンで、agentrun をそのまま使う方法です。コンテナの中のエージェントから見えるもの（`/workspace`・`/runs`、フック、共通の指示、伝言、相互監査、会話履歴）は Slurm 版と同じで、コンテナを起動するところだけが変わります。

[← 目次](../USER_MANUAL.md) ・ [準備する](setup.md) ・ [セッションを起動する](sessions.md)

## この章の内容

- [ローカル版になる条件](#ローカル版になる条件)
- [準備](#準備)
- [Slurm 版との違い](#slurm-版との違い)
- [実行中のセッションを見る・止める](#実行中のセッションを見る止める)
- [GPU を使う](#gpu-を使う)
- [困ったとき](#困ったとき)

<a id="backend"></a>

## ローカル版になる条件

agentrun は、起動のたびに「起動方法（backend）」を次の順で決めます。

1. 環境変数 `AGENTRUN_BACKEND`（`local`・`slurm`・`auto`）
2. このマシンの設定（`agentrun backend local` などで保存。`~/.agentrun/backend.json` にホスト名ごとに入る）
3. 自動：`sbatch` があれば Slurm 版、なければローカル版

```bash
agentrun backend          # 今の起動方法と、そう決まった理由
agentrun backend local    # このマシンはローカル版に固定
agentrun backend slurm    # Slurm 版に固定
agentrun backend auto     # 固定をやめる（自動に戻す）
```

クラスタには `sbatch` があるので、何も設定しなければ今までどおり Slurm 版です。ホームを複数のマシンで共有していても、設定はマシン（ホスト名）ごとに分かれます。

## 準備

[準備する](setup.md)の章と同じ流れです。違うのは次の点です。

1. **Apptainer を入れる**：`apt` の apptainer パッケージ、または公式の非特権版（`install-unprivileged.sh`。sudo 不要）。WSL2 でも動きます。
2. **イメージを作る**：`runtime/apptainer/build-images.sh --run` を、そのマシンでそのまま実行します（ローカル版では Slurm のジョブの中でなくても作れます）。
   - ユーザーが `/etc/subuid` に載っているマシン（Ubuntu の普通の設定）では、root なしで作るのに `newuidmap` が要ります。`sudo apt install uidmap` で入ります。`agentrun doctor` が足りないときに知らせます。
   - CUDA 入りの大きなイメージなので、作るのに時間とディスク（数十 GB の作業領域）が要ります。`/tmp` が小さいときは `APPTAINER_TMPDIR` で作業場所を変えてください。
3. **点検する**：`agentrun doctor --agent claude`。ローカル版では `apptainer`・`jq`・`python3`・`setsid`・`flock` と、ユーザー名前空間を確かめます（Slurm の命令は確かめません）。

## Slurm 版との違い

| 項目 | ローカル版 |
| --- | --- |
| 対話（`agentrun assist`） | このマシンでコンテナを起動します。端末は `srun --pty` と同じく、コンテナ専用の端末を中継します（Ctrl+C・Ctrl+Z・画面の大きさはそのまま CLI に届きます） |
| バッチ（`--submit`） | このマシンで、端末から切り離して動かします。端末を閉じても続き、終わると会話を保存します。出力は Slurm 版と同じ `live/slurm.out`・`live/slurm.err`（`agentrun logs` で読めます） |
| `--mem`・`--cpus`・`--time` | 受け付けて記録しますが、上限はかけません（エージェントへの起動の指示にもそう書きます）。値の形は Slurm 版と同じく確かめ、形が違えば起動前に止まります（[主なオプション](commands.md#主なオプション)） |
| `--partition` | 使いません（テンプレートや再開で渡されても止めずに記録だけします）。ただし値の形は確かめ、英数字と `_ . , -` 以外の文字があれば起動前に止まります（再開も同じ） |
| `--gpus N` | N が 1 以上なら GPU を見せます（[GPU を使う](#gpu-を使う)） |
| 確保ジョブ（`agentrun hold`）・`--overlap` | ありません。このマシンでは、セッションをいくつでも並べて起動できます |
| 再開（`agentrun resume`）・テンプレート | 同じです。Slurm 版で作った run やテンプレートも、ローカル版で使えます |
| これまでホストで直接使った会話 | `agentrun resume --host` で、ホストと同期したまま続けられます（[ホストで直接使った会話を続ける](sessions.md#host-conversations)） |
| 監督セッション | 共有フォルダを設定していなければ `~/.agentrun/shared` を使います（設定なしで使えます。`agentrun shared set` で変えられます） |
| [グループチャット](overseer.md#group-chat) | 確保ジョブを使わず、このマシンで 3 つのセッションと司会を動かします |
| wizard | 「どこで起動しますか？」とパーティション、資源の上限を尋ねません |
| 会話履歴・伝言・相互監査・拡張 | 同じです |

## 実行中のセッションを見る・止める

```bash
agentrun ps              # このマシンで動いているセッション（対話・バッチ）
agentrun stop RUN_ID     # 1 つ止める（SIGTERM。30 秒たっても残るプロセスは SIGKILL）
```

- 動いているかどうかは、run の `live/local_job.json`（ホスト名・起動 ID・pid・開始時刻）で判断します。マシンを再起動したあとや、プロセスが落ちたあとでも、終わったものを「実行中」と取り違えません。
- `agentrun stop` は Slurm 版でも使えます（確保ジョブの中のセッションを止める `agentrun hold cancel` と同じ）。
- ローカル版で起動した run は、ローカル版のやり方で止めます（いま Slurm 版のマシンにいても同じです。別のマシンで動いている run は、そのマシンで止めてください）。

## GPU を使う

`--gpus 1` などで GPU を見せます（`apptainer --nv`）。WSL では、GPU の装置（`/dev/dxg`）と、Windows 側のドライバーのライブラリ（`/usr/lib/wsl/lib`）もコンテナに渡し、ライブラリの検索先に加えます。

- `agentrun doctor --gpus 1` で `nvidia-smi` があるかを確かめます。
- WSL での GPU は、GPU のあるマシンでの確認がまだです。動かないときは、コンテナの中で `nvidia-smi` と `ls /usr/lib/wsl/lib` の結果を見てください。

## 困ったとき

- **起動すると `user namespace` のエラーが出る**：ユーザー名前空間が使えません。Ubuntu 24.04 以降では AppArmor が制限していることがあります（`agentrun doctor` が知らせます）。
- **イメージを作れない（`newuidmap was not found`）**：`sudo apt install uidmap`。
- **バッチが動いているのか分からない**：`agentrun ps`、`agentrun logs --follow`。止まったバッチの会話は、終わったときに自動で保存します。保存が漏れたときは `agentrun history RUN_ID` で保存し直せます。
- **Slurm 版に戻したい**：`agentrun backend slurm`、またはその起動だけ `AGENTRUN_BACKEND=slurm agentrun …`。

設計は [LOCAL_BACKEND_DESIGN.md](../LOCAL_BACKEND_DESIGN.md) にあります。

---

[← 目次](../USER_MANUAL.md)
