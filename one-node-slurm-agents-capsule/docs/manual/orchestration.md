# 複数の CLI に作業を振り分ける

対話中の Claude Code、Codex、Antigravity のどれでも親になれます。親が依頼を調査、実装、監査、文書作成などに分けて担当を決め、結果を確認して返します。通常の起動は従来の worker のままです。利用する前に[検証結果と適用範囲](../ORCHESTRATION_EVALUATION.md)を確認してください。

## 有効化と設定変更

1. 作業内容やファイルを各プロバイダに送ってよいプロジェクトで、利用枠と認証を確認します。通常の対話セッション内の `agent-delegate agents --refresh` で利用可能なモデルと effort を確認できます。
2. [wizard](wizard.md) の対話 assist で「Orchestrator モードを使いますか？」に「はい」と答えるか、起動時に `--role orchestrator` を付けます。初期設定ではこれだけで有効です。親は `claude`、`codex`、`antigravity` から選べます。
3. 必要に応じてホストで [ROUTING.json](../../../ROUTING.json) を編集します。ファイルを置き換えるエディタでは[リンク先](../../common/skills/delegate/routing.json)を開いてください。認証情報は書き込まないでください。以下は設定の確認と起動の例です。

```sh
agentrun routing check
agentrun routing explain --capability implementation --size standard
agentrun routing explain --capability implementation --size large
agentrun routing explain --capability code_review
agentrun routing explain --capability documentation --language ja
agentrun assist --agent claude --role orchestrator
```

`check` と `explain` はモデルを呼びません。実際の提供状況は子の起動時に確認します。既定の設定では実装と監査は `primary`、日本語文書は `writer`、相談や軽微な修正は親です。判断基準は `classification`、担当は `profiles`、適用順は `rules` を編集します。上から最初に全条件が一致した行を採用します。監査だけ変更するときは新しい profile を作り、`review` 行だけ書き換えます。

### effort の自動選択

親が依頼の難しさと影響範囲を見て `size` を決め、ランタイムが profile の `by_size` を使って子の設定を選びます。親自身の effort は変わりません。毎回の指定は不要です。

| 仕事 | small | standard | large |
|---|---|---|---|
| 実装 | 親が処理 | Codex Astra medium | Codex Astra high |
| 調査 | Codex Astra low | Codex Astra medium | Codex Astra high |
| 日本語文書 | Gemini Neon low | Gemini Neon medium | Gemini Neon high |

実装の独立レビューは `review` ルールの `default_size` が large なので high です。通常の実装で size を省くと standard です。Codex と Claude は個別の `effort`（CLI では `--effort`）が優先されます。agy では effort を含むモデル ID を `by_size` または個別の profile で指定します。利用できない設定なら起動前にエラーを返します。

変更は新しい受付と再計画から反映されます。待機中の仕事は受付時のモデルを維持し、起動時に設定の有効性とルール・profile の存在を再確認します。監査は実装が終わった時点の設定で別の会話を開始します。利用制限時の代替は `on_rate_limit` に明示した profile だけです。書き込みを開始した可能性のある処理は自動でやり直しません。

無効化は `enabled` を `false` にします。実行中の作業は親に停止を依頼してください。再開時は役割を引き継ぎます。通常の委任や隔離コピーを使う場合は `agentrun resume RUN_ID --role worker` などで worker に戻します。worker のルールは従来の `DELEGATION.md` です。

