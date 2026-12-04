"""A review round's blast-radius tier: set from the diff, raised, never lowered."""
import bisect
import codecs
import fnmatch
import io
import json
import keyword
import os
import re
import subprocess
import tokenize
import unicodedata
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
OPEN_FROM_RE = re.compile(
    r"^\s*from(?:"
    r"\s*((?:\.\s*)+(?:[^\s.#]+(?:\s*\.\s*[^\s.#]+)*\s+)?)"
    r"|\s+([^\s.#]+(?:\s*\.\s*[^\s.#]+)*)\s+"
    r")import\s*(\(.*)$"
)
ASCII_MODULE_RE = re.compile(r"[A-Za-z0-9_.]+")
_PAREN_TOKEN_RE = re.compile(
    r"[ \t\f]+|#[^\n]*|\\(?:\n)?|[(),;\n]|[^ \t\f\n#(),;\\]+"
)
_LEADING_WS_RE = re.compile(r"\s*")
IMPORT_LINE = (
    b"(^(\xef\xbb\xbf)?|\r)[[:space:]]*"
    b"(import[[:space:]]|from([[:space:]]|\\.))"
)
_INTERP_START = {tok for name in ("FSTRING_START", "TSTRING_START")
                 if (tok := getattr(tokenize, name, None)) is not None}
_INTERP_END = {tok for name in ("FSTRING_END", "TSTRING_END")
               if (tok := getattr(tokenize, name, None)) is not None}
_STRING_TOKENS = {tok for name in ("STRING", "FSTRING_MIDDLE", "TSTRING_MIDDLE")
                  if (tok := getattr(tokenize, name, None)) is not None}
_OPENERS = {"(", "[", "{"}
_CLOSERS = {")", "]", "}"}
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


def _open_from_parts(line):
    if not (found := OPEN_FROM_RE.match(line)):
        return None
    return re.sub(r"\s+", "", found.group(1) or found.group(2)), found.group(3)


def _open_from_module(line):
    if not (parts := _open_from_parts(line)):
        return None
    return parts[0] if ")" not in parts[1].split("#", 1)[0] else None


def _decode_chunks(data, encoding):
    b" ".decode(encoding, "replace")
    decoder = codecs.getincrementaldecoder(encoding)("replace")
    parts = data.split(b"\n")
    chunks = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        chunks.append(parts[-1])
    last = len(chunks) - 1
    return [
        decoder.decode(chunk, final=index == last)
        .encode("utf-8", "replace").decode("utf-8")
        .replace("\x00", " ")
        for index, chunk in enumerate(chunks)
    ]


def _decode_blob(data):
    try:
        encoding, _ = tokenize.detect_encoding(iter(data.splitlines(True)).__next__)
        return _decode_chunks(data, encoding)
    except (SyntaxError, LookupError, UnicodeError, TypeError):
        return _decode_chunks(data, "utf-8-sig")


