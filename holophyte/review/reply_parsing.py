import ast
import hashlib
import json
import math
import re
import subprocess
from pathlib import Path

from holophyte.review import citations, review_runner
from holophyte.review.briefs import REFUTED_CLOSE, REFUTED_OPEN, _changed_files
from holophyte.review.criterion_ids import numbered, parse
from store import CRITERIA_PATH

# A CSI opens with ESC-[ or with the single C1 byte \x9b.
ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-9;?]*[ -/]*[@-~]")


CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


SETEXT_RE = re.compile(r"^ {0,3}(?![-*+>#\s])(.+?)[ \t]*\n {0,3}(?:=+|-+)[ \t]*$", re.M)


ATX_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t#]*$", re.M)


# Caps the kept verdict line, so it cannot carry an entry past its budget.
MAX_VERDICT_CHARS = 200


TRUNCATION_MARKER = "[… truncated]"


def _trailing_verdict(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith("VERDICT:"):
        return None
    verdict = lines[-1]
    if len(verdict) > MAX_VERDICT_CHARS:
        verdict = (verdict[:MAX_VERDICT_CHARS - len(TRUNCATION_MARKER)]
                   + TRUNCATION_MARKER)
    return verdict


def sanitize_findings(text, limit):
    text = ANSI_CSI_RE.sub("", text)
    text = CONTROL_RE.sub("", text)
    text = SETEXT_RE.sub(r"**\1**", text)
    text = ATX_RE.sub(r"**\2**", text)
    if len(text) > limit:
        verdict = _trailing_verdict(text)
        tail = f"\n\n{TRUNCATION_MARKER}" + (f"\n\n{verdict}" if verdict else "")
        # max(): a negative bound would slice from the end.
        head = text[:max(0, limit - len(tail))]
        if text[len(head)] != "\n" and "\n" in head:
            head = head[:head.rindex("\n")]
        text = head.rstrip() + tail
    return text


# Two or more extension letters keep `e.g.` out; the lookbehind, a URL's `//host`.
FINDING_PATH_RE = re.compile(
    r"(?<![\w:/.\-])"
    r"([\w.\-]*/[\w.\-/]*\.\w+|[\w.\-/]*[\w\-]\.[A-Za-z]\w+)(?::(\d+))?")


# The link target, not its text, carries a citation's `:line`.
MD_LINK_TARGET_RE = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)\)")


WORKSPACE_PREFIXES = ("/workspace/", "/home/reviewer/candidate/")


SEVERITY_RE = re.compile(
    r"[\[(]\s*(p0|p1|p2|nit|blocker)\s*[\])]"
    r"|^[\s\-*\d.)]*(p0|p1|p2|nit|blocker)\b\s*[:\-]", re.I | re.M)


DEFAULT_SEVERITY = "p2"


FINDING_CATEGORIES = ("correctness", "security", "tests", "performance",
                      "maintainability", "docs")


CATEGORY_TAG_RE = re.compile(
    r"^(?P<head>\s*(?:(?:[-*+]|\d+[.)])\s+)?"
    r"(?:\[[^\]\n]*\]\([^)\s]*\)|`[^`\s]+`|[^\s\[`]+)?[ \t]*)"
    r"(?:[\[(]\s*(?:p0|p1|p2|nit|blocker)\s*[\])][ \t]*)?"
    rf"\[\s*(?P<category>{'|'.join(FINDING_CATEGORIES)})\s*\](?!\()[ \t]*",
    re.I)


FINDING_FORMAT = (
    "`- PATH:LINE [p0|p1|p2] [CATEGORY] what goes wrong`, the severity first, "
    f"then one CATEGORY of: {', '.join(FINDING_CATEGORIES)}")


# A prefix: `unparsed_path()` keys each pathless finding apart.
UNPARSED_PATH = "(unparsed)"


MAX_FINDING_CHARS = 2000


