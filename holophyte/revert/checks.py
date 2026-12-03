"""What a revert may undo: the merged run, its files, its dependents."""
import json
import os
import posixpath
import re
import subprocess
from typing import NamedTuple

from holophyte.tickets.ticket_template import _verify_paths

MAIN = "origin/main"
LOCAL_MAIN = "main"
FILED_NOTE = re.compile(r"^filed (\S+): ")
OPEN_STATUSES = ("needs_spec", "ready", "in_flight", "blocked_on_deps",
                 "blocked_on_operator")
WORD_END = " \t\n;&|<>()"
HEREDOC_EOF = re.compile(
    r"warning: here-document at line \d+ delimited by end-of-file")


class Refused(Exception):
    def __init__(self, reason, paths=()):
        super().__init__(reason)
        self.paths = tuple(paths)


class DroppedVerify(NamedTuple):
    command: str
    path: str
    added: bool


class Merge(NamedTuple):
    key: str
    title: str
    run_id: int
    sha: str
    parents: int
    files: tuple
    verify: tuple
    dropped_verify: tuple


class Dependent(NamedTuple):
    key: str
    sha: str
    paths: tuple


def git(repo, *args):
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True,
                          text=True)
    return done.returncode, done.stdout


def listed(repo, *args):
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True,
                          text=True)
    if done.returncode != 0:
        raise Refused(f"git {args[0]} failed in {repo}, so the paths a"
                      f" revert would touch are unknown:"
                      f" {done.stderr.strip() or done.returncode}")
    return done.stdout


def fetch_origin(repo):
    if "origin" not in git(repo, "remote")[1].split():
        return None
    done = subprocess.run(["git", "fetch", "-q", "origin"], cwd=repo,
                          capture_output=True, text=True)
    return None if done.returncode == 0 else (done.stderr.strip()
                                              or str(done.returncode))


def commit_sha(repo, ref):
    code, full = git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return full.strip() if code == 0 else None


def parent_shas(repo, sha):
    return listed(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def changed_files(repo, sha, *extra, parents=None):
    parents = parent_shas(repo, sha) if parents is None else parents
    if parents:
        names = listed(repo, "diff", "--no-renames", "--name-only", "-z",
                       "--ignore-submodules=none", *extra, parents[0], sha)
    else:
        names = listed(repo, "diff-tree", "--root", "-r", "--no-renames",
                       "--no-commit-id", "--name-only", "-z",
                       "--ignore-submodules=none", sha)
    return tuple(name for name in names.split("\0") if name)


def bash_status(text):
    env = {**os.environ, "LC_ALL": "C", "LANGUAGE": ""}
    done = subprocess.run(
        ["bash", "-n"], input=text + "\n", text=True, capture_output=True,
        env=env)
    return done.returncode == 0, bool(HEREDOC_EOF.search(done.stderr))


def bash_complete(text):
    ok, heredoc = bash_status(text)
    return ok and not heredoc


def bash_continued(text):
    if not text.endswith("\\"):
        return False
    return (bash_complete(text + "\n&& true")
            or (bash_complete(text + '"') and not bash_complete(text + ' "')))


def skip_quoted(line, at, quote):
    closer = quote[-1]
    while at < len(line):
        char = line[at]
        if char == closer:
            return at + 1, "", False
        if char == "\\" and quote != "'":
            at += 1
            if at == len(line):
                return at, quote, quote == '"'
        at += 1
    return at, quote, False


def scan_quote_line(line, quote):
    at = 0
    while at < len(line):
        if quote:
            at, quote, continued = skip_quoted(line, at, quote)
            if continued:
                return quote, True
            continue
        char = line[at]
        if char == "$" and line.startswith("$'", at):
            quote = "$'"
            at += 1
        elif char in "'\"":
            quote = char
        elif char == "\\":
            at += 1
            if at == len(line):
                return quote, True
        elif char == "#" and (at == 0 or line[at - 1] in WORD_END):
            break
        at += 1
    return quote, False


def format_command(lines):
    joined = "\n".join(lines)
    return joined if len(lines) > 1 else joined.strip()


def append_part(parts, part, text, quote, continued, done):
    part += text[:-1] if continued and not done else text
    if done or not (quote or continued):
        parts.append(part)
        return ""
    return part if continued else part + "\n"


def shell_commands(script):
    commands, pending, parts, part = [], [], [], ""
    quote, in_heredoc = "", False
    for text in (script or "").splitlines():
        if not pending and (not text.strip()
                            or text.lstrip().startswith("#")):
            continue
        pending.append(text)
        joined = "\n".join(pending)
        ok, heredoc = bash_status(joined)
        if in_heredoc:
            continued = False
        else:
            quote, continued = scan_quote_line(text, quote)
        done = ok and not heredoc and not bash_continued(joined)
        part = append_part(parts, part, text, quote, continued, done)
        if done:
            commands.append((format_command(pending), tuple(parts)))
            pending, parts, quote, in_heredoc = [], [], "", False
        else:
            in_heredoc = heredoc and not continued
    if pending:
        commands.append((format_command(pending),
                         tuple(parts + ([part] if part else []))))
    return commands


def path_entries(repo, normalized):
    code, out = git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z",
                    "--name-only", MAIN, "--", normalized)
    return [name for name in out.split("\0") if name] if code == 0 else []


