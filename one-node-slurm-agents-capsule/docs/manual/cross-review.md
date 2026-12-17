# エージェント同士で監査する

作業中のエージェントの成果を、別のエージェントに対話しながら監査させる機能です。

[← 会話履歴を残す・探す](history.md) ・ [← 目次](../USER_MANUAL.md) ・ [作業を別のエージェントに任せる →](delegation.md)

## この章の内容

- [対話による相互監査](#対話による相互監査)
  - [監査の依頼と質疑応答](#監査の依頼と質疑応答)
  - [監査担当のモデル](#監査担当のモデル)
  - [ホストから対話を確認する](#ホストから対話を確認する)
  - [修正・反論後の再監査](#修正反論後の再監査)
  - [対象ファイルと制限](#対象ファイルと制限)
  - [中止・継続・一括実行](#中止継続一括実行)
  - [委任した作業のパッチの監査](#委任した作業のパッチの監査)
  - [設定と保存先](#設定と保存先)
  - [相互監査の検証](#相互監査の検証)

## 対話による相互監査

作業エージェント（Claude Code・Codex・Antigravity のどれか）の作業を、ほかのエージェントに監査させられます。依頼ごとに監査担当を選べ、2 つの監査担当へ同時に依頼することもできます。共通スキルの `cross-review` が、監査依頼、質問への回答、修正・反論後の再監査を案内します。監査は作業中の Slurm ジョブに割り当てられた資源で実行し、追加のジョブは投入しません。

監査担当の認証情報を投入元ホストで準備してください。既にログイン済みなら `agentrun auth import --all` で登録できます。Antigravity の場合は、ホストの `agy` でログインしてから `agentrun auth import --agent antigravity` を実行します（`agentrun auth login --agent antigravity` は `agy` を起動します。ログイン後に `/exit` で終了してください）。保存するのは `~/.gemini/antigravity-cli/` の `antigravity-oauth-token` と `installation_id` だけです。監査担当の認証がなくても通常の作業は開始できますが、その監査担当への依頼は認証不足（`missing_authentication`）として失敗します。実行中にホストで `agentrun auth login` か `agentrun auth import` を実行すると、実行中の run にも反映され、次の監査依頼から新しい認証を使います（[認証情報の登録](setup.md#認証情報のセットアップ初回必須) を参照）。

作業エージェントには `cross-review` の MCP サーバーを自動登録します。MCP は、エージェントから監査用のツールを呼び出すための接続方式です。監査用 CLI は最初の依頼時に導入し、その実行中は再利用します。監査側で更新された認証情報は、変更があった場合だけ既存の認証保存経路へ戻します。会話履歴の保存領域には認証情報を含めません。

### 監査の依頼と質疑応答

コンテナ内の作業エージェントに、例えば「cross-review を使って、この変更と研究上の主張を監査して」と依頼します。監査エージェントから質問が届くと、作業エージェントが理由と証拠を回答し、同じ監査会話を続けます。

監査担当を省略すると、Claude Code の作業は Codex、Codex の作業は Claude Code、Antigravity の作業は Codex が監査します。MCP の `reviewers`、CLI の `--reviewers codex,antigravity` で依頼先を指定できます。複数を指定した場合は監査担当ごとに別の `review_id` と `review_thread_id` が返り、それぞれ独立に回答・再監査します。同じ監査担当で同時に進められる会話は 1 つです。一方の認証切れや中止は、もう一方を止めません。

質疑応答の途中では対象ファイルを変更せず、判定が返ってから修正や反論を行います。ラウンド数・質疑応答数に上限はありません。現在の変更について合意するか、ユーザーが中止するまで質問・回答・修正・再監査を続けられます。承認後にさらに変更した場合は、その変更も再監査してください。

CLI と MCP は同じ監査状態を扱います。CLI では、コンテナ内で次のように操作します。

```bash
agent-review run --request-id initial-review --kind research \
  --brief /runs/artifacts/review-brief.md --include /runs/artifacts/metrics.json
agent-review wait REVIEW_ID          # 質問が来るか終わるまで待ち、短い要約と次の操作を表示
agent-review events REVIEW_ID --after 0
agent-review reply REVIEW_ID --request-id answer-1 \
  --message '{"answers":[{"question_id":"q1","answer":"..."}]}' --wait
agent-review recheck REVIEW_ID --request-id recheck-1 \
  --response /runs/artifacts/review-response.json --wait
agent-review status REVIEW_ID
```

回答と応答は、ファイル（`--message-file`・`--response`）でも、その場の JSON（`--message`・`--response-json`）でも渡せます。`--reply-to`（質問の `message_id`）は省略でき、そのとき待っている質問への回答になります。指摘のなかったラウンドの再監査では、応答を省略できます。`events` は既定で新しい出来事を最大 20 秒待ちます（MCP と同じ）。

作業フォルダが git のリポジトリでない（またはコミットが 1 つもない）ときは、brief と `include` に書いたファイルだけを写して監査します（差分はありません）。このとき `include` は必須です。

`--brief` / MCP の `brief` は、本文ではなく既存の UTF-8 ファイルのパスです。本文を渡した場合、存在しないパス、空ファイル、文字コードやサイズの不適合は、レビュワー起動前に検証して理由を返します。

イベント取得で返された `cursor` を、次回の `--after` に指定します。新しい操作には新しい `request_id` を使い、同じ操作を再送する場合だけ同じ ID を使います。形式や中身の誤りで弾かれた操作は記録に残らないので、直して同じ ID のまま送り直せます。エラーには、どの項目（例: `message.answers[0]: missing field(s) answer`）やどの ID・パスが悪いかが入ります。回答（`review_reply`）で必須なのは `answers` の `question_id` と `answer` だけで、`evidence`・`include`・`questions` は省略できます。`evidence` には、スナップショット内のパス（`source/train.py`）のほか、元のパスやリポジトリ内のパス（`train.py`）、同じ回答の `include` に書いたパスも使えます。`include` にはファイルを指定します（フォルダは指定できません）。`include` で足せる資料は、1 ラウンドのすべての回答の合計で 32 MiB までです（スナップショット本体は数えません）。弾かれた回答の `include` は取り込まれずに残らないので、同じファイルをそのまま付け直せます。再監査（`review_recheck`）の各応答の `evidence` も省略できます。MCP で開始した監査に CLI で回答することもできます。MCP の接続が切れても、実行管理サービスが動いていれば CLI から同じ会話を続けられます。

回答ファイルの例です。`evidence` には、進行中のラウンドの `/runs/reviews/workspace/<監査担当>/manifest.json` に記録されたコピー内の相対パスを指定します。新しい証拠を追加する場合は、`include` に元のファイルを明示します。取得したパスとハッシュは、追加の取得対象一覧に記録します。

環境や読み取りの障害について監査エージェントが質問する場合は、`evidence` を空配列にし、質問本文と `limitations` に原因を記します。根拠欄に説明文や元の `/workspace/...` のパスを書くと、不正な参照として拒否されます。監査エージェントの質問・結果では、`manifest.json` や `diff.patch` など、実行管理側が取得した文脈ファイルも根拠として参照できます。

```json
{
  "answers": [
    {
      "question_id": "q1",
      "answer": "回答と根拠",
      "evidence": ["source/evaluation.py"]
    }
  ],
  "questions": [],
  "include": []
}
```

対話セッションでは、監査担当からの質問や結果、失敗、時間切れが約3秒後も未確認なら、作業エージェントの受信箱に `［相互監査の通知 日時］` が届きます。`wait`、`status`、`events` でその更新を先に取得した場合は通知を省きます。通知は監査 ID と状態を伝えます。監査内容は `agent-review status REVIEW_ID` で確認します。

対話中の親は、独立した作業がなくなったら応答を終えて通知を待ちます。自動復帰が使えない場合は `agent-delegate wait-any --timeout 300` を単独で前面実行できます。監査の質問や結果に加え、委任・procwatch の更新も受け取れます。`wait-any` 自体は結果を取得済みにしません。対話中の `agent-review wait`（`--timeout` 省略時）と `--wait` 付きの操作でも、いずれかの更新または約300秒でその時点の状態を返します。`running` や `prepared` は引き続き実行中です。監査そのものは中断しません。配達後も結果を取得しない場合は約60秒後に1回だけ再通知します。[待機と通知の確認方法](orchestration.md#結果を待つ間の動作)も参照してください。

### 監査担当のモデル

利用できるモデルは CLI の更新で変わるため、作業エージェントは依頼の前に `review_models`（CLI では `agent-review models --reviewers codex`）で現在の一覧を取得します。各監査担当 CLI から、モデルの `id`・説明・対応する effort と、起動時に設定された値（`configured`）が返ります。初回は監査担当 CLI の導入を伴うため数分かかる場合があります。一覧は 10 分間キャッシュします。一覧の取得はモデルを呼び出しません。

| 監査担当 | 一覧の取得元 | effort |
| --- | --- | --- |
| Codex | `codex debug models`（一覧表示用のモデルだけ） | モデルごとの対応値から選ぶ |
| Claude Code | SDK の初期化応答 | モデルごとの対応値から選ぶ。`opus` などの別名と正式名のどちらも指定できる |
| Antigravity | `agy models` | モデル ID に effort が含まれるため指定しない |

モデルと effort は、次の優先順位で決まります。

1. ユーザーが会話で指定した値（作業エージェントは `model_source: "user"` を付ける）
2. 起動時の環境変数 `AGENT_REVIEW_<監査担当>_MODEL` / `_EFFORT`
3. 作業エージェントが一覧の説明から選んだ値
4. 各 CLI の既定値

環境変数を設定した項目を、作業エージェントの判断で上書きすることはできません。MCP では `review_start(..., reviewers=["codex"], models={"codex": "<id>"}, efforts={"codex": "<effort>"})`、CLI では `agent-review run ... --reviewers codex --model codex=<id> --effort codex=<effort>` のように監査担当ごとに指定します。再監査（`recheck`）は前ラウンドの選択を引き継ぎ、変える場合だけ `model` / `effort` を渡します。

一覧にないモデルや対応していない effort は、監査担当 CLI を起動する前に `error_kind: invalid_model` で失敗します。`recovery.available_models` から選び直し、`review_retry` / `agent-review retry REVIEW_ID --request-id ID --model MODEL` で同じラウンドを再試行できます。取得済みのスナップショットと未送信の回答は保持します。一覧を取得できない場合はモデルの存在判定を CLI に任せ、CLI が拒否した場合も同じく `invalid_model` になります。

選択値とその出典は `model_selection`、実際に使われたモデルは `model_used` に記録し、`report.md` にも出力します。

### ホストから対話を確認する

監査担当と作業エージェントのやり取りは、ホストの別ターミナルで読めます。読み取り専用の表示で、実行中の監査には影響しません。

```bash
agentrun reviews                       # latest run の監査一覧（番号付き）
agentrun reviews 1                     # 1 番のスレッドの対話全体
agentrun reviews --follow              # 進行中のスレッドだけを追跡
agentrun reviews --follow --reviewer antigravity
agentrun reviews RUN_ID 2              # run を指定する場合
```

```text
run-20261031-201955 の相互監査（1スレッド、進行中 0）
 No  reviewer     state              rounds  latest                   started         model
  1  antigravity  終了                    1  approve                  10-31 20:20:09  gemini-3.8-flash-low (agent)
```

`--follow` は、開始時に進行中のスレッドと、その後に始まった監査を追跡します。2 つの監査担当へ同時に依頼した場合は、各行に `codex#2` のような監査担当と番号を付け、時刻順に表示します。各スレッドの終了時には判定を表示します。Ctrl+C で終了します。番号の代わりに `thread-` / `review-` で始まる ID の先頭も指定できます。表示前に端末制御文字を取り除きます。

### 修正・反論後の再監査

監査担当ごとに会話を 1 つだけ使います。再監査も、新しく `review_start` した監査も、同じ監査担当の直前の会話を再開するため、監査担当は以前の確認内容を覚えています。会話を再開できない場合（削除された、長すぎる、古い形式など）は、自動で新しい会話に切り替えて続行し、`new_session` イベントを記録します。同じ作業の次の対象は、新しいスレッドを立てずに `review_recheck` に新しい `brief` / `include` を渡して依頼できます。

認証切れ・認証不足（`missing_authentication`）・利用制限・時間切れ・一時的な CLI の失敗・入力読み取りの準備失敗で止まったラウンドは、新しい監査を始めずに `review_retry` / `agent-review retry REVIEW_ID --request-id ID` で同じラウンドを再試行できます。ホストで `agentrun auth login` した後の再開もこの方法で行います。これらの失敗には、理由と再試行コマンドを示す `recovery` が付きます。

再監査は同じ `review_thread_id` の中で、新しい `review_id` を発行します。`recheck` / `review_recheck` の返り値から新しい `review_id` と `cursor` を受け取り、以後の状態確認・イベント取得・回答にはその ID を使ってください。以前の ID を参照すると、前ラウンドの確定済みの結果が返ります。

以前のすべての `finding_id` に対して、次のいずれかと理由・証拠を記録します。

| 値 | 意味 |
| --- | --- |
| `fixed` | 指摘を受けて修正した |
| `disputed` | 指摘に反論する |
| `deferred` | 対応を保留する |

```json
{
  "responses": [
    {
      "finding_id": "f1",
      "action": "disputed",
      "reason": "反論と根拠",
      "evidence": ["source/evaluation.py"]
    }
  ]
}
```

監査エージェントは、各指摘を `resolved`（解消）、`withdrawn`（撤回）、`unresolved`（未解消）、`insufficient_evidence`（証拠不足）で再判定します。作業エージェントが対応済みと宣言しただけでは、指摘を解消した扱いにしません。

失敗やキャンセルで結果の出なかったラウンドのあとに再監査するときは、結果を持つ直近のラウンドの指摘に応答します。`response` を省くと、失敗したラウンドを始めたときに送った応答を使います。合わない応答はエラーになり、エラーには元のラウンドの ID が入ります。監査担当はそれらの指摘を引き続き判定します（`prior/review.json` の `result_review_id` が、指摘の出どころのラウンドです）。

前回からの変更は `prior/changes.json` と `prior/changes.patch` に入ります（差分は `git diff --no-index` で作ります）。片側が 4 MiB または 2 万行を超えるファイル、全体で 120 秒の期限を過ぎた分、入力の上限に収まらない差分は、`changes.json` の項目に `diff_omitted` を付けて行ごとの差分を省きます。監査担当は、そのファイルを全部読みます。再監査をキャンセルすると、差分の作成も止まります。

### 対象ファイルと制限

Git で追跡しているファイル、`.gitignore` で除外されていない未追跡ファイル、作業開始時のコミットからの差分を取得します。`.gitignore` で除外したファイルや `/runs` 以下の成果物が必要な場合は `--include` で明示してください。`--base COMMIT` で比較元を、`--exclude 'path/pattern/*'` で対象外のファイルを指定できます。作業開始時にコミットがなかったリポジトリでは、`--base` を省略すると最初のコミットを比較元にします。

除外したファイルは取得対象一覧に記録します。画像や PDF などのバイナリも取得します。Claude Code はファイルの読み取り機能で画像と PDF を確認します。Codex は PNG・JPEG・GIF・WebP の画像を確認し、PDF は `poppler-utils` で 1 ページずつ本文の文字または PNG 画像に変換して確認します。Antigravity は、そのファイル読み取り機能が対応する形式だけを読めます（画像・PDF への対応は確認していません）。変換は取得済みのコピーに対してだけ行います。確認できないバイナリが主張の裏付けに必要な場合、監査担当は網羅性を不完全として扱います。秘密情報、キャッシュ、シンボリックリンクを経由する入力は受け付けません。Git で追跡しているシンボリックリンクはたどらずに除外し、`excluded` に記録して続行します。サブモジュール、未追跡の入れ子のリポジトリ、名前が UTF-8 でないファイルも、失敗にせずに除外し、理由を付けて `excluded` に記録して続行します。

秘密情報として取り込まないのは、次のようなものです。Git で無視していなくても取り込まず、`include` でも指定できません（公開鍵の `id_rsa.pub` などは対象外です）。

- `.env`・`.env.*`・`*.env`・`.envrc`、`.netrc`、`.git-credentials`、`.npmrc`、`.pypirc`、`.pgpass`
- `id_rsa`・`id_ed25519` などの SSH の秘密鍵、`*.pem`・`*.key`・`*.p12`・`*.pfx`・`*.jks`
- `credentials.json`・`*credentials*.json`・`service-account*.json`・`client_secret*.json`、`secrets.yaml` など、`*.tfstate`
- `secrets/`・`.secrets/`・`.kube/`・`.docker/` の下のすべて（ソースのフォルダが `secrets/` という名前でも外れます）

v1.0.0 以前に作ったラウンドの入力に、こうした名前のファイルが入っていることがあります。そのラウンドは適用可否が `stale` になり、そのファイルは `capsule-input` の一覧にも出ません。続けるときは `recheck` で新しいラウンドを始めます。

上限は 1 ファイル 64 MiB、入力全体で 512 MiB、1 万ファイルです。メタデータと差分の領域を確保するため、コピーするファイル本文は通常 448 MiB までです。

ブリーフと `include` で明示した資料を先に取得し、次に変更ファイル、残りの追跡ファイルを取得します。自動取得するファイルが単体・合計のサイズ上限を超えた場合は、パス・理由・サイズを `manifest.json` の `omitted` に記録して続行します。明示した資料のサイズ超過、シンボリックリンク、存在しないパス、コミットでない `--base` は、監査担当を起動する前に依頼の時点でエラーとして返します。上限を超える成果物は、その元になる LaTeX や CSV を指定してください。差分も最大 64 MiB と全体の残容量で制限し、バイナリの完全な Git パッチは生成しません。取得漏れがある状態での完全な承認は拒否します。監査担当には取得漏れの一覧と前回の指摘 ID を渡し、承認できない条件を伝えます。

監査担当の返答が書式や規則（前回の指摘への判定の漏れ、条件に合わない承認、存在しない根拠ファイルなど）に違反した場合は、作業エージェントに失敗を返す前に、理由を添えて同じ会話で 2 回まで修正を求めます。`agentrun reviews` では「出力の修正を依頼」として表示します。

### 中止・継続・一括実行

監査を中止する場合は `agent-review cancel REVIEW_ID --request-id cancel-1` を使います。

ラウンド数と質問往復数の上限、返信待ち期限、監査全体の期限、累計実行時間の上限はありません。`recheck` で第 3 ラウンド以降も続けられます。互換用の `extend` / `review_extend` は残しますが、上限の変更や追加承認は不要です。残り回数の項目 `remaining_rounds` / `remaining_exchanges` は `null`（無制限）を返します。

ジョブが途中で延長される場合に備え、起動時の `SLURM_JOB_END_TIME` を監査の固定期限には使いません。Slurm ジョブや親セッションの終了、明示的なキャンセルでは監査も停止します。

`agent-review run --one-shot --wait ...` は、質疑応答なしでまとめて監査する形式です。対話が使えない場合に自動で切り替わることはありません。

### 委任した作業のパッチの監査

[作業を別のエージェントに任せる](delegation.md)とき、`--review auto`（または監査担当の名前）を付けて始めると、委任のランタイムが、ターンごとの新しいパッチの監査をこの相互監査のサービスに頼みます（[パッチを自動で相互監査にかける](delegation.md#パッチを自動で相互監査にかける)）。

- 依頼は、質疑応答のない one-shot の `code` の監査で、`request_id` は `delegation-<委任の ID>-turn-<ターン>` です。資料は `/runs/artifacts/delegations/<ID>/review/turn-<N>/` の `brief.md`・`result.patch`・`changes.json` です。監査で撮るスナップショットには、このパッチの変更は入っていません。
- `auto` は、作業エージェントでも委任先でもない、ログインしている監査担当を選びます。モデルと effort は、上の[設定](#設定と保存先)の `AGENT_REVIEW_<監査担当>_MODEL` などか、各 CLI の既定です。
- 対話セッションでは未確認の監査結果が受信箱に届きます。作業エージェントは通知を受け取るか、委任の結果に出る監査の ID を `agent-review wait REVIEW_ID --timeout 540` で待ち、指摘を読みます。この監査は `review_recheck` しません（同じ古いパッチをもう一度監査し、その監査担当がふさがって、委任の次のパッチを監査できなくなるため）。直してほしい点は `reply` で委任先に伝え、次のパッチがまた監査されます。
- 同じ監査担当の監査が動いている間にターンが終わると、そのターンの監査は始まりません。委任は失敗にならず、委任の結果の `review_error` に理由が残ります。

委任先が `/workspace` そのもので作業している（`in_place`）間に監査を始めると、監査のスナップショットに作りかけの変更が入るかもしれないので、`review_start`・`review_recheck`・`agent-review run`（`--wait` を付けたときも）の答えに `warning` が付きます。

### 設定と保存先

起動前に投入元ホストで次の環境変数を設定すると、コンテナへ引き継ぎます。

| 変数 | 内容・既定値 |
| --- | --- |
| `AGENT_REVIEW_CODEX_MODEL` / `AGENT_REVIEW_CLAUDE_MODEL` / `AGENT_REVIEW_ANTIGRAVITY_MODEL` | 監査担当ごとのモデル。設定するとユーザーの指定として扱い、作業エージェントは上書きできない。未指定なら作業エージェントの選択、それもなければ各 CLI の既定値 |
| `AGENT_REVIEW_CODEX_EFFORT` / `AGENT_REVIEW_CLAUDE_EFFORT` / `AGENT_REVIEW_ANTIGRAVITY_EFFORT` | 監査時の推論強度。導入された CLI が対応する値を指定。Antigravity はモデル ID に effort が含まれるため通常は不要 |
| `AGENT_REVIEW_ACTIVE_TIMEOUT` | CLI を 1 回呼び出す際の任意の時間制限（秒）。既定は `0`（無制限）。累計時間には適用しない |

`AGENT_REVIEW_MAX_EXCHANGES` / `AGENT_REVIEW_REPLY_TIMEOUT` / `AGENT_REVIEW_THREAD_TIMEOUT` は廃止しました。以前の `launch.json` に残っていても、resume 時に無視します。有効なモデル・effort・単発 CLI の時間制限は保存済み設定から復元するため、コンテナの `--cleanenv` で失われません。

状態や判定は、次のように区別します。

| 値 | 読み方 |
| --- | --- |
| `success` | 判定を受け取れたという意味で、承認されたとは限らない |
| `approve` | 承認の判定。ただし、適用可否が `stale` や `incomplete` なら完了の根拠にはできない |
| `waiting_reply` | 質問への回答待ち |

初期版の監査は静的な確認です。学習やテストを独立に実行した保証は含みません。

各ラウンドの記録はスレッドごとにまとめ、`/runs/reviews/THREAD_ID/REVIEW_ID/` に保存します（以前の版で作った `/runs/reviews/REVIEW_ID/` もそのまま読めます）。`conversation.md`、`events.jsonl`、`review_findings.json`、`report.md`、`response.json` と、発言ごとのログが含まれます。監査担当が読む入力は `/runs/reviews/workspace/<監査担当>/` に置き、次のラウンドが始まると前ラウンドの入力をそのラウンドの `input/` へ移します。

CLI が保存する元の履歴は、既存のセッション保存領域の `reviewers/PROVIDER/` に分け、作業セッションの再開対象には含めません。終了後は、ホスト側の履歴保存処理で作業エージェントと監査担当の会話（Antigravity を含む）と監査対話を `~/.agentrun/history/` の Markdown・SQLite に集約します。監査対話は `/runs/reviews/THREAD_ID/REVIEW_ID/conversation.md` と `events.jsonl` にも記録されます。

MCP に必要なパッケージは、`mcp==1.26.0` を指定した uv 環境に取得し、`/cache/uv` を使います。初回は配布先への接続が必要です。イメージの再ビルドは不要です。詳細は[相互監査の設計書](../CROSS_AGENT_REVIEW_DESIGN.md)を参照してください。

Codex のレビュワーには、スナップショット内だけを対象にした `capsule-input` MCP を渡します。利用できる操作はファイル一覧、UTF-8 テキストの行指定読み取り、文字列検索です。元の作業領域へのアクセス、範囲外のパス、シンボリックリンク、書き込みは受け付けません。`sandbox_mode="read-only"` は維持するため、内側の `bwrap` が起動できない環境でも、この読み取り経路を使って監査できます。

モデルを呼ぶ前に読み取りMCPを検査し、失敗時は `input_reader_unavailable` として停止します。モデルによる判定は開始しません。シェルの sandbox の検査結果は `input_access`、詳細は `/runs/reviews/runtime/codex/probe-inputs/` と `probe-sandbox/` に保存します。`bwrap` の起動失敗を検出した場合はシェルを使わずMCPで読み取り、無制限実行へ切り替えることはありません。sandbox が書き込みを許してしまうなど、制限を検証できない異常は停止します。

Antigravity の監査担当は、スナップショットのディレクトリ内の読み取りだけを許可した設定で起動します。コマンド実行、書き込み、URL の読み取り、MCP は設定で拒否し、さらに PreToolUse hook（`runtime/agentrun/review_hook.py`）が読み取り系ツールと回答提出用の `finish` 以外を拒否します。読み取り系ツールでも、スナップショット外のパスは拒否します。hook が判定できない入力も拒否します。`agy` 自体は監査用の HOME に最新版を導入するため、イメージの再ビルドは不要です。

新しいシステムイメージには Ubuntu の `bubblewrap` パッケージを追加し、起動時は `/dev/full` を明示的に渡します。これらはシェルの sandbox の互換性を改善する変更です。専用MCPによる読み取り経路は既存イメージでも利用でき、システム版 `bubblewrap` の追加にはイメージの再ビルドが必要です。

### 相互監査の検証

外部モデルを呼ばないローカルテストは、このリポジトリのルートから実行します。MCP の標準入出力による通信も検証します。

```bash
uv run --no-project --with mcp==1.26.0 python -m unittest discover -s tests -p 'test_cross_review*.py' -v
uv run --no-project python -m unittest discover -s tests -p test_review_launch.py -v
```

実環境では、監査担当の認証を準備し、`agentrun assist --agent claude`・`--agent codex`・`--agent antigravity` をそれぞれ起動します。小さな Git リポジトリの変更について `cross-review` を依頼し、どの組み合わせでも質問への回答、修正・反論後の再監査まで進めてください。会話 ID、権限制限、作業エージェントの成果物、終了後の集約履歴を確認します。この試験では、実際のモデルの利用枠を消費します。

---

[← 会話履歴を残す・探す](history.md) ・ [← 目次](../USER_MANUAL.md) ・ [作業を別のエージェントに任せる →](delegation.md)
