import re

import store
from holophyte.board.projection import ledger
from holophyte.loop.gates import sh
from holophyte.review.briefs import REFUTED_CLOSE, REFUTED_OPEN, main_merge_base
from holophyte.review.json_reply import TARGET_FIELD, finding_line
from holophyte.review.reply_parsing import (
    CRITERION_LINE_RE,
    FINDING_CATEGORIES,
    FINDING_PATH_RE,
    MD_LINK_TARGET_RE,
    SCOPE_LINE_RE,
    without_criteria,
    without_refuted,
)
from holophyte.review.round_account import recorded_account

LEAD = (r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*)?(?:[\[(]?\s*"
        r"(?:p[0-3]|nit|blocker|major|minor)\s*[\])]?\s*"
        r"[:\u2014-]?\s*)?(?:\*\*)?\s*")

DESCRIPTION_SUBJECT_RE = re.compile(
    r"(?!\s*>)" + LEAD
    + rf"(?:\[\s*(?:{'|'.join(FINDING_CATEGORIES)})\s*\]\s*(?:\*\*)?\s*)?"
    r'(?:(?:p[0-3]|nit|blocker|major|minor)\b)?[^\w(>\n]*[(\[]?[`*\s]*'
    r'path:\s*"PR description"', re.I)

PR_TEXT_REVIEW_KIND = "pr_text_review"

VERDICT_LINE_RE = re.compile(r"^\s*(?:[`*_]+\s*)?VERDICT:.*$", re.M)
REFUTED_OPEN_RE = re.compile(rf"^[ \t]*{re.escape(REFUTED_OPEN)}[ \t\r]*$")
REFUTED_CLOSE_RE = re.compile(rf"^[ \t]*{re.escape(REFUTED_CLOSE)}[ \t\r]*$")

FENCE_OPEN_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
FENCE_CLOSE_RE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*$")

ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(?P<title>.*?))?[ \t]*$")
ATX_CLOSE_RE = re.compile(r"(?:^|[ \t]+)#+$")
SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
THEMATIC_BREAK_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
LIST_MARKER_RE = re.compile(r"(?P<marker>[-*+]|\d{1,9}[.)])(?P<spaces> +|$)")
BLOCKER_START_RE = re.compile(
    r"(?:"
    r"[*_`]*[\[(]\s*[*_`]*\s*(?:p[0-3]|nit|blocker|major|minor)\s*[*_`]*\s*[\])]"
    r"|[*`]*p[0-3]\b"
    r"|[*_`]*_+[*`]*p[0-3][*_`]*(?!\w)"
    r"|[*_`]*(?:nit|blocker|major|minor)[*_`]*"
    r"\s*(?:[:\u2013\u2014(\[]|-(?!\w))"
    r"|(?:\*{2,}|_{2,}|[*_]{3,}|`+)(?:nit|blocker|major|minor)[*_`]+(?=\s|$)"
    rf"|[*_`]*\[\s*[*_`]*\s*(?:{'|'.join(FINDING_CATEGORIES)})\s*[*_`]*\s*\](?!\()"
    r"|[(\[*_`]*path:\s*"
    r")", re.I)

EMPHASIZED_SEVERITY_PREFIX_RE = re.compile(
    r"^(?P<mark>[*_])(?:nit|blocker|major|minor)(?P=mark)\s+", re.I)

BARE_FILE_EXTENSIONS = frozenset({
    ".py", ".pyi", ".pyx", ".pxd",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".vue", ".svelte", ".astro",
    ".json", ".jsonc", ".json5", ".jsonl",
    ".toml", ".yaml", ".yml", ".xml", ".ini", ".cfg", ".conf", ".properties",
    ".hcl", ".tf", ".tfvars", ".nix", ".cue", ".kdl",
    ".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc", ".tex", ".csv", ".tsv",
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".svg",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat",
    ".sql", ".graphql", ".gql", ".proto", ".prisma",
    ".rs", ".go", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".java", ".kt", ".kts", ".scala", ".groovy", ".gradle",
    ".rb", ".php", ".pl", ".pm", ".lua", ".ex", ".exs", ".erl", ".hrl",
    ".hs", ".ml", ".mli", ".cs", ".fs", ".fsx", ".swift", ".dart", ".zig",
    ".nim", ".jl", ".clj", ".cljs", ".cljc", ".edn", ".el", ".scm", ".rkt",
    ".lock", ".mod", ".sum", ".cmake", ".mk", ".bazel", ".bzl",
    ".gemspec", ".podspec", ".csproj", ".fsproj", ".sln", ".cabal", ".sbt",
    ".in", ".am", ".ac", ".m4", ".dockerfile",
    ".ipynb", ".rmd", ".jinja", ".jinja2", ".j2", ".tmpl",
    ".hbs", ".ejs", ".erb", ".pug", ".twig", ".njk",
})

BARE_FILE_TAIL_RE = re.compile(
    r"^(?:$|[\s`*\"')\]:;,\u2013\u2014!?#]|_+(?!\w)|-(?!\w)|\.(?!\w))")

SPECIAL_REPO_FILE_RE = re.compile(
    r"(?:[\w.-]+/)*(?:"
    r"(?:(?:GNU)?[Mm]akefile|Dockerfile|Containerfile)(?:\.[A-Za-z0-9._-]+)?"
    r"|[Jj]ustfile|Gemfile|Rakefile|Procfile|Brewfile|Vagrantfile|Jenkinsfile"
    r"|Caddyfile|Taskfile|Earthfile|Tiltfile|Snakefile|Podfile|Fastfile"
    r"|Dangerfile|Guardfile|CMakeLists"
    r"|CODEOWNERS|LICEN[CS]E|NOTICE|COPYING|AUTHORS|README|CHANGELOG"
    r"|BUILD|WORKSPACE"
    r"|\.(?:env(?:\.[A-Za-z0-9._-]+)?|editorconfig|flake8|gitattributes"
    r"|gitmodules|gitkeep|git-blame-ignore-revs|mailmap|htaccess|htpasswd"
    r"|nojekyll|clang-format|clang-tidy|tool-versions|profile|rspec"
    r"|[a-z][a-z0-9_-]*ignore|[a-z][a-z0-9_-]{2,}rc|[a-z][a-z0-9_-]+-versions?)"
    r"|[A-Za-z0-9_][A-Za-z0-9._-]+\.(?:c|h)"
    r")(?::\d+|#L\d+)?")

BLOCKER_TITLE_RE = re.compile(
    r"(?:(?:(?:review|open|remaining|description|code|blocking|other|additional)\s+)?"
    r"(?:findings?|blockers?|issues?|comments?|problems?)"
    r"|required\s+changes?|changes?\s+requested)"
    r"(?:\s*\(\d+\))?[ \t]*:?", re.I)

SECTION_END_TITLE_RE = re.compile(
    r"(?:(?:(?:review|open|remaining|description|code|other|additional|non-blocking)\s+)?"
    r"(?:comments?\s*\([^)\n]*\)|notes?(?:\s*\([^)\n]*\))?)"
    r"|non-blocking\s+comments?"
    r"|summary|what\s+i\s+checked|(?:acceptance\s+)?criteria|non-blockers?)"
    r"[ \t]*:?", re.I)

HEADING_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?"
    r"(?:(?:(?:review|open|remaining|description)\s+)?"
    r"(?:findings|blockers|issues|comments|notes|problems)"
    r"|summary|required\s+changes|changes\s+requested)"
    r"[ \t]*:?(?:\*\*)?:?[ \t]*$", re.M | re.I)

