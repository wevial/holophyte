"""A review round's blast-radius tier: set from the diff, raised, never lowered."""
import fnmatch
import io
import json
import os
import re
import subprocess
import tokenize
from dataclasses import dataclass

import store
from holophyte.config.review_settings import review_config
from holophyte.review.briefs import _changed_files
from holophyte.tickets import ticket_template

BASE_HIGH_PATHS = (
    ".github/workflows/*", ".github/actions/*", ".gitlab-ci.yml", ".circleci/*",
    "Jenkinsfile",
    "Dockerfile", "*.Dockerfile", "docker-compose*.yml", "deploy/*", "*/deploy/*",
    "wrangler.toml", "wrangler.json", "wrangler.jsonc", "vercel.json",
    "netlify.toml", "fly.toml", "*.tf", "CODEOWNERS", ".github/dependabot.yml",
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lock", "bun.lockb", "pyproject.toml", "requirements*.txt",
    "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock", "go.mod", "go.sum",
    "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock",
    "migrations/*", "*/migrations/*", "migrate/*", "*/migrate/*", "alembic/*",
    "*/alembic/*",
)
TIERS = ("low", "medium", "high")
UNCOUNTED_PREFIXES = ("tests/", "test/", "docs/")
DECLARED_RE = re.compile(
    r"^[ \t>*`_-]*BLAST RADIUS:[*`_ \t]*(high|medium|low)(?![\w|])[*`_ \t]*"
    r"(?:[—–:-]+[ \t]*)?(.*?)[*`_ \t]*$", re.IGNORECASE | re.MULTILINE)
IMPORT_RE = re.compile(r"^\s*import\s+(.+)$")
FROM_RE = re.compile(r"^\s*from\s+([\w.]+)\s+import\s+(.+)$")
OPEN_FROM_RE = re.compile(r"^\s*from\s+([\w.]+)\s+import\s*(\(.*)$")
IMPORT_LINE = r"^[[:space:]]*(import|from)[[:space:]]"
BRIEF = ("\n\nInclude in your reply, before any closing line asked for "
         "below, one line naming the riskiest thing the change touches:\n"
         "BLAST RADIUS: high|medium|low — reason")


@dataclass(frozen=True)
class Assessment:
    tier: str
    reasons: list
    gated: list


def matching(path, patterns):
    name = path.rsplit("/", 1)[-1]
    return next((pattern for pattern in patterns
                 if fnmatch.fnmatchcase(path, pattern)
                 or ("/" not in pattern and fnmatch.fnmatchcase(name, pattern))),
                None)


def high_path(project, path):
    return matching(path, (*BASE_HIGH_PATHS, *review_config(project).high_paths))


def module_name(path):
    parts = path.removesuffix(".py").split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def package_dirs(root, sha):
    tree = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", sha],
                          cwd=root, capture_output=True, check=True).stdout
    return {os.fsdecode(path).rpartition("/")[0] for path in tree.split(b"\0")
            if path.rpartition(b"/")[2] == b"__init__.py"}


def module_names(path, packages):
    parts = path.split("/")
    top = len(parts) - 1
    while top > 0 and "/".join(parts[:top]) in packages:
        top -= 1
    if top == len(parts) - 1:
        return {module_name(path)}
    return {module_name(path), module_name("/".join(parts[top:]))}


def _names(text):
    text = text.split("#", 1)[0].replace("(", " ").replace(")", " ")
    return {part.split()[0] for part in text.replace("\\", " ").split(",")
            if part.split()}


def _absolute(name, source):
    level = len(name) - len(name.lstrip("."))
    if not level:
        return name
    package = module_name(source).split(".")
    if not source.endswith("/__init__.py") and source != "__init__.py":
        package = package[:-1]
    base = package[:max(0, len(package) - level + 1)]
    return ".".join([*base, name[level:]] if name[level:] else base)


