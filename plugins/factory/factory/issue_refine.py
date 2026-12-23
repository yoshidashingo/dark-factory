"""Local, bounded issue refinement. Input and graph prose are data only."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from . import domain_knowledge, sources

_DEPENDS_RE = re.compile(r"\s*\[depends:\s*[0-9, ]+\][。.!！]?$", re.I)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def _text(value, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Invalid refinement text")
    if any(unicodedata.category(c) in {"Cc", "Cf"} and c not in "\n\t\r" for c in value):
        raise ValueError("Control characters in refinement text")
    if sources._contains_obvious_secret(value) or domain_knowledge.INSTRUCTION.search(value):
        raise ValueError("Sensitive or instruction-like refinement input")
    return value.strip()


def _unix_newlines(value):
    """Use one line ending everywhere, as saved knowledge accepts no other."""
    if isinstance(value, list):
        return [_unix_newlines(item) for item in value]
    if isinstance(value, dict):
        return {key: _unix_newlines(item) for key, item in value.items()}
    return domain_knowledge._unix_newlines(value)


def _undecided(value):
    return (value in {"判断を保留する", "保留して根拠を確認する", "未定", "保留", "不明", "後で決める"}
            or bool(re.fullmatch(r"(?:まだ)?(?:未定|不明|保留)(?:です|とする)?[。.]?", value)))


def _request(value):
    if isinstance(value, str):
        return {"title": "", "body": _text(value), "url": ""}
    if not isinstance(value, dict) or set(value) - {"title", "body", "url"}:
        raise ValueError("request must be text or a title/body/url object")
    title = _text(value["title"], 500) if value.get("title") else ""
    body = _text(value["body"]) if value.get("body") else title
    if not body:
        raise ValueError("request needs a title or body")
    url = _text(value["url"], 500) if value.get("url") else ""
    if url and not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[1-9][0-9]*", url):
        raise ValueError("Only canonical GitHub issue URLs are accepted")
    return {"title": title, "body": body, "url": url}


def _matches(node, text):
    terms = [node.get("label", ""), *node.get("aliases", []), *node.get("prohibited", [])]
    return any(isinstance(t, str) and len(t.strip()) >= 2 and
               t.casefold() in text.casefold() for t in terms)


def _related(graph, text):
    active = {n["id"] for n in graph.get("nodes", []) if n.get("status") == "active"}
    direct = {n["id"] for n in graph.get("nodes", []) if n["id"] in active and _matches(n, text)}
    related = set(direct)
    for e in graph.get("edges", []):
        a, b = e.get("from"), e.get("to")
        if (e.get("status") == "active" and e.get("kind") in
            {"supports", "depends_on", "contradicts", "alternative_to"}
            and a in active and b in active and ({a, b} & direct)):
            related.update((a, b))
    return related


def _acceptance_question(q):
    return (q["id"] == "acceptance" or q["id"].startswith("acceptance-")
            or any(word in q["question"].casefold()
                   for word in ("受け入れ", "受入", "完了条件", "acceptance")))


def _questions(payload, graph, request):
    raw = payload.get("questions", [])
    if not isinstance(raw, list) or len(raw) > 24:
        raise ValueError("Invalid questions")
    result = []
    for q in raw:
        if not isinstance(q, dict) or set(q) != {
            "id", "question", "recommendation", "options", "depends_on",
            "context", "tradeoff", "change_cost"
        }:
            raise ValueError("Question fields are incomplete")
        if not isinstance(q["id"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", q["id"]):
            raise ValueError("Invalid question ID")
        for field in ("question", "recommendation", "context", "tradeoff", "change_cost"):
            _text(q[field], 1000)
        opts = q["options"]
        if not isinstance(opts, list) or not 2 <= len(opts) <= 6:
            raise ValueError("Question needs two to six options")
        for option in opts:
            _text(option, 500)
        if len(set(opts)) != len(opts) or q["recommendation"] not in opts:
            raise ValueError("Recommendation must identify one unique option")
        if not isinstance(q["depends_on"], list) or any(not isinstance(x, str) for x in q["depends_on"]):
            raise ValueError("Invalid question dependencies")
        result.append(dict(q))
    def normalize_question(text):
        return re.sub(r"[\s。.!！?？]+", "", text).casefold()

    # Explicit questions in the request remain unresolved even with a plan.
    known_questions = {normalize_question(q["question"]) for q in result}
    for match in re.finditer(r"[^。！？!?？\n]*[?？]|[^。！？!?？\n]*ですか。", request["body"]):
        question = match.group().strip()
        if not question or normalize_question(question) in known_questions:
            continue
        ident = "open-" + _digest([request, question])[:12]
        result.append({"id": ident, "question": question,
                       "recommendation": "根拠を確認して回答する",
                       "options": ["根拠を確認して回答する", "判断を保留する"],
                       "depends_on": [], "context": question,
                       "tradeoff": "回答によって実装範囲や検証方法が変わる。",
                       "change_cost": "未決のまま実装すると設計や検証のやり直しが生じる。",
                       "free_text_required": True})
        known_questions.add(normalize_question(question))
    body = request["body"]
    # Headings and concrete plans can provide the necessary information.
    # Ask for missing details rather than treating an aspiration as a task.
    fields = [
        ("purpose", "この変更で誰のどの問題を解決しますか。",
         "利用者と困っている操作を具体的に示す", "現状の問題が不明だと実装の優先順位が決まらない。"),
        ("scope", "今回変更する範囲と対象外はどこですか。",
         "対象の操作と対象外を明示する", "範囲の変更は設計とテストの見直しを伴う。"),
        ("acceptance", "どの入力で何が起きれば完了と判断できますか。",
         "入力と期待結果を具体的に示す", "完了条件を後から変えると検証のやり直しが必要になる。"),
    ]
    generated = []
    previous = []
    clauses, _, acceptance_lines, _ = _clauses(request)
    for field, question, recommendation, cost in fields:
        if field == "acceptance" and len(clauses) > 1:
            continue
        headings = [m.casefold() for m in re.findall(r"(?m)^\s*#{1,6}\s*(.+)$", body)]
        markers = {"purpose": ("目的", "背景", "purpose", "background"),
                   "scope": ("対象外", "範囲", "scope"),
                   "acceptance": ("受け入れ", "受入", "acceptance")}
        if any(any(m in h for m in markers[field]) for h in headings):
            continue
        if any(q["id"] == field or (field == "acceptance" and _acceptance_question(q))
               or any(m in q["question"].casefold() for m in markers[field])
               for q in raw):
            continue
        ident = field + "-" + _digest(request)[:12]
        generated.append({"id": ident, "question": question,
                       "recommendation": recommendation,
                       "options": [recommendation, "判断を保留する"],
                       "depends_on": previous, "context": "依頼の " + field,
                       "tradeoff": "具体化には確認が必要だが、実装範囲と検証の解釈を揃えられる。",
                       "change_cost": cost, "free_text_required": True})
        previous = [ident]
    if len(clauses) > 1 and not any(_acceptance_question(q) for q in raw):
        for clause in clauses:
            clean = _DEPENDS_RE.sub("", clause).strip()
            if any(clean in line or line in clean for line in acceptance_lines):
                continue
            ident = "acceptance-" + _digest(clean)[:12]
            generated.append({"id": ident, "question": f"「{clean}」はどの入力と期待結果で確認しますか。",
                              "recommendation": "入力と期待結果を具体的に示す",
                              "options": ["入力と期待結果を具体的に示す", "判断を保留する"],
                              "depends_on": previous, "context": "変更: " + clean[:300],
                              "tradeoff": "変更ごとの完了条件を確認すると検証漏れを防げる。",
                              "change_cost": "後からの変更は対応するテストの見直しを要する。",
                              "free_text_required": True})
            previous = [ident]
    # A plan can resolve missing details, while previously asked questions
    # must survive adding a plan so their answers remain in the record.
    answer_ids = {a.get("question_id") for a in payload.get("answers", []) if isinstance(a, dict)}
    saved = any(n.get("kind") == "decision" and n.get("status") == "active"
                and any(n.get("label") == q["id"] and n.get("context") == _scope(request, q)
                        for q in generated) for n in graph.get("nodes", []))
    if not payload.get("plan") or saved or any(q["id"] in answer_ids for q in generated):
        result.extend(generated)
    # Surface relevant contradictory approved knowledge before proposing work.
    nodes = {n["id"]: n for n in graph.get("nodes", []) if n.get("status", "active") == "active"}
    relevant = _related(graph, request["title"] + "\n" + request["body"])
    for edge in graph.get("edges", []):
        a, b = edge.get("from"), edge.get("to")
        if edge.get("status") != "active" or edge.get("kind") != "contradicts" or not ({a, b} & relevant) or a not in nodes or b not in nodes:
            continue
        ident = "conflict-" + _digest([a, b])[:12]
        result.append({
            "id": ident, "question": f"矛盾する根拠 {a} と {b} のどちらを採用しますか。",
            "recommendation": "保留して根拠を確認する",
            "options": ["保留して根拠を確認する", f"{a} を採用する", f"{b} を採用する"],
            "depends_on": [], "context": f"{a}: {nodes[a].get('text', '')[:300]} / {b}: {nodes[b].get('text', '')[:300]}",
            "tradeoff": "一方を採用すると他方の根拠との整合性が変わる。",
            "change_cost": "実装後の変更は既存の仕様とテストの修正を要する。",
        })
    by_id = {q["id"]: q for q in result}
    if len(by_id) != len(result):
        raise ValueError("Duplicate question ID")
    ordered, pending = [], dict(by_id)
    while pending:
        ready = [q for q in pending.values() if all(d in {x["id"] for x in ordered} for d in q["depends_on"])]
        if not ready:
            raise ValueError("Unknown or cyclic question dependency")
        for q in ready:
            ordered.append(q)
            del pending[q["id"]]
    # Reuse only a decision with an exact question label and context. The context
    # binds the request and the whole question, so a free-text answer is reusable
    # too. An answer that would not settle the question is asked again.
    # Its presence is evidence for refinement and never execution approval.
    reused = {}
    for q in ordered:
        scope = _scope(request, q)
        matches = [n for n in nodes.values() if n.get("kind") == "decision"
                   and n.get("label") == q["id"] and n.get("context") == scope
                   and not _undecided(n.get("text", ""))
                   and not (q.get("free_text_required") and n.get("text") in q["options"])]
        if len(matches) > 1:
            raise ValueError("Multiple matching decisions require knowledge review")
        if matches:
            reused[q["id"]] = matches[0]
    return ordered, sorted(relevant), reused


def _scope(request, q):
    # Bind decisions to the whole request and question, including alternatives.
    description = (f"文脈: {q['context']}\n質問: {q['question']}\n選択肢: {' / '.join(q['options'])}"
            f"\n推奨: {q['recommendation']}\n判断の背景: {q['tradeoff']}"
            f"\n変更時の影響: {q['change_cost']}")
    return description.encode("utf-8")[:3400].decode("utf-8", "ignore") + "\n対象識別: " + _digest([request, q])[:32]


def _proposal(repo, request, decisions, questions):
    by_id = {q["id"]: q for q in questions}
    entries = []
    for d in decisions:
        if d["source"] != "user":
            continue
        q = by_id[d["question_id"]]
        scope = _scope(request, q)
        entries.append({"id": "decision-" + _digest([scope, d["answer"]])[:24],
                        "label": q["id"], "context": scope, "kind": "decision",
                        "text": d["answer"], "evidence": {"user_quote": d["answer"]}})
    if not entries:
        return {}
    proposal = {"entries": entries, "edges": []}
    return {"knowledge_proposal": proposal,
            "knowledge_review": domain_knowledge.run(repo, "propose", proposal, None)}


def _decisions(repo, payload, graph, request):
    questions, relevant, reused = _questions(payload, graph, request)
    answers = payload.get("answers", [])
    if not isinstance(answers, list) or len(answers) > len(questions):
        raise ValueError("Invalid answers")
    decisions = []
    cursor = 0

    def finish(status, **extra):
        return {"status": status, "decisions": decisions, "evidence": relevant,
                **extra, **_proposal(repo, request, decisions, questions)}

    for q in questions:
        answer = answers[cursor] if cursor < len(answers) else None
        if q["id"] in reused:
            n = reused[q["id"]]
            if isinstance(answer, dict) and answer.get("question_id") == q["id"]:
                if set(answer) != {"question_id", "answer"} or answer["answer"] != n["text"]:
                    raise ValueError("Answer conflicts with existing knowledge; review it first")
                cursor += 1
            decisions.append({"question_id": q["id"], "answer": n["text"],
                              "context": q["context"], "knowledge_id": n["id"],
                              "source": "existing"})
            continue
        if answer is None:
            return finish("question", question=q)
        if not isinstance(answer, dict) or set(answer) != {"question_id", "answer"} or answer["question_id"] != q["id"]:
            raise ValueError("Answer must address the next question")
        value = _text(answer["answer"], 1000)
        if _undecided(value):
            return finish("blocked", reason="判断が保留されています。根拠を確認してください。")
        if q.get("free_text_required") and value in q["options"]:
            raise ValueError("Provide concrete details for this answer")
        decisions.append({"question_id": q["id"], "answer": value, "context": q["context"],
                          "tradeoff": q["tradeoff"], "change_cost": q["change_cost"], "source": "user"})
        cursor += 1
    if cursor != len(answers):
        raise ValueError("Unexpected answers")
    return finish("ready")


def _plan(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
        raise ValueError("Plan must have one to sixteen changes")
    by_id = {}
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"covers"} != {
            "id", "title", "goal", "acceptance", "checks", "out_of_scope", "depends_on"
        }:
            raise ValueError("Invalid change plan fields")
        covers = item.get("covers", [])
        if (not isinstance(covers, list) or any(not isinstance(c, str) for c in covers)
                or len(set(covers)) != len(covers)):
            raise ValueError("Invalid requirement coverage")
        ident = item["id"]
        if not isinstance(ident, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", ident) or ident in by_id:
            raise ValueError("Invalid or duplicate change ID")
        for field in ("title", "goal"):
            _text(item[field], 100 if field == "title" else 4000)
        for field in ("acceptance", "checks", "out_of_scope"):
            if not isinstance(item[field], list) or len(item[field]) > 16 or (field != "out_of_scope" and not item[field]):
                raise ValueError("Plan requires acceptance and verification")
            for v in item[field]:
                _text(v, 1000)
        if not isinstance(item["depends_on"], list) or any(not isinstance(d, str) for d in item["depends_on"]):
            raise ValueError("Invalid plan dependencies")
        by_id[ident] = item
    ordered, pending = [], dict(by_id)
    while pending:
        ready = [i for i, t in pending.items() if set(t["depends_on"]) <= {x["id"] for x in ordered}]
        if not ready:
            raise ValueError("Unknown or cyclic plan dependency")
        for i in ready:
            ordered.append(pending.pop(i))
    return ordered


def _repository_evidence(repo, request):
    """Find bounded pinned source excerpts for explicit identifiers in the request."""
    text = request["title"] + "\n" + request["body"]
    terms = list(dict.fromkeys(re.findall(r"`([A-Za-z_][A-Za-z0-9_./-]{2,80})`", text)))[:5]
    if not terms:
        return []
    analysis = sources.analyze(repo, repo.revision)
    found, seen = [], set()
    for item in analysis["files"]:
        path = item["path"]
        content = item.get("content", item.get("excerpt", ""))
        if not isinstance(content, str) or not any(t in path or t in content for t in terms):
            continue
        if path in seen:
            continue
        try:
            blob = sources.read_pinned_blob(repo, repo.revision, path)
            lines = blob["content"].splitlines()
            for i, line in enumerate(lines, 1):
                if any(t in line for t in terms):
                    found.append({"path": path, "line": i, "revision": repo.revision,
                                  "excerpt": _text(line[:500], 500)})
                    seen.add(path)
                    break
        except ValueError:
            continue
        if len(found) >= 12:
            break
    return found


def _clauses(request):
    return _scan(request)[:4]


# Headings that only name a section. Any other heading may name a change.
_SECTION_NAMES = frozenset((
    "目的", "背景", "背景と目的", "目的と背景", "背景・目的", "目的・背景", "範囲", "対象", "対象範囲",
    "受け入れ条件", "受入条件", "受け入れ基準", "受入基準", "purpose", "background", "context", "scope", "in scope",
    "acceptance", "acceptance criteria", "作業", "作業内容", "変更", "変更内容", "変更点", "要望", "要件", "要求", "依頼", "依頼内容", "対応内容",
    "やること", "タスク", "概要", "詳細", "内容", "現状", "現状の動作", "参考", "参考資料", "参考リンク", "関連", "関連リンク",
    "補足", "備考", "task", "tasks", "change", "changes", "work", "request", "requirements", "summary", "overview",
    "description", "details", "current state", "current behavior", "reference", "references", "links", "notes"))
_CONTEXT_NAMES = ("現状", "参考", "関連", "補足", "備考", "current", "reference", "links", "notes")
_ONLY_EXCLUSIONS = re.compile(r"(?:今回の?)?(?:対象外|out of scope|(?:scope )?exclusions?)(?:の?(?:項目|範囲|事項|作業))?")
_ONLY_LINK = re.compile(r"(?:\[[^\]]*\]\()?https?://\S+")
_ACTION = re.compile(
    r"(?:する|します|できる|を追加|を変更|を修正|を表示|を取得|を保存|を検証|を削除)[。.!！]?$|"
    r"^(?:add|fix|remove|show|read|validate|support|implement|prevent|enable|disable|store|return|expose)\b", re.I)


_FENCE = re.compile(r"(`{3,})([^`]*)$|(~{3,})(.*)$")
_ITEM = re.compile(r"(?:[-*+]|([0-9]{1,9})[.)])(?: +|$)")
_RULE = re.compile(r"([-*_])(?: *\1){2,} *$")
_HEADING = re.compile(r"#{1,6}(?: |$)")
_LINK_DEFINITION = re.compile(
    r"""\[(?:[^][\\]|\\.)+\]: *\S+(?: +(?:"[^"]*"|'[^']*'|\([^()]*\)))? *$""")