def _read_blobs(root, sha, paths):
    if not paths:
        return
    try:
        raw = subprocess.run(
            ["git", "cat-file", "--batch"], cwd=root,
            input=b"".join(os.fsencode(f"{sha}:{path}\n") for path in paths),
            capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return
    pos = 0
    for path in paths:
        if (end := raw.find(b"\n", pos)) < 0:
            break
        parts = raw[pos:end].split(b" ")
        pos = end + 1
        if len(parts) == 3 and parts[2].isdigit():
            size = int(parts[2])
            if pos + size > len(raw):
                break
            if parts[1] == b"blob":
                yield path, _decode_blob(raw[pos:pos + size])
            pos += size + 1


def _source_lines(pieces):
    lines = list(io.StringIO("".join(pieces), newline=None))
    lf_start, line_no, col, prev_cr = {}, 1, 0, False
    for lf_lineno, piece in enumerate(pieces, 1):
        lf_start[lf_lineno] = (line_no, col)
        if not piece:
            continue
        rest = piece[1:] if prev_cr and piece.startswith("\n") else piece
        breaks = rest.count("\n") + rest.count("\r") - rest.count("\r\n")
        if breaks:
            line_no += breaks
            col = len(rest) - max(rest.rfind("\n"), rest.rfind("\r")) - 1
        else:
            col += len(rest)
        prev_cr = rest.endswith("\r") if rest else False
    return lines, lf_start


def _valid_module(module):
    rest = module.lstrip(".")
    if not rest:
        return bool(module)
    return all(
        part.isidentifier() and not keyword.iskeyword(part)
        for part in rest.split(".")
    )


def _imported_names(module, names, source):
    package = _absolute(unicodedata.normalize("NFKC", module), source)
    return {package} | {
        f"{package}.{unicodedata.normalize('NFKC', name)}"
        for name in names
    }


def _imported_from(module, names_text, source):
    return _imported_names(module, _names(names_text), source)


def _is_import_ident(text):
    return text.isidentifier() and not keyword.iskeyword(text)


def _step_paren_import(state, tok, names):
    if state == "open":
        return "first" if tok == "(" else None
    if state in ("first", "comma"):
        if _is_import_ident(tok):
            names.append(tok)
            return "after_name"
        return "closed" if state == "comma" and tok == ")" else None
    if state == "alias":
        return "after_alias" if _is_import_ident(tok) else None
    if tok == ",":
        return "comma"
    if tok == ")":
        return "closed"
    if state == "after_name" and tok == "as":
        return "alias"
    return None


def _paren_line_tokens(line):
    for match in _PAREN_TOKEN_RE.finditer(line):
        tok = match.group()
        if tok[0] not in " \t\f#":
            yield tok


def _parse_paren_names(lines, lineno, first, end):
    names, state, continued = [], "open", False
    for index in range(lineno - 1, end):
        continued = False
        line = first if index == lineno - 1 else lines[index]
        for tok in _paren_line_tokens(line):
            if tok == "\\\n":
                continued = True
            elif state == "closed":
                return names if tok in ("\n", ";") else None
            elif tok != "\n":
                state = _step_paren_import(state, tok, names)
                if state is None:
                    return None
    return names if state == "closed" and not continued else None


def _statement_imports(lines, lineno, source, limit=None):
    raw_line = lines[lineno - 1]
    header = raw_line.rstrip("\n")
    parsed = _open_from_parts(header)
    if not parsed:
        return imported(header, source)
    module, tail = parsed
    if not _valid_module(module):
        return set()
    end = len(lines) if limit is None else limit
    names = _parse_paren_names(lines, lineno, raw_line[len(header) - len(tail):], end)
    if names is not None:
        return _imported_names(module, names, source)
    return _imported_from(module, tail, source)


def _fstring_quote(text):
    return text[-3:] if text[-3:] in ('"""', "'''") else text[-1]


def _fstring_head(text):
    quote = _fstring_quote(text)
    raw = "r" if "r" in text[:-len(quote)].lower() else ""
    return f"{raw}f{quote}"


def _fstring_prefix(fstrings):
    return "".join(
        f"{head} " + "".join(f"{opener} " for opener in openers)
        for head, openers in fstrings
    )


def _track_fstring(fstrings, token):
    if token.type in _INTERP_START:
        fstrings.append([_fstring_head(token.string), []])
    elif token.type in _INTERP_END and fstrings:
        fstrings.pop()
    elif fstrings and token.type == tokenize.OP:
        openers = fstrings[-1][1]
        if token.string in _OPENERS:
            openers.append(token.string)
        elif token.string in _CLOSERS and openers:
            openers.pop()
        elif (token.string == ":" and openers and openers[-1] == "{"
              and (len(openers) == 1 or openers[-2] == "{:")):
            openers[-1] = "{:"


def _unterminated_prefix(fstrings):
    while (fstrings and len(_fstring_quote(fstrings[-1][0])) != 3
           and not fstrings[-1][1]):
        fstrings.pop()
    return _fstring_prefix(fstrings)


def _file_pos(offset, col, prefix_len, rel_line, rel_col):
    index = offset + rel_line - 1
    if index == offset:
        return index, col + max(rel_col - prefix_len, 0)
    return index, max(rel_col, 0)


def _error_pos(err, offset, col, prefix_len, cursor):
    if isinstance(err, tokenize.TokenError) and len(err.args) > 1:
        rel_line, rel_col = err.args[1]
        if rel_line and rel_line > 0:
            return _file_pos(offset, col, prefix_len, rel_line, rel_col or 0)
    return max(cursor - 1, offset), col if cursor - 1 == offset else 0


def _resume_pos(lines, index, col, fstrings):
    if index >= len(lines):
        return len(lines), 0, ""
    if col >= len(lines[index]):
        return index + 1, 0, _unterminated_prefix(fstrings)
    prefix = _fstring_prefix(fstrings)
    if prefix or not col:
        return index, col, prefix
    rest = lines[index][col:]
    stripped = rest.lstrip(" \t")
    if not stripped or stripped[0] in "\r\n#":
        return index + 1, 0, ""
    return index, col + len(rest) - len(stripped), ""


def _token_error_pos(lines, offset, col, prefix_len, cursor, last_end, err, fstrings):
    msg = err.args[0] if err.args and isinstance(err.args[0], str) else ""
    if "unterminated" in msg:
        return max(cursor, offset + 1), 0, _unterminated_prefix(fstrings)
    err_index, err_col = _error_pos(err, offset, col, prefix_len, cursor)
    if "line continuation" in msg:
        pos = (last_end[1] if last_end[0] == err_index
               else (col if err_index == offset else 0))
        hit = lines[err_index].find("\\", pos) if err_index < len(lines) else -1
        if hit >= 0:
            return _resume_pos(lines, err_index, hit + 1, fstrings)
        return max(cursor, offset + 1), 0, _unterminated_prefix(fstrings)
    if fstrings and "expecting '}'" in msg:
        quote = _fstring_quote(fstrings[-1][0])
        if (err_index < len(lines) and err_col > 0
                and lines[err_index][err_col - 1:].startswith(quote)):
            fstrings.pop()
            err_col = err_col - 1 + len(quote)
        else:
            fstrings[-1][1].clear()
    return _resume_pos(lines, err_index, err_col, fstrings)


def _recover_scan(lines, offset, col, prefix_len, cursor, last_end, err, fstrings):
    if isinstance(err, IndentationError):
        target = offset + (err.lineno or 1) - 1
        return ((target, 0, "") if target > offset
                else (max(cursor, offset + 1), 0, ""))
    if cursor >= len(lines):
        return len(lines), 0, ""
    next_index, next_col, next_prefix = _token_error_pos(
        lines, offset, col, prefix_len, cursor, last_end, err, fstrings)
    if (next_index, next_col) > (offset, col):
        return next_index, next_col, next_prefix
    return max(cursor, offset + 1), 0, _unterminated_prefix(fstrings)


def _record_string(spans, offset, col, prefix_len, token):
    if token.type not in _STRING_TOKENS or token.start >= token.end:
        return
    start_idx, start_col = _file_pos(offset, col, prefix_len, *token.start)
    end_idx, end_col = _file_pos(offset, col, prefix_len, *token.end)
    start, end = (start_idx + 1, start_col), (end_idx + 1, end_col)
    if start < end:
        spans.append((start, end))


def _merge_spans(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _covered_by_string(pos, spans):
    index = bisect.bisect_right(spans, pos, key=lambda span: span[0]) - 1
    return index >= 0 and spans[index][0] <= pos < spans[index][1]


def _scan_imports(lines, offset, col, prefix, found, string_spans):
    cursor, fstrings, last_end = offset, [], (offset, col)
    prefix_len, checked_line, first_col = len(prefix), 0, -1

    def readline():
        nonlocal cursor
        if cursor >= len(lines):
            return ""
        if cursor == offset and (col or prefix):
            line = prefix + lines[cursor][col:]
        else:
            line = lines[cursor]
        cursor += 1
        return line

    try:
        for token in tokenize.generate_tokens(readline):
            last_end = _file_pos(offset, col, prefix_len, *token.end)
            _track_fstring(fstrings, token)
            _record_string(string_spans, offset, col, prefix_len, token)
            if (token.type == tokenize.NAME
                    and token.string in ("from", "import")
                    and not fstrings
                    and not ((col or prefix) and token.start[0] == 1)):
                if token.start[0] != checked_line:
                    checked_line = token.start[0]
                    first_col = _LEADING_WS_RE.match(token.line).end()
                if (token.start[1] == first_col
                        and token.line[token.end[1]:token.end[1] + 1]
                        in (" ", "\t", "\f", "\\", ".")):
                    found[offset + token.start[0]] = token.start[1]
    except (tokenize.TokenError, SyntaxError) as err:
        return _recover_scan(
            lines, offset, col, prefix_len, cursor, last_end, err, fstrings)
    return len(lines), 0, ""


def _import_lines(lines):
    found, string_spans, offset, col, prefix = {}, [], 0, 0, ""
    while offset < len(lines):
        offset, col, prefix = _scan_imports(
            lines, offset, col, prefix, found, string_spans)
    return found, string_spans


def _record_imports(found, modules, names, source):
    for module in names & modules.keys():
        if modules[module] != source:
            found[modules[module]].add(source)


def _queue_open_from(module, line, lineno, index, had_bom, source, modules,
                     targets, pending):
    names = (imported(line, source) & modules.keys()
             if index == 0 and not had_bom else set())
    if (names or not ASCII_MODULE_RE.fullmatch(module)
            or _absolute(module, source) in targets):
        fallback = pending.setdefault(source, {})
        if names:
            fallback[int(lineno)] = names


def _scan_grep_record(record, modules, targets, found, pending):
    name, _, rest = record.partition(b"\0")
    lineno, _, raw = rest.partition(b"\0")
    source = os.fsdecode(name.partition(b":")[2])
    had_bom = lineno == b"1" and raw.startswith(b"\xef\xbb\xbf")
    if had_bom:
        raw = raw.removeprefix(b"\xef\xbb\xbf")
    for index, line in enumerate(raw.decode("utf-8", "replace").split("\r")):
        if lineno.isdigit() and (module := _open_from_module(line)):
            _queue_open_from(module, line, lineno, index, had_bom, source,
                             modules, targets, pending)
        elif index == 0:
            _record_imports(found, modules, imported(line, source), source)
        elif imported(line, source) & modules.keys():
            pending.setdefault(source, {})


def _pin_revision(root, sha):
    return subprocess.run(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{sha}^{{tree}}"],
        cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def _scan_blob(source, pieces, modules, fallback, found):
    lines, lf_start = _source_lines(pieces)
    found_lines, string_spans = _import_lines(lines)
    ordered = sorted(found_lines)
    for lineno, next_lineno in zip(ordered, (*ordered[1:], len(lines) + 1)):
        line = lines[lineno - 1].rstrip("\n")
        names = (_statement_imports(lines, lineno, source, next_lineno - 1)
                 if _open_from_module(line) else imported(line, source))
        _record_imports(found, modules, names, source)
    if not fallback:
        return
    covered = _merge_spans(string_spans)
    for lf_lineno, names in fallback.items():
        pos = lf_start.get(lf_lineno)
        if (pos is None
                or not (pos[1] <= found_lines.get(pos[0], -1)
                        or _covered_by_string(pos, covered))):
            _record_imports(found, modules, names, source)


def importers(root, sha, modules):
    rev = _pin_revision(root, sha)
    run = subprocess.run(
        ["git", "grep", "-z", "-n", "-I", "-E", "-e", IMPORT_LINE, rev, "--", "*.py"],
        cwd=root, capture_output=True)
    if run.returncode not in (0, 1):
        raise subprocess.CalledProcessError(run.returncode, run.args,
                                            run.stdout, run.stderr)
    found = {path: set() for path in modules.values()}
    targets = modules.keys() | {name.rpartition(".")[0]
                                for name in modules if "." in name}
    pending = {}
    for record in run.stdout.split(b"\n"):
        _scan_grep_record(record, modules, targets, found, pending)
    seen = set()
    for source, pieces in _read_blobs(root, rev, pending):
        seen.add(source)
        _scan_blob(source, pieces, modules, pending[source], found)
    for source, fallback in pending.items():
        if source not in seen:
            for names in fallback.values():
                _record_imports(found, modules, names, source)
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
