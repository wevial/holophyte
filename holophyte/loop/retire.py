"""The retire step: after approval, one turn drops run-added tests the gate fails."""
import ast
import io
import json
import re
import subprocess
import tokenize
from functools import partial
from pathlib import PurePosixPath

import store
import store.run_reads
import store.stories
from holophyte.agents.agent_routes import routes
from holophyte.agents.review_workspace import review_base
from holophyte.config.config_tables import trim_config
from holophyte.loop.gates import sh
from holophyte.loop.implement import OUTPUT_TAIL, _commands_brief, run_cap_reason
from holophyte.loop.retire_go import (
    _closing,
    _go_body_open,
    criterion_go_tests,
    go_key,
    protect_go_subtests,
)
from holophyte.loop.retire_go_walk import cited_go_groups
from holophyte.loop.steering import adopted_verify
from holophyte.loop.test_removal import _changed_pairs, removed_outside_scope
from holophyte.loop.trim import (
    _below_swept_wip,
    _commits,
    _green,
    _is_test,
    _land,
    _test_ids,
    _turn,
    _untracked,
    criterion_files,
)
from holophyte.redact import known_secrets, redact_prose
from holophyte.redact import safe_print as print
from holophyte.review.reply_parsing import (
    _GO_NAMES,
    _GO_TOKEN,
    _JS_TITLE,
    test_references,
)
from holophyte.stages import checks, record

SUBJECT = "retire: run-added tests"
NO_CANDIDATE = "no run-added test outside the protected set"
NOT_REPRODUCED = "the run took the not-reproduced path"
TEST_SUPPLIERS = {"load_tests", "setUp", "tearDown", "setUpClass",
                  "tearDownClass", "setUpModule", "tearDownModule"}
QUIET_TOKENS = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                tokenize.DEDENT, tokenize.ENDMARKER}
SKIPPED = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\""
                     r"|`(?:[^`\\]|\\.)*`|//[^\n]*|/\*.*?\*/", re.S)
TEST_VALUE_GATE = """\
**The test-value gate.** Before adding a test, answer four questions: what
behavior, invariant or contract does it protect? What credible regression
makes it fail? Why does existing coverage not already catch that? Does it
need a production seam no production caller needs? A missing answer means
the test does not land."""
RETIRE_BRIEF = """\
Retire this run's own tests that fail the test-value gate. The change on
this branch is approved; this is not a review and changes no behavior.

The candidates are tests this run added that witness no acceptance
criterion:
{candidates}

The repository's AGENTS.md states the gate:

{gate}

Read each candidate and the code it exercises. Delete only a whole listed
test that fails the gate, plus a top-level import no remaining code uses.
Leave helpers, hooks such as setUp or tearDown, fixtures, constants,
classes and class bodies in place even when they become unused, and
never delete a class line, even when every test in the class goes.
Touch no other test, no file that is not a test file, and add
no line but an import. Keep a listed test that passes the gate.

The check command, run from the worktree root, must stay green:
{commands}

Make at most one commit, with subject exactly `{subject}` and no tool
attribution or co-author lines. Its body holds one line per deleted test,
`RETIRED path::name: REASON`, the reason naming the gate question it fails.
If every candidate passes the gate, commit nothing and say so. Never amend,
rebase, branch, merge or push.
"""