# How an HTML block starts, and the text that ends it. None is a blank line.
_HTML = tuple((re.compile(start, re.I), end and re.compile(end, re.I)) for start, end in (
    (r"<(?:script|pre|style|textarea)(?:[ >]|$)", r"</(?:script|pre|style|textarea)>"),
    (r"<!--", r"-->"), (r"<\?", r"\?>"), (r"<!\[CDATA\[", r"\]\]>"), (r"<![a-z]", r">"),
    (r"</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|dir|"
     r"div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|"
     r"link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|"
     r"th|thead|title|tr|track|ul)(?: |/?>|$)", None)))
_HTML_TAG = re.compile(  # any other tag, alone on its line
    r"""<(?:[a-z][a-z0-9-]*(?: +[a-z_:][a-z0-9_.:-]*(?: *= *(?:[^ "'=<>`]+|'[^']*'|"[^"]*"))?)* */?|/[a-z][a-z0-9-]* *)> *$""",
    re.I)


def _split_code(body):
    """Return the text without its code blocks, and the lines of each block.

    This follows the block structure of Markdown. When in doubt a line stays in
    the text, because a requested change must not be taken for code. A fence
    that is never closed is therefore not a block.
    """
    kept, blocks = [], []
    items = []           # columns where the text of the open list items starts
    paragraph = False    # the next line could continue a paragraph
    quoted = False       # that paragraph is in a block quote
    defines = False      # that paragraph has only link definitions so far
    empty_item = False   # the last line opened a list item without text
    code = fence = html = None  # the open indented block, fence and HTML block
    for line in body.split("\n"):
        text = line.expandtabs(4)
        indent = len(text) - len(text.lstrip(" "))
        blank = indent == len(text)
        if fence:
            base = items[-1] if items else 0
            if blank or indent >= base:
                fence["raw"].append(line)
                if indent < base + 4 and re.fullmatch(fence["close"], text[indent:]):
                    blocks.append(fence["lines"] or fence["tag"])
                    fence = None
                elif not blank:
                    fence["lines"].append(line.strip())
                continue
            kept += fence["raw"]  # its list item ended first
            fence = None
        if html:
            if blank or indent >= (items[-1] if items else 0):
                kept.append(line)
                if html[1].search(text) if html[1] else blank:
                    html = None
                continue
            html = None
        if blank:
            if empty_item:
                items = items[:-1]
            paragraph = empty_item = False
            kept.append(line)
            continue
        empty_item = False
        level = [x for x in items if x <= indent]
        column = level[-1] if level else 0
        if indent >= column + 4:
            if paragraph:
                kept.append(line)
                continue
            items = level
            if code is None:
                code = []
                blocks.append(code)
            code.append(line.strip())
            continue
        code = None
        column, rest = indent, text[indent:]
        continues = paragraph and not quoted and level == items
        if continues and not defines and re.fullmatch(r"(?:=+|-+) *", rest):  # an underlined heading
            paragraph = False
            kept.append(line)
            continue
        opened = False
        while not _RULE.match(rest):
            item = _ITEM.match(rest)
            if not item or continues and (item.end() == len(rest) or int(item.group(1) or 1) != 1):
                break
            width = item.end()
            marker = len(item.group().rstrip(" "))
            if width == len(rest) or width > marker + 4:
                width = marker + 1
            column, rest = column + width, rest[width:]
            level = [*level, column]
            opened, continues = True, False
            if not rest or rest.startswith(" "):
                break
        found = _FENCE.match(rest)
        quote = rest.startswith(">")
        html = next((x for x in _HTML if x[0].match(rest)), None)
        if html is None and (opened or not paragraph) and _HTML_TAG.match(rest):
            html = (_HTML_TAG, None)
        ends = _RULE.match(rest) or _HEADING.match(rest) or html  # these leave no open paragraph
        fresh = opened or quote or found or ends or not paragraph
        if fresh:
            items = level
        if found:
            mark, note = (found.group(1), found.group(2)) if found.group(1) else (found.group(3), found.group(4))
            note = note.strip()  # text on the fence line counts, a language tag does not
            fence = {"close": re.escape(mark[0]) + "{%d,} *" % len(mark), "raw": [line],
                     "lines": [], "tag": [note] if note else []}
            if not re.fullmatch(r"[A-Za-z0-9_+.#-]*", note):
                fence["lines"].append(note)
            paragraph = False
            continue
        if html and html[1] and html[1].search(rest):
            html = None  # it ends on the same line
        empty_item = opened and not rest
        paragraph = bool(rest) and not rest.startswith(" ") and not ends
        quoted = quote or quoted and not fresh
        defines = bool(_LINK_DEFINITION.match(rest)) and (fresh or defines)
        kept.append(line)
    if fence:
        kept += fence["raw"]
    return "\n".join(kept), [block for block in blocks if block]


