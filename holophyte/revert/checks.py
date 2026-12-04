"""What a revert may undo: the merged run, its files, its dependents."""
import json
import os
import posixpath
import re
import subprocess
from collections import deque
from functools import lru_cache
from typing import NamedTuple

from holophyte.tickets.ticket_template import _verify_paths

MAIN = "origin/main"
LOCAL_MAIN = "main"
FETCH_TIMEOUT_S = 60
FILED_NOTE = re.compile(r"^filed (\S+): ")
OPEN_STATUSES = ("needs_spec", "ready", "in_flight", "blocked_on_deps",
                 "blocked_on_operator")
WORD_END = " \t\n;&|<>()"
HEREDOC_EOF = re.compile(
    r"warning: here-document at line \d+ delimited by end-of-file")
DIR_MODES = frozenset(("040000", "160000"))
MAX_SYMLINKS = 40


class Refused(Exception):
    def __init__(self, reason, paths=()):
        super().__init__(reason)
        self.paths = tuple(paths)


class DroppedVerify(NamedTuple):
    command: str
    path: str
    added: bool


class RevertDiff(NamedTuple):
    added: frozenset
    deleted: dict
    replaced: dict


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
    timeout = FETCH_TIMEOUT_S
    try:
        done = subprocess.run(["git", "fetch", "-q", "origin"], cwd=repo,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"git fetch origin did not finish in {timeout}s"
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


def revert_diff(repo, sha, parents, files):
    if not parents:
        return RevertDiff(frozenset(files), {}, {})
    raw = listed(repo, "diff", "--no-renames", "--raw", "--no-abbrev", "-z",
                 "--ignore-submodules=none", parents[0], sha)
    tokens = raw.split("\0")
    added, deleted, replaced = set(), {}, {}
    for index in range(0, len(tokens) - 1, 2):
        old_mode, new_mode, old_oid, new_oid, status = (
            tokens[index][1:].split(" "))
        path = tokens[index + 1]
        if status == "A":
            added.add(path)
        elif status == "D":
            deleted[path] = (old_mode, old_oid)
        elif status == "T" or (status == "M" and old_mode == "120000"):
            replaced[path] = (old_mode, old_oid, new_mode, new_oid, status)
    return RevertDiff(frozenset(added), deleted, replaced)


def tree_entry(repo, path):
    if not path:
        return (("040000", None)
                if git(repo, "cat-file", "-e", f"{MAIN}:")[0] == 0 else None)
    code, out = git(repo, "--literal-pathspecs", "ls-tree", "-z", MAIN, "--",
                    path)
    if code != 0 or not out:
        return None
    header, _, name = out.split("\0", 1)[0].partition("\t")
    if name != path:
        return None
    parts = header.split(" ")
    return parts[0], parts[2]


def link_target(repo, oid):
    code, out = git(repo, "cat-file", "blob", oid)
    return out if code == 0 else None


def has_deleted_child(deleted, path):
    prefix = f"{path}/"
    return any(entry.startswith(prefix) for entry in deleted)


def reverted_replaced(entry, change):
    old_mode, old_oid, new_mode, new_oid, status = change
    if status == "T" and entry[0] == new_mode:
        return old_mode, old_oid
    if status == "M" and entry == (new_mode, new_oid):
        return old_mode, old_oid
    return entry


def reverted_dir(repo, path, entry, diff):
    entries = path_entries(repo, path)
    if (any(name not in diff.added for name in entries)
            or has_deleted_child(diff.deleted, path)):
        return entry
    return diff.deleted.get(path)


def reverted_entry(repo, path, on_main, diff):
    entry = on_main(path)
    if not path:
        return entry
    if entry is None:
        return (diff.deleted[path] if path in diff.deleted else
                ("040000", None) if has_deleted_child(diff.deleted, path)
                else None)
    if entry[0] == "040000":
        return reverted_dir(repo, path, entry, diff)
    if path in diff.added:
        return (("040000", None)
                if has_deleted_child(diff.deleted, path) else None)
    change = diff.replaced.get(path)
    return reverted_replaced(entry, change) if change else entry


def report_path(candidate, pending, link_origin):
    if ".." in pending:
        return candidate
    if link_origin is not None:
        return link_origin
    rest = [part for part in pending if part != "."]
    return "/".join([candidate, *rest])


def resolve_link(read_link, oid, pending, must_be_dir, links):
    if links >= MAX_SYMLINKS:
        return None
    target = read_link(oid)
    if not target or target.startswith("/"):
        return None
    need_dir = must_be_dir or (target.endswith("/") and not pending)
    pending.extendleft(reversed([part for part in target.split("/") if part]))
    return need_dir


def missing_path(lookup, read_link, raw_path):
    if lookup("") is None:
        return "."
    if raw_path.startswith("/"):
        return raw_path
    must_be_dir = raw_path.endswith("/")
    pending = deque(part for part in raw_path.split("/") if part)
    current, links, link_origin = [], 0, None
    while pending:
        part = pending.popleft()
        if part == ".":
            continue
        if part == "..":
            if not current:
                return link_origin or posixpath.normpath(raw_path)
            current.pop()
            continue
        candidate = "/".join([*current, part])
        entry = lookup(candidate)
        if entry is None:
            return report_path(candidate, pending, link_origin)
        mode, oid = entry
        if mode == "120000":
            origin = report_path(candidate, pending, link_origin)
            next_dir = resolve_link(read_link, oid, pending, must_be_dir, links)
            if next_dir is None:
                return origin
            must_be_dir, links, link_origin = next_dir, links + 1, origin
            continue
        if (pending or must_be_dir) and mode not in DIR_MODES:
            return report_path(candidate, pending, link_origin)
        current.append(part)
    return None


def drop_verify(command, parts, on_main, on_revert, read_link):
    paths = dict.fromkeys(
        path for part in parts for path in _verify_paths(part))
    for path in paths:
        if missing := missing_path(on_main, read_link, path):
            return DroppedVerify(command, missing, added=False)
        if removed := missing_path(on_revert, read_link, path):
            return DroppedVerify(command, removed, added=True)
    return None


def filter_verify(repo, raw, diff):
    read_link = lru_cache(None)(lambda oid: link_target(repo, oid))
    on_main = lru_cache(None)(lambda path: tree_entry(repo, path))
    on_revert = lru_cache(None)(
        lambda path: reverted_entry(repo, path, on_main, diff))
    kept, dropped = [], []
    for item in json.loads(raw or "[]"):
        for command, parts in shell_commands(item):
            if found := drop_verify(command, parts, on_main, on_revert,
                                    read_link):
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
    diff = revert_diff(repo, sha, parents, files)
    verify, dropped = filter_verify(repo, ticket[2], diff)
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