BLOCK_BREAK_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def unparsed_path(message):
    # A rewrapped or recapitalized complaint keeps its key.
    normalized = " ".join(message.split()).lower()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return f"{UNPARSED_PATH}:{digest}"


def finding_message(text):
    return sanitize_findings(text, MAX_FINDING_CHARS).strip()


def raw_finding(reply):
    message = finding_message(reply)
    return {"path": unparsed_path(message), "severity": DEFAULT_SEVERITY,
            "message": message}


def closed_fence_flags(lines):
    flags = [fenced for _, fenced in review_runner.fence_flags(lines)]
    tail = len(flags)
    while tail and flags[tail - 1]:
        tail -= 1
    close = review_runner.FENCE_RE.match(lines[-1]) if lines else None
    if len(flags) - tail < 2 or not close or close[3].strip():
        flags[tail:] = [False] * (len(flags) - tail)
    return flags


def finding_blocks(text):
    blocks, current, lines = [], [], text.splitlines()
    for line, fenced in zip(lines, closed_fence_flags(lines)):
        if fenced and not current and blocks:
            current = [blocks.pop(), ""]
        if not fenced and (not line.strip() or BLOCK_BREAK_RE.match(line)):
            if current:
                blocks.append("\n".join(current))
            current = [line] if line.strip() else []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def unfenced(block):
    lines = block.splitlines()
    return "\n".join(line for line, fenced
                     in zip(lines, closed_fence_flags(lines)) if not fenced)


REFUTED_SECTION_RE = re.compile(
    rf"^[ \t]*{re.escape(REFUTED_OPEN)}[ \t\r]*$.*?"
    rf"^[ \t]*{re.escape(REFUTED_CLOSE)}[ \t\r]*$\n?", re.M | re.S)


def without_refuted(reply):
    return REFUTED_SECTION_RE.sub("", reply)


FOLLOW_UP_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?"
    r"(?P<line>FOLLOW_UP\((?:feature|guardrail)\):[^\n]*)\n?", re.M)


def _unfenced_follow_ups(reply):
    fenced = fenced_spans(reply)
    return [match for match in FOLLOW_UP_LINE_RE.finditer(reply)
            if not any(a <= match.start("line") < b for a, b in fenced)]


def follow_up_lines(reply):
    return [match["line"].strip()
            for match in _unfenced_follow_ups(without_refuted(reply))]


def without_follow_ups(reply):
    kept, offset = [], 0
    for match in _unfenced_follow_ups(reply):
        kept.append(reply[offset:match.start()])
        offset = match.end()
    return "".join(kept) + reply[offset:]


def parse_findings(reply):
    findings = []
    reply = without_follow_ups(without_refuted(reply))
    # CRITERION and SCOPE lines cite paths but are accounts, not complaints.
    accounts = SCOPE_LINE_RE.sub("", without_criteria(reply))
    for block in finding_blocks(accounts):
        match = (FINDING_PATH_RE.search(citation(unfenced(block)))
                 or FINDING_PATH_RE.search(citation(block)))
        listed = BLOCK_BREAK_RE.match(block) is not None
        if match is None and not listed:
            continue
        message = finding_message(block)
        if not message:
            continue
        path, line = ((match.group(1), match.group(2)) if match
                      else (unparsed_path(message), None))
        finding = {"path": path, "severity": finding_severity(block),
                   "message": without_category(message)}
        if category := finding_category(block):
            finding["category"] = category
        if line and int(line) > 0:
            finding["line"] = int(line)
        findings.append(finding)
    return findings or [raw_finding(reply)]


def citation(block):
    link = MD_LINK_TARGET_RE.search(block)
    if link is None:
        return block
    target = link.group(1)
    for prefix in WORKSPACE_PREFIXES:
        if target.startswith(prefix):
            target = target[len(prefix):]
            break
    return target


def finding_severity(block):
    match = SEVERITY_RE.search(block)
    if match is None:
        return DEFAULT_SEVERITY
    marker = (match.group(1) or match.group(2)).lower()
    return "p0" if marker == "blocker" else marker


