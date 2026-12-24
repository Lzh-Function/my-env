"""Turn an archived conversation (conversation.md) into a note that reads well in Obsidian.

The archive itself is not changed; this only shapes what `history export-md` writes:
tool calls and metadata go into collapsed callouts, turn headings get a short local time,
and headings or #tags inside messages no longer leak into the outline or tag list.
"""

import html
import json
import os
import re
from datetime import datetime, timedelta, timezone

import history_context
import history_delivery
import history_orchestration

# Bump when the note layout changes so export-md rewrites notes it wrote earlier.
FORMAT = 11

TURN = re.compile(r"### (User|Assistant) · (.*)")
SESSION = re.compile(r"## Session: (.*) \((worker|reviewer), (codex|claude|antigravity)\)")
REVIEW = re.compile(r"## Review: (.*)")
REVIEW_FILE = re.compile(r"### (conversation\.md|review_findings\.json|response\.json)")
DELEGATION = re.compile(r"## Delegation: (.*)")
ORCHESTRATION = re.compile(r"## Orchestration(?:: (t-[0-9a-f]{20})| (?:plan|parent|notice): [0-9a-f]{24})")
# history_export.DELEGATION_RESULT (not imported: history_export imports this module).
DELEGATION_RESULT = re.compile(r"### Delegate report \((result\.md), quoted as data\)")
SUMMARY = re.compile(r"<summary>(.*)</summary>")
FENCE_OPEN = re.compile(r"(`{3,})(\S*)")
COMPACTED = "_Context compacted; original records above remain part of this archive._"
EMPTY = "No persisted conversation records were found."
# Messages the CLIs inject as "user" turns; they are not what the person typed.
INJECTED = re.compile(r"\s*(?:<[a-z_]+>|# AGENTS\.md instructions)")

TEXT_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
CODE_SPAN = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)")
TAG = re.compile(r"(?<!\S)#(?=[^\s#])")
NAMES = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
ROLES = {"worker": "作業担当", "reviewer": "監査役"}
REVIEW_FILES = {"conversation.md": ("quote", "監査のやり取り"),
                "review_findings.json": ("abstract", "監査の指摘"),
                "response.json": ("abstract", "指摘への返答")}
# Headings followed by a blank line and a fenced block: (token kind, pattern).
SECTIONS = (("session", SESSION), ("review", REVIEW), ("review-file", REVIEW_FILE),
            ("delegation", DELEGATION), ("delegation-result", DELEGATION_RESULT),
            ("orchestration", ORCHESTRATION))


def zone():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("AGENTRUN_TIMEZONE") or "Asia/Tokyo")
    except Exception:  # noqa: BLE001 - no tz database: fall back to JST
        return timezone(timedelta(hours=9))


def short_time(stamp, tz):
    try:
        moment = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).strftime("%m/%d %H:%M")


def take_fence(lines, start):
    """(mark, language, content lines, next index) for the archive fence opening at start."""
    match = FENCE_OPEN.fullmatch(lines[start]) if start < len(lines) else None
    if not match:
        return None
    try:
        end = lines.index(match.group(1), start + 1)  # the archive's mark is longer than any run inside
    except ValueError:
        return None
    return match.group(1), match.group(2), lines[start + 1:end], end + 1


def tokens(markdown):
    """Split the archive into its structural pieces; everything else is message text."""
    lines = markdown.split("\n")
    text, index = [], 0

    def flush():
        nonlocal text
        if text:
            yield ("text", text)
        text = []

    while index < len(lines):
        line = lines[index]
        nxt = lines[index + 1] if index + 1 < len(lines) else None
        found = None
        if line == "<details>" and nxt is not None and SUMMARY.fullmatch(nxt) and index + 2 < len(lines) \
                and lines[index + 2] == "":
            fence = take_fence(lines, index + 3)
            end = fence[3] if fence else len(lines)
            if end < len(lines) and lines[end] == "":
                end += 1  # history_export writes a blank line before the closing tag
            if fence and end < len(lines) and lines[end] == "</details>":
                label = html.unescape(SUMMARY.fullmatch(nxt).group(1))
                found = (("detail", label, fence), end + 1)
        elif nxt == "" and any(pattern.fullmatch(line) for _, pattern in SECTIONS):
            fence = take_fence(lines, index + 2)
            if fence:
                for kind, pattern in SECTIONS:
                    match = pattern.fullmatch(line)
                    if match:
                        found = ((kind, match.groups(), fence), fence[3])
                        break
        elif TURN.fullmatch(line):
            found = (("turn",) + TURN.fullmatch(line).groups(), index + 1)
        elif line == "## Archive notes":
            found = (("heading", "## アーカイブの注記"), index + 1)
        elif line == COMPACTED:
            found = (("compacted",), index + 1)
        if found:
            yield from flush()
            yield found[0]
            index = found[1]
        else:
            text.append(line)
            index += 1
    yield from flush()


