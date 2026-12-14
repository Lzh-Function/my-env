# 複数の CLI に作業を振り分ける

対話中の Claude Code、Codex、Antigravity のどれでも親になれます。親が依頼を調査、実装、監査、文書作成などに分けて担当を決め、結果を確認して返します。通常の起動は従来の worker のままです。利用する前に[検証結果と適用範囲](../ORCHESTRATION_EVALUATION.md)を確認してください。

## 有効化と設定変更

1. 作業内容やファイルを各プロバイダに送ってよいプロジェクトで、利用枠と認証を確認します。通常の対話セッション内の `agent-delegate agents --refresh` で利用可能なモデルと effort を確認できます。
2. リポジトリ直下の [ROUTING.json](../../../ROUTING.json) を編集します。リンク先は [common/skills/delegate/routing.json](../../common/skills/delegate/routing.json) です。ファイルを置き換えるエディタではリンク先を開いてください。初期値は実装・監査が `gpt-6.3-astra` の `medium`、日本語文書が `gemini-4-neon-medium` です。利用できる ID を確認して最上位の `enabled` を `true` にします。Antigravity は effort を含むモデル ID を選びます。鍵は書き込まないでください。
3. ホストで設定を確認し、目的のプロジェクトで起動します。親の指定は `claude`、`codex`、`antigravity` から選べます。

```sh
agentrun routing check
agentrun routing explain --capability implementation --size standard
agentrun routing explain --capability code_review
agentrun routing explain --capability documentation --language ja
agentrun assist --agent claude --role orchestrator
```

`check` と `explain` はモデルを呼びません。実際の提供状況は子の起動時に確認します。既定の設定では実装と監査は `primary`、日本語文書は `writer`、相談や軽微な修正は親です。判断基準は `classification`、担当は `profiles`、適用順は `rules` を編集します。上から最初に全条件が一致した行を採用します。監査だけ変更するときは新しい profile を作り、`review` 行だけ書き換えます。

変更は新しい受付から反映されます。待機中の仕事は受付時のモデルを維持し、起動時に設定の有効性とルール・profile の存在を再確認します。監査は実装が終わった時点の設定で別の会話を開始します。利用制限時の代替は `on_rate_limit` に明示した profile だけです。書き込みを開始した可能性のある処理は自動でやり直しません。

無効化は `enabled` を `false` にします。実行中の作業は親に停止を依頼してください。再開時は役割を引き継ぎます。通常の委任や隔離コピーを使う場合は `agentrun resume RUN_ID --role worker` などで worker に戻します。worker のルールは従来の `DELEGATION.md` です。

## 親に頼む例

「通知が再開後に重複する原因を調べて、修正と回帰テスト、日本語マニュアルまでお願い」。進行中も「根拠を見せて」「文書だけ止めて」と伝えられます。親が行う操作は次のとおりです。

| MCP | セッション内の CLI | 用途 |
|---|---|---|
| `delegate_policy` | `agent-delegate policy` | 現行の判断基準とフックの準備状態 |
| `delegate_task` | `agent-delegate task --capability investigation --task '通知経路の調査' --path src/notify.py` | タスクの受付 |
| `delegate_task_status` | `agent-delegate task-status --plan-id PLAN` | 進捗と待機理由 |
| `delegate_task_status` | `agent-delegate task-status ID --wait-seconds 20` | 結果や質問が届くまで最長20秒待機 |
| `delegate_task_result` | `agent-delegate task-result ID` | 報告、質問、監査、試行履歴 |
| `delegate_task_control` | `agent-delegate task-control ID cancel` | 個別停止、回答、差し戻し、確認 |

同じ依頼には共通の `plan_id` を使います。`depends_on` の各タスクを親が確認すると後続が開始されます。再送には同じ `request_id` を使います。親が `confirm` の `message` に記した結論は、依存する仕事の担当にも渡ります。必要な内容に限定してください。

実装ルールに `review_capability` があるときは監査が自動で始まります。レビュアーは対象のコードとテスト内容を読み、親がテストを実行して結果を確認します。実行結果の確認だけを求められた場合は、親がコマンドと結果を確認し、機密情報を除いた要約を添えて `recheck` を使えます。

## 作業の保護と復旧

- 同じリポジトリは一つの管理対象 run で使います。異なるプロバイダの調査は並行できます。書き込みは親を含め一度に一人です。フック確認には親が `true agentrun-orchestrator-probe` を実行します。フックが応答しない場合は実行中の処理を確認し、セッションを終了して再開します。管理外の編集やバックグラウンド処理までは防げません。
- 実装は共有ツリーを直接編集します。停止時も変更が残ります。自動取り消しやパッチ適用はありません。記録と監査の対象は指定した相対ファイル名で、各時点で64件、合計2 MiB までです。対象は書き込み制限ではありません。調査には読みたいファイルを明示します。対象外の変更や元の編集との区別は親が確認します。
- `needs_scope` では親が現物を確認し、`scope` に対象と説明を指定します。事前記録のないファイルは現状だけを監査します。`changes_requested` は指摘を確認して `repair`、`stale` は外部変更などを照合して必要に応じて `recheck` を使います。監査回数は `execution.max_review_rounds` が上限です。
- `verified` では親が実際のファイルとテストを確認し、`confirm` に根拠を添えて完了にします。`unknown` は結果不明です。既存の変更を確認するまで再実行しないでください。履歴はセッション内の `/reviewer-sessions/orchestration/`、状態イベントは `/runs/orchestration/events.jsonl` に残ります。