def _first_line(block):
    return block.split("\n", 1)[0]


def finding_category(block):
    match = CATEGORY_TAG_RE.search(_first_line(sanitize_findings(block, math.inf)))
    return match["category"].lower() if match else None


def without_category(message):
    first = _first_line(message)
    return CATEGORY_TAG_RE.sub(r"\g<head>", first, count=1) + message[len(first):]


# The separator is loose; the status word is not: only `met` clears the gate.
CRITERION_LINE_RE = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?P<open>\*\*|__|`)?"
    r"CRITERION\s+(?P<n>[Cc]?\d+)\s*:\s*(?P<status>met|not met|unwitnessed)"
    r"(?:\b|(?=(?P=open)))(?P<close>(?P=open))?"
    r"\s*(?:[-\u2013\u2014:]+\s*)?(?P<note>.*?)(?(close)|(?P=open)?)\s*$",
    re.I | re.M)


UNWITNESSED_NOTE = "no CRITERION line in the reply"


SCOPE_LINE_RE = re.compile(
    r"^[ \t]*SCOPE[ \t]+(?:`(?P<quoted>[^`\n]+)`|(?P<path>[^\n]+?))"
    r"[ \t]*:[ \t]*(?P<status>needed|tangent)\b"
    r"[ \t]*(?:[-\u2013\u2014:]+[ \t]*)?(?P<note>.*?)[ \t]*$", re.I | re.M)


def fenced_spans(reply):
    spans, offset = [], 0
    for line, fenced in review_runner.fence_flags(
            reply.splitlines(keepends=True)):
        if fenced:
            spans.append((offset, offset + len(line)))
        offset += len(line)
    return spans


def criterion_accounts(reply):
    fenced = fenced_spans(reply)
    for match in CRITERION_LINE_RE.finditer(reply):
        bare = match[0].lstrip()[:9].upper() == "CRITERION"
        if bare or not any(a <= match.start("n") < b for a, b in fenced):
            yield match


def criteria_block(reply):
    return {parse(match["n"]): (match["status"].lower(), match["note"])
            for match in criterion_accounts(reply)}


def without_criteria(reply):
    kept, offset = [], 0
    for match in criterion_accounts(reply):
        kept.append(reply[offset:match.start()])
        offset = match.end()
    return "".join(kept) + reply[offset:]


WITNESS_TEST_RE = re.compile(
    r"(?P<path>/?[\w.][\w./()\[\]-]*\.py)::(?:(?P<cls>\w+)::)?(?P<name>test\w*)"
    r"|(?P<script>/?[\w.][\w./()\[\]-]*\.(?:[jt]sx?|[mc][jt]s))::"
    r"(?:\"(?P<title_dq>(?:[^\"\\\n]|\\.)+)\"|'(?P<title_sq>(?:[^'\\\n]|\\.)+)')"
    r"|(?P<other>/?[\w.][\w./()\[\]-]*(?:\.(?:test|spec)\.tsx?|\.test\.js|_test\.go))::"
    r"(?:\"(?P<title>(?:[^\"\\\n]|\\.)+)\"|(?P<ident>\w+))"
    r"|(?P<mod>tests(?:\.\w+)+)\.(?P<name2>test\w*)")


MISSING_WITNESS_NOTE = "named test not found: "


def test_references(witness):
    references = []
    for match in WITNESS_TEST_RE.finditer(witness or ""):
        if match.group("path"):
            references.append((match.group("path"), match.group("cls"),
                               match.group("name")))
            continue
        script_path = match.group("script") or match.group("other")
        if script_path:
            title = next(filter(None, match.group("title_dq", "title_sq",
                                                  "title")), None)
            if title is not None:
                title = re.sub(r"\\(.)", r"\1", title)
            references.append((script_path, None,
                               title or match.group("ident")))
            continue
        segments = match.group("mod").split(".")
        cls = None
        if len(segments) > 1 and segments[-1][0].isupper():
            cls = segments.pop()
        references.append(citations.DottedReference(
            ("/".join(segments) + ".py", cls, match.group("name2"))))
    return references