def trimmed(lines):
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def plain(text):
    text = TAG.sub(r"\\#", text)
    return text.replace("[[", r"\[\[").replace("%%", r"\%\%")


def inline(line):
    parts, last = [], 0
    for match in CODE_SPAN.finditer(line):
        parts += [plain(line[last:match.start()]), match.group()]
        last = match.end()
    return "".join(parts) + plain(line[last:])


def readable(lines):
    """Message text with headings turned into bold lines and accidental tags/links escaped."""
    out, fence = [], None
    for line in lines:
        opening = TEXT_FENCE.match(line)
        if fence:
            # Code is kept as is, except a line that would read as a block marker gets one leading space.
            out.append(" " + line if line.startswith("%% agentrun:") else line)
            closing = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", line)
            if closing and closing.group(1)[0] == fence[0] and len(closing.group(1)) >= len(fence):
                fence = None
        elif opening:
            fence = opening.group(1)
            out.append(line)
        elif HEADING.fullmatch(line):
            out.append("**" + inline(HEADING.fullmatch(line).group(1)) + "**")
        else:
            out.append(inline(line))
    if fence:
        out.append(fence)  # an unclosed block would swallow the rest of the note
    return out


def code(mark, language, content):
    return [mark + language, *content, mark]


def callout(kind, title, lines, folded=True):
    title = " ".join(title.split())
    head = f"> [!{kind}]{'-' if folded else ''} {title}"
    return [head, *(("> " + line) if line else ">" for line in lines)]


def detail(label, fence, tz):
    mark, language, content, _ = fence
    parts = [part.strip() for part in label.split(" · ")]
    when = next((short_time(p, tz) for p in reversed(parts) if short_time(p, tz)), "")
    suffix = f" · {when}" if when else ""
    kind = "example"
    if parts[0].startswith("Tool call: "):
        title = "🔧 " + parts[0][len("Tool call: "):]
    elif parts[0].startswith("Tool result: "):
        title = "↩️ 結果: " + parts[0][len("Tool result: "):]
        kind = "quote"
        if content and content[0] in ("is_error: True", "is_error: true"):
            kind, title = "failure", title + "（エラー）"
        if content and content[0].startswith("is_error: "):
            content = content[2:] if len(content) > 1 and not content[1] else content[1:]
    elif parts[0] == "Command execution":
        title = "💻 コマンド"
        try:
            command = json.JSONDecoder().raw_decode("\n".join(content))[0].get("command")
        except (ValueError, AttributeError):
            command = None
        if command:
            command = " ".join(command) if isinstance(command, list) else str(command)
            title += ": " + (command if len(command) <= 60 else command[:59] + "…")
    elif parts[0] == "Thinking":
        title, kind = "💭 思考", "abstract"
    elif parts[0] == "File changes":
        title = "📝 ファイル変更"
    elif parts[0] in history_delivery.LABELS:
        title, kind = "📣 " + history_delivery.LABELS[parts[0]], "note"
    elif parts[0] == "System message":
        title = "📣 システムメッセージ"
        kind = "note"
    else:
        title = label
    return callout(kind, title + suffix, code(mark, language, content))