def retire(project, conn, run_id, beat_s, wt, base_sha, sha, ticket,
           verify_cmd, contracts, criteria, unreproduced=False):
    config = trim_config(project)
    if not config.enabled:
        return sha
    verify_cmd = adopted_verify(conn, run_id, verify_cmd)
    base = review_base(wt, base_sha, sha)
    added = _run_added(wt, base, sha)
    protected = _protected(conn, run_id, wt, sha, criteria, added)
    candidates = [test for test in added if test not in protected]
    record = partial(_record, project, conn, run_id, candidates=candidates,
                     protected=protected, approved=sha)
    reason = (NOT_REPRODUCED if unreproduced else
              _skip_reason(project, conn, run_id, config.budget_min, sha,
                           candidates))
    if reason:
        record("skipped", reason)
        return sha
    untracked = _untracked(wt)
    ref = _symbolic_head(wt)
    goal = RETIRE_BRIEF.format(
        candidates="\n".join(f"- `{test}`" for test in candidates),
        gate=TEST_VALUE_GATE, subject=SUBJECT,
        commands=_commands_brief(project, verify_cmd).strip())
    out, reason = _turn(project, conn, run_id, beat_s, wt, config.budget_min,
                        goal)
    reason = reason or _branch_drift(wt, ref)
    if not reason:
        _land(wt, _below_swept_wip(wt, sha), untracked)
        head = _head(wt)
        if not _commits(wt, sha) and head == sha:
            record("nothing", None, out=out)
            return sha
        green = partial(_retire_green, project, conn, run_id, beat_s, wt,
                        base_sha, head, verify_cmd, contracts)
        reason = _unsound(wt, base, sha, head, ticket, candidates, green)
    if reason:
        _restore_branch(wt, ref, sha, untracked)
        record("reverted", reason, out=out)
        return sha
    record("kept", None, retired=_retired(wt, sha, head), final=head, out=out)
    return head


def _skip_reason(project, conn, run_id, budget_min, sha, candidates):
    if not candidates:
        return NO_CANDIDATE
    if routes(project).trimmer_failed:
        return "trimmer route down"
    if run_cap_reason(project, conn, run_id, budget_min, sha):
        return f"the run cap would refuse a {budget_min} min turn"
    return None


def _run_added(wt, base, sha):
    added = []
    for old, new in _changed_pairs(wt, base, sha):
        if new and _is_test(new):
            held = _test_ids(wt, base, old)
            added += [f"{new}::{name}" for name in sorted(_test_ids(wt, sha, new))
                      if name not in held]
    return added


def _protected(conn, run_id, wt, sha, criteria, added):
    files = criterion_files(conn, run_id, wt, sha, criteria)
    cited, cited_go = _cited(conn, run_id)
    witnessed = _story_files(conn, run_id)
    held = _reproduced_sha(conn, run_id)
    renamed = ({new: old for old, new in _changed_pairs(wt, held, sha) if new}
               if held else {})
    held_ids = ({path: _test_ids(wt, held, renamed.get(path, path))
                 for path in {test.partition("::")[0] for test in added}}
                if held else {})
    reasons, go_by_file = {}, {}
    for test in added:
        path, _, name = test.partition("::")
        if PurePosixPath(path).suffix == ".go":
            if path in files:
                reasons[test] = "in a criterion-named file"
            elif path in witnessed:
                reasons[test] = "in a story witness file"
            else:
                go_by_file.setdefault(path, []).append((test, name))
            continue
        in_held = bool(held and held_ids[path][name])
        if why := _direct_protection(path, name, files, cited, witnessed, in_held):
            reasons[test] = why
    if go_by_file:
        held_go = ({path: (held, renamed.get(path, path), set(held_ids[path]))
                    for path in go_by_file}
                   if held else {})
        protect_go_subtests(wt, sha, go_by_file, reasons, cited_go, held_go,
                            criterion_go_tests(conn, run_id, criteria), _tree)
    return reasons


def _direct_protection(path, name, files, cited, witnessed, in_held):
    if path in files:
        return "in a criterion-named file"
    if _cite_keys(path, name) & cited:
        return "cited by the approving review"
    if path in witnessed:
        return "in a story witness file"
    if in_held:
        return "held at the reproduction commit"
    return None