TAG_BRIEF = ("List each blocker as its own item, and tag one about the pull"
             " request description rather than the code with"
             ' `path: "PR description"`.\n')


def description_findings(verdict, decision, unwitnessed, account=None):
    """The blockers, when every one of them is about the PR description."""
    replied = account is not None and account.verdict is not None
    if (account.verdict if replied else decision) != "REQUEST_CHANGES" or unwitnessed:
        return []
    if replied:
        findings = account.findings
        if findings and all(f[TARGET_FIELD] == "description" for f in findings):
            return [finding_line(finding) for finding in findings]
        return []
    findings = _blocker_items(verdict)
    if findings and all(DESCRIPTION_SUBJECT_RE.match(item) for item in findings):
        return findings
    return []


def round_description_findings(conn, run_id, outcome):
    verdict, decision, unwitnessed, rnd = outcome
    return description_findings(verdict, decision, unwitnessed,
                                recorded_account(conn, run_id, rnd))


def without_description(verdict):
    raw_lines = verdict.splitlines()
    lines, flags = _masked_headed_lines(raw_lines)
    entries = _headed_blocker_entries(lines, flags)
    if entries is None:
        described = [line for line in _legacy_blocker_items(verdict)
                     if DESCRIPTION_SUBJECT_RE.match(line)]
        kept = [line for line in raw_lines if line.strip() not in described]
        return "\n".join(kept), described
    described, dropped = [], set()
    for text, indices in entries:
        if DESCRIPTION_SUBJECT_RE.match(text):
            described.append(text)
            dropped.update(i for i in indices
                           if lines[i] or not raw_lines[i].strip())
    kept = [line for index, line in enumerate(raw_lines) if index not in dropped]
    return "\n".join(kept), described


