"""What a revert may undo: the merged run, its files, its dependents."""
import json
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


def shell_word(line, at):
    word, quote = "", ""
    while at < len(line) and (quote or line[at] not in WORD_END):
        char = line[at]
        if char == quote or (not quote and char in "'\""):
            quote = "" if quote else char
        elif char == "\\" and quote != "'" and at + 1 < len(line):
            at += 1
            word += line[at]
        else:
            word += char
        at += 1
    return word, at


def read_heredoc(line, at):
    strip = line.startswith("<<-", at)
    at += 3 if strip else 2
    while at < len(line) and line[at] in " \t":
        at += 1
    word, at = shell_word(line, at)
    return ([(strip, word)] if word else []), at


def skip_quoted(line, at, quote):
    while at < len(line):
        char = line[at]
        if char == quote:
            return at + 1, "", False
        if char == "\\" and quote == '"':
            at += 1
            if at == len(line):
                return at, quote, True
        at += 1
    return at, quote, False


def scan_shell_line(line, quote):
    ends, at = [], 0
    while at < len(line):
        if quote:
            at, quote, continued = skip_quoted(line, at, quote)
            if continued:
                return ends, quote, True
            continue
        char = line[at]
        if char in "'\"":
            quote = char
        elif char == "\\":
            at += 1
            if at == len(line):
                return ends, quote, True
        elif char == "#" and (at == 0 or line[at - 1] in WORD_END):
            break
        elif line.startswith("<<<", at):
            at += 2
        elif line.startswith("<<", at):
            found, at = read_heredoc(line, at)
            ends.extend(found)
            continue
        at += 1
    return ends, quote, False


def shell_complete(text):
    return subprocess.run(
        ["bash", "-n"], input=text, text=True, capture_output=True
    ).returncode == 0


def format_command(lines):
    joined = "\n".join(lines)
    return joined if len(lines) > 1 else joined.strip()


def match_heredoc_end(ends, line):
    strip, word = ends[0]
    if (line.lstrip("\t") if strip else line) == word:
        ends.pop(0)


def shell_commands(script):
    commands, pending, parts, part = [], [], [], ""
    ends, quote, continued = [], "", False
    for text in (script or "").splitlines():
        if ends and not continued:
            match_heredoc_end(ends, text)
            part += text
        elif not pending and (not text.strip()
                              or text.lstrip().startswith("#")):
            continue
        else:
            found, quote, continued = scan_shell_line(text, quote)
            ends.extend(found)
            part += text[:-1] if continued else text
        pending.append(text)
        if not (ends or quote or continued):
            parts.append(part)
            part = ""
            if shell_complete("\n".join(pending)):
                commands.append((format_command(pending), tuple(parts)))
                pending, parts = [], []
        elif not continued:
            part += "\n"
    if pending:
        commands.append((format_command(pending),
                         tuple(parts + ([part] if part else []))))
    return commands


def path_entries(repo, normalized):
    code, out = git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z",
                    "--name-only", MAIN, "--", normalized)
    return [name for name in out.split("\0") if name] if code == 0 else []


def drop_verify(repo, command, parts, added):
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
        if all(entry in added for entry in entries):
            return DroppedVerify(command, normalized, added=True)
    return None


def filter_verify(repo, raw, added):
    kept, dropped = [], []
    for item in json.loads(raw or "[]"):
        for command, parts in shell_commands(item):
            if found := drop_verify(repo, command, parts, added):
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
    verify, dropped = filter_verify(repo, ticket[2], added)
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