def _cited(conn, run_id):
    if conn is None:
        return set(), {}
    events = store.run_reads.criteria_events(conn, [run_id])
    cited, go_targets = set(), {}
    for entry in (events[0].payload.get("criteria", []) if events else ()):
        if entry.get("status") != "met":
            continue
        note = entry.get("note") or ""
        for path, _, name in test_references(note):
            if PurePosixPath(path).suffix != ".go":
                cited |= _cite_keys(path, name)
        for path, group in cited_go_groups(note):
            go_targets.setdefault(path, []).append(group)
        for resolved in entry.get("resolved") or ():
            path, *_, name = resolved["as"].split("::")
            if PurePosixPath(path).suffix == ".go":
                go_targets.setdefault(path, []).append((go_key(name),))
            else:
                cited |= _cite_keys(path, name)
    return cited, go_targets


def _cite_keys(path, name):
    if PurePosixPath(path).suffix != ".go":
        return {f"{path}::{name}"}
    return {f"{path}::{go_key(part)}" for part in name.split("/")}


def _story_files(conn, run_id):
    if conn is None:
        return set()
    ticket_id = store.read.run_snapshot(conn, run_id).ticketId
    found = store.stories.story(conn, ticket_id)
    return {witness.file for witness in found.witnesses} if found else set()


def _reproduced_sha(conn, run_id):
    if conn is None:
        return None
    row = conn.execute(
        "SELECT payload FROM runEvents WHERE runId = ? AND kind = 'reproduced'"
        " ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    return json.loads(row[0]).get("sha") if row else None


def _unsound(wt, base, sha, head, ticket, candidates, green):
    shape = _shape(wt, sha, head)
    if shape:
        return shape
    changed = _changed(wt, sha, head)
    removed = _removed(wt, sha, head, changed)
    reasons = [f"the commit changed {path}, not a test file"
               for path in changed if not _is_test(path)]
    reasons += [f"the commit added a line that is not an import in {path}"
                for path in changed if _adds_non_import(wt, sha, head, path)]
    outside = [test for test in removed if test not in candidates]
    if outside:
        reasons.append("the commit removed tests that are not candidates: "
                       + ", ".join(outside))
    cut = [owner for path in changed if _is_test(path)
           for owner in _cut_tests(wt, sha, head, path, {
               test.partition("::")[2] for test in removed
               if test in candidates and test.startswith(f"{path}::")})]
    if cut:
        reasons.append("the commit deleted lines outside retired tests and"
                       " unused imports: " + ", ".join(cut))
    crowded = [line for path in changed if _is_test(path)
               for line in _crowded(wt, sha, head, path)]
    if crowded:
        reasons.append("the commit deleted a line holding more than one"
                       " statement: " + ", ".join(crowded))
    unexplained = [test for test in removed
                   if test not in _reasons(wt, head, removed)]
    if unexplained:
        reasons.append("the commit body has no RETIRED line for: "
                       + ", ".join(unexplained))
    reasons += removed_outside_scope(wt, base, head, ticket)
    if not reasons and (failed := green()):
        reasons.append(failed)
    return "; ".join(reasons) or None


def _symbolic_head(wt):
    return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=wt,
                          capture_output=True, text=True).stdout.strip()


def _branch_drift(wt, ref):
    current = _symbolic_head(wt)
    if not ref:
        return None if not current else f"the turn switched HEAD to {current}"
    if current == ref:
        return None
    if not current:
        return f"the turn detached HEAD from {ref}"
    return f"the turn switched HEAD from {ref} to {current}"


def _restore_branch(wt, ref, sha, untracked):
    if ref and _symbolic_head(wt) != ref:
        sh(["git", "symbolic-ref", "HEAD", ref], cwd=wt)
    _land(wt, sha, untracked)


def _ref_state(wt):
    ref = _symbolic_head(wt)
    return _head(wt), ref, (sh(["git", "rev-parse", ref], cwd=wt) if ref else "")


def _ref_drift(before, after, head, label):
    if after == before and after[0] == head:
        return None
    if after[1] != before[1]:
        return f"{label} changed HEAD ref at the retire commit"
    return (f"{label} moved HEAD from {head[:12]} to {after[0][:12]}"
            " at the retire commit")