def without_description_items(message):
    kept, described = without_description(message)
    if not described:
        return message
    return kept if _blocker_items(kept) else ""


def hold_for_pr_text(conn, run_id, described):
    if described and conn is not None:
        store.record_event(conn, run_id, PR_TEXT_REVIEW_KIND,
                           "\n".join(described), level="detail")


def pending_text_review(conn, run_id):
    if conn is None:
        return ""
    pending = []
    for kind, summary in conn.execute(
            "SELECT kind, summary FROM runEvents WHERE runId = ?"
            " AND kind IN (?, 'pr_text_sha') ORDER BY id",
            (run_id, PR_TEXT_REVIEW_KIND)):
        pending = [*pending, summary] if kind == PR_TEXT_REVIEW_KIND else []
    return "\n".join(pending)


def text_review(conn, run_id, findings):
    return "\n".join(filter(None, (pending_text_review(conn, run_id), *findings)))


def _list_content_indent(expanded, depth):
    if THEMATIC_BREAK_RE.match(expanded):
        return None
    match = LIST_MARKER_RE.match(expanded, depth)
    if not match:
        return None
    spaces = match["spaces"]
    pad = len(spaces) if 1 <= len(spaces) <= 4 and match.end() < len(expanded) else 1
    return depth + len(match["marker"]) + pad


def _unwrap_title(title):
    text = title.strip()
    if text.endswith(":"):
        text = text[:-1].rstrip(" \t")
    for _ in range(3):
        for mark in ("**", "__", "*", "_"):
            if (len(text) > 2 * len(mark)
                    and text.startswith(mark) and text.endswith(mark)):
                text = text[len(mark):-len(mark)].strip()
                break
        else:
            break
    return text


def _setext_heading(lines, flags, index, expanded, depth):
    if index + 1 >= len(lines) or flags[index + 1]:
        return None
    if (expanded[depth:].startswith(">")
            or _list_content_indent(expanded, depth) is not None
            or THEMATIC_BREAK_RE.match(expanded)
            or SETEXT_UNDERLINE_RE.match(expanded)):
        return None
    if not SETEXT_UNDERLINE_RE.match(lines[index + 1].expandtabs(4)):
        return None
    return bool(BLOCKER_TITLE_RE.fullmatch(_unwrap_title(expanded))), 2