def imported(line, source):
    found = FROM_RE.match(line)
    if found:
        package = _absolute(found.group(1), source)
        return {package} | {f"{package}.{name}" for name in _names(found.group(2))}
    found = IMPORT_RE.match(line)
    return _names(found.group(1)) if found else set()


def _open_from_package(line, source):
    if not (found := OPEN_FROM_RE.match(line)):
        return None
    head = found.group(2).split("#", 1)[0]
    return _absolute(found.group(1), source) if ")" not in head else None


def _decode_blob(data):
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding, "replace")
    except (SyntaxError, LookupError, UnicodeError):
        return data.decode("utf-8", "replace")


def _read_blobs(root, sha, paths):
    if not paths:
        return
    raw = subprocess.run(
        ["git", "cat-file", "--batch"], cwd=root,
        input="".join(f"{sha}:{path}\n" for path in paths).encode(),
        capture_output=True, check=True).stdout
    pos = 0
    for path in paths:
        if (end := raw.find(b"\n", pos)) < 0:
            break
        parts = raw[pos:end].split(b" ")
        pos = end + 1
        if len(parts) == 3 and parts[2].isdigit():
            size = int(parts[2])
            if parts[1] == b"blob":
                yield path, _decode_blob(raw[pos:pos + size])
            pos += size + 1


def _statement(lines, lineno):
    parts = []
    for raw in lines[lineno - 1:]:
        before, close, _ = raw.split("#", 1)[0].partition(")")
        parts.append(before + close)
        if close:
            break
    return " ".join(parts).replace("(", " (", 1)


def _from_lines(text, candidates):
    lines, scanned = set(), 0
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            scanned = max(scanned, token.end[0])
            if (token.type == tokenize.NAME and token.string == "from"
                    and not token.line[:token.start[1]].strip()):
                lines.add(token.start[0])
    except (tokenize.TokenError, SyntaxError):
        lines.update(lineno for lineno in candidates if lineno > scanned)
    return lines.intersection(candidates)


def _record_imports(found, modules, names, source):
    for module in names & modules.keys():
        if modules[module] != source:
            found[modules[module]].add(source)


def importers(root, sha, modules):
    run = subprocess.run(
        ["git", "grep", "-z", "-n", "-I", "-E", "-e", IMPORT_LINE, sha, "--", "*.py"],
        cwd=root, capture_output=True, text=True, errors="replace")
    if run.returncode not in (0, 1):
        raise subprocess.CalledProcessError(run.returncode, run.args,
                                            run.stdout, run.stderr)
    found = {path: set() for path in modules.values()}
    targets = modules.keys() | {name.rpartition(".")[0]
                                for name in modules if "." in name}
    pending = {}
    for record in run.stdout.split("\n"):
        name, _, rest = record.partition("\0")
        lineno, _, line = rest.partition("\0")
        source = name.partition(":")[2]
        if lineno.isdigit() and (package := _open_from_package(line, source)):
            if package in targets:
                pending.setdefault(source, []).append(int(lineno))
        else:
            _record_imports(found, modules, imported(line, source), source)
    for source, text in _read_blobs(root, sha, pending):
        lines = text.split("\n")
        for lineno in _from_lines(text, pending[source]):
            _record_imports(found, modules,
                            imported(_statement(lines, lineno), source), source)
    return found


def segments(paths):
    return sorted({path.split("/", 1)[0] if "/" in path else "." for path in paths
                   if not path.startswith(UNCOUNTED_PREFIXES)
                   and not path.endswith(".md")})


def _medium_reasons(root, sha, paths, config):
    reasons = [f"medium path: {path} matches {pattern}" for path in paths
               if (pattern := matching(path, config.medium_paths))]
    sources = [path for path in paths if path.endswith(".py")]
    if config.fan_in and sources:
        packages = package_dirs(root, sha)
        modules = {name: path for path in sources
                   for name in module_names(path, packages)}
        for path, files in importers(root, sha, modules).items():
            if (count := len(files)) >= config.fan_in:
                reasons.append(f"fan-in: {path} has {count} importers "
                               f"(threshold {config.fan_in})")
    spanned = segments(paths)
    if config.packages and len(spanned) >= config.packages:
        reasons.append(f"packages: the change spans {len(spanned)} top-level "
                       f"paths ({', '.join(spanned)})")
    return reasons