def _retire_green(project, conn, run_id, beat_s, wt, base_sha, head,
                  verify_cmd, contracts):
    before = _ref_state(wt)
    if not _green(project, conn, run_id, beat_s, wt, verify_cmd, contracts):
        return "verify was red at the retire commit"
    if drift := _ref_drift(before, _ref_state(wt), head, "verify"):
        return drift
    findings, incomplete = [], []
    done = record.checks_guarded(conn, run_id, lambda: findings.extend(
        checks.run_required(project, conn, run_id, beat_s, wt, base_sha,
                            head, incomplete=incomplete, retire=True)))
    reasons = []
    if findings:
        names = ", ".join(finding["path"] for finding in findings)
        reasons.append(f"required check {names} failed at the retire commit")
    if done is record.REFUSED or incomplete:
        missing = f" ({', '.join(incomplete)})" if incomplete else ""
        reasons.append(
            f"required checks did not complete{missing} at the retire commit")
    if drift := _ref_drift(before, _ref_state(wt), head, "required checks"):
        reasons.append(drift)
    return "; ".join(reasons) or None


def _shape(wt, sha, head):
    if subprocess.run(["git", "merge-base", "--is-ancestor", sha, head],
                      cwd=wt, capture_output=True).returncode:
        return f"the turn rewrote history below {sha[:12]}"
    _, *parents = sh(["git", "rev-list", "--parents", "-n", "1", head],
                     cwd=wt).split()
    if parents != [sha]:
        return f"the turn made more than one commit on {sha[:12]}"
    subject = sh(["git", "log", "-1", "--format=%s", head], cwd=wt)
    if subject != SUBJECT:
        return f"subject {subject!r} is not {SUBJECT!r}"
    return None


def _diff(wt, sha, head, path):
    return subprocess.run(
        ["git", "--literal-pathspecs", "diff", "--no-renames", "--no-textconv",
         "--no-ext-diff", "--text", "-U0", sha, head, "--", path],
        cwd=wt, capture_output=True, check=True).stdout.decode(errors="replace")


def _adds_non_import(wt, sha, head, path):
    hunks = _diff(wt, sha, head, path).partition("\n@@")[2]
    return any(not _is_import(line[1:], PurePosixPath(path).suffix)
               for line in hunks.splitlines() if line.startswith("+"))


def _is_import(line, suffix):
    if suffix != ".py":
        return (line.strip().startswith(("import ", "from "))
                and ";" not in line.strip().rstrip(";"))
    try:
        body = ast.parse(line.strip()).body
    except (SyntaxError, ValueError):
        return False
    return bool(body) and all(isinstance(node, (ast.Import, ast.ImportFrom))
                              for node in body)


def _deleted_hunks(wt, sha, head, path):
    hunks = []
    for line in _diff(wt, sha, head, path).splitlines():
        start = re.match(r"@@ -(\d+)", line)
        if start:
            hunks.append([])
            number = int(start[1])
        elif hunks and line.startswith("-"):
            hunks[-1].append(number)
            number += 1
    return hunks


def _quiet_lines(text, suffix):
    lines = range(1, text.count("\n") + 2)
    blank = {number for number, line in zip(lines, text.split("\n"))
             if not line.strip()}
    if suffix != ".py":
        return blank
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return blank
    loud = {number for token in tokens if token.type not in QUIET_TOKENS
            for number in range(token.start[0], token.end[0] + 1)}
    return set(lines) - loud