def _heading(lines, flags, index, expanded, depth):
    if depth > 3 or not expanded.strip():
        return None
    if match := ATX_HEADING_RE.match(expanded):
        title = _unwrap_title(
            ATX_CLOSE_RE.sub("", (match["title"] or "").rstrip(" \t")))
        return bool(BLOCKER_TITLE_RE.fullmatch(title)), 1
    if setext := _setext_heading(lines, flags, index, expanded, depth):
        return setext
    title = _unwrap_title(expanded)
    if BLOCKER_TITLE_RE.fullmatch(title):
        return True, 1
    if SECTION_END_TITLE_RE.fullmatch(title):
        return False, 1
    return None


def _is_bare_repo_file(name, tail, prefix=""):
    if not BARE_FILE_TAIL_RE.match(tail):
        return False
    if "`" not in prefix and (opening := prefix.count("_")):
        stripped = name.rstrip("_")
        if 0 < len(name) - len(stripped) <= opening:
            name = stripped
    dot = name.rfind(".")
    return dot > 0 and name[dot:].lower() in BARE_FILE_EXTENSIONS


def _matches_special_repo_file(text):
    match = SPECIAL_REPO_FILE_RE.match(text)
    return bool(match and BARE_FILE_TAIL_RE.match(text[match.end():]))


def _starts_blocker_text(text):
    if BLOCKER_START_RE.match(text):
        return True
    if prefix := EMPHASIZED_SEVERITY_PREFIX_RE.match(text):
        return _starts_blocker_text(text[prefix.end():].lstrip())
    if link := MD_LINK_TARGET_RE.match(text.lstrip("*_(")):
        target = link.group(1)
        return (FINDING_PATH_RE.search(target) is not None
                or _matches_special_repo_file(target))
    unwrapped = text.lstrip("`*_\"'([")
    prefix = text[:len(text) - len(unwrapped)]
    if path := FINDING_PATH_RE.match(unwrapped):
        tail = unwrapped[path.end():]
        if tail.startswith("("):
            return False
        if ("/" in path.group(1) or path.group(2) is not None
                or tail.startswith("#L")
                or _is_bare_repo_file(path.group(1), tail, prefix)):
            return True
    return _matches_special_repo_file(unwrapped)


def _starts_blocker(expanded, depth):
    match = (None if THEMATIC_BREAK_RE.match(expanded)
             else LIST_MARKER_RE.match(expanded, depth))
    text = (expanded[match.end():] if match else expanded[depth:]).lstrip()
    return _starts_blocker_text(text)


def _advance_list_indents(list_indents, expanded, depth):
    while list_indents and depth < list_indents[-1]:
        list_indents.pop()
    col = list_indents[-1] if list_indents else 0
    pos = depth
    while pos - col <= 3:
        next_indent = _list_content_indent(expanded, pos)
        if next_indent is None:
            break
        list_indents.append(next_indent)
        col = next_indent
        pos = len(expanded) - len(expanded[col:].lstrip(" "))
    return col


def _opening_fence(expanded, col):
    match = FENCE_OPEN_RE.match(expanded, col)
    if not match:
        return ""
    run, rest = match.group(1, 2)
    return "" if run[0] == "`" and "`" in rest else run


def _fence_states(lines):
    states, list_indents, fence, fence_indent, open_index = [], [], "", 0, None
    for index, line in enumerate(lines):
        expanded = line.expandtabs(4)
        stripped = expanded.strip()
        depth = len(expanded) - len(expanded.lstrip(" "))
        if fence:
            if not stripped:
                states.append(2)
                continue
            if depth >= fence_indent:
                close = FENCE_CLOSE_RE.match(expanded, fence_indent)
                if close and close.group(1).startswith(fence):
                    fence, open_index = "", None
                states.append(2)
                continue
            fence, open_index = "", None
        if not stripped:
            states.append(0)
            continue
        col = _advance_list_indents(list_indents, expanded, depth)
        if run := _opening_fence(expanded, col):
            fence, fence_indent, open_index = run, col, index
            states.append(1)
            continue
        states.append(0)
    if fence:
        states[open_index:] = [0] * (len(states) - open_index)
    return states


