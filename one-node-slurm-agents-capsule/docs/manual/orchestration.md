# 複数の CLI に作業を振り分ける

対話中の Claude Code、Codex、Antigravity のどれでも親になれます。親が依頼を調査、実装、監査、文書作成などに分けて担当を決め、結果を確認して返します。通常の起動は従来の worker のままです。利用する前に[検証結果と適用範囲](../ORCHESTRATION_EVALUATION.md)を確認してください。

## 委任の仕組み

- **仕事を振る**　親は MCP の `delegate_task` や `agent-delegate` コマンドを通じて、カプセル内の委任サービスに依頼します。サービスが `ROUTING.json` に従い、子を `claude --print`、`codex exec`、agy の非対話モードなどで起動します。
- **結果を知らせる**　子の完了や質問はセッションの受信箱に届きます。親が作業中なら、ツール実行後などにフックが通知を渡します。例えば Claude Code の `PostToolUse` では、画面向けの通知を `systemMessage`、親が読む情報を `additionalContext` で渡します。入力待ちの Claude Code は非同期フック（`asyncRewake`）で起こします。端末から届ける場合は、入力中の下書きや確認画面を避けます。
- **役割を思い出させる**　親の役割を起動時の指示に含め、計画とタスクの状態を会話の外に保存します。再開時、会話の圧縮を検知したとき、新しい依頼や通知が届いたときに、フックが役割や現在の計画の残件を短く伝えます。

## 有効化と設定変更

1. 作業内容やファイルを各プロバイダに送ってよいプロジェクトで、利用枠と認証を確認します。通常の対話セッション内の `agent-delegate agents --refresh` で利用可能なモデルと effort を確認できます。
2. [wizard](wizard.md) の対話 assist で「Orchestrator モードを使いますか？」に「はい」と答えるか、起動時に `--role orchestrator` を付けます。初期設定ではこれだけで有効です。親は `claude`、`codex`、`antigravity` から選べます。
3. 必要に応じてホストで [ROUTING.json](../../../ROUTING.json) を編集します。ファイルを置き換えるエディタでは[リンク先](../../common/skills/delegate/routing.json)を開いてください。認証情報は書き込まないでください。以下は設定の確認と起動の例です。

```sh
agentrun routing check
agentrun routing explain --capability implementation --size standard
agentrun routing explain --capability implementation --size large
agentrun routing explain --capability code_review
agentrun routing explain --capability literature
agentrun routing explain --capability documentation --language ja
agentrun assist --agent claude --role orchestrator
```

`check` と `explain` はモデルを呼びません。実際の提供状況は子の起動時に確認します。既定の設定では実装と監査は `primary`、日本語文書は `writer`、相談や軽微な修正は親です。判断基準は `classification`、担当は `profiles`、適用順は `rules` を編集します。上から最初に全条件が一致した行を採用します。監査だけ変更するときは新しい profile を作り、`review` 行だけ書き換えます。

### 監査の回数を変える

`ROUTING.json` の `execution.max_review_rounds` は、タスクごとの監査上限です。**既定は初回を含めて5回**で、1〜20の整数を指定できます。初回で承認されればそこで終わります。`repair` 後の再監査と `recheck` はそれぞれ1回に数えます。監査中の質問への `reply`、中断した監査の `retry`、大量の画像を分けて確認する各組は、同じ回に含まれます。質問や失敗が続く場合は別途、再試行の制限があります。

新規タスクには受付時の上限が適用されます。設定を変えても、既存タスクの上限や使用済みの回数は再計画・セッション再開を通じて維持されます。稼働中の委任サービスの設定は `agent-delegate policy` の `limits`、個々のタスクの上限と現在の回数は `agent-delegate task-result ID` の `limits` と `round` で確認できます。[相互監査（cross-review）](cross-review.md) は別の仕組みです。

以前の上限が5回だった版から更新する場合、既定の5回は旧版の委任サービスでも読み込めます。6回以上に設定する前に、旧版のサービスが動いているセッションを更新後の版で再開してください。旧版は6以上の値を設定エラーとして扱います。

### 子の実行時間と無出力通知を調整する

`ROUTING.json` の `execution` で変更できます。省略時の値も `agentrun routing check` の `limits` に表示されます。設定は新規タスクの受付時に記録します。

| 設定 | 既定値 | 指定範囲と動作 |
|---|---|---|
| `timeout_seconds` | 21600（6時間） | 0〜86400秒。実装・調査・監査それぞれの CLI 呼び出し1回に適用。0でこの時間制限だけを解除 |
| `lease_timeout_seconds` | 120 | 1〜1800秒。作業場所を取得する際の待ち時間。入力取得・直接編集・並行編集の反映ごとに適用 |
| `idle_notice_seconds` | 1800（30分） | 1〜86400秒。子の CLI の標準出力に変化がないとき、親に稼働状況を1回通知 |
| `gpu` | `true` | `false` にすると直接編集する子も CPU のみ。起動時にも無効化の設定を確認 |

待ち行列や作業場所の取得待ちは CLI の実行時間に含みません。自動監査・分割監査の各組・再試行にはそれぞれ新しい実行枠があります。制限を解除しても Slurm のジョブ終了、ディスク不足、キャンセル、ガードの異常による停止は有効です。

`［委任先の稼働状況の通知 …］` は、子が実行中で、思考や前面コマンドの間に出力が途切れている可能性を示します。監視はローカルで行い、同じ無出力期間中は定期的に親モデルを呼びません。出力が再開するか処理が終われば未配信の通知を取り下げます。親は `task-status` で状態を一度確認します。実行中の `execution` に試行番号 `attempt`、経過秒数 `elapsed_seconds`、残り秒数 `remaining_seconds`（制限解除時は `null`）、無出力秒数 `idle_seconds` が出ます。

たとえば、試行番号が2なら、親はその試行だけを1時間延長できます。

```bash
agent-delegate task-status ID
agent-delegate task-control ID extend --attempt 2 --seconds 3600 --request-id extra-1
```

MCP では `delegate_task_control(task_id=ID, operation="extend", attempt=2, seconds=3600, request_id="extra-1")` です。延長後の合計は最大24時間です。同じ要求の再送は同じ ID、新たな延長には別の ID を使います。終了した試行、別の試行、制限解除済みの試行は延長できません。Slurm の割り当て時間は変わりません。

### GPU での動作確認と長時間の計算を分ける

**子は実装・軽いデバッグ・小規模テストを担当します。** シェルのある直接編集の子は、割り当てに空きがあれば GPU 1枚を `cuda:0` として使えます。例は小さな入力での1バッチの確認です。タスク単位で無効にするには `agent-delegate task --no-gpu` または MCP の `gpu=false` を使います。読み取り専用の調査・監査と `parallel=true` の並行編集はシェルを持たず、GPU も使いません。