# Each folded block sits between these lines, so tools can drop them without parsing callouts.
# They are Obsidian comments (hidden when reading), and messages cannot contain them: plain()
# escapes "%%" in message text. Keep the wording stable; agents and scripts match on it.
BEGIN = "%% agentrun:begin {} %%"
END = "%% agentrun:end %%"
# An HTML comment (hidden in Obsidian, unlike %% it may contain "%%") telling a reader how to skip them.
GUIDE = ("<!-- agentrun: このノートの会話以外の部分（ツールの呼び出しと結果、コマンド出力、セッション情報、"
         "自動で挿入されたメッセージ、モデルの思考、相互監査の詳細）は、行頭の \"%% agentrun:begin <種類> %%\" の行から "
         "\"%% agentrun:end %%\" の行までに入っています。種類は tool, thinking, session, injected, review です。"
         "会話だけを読むときは次で除けます: sed '/^%% agentrun:begin /,/^%% agentrun:end %%$/d' NOTE.md -->")
# The guide of a note with delegations (FORMAT 9): it names their kind too. Notes without any keep
# GUIDE as it was, so they read exactly as before.
DELEGATE_GUIDE = GUIDE.replace("、相互監査の詳細）", "、相互監査の詳細、委任した作業の詳細）").replace(
    "injected, review です", "injected, review, delegate です")
GUIDES = (GUIDE, DELEGATE_GUIDE)


def folded(kind, block):
    """A collapsed block wrapped in markers; blank lines keep the markers out of the callout."""
    return [[BEGIN.format(kind)], block, [END]]


def literal(value):
    """One line of quoted data, including reports containing links or block markers."""
    return re.sub(r"([\\`*_{}\[\]<>#%|~$!^])", r"\\\1", " ".join(value.split()))


def paths(values):
    return "、".join(literal(value) for value in values)


def excluded(item):
    return [f"- 監査対象外　{literal(path)}（{literal(reason)}）"
            for path, reason in item.get("excluded_artifacts", {}).items()]


def at(item, tz):
    return f"{short_time(item['created_at'], tz)} · run `{item['run_id']}`"


def plan_blocks(records, tz):
    groups = {}
    states = {"open": "進行中", "closed": "完了", "abandoned": "中止"}
    for row in records:
        groups.setdefault(row["plan_id"], []).append(row)
    for plan_id, changes in groups.items():
        last = changes[-1]
        title = f"計画 · {literal(plan_id)} · {states[last['status']]} · {literal(last.get('goal', '')[:70])}"
        body = []
        for row in reversed(changes):
            if body:
                body.append("")
            body.append(f"**第 {row['revision']} 版 · {states[row['status']]}** · {at(row, tz)}")
            for key, label in (("goal", "目標"), ("decisions", "決定事項"), ("acceptance", "完了条件"),
                               ("next_steps", "次の作業"), ("reason", "中止理由")):
                if key in row:
                    body.append(f"- {label}　{literal(row[key])}")
        yield from folded("delegate", callout("abstract", title, body))


def parent_block(records, tz):
    body = []
    for row in records:
        kind = row["kind"]
        if kind == "direct":
            detail = "直接作業の理由　" + literal(row["reason"])
        elif kind == "exclusions":
            detail = "生成物の除外を申請"
        elif kind == "cleared":
            detail = "監査待ちを解除"
        else:
            detail = "編集" if kind == "edit" else "保存時点の状態"
            if row.get("reason"):
                detail += " · " + literal(row["reason"])
            if row.get("review_due"):
                detail += " · 要監査"
            if row.get("partial"):
                detail += " · 対象の一部のみ記録"
        if row.get("revision"):
            detail += " · `" + row["revision"][:10] + "`"
        body.append(f"- {at(row, tz)} · {detail}")
        if row.get("added_paths"):
            body.append("  - 新たな対象　" + paths(row["added_paths"]))
        if row.get("paths"):
            body.append("  - 対象　" + paths(row["paths"]))
        body += excluded(row)
    return folded("delegate", callout("note", "親の直接作業", body))


def notification_block(records, tz):
    body = []
    for row in records:
        body.append(f"- {at(row, tz)} · {literal(row['receipt'])}")
        body.append("  - " + history_delivery.describe(row))
        times = [label + " " + short_time(row[key], tz)
                 for key, label in (("delivered_at", "配信"), ("visible_at", "表示"), ("read_at", "結果取得"),
                                    ("resolved_at", "対応")) if row.get(key)]
        if times:
            body.append("  - " + " / ".join(times))
    return folded("delegate", callout("info", f"通知の記録 · {len(records)} 件", body))