def _scan(request):
    """Return clauses, exclusions, acceptance, background, listed work, open text and stand-in parts.

    Every line of the request ends in one of these results, except questions
    (asked separately) and bare section names. ``open`` text may be context or
    a change the recognizer missed. The last result is None when an action was
    found. Otherwise the only clause is the title (an empty list) or the joined
    text (its parts).
    """
    lines, exclusions, acceptance, background, listed, unclear = [], [], [], [], [], []
    body, blocks = _split_code(request["body"])
    for number, content in enumerate(blocks, 1):
        # Code is excluded from task inference and never executed, but a reader
        # must know that its content was not compared.
        shown = next((x for x in content if re.search(r"\w", x)), content[0])
        unclear.append(f"コードブロック{number}（{len(content)}行、未照合）: {shown[:200]}")
    section, context_only, mixed_exclusion = "work", False, False
    for line in body.splitlines():
        heading = re.match(r"^\s*#{1,6}\s*(.+)", line)
        if heading:
            title = heading.group(1).strip()
            name = title.casefold().rstrip(":：")
            context_only = mixed_exclusion = False
            if name not in _SECTION_NAMES and not _ONLY_EXCLUSIONS.fullmatch(name):
                unclear.append(title)
            if any(x in name for x in ("対象外", "out of scope", "exclusion")):
                section = "exclude"
                mixed_exclusion = not _ONLY_EXCLUSIONS.fullmatch(name)
            elif any(x in name for x in ("受け入れ", "受入", "acceptance")):
                section = "acceptance"
            elif any(x in name for x in ("背景", "context", "background", "目的", "purpose")):
                section = "background"
            else:
                section = "work"
                context_only = name in _SECTION_NAMES and any(x in name for x in _CONTEXT_NAMES)
            continue
        raw_line = line
        line = re.sub(r"^\s*(?:[-*+]\s+|[0-9]+[.)、]\s*)", "", line).strip()
        if not line:
            continue
        if section == "exclude":
            exclusions.append(line)
            if mixed_exclusion:
                unclear.append(line)
            continue
        if section == "acceptance":
            acceptance.append(line)
            continue
        if section == "background":
            background.append(line)
            unclear.append(line)
            continue
        # A sentence is a candidate change only when it describes an action.
        # Context and explanatory sentences stay with the change.
        sentences = [x.strip() for x in re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+(?=[A-Z])", line) if x.strip()]
        sentences = [x for x in sentences if not x.endswith(("?", "？", "ですか。"))]
        actions = [x for x in sentences if _ACTION.search(_DEPENDS_RE.sub("", x))]
        # A list item with no recognized action still names requested work,
        # unless its section or form says that it is context.
        names_work = (line != raw_line.strip() and not actions and not context_only
                      and not _ONLY_LINK.fullmatch(line))
        for sentence in sentences:
            if sentence in actions:
                lines.append(sentence)
            else:
                background.append(sentence)
                (listed if names_work else unclear).append(sentence)
    if len(lines) > 16:
        raise ValueError("Too many candidate tasks; narrow the request")
    title = request["title"]
    stand_in = None
    if not lines:
        if not listed and not title:
            # The joined text is itself the one requested change.
            unclear = [x for x in unclear if x not in background]
        # The title or joined text stands in for a missing action sentence.
        stand_in = [] if title else list(background)
        text = title or " ".join(background)
        lines = [text] if text else []
        background = []
    if title:
        unclear.append(title)
    return list(dict.fromkeys(lines)), exclusions, acceptance, background, listed, unclear, stand_in


def _requirements(request):
    """Identify what the request asks for so that a split can be compared to it.

    ``change`` items are recognized actions and list items of a work section.
    ``acceptance`` items are its stated conditions. ``unclassified`` text may be
    context or a change the recognizer missed, so it is reported rather than
    assumed to be either. IDs depend only on kind and text, so they survive
    reordering. One sentence naming several changes is one item.
    """
    clauses, _, acceptance, _, listed, unclear, stand_in = _scan(request)
    found = {}

    def add(kind, text):
        ident = "req-" + _digest([kind, text])[:12]
        found.setdefault(ident, {"id": ident, "kind": kind, "text": text})

    # List items replace a title or joined text that stood in for them.
    if stand_in is None or not listed:
        for clause in clauses:
            add("change", _DEPENDS_RE.sub("", clause).strip())
    for text in listed:
        add("change", text)
    for text in acceptance:
        add("acceptance", text)
    known = {r["text"] for r in found.values()}
    for text in unclear:
        if text not in known and re.search(r"\w", text):
            add("unclassified", text)
    return list(found.values())


def _coverage(requirements, mapping, exclusions, declared):
    """Compare the request items with the drafts; never infer a missing link."""
    known = {r["id"] for r in requirements}
    if not isinstance(exclusions, list) or len(exclusions) > len(requirements):
        raise ValueError("Invalid requirement exclusions")
    reasons = {}
    for item in exclusions:
        if (not isinstance(item, dict) or set(item) != {"requirement", "reason"}
                or not isinstance(item["requirement"], str) or item["requirement"] in reasons):
            raise ValueError("Invalid requirement exclusions")
        reasons[item["requirement"]] = _text(item["reason"], 1000)
    covered = {ident for covers in mapping.values() for ident in covers}
    if (covered | set(reasons)) - known:
        raise ValueError("Unknown requirement ID")
    if covered & set(reasons):
        raise ValueError("A requirement cannot be both covered and excluded")
    items = []
    for r in requirements:
        item = dict(r, covered_by=[i for i, covers in mapping.items() if r["id"] in covers])
        if r["id"] in reasons:
            item["excluded_reason"] = reasons[r["id"]]
        items.append(item)
    open_items = [i for i in items if not i["covered_by"] and "excluded_reason" not in i]
    open_changes = [i for i in open_items if i["kind"] == "change"]
    # A plan without any declared link cannot omit part of a one-change request,
    # but nothing confirms the link either.
    single = not declared and sum(i["kind"] == "change" for i in items) == 1
    # "mapped" reports declared links only. It does not prove that a draft
    # implements the item, which stays a human review decision.
    status = ("mapped" if not open_items else
              "incomplete" if open_changes and not single else "unconfirmed")
    return {"status": status, "requirements": items,
            "unmapped": [i["id"] for i in open_items]}


def _split(request, decisions, evidence, graph, plan=None, questions_for_split=(), requirements=()):
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    knowledge = []
    for ident in evidence:
        node = nodes[ident]
        # Stored knowledge allows 4000 UTF-8 bytes for each of these fields.
        label = _text(node.get("label", ident), 4000)
        text = _text(node.get("text", ""), 4000)
        context = _text(node.get("context", ""), 4000)
        locations = []
        for source in node.get("sources", {}).values():
            if "path" in source:
                locations.append(f"{source['path']}:{source['start']}-{source['end']}@{source['revision']}")
            elif "user_quote" in source:
                locations.append("ユーザー確認記録")
        variants = ", ".join(node.get("prohibited", []))
        knowledge.append(f"{ident} ({node.get('kind', '')}, {context}) {label} — {text}"
                         + (f" / 避ける表記: {variants}" if variants else "")
                         + (f" / 根拠: {', '.join(locations)}" if locations else ""))
    for edge in graph.get("edges", []):
        if edge.get("status") == "active" and edge.get("from") in evidence and edge.get("to") in evidence:
            knowledge.append(f"関係 {edge['from']} → {edge['to']} ({edge['kind']})")
    if plan is not None:
        changes = _plan(plan)
    else:
        clauses, exclusions, acceptance, background = _clauses(request)
        if not clauses:
            raise ValueError("No actionable change in request")
        # List items joined into the only draft are part of that draft.
        joined = _scan(request)[-1] or []
        changes = []
        for i, clause in enumerate(clauses, 1):
            match = re.search(r"\s*\[depends:\s*([0-9, ]+)\][。.!！]?\s*$", clause, re.I)
            deps = []
            if match:
                numbers = [int(x.strip()) for x in match.group(1).split(",") if x.strip()]
                if not numbers or any(n < 1 or n >= i for n in numbers):
                    raise ValueError("Unknown, forward or cyclic task dependency")
                deps = [f"issue-{n}" for n in sorted(set(numbers))]
                clause = clause[:match.start()].strip()
            if not clause or clause.endswith(("?", "？")):
                raise ValueError("Unresolved question in request; clarify before splitting")
            applicable = [a for a in acceptance if a.casefold() in clause.casefold()
                          or clause.casefold() in a.casefold()]
            if len(clauses) == 1:
                applicable = acceptance
            task_key = "acceptance-" + _digest(clause)[:12]
            question_map = {q["id"]: q for q in questions_for_split}
            user_checks = [d["answer"] for d in decisions
                           if d["question_id"] == task_key or
                           (d["question_id"] in question_map
                            and _acceptance_question(question_map[d["question_id"]])
                            and not question_map[d["question_id"]].get("free_text_required")) or
                           (len(clauses) == 1 and d["question_id"].startswith("acceptance-"))]
            checks = applicable or user_checks
            if not checks:
                raise ValueError("Each change needs acceptance criteria; supply a plan or clarify")
            context = [d["answer"] for d in decisions if d["question_id"].startswith(("purpose-", "scope-"))]
            changes.append({"id": f"issue-{i}", "title": clause[:100],
                            "goal": clause + ("\n背景 " + " ".join(background) if background else "")
                            + ("\n目的・範囲 " + " / ".join(context) if context else ""),
                            "acceptance": checks, "checks": [],
                            "out_of_scope": exclusions, "depends_on": deps,
                            # Background text is copied into every draft, so
                            # it does not count as covering a requested item.
                            "covers": [r["id"] for r in requirements
                                       if (r["text"] in checks if r["kind"] == "acceptance"
                                           else r["text"] == clause
                                           or (r["kind"] == "change" and r["text"] in joined))]})
    refs = ([request["url"]] if request["url"] else []) + evidence
    texts = {r["id"]: r["text"] for r in requirements}
    tasks = []
    for change in changes:
        def bullets(values, fallback):
            return "\n".join(f"- {v}" for v in values) if values else "- " + fallback
        scope = change["out_of_scope"]
        sections = [
            ("目的", change["goal"]),
            ("受け入れ条件", bullets(change["acceptance"], "具体的な期待結果の確認が必要。")),
            ("検証", bullets(change["checks"], "受け入れ条件の入力と期待結果をテストに落とす。")),
            ("対象外", bullets(scope, "未指定。範囲の確認が必要。")),
            ("出典", bullets(refs, "入力された依頼文")),
            ("既存知識", bullets(knowledge, "一致する記録なし")),
            ("合意", bullets([f"{d['question_id']}: {d['answer']}" for d in decisions], "追加の合意記録なし")),
            ("未決事項", "- 提案の範囲と根拠の適用をレビューする。具体的な検証入力が未確定なら実装前に確認する。"),
            ("依存", ", ".join(change["depends_on"]) or "なし"),
        ]
        covers = change.get("covers", [])
        if any(c not in texts for c in covers):
            raise ValueError("Unknown requirement ID")
        sections.insert(1, ("元要求との対応", bullets([f"{c}: {texts[c]}" for c in covers],
                                                "対応する元要求が未指定。確認が必要。")))
        body = "\n\n".join(f"## {heading}\n{text}" for heading, text in sections)
        tasks.append({"id": change["id"], "title": change["title"], "body": body,
                      "depends_on": change["depends_on"], "source_refs": list(refs), "covers": covers})
    return tasks


def run(repo, action, payload, approval=None):
    if approval is not None or action not in {"grill", "split"}:
        raise ValueError("Unsupported refinement action or approval")
    if not isinstance(payload, dict) or set(payload) - {"request", "questions", "answers", "plan", "exclusions"}:
        raise ValueError("Invalid refinement payload")
    payload = _unix_newlines(payload)
    request = _request(payload.get("request"))
    graph = domain_knowledge.current(repo)
    if "plan" in payload:
        _plan(payload["plan"])
    stale = domain_knowledge.stale_items(repo, graph)
    questions_for_split, _, reused = _questions(payload, graph, request)
    relevant = _related(graph, request["title"] + "\n" + request["body"])
    # A scoped prior answer can be relevant even when its label is not in the request.
    relevant.update(n["id"] for n in reused.values())
    stale_edges = [e for e in stale["edges"] if {e["from"], e["to"]} & relevant]
    if relevant.intersection(stale["nodes"]) or stale_edges:
        return {"status": "blocked", "reason": "関連する知識の根拠が古いため再確認が必要です。",
                "stale": stale}
    result = _decisions(repo, payload, graph, request)
    result["repository_evidence"] = _repository_evidence(repo, request)
    requirements = _requirements(request)
    result["requirements"] = requirements
    if action == "split" and result["status"] == "ready":
        plan = payload.get("plan")
        issues = _split(request, result["decisions"], result["evidence"], graph,
                        plan, questions_for_split, requirements)
        exclusions = payload.get("exclusions", [])
        declared = plan is None or bool(exclusions) or any("covers" in item for item in plan)
        coverage = _coverage(requirements, {i["id"]: i["covers"] for i in issues},
                             exclusions, declared)
        result["coverage"] = coverage
        if coverage["status"] == "incomplete":
            result["status"] = "blocked"
            result["reason"] = ("子Issueとの対応を確認できない元要求があります。plan の covers で対応を示すか、"
                                "exclusions に対象外とする理由を記録してください。")
            return result
        result["issues"] = issues
        for issue in result["issues"]:
            locations = [f"{s['path']}:{s['line']}@{s['revision']}" for s in result["repository_evidence"]]
            issue["source_refs"].extend(locations)
            if locations:
                issue["body"] += "\n\n## リポジトリの照合候補\n" + "\n".join(f"- {s}" for s in locations)
        result["status"] = "proposed"
        if coverage["status"] != "mapped":
            result["coverage_notice"] = "対応が未確認の元要求があります。coverage.unmapped を確認してください。"
        result["handoff"] = "Review each draft and its dependencies before creating GitHub issues or binding an exact issue to Factory."
    return result