# One child resolves every class witness; no import reaches the loop's interpreter.
_WITNESS_RESOLVER = r"""
import contextlib
import importlib.util
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path("tests").resolve()))
modules = {}
results = []
for path, cls, name in json.loads(sys.argv[1]):
    with contextlib.redirect_stdout(sys.stderr):
        if path not in modules:
            try:
                file = Path(path).resolve()
                module_name = ".".join(file.relative_to(Path("tests").resolve())
                                       .with_suffix("").parts)
                spec = importlib.util.spec_from_file_location(module_name, file)
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                modules[path] = module
            except (Exception, SystemExit):
                modules[path] = None
        module = modules[path]
        found = (callable(getattr(getattr(module, cls, None), name, None))
                 if module is not None else None)
        if found is False:
            pending, seen, found = list(vars(module).values()), set(), []
            while pending:
                value = pending.pop()
                if (not isinstance(value, type) or id(value) in seen
                        or value.__module__ != module.__name__):
                    continue
                seen.add(id(value))
                pending.extend(vars(value).values())
                if callable(vars(value).get(name)):
                    found.append(value.__name__)
            found.sort()
    results.append(found)
print(json.dumps(results))
"""


def _import_witnesses(references, root):
    candidates = [ref for ref in references if ref[1] is not None
                  and (file := _inside(root, ref[0])) is not None
                  and file.is_file()]
    if not candidates:
        return {}
    try:
        result = subprocess.run(
            ["python3", "-c", _WITNESS_RESOLVER, json.dumps(candidates)],
            cwd=root, capture_output=True, text=True, timeout=30, check=True)
        return dict(zip(candidates, json.loads(result.stdout), strict=True))
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def _scan_witness(file, cls, name):
    if file.suffix == ".go" and "/" in name:
        return _scan_go_subtest(file.read_text(errors="replace"), name)
    if file.suffix != ".py":
        text = file.read_text(errors="replace")
        found = (any(spelling in text for spelling in _quoted_spellings(name))
                 or file.suffix != ".go" and any(
                     form.fullmatch(name) for form in _template_patterns(text)))
        return None if found else f'no test named "{name}"'
    lines = file.read_text(errors="replace").splitlines()
    if cls is None:
        return (None if any(re.match(rf"\s*def {name}\(", line) for line in lines)
                else f"no def {name}")
    found = _defines_in_class(lines, cls, name)
    if found is None:
        return f"no class {cls}"
    return None if found else f"no def {name} in class {cls}"


def _quoted_spellings(name):
    doubled = name.replace("\\", "\\\\")
    return [name, *(doubled.replace(quote, "\\" + quote) for quote in "\"'`")]


_JS_QUOTED = re.compile(r"""(['"])(?:(?!\1)[^\\\n]|\\.)*\1""")


_JS_SKIPPED = re.compile(_JS_QUOTED.pattern + r"|//[^\n]*|/\*.*?\*/", re.S)


_JS_REGEX = re.compile(r"/(?![/*])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/")


_REGEX_AFTER = frozenset([*"(,=:[!&|?{};", "return", "typeof", "case", "do", "else",
                          "in", "of", "new", "delete", "void", "throw",
                          "instanceof", "yield", "await"])


_CONDITIONS = frozenset(["if", "while", "for", "with"])


_JS_TITLE = re.compile(r"(?<![.\w$])(?:it|test)\s*\(\s*(?:(['\"])"
                       r"((?:(?!\1)[^\\\n]|\\.)*)\1|`((?:[^`\\]|\\.)*)`)")


def _template_patterns(text):
    patterns = []
    _code_end(text, 0, patterns, depth=None)
    return patterns