def task_block(task, tz, archive_id):
    """One closed callout per assignment. Reports are single-line quoted data."""

    def model(route):
        return " / ".join(literal(route[key]) for key in ("agent", "model", "effort") if key in route)

    labels = {"implementation": "実装", "documentation": "文書作成", "investigation": "調査",
              "literature": "公開文献調査", "code_review": "コードレビュー"}
    outcomes = {"approve": "承認", "request_changes": "変更要求", "incomplete": "確認不足",
                "completed": "完了", "verified": "親の確認待ち", "done": "作業終了",
                "review_coverage": "監査範囲の不一致", "unresolved_findings": "未解決の指摘",
                "changes_requested": "変更要求", "needs_scope": "監査範囲の指定待ち", "needs_input": "回答待ち",
                "execution_done": "実行終了", "unknown": "結果不明", "failed": "失敗", "cancelled": "中止",
                "stale": "再確認が必要", "blocked": "保留", "batch_approved": "この組のみ確認済み"}
    operations = {"recheck": "再監査", "repair": "修正", "replan": "再計画", "reply": "回答後の再開",
                  "retry": "再試行", "auto_retry": "自動再試行", "scope": "範囲指定後の監査",
                  "auto_review": "自動監査", "parent_review": "親の作業の監査", "review_batch": "分割監査の続き"}
    role = labels.get(task["capability"], literal(task["capability"]))
    if task.get("parent_review"):
        role = "親の作業の監査"
    target = task["paths"][0] if task["paths"] else task["plan_id"]
    target = literal(target[:60] + ("…" if len(target) > 60 else ""))
    status = outcomes.get(task["status"], task["status"])
    title = f"{role} · {target} · {status} · {model(task['route'])}"
    body = [f"計画 `{task['plan_id']}` / タスク `{task['task_id']}` / {at(task, tz)}"]
    if task.get("parent_revision"):
        body.append(f"- 親の編集　`{task['parent_revision'][:10]}`")
    body += excluded(task)
    if task["depends_on"]:
        body.append("- 依存先　" + paths(task["depends_on"]))
    if task["paths"]:
        body.append("- 対象　" + paths(task["paths"]))
    if task["parallel"]:
        body.append("- 並列編集")
    if task["replans"]:
        body.append(f"- 再計画 {task['replans']} 回")
    if task.get("error_kind"):
        body.append("- エラー　" + literal(task["error_kind"]))
    for number, attempt in enumerate(task["attempts"], 1):
        phase = "レビュー" if attempt["phase"] == "review" else role
        verdict = attempt.get("verdict")
        outcome = attempt.get("review_issue") or attempt.get("error_kind")
        if not outcome and attempt.get("status") in ("needs_input", "failed", "blocked"):
            outcome = attempt["status"]
        if outcome == "unresolved_findings" and verdict == "request_changes":
            outcome = "request_changes"
        if not outcome:
            result = attempt.get("outcome")
            if verdict == "approve" and not result:
                outcome = "判定未記録"
            else:
                outcome = (verdict if result in (None, "verified") and verdict else result or attempt.get("status")
                           or "結果未記録")
        body += ["", f"**{number}. {phase}** · {model(attempt)} · {outcomes.get(outcome, literal(outcome))}"]
        details = ["代替モデル"] if attempt.get("fallback") else []
        if attempt.get("operation") in operations:
            details.append(operations[attempt["operation"]])
        if attempt.get("parent_revision") and attempt["parent_revision"] != task.get("parent_revision"):
            details.append(f"親の編集 `{attempt['parent_revision'][:10]}`")
        if attempt.get("error_kind") and attempt["error_kind"] != (attempt.get("review_issue") or outcome):
            details.append("エラー " + literal(attempt["error_kind"]))
        if attempt.get("round"):
            details.append(f"第 {attempt['round']} ラウンド")
        batch = attempt.get("review_batch")
        if batch:
            details.append(f"追加資料 {batch['index']}/{batch['total']} 組目")
        details.extend(history_orchestration.research_details(attempt))
        if attempt.get("run_id"):
            details.append(f"run `{attempt['run_id']}`")
        for key, label in (("started_at", "開始"), ("ended_at", "終了")):
            if key in attempt:
                details.append(label + " " + short_time(attempt[key], tz))
        if attempt.get("reported_model"):
            details.append("実行モデル " + literal(attempt["reported_model"]))
        if attempt.get("revision"):
            details.append(f"再計画 {attempt['revision']} 回目")
        if "seconds" in attempt:
            details.append(f"{attempt['seconds']} 秒")
        for key, label in (("input_tokens", "入力"), ("output_tokens", "出力"), ("tokens", "計")):
            if key in attempt:
                details.append(f"{label} {attempt[key]:,} トークン")
        if details:
            body.append("- " + " / ".join(details))
        if batch:
            body.append(f"- 追加資料　{len(batch['paths'])} 件、{batch['bytes']:,} バイト "
                        f"（資料一式 `{batch['set_id'][:12]}`）　" + paths(batch["paths"]))
        elif attempt.get("invalid_batch"):
            body.append("- 追加資料の記録が不正なため、対象の組を確認できませんでした。")
        if verdict and verdict != outcome:
            body.append(f"- 監査担当の申告　`{verdict}`")
        for key, label in (("missing", "未確認"), ("extra", "範囲外")):
            coverage = attempt.get("coverage", {})
            if coverage.get(key):
                count = coverage.get(key + "_count", len(coverage[key]))
                body.append(f"- {label} {count} 件　" + paths(coverage[key]))
        if attempt.get("summary"):
            body.append("- 報告　" + literal(attempt["summary"]))
        if attempt.get("changed_paths"):
            body.append("- 変更を確認したファイル　" + paths(attempt["changed_paths"]))
        if attempt.get("artifacts") and attempt["artifacts"] != attempt.get("changed_paths"):
            body.append("- 成果物　" + paths(attempt["artifacts"]))
        body.extend("- 指摘　" + literal(finding) for finding in attempt.get("findings", []))
        body.extend("- 質問　" + literal(question) for question in attempt.get("questions", []))
        if attempt.get("report_unavailable"):
            body.append("- 報告全文を取得できませんでした。記録のある部分だけを表示しています。")
        elif attempt.get("report_ref") and archive_id:
            if attempt.get("report_recovered"):
                body.append("- 元の報告を読めなかったため、検証済みの保存内容を使用しました。")
            for key, label in (("findings", "指摘"), ("questions", "質問"), ("artifacts", "成果物"),
                               ("checked_paths", "確認パス")):
                if key + "_count" in attempt:
                    body.append(f"- {label}は全 {attempt[key + '_count']} 件です。")
            prefix = "報告は抜粋です。全文" if attempt.get("truncated") else "報告全文"
            body.append(f"- {prefix}　`agentrun history report {archive_id} {task['task_id']} {number}`")
    if task.get("acceptance_evidence"):
        body += ["", "**親の確認**　" + literal(task["acceptance_evidence"])]
    if task.get("confirmed_at"):
        source = f" · run `{task['confirmed_run_id']}`" if task.get("confirmed_run_id") else ""
        body.append("- 受理　" + short_time(task["confirmed_at"], tz) + source)
    return folded("delegate", callout("info", title, body))