def drop_verify(repo, command, parts, added, deleted):
    paths = dict.fromkeys(
        path for part in parts for path in _verify_paths(part))
    for path in paths:
        normalized = posixpath.normpath(path)
        if normalized == ".":
            if git(repo, "cat-file", "-e", f"{MAIN}:")[0] != 0:
                return DroppedVerify(command, normalized, added=False)
            continue
        entries = path_entries(repo, normalized)
        if not entries:
            return DroppedVerify(command, normalized, added=False)
        restored = (normalized not in entries
                    and any(entry.startswith(f"{normalized}/")
                            for entry in deleted))
        if not restored and all(entry in added for entry in entries):
            return DroppedVerify(command, normalized, added=True)
    return None


def filter_verify(repo, raw, added, deleted):
    kept, dropped = [], []
    for item in json.loads(raw or "[]"):
        for command, parts in shell_commands(item):
            if found := drop_verify(repo, command, parts, added, deleted):
                dropped.append(found)
            else:
                kept.append(command)
    return tuple(kept), tuple(dropped)


def merged_run(conn, repo, key):
    ticket = conn.execute(
        "SELECT id, title, verificationCommands FROM tickets"
        " WHERE linearIdentifier = ?", (key,)).fetchone()
    if ticket is None:
        raise Refused(f"{key}: no such ticket in the store; nothing to revert")
    row = conn.execute(
        "SELECT id, mergeSha FROM runs WHERE ticketId = ? AND outcome = 'merged'"
        " AND mergeSha IS NOT NULL ORDER BY id DESC LIMIT 1",
        (ticket[0],)).fetchone()
    if row is None:
        raise Refused(f"{key}: no run of it merged; nothing to revert")
    run_id, recorded = row
    sha = commit_sha(repo, recorded)
    if sha is None:
        raise Refused(f"{key}: its merge {recorded} is not a commit in"
                      f" {repo}; nothing to revert")
    if git(repo, "merge-base", "--is-ancestor", sha, MAIN)[0] != 0:
        raise Refused(f"{key}: its merge {sha} is not on {MAIN}; nothing to"
                      " revert")
    parents = parent_shas(repo, sha)
    files = changed_files(repo, sha, parents=parents)
    added = set(files if not parents else changed_files(
        repo, sha, "--diff-filter=A", parents=parents))
    deleted = set(changed_files(
        repo, sha, "--diff-filter=D", parents=parents) if parents else ())
    verify, dropped = filter_verify(repo, ticket[2], added, deleted)
    return Merge(key, ticket[1], run_id, sha, len(parents), files, verify,
                 dropped)


POSIX_CLASSES = {"alnum": "a-zA-Z0-9", "alpha": "a-zA-Z", "digit": "0-9",
                 "lower": "a-z", "upper": "A-Z", "space": " \\t\\n\\r\\f\\v",
                 "xdigit": "0-9a-fA-F"}