def _code_end(text, i, patterns, depth=1, titles=None):
    parens, condition = [], False
    while i < len(text) and depth != 0:
        title = titles is not None and _JS_TITLE.match(text, i)
        skipped = not title and (_JS_SKIPPED.match(text, i) or (
            text[i] == "/" and _regex_starts(text, i, condition)
            and _JS_REGEX.match(text, i)))
        if title:
            titles.append(title[2] if title[2] is not None else title[3])
            parens.append(False)
            i = title.end()
        elif skipped:
            i = skipped.end()
        elif text[i] == "`":
            literals, i = _template_literals(text, i + 1, patterns, titles)
            i += 1
            if len(literals) > 1:
                patterns.append(re.compile("[^\n]+?".join(map(re.escape, literals))))
        else:
            if text[i] == "(":
                parens.append(_previous_token(text, i) in _CONDITIONS)
            elif text[i] == ")":
                condition = parens.pop() if parens else False
            if depth is not None:
                depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
    return i


def _regex_starts(text, i, condition):
    token = _previous_token(text, i)
    return token in _REGEX_AFTER or condition and token == ")"


def _spec_titles(text):
    titles = []
    _code_end(text, 0, [], depth=None, titles=titles)
    return titles


def _previous_token(text, i):
    stripped = text[max(0, i - 200):i].rstrip()
    word = re.search(r"\w+$", stripped)
    return word.group() if word else stripped[-1:] or "("


def _template_literals(text, i, patterns, titles=None):
    literals, piece = [], []
    while i < len(text) and text[i] != "`":
        if text[i] == "\\":
            piece.append(text[i + 1:i + 2])
            i += 2
        elif text.startswith("${", i):
            literals.append("".join(piece))
            piece = []
            i = _code_end(text, i + 2, patterns, titles=titles)
        else:
            piece.append(text[i])
            i += 1
    literals.append("".join(piece))
    return literals, i


_DECLARED = re.compile(
    r"(?<![.\w$])(?:it|test)"
    r"(?:\.(?:only|skip|concurrent|todo|failing|serial))*(?:(\.each)\b|\s*\()")


_EACH_DECLARED = re.compile(r"(?<![.\w$])(?:it|test)(\.each)\b")


_TITLE = re.compile(r"\s*(['\"`])((?:(?!\1)[^\\]|\\.)*)\1")


_EACH_TITLE = re.compile(r"\s*\(" + _TITLE.pattern)


_BACKTICKED = re.compile(r"`(?:[^`\\]|\\.)*`")


def _skipped(text, i, condition=False):
    return (_JS_SKIPPED.match(text, i) or _BACKTICKED.match(text, i)
            or text[i] == "/" and _regex_starts(text, i, condition)
            and _JS_REGEX.match(text, i))


def _angle_end(text, i):
    depth = 0
    while i < len(text):
        if skipped := _JS_SKIPPED.match(text, i) or _BACKTICKED.match(text, i):
            i = skipped.end()
            continue
        if text.startswith("=>", i):
            i += 2
            continue
        depth += {"<": 1, ">": -1}.get(text[i], 0)
        i += 1
        if depth == 0:
            return i
    return None


def _each_open(text, i):
    while i < len(text) and text[i].isspace():
        i += 1
    if i < len(text) and text[i] == "<":
        i = _angle_end(text, i)
        if i is None:
            return None
        while i < len(text) and text[i].isspace():
            i += 1
    return i + 1 if i < len(text) and text[i] == "(" else None


def _match_declared(text, i, pattern):
    match = pattern.match(text, i)
    if match is None:
        return None
    if not match[1]:
        return match.end(), False
    end = _each_open(text, match.end())
    return (end, True) if end is not None else None