def session_role(role, provider, fence, orchestrator):
    if not orchestrator or role != "worker":
        return ROLES[role]
    try:
        details = json.loads("\n".join(fence[2]))
    except (ValueError, RecursionError):
        return ROLES[role]
    if not isinstance(details, dict):
        return ROLES[role]
    return "親エージェント" if history_context.subagent_parent(provider, details) is None else "サブエージェント"


def obsidian_body(markdown, tz=None, tasks=None, records=None, archive_id=None):
    tz = tz or zone()
    items = list(tokens(markdown))
    out, provider, index = [[GUIDE]], "claude", 0
    while index < len(items):
        item = items[index]
        kind = item[0]
        following = items[index + 1] if index + 1 < len(items) else None
        if kind == "session":
            (_stem, role, provider), fence = item[1], item[2]
            label = session_role(role, provider, fence, tasks is not None)
            out.append([f"## {label}のセッション（{NAMES[provider]}）"])
            out += folded("session", callout("info", "セッション情報", code(*fence[:3])))
        elif kind == "review":
            out.append([f"## 相互監査: {item[1][0]}"])
            out += folded("review", callout("info", "監査の状態", code(*item[2][:3])))
        elif kind == "review-file":
            name, (mark, language, content, _) = item[1][0], item[2]
            style, label = REVIEW_FILES[name]
            body = readable(trimmed(content)) if language == "markdown" else code(mark, language, content)
            out += folded("review", callout(style, f"{label}（{name}）", body))
        elif kind == "delegation":
            out.append([f"## 委任した作業: {plain(item[1][0])}"])
            out += folded("delegate", callout("info", "委任の状態", code(*item[2][:3])))
        elif kind == "delegation-result":
            # result.md quotes the delegate's own report: shown as a quote, never as conversation.
            body = readable(trimmed(item[2][2]))
            out += folded("delegate", callout("quote", "委任先の報告（result.md。データとして読むもの）", body))
        elif kind == "orchestration":
            # Tasks below come from the collector's metadata, never from arbitrary transcript text.
            if tasks is None and records is None:
                out += folded("delegate", callout("info", "タスクの記録", code(*item[2][:3])))
        elif kind == "turn":
            role, stamp = item[1], item[2]
            when = short_time(stamp, tz)
            suffix = f" · {when}" if when else ""
            body = trimmed(following[1]) if following and following[0] == "text" else []
            if body and following:
                index += 1
            # Older archives stored an entire terminal paste as one user turn.
            messages = history_delivery.relay_parts("\n".join(body)) if role == "User" else [None]
            for text in messages:
                lines = text.split("\n") if text else body
                label = history_delivery.notification_label(text) if text else None
                if label:
                    mark = "`" * (1 + max([2] + [len(m[0]) for m in re.finditer(r"`+", text)]))
                    out += folded("injected", callout("note", "📣 " + history_delivery.LABELS[label] + suffix,
                                                      code(mark, "text", lines)))
                elif text and INJECTED.match(text):
                    out += folded("injected", callout("note", "⚙️ 自動で挿入されたメッセージ" + suffix, readable(lines)))
                else:
                    name = "🧑 ユーザー" if role == "User" else "🤖 " + NAMES[provider]
                    out.append([f"### {name}{suffix}"])
                    if lines:
                        out.append(readable(lines))
        elif kind == "detail":
            # Thinking has its own marker so it can be dropped separately from tool output.
            kind = "thinking" if item[1].startswith("Thinking") else "tool"
            if item[1].partition(" · ")[0] in history_delivery.LABELS:
                kind = "injected"
            out += folded(kind, detail(item[1], item[2], tz))
        elif kind == "heading":
            out.append([item[1]])
        elif kind == "compacted":
            out.append(callout("info", "ここで文脈が圧縮されました（それ以前の記録もこのノートに残っています）", [], folded=False))
        else:
            body = trimmed(item[1])
            if body == [EMPTY]:
                body = ["保存された会話の記録はありませんでした。"]
            if body:
                out.append(readable(body))
        index += 1
    if tasks is not None:
        out.append(["## Orchestration", "", history_orchestration.counts(tasks)])
        if tasks and not archive_id:
            out.append(["旧形式の履歴です。報告は抜粋の場合があります。元の run が残っていれば `agentrun history RUN_ID` で再収集できます。"])
        if records and any(records.values()):
            out.append([history_orchestration.context_counts(records)])
            out.extend(plan_blocks(records["plans"], tz))
            if records["parent"]:
                out += parent_block(records["parent"], tz)
        for task in tasks:
            out += task_block(task, tz, archive_id)
    if records and records["notifications"]:
        out += notification_block(records["notifications"], tz)
    if tasks or any(item[0] in ("delegation", "orchestration") for item in items):
        out[0] = [DELEGATE_GUIDE]
    return "\n\n".join("\n".join(block) for block in out) + "\n"
