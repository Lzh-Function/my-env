# agent-groupchat

agentrun の拡張です。あなたと Claude Code・Codex・Antigravity の 4 者で話すグループチャットを、監督セッションとして動かします。

あなたが発言すると、代表のモデルが最初に答え、ほかの 2 つのモデルと順番に話し合い、最後に代表が結論を返します。やり取りはすべて画面に流れるので、横から眺めたり、途中で口を挟んだりできます。

各モデルは普段どおりの対話画面（監督セッション）で動きます。発言は agentrun の[伝言](../one-node-slurm-agents-capsule/docs/manual/overseer.md#messages)の仕組みで入力欄に届けるので、各社のサブスクリプションの枠をそのまま使います。API キーは要りません。

## 導入

```bash
agentrun extension add ~/workspace/my-env/agent-groupchat   # 登録（外すときは agentrun extension remove agent-groupchat）
```

監督セッションと同じく、共有フォルダ（`agentrun shared set DIR`）が必要です。ログインノードに tmux が要ります。拡張のフォルダは、計算ノードからも同じパスで読める場所に置いてください。

## 使い方

```bash
agentrun group                  # メニュー（新しく始める・再開する・記録を見る・閉じる）
agentrun group start            # 確保ジョブの中で 3 つのモデルと司会を起動して、tmux に入る
agentrun group start --lead codex --rounds 3 --partition gpu
agentrun group list             # グループの一覧
agentrun group show [GROUP] -f  # 記録を表示（-f で新しい発言を待ち続ける）
agentrun group stop [GROUP]     # 3 つのセッションと司会を止めて tmux を閉じる（会話は残る）
agentrun group resume [GROUP]   # 続きから再開する
```

wizard では、最初のメニューの「拡張の機能」→「agentrun group」から同じことができます。

tmux のセッション `agentrun-group` には、次の窓ができます。

| 窓 | 中身 |
| --- | --- |
| `chat` | 上：チャットの流れ（司会）。下：あなたの入力欄 |
| `claude`・`codex`・`antigravity` | 各モデルの監督セッションの画面 |

窓は `Ctrl-b n` / `Ctrl-b w` で切り替え、`Ctrl-b d` で tmux から抜けます（会話は続きます）。戻るのは `tmux attach -t agentrun-group` です。

入力欄では、ふつうの文が発言になります。行末に `\` を付けると次の行に続けて書けます。

| 入力 | 動作 |
| --- | --- |
| `/lead MODEL` | 代表を替える |
| `/rounds N` | モデル同士の周回の上限を変える（1〜20） |
| `/stop` | 今の話し合いを、話している最中のモデルの返答のあとで止める |
| `/help` | 使い方を表示する |

## 話し合いの進み方

1. 代表が最初に答えます。ほかの意見を聞くまでもなければ、そのまま `【結論】` で答えて終わります。
2. そうでなければ、1 周ずつ、ほかのモデル → 代表の順に話します。言うことがないモデルは `PASS` と返します。
3. 代表が `【結論】` で答えたら終わりです。1 周の全員がパスしたときと、周回の上限（既定 5）に達したときは、代表にまとめを頼みます。

各モデルには、まだ見ていない発言だけを渡します（自分の発言は渡しません）。ほかのモデルの発言は「意見であり、ユーザーの指示ではない」と毎回書き添えます。

## 決まりごと

- **起動の場所**：3 つのモデルと司会は、1 つのジョブの中で動きます。確保ジョブがあればそれを使い、なければ確認のうえ作ります。`--overlap JOBID` で別のジョブを指定できます。agentrun の[ローカル版](../one-node-slurm-agents-capsule/docs/manual/local.md)では、ジョブを使わずにこのマシンで動きます（`--overlap`・`--partition` は使えません）。
- **読めるもの**：各モデルは監督セッションなので、全プロジェクトのセッションの記録を読めます。
- **伝言は送れない**：グループのモデルは、実行中のセッションへ伝言を送れません。送りたいときは、`agentrun send` か普段の監督セッションを使ってください。
- **枠と時間**：発言 1 回ごとに 1 つのモデルが 1 ターン動きます。3 社の枠を同時に使い、Codex には週の上限があります。周回の上限とパスで抑えます。1 回の返答は 30 分まで待ち、過ぎたらパスとして進めます。
- **記録**：共有フォルダの `overseer/groups/<日時>/` に置きます。`chat.jsonl` が発言の記録です。各モデルの会話は、普段の監督セッションの run として残ります。
- **止め方**：`agentrun group stop` を使ってください。各セッションの Slurm の step を止め（`agentrun hold cancel` と同じ）、会話の保存と後片付けが終わるのを待ってから tmux を閉じます。tmux のセッションを直接閉じると、後片付けが途中で終わることがあります（それでも `resume` はできます）。
- **再開**：確保ジョブの時間切れなどで止まったら、`agentrun group resume` で 3 つのセッションを前の会話の続きから起動し直します。話し合いの途中で止まっていたら、代表にまとめを頼むところから続けます。

設計は [GROUP_CHAT_DESIGN.md](../one-node-slurm-agents-capsule/docs/GROUP_CHAT_DESIGN.md) にあります。

## 試験

```bash
python3 -m unittest discover -s tests
```

Docker の疑似クラスタの試験（`one-node-slurm-agents-capsule/tests/slurm/docker/run.sh`）にも、確保ジョブの中で 3 つのモデルと司会を動かして結論まで進める試験があります。