POSIX_CLASS = re.compile(r"\[:([a-z]+):\]")


def class_members(members):
    def posix(match):
        if match[1] not in POSIX_CLASSES:
            raise re.error(f"unknown character class [:{match[1]}:]")
        return POSIX_CLASSES[match[1]]
    escaped = re.sub(r"[\\\[]", lambda m: "\\" + m[0], members)
    return POSIX_CLASS.sub(posix, escaped.replace("\\[:", "[:"))


def glob_part(part):
    tokens = {"**/": "(?:.*/)?", "/**": "/.*", "**": ".*", "*": "[^/]*",
              "?": "[^/]"}
    if part in tokens:
        return tokens[part]
    if part.startswith("[") and part.endswith("]") and len(part) > 2:
        negated = part[1] in "!^"
        members = class_members(part[1 + negated:-1])
        return f"(?!/)[{'^' if negated else ''}{members}]"
    if part.startswith("\\") and len(part) == 2:
        return re.escape(part[1])
    return re.escape(part)


def glob_pattern(glob):
    parts = re.split(r"(\\.|\*\*/|/\*\*$|\*\*|\*|\?"
                     r"|\[!?\]?(?:\[:[a-z]+:\]|[^\]/])*\])", glob)
    return re.compile("".join(glob_part(part) for part in parts), re.DOTALL)


def refused_paths(files, globs):
    patterns = [glob_pattern(glob) for glob in globs]
    return [path for path in files
            if any(pattern.fullmatch(path) for pattern in patterns)]


def open_revert(conn, board, merge):
    mirrored = [key for (key,) in conn.execute(
        "SELECT linearIdentifier FROM tickets WHERE substr(title, 1, ?) = ?"
        " AND instr(char(10) || body, ?) > 0"
        f" AND status IN ({', '.join('?' * len(OPEN_STATUSES))})"
        " ORDER BY id DESC",
        (len(title_prefix(merge.key)), title_prefix(merge.key),
         f"\nReverts: {merge.key} at ", *OPEN_STATUSES))]
    filed = mirrored + [match[1] for (note,) in conn.execute(
        "SELECT i.note FROM interventions i JOIN runs r ON r.id = i.runId"
        " JOIN tickets t ON t.id = r.ticketId WHERE t.linearIdentifier = ?"
        " AND i.\"action\" = 'revert' ORDER BY i.id DESC", (merge.key,))
        if (match := FILED_NOTE.match(note or ""))]
    states = board.states(filed) if filed else {}
    opened = next((key for key in filed
                   if states.get(key, {}).get("state") == "open"), None)
    if opened is not None:
        return opened
    issues = getattr(board, "open_issues", board.listing)()
    return next((issue["id"] for issue in issues
                 if (issue.get("title") or "").startswith(
                     title_prefix(merge.key))), None)


def title_prefix(key):
    return f"[Revert] Undo {key}: "


def dependents(conn, repo, merge):
    heads = [ref for ref in (MAIN, LOCAL_MAIN)
             if commit_sha(repo, ref) is not None]
    later = listed(repo, "rev-list", "--reverse", "--ancestry-path", *heads,
                   f"^{merge.sha}").split()
    if not later:
        return []
    by_sha = {}
    for key, sha in conn.execute(
            "SELECT t.linearIdentifier, r.mergeSha FROM runs r"
            " JOIN tickets t ON t.id = r.ticketId"
            " WHERE r.outcome = 'merged' AND r.mergeSha IS NOT NULL"
            " AND t.linearIdentifier != ? ORDER BY r.id", (merge.key,)):
        full = commit_sha(repo, sha)
        if full is not None:
            by_sha[full] = key
    touched = set(merge.files)
    found = []
    for sha in later:
        if sha not in by_sha:
            continue
        shared = tuple(path for path in changed_files(repo, sha)
                       if path in touched)
        if shared:
            found.append(Dependent(by_sha[sha], sha, shared))
    return found


def dependent_lines(found):
    if not found:
        return ["none"]
    return [f"{one.key} {one.sha} {', '.join(one.paths)}" for one in found]