def _declared_titles(text, pattern=_DECLARED):
    titles, closes, parens, condition, i = [], [], [], False, 0
    while i < len(text):
        if skipped := _skipped(text, i, condition):
            i = skipped.end()
            continue
        if match := _match_declared(text, i, pattern):
            end, is_each = match
            if is_each:
                closes.append(len(parens))
            elif title := _TITLE.match(text, end):
                titles.append(title[2])
            parens.append(False)
            i = end
            continue
        if text[i] == "(":
            parens.append(_previous_token(text, i) in _CONDITIONS)
        elif text[i] == ")":
            condition = parens.pop() if parens else False
            if closes and closes[-1] == len(parens):
                closes.pop()
                if title := _EACH_TITLE.match(text, i + 1):
                    titles.append(title[2])
        i += 1
    return titles


_GO_STRING = r'"((?:[^"\\\n]|\\.)*)"'


_GO_TOKEN = re.compile(
    _GO_STRING + r"|`[^`]*`|'(?:[^'\\\n]|\\.)*'|(//[^\n]*|/\*.*?\*/)", re.S)


_GO_NAMES = re.compile(r"\bfunc\s+(Test\w*)\s*\(|\.Run\s*\(\s*" + _GO_STRING
                       + "|" + _GO_TOKEN.pattern, re.S)


def _go_test_names(text):
    return [match[1] if match[1] is not None else match[2]
            for match in _GO_NAMES.finditer(text)
            if match[1] is not None or match[2] is not None]


def _go_runs(text):
    return [match[2] for match in _GO_NAMES.finditer(text) if match[2] is not None]


def _scan_go_subtest(text, name):
    parent, *children = name.split("/")
    if not re.search(rf"\bfunc {re.escape(parent)}\(", text):
        return f"no func {parent}"
    runs = {re.sub(r"\s", "_", title) for title in _go_runs(text)}
    runs |= _go_table_titles(text, parent)
    absent = [child for child in children if re.sub(r"\s", "_", child) not in runs]
    return f'no .Run("{absent[0]}") for {parent}' if absent else None


def _go_table_titles(text, parent):
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if re.search(rf"\bfunc {re.escape(parent)}\(", line))
    end = next((i for i in range(start + 1, len(lines)) if lines[i] == "}"), len(lines))
    body = "\n".join(lines[start:end + 1])
    tokens = list(_GO_TOKEN.finditer(body))
    code = _GO_TOKEN.sub(lambda token: " " if token.group(2) else token.group(0), body)
    if not re.search(r'\.Run\((?!\s*")', code):
        return set()
    return {re.sub(r"\s", "_", token.group(1)) for token in tokens
            if token.group(1) is not None}