def diff_tier(root, base, sha, config):
    paths = sorted(_changed_files(root, base, sha))
    reasons, gated = [], set()
    for source, patterns in (("base path", BASE_HIGH_PATHS),
                             ("project path", config.high_paths)):
        for path in paths:
            pattern = matching(path, patterns)
            if pattern:
                reasons.append(f"{source}: {path} matches {pattern}")
                gated.add(path)
    if reasons:
        return "high", reasons, sorted(gated)
    reasons = _medium_reasons(root, sha, paths, config)
    return ("medium" if reasons else "low"), reasons, []


def assess(root, base, sha, config, ticket="", declared=None, earlier=None):
    tier, reasons, gated = diff_tier(root, base, sha, config)
    raised = []
    field = (ticket_template.parse(ticket).blast_radius or "").lower()
    if field in ticket_template.BLAST_RADIUS_VALUES:
        raised.append((field, f"ticket: **Blast radius:** {field}"))
    if declared:
        raised.append((declared["tier"], f"implementer: {declared['tier']} — "
                                         f"{declared['reason']}"))
    if earlier:
        raised.append((earlier["tier"], f"earlier round: round "
                                        f"{earlier['round']} was {earlier['tier']}"))
    top = max([tier, *(level for level, _ in raised)], key=TIERS.index)
    kept = (reasons if tier == top else []) + [
        reason for level, reason in raised if level == top]
    return Assessment(top, kept, gated)


def declared(reply):
    found = DECLARED_RE.findall(str(reply or ""))
    if not found:
        return None
    tier, reason = found[-1]
    return {"tier": tier.lower(), "reason": reason}


def record_declared(conn, run_id, reply):
    found = declared(reply)
    if found is None or conn is None or run_id is None:
        return
    store.record_event(conn, run_id, "blast_radius_declared",
                       f"implementer declared blast radius {found['tier']}",
                       level="detail", payload=json.dumps(found))


def continued_runs(conn, run_id):
    runs = [run_id]
    while row := conn.execute(
            "SELECT old.id FROM runs old JOIN runs current"
            " ON old.ticketId = current.ticketId WHERE current.id = ?"
            " AND old.attempt < current.attempt AND old.outcome = 'paused'"
            " AND old.resumePhase IN ('working', 'verifying', 'reviewing',"
            " 'addressing')"
            " AND old.attempt = (SELECT MAX(attempt) FROM runs WHERE"
            " ticketId = current.ticketId AND attempt < current.attempt)",
            (runs[-1],)).fetchone():
        runs.append(row[0])
    return runs[::-1]


def _newest(conn, run_id, kind, before=None):
    payloads = [json.loads(payload) for run in continued_runs(conn, run_id)
                for (payload,) in conn.execute(
                    "SELECT payload FROM runEvents WHERE runId = ? AND kind = ?"
                    " ORDER BY seq", (run, kind))]
    if before is not None:
        payloads = [payload for payload in payloads if payload["round"] < before]
    return payloads[-1] if payloads else None


def record_tier(project, conn, run_id, root, base, sha, ticket, rnd):
    if conn is None or run_id is None:
        return
    found = assess(root, base, sha, review_config(project), ticket,
                   declared=_newest(conn, run_id, "blast_radius_declared"),
                   earlier=_newest(conn, run_id, "blast_radius", before=rnd))
    store.record_event(conn, run_id, "blast_radius",
                       f"round {rnd} blast radius: {found.tier}", level="detail",
                       payload=json.dumps({"round": rnd, "sha": sha,
                                           "tier": found.tier,
                                           "reasons": found.reasons,
                                           "gated": found.gated}))
