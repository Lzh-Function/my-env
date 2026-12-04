# スキル・拡張・道具を足す

エージェントが使うスキル、agentrun の外のツールを足す拡張、コンテナに入っている Rust と LaTeX です。

[← エージェントの設定を変える](configuration.md) ・ [← 目次](../USER_MANUAL.md) ・ [困ったとき・動作の確認 →](troubleshooting.md)

## この章の内容

- [スキルの管理](#スキルの管理)
  - [外部スキルの取り込み](#外部スキルの取り込み)
  - [標準搭載スキルの一覧](#標準搭載スキルの一覧)
  - [research-latex による研究文書の作成](#research-latex-による研究文書の作成)
  - [personal-slides による自分流のスライド作成](#personal-slides-による自分流のスライド作成)
  - [yomiyasu による日本語の推敲](#yomiyasu-による日本語の推敲)
  - [natural-japanese による日本語文書の作成と推敲](#natural-japanese-による日本語文書の作成と推敲)
- [拡張（agentrun の外のツール）](#拡張agentrun-の外のツール)
- [Rust と日本語 LaTeX](#rust-と日本語-latex)

<a id="skills-maintenance"></a>

## スキルの管理

共通スキルは以下に置きます。

```text
common/skills/
```

既存スキルの中身だけを編集する場合、通常同期は不要です。

```bash
agentrun validate
```

スキルディレクトリを追加・削除した場合は、シンボリックリンク更新のため同期します。

```bash
agentrun sync-claude
agentrun sync-codex
agentrun sync-antigravity
agentrun validate
```

<a id="公開-skills-の取り込み"></a>

### 外部スキルの取り込み

`skills/<name>/SKILL.md` というレイアウトを持つ外部リポジトリ（ローカルパス、または GitHub URL）から、`common/skills/` へ一括で取り込めます。

```bash
# ローカルの取り込み元ディレクトリから: SOURCE_DIR/skills/ 配下の全サブディレクトリを取り込み（SKILL.md がないものはスキップ）
agentrun skill-install ../some-skills-repo

# GitHub URL を直接渡す場合: 一時ディレクトリに履歴を浅く複製 -> skills/* だけ common/skills/ へコピー -> 複製したリポジトリを削除
agentrun skill-install https://github.com/softaworks/agent-toolkit.git

# 特定のスキルだけ選んで取り込み（ローカル/URL どちらでも可）
agentrun skill-install https://github.com/softaworks/agent-toolkit.git react-dev mui

# 既に common/skills/<name> が存在する場合は上書きしない（--force で上書き）
agentrun skill-install ../some-skills-repo react-dev --force
```

URL 判定は `http(s)://`・`git@`・`ssh://`・`git://`・`*.git` のいずれかにマッチした場合で、この場合のみ `git clone --depth 1` を一時ディレクトリに対して行い、コピー完了後に即座に削除します（`common/skills/` にはクローン全体ではなく `skills/*` の中身だけが残ります）。取り込みに成功したスキルが1件以上あれば、内部で `sync-claude` / `sync-codex` を自動実行します。取り込み後は `agentrun validate` で確認してください。

<a id="デフォルト-skill-の解説"></a>

### 標準搭載スキルの一覧

`common/skills/` に含まれるスキルとその役割を以下に示します。各スキルは `SKILL.md` として格納されており、冒頭の定義 (`name:` / `description:`) によってエージェントがいつ参照すべきかを判断します。

| スキル | 説明 |
| ----- | ---- |
| `uv` | Python プロジェクト・パッケージ・スクリプトの管理に使う `uv` コマンドのガイドです。`uv add`/`uv run`/`uvx` の使い分けや、仮想環境の作成・管理方法を説明します。 |
| `agentrun-contract` | agentrun コンテナ内でエージェントが書くべき出力ファイル・フォーマット・書き込みタイミングの一覧です。`live/status.json`・`artifacts/report.md` などの必須ファイルとモード別の追加要件、`verify-run` が何をチェックするかを記述します。 |
| `ruff` | Python ファイルを編集した後の静的検査・整形手順です。`record_file_changes.py` フックは変更の記録だけでフォーマッタを自動実行しないため、`uvx ruff check --fix` と `uvx ruff format` を手動実行する必要があることを説明します。 |
| `experiment-report` | `experiment`・`campaign` の各モードで書くべきモード固有ファイルのスキーマです。`artifacts/proposed_next.yaml`・`artifacts/proposed_train.sbatch` のフォーマットを記述します。 |
| `pytest` | `uv run pytest` によるテスト実行と、結果を `/runs/live/stdout.log`、`artifacts/metrics.json` に記録する方法を説明します。プロジェクトのテストには uv を使い、システム Python はコンテナの起動やフックなどの基盤処理に使います。 |
| `research-latex` | 学術論文・技術報告書・モノグラフのテンプレートを使い、日英の研究文書を PDF にします。LuaLaTeX、Biber、構造検証、目視確認用のページ画像生成に対応します。付属の例は架空のデータです。 |
| `personal-slides` | 自分のテンプレートと過去に手作りしたスライドを「スライド置き場」に取り込み、作り方（構成・タイトルの書き方・情報量・配色・図の置き方）を学んだうえで、似た過去スライドを複製・差し替えして新しい資料を作ります。 |
| `yomiyasu` | 意味を保ちながら日本語を推敲します。文章の点検と修正前後の比較に使うツールを含みます。数値や研究上の主張の正しさは、別途検証します。名前を出して頼んだときだけ使います。 |
| `natural-japanese` | 議事録・レポート・ガイド・PR の説明文などの仕事の日本語文書を、自然で読みやすく書く・直すためのスキルです。AI らしさの診断（書き換えなし）や文体の学習にも対応します。 |
| `cross-review` | もう一方のエージェントや Antigravity に監査を依頼し、監査担当のモデル選択、質問への回答、修正・反論の記録、再監査を進めます。秘密情報らしいファイルを取り込まないこと、回答で足せる資料の上限（1 ラウンドで 32 MiB）、失敗したラウンドのあとの再監査の答え方も書いてあります（[相互監査](cross-review.md)）。 |

標準搭載のスキルは、この 9 種類です。

### research-latex による研究文書の作成

`research-latex` は、読み取り専用でマウントされた共通スキルを通じて Claude Code・Codex・Antigravity のどれでも使えます。スキルの更新だけならイメージの再ビルドは不要で、次に起動した実行から反映されます。ただし、テンプレートが使う `siunitx` には `texlive-science` が必要です。導入前のイメージを使っている場合は、先に再ビルドしてください。

システム Python は、フック、エージェント起動時の情報取得、GitHub 操作の仲介などの基盤処理用に残しています。`research-latex` のツールは `uv run --no-project python` で動かし、追加の Python パッケージは使いません。TeX Live と Poppler は OS パッケージとして導入しています。

コンテナ内で次のように実行します。スキルのディレクトリは読み取り専用なので、生成する文書は `/runs/artifacts` など別の場所に置いてください。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/research-latex
REPORT_DIR=/runs/artifacts/research-report
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" doctor
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" init --template technical --output "$REPORT_DIR"
# 提出前に、架空のサンプルを実際の研究内容に置き換える
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" build --project "$REPORT_DIR"
uv run --no-project python "$SKILL_ROOT/scripts/research_latex.py" render --project "$REPORT_DIR" --all --dpi 150
```

提出前に、生成したすべてのページ画像を目視で確認してください。構造検証だけでは、文字の重なりや改ページなどの見た目は確認できません。

地の文に書いた数値は、次の 2 つのコマンドで確かめます。

- `verify`：`$REPORT_DIR/scripts/verify_claims.py` に登録した検査を動かします。検査は一次データから値を計算し直し、本文に書くべき文字列を返します。本文にその文字列がなければ失敗します。あわせて、数値を含むのに `\cite`・`\ref`・`\label` のない文と、引用先の位置（`\cite[表3]{key}`）のない引用を一覧にします。`build` の最後にも自動で実行されます（`--no-verify` で外せます）。時間のかかる検査は `slow=True` を付けて登録し、`verify --all` のときだけ動かします。
- `crosscheck`：要旨の数値のうち、本文のどこにもないものを一覧にします。本文だけ直して要旨を直し忘れた箇所が見つかります。要旨は `abstract` 環境、なければ `% research-latex: summary-begin` と `% research-latex: summary-end` の行で囲んだ範囲です（academic と monograph のテンプレートには入っています）。結論や限界の節は `--region ファイル[:開始行-終了行]` で追加できます。

どちらも、地の文の「数値＋単位」（`95 in the held-out set`、`a 5 mm crystal`、`d = 5 mm crystal`）を主張として数えます。長さとして数えないのは、TeX が長さを受け取る場所だけです（コマンドの `[オプション]` や `{引数}` の中身全体、`width=5cm` のようにくっついた `key=` の値や `margin = 2 cm}` のようにそこで終わる値、`\vspace` や長さレジスタの後ろ、単位付きの TikZ 座標）。v1.0.0 より報告される数値が増えることがあります。

長い文書では、修正のたびに `render --changed` を使うと、前回の画像化から変わったページとその前後 1 ページだけを画像にします。全ページの確認は、最初と提出前に `--all` で行ってください。同じ文書の `build` を 2 つ同時に動かすと中間ファイルが壊れるので、2 つ目は止まります。

### personal-slides による自分流のスライド作成

`personal-slides` は、利用者のテンプレートと過去のスライド資料をまとめた「スライド置き場」（ライブラリ）を使います。ライブラリはスキルの外の、残しておけるディレクトリに置きます。コンテナ内で使う場合は、そのディレクトリを bind mount し、環境変数 `PERSONAL_SLIDES_LIBRARY` にパスを設定しておくと、エージェントが毎回尋ねずに使えます。

1. 初回は「テンプレートは〜、過去資料は〜にある。personal-slides に取り込んで」と依頼します。エージェントが `ingest` で取り込みます。取り込みでは python-pptx に頼らず `.pptx` の XML を直接すべて読みます。レイアウト・マスター・テーマから受け継いだ実際の文字サイズ・フォント・色、数式、表の結合とセルの書式、グラフの種類と値、SmartArt、図形の形・線・効果、背景、アニメーション、画面切り替え、セクション、コメント、スピーカーノートまで取り出します。解釈できなかった要素も XML のまま残すので、読み落としが黙って消えることはありません（`raw` で元の XML も確認できます）。エージェントは統計・本文の一覧・ページ画像を見て `style-profile.md`（作り方の規則と根拠）と `roles.json`（各スライドの役割と、手本にしてよいか）を書きます。内容を確認して直してほしい点を伝えると、`feedback.md` に記録され、以後はそれが最優先になります。
2. 資料を頼むと、エージェントは各スライドの手本になる過去スライドを選び、`plan.json` にまとめます。手本を複製して文字・図・表・グラフ・スピーカーノートを差し替えるので、書式や配置は自分の資料のものが保たれます。
3. 作成後に、置き忘れた文字、はみ出し、空のプレースホルダー、普段より小さい文字や多すぎる文字量、使ったことのないフォントを自動で点検し、全ページを画像にして目視で確認します。はみ出しの判定は、自分の過去スライドを基準に較正します。
4. 出力の隣に `<出力名>-report.md` を書き出します。点検結果と、作成時に起きたことを記録します。たとえば、別のテーマの過去資料から複製したため元のフォントと文字サイズを各文字に固定したスライド、テンプレートに同名のレイアウトがなく別のレイアウトを使ったスライド、持ち込んだ埋め込みフォントです。エージェントは資料を渡すときに、この内容を利用者に伝えます。

フォントは次のように保ちます。複製したスライドは元のフォントのままです。差し替えた文字は、手本の同じ階層の段落の書式を引き継ぎます。1 つの段落の中でフォントを使い分ける場合は、文字ごとに手本のどの文字の書式を使うかを指定できます。過去資料のテーマやマスターがテンプレートと違う場合は、元の表示どおりのフォントとサイズを書き込んで固定します。過去資料の埋め込みフォントは出力に持ち込みます。

テンプレートは `.pptx` でも `.potx` でもかまいません（`.potx` は PowerPoint の資料の形に直して保存します。開けないテンプレートは取り込まず、前のテンプレートを残します）。取り込み済みの資料を読み直せなかったときは、ライブラリの写しと前の読み取り結果を残し、`[warn]` の行で知らせます（あとで `ingest --reextract` をやり直します）。

ページ画像の作成には LibreOffice（`libreoffice-impress`）を使います。導入前のイメージでは画像化と目視確認ができないため、イメージを再ビルドしてください。テンプレートのフォントがコンテナにない場合は、画像では代わりのフォントで表示されます（保存される `.pptx` には影響しません）。ライセンスのあるフォントファイルを `ライブラリ/fonts/` に置くと、画像にもそのフォントを使います。`.ppt` や Keynote の資料は、先に `.pptx` に変換してください。

<a id="japanese-prose-editing-with-yomiyasu"></a>

### yomiyasu による日本語の推敲

`yomiyasu` も Claude Code・Codex・Antigravity で共有します。[nanaism/yomiyasu v2.5.0](https://github.com/nanaism/yomiyasu/tree/29d67ccb05e370b5958d72920a9cd1aa829dee80/skills/yomiyasu) から取り込み、MIT ライセンス、Unicode のライセンス告知、参考資料、文章確認用のスクリプトを含めています。取り込み元のコミットとローカル変更は `UPSTREAM.json` に記録しています。変更は、`SKILL.md` の冒頭にこの環境向けの説明を加えたことだけで、スクリプトは取り込み元のままです。

`yomiyasu` は、利用者が名前を出して頼んだとき（`/yomiyasu`、「yomiyasu で推敲して」など）だけ使われます。v2 からは、最終稿の lint と原文との差分検査を `yomiyasu_check.py run` でまとめて実行し、提出直前に `verify` で記録と照合します。コンテナ内では検査の記録を `/runs` に残すため、`--state-dir` を指定します。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/yomiyasu
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_lint.py" /runs/artifacts/report.md
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_check.py" run --state-dir /runs/yomiyasu \
  --source /runs/before.md --final /runs/after.md --stance=説明 --fact-gaps
uv run --no-project python "$SKILL_ROOT/scripts/yomiyasu_check.py" verify --state-dir /runs/yomiyasu --final /runs/after.md
```

日本語の執筆や推敲に使います。指定された報告書の形式や、構造化された出力の仕様は維持してください。点検結果は修正候補であり、自動的に正しい修正と判断するものではありません。研究の数値、単位、数式、引用、主張の強さは、元の資料と照合して別途確認します。

LaTeX 文書では、TeX コマンドや数式を変えずに本文を推敲し、その後 `research-latex` でビルドして PDF を確認します。

ツールは Python の標準ライブラリだけを使います。追加の OS・Python パッケージやイメージの再ビルドは不要で、新しく起動したコンテナから利用できます。付属の任意フック `yomiyasu_hook.py` は登録していません。

<a id="japanese-writing-with-natural-japanese"></a>

### natural-japanese による日本語文書の作成と推敲

`natural-japanese` も Claude Code・Codex・Antigravity で共有します。[coji/natural-japanese v1.6.4](https://github.com/coji/natural-japanese/tree/25a8638b780037a2012e2bb3f624a0b1710666fb/skills/natural-japanese) から取り込み、リポジトリ直下の MIT ライセンスを同梱しています。取り込み元のコミットとローカル変更は `UPSTREAM.json` に記録しています。`SKILL.md` の冒頭にこの環境向けの説明を加えた以外は、取り込み元のままです。

議事録、調査レポート、社内ガイド、PR の説明文、スライド構成など、仕事の日本語文書を書く・直す依頼で使われます。`natural-japanese score` で、文書を書き換えずに AI らしさを診断できます。名前を出して頼んだときだけ動く `yomiyasu` と違い、日本語の文書作成や「読みやすくしたい」「AI っぽい」といった依頼でも使われます。

検出用のスクリプトは、作業ディレクトリが `/workspace` なので、絶対パスで実行します。

```bash
SKILL_ROOT=/home/sandbox/ai-agent-config/common/skills/natural-japanese
uv run "$SKILL_ROOT/scripts/lint.py" /runs/artifacts/report.md
uv run "$SKILL_ROOT/scripts/newfacts.py" /runs/before.md /runs/after.md
```

スクリプトは形態素解析に SudachiPy と辞書を使います。初回の実行時に、uv が実行ごとのキャッシュへ導入するため、計算ノードからパッケージ配布先に接続できる必要があります。イメージの再ビルドは不要です。話題の平板さを測る `semantic.py` は約 1 GB のモデルを取得するため、頼まれたときだけ実行します。

<a id="拡張"></a>

## 拡張（agentrun の外のツール）

agentrun とは別に作ったツールを、セッションで使えるように登録できます。登録した拡張は、次に起動するセッションから使われます。外せば、次のセッションからは何も残りません。実行中のセッションは変わりません。

```bash
agentrun extension add ~/workspace/my-env/agent-procwatch   # 登録（同じ名前なら登録し直し）
agentrun extension list                                     # 一覧（使えなくなったものは「使えません」と表示）
agentrun extension remove agent-procwatch                   # 外す
```

ウィザードでは「その他の機能」→「スキル・拡張の追加と目標ファイル」→「拡張」から同じ操作ができます。登録先は `~/.agentrun/extensions.json`（`AGENTRUN_EXTENSIONS_FILE` で変更可）です。

拡張は、フォルダの直下に `agentrun-extension.json` を置いたものです。セッションに必要なものを、拡張の側が書きます。

```json
{
  "name": "agent-procwatch",
  "description": "一覧に表示する説明",
  "path": ["bin"],
  "env": {"PROCWATCH_DIR": "/runs/live/processes"},
  "env_batch": {"PROCWATCH_ON_STOP": "block"},
  "env_interactive": {},
  "hooks": [{"event": "Stop", "command": "bin/procwatch hook stop"}],
  "rules": "agent_procwatch/AGENT_GUIDE.md"
}
```

| 項目 | セッションでの扱い |
| --- | --- |
| フォルダ | コンテナの `/opt/agentrun-extensions/<name>` に読み取り専用でマウントします。 |
| `path` | フォルダの中の指定したフォルダを、エージェントの `PATH` に足します。 |
| `env`・`env_batch`・`env_interactive` | 環境変数を渡します。`env_batch` は一括実行だけ、`env_interactive` は対話セッションだけです。`PATH`・`HOME`・`AGENTRUN_*` の一部は変えられません。 |
| `hooks` | フックを、その run のエージェントの設定に agentrun のフックと並べて足します。Claude Code は `~/.claude/settings.json`、Codex は `~/.codex/hooks.json`、Antigravity は `~/.gemini/config/hooks.json` の run 用の写しです。使えるイベントは `PreToolUse`・`PostToolUse`（`matcher` を指定できます）・`Stop` です。フックには各 CLI の入力がそのまま渡り、答えも各 CLI の形式で返します（agentrun の `worker_hook.py` は通りません）。 |
| `rules` | 指定したファイルの中身を、エージェントの共通ルールに足します。その run 用に、エージェントのルールファイル（`agents/claude/CLAUDE.md`・`agents/codex/AGENTS.md`・`agents/antigravity/GEMINI.md`）の後ろに足した写しを作り、元のファイルの代わりにマウントします。共通ルールなので、`/clear` や会話の要約のあとも効き続けます。開始プロンプトには足しません。 |

- 相互監査のレビュー担当には、拡張は届きません。レビュー担当は別の home と、絞った環境変数で動くためです。
- run が使った拡張は `RUN/extensions.json` に記録します。起動スクリプトはこの記録に従います。resume したときは、そのときに登録されている拡張を使います。
- 登録した拡張のフォルダが消えたり定義が壊れたりしていると、起動時に「拡張を使えないので、今回は外して起動します」と表示して、その拡張なしで起動します。登録時の `add` は、定義を確かめて誤りがあれば登録しません。
- 拡張のフォルダは、計算ノードからも同じパスで読める場所に置いてください（`ROOT_DIR` と同じ扱いです）。計算ノードからホームが見えない構成では、ホームの下に置いた拡張ではセッションが起動しません（コンテナへのマウントに失敗します）。作業領域の中に置きます。
- 拡張のフォルダのパスにはカンマ・コロンを、環境変数の値にはカンマを使えません（Apptainer の `--bind` と `--env` が区切りとして扱うため）。`add` で断ります。

拡張は、ログインノードで使うコマンドを足すこともできます（`commands`）。

```json
"commands": [{"name": "group", "run": "bin/agentgroup", "description": "wizard と一覧に出す説明"}]
```

- `agentrun group ...` で、拡張のフォルダの `bin/agentgroup` を、そのまま引数を付けて実行します。セッションの外（`agentrun` を実行したマシン）で動き、環境変数 `AGENTRUN_ROOT`（agentrun のフォルダ）と `AGENTRUN_LAUNCHER`（`agentrun` のパス）が渡ります。
- wizard の最初のメニューに「拡張の機能」が現れ、そこから選べます（引数なしで実行します）。
- agentrun 自身のコマンドと同じ名前や、ほかの拡張と重なる名前は、`add` で断ります。

v1.0.5 から、拡張が動かしているもの（グループチャットなど）を `agentrun stop-all`・`agentrun resume-all`（[全部止める・全部再開する](sessions.md#stop-all)）で一緒に止め・再開できます（`lifecycle`）。

```json
"lifecycle": "bin/agentgroup lifecycle"
```

- 拡張のフォルダの中のコマンドを書きます（最初の語は、拡張のフォルダの中の、実行権限のあるファイルにします。そうでないと、拡張の登録そのものを断ります）。agentrun はこれに次の語を付けて、セッションの外で実行します。環境変数は `commands` と同じく `AGENTRUN_ROOT` と `AGENTRUN_LAUNCHER` が渡り、標準入力は空です。確認の質問をしたり、tmux に入ったりしないでください。

| 付ける語 | すること | 答え方 |
| --- | --- | --- |
| `running` | いま動いているものを答える（60 秒まで） | 標準出力に JSON を 1 つ：`{"items": [{"id": "…", "title": "…", "job": "…", "partition": "…", "runs": ["/run の絶対パス", …]}]}`。終了コード 0 |
| `stranded` | 予定外の停止で途中で切れたもの（いま動いておらず、まだ再開していないもの）を答える（60 秒まで） | `running` と同じ |
| `stop ID…` | それらを止める（30 分まで） | 人が読む表示。終了コードは 0（全部止めた）・1（止まらないものがある）・2（エラー） |
| `resume --overlap JOBID ID…` | それらを、確保ジョブ JOBID の中で再開する（30 分まで） | `stop` と同じ |

- `runs` には、その項目が自分で再開する run を書きます。agentrun は、それらを単独のセッションとしては再開しません。
- 答えが JSON でない、時間切れ、終了コードが 0 でないときは、「拡張 NAME の状態を確かめられませんでした」と表示し、その拡張の分を除いて続けます。
- `lifecycle` を知らない以前の版の agentrun は、このキーを読み飛ばします。

今ある拡張は次の 2 つです。

- [agent-groupchat](../../../agent-groupchat/README.md)：[グループチャット](overseer.md#group-chat)（`agentrun group`）。
- [agent-procwatch](../../../agent-procwatch/README.md)：エージェントが長時間のプロセスを `procwatch start NAME -- COMMAND`（長さが分からないものは `procwatch run -- COMMAND`）で起動し、記録された終了コードで結果を判断するようにします。`nohup` や末尾の `&` などのバックグラウンド起動は拒みます（コマンドをシェルと同じように分けて読むので、`sleep 600&`、`bash -c '… &'`、`env nohup …` なども拒みます）。一括実行では、実行中のプロセスが終わるまでエージェントを終わらせません。

<a id="rust--日本語-lualatex"></a>

## Rust と日本語 LaTeX

`runtime/apptainer/base-system.def` に以下を含めています。追加前にビルドした `.sif` は計算ノードで再ビルドしてください。

| 用途 | 導入内容 |
| --- | --- |
| Rust | ビルド時点の最新安定版を rustup の最小構成で導入（`rustc` / `cargo` / 標準ライブラリ）。加えて `build-essential`、`pkg-config` |
| LaTeX 組版 | `texlive-luatex`、`texlive-latex-extra`、`texlive-fonts-recommended`、`texlive-science`（`siunitx` など） |
| 日本語組版 | `texlive-lang-japanese`（LuaTeX-ja、`ltjsarticle` を含む） |
| 自動ビルド | `latexmk` |
| 文献処理 | `biber`、`texlive-bibtex-extra`（`biblatex` を含む） |
| PDF 検証・画像化 | `poppler-utils`（`pdfinfo`、`pdffonts`、`pdftotext`、`pdftoppm` など） |
| 日本語フォント | `fonts-ipaexfont`（IPAex 明朝・ゴシック）、`fontconfig` |

Rust のコンパイラや標準ライブラリは `/opt/rustup`、rustup と cargo の実行ファイルは `/opt/cargo/bin` に配置します。コンテナ起動時に `PATH` と `RUSTUP_HOME` が設定されます。

cargo のキャッシュと `cargo install` で導入したファイルは、実行ごとの `$HOME/.cargo` に保存します。`$HOME/.cargo/bin` も `PATH` に含まれます。イメージ内の Rust を更新する場合は `build-images.sh --run --force` で再ビルドしてください。導入されるバージョンは、ビルド時点の最新安定版です。

コンテナ内での確認・利用例:

```bash
rustc --version
cargo --version
cargo build --release

# LuaLaTeX を指定する。biblatex で backend=biber を使う文書では Biber も自動実行される。
latexmk -lualatex -interaction=nonstopmode -halt-on-error main.tex
pdfinfo main.pdf
pdffonts main.pdf
pdftotext main.pdf main.txt
pdftoppm -f 1 -singlefile -png -r 150 main.pdf main-page1
```

日本語文書では、例えば次のように IPAex フォントを指定できます。

```latex
\documentclass{ltjsarticle}
\usepackage[ipaex]{luatexja-preset}
\begin{document}
日本語の本文。\textsf{ゴシック体の本文。}
\end{document}
```

イメージ内では `en_US.UTF-8` を生成し、実行時のロケールにも設定します。投入元ホストのロケール設定に左右されず、日本語を含む UTF-8 の文書を処理できます。この設定を含まない既存イメージは再ビルドしてください。

定義ファイルの `%test` は、イメージのビルド時に次を自動検証します。

- UTF-8 ロケールを実際に読み込めることを確認する。
- 空の書き込み可能なホームディレクトリを使い、Rust 2024 エディションのプログラムをオフラインでコンパイル・実行する。
- `cargo install` の保存先を確認する。
- 日本語の明朝体・ゴシック体と文献を含む文書を、latexmk、LuaLaTeX、Biber でビルドする。
- Poppler で PDF 情報、IPAex フォントの使用と埋め込み、日本語と文献のテキスト抽出、PNG への変換を確認する。

既存イメージに対して再検証する場合も、計算ノードで実行してください。

```bash
srun --partition <partition> apptainer test --cleanenv --containall runtime/apptainer/base-system.sif
```

---

[← エージェントの設定を変える](configuration.md) ・ [← 目次](../USER_MANUAL.md) ・ [困ったとき・動作の確認 →](troubleshooting.md)