def test_names(text, suffix):
    if suffix == ".go":
        return _go_test_names(text)
    if suffix != ".py":
        return _spec_titles(text) + _declared_titles(text, _EACH_DECLARED)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    return [node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")]


def missing_witnesses(references, root):
    return _checked_witnesses(references, root)[0]


def _spec(path, cls, name):
    return "::".join(part for part in (path, cls, name) if part)


def _checked_witnesses(references, root):
    references = [ref if isinstance(ref, tuple) else tuple(ref)
                  for ref in references]
    imported = _import_witnesses(references, root)
    missing, corrected = [], {}
    for ref in references:
        path, cls, name = ref
        file = _inside(root, path)
        if file is None:
            missing.append(f"{_spec(*ref)} (outside the worktree: {path})")
            continue
        reason, classes = ((f"no file {path}", []) if not file.is_file()
                           else _witness_reason(file, ref, imported.get(ref)))
        if reason is None:
            continue
        others = [other for other in classes if other != cls]
        module = citations.dotted_module(ref)
        if len(others) == 1:
            corrected[ref] = ((path, others[0], name), "other class")
        elif module and (found := _inside(root, module)) and found.is_file():
            corrected[ref] = ((module, None, None), "dotted module")
        else:
            defined = f"; defined on classes {', '.join(others)}" if others else ""
            missing.append(f"{_spec(*ref)} ({reason}{defined})")
    return missing, corrected


def _witness_reason(file, ref, found):
    _, cls, name = ref
    if found is True:
        return None, []
    if isinstance(found, list):
        return f"import: no callable {name} on class {cls}", found
    reason = _scan_witness(file, cls, name)
    if not reason:
        return None, []
    classes = (citations.defining_classes(file.read_text(errors="replace"), name)
               if cls and file.suffix == ".py" else [])
    route = "textual fallback" if cls else "textual scan"
    return f"{route}: {reason}", classes


# A witness names a test in the worktree, never an absolute path or a `..` escape.
def _inside(root, path):
    base = Path(root).resolve()
    file = (base / path).resolve()
    return file if file == base or base in file.parents else None


def _defines_in_class(lines, cls, name):
    seen = False
    for i, line in enumerate(lines):
        match = re.match(rf"(\s*)class {cls}\b", line)
        if match is None:
            continue
        seen = True
        depth = len(match.group(1))
        for inner in lines[i + 1:]:
            if inner.strip() and len(inner) - len(inner.lstrip()) <= depth:
                break
            if re.match(rf"\s*def {name}\(", inner):
                return True
    return False if seen else None


APPROVAL_RE = re.compile(r"\bapproval\s+at\s+([0-9a-f]{7,40})\b", re.I)


def cited_approval(reply, root, sha):
    cited = {subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{value}^{{commit}}"],
        cwd=root, capture_output=True, text=True).stdout.strip()
        for value in APPROVAL_RE.findall(reply)}
    return (cited.pop(), sha) if len(cited) == 1 and "" not in cited else None


def _approval_problems(note, references, approved_range):
    if not approved_range or not re.search(r"\bapproval\s+at\b", note, re.I):
        return None
    hashes = APPROVAL_RE.findall(note)
    if not any(approved_range[0].lower().startswith(value.lower())
               for value in hashes):
        return ["prior approval must name the approved sha"]
    return [] if references else ["prior approval must name a test"]


def _approval_witnesses(note, references, root, approved_range):
    return _checked_approval(note, references, root, approved_range, {})[0]


def _checked_approval(note, references, root, approved_range, corrected):
    if _approval_problems(note, references, approved_range) != []:
        return [], []
    approved, sha = approved_range
    changed = {(Path(root) / path).resolve()
               for path in _changed_files(root, approved, sha)}
    stale, kept = [], []
    for ref in references:
        path, cls, name = corrected.get(ref, (ref,))[0]
        if _inside(root, path) not in changed:
            continue
        if name and path.endswith(".py") and citations.test_unchanged(
                _shown(root, approved, path), _shown(root, sha, path), cls, name):
            spec = _spec(path, cls, name)
            kept.append((spec, spec, "unchanged since approval"))
        else:
            stale.append(f"{path} (changed since approval at {approved})")
    return stale, kept


def _shown(root, sha, path):
    shown = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=root,
                           capture_output=True)
    return shown.stdout.decode(errors="replace") if shown.returncode == 0 else None


def judged_block(reply):
    value = getattr(reply, "json_reply", None)
    if value is None:
        return criteria_block(reply)
    from holophyte.review.round_account import reply_criterion
    entries = filter(None, map(reply_criterion, value["criteria"]))
    return {e["n"]: (e["status"].replace("_", " "), e["note"]) for e in entries}


def _judged_criteria(reply, criteria, root, approved_range):
    block = judged_block(reply)
    for n, criterion in numbered(None, None, criteria):
        status, note = block.get(n, ("unwitnessed", UNWITNESSED_NOTE))
        stale, resolved = [], []
        if status == "met" and note and root is not None:
            references = test_references(note)
            missing, corrected = _checked_witnesses(references, root)
            missing += _approval_problems(note, references, approved_range) or []
            stale, kept = _checked_approval(note, references, root,
                                            approved_range, corrected)
            resolved = [(_spec(*ref), _spec(*spec), rule)
                        for ref, (spec, rule) in corrected.items()] + kept
            if missing or stale:
                status, note = ("unwitnessed",
                                MISSING_WITNESS_NOTE + "; ".join(missing + stale))
                stale, resolved = ([] if missing else stale), []
        if status == "met" and not note:
            status, note = "unwitnessed", "met claimed but no test or check named"
        yield n, criterion, status, note, bool(stale), resolved