def _opens_paragraph(expanded, depth, fenced, indent):
    if fenced:
        return False
    if indent is None:
        return True
    if depth < indent and _list_content_indent(expanded, depth) is None:
        return True
    inner = expanded[indent:]
    while True:
        lead = len(inner) - len(inner.lstrip(" "))
        if lead >= 4:
            return False
        if (nested := _list_content_indent(inner, lead)) is None:
            break
        inner = inner[nested:]
    stripped = inner.strip()
    if not stripped or inner.lstrip(" ").startswith(">"):
        return False
    return not (ATX_HEADING_RE.match(inner)
                or THEMATIC_BREAK_RE.match(inner)
                or SETEXT_UNDERLINE_RE.match(inner))


def _continues_item(lines, flags, index, expanded, depth, current, base, indent,
                    blanks, in_paragraph):
    if not current:
        return False
    fenced = flags[index]
    if fenced == 2:
        return True
    is_list = _list_content_indent(expanded, depth) is not None
    if fenced == 1 and not is_list:
        return True
    if indent is not None:
        if depth >= indent:
            return True
        return (not fenced and not blanks and in_paragraph and not is_list
                and not expanded[depth:].startswith(">")
                and not _heading(lines, flags, index, expanded, depth)
                and not THEMATIC_BREAK_RE.match(expanded)
                and not _starts_blocker(expanded, depth))
    return ((not blanks or not is_list) and depth > base
            and not _heading(lines, flags, index, expanded, depth)
            and not THEMATIC_BREAK_RE.match(expanded)
            and not _starts_blocker(expanded, depth))


def _item_entry(current):
    return ("\n".join(text for _, text in current),
            tuple(index for index, _ in current))


def _collect_section(lines, flags, index):
    items, current, blanks, base, indent, in_paragraph = [], [], [], 0, None, False
    while index < len(lines):
        line, fenced = lines[index], flags[index]
        expanded = line.expandtabs(4)
        depth = len(expanded) - len(expanded.lstrip(" "))
        if not line.strip():
            if current:
                blanks.append((index, ""))
            index += 1
            continue
        if _continues_item(lines, flags, index, expanded, depth, current, base,
                           indent, blanks, in_paragraph):
            current.extend(blanks)
            blanks.clear()
            current.append((index, expanded[min(base, depth):].rstrip()))
            in_paragraph = _opens_paragraph(expanded, depth, fenced, indent)
            index += 1
            continue
        if not fenced and _heading(lines, flags, index, expanded, depth):
            break
        if current:
            items.append(_item_entry(current))
            current, blanks, indent, in_paragraph = [], [], None, False
        if not fenced and THEMATIC_BREAK_RE.match(expanded):
            index += 1
            continue
        current, base = [(index, line.strip())], depth
        indent = None if fenced == 2 else _list_content_indent(expanded, depth)
        in_paragraph = _opens_paragraph(expanded, depth, fenced, indent)
        index += 1
    if current:
        items.append(_item_entry(current))
    return items, index


def _headed_blocker_entries(lines, flags):
    items, found, index = [], False, 0
    while index < len(lines):
        expanded = lines[index].expandtabs(4)
        depth = len(expanded) - len(expanded.lstrip(" "))
        heading = (None if flags[index]
                   else _heading(lines, flags, index, expanded, depth))
        if not heading:
            _, index = _collect_section(lines, flags, index)
            continue
        is_blocker, step = heading
        section_items, index = _collect_section(lines, flags, index + step)
        if is_blocker:
            found = True
            items.extend(section_items)
    return items if found else None


def _mask_refuted_lines(lines, flags):
    refuted_start = None
    for index, line in enumerate(lines):
        if flags[index]:
            continue
        if refuted_start is None:
            if REFUTED_OPEN_RE.match(line):
                refuted_start = index
        elif REFUTED_CLOSE_RE.match(line):
            count = index + 1 - refuted_start
            lines[refuted_start:index + 1] = [""] * count
            flags[refuted_start:index + 1] = [0] * count
            refuted_start = None


