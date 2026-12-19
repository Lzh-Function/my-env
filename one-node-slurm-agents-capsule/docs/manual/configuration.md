# エージェントの設定を変える

エージェントごとの設定、すべてのエージェントに効く共通の指示とフック、秘密情報と GitHub の仲介です。

[← 作業を別のエージェントに任せる](delegation.md) ・ [← 目次](../USER_MANUAL.md) ・ [スキル・拡張・道具を足す →](extending.md)

## この章の内容

- [設定の管理](#設定の管理)
  - [エージェントごとの設定](#エージェントごとの設定)
  - [共通の指示の変更](#共通の指示の変更)
  - [フックの管理](#フックの管理)
  - [作業の委任の設定](#作業の委任の設定)
- [外部サービスの認証情報](#外部サービスの認証情報)
  - [秘密情報を環境変数で渡す（任意）](#秘密情報を環境変数で渡す任意)
  - [GitHub 操作の仲介サービス（任意）](#github-操作の仲介サービス任意)

## 設定の管理

<a id="agent-差分"></a>

### エージェントごとの設定

#### Claude Code

コンテナパス:

```text
/home/sandbox/.claude/settings.json
/home/sandbox/.claude/CLAUDE.md
/home/sandbox/.claude/hooks/
/home/sandbox/.claude/skills/
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `../../common/AGENTS.md` |
| `agents/claude/skills` | → `../../common/skills` |
| `agents/claude/settings.json` | 基本設定 |
| `agents/claude/settings.assist.json` | assist 用の追加設定 |
| `agents/claude/settings.experiment.json` | experiment 用の追加設定 |
| `agents/claude/hooks.manifest.json` | フックの定義ファイル |

起動コマンド:

```text
対話式 assist        cd /workspace && claude --dangerously-skip-permissions
バッチ実行           cd /workspace && claude --print --dangerously-skip-permissions
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/claude/.claude/.credentials.json
$HOME/.agentrun/auth/claude/.claude.json
```

マウント:

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `/home/sandbox/.claude/CLAUDE.md:ro` |
| `container_config/settings.json` | → `<run_dir>/home/.claude/settings.json` へコピー（書き込み可能） |
| `common/hooks` | → `/home/sandbox/.claude/hooks:ro` |
| `agents/claude/skills` | → `/home/sandbox/.claude/skills:ro` |

Claude Code の設定は実行専用ホーム内の通常ファイルなので、`/effort` などによる設定の保存が可能です。終了時に `saved_settings/settings.json` へ退避し、`resume` で引き継ぎます。`--fresh-config` を指定した再開では、リポジトリの設定から作り直します。

<a id="claude-trust"></a>

##### Claude Code の作業フォルダの信頼

更新後、初めて対話で使う作業フォルダでは、Claude Code が信頼してよいかを尋ねます。内容を確認して承認すると、対話の終了時に `agentrun` がその承認を記録します。以後、同じフォルダなら新規起動、`resume`、`resume-all` でこの確認を省きます。tmux や Orchestrator モードでも同じです。

コンテナではどの作業フォルダも `/workspace` として見えます。`agentrun` はホスト側の `--repo` の実体パスと、フォルダおよび `.git` の識別情報で区別します。取得できる環境では作成時刻も照合します。別のクローンや worktree では改めて確認します。`--bind` で `/workspace` 自体や Claude Code の設定を差し替える場合は、承認の引き継ぎと保存を行いません。

```bash
agentrun claude-trust status               # 現在のフォルダの状態を確認
agentrun claude-trust reset --repo ~/work  # 指定したフォルダの承認を解除
```

どちらも `--repo` を省くと現在のフォルダが対象です。[wizard](wizard.md) の「その他の機能」→「認証」からも確認・解除できます。解除は次の起動から有効です。解除前から開いていた対話を終えても、承認は復活しません。

承認の記録はホストの `~/.agentrun/claude-trust/` に保存します。認証情報や会話は含みません。`auth reset` や `--fresh-config` でも承認は残ります。権限の確認や MCP サーバーの承認はそれぞれ Claude Code の設定に従います。

#### Codex

コンテナパス:

```text
/home/sandbox/.codex/config.toml
/home/sandbox/.codex/AGENTS.md
/home/sandbox/.codex/rules/
/home/sandbox/.codex/skills/
/etc/codex/requirements.toml
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/codex/AGENTS.md` | → `../../common/AGENTS.md` |
| `agents/codex/skills` | → `../../common/skills` |
| `agents/codex/config.toml` | 基本設定（現在は [tui] のみ）。assist か experiment だけ設定を変えたいときは、`config.assist.toml` か `config.experiment.toml` を置くと、そのモードではそちらを使います |
| `agents/codex/hooks.manifest.json` | フックの定義ファイル |
| `agents/codex/requirements.toml` | 定義ファイルから生成した管理対象フックの設定 |
| `agents/codex/rules/` | コマンド実行ルール。通常の `git push` を禁止するルールはありません。共通フックによる制限は別途適用します |

起動コマンド:

```text
対話式 assist        cd /workspace && codex --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --cd /workspace
バッチ実行           cd /workspace && codex exec --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust --skip-git-repo-check --cd /workspace
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/codex/.codex/auth.json
```

マウントと一時配置するファイル:

| パス | 内容 |
| --- | --- |
| `agents/codex/requirements.toml` | → `/etc/codex/requirements.toml:ro` |
| `agents/codex/AGENTS.md` | → `/home/sandbox/.codex/AGENTS.md:ro` |
| `agents/codex/rules` | → `/home/sandbox/.codex/rules:ro` |
| `container_config/config.toml` | → `<run_dir>/home/.codex/config.toml` |
| `common/skills/*` | → `<run_dir>/home/.codex/skills/*`（シンボリックリンク） |

Codex の設定は、実行ごとのホームディレクトリへコピーするため書き込み可能です。終了時に `saved_settings/config.toml` へ退避し、`resume` で引き継ぎます。信頼設定の保存エラーが出る場合は `/home/sandbox/.codex/config.toml` がファイル単位のバインドマウントになっていないか確認してください。

#### Antigravity

CLI のコマンド名は `agy` です。

コンテナパス:

```text
/home/sandbox/.gemini/GEMINI.md                        全体ルール（共通の指示）
/home/sandbox/.gemini/config/skills/                   スキル
/home/sandbox/.gemini/config/hooks.json                フック
/home/sandbox/.gemini/config/mcp_config.json           MCP サーバー（cross-review）
/home/sandbox/.gemini/antigravity-cli/settings.json    CLI の設定
/home/sandbox/.gemini/antigravity-cli/statusline.sh    ステータスライン
```

ホスト側のファイル:

| パス | 内容 |
| --- | --- |
| `agents/antigravity/GEMINI.md` | → `../../common/AGENTS.md` |
| `agents/antigravity/skills` | → `../../common/skills` |
| `agents/antigravity/settings.json` | 基本設定 |
| `agents/antigravity/settings.assist.json` | assist 用の追加設定 |
| `agents/antigravity/settings.experiment.json` | experiment 用の追加設定 |
| `agents/antigravity/hooks.manifest.json` | フックの定義ファイル |
| `agents/antigravity/hooks.json` | 定義ファイルから生成したフックの設定（`agentrun sync-antigravity`） |
| `agents/antigravity/statusline.sh` | ステータスライン（モデル、作業ディレクトリ、コンテキスト使用率、費用、利用枠） |

起動コマンド:

```text
対話式 assist        cd /workspace && agy --dangerously-skip-permissions -i "<開始の指示>"
バッチ実行           cd /workspace && agy --dangerously-skip-permissions --print-timeout 0 --print "<指示>"
再開                 cd /workspace && agy --conversation <会話 ID> --dangerously-skip-permissions
```

認証 (認証ストア):

```text
$HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/antigravity-oauth-token
$HOME/.agentrun/auth/antigravity/.gemini/antigravity-cli/installation_id
```

マウントと一時配置するファイル:

| パス | 内容 |
| --- | --- |
| `agents/antigravity/GEMINI.md` | → `/home/sandbox/.gemini/GEMINI.md:ro` |
| `agents/antigravity/skills` | → `/home/sandbox/.gemini/config/skills:ro` |
| `agents/antigravity/hooks.json` | → `/home/sandbox/.gemini/config/hooks.json:ro` |
| `agents/antigravity/statusline.sh` | → `/home/sandbox/.gemini/antigravity-cli/statusline.sh:ro` |
| `container_config/settings.json` | → `<run_dir>/home/.gemini/antigravity-cli/settings.json` へコピー（書き込み可能） |
| `container_config/mcp_config.json` | → `<run_dir>/home/.gemini/config/mcp_config.json` へコピー（書き込み可能） |

設定は次のとおりです。
- `toolPermission` は `always-proceed`、端末の sandbox（`enableTerminalSandbox`）は使いません。Codex の `--dangerously-bypass-approvals-and-sandbox`、Claude Code の `--dangerously-skip-permissions` と同じ扱いです。
- ワークスペース外（`/runs`、`/scratch` など）にも書き込めるよう `allowNonWorkspaceAccess` を有効にし、`/workspace` を信頼済みにしています。
- 実装計画などの成果物で確認待ちにならないよう、`artifactReviewPolicy` は `always-proceed` です。
- 禁止の規則（`permissions.deny`）は、Claude Code の設定と同じ対象を agy の書式（`command(...)`、`read_file(...)`）で並べています。

フックは、共通フック（`common/hooks/*.py`）を `worker_hook.py --antigravity <イベント>` 経由で呼びます。agy のフックは `toolCall.name` / `toolCall.args`（例: `run_command` の `CommandLine`、`read_file` の `Path`）を渡し、標準出力の JSON（`{"decision": "deny", "reason": ...}`）で止めるため、`worker_hook.py` が Claude Code / Codex の形に変換して共通フックを動かし、答えを agy の形に戻します。止めた理由は、そのまま agy に表示されます。

設定は実行専用ホーム内の通常ファイルなので、`/model` などによる設定の保存が可能です。終了時に `saved_settings/settings.json` へ退避し、`resume` で引き継ぎます。`--fresh-config` を指定した再開では、リポジトリの設定から作り直します。

会話は `~/.gemini/antigravity-cli/` の `conversations/`（会話ごとのデータベース）と `brain/`（会話ごとの記録 `transcript.jsonl`）に保存し、セッション保存領域に残します。最初の起動で表示されるテーマ選択などの初期設定は、セッション保存領域の `cache/onboarding.json` に完了済みとして記録してから起動するため、表示されません。サブエージェントの会話は再開の対象にしません。

<a id="common-instructions"></a>

### 共通の指示の変更

共通の指示を変更する場合は、次のファイルを編集します。

```text
common/AGENTS.md
```

各エージェントの指示ファイルは共通ファイルへのシンボリックリンクです。

| パス | 内容 |
| --- | --- |
| `agents/claude/CLAUDE.md` | → `../../common/AGENTS.md` |
| `agents/codex/AGENTS.md` | → `../../common/AGENTS.md` |

編集後:

```bash
agentrun validate
```

<a id="hooks-maintenance"></a>

### フックの管理

フック実装は共通です。

```text
common/hooks/
```

ただし、どのフックをどのエージェントで使うかはエージェントごとの定義ファイルで管理します。

```text
agents/claude/hooks.manifest.json
agents/codex/hooks.manifest.json
agents/antigravity/hooks.manifest.json
```

既存フックの中身だけを編集する場合:

```bash
agentrun validate
```

フックを追加・削除・リネームした場合:

```bash
agentrun sync-claude
agentrun sync-codex
agentrun sync-antigravity
agentrun validate
```

全ての `common/hooks/*.py` は、各エージェントの定義ファイルで `active`（有効）または `ignored`（対象外） に分類されている必要があります。未分類フックがあると `validate` は失敗します。フックの登録と禁止の規則（`permissions.deny`）を変えると、次に起動するセッションだけでなく、`resume` で再開した会話にも効きます（再開のときに、保存した Claude Code と Antigravity の設定のうちガードだけを、そのときの定義に戻すため）。`common/hooks/shell_words.py` はフックではなく、3 つのガード（`block_dangerous_command.py`・`check_pip_forbidden.py`・`check_sbatch_forbidden.py`）が読み込む部品（コマンドを語に分ける処理）です。各定義ファイルの `ignored` に入っています。

3 つのエージェントの定義ファイルは同一のイベント × 照合条件形式を使います。照合条件は各 CLI のツール名で書きます（Claude Code / Codex は `Bash` など、Antigravity は `run_command`・`read_file`・`write_file`・`edit_file` など）。

<a id="デフォルト-hook-の解説"></a>

#### 標準搭載フックの一覧

`common/hooks/` に含まれるフックとその役割を以下に示します。

<a id="pretooluse-コマンド実行フィルタ"></a>

##### 実行前のコマンド検査（PreToolUse）

これらはエージェントがコマンド実行ツール（Claude / Codex の `Bash`、Antigravity の `run_command`）を呼ぶ前に発火します。

これらのガードは、エージェントの誤った操作を防ぐためのものです。隔離の境界ではありません。実行時に組み立てられる文字列や、スクリプトファイルの中身は見ません。ホストを守るのはコンテナです（[コンテナの中から変えられないもの](outputs.md#コンテナの中から変えられないもの)）。Claude Code の Grep・Glob も、これらのフックの対象外です。

3 つのガード（`block_dangerous_command.py`・`check_pip_forbidden.py`・`check_sbatch_forbidden.py`）は、コマンド全体を正規表現で調べたうえで、コマンドを行・パイプ・`;`・`&&`・`$( )`・バッククォート・`bash -c`・`eval`・ヒアドキュメント（`bash <<EOF` の本文）に分けて、1 つずつ調べます。`env`・`timeout`・`nice`・`nohup`・`xargs` などの前置きの後ろや、`/usr/bin/ssh` のような絶対パスで書いたコマンドも見ます。引用符や `$( )` が閉じていないときは、どの行頭でも禁止のコマンドを探します。どれか 1 つでも当たれば止めます。Codex がコマンドを配列で渡したときも同じです。

| フック | 役割 |
| ---- | ---- |
| `block_dangerous_command.py` | `rm -rf /`・`rm -rf ~`、`mkfs`、`ssh`、`sudo` と、秘密ファイル（`.ssh`、`id_rsa`/`id_ed25519`、`auth.json`、`.credentials.json`、`.env`/`.env.*`、`secrets/`、`.bashrc` など）へのアクセスをブロックします。判定はファイル名・パスだけで、`token`・`secret` といった単語（`AutoTokenizer`、`--max-new-tokens` など）では止めません。環境変数の値は対象外です。コマンド実行ツールとファイル系ツール（`Read` / `Edit` / `Write` / `apply_patch`、Antigravity の `read_file` / `write_file` / `edit_file` など）の両方に適用されます。Codex の `apply_patch` はパッチ本文ではなく、対象ファイルのパス（`*** Update File:` などの行）だけを判定します。<br>引用符を外した語、グロブ、波括弧の展開でも秘密ファイルを見分けます（`cat ~/.claude/.cred*`、`cat .en[v]`、`cat .e''nv` も止めます）。グロブは、秘密ファイルの名前に当たり得るほど書かれたもの（`.b*`、`auth*`、`id_*`、`sec*` など）だけを止め、`*.json`・`a*`・引用符の中のパターン（`grep "auth.*"`）は止めません。<br>`.ssh` という名前の要素を持つ語は、フォルダそのもの（`cd ~/.ssh`）でも、引用符の中でも、検索語でも止めます（`grep -rn ".ssh" docs/`、`git log -S .ssh` も止まります）。`notes.sshrc`・`ssh_config`・`foo.ssh` のように `.ssh` が要素そのものでない語は止めません。<br>`rm` は、`rm -rf /`・`rm -rf ~` に加えて、`rm -r -f /x` や `rm --recursive --force /x` のように分けて書いたもの、引用符付きや `$HOME`・`${HOME}` の `rm -rf`、`/`・`~`・`/workspace`・`/runs`・`/scratch`・`/home` そのものへの `rm -r`（`-f` がなくても）を止めます。 |
| `check_login_node.py` | Slurm ログインノード上での計算用コマンド（`python`、`pytest`、`jupyter`、`torchrun` 等）をブロックします。`SLURM_JOB_ID` が設定されていない場合のみ動作するため、計算ノード内では処理を制限しません。 |
| `check_pip_forbidden.py` | `pip` の直接呼び出しと `uv pip install`/`uninstall`/`sync`/`compile` をブロックします。`python -m pip`、`uv run pip`、`uv run -m pip`、`uv run python -m pip` も止めます。2 行目以降や前置き付きでも止めます。パッケージ管理は `uv add`/`uv remove` を使います。`uv pip list`/`show`/`freeze`/`check` は許可されます。 |
| `check_sbatch_forbidden.py` | Slurm ジョブ割り当ての内部（`SLURM_JOB_ID` が設定されている環境）での `sbatch`/`salloc` 呼び出しをブロックします。ネストしたジョブ投入を防ぎます。2 行目以降、`$( )` の中、前置き付きでも止めます。 |
| `git_branch_guard.py` | `git rebase` と `.git` ディレクトリへの直接操作をブロックします。`git push`（強制pushを含む）・`git fetch`・`git pull`・`git merge` は許可します。Claude では定義ファイルの `if: "Bash(git *)"` フィルタにより、git コマンド以外では発火しません。 |

<a id="posttooluse-コマンド実行後"></a>

##### コマンド実行後の処理（PostToolUse）

コマンド実行ツールが完了した後に発火します。

| フック | 役割 |
| ---- | ---- |
| `git_worktree_auto_create.py` | `git checkout -b <branch>` または `git switch -c <branch>` の直後に、`../<branch>` に作業ツリーを自動作成します。 |
| `update_run_status.py` | 実行されたコマンドのツール名とコマンド文字列を `live/command_log.jsonl` に追記し、`live/status.json` を更新します。Claude Code と Codex では、セッションログの返答の途中の確認（`session_log.py` の判定）もここで行います。コマンドの出力は記録しません（`env` の結果などから秘密情報の値が実行ディレクトリに残るのを防ぐため）。書き込み先は `AGENTRUN_DIR`、未設定なら `/runs` です。 |
| `record_file_changes.py` | 下の「ファイル編集後の処理」と同じフックです。`sed -i`、リダイレクト、スクリプト、`git checkout` などコマンド経由の変更も記録するため、コマンドの後にも動かします。 |

<a id="posttooluse-ファイル編集後"></a>

##### ファイル編集後の処理（PostToolUse）

ファイル編集ツール（Claude の `Edit` / `Write`、Codex の `apply_patch`、Antigravity の `write_file` / `edit_file` など）が完了した後に発火します。

| フック | 役割 |
| ---- | ---- |
| `record_file_changes.py` | 作業リポジトリ（`/workspace`）で変わったファイルと変わった行数を、時刻とともに 1 ファイル 1 行で `live/events.jsonl` に書きます（例: `{"ts": "2026-11-20T16:40:01+09:00", "event": "file_change", "file": "src/train.py", "added": 3, "removed": 1}`。新規・削除・バイナリのファイルには `created` / `deleted` / `binary` が付きます）。ツールの引数は読まず、前回見たときの内容（初めてのファイルは Git の `HEAD`）と今のファイルを比べるため、どの方法で書き換えても記録されます。エージェントには何も返さないので、トークンを使いません。前回の内容は `scratch/.file-changes/` に置きます。Git 管理外の作業ディレクトリでは記録しません。`.gitignore` で除外したファイルは対象外です。フォーマッタは自動実行しません。<br>agentrun 自身のファイル（パスのどこかに `.agent-runs` を含むもの、`.agentrun.lock`）は、`.gitignore` で除外していなくても記録も複製もしません（run の `home/` の認証ファイルを `scratch/` に写さないため）。以前の版が `scratch/.file-changes/` に写したものは、最初の呼び出しで消します。2 MiB を超えるファイルは中身を読まず、大きさと更新時刻だけで `binary` として記録し、写しも作りません。run の開始より前から変わっていたファイルは、最初の呼び出しでは基準にするだけで、変更として記録しません。 |

<a id="stop"></a>

##### セッション終了時の処理（Stop）

エージェントが返答を終えて止まるたびに発火します（対話では返答ごと、バッチでは作業の最後）。

| フック | 役割 |
| ---- | ---- |
| `stop_notify.py` | Slack Incoming Webhook で完了通知を送ります。スクリプト内の `SLACK_WEBHOOK_URL` に実際の URL を設定してください。未設定のままでもフックは失敗せず、通知をスキップします。エージェント種別（Claude / Codex / Antigravity）を受信データから自動検出し、最後の応答の冒頭を要約として載せます。1 回の返答につき、最初に止まったときだけ送ります。 |
| `session_log.py` | 作業の要約を `live/session_log.md` に 1 行ずつ残させます（行は会話履歴にも取り込みます。「[セッションログ](history.md#セッションログ)」を参照）。止まるたびに一度だけ止まるのを保留し、「`- 2026-11-20 16:40 <この返答でしたこと（日本語で 40 字以内）>` を 1 行追記し、そのあとの返答は `.` の 1 文字だけにする」ようエージェントに短く指示します（「返答しない」と指示しても、モデルは書き込んだことを報告したり答えを繰り返したりするため、返答の中身を決めています）。時刻はフックが日本時間（`AGENTRUN_TIMEZONE` で変更可）で埋めるため、エージェントは時刻を調べずに済み、使うのは短い書き込み 1 回分です。書き込んで再び止まったときは保留しません（Claude Code / Codex の `stop_hook_active`、Antigravity の `continuationActive`）。Antigravity では、中断・エラー・上限で止まったときも保留しません。Antigravity では、返答の途中の確認（次の行）のため、モデルを呼ぶ前（`PreInvocation`）にも動きます。受信箱に[伝言](overseer.md#messages)があれば、止まるときには止まるのを保留して伝言を渡し、返答の途中（コマンドの後か、Antigravity ではモデルを呼ぶ前）には追加の情報として渡します。[委任した作業](delegation.md)が動いている間か、終わってから 60 秒の間に届いた（または受信箱に着いた）ユーザーの伝言・監督セッション経由の依頼・グループチャットには、委任先が書いたかもしれないという注記を付けます。止まるたびに時刻を `live/.agent_stopped_at` に書きます（端末の中継が、エージェントが返答を終えたかの判断に使います）。 |

### 作業の委任の設定

[作業の委任](delegation.md)（`agent-delegate`）は、設定なしで使えます。ログインノードで次の環境変数を設定してから起動すると、コンテナに渡り、委任サービスが起動するときに 1 度だけ読みます。使えない値を設定すると、`agentrun` は何も用意せずにエラーで終わります。ほかの `AGENTRUN_*` と同じく再開のためには保存しないので、再開するときも設定し直してください。

| 変数 | 既定 | 内容 |
| --- | --- | --- |
| `AGENTRUN_DELEGATE_MIN_FREE_MB` | `2048` | 委任に要るディスクの空きの下限（MiB、0 以上の整数）。`/runs`（`in_place` の委任では `/workspace` も）の空きがこれを下回ると、委任の開始・続きの依頼を断り、動いているターンを止めます（`disk_low`）。`0` で確かめません |
| `AGENTRUN_DELEGATE_CODEX_SANDBOX` | `auto` | `auto` にすると、Codex の委任先を、sandbox が使えるときだけ Codex の `workspace-write` の sandbox の中で動かします。`off` にすると sandbox を使いません |

詳しくは[作業を別のエージェントに任せる](delegation.md#設定の値)にあります。

## 外部サービスの認証情報

<a id="secretsトークン系の環境変数のセットアップ任意"></a>

### 秘密情報を環境変数で渡す（任意）

Hugging Face のトークンなど、コンテナ内で環境変数として使いたい値は `secrets/.env` に書きます。GitHub のトークンはここには書かず、[GitHub 操作の仲介サービス](#github-cli-broker任意) を使ってください。

```bash
./install.sh --apply        # secrets/.env と secrets/gh.env が無ければテンプレートから作成（chmod 600）
$EDITOR secrets/.env        # 使う行のコメントを外して値を入れる
agentrun doctor --agent claude
```

`secrets/.env` は Git の管理対象から除外しています。テンプレート（`secrets/.env.example`）は全行コメントアウトされた状態で、以下の入力欄があります。`agentrun` の初回実行時にも、無ければ自動で作成されます。

```text
# HF_TOKEN=     huggingface_hub / hf CLI が自動で使用（hf auth login 不要）
```

書式は `KEY=VALUE` を 1 行に 1 つです。上記以外の変数も同じ書式で追加できます。

渡し方と見え方:

- 値は `apptainer exec --env-file <path>` で渡されます。ファイルはジョブ実行時に計算ノード上で Apptainer が読みます。
- この指定によって認証ファイル自体をコンテナへマウントすることはありません。
- `apptainer_exec.sh`、`submit.sbatch`、`capsule.yaml`、`dry-run` の出力には、ファイルのパスと変数名だけが出て、値は書かれません。
- **環境変数になった値はエージェントから読めます**（`env`、`/proc/self/environ` など）。隠せるのはファイルと実行の記録だけです。トークンは権限を絞り、有効期限を付けてください。
  - Hugging Face では、権限を細かく指定できる読み取り専用トークンを使います。利用申請が必要な公開モデルを取得する場合も、必要なリポジトリの読み取り権限に絞ってください。申請不要の公開モデルやデータセットの取得には、トークンは不要です。
- `secrets/.env` に `GH_TOKEN` を書くと、トークンがエージェントに直接渡るため警告が出ます。`secrets/gh.env` に移してください。

別のファイルを使う場合や、秘密情報の環境変数を渡さない場合:

```bash
agentrun assist --agent claude --secrets-file /path/to/other.env
agentrun assist --agent claude --no-secrets
export AGENTRUN_SECRETS_FILE=/path/to/other.env   # 常に別ファイルを使う
```

注意:

- ファイルがグループ / その他のユーザーから読める場合は警告が出ます（`chmod 600` してください）。
- `--repo` や `--bind` のマウント元に秘密情報のファイルが含まれると、`/workspace` などからエージェントに見えてしまうため警告が出ます。この設定リポジトリ自体を `--repo` に指定して起動する場合（`--repo` を省略してこのディレクトリで実行した場合も含む）が該当します。

<a id="github-cli-broker任意"></a>

### GitHub 操作の仲介サービス（任意）

エージェントに GitHub の認証情報を渡さず、許可した `gh` コマンドと `git push`（強制pushとブランチ削除を含む）・`git fetch`・`git pull` を使えるようにする仕組みです。

```bash
./install.sh --apply        # secrets/gh.env が無ければテンプレートから作成（chmod 600）
$EDITOR secrets/gh.env      # GH_TOKEN= のコメントを外して値を入れる
agentrun doctor --agent claude   # gh-broker:token が [OK] になることを確認
```

`secrets/gh.env` に `GH_TOKEN` が設定されていると、すべての実行で仲介サービスが起動します。実行ごとに止める場合は `--no-gh-broker` を付けます。

仕組み:

- `apptainer_exec.sh` はエージェントのコンテナより先に、**別の Apptainer コンテナ** で仲介サービス（`runtime/gh-broker/gh_broker.py`）を起動します。`GH_TOKEN` は `--env-file secrets/gh.env` でこのコンテナにだけ渡ります。
- エージェントのコンテナでは `/usr/local/bin/gh` が `runtime/gh-broker/gh-client` に置き換わります。クライアントはコマンドを Unix ソケット（計算ノードの `/tmp/agentrun-gh.*`、コンテナ内では `/opt/gh-broker/gh.sock`）で仲介サービスに送り、結果を受け取るだけです。
- `git push`・`git fetch`・`git pull`・`git clone` は専用のGit通信経路を使います。一時ホームのGit設定（`url.agentrun://github.com/.insteadOf`）により、GitHubとの通信を `git-remote-agentrun` へ送り、`/opt/gh-broker/git.sock` を通じて仲介サービスが認証します。HTTPS形式、`git@github.com:OWNER/REPO.git`、`ssh://git@github.com/OWNER/REPO.git` のoriginに対応し、リポジトリの `remote.origin.url` 自体は変更しません（`git remote get-url` は書き換え後の `agentrun://` 形式を表示します）。`gh auth setup-git` やトークンの取得は不要です。
- `--containall` により 2 つのコンテナは PID 名前空間が分かれているため、エージェントから仲介サービスのプロセスや環境変数は見えません。`secrets/gh.env` もどちらのコンテナにもマウントされません。
- 仲介サービスは `runtime/gh-broker/allowlist.txt` に書かれたコマンドだけを、書かれた位置引数と長形式のオプションだけで実行します。それ以外（未記載のサブコマンド・オプション、短形式のオプション、URL、余分な位置引数）はすべて拒否します。既定の許可リストは research-harness（RDH）が発行する gh 呼び出しの全体に、`pr close` と、CI の結果を読むだけのコマンド（`run list`・`run view`（`--log`・`--log-failed` を含む）・`pr checks`）を加えたものです。

  ```text
  --version
  auth status
  repo view [repo]: --json
  issue create: --title --body-file --label --repo
  issue view <number>: --json --repo
  issue list: --state --limit --json --repo
  issue comment <number>: --body-file --repo
  issue close <number>: --comment --repo
  pr create: --title --body-file --head --base --draft --repo
  pr view <number|branch>: --json --repo
  pr list: --head --state --limit --json --repo
  pr edit <number|branch>: --body-file --repo
  pr close <number|branch>: --comment --delete-branch --repo
  ```

  書式は `<subcommand> [位置引数] : --flag ...` です。位置引数は `<number>`（Issue/PR 番号）、`<number|branch>`、`[repo]`（`OWNER/NAME`）のいずれかで、`<>` は必須、`[]` は省略可です。URL は受け付けないため、位置引数から別のリポジトリに届くことはありません。オプションの値も検証します（`--body-file` は `-` のみ、`--repo` と `repo view` の引数は `OWNER/NAME`、`--head`/`--base` はブランチ名、`--state`/`--limit`/`--json` は形式）。値を取らないオプションは `gh_broker.py` の `BOOLEAN_FLAGS`（既定は `--draft` と `--delete-branch`）に登録されたものだけです。
- `api`（任意の GitHub API をトークン付きで呼べるため）、`auth token`・`--show-token`、`issue edit`、`pr comment`、`pr merge`、`--attach` などローカルファイルを読むオプションは許可しません。Issue のコメントの読み出しは `gh issue view <番号> --json comments` を使います（100 件を超えるコメントも全件返ることを確認済み）。
- **書き込み先リポジトリの固定**: `secrets/gh.env` の `GH_BROKER_REPOS=owner/name[,owner/name]` を設定すると、`--repo`、`repo view` の引数、クライアントが推定したリポジトリはこのリストに含まれる必要があります。1 つだけ書いた場合はそれが既定の対象になり、推定したリポジトリが違っていても（フォーク先の `origin` など）固定したリポジトリに向けます。未設定の場合はトークンが届く全リポジトリが対象になるため、`doctor` が WARN を出します。
- 対象リポジトリは `--repo`、`GH_REPO`、またはコンテナ内 Git リポジトリの `origin` リモートからクライアントが推定し、仲介サービスに渡します。仲介サービスは空の作業ディレクトリで `gh` を実行し、エージェントが書き換えられる Git の設定を読みません。
- `--body-file FILE` はクライアント（コンテナ内）がファイルを読み、`--body-file -` に置き換えて標準入力で送ります。仲介サービス側でパスを開くことは一切ありません。そのため仲介サービス側で読めるパスを制限する必要はありません（エージェントはコンテナ内で読めるファイルなら `--body-file` を使わなくても本文に書けるため、クライアント側でのパス制限は防御になりません）。
- `pr create` で `--head` を省略すると、クライアントがコンテナ内の現在のブランチを `--head` として付けます（仲介サービスは Git リポジトリの外で `gh` を実行するため）。
- `gh` コマンドの返す出力と仲介ログからは、トークン文字列を `***` に置き換えます。実行・拒否したコマンドとGit通信のHTTP状態は `live/gh_broker.log` に記録します。Gitの通信データはそのまま中継し、仲介サービスが付けた認証ヘッダーはエージェントへ返しません。`issue close`・`pr close` の `--comment` の本文と `--title` はログに文字数だけを残します。
- 実行が終わると仲介サービスは停止し、ソケットディレクトリは削除されます。

制限と注意:

- 対話的な操作（プロンプト、`--web`、`--editor`）は使えません。Issue / PR 番号は明示してください（現在のブランチからの推定は仲介サービス側ではできません）。`pr create --fill` のようにローカルの Git リポジトリを参照する使い方もできません。
- `git push` はすべての形（強制push、`--delete`、タグ、`--mirror` など）を許可し、`git fetch`・`git pull` も許可します。既存の `GH_TOKEN` には対象リポジトリへの **Contents: Read and write** が必要です。`GH_BROKER_REPOS` が設定されている場合、push先もその範囲に限定します。範囲外のリポジトリからのfetch・cloneはトークンを付けずに中継するため、公開リポジトリだけが取得できます（ログには `(anonymous)` と残ります）。`gh` の既定対象とは異なり、許可していないpush先を別のリポジトリへ自動で置き換えることはありません。`--no-gh-broker` の実行では、この認証経路も無効になります。
- Gitのデータはストリームで転送し、仲介サービスはGitHubのpush・fetch用エンドポイント（`git-receive-pack`・`git-upload-pack`）だけへ接続します。GitHubトークンをコンテナのGitへ返すことはありません。転送上限は[GitHubの上限](https://docs.github.com/en/get-started/using-git/troubleshooting-the-2-gb-push-limit)に合わせて1回2 GiBです。明示的な `remote.NAME.pushurl` がある場合はGit側でその設定が優先されるため、pushurlを解除するか `agentrun://github.com/OWNER/REPO.git` を指定してください。
- エージェントは許可リストの範囲内でなら `gh` を自由に使えます（Issue の大量作成など）。許可リストとトークンの権限（例: Issue・プルリクエストの読み書きとメタデータの読み取りだけを許可し、対象リポジトリも限定する）の両方で絞ってください。
- コンテナ内の `/usr/bin/gh` を直接呼ぶことはできますが、認証情報が無いため認証の必要な操作は失敗します。
- `gh` はイメージ（`base-system.def`）に入っています。`gh` 追加前にビルドした `.sif` の場合は再ビルドしてください。`git pull` で `base-system.def` が更新されていれば `build-images.sh --run` でシステムイメージが作り直されます。確実に作り直す場合は `--run --force` を使います。
- 隔離は Apptainer の名前空間と「トークンファイルをマウントしない」ことに依存しています。同じ UID で動くため、カーネルの脆弱性などによるコンテナからの脱出までは防げません。
- Claude・Codex・Antigravityの設定と共通フックでは、強制pushを含むpush・fetch・pull・mergeを禁止しません。GitHubが受け付けるかは、トークンの権限とリモート側のブランチ保護で決まります。保護したいブランチ（`main` など）はGitHubのブランチ保護で強制pushと削除を禁止してください。既存runをresumeする際は、保存済みClaude設定にある旧 `Bash(git push *)` 拒否だけを取り除き、ほかの設定は保持します。

---

[← 作業を別のエージェントに任せる](delegation.md) ・ [← 目次](../USER_MANUAL.md) ・ [スキル・拡張・道具を足す →](extending.md)