def criteria_statuses(reply, criteria, root=None, *, approved_range=None):
    return [dict({"n": n, "status": status.replace(" ", "_"), "note": note},
                 **({"resolved": [{"cited": cited, "as": spec, "rule": rule}
                                  for cited, spec, rule in resolved]}
                    if resolved else {}))
            for n, _, status, note, _, resolved in _judged_criteria(
                reply, criteria, root, approved_range)]


def criteria_findings(reply, criteria, root=None, *, approved_range=None,
                      scope=()):
    findings = []
    for n, criterion, status, note, stale, _ in _judged_criteria(
            reply, criteria, root, approved_range):
        if status == "met":
            continue
        message = (f"CRITERION C{n}: {status} \u2014 {note or '(no reason given)'}"
                   f"\n{criterion}")
        finding = {"path": CRITERIA_PATH, "line": n,
                   "severity": DEFAULT_SEVERITY,
                   "message": finding_message(message)}
        findings.append(dict(finding, stale_approval=approved_range[0])
                        if stale else finding)
    return findings + _scope_findings(reply, scope)


def stale_approvals(decision, findings):
    only_stale = all(finding.get("stale_approval") for finding in findings)
    return list(findings) if decision == "APPROVE" and only_stale else []


def _scope_findings(reply, scope):
    answers = {match["quoted"] or match["path"]:
               (match["status"].lower(), match["note"])
               for match in SCOPE_LINE_RE.finditer(reply)}
    findings = []
    for path in scope:
        status, note = answers.get(path, (None, ""))
        if status == "needed":
            continue
        message = (f"SCOPE {path}: tangent \u2014 {note or '(no reason given)'}"
                   if status == "tangent" else
                   f"SCOPE {path}: unaccounted \u2014 the ticket does not name "
                   "this file and the reply gave no SCOPE line for it")
        findings.append({"path": path, "severity": DEFAULT_SEVERITY,
                         "message": finding_message(message)})
    return findings


def _review_reply(target, prompt, wt, base_sha, sha, conn, run_id, *,
                  run_agent=None, review_round=None, reply_round=None):
    from holophyte.agents.roles import agent
    from holophyte.board.projection import comment_body
    from holophyte.review.json_reply import (
        SchemaBrief,
        read_reply,
        record_format,
        retry_brief,
    )

    run_agent = run_agent or agent
    first_reply = ""
    session = {} if review_round is None else {"review_round": review_round}
    for attempt in range(2):
        reply, reply_format = read_reply(run_agent(
            target, "review", prompt, wt, base_sha=base_sha, candidate_sha=sha,
            conn=conn, run_id=run_id, **session))
        try:
            decision = review_runner.terminal_verdict(reply)
        except review_runner.ReviewBoundaryError:
            decision = "MALFORMED"
        if decision != "MALFORMED":
            break
        from holophyte.loop.stop import stop_if_requested
        stop_if_requested(conn, run_id, "reviewing")
        if attempt == 0:
            first_reply = "first reply (no verdict):\n" + comment_body(reply)
            prompt = retry_brief(prompt)
    if isinstance(prompt, SchemaBrief):
        record_format(conn, run_id, reply_format,
                      review_round if reply_round is None else reply_round)
    return reply, decision, first_reply


def round_verdict(reply, verdicts):
    try:
        return {"APPROVE": "pass", "REQUEST_CHANGES": "changes_requested",
                "PASS": "pass", "FAIL": "changes_requested"}[
                    review_runner.terminal_verdict(reply, verdicts)]
    except review_runner.ReviewBoundaryError:
        return "error"