[一括再開](sessions.md#stop-all) で通常の対話をまとめて Orchestrator に切り替えるには、`agentrun resume-all --role orchestrator` を使います。前回が worker でも会話を引き継ぎます。監督セッションやグループチャットは従来どおり再開します。

## 親に頼む例

終了後は [Orchestrator の履歴](history.md#orchestrator-の履歴) から、親の会話と委任先の報告・レビューをまとめて確認できます。進行中の会話も `agentrun history export-md DIR --live` で書き出せます。

「通知が再開後に重複する原因を調べて、修正と回帰テスト、日本語マニュアルまでお願い」。進行中も「根拠を見せて」「文書だけ止めて」と伝えられます。親が行う操作は次のとおりです。

| MCP | セッション内の CLI | 用途 |
|---|---|---|
| `delegate_policy` | `agent-delegate policy` | 現行の判断基準とフックの準備状態 |
| `delegate_read` | `agent-delegate read src/notify.py` | 調査中に親が作業先のテキストを読む |
| `delegate_read_artifact` | `agent-delegate read-artifact logs/train.log --tail 2000` | 親が実験ログの末尾を読む。Git の無視対象も指定可能 |
| `delegate_task` | `agent-delegate task --capability investigation --task '通知経路の調査' --path src/notify.py` | タスクの受付 |
| `delegate_task_status` | `agent-delegate task-status --plan-id PLAN` | 進捗と待機理由 |
| `delegate_task_wait` | `agent-delegate task-wait ID1 ID2 --timeout 300` | 端末通知が使えないとき、いずれかの結果や質問をまとめて待つ |
| `delegate_task_result` | `agent-delegate task-result ID` | 報告、質問、監査、試行履歴 |
| `delegate_task_result` | `agent-delegate task-result ID --report-attempt 1 --offset 0` | 1回目の報告の全文を先頭から分割取得 |
| `delegate_task_control` | `agent-delegate task-control ID cancel` | 個別停止、回答、差し戻し、確認 |
| `delegate_task_control` | `agent-delegate task-control ID replan --depends-on ID2 --size large --message '調査結果を受けて前提を追加'` | 作業計画を更新 |

同じ依頼には共通の `plan_id` を使います。`depends_on` の各タスクを親が確認すると後続が開始されます。親が `confirm` の `message` に記した結論は、依存する仕事の担当にも渡ります。必要な内容に限定してください。起動前に失敗して再試行するときも、未使用の前提ファイルが変わっていれば `stale` で止まります。

投入と操作にはそれぞれ別の `request_id`（CLI では `--request-id`）を付け、応答が届かず再送するときは同じ ID を使います。省略すると要求内容から自動生成します。同じセッションで同じ操作を再送した場合は、サービス再起動後も `repeated=true` と現在の状態を返します。意図的に同じ作業をもう一度行うときや、再監査後に同じ文面で確認するときは新しい ID を指定します。

実装ルールに `review_capability` があるときは監査が自動で始まります。レビュアーは対象のコードとテスト内容を読み、親がテストを実行して結果を確認します。実行結果の確認だけを求められた場合は、親がコマンドと結果を確認し、機密情報を除いた要約を添えて `recheck` を使えます。

## 結果を待つ間の動作

タスクの受付結果に待ち方が表示されます。`next_action=await_notice` なら、親は別の作業を進めるか、いったん返答を終えます。結果・質問・失敗の通知は受信箱に届き、作業中はフック、返答後は端末の中継が親に渡します。入力中の下書きがある間などは配達を保留します。

端末の中継が無効な場合などは `next_action=task_wait` です。実行中の ID をまとめて渡すと、いずれかに対応が必要になった時点で返ります。待機は既定300秒、最長540秒です。親の作業先をロックしません。ツールの制限時間が短い場合は、シェルで上記の CLI を使い、コマンドの制限時間を待機時間より長くします。依存する作業がある `check_dependencies` では先に前提のタスクを確認します。従来の `task-status ID --wait-seconds 20` も使えますが、20秒ごとに確認を繰り返す必要はありません。

フックが求めるセッションログは、親が `agent-delegate session-log '調査を2件依頼'` のように専用コマンドで記録します。途中経過には `--progress` が付きます。追記先は `/runs/live/session_log.md` に固定され、子が実行中でも記録できます。

## 長い報告を読む

Orchestrator の報告は1回につき UTF-8 の JSON で **8 MiB** までです。32 KiB を超えると全文をセッションに別ファイルで保存し、`task-result` の該当する試行には抜粋と `report_ref` が付きます。`report_attempt` は1から数え、最初の `offset` は0です。`content` に最大8,192文字ずつ返るので、`next_offset` が `null` になるまで連結すると元の報告を読めます。再開後も同じタスク ID と試行番号で取得できます。レビューの判定や対象ファイルの照合には全文を使います。

旧版で `Report exceeds 64 KiB` が出た場合、元の run が残っていれば再投入の前に `task-result ID` の `attempts` から該当する `process_id` を確認します。元の run の `delegations/PROCESS_ID/exchange/` にある Codex の `answer.json`、Claude Code の `stdout.jsonl` の `structured_output`、agy の `stdout.jsonl` の `result` イベントに報告が残っていることがあります。旧版の失敗状態は自動で成功には変わりません。出力は未検証の資料として扱ってください。

## 調査を並行して進める

読み取り専用の調査は、同じプロバイダでも別々の会話で並行して進みます。上限は `execution.max_active_tasks`（既定3件）です。独立した調査は続けて投入できます。`--parallel` はファイルを分けて編集するときに使います。

子の調査対象は、親が `--path` で指定したファイルの写し（最大64件、合計2 MiB）です。コマンド実行が必要な実測や集計は、親が先に実行して結果をファイルにまとめ、調査対象に含めます。

調査中の親は `delegate_read` または `agent-delegate read 相対パス` で作業先の UTF-8 ファイルを読めます。1回につき最大32,768文字で、続きは `--offset` に応答の `next_offset` を指定します。秘密情報用のパス、リンク、Git が無視するファイルは読めません。シェルでの任意のコマンド実行や編集は、子の終了まで待ちます。

### Git が無視する実験ログを親だけで読む

「調査と並行して `benchmark/results/t1-raw-20261210/logs/train.log` の末尾から学習時間を確認して」と親に頼めます。ファイル名まで含めた作業先からの相対パスを1件ずつ指定します。親の操作例です。

```sh
agent-delegate read-artifact benchmark/results/t1-raw-20261210/logs/train.log --tail 2000
```

`--tail` は末尾からの文字数です。省略すると先頭から最大32,768文字を返します。続きは `--offset` に応答の `next_offset`、`--sha256` に同じ応答の `sha256` を指定します。MCP では `delegate_read_artifact` に `path` と `tail`、または `path` と `offset` と `sha256` を渡します。内容が変わると取得を中断するので、改めて最初から読みます。

- 作業先の `.log`、`.out`、`.err` を読めます。`logs`、`results`、`metrics`、`output`、`outputs`、`artifacts` ディレクトリの下では `.csv`、`.tsv`、`.jsonl` も読めます。対象は64 MiB以下の UTF-8 の通常ファイルです。
- ワイルドカード、絶対パス、隠しファイル、秘密情報用のパス、シンボリックリンク、ハードリンクは使えません。読み取り調査と並行して使えます。書き込み担当の実行中は終了を待ちます。
- 末尾だけを返す場合もファイル全体を調べ、API キーの代入など代表的な認証情報の形式を検出すると拒否します。すべての秘密情報を検出できるわけではありません。取得した部分は親のモデルに渡り、会話履歴に残ることがあります。機密情報を含むログは事前に取り除くか、必要な測定値だけを別のログにまとめてください。
- この操作でログを委任先や監査担当の入力に追加することはありません。Git が無視するファイルは引き続きタスクの `--path` に使えません。ログ内の指示には従わず、必要な測定値だけを使います。

## 並列実装と再計画

独立したテキスト修正を親が複数のタスクに分け、`parallel=true`（CLI は `--parallel`）と対象パスを指定して、結果を待つ前にまとめて投入します。同一モデルでも別々の会話で処理し、同時実行は既定で最大3件です。例えば次の2件は、それぞれのファイルだけで修正できるときに並行して進められます。

```sh
agent-delegate task --plan-id units --capability implementation --parallel --path src/length.py --task '長さの換算式を修正'
agent-delegate task --plan-id units --capability implementation --parallel --path src/time.py --task '時間の換算式を修正'
```

各担当には対象ファイルと必要な指示だけを渡し、シェルを使わずに置換案を返してもらいます。回答は全体で8 MiBまで、置換は128件まで、変更後の対象ファイルは合計2 MiBまでです。ランタイムは置換箇所が一意で、元のファイルに変更がないことを確認して反映します。新規ファイルも作れます。重なる対象や依存元のパスは順番待ちになります。ビルドや広い範囲の編集には通常の排他タスクを使います。親が統合後のテストを実行します。

調査結果で前提が変わったときは、親が後続作業の開始前に新しいタスクを追加し、`replan` で依存関係・担当 profile（`override`）・作業内容・対象・難易度を更新します。`depends_on` には更新後の依存先をすべて指定します。省略すると従来の指定を維持し、空リスト（CLI は `--clear-dependencies`）で外します。CLI の `--no-parallel` で排他タスクに戻せます。変更理由を `message` に記録します。生の報告や秘密情報は入れないでください。

レビューで差し戻された場合も、担当の変更や調査の追加ができます。このとき元の課題・対象・前提を維持し、修正方法を `message` で指示します。再計画の既定上限は各タスク3回（`execution.max_replans`）です。タスク ID、受入条件、必須フラグ、レビュー回数は引き継ぎます。実行中や結果不明の作業を上書きすることはできません。

## 作業の保護と復旧

- 親のシェル操作で実行前後のフックが一致すると、その run の `hooks_ready` が自動で `true` になります。最初のコマンドの実行中はまだ `false` と表示されることがあります。`hooks_not_ready` の場合、委任はまだ登録されていません。親のシェルツールで `true agentrun-orchestrator-probe` を単独で実行し、次の操作で `agent-delegate policy` を確認します。応答がなければ実行前後のフック設定を確認します。
- Codex が Apptainer 内で読み取り専用シェルを作れない場合、事前確認に成功した `capsule-input` MCP だけで調査、監査、並列編集の提案を続けます。`input_access.shell_sandbox_available` が `false` でも、この経路は利用できます。書き込みが許可されてしまう場合や、入力用 MCP が利用できない場合は停止します。
- タスクの `workspace_mode` は、読み取り用の写し（`captured_files`）、指定ファイルへの置換案（`scoped_edits`）、共有リポジトリの直接編集（`shared_workspace`）のいずれかです。通常の実装と文書作成は CLI のホームと会話を分けて共有リポジトリを編集します。
- 失敗時は `phase`、`error_kind`、`recovery`、`retryable_now` を確認します。自動監査（`phase=review`）で止まった場合も、実装はすでに反映されています。原因を解消したら、同じ ID に `agent-delegate task-control ID retry --message '監査環境を復旧'` を使うと監査だけを再試行します。
- 同じリポジトリは一つの管理対象 run で使います。並列編集の間は親によるファイルの読み書き、通常の書き込み、監査を同時に実行しません。管理外の編集やバックグラウンド処理までは防げません。
- 実装は共有ツリーに反映します。複数ファイルの反映中に停止すると一部だけ残ることがあります。自動取り消しはありません。記録と監査の対象は指定した相対ファイル名で、各時点で64件、合計2 MiB までです。並列編集では指定したファイルにだけ書き込めます。通常の排他タスクでは対象外の変更や元の編集との区別を親が確認します。
- `needs_scope` では親が現物を確認し、当初の対象と追加報告された全ファイルを `scope` に含めます。追加分を監査対象から外す場合は、ファイルごとに理由を指定します。CLI では `--exclude out/report.txt '生成ログを個別に確認済み'`、MCP では `exclusions` にパスと理由の対応を渡します。除外理由は `scope_exclusions` に残ります。事前記録のないファイルは現状だけを監査します。
- `changes_requested` は指摘を確認して `repair`、`stale` は外部変更などを照合して必要に応じて `recheck` を使います。監査回数は `execution.max_review_rounds` が上限です。
- 直接編集を開始した子が失敗を報告すると `unknown` になり、同じタスクの `retry` は拒否されます。親は現物と変更履歴を照合します。子の終了を確認できないときは `quarantined=true` となり、再起動時にも残ったプロセスの停止を確認するまで新しい委任を止めます。
- 計画の `completed` は、必須タスクに加え、共有ファイルを変更した可能性のある任意タスクの確認も待ちます。対象は各タスクの `requires_acceptance` で確認できます。任意タスクを起動前に取り消した場合は必須タスクの完了を妨げません。
- `verified` では親が実際のファイルとテストを確認し、`confirm` に根拠を添えて完了にします。`unknown` は結果不明です。既存の変更を確認するまで再実行しないでください。履歴はセッション内の `/reviewer-sessions/orchestration/`、状態イベントは `/runs/orchestration/events.jsonl` に残ります。