def _cut_tests(wt, sha, head, path, gone):
    tree, text = _tree(wt, sha, path)
    quiet = _quiet_lines(text, PurePosixPath(path).suffix)
    hunks = [[number for number in hunk if number not in quiet]
             for hunk in _deleted_hunks(wt, sha, head, path)]
    hunks = [hunk for hunk in hunks if hunk]
    if not hunks:
        return []
    deleted = {number for hunk in hunks for number in hunk}
    if tree is None:
        return _non_python_cut(text, path, gone, hunks, deleted | quiet)
    kept = set(range(1, text.count("\n") + 2)) - quiet - deleted
    used = (None if PurePosixPath(path).name == "conftest.py"
            else _used_names(wt, head, path))
    removed = [node for node in ast.walk(tree) if _is_test_def(node)
               and node.name in gone and kept.isdisjoint(_span(node))]
    owners = (_owner(tree, number, removed, used)
              for number in sorted(deleted))
    return sorted({f"{path}{owner}" for owner in owners if owner})


def _crowded(wt, sha, head, path):
    tree, _ = _tree(wt, sha, path)
    if tree is None:
        return []
    deleted = {number for hunk in _deleted_hunks(wt, sha, head, path)
               for number in hunk}
    held = [number for node in ast.walk(tree) if isinstance(node, ast.stmt)
            and not hasattr(node, "body")
            for number in range(node.lineno, node.end_lineno + 1)]
    return [f"{path}:{number}" for number in sorted(deleted)
            if held.count(number) > 1]


def _tree(wt, sha, path):
    shown = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=wt,
                           capture_output=True)
    text = shown.stdout.decode(errors="replace")
    if PurePosixPath(path).suffix != ".py" or shown.returncode:
        return None, text
    try:
        return ast.parse(text), text
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None, text


def _used_names(wt, head, path):
    tree, _ = _tree(wt, head, path)
    if tree is None:
        return None
    imported = {name for node in tree.body for name, _ in _imported(node)}
    return imported | {node.id for node in ast.walk(tree)
                       if isinstance(node, ast.Name)} | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} | {
        node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}


def _owner(tree, number, removed, used):
    chain = _enclosing(tree, number)
    for node in chain:
        if any(node is gone for gone in removed):
            return None
        if not isinstance(node, ast.ClassDef):
            break
    if len(chain) == 1 and used is not None and _retirable(chain[0], used):
        return None
    named = [node for node in chain if hasattr(node, "name")]
    tests = [node for node in named if _is_test_def(node)]
    return f"::{(tests or named)[-1].name}" if named else f":{number}"


def _retirable(node, used):
    bound = _imported(node)
    return bool(bound) and all(
        name not in used and not _may_supply_tests(name)
        and not _may_supply_tests(source) for name, source in bound)


def _imported(node):
    if not isinstance(node, (ast.Import, ast.ImportFrom)) or any(
            alias.name == "*" for alias in node.names):
        return []
    return [(alias.asname or alias.name.partition(".")[0],
             alias.name.rpartition(".")[2]) for alias in node.names]


def _enclosing(tree, number):
    chain, body = [], tree.body
    while True:
        node = next((node for node in body if number in _span(node)), None)
        if node is None:
            return chain
        chain.append(node)
        body = [child for field in ("body", "orelse", "finalbody", "handlers")
                for child in getattr(node, field, [])
                if isinstance(child, ast.AST)]


def _may_supply_tests(name):
    return (name in TEST_SUPPLIERS or name.lower().startswith("test")
            or name.startswith("pytest_") or "fixture" in name.lower()
            or (name[:1].isupper() and not name.isupper()))