def _blank_match(match):
    return "\n" * match.group(0).count("\n")


def _mask_unfenced_criteria(lines, flags):
    index = 0
    while index < len(lines):
        if flags[index]:
            index += 1
            continue
        end = index
        while end < len(lines) and not flags[end]:
            end += 1
        segment = "\n".join(lines[index:end])
        lines[index:end] = CRITERION_LINE_RE.sub(_blank_match, segment).split("\n")
        index = end


def _masked_headed_lines(raw_lines):
    lines = list(raw_lines)
    flags = _fence_states(lines)
    _mask_refuted_lines(lines, flags)
    _mask_unfenced_criteria(lines, flags)
    for index, line in enumerate(lines):
        if flags[index]:
            continue
        if SCOPE_LINE_RE.fullmatch(line) or VERDICT_LINE_RE.fullmatch(line):
            lines[index] = ""
    return lines, flags


def _legacy_blocker_items(verdict):
    reply = without_criteria(without_refuted(verdict))
    for pattern in (SCOPE_LINE_RE, VERDICT_LINE_RE, HEADING_RE):
        reply = pattern.sub("", reply)
    return [line.strip() for line in reply.splitlines() if line.strip()]


def _blocker_items(verdict):
    lines, flags = _masked_headed_lines(verdict.splitlines())
    if (entries := _headed_blocker_entries(lines, flags)) is not None:
        return [text for text, _ in entries]
    return _legacy_blocker_items(verdict)


def rewrite_description(project, conn, run_id, provider, task_id, branch, wt,
                        sha, reviewed, beat_s, pull, ticket, budget_min, answered,
                        findings):
    from holophyte.pr.pullrequest import refresh_pr_text

    answered = fix_summary(answered, wt, reviewed, sha)
    print(f"[holo2] the review of the fix at {sha[:12]} faults only the pull"
          " request description; rewriting it")
    rewrote = refresh_pr_text(
        project, conn, run_id, task_id, ticket.splitlines()[0], branch, ticket,
        beat_s, wt, budget_min, pull, answered, sha=sha,
        review=text_review(conn, run_id, findings))
    if rewrote:
        ledger(conn, run_id, task_id, "round",
               f"Rewrote the description of {pull.url} for the review of the"
               f" fix at {sha}; reviewing the same commit once more", provider)
    return rewrote


def refreshed_or_held(project, conn, run_id, provider, task_id, branch, wt, sha,
                      beat_s, pull, ticket, budget_min, answered):
    from holophyte.pr.pullrequest import _park_on_pr, refresh_pr_text

    review = pending_text_review(conn, run_id)
    if refresh_pr_text(project, conn, run_id, task_id, ticket.splitlines()[0],
                       branch, ticket, beat_s, wt, budget_min, pull, answered,
                       sha=sha, review=review) or not review:
        return
    _park_on_pr(project, conn, run_id, provider, task_id, branch, sha, pull,
                "the fix is approved, but the PR-text writer refused to rewrite"
                " the description, so these review findings about it are"
                f" undelivered:\n{review}", ())


def fix_summary(answered, wt, reviewed, sha):
    answered = without_description(answered)[0].strip()
    if answered:
        return answered
    base = reviewed or main_merge_base(wt, sha)
    return sh(["git", "log", "--format=%s", f"{base}..{sha}"], cwd=wt)


def rereviewed(covering_review, review, outcome, fix_note, budget_min, answered):
    conn, run_id = review[1:3]
    described = round_description_findings(conn, run_id, outcome)
    if not described or not rewrite_description(
            *review[:12], budget_min, answered, described):
        return outcome, fix_note
    outcome = covering_review(*review)
    return outcome, (None if round_description_findings(conn, run_id, outcome)
                     else fix_note)