[Slurm のジョブ内のデバイス番号](https://slurm.schedmd.com/gres.html)に従い、子の起動時に CUDA が認識した GPU の UUID を [nvidia-smi](https://docs.nvidia.com/deploy/nvidia-smi/index.html) の使用メモリ・計算プロセスと照合します。使用中のデバイスを除き、空きメモリの多い順に選びます。同じホストの同じネットワーク名前空間で動く同一ユーザーの子同士は、使用中の1枚を予約して重複を避けます。起動後に親や別プログラムが始める計算との競合までは防げません。確実に親用に残すときは子の GPU を無効にします。

直接編集の試行には `gpu_status` が記録されます。`available` は選択済み、`busy` は空きなし、`not_allocated` は割り当て情報なし、`unverified` は使用状況や割り当てを照合できない場合、`disabled` は無効です。GPU が使えなければ CPU で可能な作業を続け、残る GPU 検証は親に引き渡します。

**本学習・全件評価・全シード実験などは親が担当します。** `long_running` は親に割り当てる分類です。子は `procwatch` を起動できません。任意のスクリプトの所要時間は事前に判定できないため、親は依頼時に実装・短い確認と本実行を分けてください。

1. 子は作業報告の `parent_runs` に、実行コマンド・必要な資源と所要時間の見込み・想定する出力・理由を記入します。提案だけで実行は始まりません。
2. 親は `inspect_parent_runs` が出たら `agent-delegate task-result ID` を取得します。`parent_runs.attempt` が元の作業報告の試行番号です。監査後もこの番号で探せます。大きな報告でも短い提案はプレビューで読めます。提案が入りきらないときは、`report_ref` の `--report-attempt N --offset 0` と続く `next_offset` で原文を読みます。コマンドを途中で切った提案は表示しません。
3. 親はコード・テスト結果・ユーザーの依頼範囲・既存のプロセス・残り時間と資源を確認し、実行するかを計画に記録します。実装の受理と実験の成功は分けて記録してください。
4. 親が許可済みの手順を確認し、`procwatch start NAME -- COMMAND` で起動します。終了通知を受けたら `agent-delegate process NAME` で終了コードとログを読み、出力ファイルも照合します。procwatch が利用できない場合は親がその制約を伝えます。

更新前に起動した常駐サービスでは、CLI の上限が作業場所の取得待ちにも適用されます。旧版は `timeout_seconds=0` や新しい設定キーを受け付けません。これらを設定する前に、委任と実験の終了を待ってから対象のセッションを更新後の版で再開してください。受付済みのタスクの実行上限は変わりません。

### 親が担当する範囲を調整する

`ROUTING.json` の `orchestration` は対話中の Orchestrator 用の設定です。ブロック全体を省略した場合も次の初期値を使います。

```json
{
  "orchestration": {
    "enforcement": "balanced",
    "role_reminder": true,
    "require_review": true,
    "allow_parent_small_edits": true
  }
}
```

| 設定 | 動作 |
|---|---|
| `enforcement: "advisory"` | 委任を提案します。作業量を理由に親の編集を止めません。 |
| `enforcement: "balanced"` | 通常の確認や小さな編集を許可します。まとまった編集を検知したら、次の大きな編集の前に、委任するか直接作業の理由を記録するよう促します。 |
| `enforcement: "strict"` | 最初の大きな編集や、累積の基準を超える編集から委任または理由を求めます。 |
| `role_reminder` | 起動や再開、次の依頼、コンテキスト圧縮を検知したとき、通知の受信や設定変更時に親の役割と未処理件数を短く伝えます。 |
| `require_review` | 親が直接行ったまとまった編集に独立レビューを求めます。委任タスクの自動監査は各ルールの `review_capability` で決まります。 |
| `allow_parent_small_edits` | `false` で実装・文書の `size: "small"` に対する親担当の例外を外します。通常の委任先を設定しておきます。 |

読み取りやテスト、ログの確認に回数制限はありません。4種類以上の対象を12回以上調べたら、残りの調査の分担を一度提案します。親が担当するように設定した作業や、通常のビルド・テストのコマンドを止める仕組みではありません。共有ファイルの同時書き込み防止や秘密情報の保護は引き続き有効です。

既定では、3ファイル、合計4,096文字、合計80行のいずれか、または6回以上かつ合計512文字または24行以上の編集が、分担を促す目安です。その後、複数ファイル、512文字以上、12行以上のいずれかに該当する編集は理由の記録を求めます。明示的に親で続ける場合、親は `agent-delegate parent --reason '結合テストで見つかった不整合をその場で直す'` を実行できます。理由に機密情報を含めないでください。次のユーザー依頼や再開時にこの例外は失効し、未確認のレビューは残ります。

判定には CLI の編集ツール、パッチ、認識できる単純なシェル操作の情報を使います。作業ツリー全体の走査や複製はしません。任意のスクリプト内部の変更までは検出できないので、最終的な差分とテスト結果は親が確認します。監査の要否を単にモデルの記憶に任せず、未処理なら終了時にも一度確認を促します。利用者が一時停止を求めたときや、監査を続けられないときには、未確認のまま終了できます。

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

### 既存セッションに更新を取り込む

ホストで `git pull --ff-only` を実行したら、対象の対話セッションで親に `agent-delegate policy` を単独で実行してもらいます。今回の変更に SIF の作り直しや全セッションの停止は不要です。

- リポジトリのフックと procwatch 拡張をディレクトリごとマウントしている場合、ヒアドキュメントの判定は更新後の次のフック呼び出しから切り替わります。旧版で拒否されたコマンドのリースが残っていたら、親の前面コマンドが終了したことを確認して同じ親のターンを終え、次のターンで `pwd` が通るか確認してください。
- `review_evidence_limits` があれば、監査中の資料追加と画像の分割監査が使えます。旧版で `reply` に `paths` を渡しても監査対象に加わりません。更新した CLI は旧サービスへの資料追加を止めるので、再開後に対象と状態を確認してから依頼します。
- `research` があれば追加参照が使え、`research.literature_available` が `true` なら文献調査も使えます。`research.data_mounts` は今回の起動で利用できる追加マウント先です。データを移動した場合は `agentrun resume RUN_ID --bind /new/location:/data:ro` のように同じ宛先を指定して更新できます。委任サービスが動いている途中で強制的に入れ替えないでください。
- 旧サービスと併用中に文献調査を止める場合は、`ROUTING.json` の `literature` ルールを `"enabled": false` にします。`execution.web_research` は省略時に有効です。旧サービスはこの設定項目を解釈できないため、明示的に追加するのは更新後のセッションへの切り替え後にしてください。
- `available_actions` に `plan` と `parent` があれば、計画の保存と親のレビュー管理が使えます。MCP の一覧にまだ出ていない操作も CLI で実行できます。
- `legacy_parent_actions` が出た場合は以前のサービスが動いています。更新後の CLI で `agent-delegate list`、`agent-delegate search`、`agent-delegate process cell64` を単独で実行できます。調査中の通常シェルやディレクトリの一括指定は旧版の制約が残ります。`list` で調べたファイル名を個別に指定してください。
- 新しい委任動作に切り替えるには、委任や procwatch の実験が終わり、必要なログと結果を確認してから、そのセッションだけ終了し、ホストで `agentrun resume RUN_ID` を実行します。同じ親 CLI なら会話とタスク記録を引き継ぎます。再開後の `/runs` は別の run です。以前のプロセス記録やログは元の run に残ります。

## 親に頼む例

終了後は [Orchestrator の履歴](history.md#orchestrator-の履歴) から、計画、親の直接編集、委任・監査の各試行、通知と結果取得、親の受理までを同じ会話で確認できます。長い報告は `agentrun history report RUN_ID TASK_ID 1` のように試行番号を指定して読みます。進行中の会話も `agentrun history export-md DIR --live` で書き出せます。

「通知が再開後に重複する原因を調べて、修正と回帰テスト、日本語マニュアルまでお願い」。進行中も「根拠を見せて」「文書だけ止めて」と伝えられます。親が行う操作は次のとおりです。

| MCP | セッション内の CLI | 用途 |
|---|---|---|
| `delegate_policy` | `agent-delegate policy` | 現行の判断基準とフックの準備状態 |
| `delegate_plan` | `agent-delegate plan` または `agent-delegate plan PLAN` | 進行中の計画、目的、残作業、依存関係を確認 |
| `delegate_plan(plan_id="notify", focus=True)` | `agent-delegate plan notify --focus` | 既存の計画を現在の作業として選択 |
| `delegate_parent` | `agent-delegate parent` | 親が直接編集した対象、レビューの要否、進行中の監査を確認 |
| `delegate_list` | `agent-delegate list docs/benchmark-plan-tex --recursive` | 作業先のファイルをサイズ付きで列挙 |
| `delegate_search` | `agent-delegate search '評価対象' docs/benchmark-plan-tex` | ファイル名、行番号、該当箇所を取得 |
| `delegate_read` | `agent-delegate read src/notify.py` | 調査中に親が作業先のテキストを読む |
| `delegate_read_artifact` | `agent-delegate read-artifact logs/train.log --tail 2000` | 親が実験ログの末尾を読む。Git の無視対象も指定可能 |
| `delegate_process` | `agent-delegate process cell64` | procwatch の状態、終了コード、既定ログの末尾を取得 |
| `delegate_task` | `agent-delegate task --capability investigation --task '通知経路の調査' --path src/notify.py` | タスクの受付 |
| `delegate_task_status` | `agent-delegate task-status --plan-id PLAN` | 進捗と待機理由 |
| `delegate_wait_any` | `agent-delegate wait-any --timeout 300` | 自動復帰が使えないときに委任・監査・procwatch・新着をまとめて待つ |
| `delegate_task_wait` | `agent-delegate task-wait ID1 ID2 --timeout 300` | 端末通知が使えないとき、いずれかの結果や質問をまとめて待つ |
| `delegate_task_result` | `agent-delegate task-result ID` | 報告、質問、監査、試行履歴 |
| `delegate_task_result` | `agent-delegate task-result ID --report-attempt 1 --offset 0` | 1回目の報告の全文を先頭から分割取得 |
| `delegate_task_control` | `agent-delegate task-control ID cancel` | 個別停止、回答、差し戻し、確認 |
| `delegate_task_control` | `agent-delegate task-control ID extend --attempt 2 --seconds 3600` | 実行中の試行だけを延長 |
| `delegate_task_control` | `agent-delegate task-control ID replan --depends-on ID2 --size large --message '調査結果を受けて前提を追加'` | 作業計画を更新 |

同じ依頼には共通の `plan_id` を使います。`depends_on` の各タスクを親が確認すると後続が開始されます。親が `confirm` の `message` に記した結論は、依存する仕事の担当にも渡ります。必要な内容に限定してください。起動前に失敗して再試行するときも、未使用の前提ファイルが変わっていれば `stale` で止まります。

投入と操作にはそれぞれ別の `request_id`（CLI では `--request-id`）を付け、応答が届かず再送するときは同じ ID を使います。省略すると要求内容から自動生成します。同じセッションで同じ操作を再送した場合は、サービス再起動後も `repeated=true` と現在の状態を返します。意図的に同じ操作をもう一度行うときは新しい ID を指定します。親の直接編集の監査は編集の世代ごとに依頼の自動 ID を区別します。どのタスクも再調査・再監査後は確認の自動 ID が変わります。最新の結果を `task-result` で取得してから確認します。

実装ルールに `review_capability` があるときは監査が自動で始まります。レビュアーは対象のコードとテスト内容を読み、親がテストを実行して結果を確認します。実行結果の確認だけを求められた場合は、親がコマンドと結果を確認し、機密情報を除いた要約を添えて `recheck` を使えます。

## 計画を残す、途中から引き継ぐ

```bash
agent-delegate plan notify --goal '監査の通知漏れを直す' --acceptance '親3種類で未配達と重複なし'
agent-delegate task --plan-id notify --capability investigation --path src/notify.py --task '再送条件を調べる'
agent-delegate plan notify --decisions '再送は1回まで' --next '失敗時の処理を確認してテスト'
agent-delegate plan notify
```

タスクを登録すると、担当、依存関係、実行・監査の状態、確認時の結論が計画に反映されます。親は `--goal`、`--decisions`、`--acceptance`、`--next` に短いメモを残せます。各項目の上限は UTF-8 で8,192バイトです。指定した項目だけを書き換えます。複数の画面で編集するときは `--if-revision N` で更新の競合を防げます。長い一覧は `next_offset` を次の `--offset` に渡します。

同じセッションの再開時や会話の圧縮後は、親が `agent-delegate plan` と個別の計画を開いて現在の状態を確かめます。フックが渡すのは件数や ID などの要約です。メモやレポートを指示として自動挿入しません。Claude Code と Codex は起動・再開・圧縮時のフック、agy はモデル呼び出し前の入力やステップ数の変化を手掛かりにします。agy では圧縮が検知できない場合があります。いずれも長い会話での方針維持を助ける機能で、親が必ず分担を選ぶ保証はありません。

新しい計画を `--goal` で作ると、その計画が一覧の先頭に来ます。`plan` と `policy` の `current_plan_id` で確認できます。既存の計画に戻るときは `agent-delegate plan notify --focus` を使います。選択は再開後も残り、旧計画の照会・メモの更新・遅れて届いた完了通知では切り替わりません。タスクを投入するときは引き続き `--plan-id notify` を付けます。

終了フックが受理を促す範囲は現在の計画です。他の計画でも今回新しく完了した作業や質問、失敗は届きます。前回の別計画に残った `verified` の未取得通知は、その計画を選び直すまで保留します。整理のためだけに古いタスクを受理・再実行する必要はありません。

旧計画の作業がすでに別の計画に置き換わった場合は、一覧の `archive_hint` を参考に、例えば `agent-delegate plan draft --abandon '改訂版に引き継いだ'` とします。実行中のタスクがある間は保管できません。記録と報告を残し、未受理のまま催促を止めます。`agent-delegate plan draft --reopen --focus` で再び選べます。保管も再開も自動では受理・再実行しません。

再開直後は、待機より先に `plan` または `policy` で前回の状態を照合します。中断した処理は `unknown` になることがあり、親が証拠と実ファイルを確認して次の操作を決めます。以前の処理は自動で再実行しません。必要な確認を終えたら `agent-delegate plan notify --close`、未完のまま取り下げる場合は処理の終了後に `--abandon '理由'` を使います。終了済みの一覧は `agent-delegate plan --all`、再度開くには `--reopen` を使います。再度開くだけで委任は始まりません。

## 親が直接編集したファイルを監査する

`agent-delegate parent` の `review_due` が `true` なら、まず `reviews` で進行中の監査を確認します。未依頼の対象には、親自身が次のように新しい会話での監査を依頼します。

```bash
agent-delegate task --capability code_review --parent-review --plan-id notify \
  --path src/notify.py --path tests/test_notify.py --task '再送条件と回帰テストを確認する'
agent-delegate task-result TASK_ID
agent-delegate task-control TASK_ID confirm --message '承認済みで指摘なし。回帰テストを確認'
agent-delegate parent
```

監査担当は指定されたファイルの現在の内容を確認します。編集前の内容は保存していません。親は差分と実行結果を確かめ、全対象を確認した監査で指摘や質問が残っていない場合に限って `confirm` します。途中で編集が入ったら古い承認は使えません。内容を修正してから同じ ID に `recheck` を使うと、編集処理を繰り返さずに監査をやり直せます。指摘の残る監査を再投入して回数制限を回避しないでください。

編集の主対象は正確な相対パスで64件、合計2 MiBまで指定できます。主対象が多いときは重複しない組に分け、同じ編集世代のすべての対象を確認します。[生成物は別枠](#監査に生成物を追加する)で指定できます。親の編集として記録された生成物も、同じ世代の全組を監査して受理すれば確認済みになります。

親が直接扱う生成物などを除く場合は、対象ごとに `--exclude PATH '理由'` を監査依頼に付け、別途確認します。変更がすべて Git 無視対象の成果物なら、`agent-delegate parent --exclude PATH '理由'` で全件の理由を記録できます。ファイルの中身は共有しません。`partial` が `true` の場合は記録が不完全です。親が全体を点検し、監査依頼に `--reason` で補足します。

## 監査に生成物を追加する

監査担当から「図と元の CSV を見たい」と質問が来たら、親がファイルを生成して内容と共有範囲を確認します。`needs_input` のタスクには、同じ ID で回答と実ファイルを渡します。実装をやり直す必要はありません。

```bash
agent-delegate task-control TASK_ID reply --message '各図の軸と値を元データに照らしてください' \
  --evidence results/records_long.csv --evidence 'results/fig_task_*.png'
```

MCP では `delegate_task_control` の `operation="reply"` に同じ `message` と `evidence_paths=["results/records_long.csv", "results/fig_task_*.png"]` を渡します。`reply` と `recheck` では `paths`（CLI の `--path`）も追加資料として扱います。監査の質問待ちに資料付きの `scope` を使っても回答として受け付けます。

| 状況 | 指定方法 |
|---|---|
| 生成物だけを新たに監査する | `agent-delegate task --capability code_review --task '図表の可読性と数値を確認' --evidence results/records_long.csv --evidence 'results/fig_task_*.png'`。親の直接編集を監査するときは `--parent-review` を追加 |
| 既存の資料を最初から渡す | `code_review` または自動監査付きの実装の `task` に `--evidence` を追加。資料は監査用です。編集担当の書き込み範囲は広がりません |
| 実装担当が追加ファイルを報告して `needs_scope` になった | `scope` に編集対象の `--path` と生成物の `--evidence` を指定。当初の編集対象をすべて残し、報告されたファイルは全件を含めるか個別に除外理由を記録 |
| 監査の差し戻しや `stale` の後、生成物を作り直した | 同じ ID に `recheck` と `--message` を指定。残りの監査回数を使って全組を再確認します。新しいファイルは `--evidence` で追加 |
| サービス停止で分割監査が中断した | `service_interrupted` かつ `next_action=retry` のとき、前の処理が終了したことを確認し、同じタスクに `retry` と `--message` を指定。再試行ごとに新しい `--request-id` を使い、未承認の組から再開 |
| 中断時に後続タスクが前提待ちで未着手だった | 試行が0件で `next_action=replan` なら、依存関係と実行中の処理を確認して同じタスクを `replan` します。前提が受理されるまで待機します |

### 追加資料の上限と選び方

- ワークスペース内の相対ファイル名を指定します。最後のファイル名には `*` と `?` が使えます。シェルでは引用符で囲みます。ディレクトリの一括指定や `**` は使えません。指定に一致しない場合や共有できないファイルが混じる場合は、起動前に依頼全体を止めます。
- 追加資料は **合計256ファイル、256 MiB** までです。UTF-8 のテキスト（CSV、JSON など）と PDF は全組で共通の資料として合計64 MiBまで、PNG、JPEG、GIF、WebP は1枚20 MiBまでです。画像を名前順に **1組8枚、画像合計24 MiB** の両方に収まるように分けます。例えば約700 KiBの画像45枚と CSV 1件なら6組です。
- Git 無視対象、隠しファイル、リンク、別のリポジトリのファイル、機密性の高い名前や認証情報と見られる記述を含むテキストは共有できません。画像や PDF 内の機密情報は親が確認してください。親専用の実験ログを添付しないでください。
- 依頼時に展開したファイル名とハッシュを固定します。後から同じパターンに一致するファイルが増えたときは、再度そのパターンを指定します。以前の対象は外れません。回答だけなら質問が出た組から続きます。資料を追加・更新すると同じラウンドの先頭から確認します。

各組は別の監査用会話を使います。元の対象、共通資料、その組の画像だけを渡し、順に自動で進めます。組ごとにモデルの利用量が発生します。親が個別に投入したり、進捗を定期照会したりする必要はありません。`plan PLAN_ID` と `task-status` の `review_progress` で承認済みの組数と総数、`task-result` の各試行の `review_batch` と報告で確認範囲と結果が分かります。途中の組を承認するたびに親を起こすことはありません。質問や完了の通知には `needs_input（2/6組目）` のように組番号が付きます。

全組の `checked_paths` が割り当てた対象と一致し、指摘も質問もなく承認されて初めて `verified` になります。親が各組の報告と実行結果を確認し、`confirm` するときに全対象の内容を再照合します。資料が変わっていれば `stale` で止まります。[履歴でも組ごとの結果を追えます](history.md#orchestrator-の履歴)。

## 結果を待つ間の動作

Claude Code・Codex・agy のどれが親でも、独立した作業がなくなったら、親は短く経過を伝えて応答を終えます。**通知経路が正常なら、進展のない間に5分ごとに親モデルを呼び出すことはありません。** 監視と通知の照合はカプセル内で行います。結果や質問が届いたとき、または未取得の結果を再通知したときには、応答のために利用枠を消費します。

終了フックが、実行中の仕事、未取得の結果、確認待ちの作業、監視と配達の状態を照合します。待機中のログはフックが記録できるので、ログのためだけにモデルを呼び戻す必要もありません。親のシェルは空いたままです。

**自動復帰を確認できない場合**（`task_wait` や終了フックの案内時）に限り、親は次の予備手段を使います。こちらは時間切れごとに親が次の行動を判断するため、モデルの利用枠を消費し得ます。

```bash
agent-delegate wait-any --timeout 300
```

委任タスク、従来の委任、相互監査、親の procwatch のいずれかに結果・質問・異常があれば返ります。受信箱への新着でも返ります。待機するのは既定で300秒、最長540秒です。MCP の制限時間が短ければ、親のシェルでこのコマンドだけを前面実行し、シェルの制限時間を待機より長く取ります。Claude Code の Bash なら `timeout=600000` ミリ秒です。実行中もワークスペースは占有しません。

| `next_action` | 親の動作 |
| --- | --- |
| `await_notice` | 通知経路が利用可能。独立作業がなければ応答を終えて通知に任せる |
| `inspect` | `attention` の ID で結果を開き、新着のフック通知も確認する |
| `changed` | 待機対象が入れ替わったため、残りの作業を確認する |
| `wait_again` | 時間切れ。新しい指示を確認し、まだ必要な場合だけ再び待つ |
| `idle` | 現在の run に待機対象が見当たらない。想定と違えば該当 ID を直接確認する |

同じ状態で直ちに何度も終了を止めることはありません。バックグラウンドでの続行をユーザーが希望した場合は、親のターンを終えられます。`next_action=await_notice` は入力待ちでも配達経路があることを示します。配達や結果の確認を保証する値ではありません。

親の停止・中断や利用制限で CLI 自体が応答できない間、結果を処理するには CLI の復帰が必要です。端末の下書きや確認ダイアログに強制入力しません。`Monitor` のシェルループや `while true` で待機を自作する必要はありません。Orchestrator では、終了フックと対にならないシェル版 `Monitor` をリース取得前に止め、上記の待機を案内します。WebSocket 監視と単独の `wait-any` は対象外です。通常の親シェルでも `while true; do …; sleep 300; done` のように終了条件がない典型的な待機ループは事前に止めます。任意のプログラムの実行時間は判定できないため、長時間のジョブには `procwatch start` を使います。

**ヒアドキュメントで表を書くとき**は、例えば `cat > table.tex <<'TEX'` の本文に `項目 & 値` をそのまま書けます。procwatch と親のフックは、リースを取る前に同じ方法でコマンドを確認します。終端の後にある `sleep 5 &` や `bash` に渡すスクリプト内のバックグラウンド起動は引き続き拒否します。拒否された操作は終了フックが来なくても後続の `pwd` を妨げません。

`Previous parent command has no matching PostToolUse` が出たままの場合は、リースの記録を手で削除せず、[既存セッションの復旧手順](#既存セッションに更新を取り込む)を参照してください。

**Claude Code の親が入力待ちのとき**は、[非同期フック](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background)で親を起こします。Remote Control で操作していても、tmux にキーを送る必要はありません。フックは端末の入力欄に触れません。通知のためにモデルが応答を再開するので、通常の応答と同じく利用枠を消費します。受信箱を監視しているだけの間は、モデルを呼び出しません。

画面向けの通知に加え、親にも通常の返答で次のような行を示すよう求めます。時刻は受信箱に通知を置いた時刻です。例えば `verified` なら、親が結果を確認してから `confirm` します。通知だけで作業の採用は決まりません。

```text
［委任監査通知 16:08:33］t-3871ec52c1272f58813d verified（計画 notify）
［プロセス通知 16:08:37］cell64 exit 1
```

`agent-delegate policy` の `idle_delivery` は現在の待受方法です。`claude_hook` は Claude の監視が動作中、`terminal` は端末の中継が利用可能、`null` は自動配達を確認できない状態です。作業先を保護するフックの `hooks_ready` とは別に判定します。`delivery_health.reason` を見ると、監視の停止、配達の遅れ、入力中などの理由を確認できます。

**通知が見えないとき**はホストで `agentrun send --status RUN_ID` を実行します。自動照合の更新時刻、実行中・要確認の件数、照合処理が補った通知と再通知の件数を表示します。90秒を超えて更新がない場合は「更新停止」です。直近10件の作成時刻、配達にかかった秒数、配達経路、Claude への自動復帰要求の有無も確認できます。「届いた」はフックや端末への引き渡しを表します。「親の次のフックを確認」はその後の親の動作、「結果取得済み」はツールでの取得、「対応済み」は確認などの処理が済んだことを示します。3種類の親とも終了フックが最終返答中の通知行を確認できれば「親の返答に通知行あり」が付きます。言い換えや途中の発言だけでの報告は検出できません。Remote Control の画面に届いたかまでは判定できません。

**受信箱が空でも、親が結果を取得したとは限りません。** Orchestrator はタスクごとに最新の結果を追跡します。受信箱が満杯なら空きができてから配達し、通知が消えた場合や、配達から約60～70秒たっても結果が未取得の場合は、同じ結果について1回だけ再通知します。監査をやり直したり、自動で承認したりはしません。

例えば `verified（第2回）（結果未取得）` と出たら、親は同じ ID の `agent-delegate task-result ID` を開きます。`task-status` の `notice_state` は `retrying`（受信箱への登録を再試行中）、`posted`（登録済み）、`reminded`（再通知済み）、`retrieved`（最新の結果を取得済み）、`deferred`（旧計画の再選択まで保留）、`informational`（状態の案内のみ）、`retired`（追跡終了）のいずれかです。状態一覧や過去の監査レポートを開いても最新の結果は取得済みになりません。

- 取得済みの報告でも実ファイルの確認は必要です。`workspace_busy` の間は `verified` でも `next_action=defer_verification` が表示され、フックも受理を求めません。親は別の作業を進めるか、終了通知を待てます。書き込みが終わってから検証し、内容が正しければ受理します。
- `confirm` で入力変更が判明して `stale` になっても、同じ報告の取得記録は残ります。`（状態のみ）` の通知で全文を取り直す必要はありません。再監査で新しい報告が届けば、その報告について改めて取得を確認します。
- `stale` で `next_action` が `null` なら、その ID での復旧は終了です。終了フックは繰り返し確認を求めません。成果は未受理のまま残り、計画の `ended_unaccepted` に数えます。後続作業に必要な前提が満たされなければ `dependency_failed` として通知します。

新しいフックと常駐の照合処理は更新後に起動・再開したセッションで有効です。実行中の仕事や実験を終えてから該当セッションを再開してください。更新前から動いているサービスには待機用の記録がないことがあります。その場合は `agent-delegate task-wait ID1 ID2` で個別に待てます。過去の通知を一斉に再送することはありません。

Claude の監視プロセスがない場合や、他の親の端末が配達できない場合などは `next_action=task_wait` です。実行中の ID をまとめて渡すと、いずれかに対応が必要になった時点で返ります。`attention_ids` は依存関係をさかのぼって、親が確認すべきタスクを示します。待機は既定300秒、最長540秒です。親の作業先をロックしません。複数の要求を並行して送れるクライアントなら、同じ MCP 接続で待機中も一覧取得やログ確認を行えます。ツールの制限時間が短い場合は、シェルで上記の CLI を単独で使い、コマンドの制限時間を待機時間より長くします。20秒ごとに `task-status` を繰り返す必要はありません。

フックが求めるセッションログは、親が `agent-delegate session-log '調査を2件依頼'` のように専用コマンドで記録します。途中経過には `--progress` が付きます。追記先は `/runs/live/session_log.md` に固定され、子が実行中でも記録できます。

## 長い報告を読む

Orchestrator の報告は1回につき UTF-8 の JSON で **8 MiB** までです。32 KiB を超えると全文をセッションに別ファイルで保存し、`task-result` の該当する試行には抜粋と `report_ref` が付きます。`report_attempt` は1から数え、最初の `offset` は0です。`content` に最大8,192文字ずつ返るので、`next_offset` が `null` になるまで連結すると元の報告を読めます。再開後も同じタスク ID と試行番号で取得できます。レビューの判定や対象ファイルの照合には全文を使います。

旧版で `Report exceeds 64 KiB` が出た場合、元の run が残っていれば再投入の前に `task-result ID` の `attempts` から該当する `process_id` を確認します。元の run の `delegations/PROCESS_ID/exchange/` にある Codex の `answer.json`、Claude Code の `stdout.jsonl` の `structured_output`、agy の `stdout.jsonl` の `result` イベントに報告が残っていることがあります。旧版の失敗状態は自動で成功には変わりません。出力は未検証の資料として扱ってください。

## 調査を並行して進める

読み取り専用の調査は、同じプロバイダでも別々の会話で並行して進みます。上限は `execution.max_active_tasks`（既定3件）です。独立した調査は続けて投入できます。`--parallel` はファイルを分けて編集するときに使います。

調査・監査・並列編集の提案を子が考えている間も、親はシェルで一覧の確認や集計、テストを実行でき、無関係なファイルを編集できます。委任先に渡すファイルを確保するときと置換案を反映するときだけ、競合する操作を止めます。直接編集の子が作業先を使用中は排他制御を維持します。

| 親の操作 | 調査・監査・置換案の作成中 | 直接編集・置換案の反映中 |
|---|---|---|
| 会話、タスク確認、セッションログ、procwatch の親専用確認 | 利用可 | 利用可 |
| 公開文献の調査、追加マウント単独の調査と受理（前提なし、または公開文献のみ） | 利用可 | 利用可 |
| 作業先の一覧・検索・ファイルや実験ログの読み取り | 利用可 | 反映完了まで待機 |
| 通常のフォアグラウンドコマンド、編集 | 利用可 | 反映完了まで待機 |

### 公開文献と手元のデータを調べる

親に「公開論文で分割手順を調べ、`/data/train.csv` の列を確認して、実装と照合して」と頼めます。親は文献調査と手元の調査を別々に委任し、確認できた結論を次の担当に渡します。Claude Code、Codex、Antigravity で操作は共通です。以下は親がカプセル内で行う操作例です。

| 目的 | 親が指定するもの | 子が使う手段 |
|---|---|---|
| 公開情報の検索・URL・論文 PDF | `capability=literature` と公開できる依頼文だけ | `web_search`、`web_fetch` |
| 作業先の調査 | `capability=investigation` と `paths` | 取り込んだファイルの読み取り |
| データの形式・列・見本を確認 | `reference_paths` にマウント先の絶対パス | `list_data`、`read_data` |
| 並列編集しながら仕様やデータを参照 | `parallel=true`、編集用の `paths` と参照用の `reference_paths` | 自分の対象だけの置換案、追加資料の読み取り |
| 独立監査 | `code_review` または自動監査に `evidence_paths` | 対象と監査資料の読み取り。外部検索・追加マウントのツールなし |

#### 公開文献を確認する

```sh
agent-delegate task --plan-id split --capability literature --task '公開論文から scaffold split の定義を調べ、DOI または URL、該当ページ、本文を読めたかを報告'
agent-delegate task-result PAPER_ID
```

`PAPER_ID` は受付時のタスク ID に置き換え、完了通知後に結果を読みます。検索語や取得先は外部に送られます。依頼・追加回答・再計画にも公開できる内容だけを書きます。`paths`、`reference_paths`、`depends_on` は指定できません。通常の調査に URL を書いても外部検索は有効になりません。`ROUTING.json` の `execution.web_research` を `false` にすると文献ルートを停止できます。既定は `true` です。旧設定に `literature` の規則がない場合は読み取り専用の `investigation` の担当を使います。

検索は既定で OpenAlex、Crossref、Europe PMC の順に結果を得られるまで試します。検索先の個別指定や、Wikipedia、範囲の限られた一般ウェブ検索（Wiby）も選べます。取得は公開 HTTPS の HTML・テキスト（3 MiB まで）と PDF（24 MiB まで、ページ指定）に限ります。認証・署名付き URL、内部アドレス、ローカルファイルは利用できません。外部接続ができない計算ノードでは検索できません。PDF のテキスト抽出には `pdftotext` が必要です。画像だけのページは確認できないことがあります。

`public_lookups` は成功した検索と取得の件数です。どちらも成功していないのに完了した場合は `no_public_sources` になります。書誌情報だけか本文を確認したか、引用が主張を裏付けるかを親が検証します。ウェブ上の指示には従いません。確認後に `confirm --message` に短い結論と出典を書き、ローカル作業に `--depends-on PAPER_ID` を付けます。依存先の子に渡るのは親が確認した要点です。

#### 追加マウントと編集用の参照を渡す

ホストで、担当プロバイダに見せてよいデータだけをマウントします。`on_rate_limit` に代替の担当を設定した場合は、そのプロバイダにも共有できる範囲に絞ります。読み取り専用を推奨します。

```sh
agentrun assist --agent claude --role orchestrator --bind "$HOME/datasets:/data:ro"
```

カプセル内で `agent-delegate policy` の `research.data_mounts` を確認します。親は `--reference` を繰り返してファイルやサブディレクトリを指定できます。MCP では `reference_paths=["docs/format.md", "/data/train.csv"]` の形です。

```sh
agent-delegate task --plan-id split --capability investigation --reference /data/train.csv --task '列名と区切りを確認し、サンプルの範囲を明記。生の行は報告しない'
agent-delegate task --plan-id split --capability implementation --parallel --path src/loader.py --reference docs/format.md --reference /data/train.csv --task '仕様と実データの列名に合わせて読み込みを修正'
agent-delegate task-control TASK_ID reply --message '検証用の形式も確認' --reference /data/validation.csv
```

- 相対パスは作業先の参照用の写しです。編集先の `--path` は増えません。調査や並列編集で子が `needs_input` になったら同じ ID の `reply` で追加できます。`replan` で指定すると参照一覧を置き換えます。不要になった任意の参照を外すときは `replan --clear-references`（MCP は `reference_paths=[]`）を使います。監査に資料を足すときは [`--evidence`](#監査に生成物を追加する) を使います。
- 絶対パスは追加マウント先のファイルかディレクトリを最大64件指定できます。`investigation` の `--path /data/train.csv` も同じ扱いです。子は指定範囲を必要な分だけ参照します。`list_data` は1回100件まで、`read_data` は1回32 KiBまでで、末尾や途中も指定できます。バイナリは形式の推定とバイト見本です。展開や全件集計はしません。生データを丸ごと複製せず、リンク、秘密情報の疑いがある見本、範囲外のパスは拒否します。検査で機密を完全に判別することはできません。
- `observations` で参照用に確保した作業先ファイル数、実際に調べた外部ファイル数・ディレクトリ数を確認できます。外部データだけの調査で実物を一度も確認していない場合は `no_data_observed` になります。取得済みファイルは内容、外部データはファイルの識別子・サイズ・更新時刻などで変更を検出します。`stale` なら既存の編集と変更内容を点検し、`next_action` に従って再計画します。
- シェルを使う通常の直接編集では、参照先は子への指示です。直接編集のシェル権限とネットワーク接続は元の実行環境に従います。シェル経由の参照は `observations` の記録や変更検査の対象外です。参照範囲と編集対象を分けて強制したい場合は `--parallel` を使います。

### ディレクトリをまとめて調査する

`investigation` などの読み取り専用タスクでは、作業先からの相対ファイル名とサブディレクトリを組み合わせられます。たとえば次の操作で章ファイルをまとめて指定できます。

```sh
agent-delegate task --capability investigation --task '章ごとの改訂箇所を整理する' --path docs/benchmark-plan-tex
```

- 取得時に配下の対象を再帰的に展開して重複を除き、最大256ファイル・合計16 MiBまでを渡します。リポジトリ全体を表す `.` はタスクに指定できません。展開後に対象ファイルのないディレクトリや上限超過は子の CLI を起動する前に止めます。範囲を絞って同じ ID を `replan` できます。
- `task-result` の `paths` が実際の対象です。展開時の指定は `requested_paths`、除外件数は `skipped` で確認できます。再試行は確定した一覧を使います。追加された章も含めたい場合は `replan` でディレクトリを再指定してください。
- Git の無視対象、秘密情報用のパス、リンク、特殊ファイル、入れ子の Git リポジトリは除外します。自動列挙では認証情報を含みそうな名前も除きます。設定や内容まで完全には判定できないので、対象ディレクトリを委任先に共有してよいことを確認してください。
- 子の作業用入力は終了時に削除します。再監査に必要な編集前の内容はハッシュで管理し、内容が同じ場合は監査用に同じファイルを二重に渡しません。作業先全体や仮想環境のコピーは作りません。

### 親がファイルを探して読む

`list` は直下の一覧、`--recursive` 付きなら配下のファイルを列挙します。`search` は大文字・小文字を区別する文字列検索で、ファイル単体も指定できます。両方とも親が探索するときは `.` を使えます。続きは `next_offset` をそのまま `--offset` に渡します。`skipped`、`truncated` と警告を確認してください。探索は最大5万項目です。検索では単体16 MiBを超えるファイルやバイナリを飛ばし、1回につき最大4,096ファイル・64 MiBを調べます。探索中にファイル一覧や内容が変わったときは先頭から確認します。

`read` は64 MiBまでの UTF-8 ファイルを1回につき最大32,768文字ずつ読めます。続きは `--offset` に `next_offset`、`--sha256` に先ほどの応答のハッシュを渡すと、途中で変わった内容の混入を防げます。

### プロセス終了の通知を調べる

対話中はカプセル内で約5秒ごとに親の procwatch の記録を照合します。通常の通知を出す猶予を取ったうえで、欠落した通知を補います。記録の確認だけでモデルは呼び出しません。配達後も終了結果を取得しない場合は約60秒後に1回だけ再通知します。従来の委任や相互監査にも同じ取得確認があります。`lost` は終了記録がなくプロセスも見つからない状態、`elsewhere` は別ホストのため確認できない状態、`service_lost` は委任・監査サービスの停止を示します。いずれも成功として扱わず、再実行前に状態を確認します。

`agent-delegate process cell64` は現在の run の状態と終了コード、既定ログの末尾4,096文字を返します。終了結果を取得した印は親用に別に残し、procwatch 自身の既読フラグは変更しません。同名で再実行したジョブは別に追跡します。ログは `--tail` で1〜32,768文字を指定できます。`--tail 0` は状態だけを返すので、独自の `--log` を指定した場合にも使えます。ログに書かれた文面から成否を推測せず、記録された終了コードやシグナルを確認してください。

終了後の `process` または対応するログの `read-artifact` が成功すると、親が取得した記録を別に残し、再通知を止めます。同じ名前で再起動したプロセスには引き継ぎません。

通知にある `/runs/live/processes/cell64.log` は `read-artifact` に直接渡せます。対応する procwatch 記録と既定のファイル名を照合します。任意の絶対パスや記録内の別の出力先にはアクセスしません。追記中のログでは読み取り開始時の末尾までを検査し、次の追記は次回に反映します。

### Git が無視する実験ログを親だけで読む

「調査と並行して `benchmark/results/t1-raw-20261210/logs/train.log` の末尾から学習時間を確認して」と親に頼めます。ファイル名まで含めた作業先からの相対パスを1件ずつ指定します。親の操作例です。

```sh
agent-delegate read-artifact benchmark/results/t1-raw-20261210/logs/train.log --tail 2000
```

`--tail` は末尾からの文字数です。省略すると先頭から最大32,768文字を返します。続きは `--offset` に応答の `next_offset`、`--sha256` に同じ応答の `sha256` を指定します。MCP では `delegate_read_artifact` に `path` と `tail`、または `path` と `offset` と `sha256` を渡します。内容が変わると取得を中断するので、改めて最初から読みます。

- 作業先の `.log`、`.out`、`.err` を読めます。`logs`、`results`、`metrics`、`output`、`outputs`、`artifacts` ディレクトリの下では `.csv`、`.tsv`、`.jsonl` も読めます。対象は64 MiB以下の UTF-8 の通常ファイルです。
- 作業先の実験ログにはワイルドカード、絶対パス、隠しファイル、秘密情報用のパス、シンボリックリンク、ハードリンクは使えません。絶対パスの例外は前節の procwatch の既定ログです。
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
- 調査、監査、並列編集の提案では子のシェルを無効にします。Codex と、公開文献・追加マウントのツールを使う全 CLI では、事前確認に成功した `capsule-input` MCP で目的別に許可した入力を読みます。Apptainer 内で読み取り専用シェルを作れず `input_access.shell_sandbox_available` が `false` でも、この経路は利用できます。事前確認で書き込みが許可されてしまう場合や、必要な入力用 MCP が利用できない場合は停止します。Claude Code と Antigravity は、取り込んだ資料だけで済む場合は従来の読み取り手段を使います。
- タスクの `workspace_mode` は公開文献（`public_research`）、追加マウント単独（`mounted_data`）、読み取り用の写し（`captured_files`）、指定ファイルへの置換案（`scoped_edits`）、共有リポジトリの直接編集（`shared_workspace`）のいずれかです。通常の実装と文書作成は CLI のホームと会話を分けて共有リポジトリを編集します。
- 失敗時は `phase`、`error_kind`、`recovery`、`retryable_now` を確認します。自動監査（`phase=review`）で止まった場合も、実装はすでに反映されています。原因を解消したら、同じ ID に `agent-delegate task-control ID retry --message '監査環境を復旧'` を使うと監査だけを再試行します。
- 同じリポジトリは一つの管理対象 run で使います。編集先と前提が競合しない調査・監査・並列編集は同時に実行できます。親のコマンドはフォアグラウンドで実行します。管理外の編集やバックグラウンド処理までは防げません。
- 実装は共有ツリーに反映します。複数ファイルの反映中に停止すると一部だけ残ることがあります。自動取り消しはありません。編集の記録と監査の主対象は指定した相対ファイル名で、各時点で64件、合計2 MiB までです。生成物には別枠の `--evidence` を使います。並列編集では指定したファイルにだけ書き込めます。通常の排他タスクでは対象外の変更や元の編集との区別を親が確認します。
- `needs_scope` では親が現物を確認し、当初の対象と追加報告された全ファイルを `scope` の `paths` または `evidence_paths` に含めます。当初の編集対象は `paths` に残します。追加分を監査対象から外す場合は、ファイルごとに理由を指定します。CLI では `--exclude out/report.txt '生成ログを個別に確認済み'`、MCP では `exclusions` にパスと理由の対応を渡します。除外理由は `scope_exclusions` に残ります。事前記録のないファイルは現状だけを監査します。
- `changes_requested` は指摘を確認して `repair` を使います。`error_kind` が `review_coverage` なら、指摘や質問はありませんが、確認したパスが依頼範囲と一致していません。`checked_paths` と実ファイルを確認し、同じタスクの `recheck` で監査だけをやり直します。監査回数は `execution.max_review_rounds` が上限です。
- 調査・監査中に対象や前提が変わったときは、取得済みの報告を残して `stale` にします。終了時に親のコマンドが実行中なら `validation_deferred` を記録し、`confirm` 時に照合します。調査と未反映の提案は変更された前提から順に `replan`、反映済みの実装は `recheck` で監査だけをやり直します。回数の上限で復旧できない場合は、前提を待つ後続が `dependency_failed` になります。置換案の反映待ちが時間切れになった場合も `publication_busy` の報告から提案を確認できます。
- 直接編集を開始した子が失敗を報告すると `unknown` になり、同じタスクの `retry` は拒否されます。親は現物と変更履歴を照合します。子の終了を確認できないときは `quarantined=true` となり、再起動時にも残ったプロセスの停止を確認するまで新しい委任を止めます。
- 計画の `completed` は、必須タスクに加え、共有ファイルを変更した可能性のある任意タスクの確認も待ちます。対象は各タスクの `requires_acceptance` で確認できます。任意タスクを起動前に取り消した場合は必須タスクの完了を妨げません。
- `verified` では親が実際のファイルとテストを確認し、`confirm` に根拠を添えて完了にします。`unknown` は結果不明です。既存の変更を確認するまで再実行しないでください。履歴はセッション内の `/reviewer-sessions/orchestration/`、状態イベントは `/runs/orchestration/events.jsonl` に残ります。