def _is_test_def(node):
    return (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test"))


def _span(node):
    start = min([node.lineno, *(dec.lineno for dec in
                                getattr(node, "decorator_list", []))])
    return range(start, node.end_lineno + 1)


def _non_python_cut(text, path, gone, hunks, cut):
    suffix = PurePosixPath(path).suffix
    spans = _declaration_spans(text, suffix)
    owned = {line for name, _, span in spans
             if name in gone and cut.issuperset(span) for line in span}
    unowned = [rest for hunk in hunks if (rest := set(hunk) - owned)]
    if suffix == ".go":
        return _go_cut_owners(path, unowned, spans)
    return [f"{path}:{min(hunk)}" for hunk in unowned]


def _go_cut_owners(path, hunks, spans):
    by_line = {line: name for name, opener, span in spans
               if opener == "{" for line in span}
    owners = set()
    for hunk in hunks:
        owners.update(f"{path}::{by_line[line]}" for line in hunk if line in by_line)
        if outside := hunk - by_line.keys():
            owners.add(f"{path}:{min(outside)}")
    return sorted(owners)


def _declaration_spans(text, suffix):
    skipped = _GO_TOKEN if suffix == ".go" else SKIPPED
    masked = [match.span() for match in skipped.finditer(text)]
    starts = [(match, name, opener)
              for match, name, opener in _declarations(text, suffix)
              if not any(start <= match.start() < end
                         for start, end in masked)]
    spans = []
    for index, (match, name, opener) in enumerate(starts):
        if opener == "{":
            close = _closing(text, _go_body_open(text, match.end() - 1),
                             len(text), skipped, {"{": 1, "}": -1})
        else:
            bound = (starts[index + 1][0].start()
                     if index + 1 < len(starts) else len(text))
            close = _closing(text, text.find(opener, match.start()), bound,
                             skipped)
        if close is not None:
            first = text.count("\n", 0, match.start()) + 1
            spans.append((name, opener,
                          range(first, text.count("\n", 0, close) + 2)))
    return spans


def _declarations(text, suffix):
    if suffix == ".go":
        return [(match, match[1] if match[1] is not None else match[2],
                 "{" if match[1] is not None else "(")
                for match in _GO_NAMES.finditer(text)
                if match[1] is not None or match[2] is not None]
    if suffix == ".py":
        return []
    return [(match, match[2] if match[2] is not None else match[3], "(")
            for match in _JS_TITLE.finditer(text)]


def _head(wt):
    return sh(["git", "rev-parse", "HEAD"], cwd=wt)


def _changed(wt, sha, head):
    return [path for path in sh(["git", "diff", "--name-only", "--no-renames",
                                 "-z", sha, head], cwd=wt).split("\0") if path]


def _removed(wt, sha, head, changed):
    return [f"{path}::{name}" for path in changed
            for name in sorted(_test_ids(wt, sha, path)
                               - _test_ids(wt, head, path))]


def _reasons(wt, head, removed):
    longest_first = sorted(removed, key=len, reverse=True)
    reasons = {}
    for line in sh(["git", "log", "-1", "--format=%b", head],
                   cwd=wt).splitlines():
        rest = line.removeprefix("RETIRED ")
        test = next((test for test in longest_first
                     if rest.startswith(f"{test}: ")), None)
        if line.startswith("RETIRED ") and test and rest[len(test) + 2:].strip():
            reasons[test] = rest[len(test) + 2:].strip()
    return reasons


def _retired(wt, sha, head):
    removed = _removed(wt, sha, head, _changed(wt, sha, head))
    reasons = _reasons(wt, head, removed)
    return [{"test": test, "reason": reasons[test]} for test in removed]


def _record(project, conn, run_id, outcome, reason, *, candidates, protected,
            approved, retired=(), final=None, out=""):
    summary = "; ".join(filter(None, (
        f"retire {outcome}",
        retired and f"{len(retired)} retired",
        reason)))
    print(f"[holo2] {summary}")
    if conn is None or run_id is None:
        return
    store.record_event(conn, run_id, "retire", summary)
    reply = redact_prose(str(out or "").strip(), known_secrets(project.config()))
    store.record_event(conn, run_id, "retire_result", summary, level="detail",
                       payload=json.dumps({
                           "outcome": outcome, "reason": reason,
                           "candidates": candidates,
                           "protected": [{"test": test, "why": why}
                                         for test, why in protected.items()],
                           "retired": retired, "approved_sha": approved,
                           "final_sha": final or approved,
                           "reply": reply[-OUTPUT_TAIL:]}))
