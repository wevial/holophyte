"""Go subtest protection for the retire pass."""
import re

from holophyte.review.criterion_ids import numbered
from holophyte.review.reply_parsing import (
    _GO_NAMES,
    _GO_TOKEN,
    _scan_go_subtest,
)

_BRACKETS = {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}
_CRITERION_GO_START = re.compile(r"(?<![\w/.-])Test\w*/")
_GO_TRAILING_PUNCT = ".,;:!?)]}'\"*`/"
_GO_ESC = re.compile(
    r"\\(?:([abfnrtv\\\"])|x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})"
    r"|U([0-9a-fA-F]{8})|([0-7]{3}))")
_GO_SIMPLE_ESC = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r",
                  "t": "\t", "v": "\v", "\\": "\\", '"': '"'}
_GO_FUNC = re.compile(
    r"\bfunc(?:\s*(?P<recv>\([^)]*\))\s+|\s+)(?P<name>[A-Za-z_]\w*)"
    r"\s*(?P<open>[\[(])"
    r"|" + _GO_TOKEN.pattern, re.S)
_GO_RECV = re.compile(
    r"^\(\s*(?:(?P<var>[A-Za-z_]\w*)\s+)?\*?\s*(?P<type>[A-Za-z_]\w*)"
    r"(?:\[[^\]]*\])?\s*\)$")
_GO_RUN = re.compile(
    r"(?P<dot>\.)Run\s*\((?:\s*\"(?P<lit>(?:[^\"\\\n]|\\.)*)\")?"
    r"|" + _GO_TOKEN.pattern, re.S)
_GO_REF = re.compile(r"(?P<dot>\.)?(?P<name>[A-Za-z_]\w*)")
_GO_VAR_DECL = re.compile(
    r"\b(?:var\s+(?P<vname>[A-Za-z_]\w*)\s+(?:\*|\[\])*\s*(?P<vtype>[A-Za-z_]\w*)"
    r"|(?P<lhs>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*"
    r"(?P<op>:=|(?<![=!<>])=(?!=))\s*(?P<rhs>[^\n;]+))")


def go_key(part):
    return re.sub(r"\s", "_", part)


def go_unescape(raw):
    def repl(match):
        if match[1] is not None:
            ch = _GO_SIMPLE_ESC[match[1]]
        else:
            code = int(match[2] or match[3] or match[4] or match[5],
                       8 if match[5] else 16)
            ch = chr(code) if code <= 0x10FFFF else ""
        return ch if ch and (ch.isprintable() or ch.isspace()) else match[0]
    return _GO_ESC.sub(repl, raw)


def criterion_go_tests(conn, run_id, criteria):
    return [group for _, text in numbered(conn, run_id, criteria)
            for group in _criterion_go_mentions(text)]


def protect_go_subtests(wt, sha, by_file, reasons, cited_go, held_go,
                        criterion_targets, read_tree):
    for path, items in by_file.items():
        _, text = read_tree(wt, sha, path)
        go_paths = _go_paths(text)
        matched = _matched_go_criteria(text, go_paths, criterion_targets)
        parents = (
            {(target, tuple(target.split("/")))
             for target in cited_go.get(path, ())}
            | {("/".join(p or "*" for p in pat), pat)
               for name in held_go.get(path, ())
               for pat, rooted in go_paths.get(name, ()) if rooted})
        for test, name in items:
            if why := _go_subtest_reason(go_paths.get(name, ()), matched,
                                         parents):
                reasons[test] = why


def _closing(text, i, bound, skipped, deltas=_BRACKETS):
    depth = 0
    while 0 <= i < bound:
        skip = skipped.match(text, i)
        if skip:
            i = skip.end()
            continue
        depth += deltas.get(text[i], 0)
        if depth == 0:
            return i
        i += 1
    return None


def _go_body_open(text, paren):
    end = _closing(text, paren, len(text), _GO_TOKEN)
    if end is None:
        return -1
    i, depth = end + 1, 0
    while i < len(text):
        skip = _GO_TOKEN.match(text, i)
        if skip:
            i = skip.end()
            continue
        char = text[i]
        if depth == 0 and char in "{\n":
            return i if char == "{" else -1
        depth += {"(": 1, ")": -1}.get(char, 0)
        i += 1
    return -1


def _pat_exact(pat, tgt, *, multi=True):
    if not pat:
        return not tgt
    if pat[0] is not None:
        return (bool(tgt) and tgt[0] == pat[0]
                and _pat_exact(pat[1:], tgt[1:], multi=multi))
    if not multi:
        return bool(tgt) and _pat_exact(pat[1:], tgt[1:], multi=False)
    return any(_pat_exact(pat[1:], tgt[k:], multi=True)
               for k in range(1, len(tgt) + 1))


def _pat_prefix_matches(pat, tgt, k):
    return _pat_exact(pat[:k], tgt, multi=pat[k - 1] is not None)


def _resolves_go_target(text, all_entries, target):
    tgt = tuple(target.split("/"))
    return (any(rooted and pat[k - 1] is not None and _pat_exact(pat[:k], tgt)
                for pat, rooted in all_entries
                for k in range(1, len(pat) + 1))
            or _scan_go_subtest(text, target) is None)


def _matched_go_criteria(text, go_paths, target_groups):
    all_entries = {entry for entries in go_paths.values() for entry in entries}
    matched = set()
    for group in target_groups:
        found = next((target for target in group
                      if _resolves_go_target(text, all_entries, target)), None)
        if found is not None:
            matched.add(tuple(found.split("/")))
    return matched


def _matches_go_criterion(pat, rooted, tgt):
    if not rooted:
        return len(tgt) > 1 and any(
            _pat_exact(pat, tgt[i:j])
            for i in range(1, len(tgt)) for j in range(i + 1, len(tgt) + 1))
    return (any(_pat_prefix_matches(pat, tgt, k)
                for k in range(1, len(pat) + 1))
            or any(_pat_exact(pat, tgt[:k], multi=pat[-1] is not None)
                   for k in range(1, len(tgt))))


def _go_subtest_reason(entries, matched, parents):
    if any(_matches_go_criterion(pat, rooted, tgt)
           for pat, rooted in entries for tgt in matched):
        return "named by a claimed criterion"
    for label, parent in sorted(parents):
        if any(rooted and any(_pat_prefix_matches(pat, parent, k)
                              for k in range(1, len(pat)))
               for pat, rooted in entries):
            return f"subtest of protected {label}"
    return None


def _criterion_go_mentions(text):
    starts = [match.start() for match in _CRITERION_GO_START.finditer(text)]
    groups = []
    for index, start in enumerate(starts):
        end = _go_mention_end(text, start)
        raws = [raw for raw in (
            _quoted_go_mention(text, start),
            text[start:end],
            text[start:starts[index + 1]]
            if index + 1 < len(starts) and starts[index + 1] < end else None,
        ) if raw]
        group = tuple(dict.fromkeys(
            target for raw in raws for target in _trimmed_go_targets(raw)))
        if group:
            groups.append(group)
    return groups


def _go_mention_end(text, start):
    match = re.search(r"\s", text[start:])
    return start + match.start() if match else len(text)


def _quoted_go_mention(text, start):
    if start == 0 or text[start - 1] not in "`\"'":
        return None
    quote = text[start - 1]
    if quote == '"':
        match = re.match(r'(?:[^"\\\n]|\\.)*"', text[start:])
        return re.sub(r'\\(["\\])', r'\1', match[0][:-1]) if match else None
    close = text.find(quote, start)
    return None if close == -1 or "\n" in text[start:close] else text[start:close]


def _trimmed_go_targets(raw):
    targets, current = [], go_key(raw)
    while "/" in current:
        if current.partition("/")[2]:
            targets.append(current)
        if current[-1] not in _GO_TRAILING_PUNCT:
            break
        current = current[:-1]
    return targets


def _go_segments(raw):
    return tuple(go_key(go_unescape(raw)).split("/"))


def _mask_go(text):
    return _GO_TOKEN.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _split_top(text, sep):
    parts, start, depth = [], 0, 0
    for i, ch in enumerate(text):
        depth += _BRACKETS.get(ch, 0)
        if depth == 0 and ch == sep:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _closing_masked(masked, open_pos):
    depth = 0
    for i in range(open_pos, len(masked)):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0:
            return i
    return -1


def _matching_open(masked, close_pos):
    depth = 0
    for i in range(close_pos, -1, -1):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0:
            return i
    return -1


def _go_paths(text):
    masked = _mask_go(text)
    funcs = _go_functions(text)
    free_funcs, methods, mtypes, returns, recvs = _go_func_index(masked, funcs)
    top = _go_top_masked(masked, funcs)
    pkg_fields = _go_struct_fields(top, mtypes)
    pkg_vars = _go_var_types(top, _go_var_block_types(top, mtypes),
                             pkg_fields, returns, mtypes)[0]
    pkg_callees = _go_pkg_var_callees(
        top, free_funcs, methods, (pkg_vars, pkg_fields, returns, mtypes))
    subtests, edges = [], []
    for i, (_, _, paren, params_end, body_open, body_end) in enumerate(funcs):
        env, shadowed = _go_func_env(
            masked, recvs[i], paren, params_end, body_open, body_end,
            pkg_vars, pkg_fields, returns, mtypes)
        subs = _go_body_subtests(text, masked, body_open, body_end, env, methods)
        subtests.append(subs)
        edges.append(_go_body_calls(masked, body_open, body_end, subs,
                                    free_funcs, methods, env, shadowed,
                                    pkg_callees, i))
    paths, reached = {}, set()
    for i, (name, recv, _, _, _, _) in enumerate(funcs):
        if recv is None and name.startswith("Test"):
            _add_go_path(paths, name, ((go_key(name),), True))
            _walk_go_paths(i, (go_key(name),), {i}, set(), subtests, edges,
                           paths, reached)
    for i, items in enumerate(subtests):
        if i not in reached:
            for name, rel, _, _, _ in items:
                if name is not None:
                    _add_go_path(paths, name, (rel, False))
    _add_orphan_go_runs(text, funcs, paths)
    return paths


def _go_func_index(masked, funcs):
    free_funcs, methods, returns, mtypes, recvs = {}, {}, {}, set(), []
    for i, (name, recv, _, _, _, _) in enumerate(funcs):
        rm = _GO_RECV.match(recv) if recv else None
        rvar, rtype = (rm["var"], rm["type"]) if rm else (None, None)
        recvs.append((rvar, rtype))
        if rtype:
            methods[(rtype, name)] = i
            mtypes.add(rtype)
        elif recv is None:
            free_funcs[name] = i
    for i, (name, _, _, params_end, body_open, _) in enumerate(funcs):
        if ret := _go_return_type(masked[params_end + 1:body_open], mtypes):
            returns[(recvs[i][1], name)] = ret
    return free_funcs, methods, mtypes, returns, recvs


def _go_return_type(ret_text, mtypes):
    part = ret_text.strip()
    if part.startswith("(") and part.endswith(")"):
        part = part[1:-1].split(",", 1)[0].strip()
    tokens = re.findall(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?",
                        re.sub(r"\[[^\]]*\]", "", part))
    return tokens[-1] if tokens and tokens[-1] in mtypes else None


def _go_top_masked(masked, funcs):
    parts, pos = [], 0
    for _, _, _, _, body_open, body_end in funcs:
        parts.append(masked[pos:body_open + 1])
        parts.append(re.sub(r"[^\n]", " ", masked[body_open + 1:body_end]))
        pos = body_end
    parts.append(masked[pos:])
    return "".join(parts)


def _go_func_env(masked, recv, paren, params_end, body_open, body_end,
                 pkg_vars, pkg_fields, returns, mtypes):
    base_vars = dict(pkg_vars)
    shadowed = set()
    rvar, rtype = recv
    if rvar and rvar != "_":
        base_vars[rvar] = rtype
        shadowed.add(rvar)
    for name, typ in _go_param_types(masked[paren + 1:params_end], mtypes).items():
        base_vars[name] = typ
        shadowed.add(name)
    body = masked[body_open + 1:body_end]
    fields = {**pkg_fields, **_go_struct_fields(body, mtypes)}
    base_vars.update(_go_var_block_types(body, mtypes))
    var_types, local_shadowed = _go_var_types(body, base_vars, fields, returns,
                                              mtypes)
    return (var_types, fields, returns, mtypes), shadowed | local_shadowed


def _go_param_types(params_text, mtypes):
    types, pending = {}, []
    for part in _split_top(params_text, ","):
        part = re.sub(r"\[[^\]]*\]", "", part).strip()
        if not part:
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", part):
            pending.append(part)
            continue
        match = re.match(r"^(?P<name>[A-Za-z_]\w*)\s+(?P<typ>.+)$", part)
        if not match:
            pending.clear()
            continue
        tmatch = re.fullmatch(r"(?:\*|\[\]|\.\.\.)*\s*([A-Za-z_]\w*)",
                              match["typ"].strip())
        resolved = tmatch[1] if tmatch and tmatch[1] in mtypes else None
        for name in (*pending, match["name"]):
            if name != "_":
                types[name] = resolved
        pending.clear()
    return types


def _go_struct_fields(masked, mtypes):
    if not mtypes:
        return {}
    fields = {}
    for match in re.finditer(r"\bstruct\s*\{", masked):
        end = _closing_masked(masked, match.end() - 1)
        if end < 0:
            continue
        for fm in re.finditer(
                r"\b([A-Za-z_]\w*)\s+(?:\*|\[\])*\s*([A-Za-z_]\w*)\b",
                masked[match.end():end]):
            if fm[2] in mtypes:
                fields[fm[1]] = fm[2]
    return fields


def _go_var_block_types(masked, mtypes):
    if not mtypes:
        return {}
    found = {}
    for match in re.finditer(r"\bvar\s*\(", masked):
        end = _closing_masked(masked, match.end() - 1)
        if end < 0:
            continue
        for vm in re.finditer(
                r"(?m)^[ \t]*([A-Za-z_]\w*)[ \t]+(?:\*|\[\])*\s*([A-Za-z_]\w*)\b",
                masked[match.end():end]):
            if vm[2] in mtypes:
                found[vm[1]] = vm[2]
    return found


def _go_var_types(masked, base_vars, field_types, returns, mtypes):
    var_types, shadowed = dict(base_vars), set()
    for match in _GO_VAR_DECL.finditer(masked):
        if match["vname"] is not None:
            if match["vname"] != "_":
                shadowed.add(match["vname"])
                var_types[match["vname"]] = (
                    match["vtype"] if match["vtype"] in mtypes else None)
        else:
            _bind_go_assign(match, var_types, shadowed, field_types, returns,
                            mtypes)
    return var_types, shadowed


def _bind_go_assign(match, var_types, shadowed, field_types, returns, mtypes):
    names = [n.strip() for n in match["lhs"].split(",")]
    rhs = match["rhs"].strip()
    inferred = (_infer_go_expr(rhs, var_types, field_types, returns, mtypes)
                if mtypes else None)
    target = names[1] if rhs.startswith("range ") and len(names) > 1 else names[0]
    if match["op"] == ":=":
        for name in names:
            if name != "_":
                shadowed.add(name)
                var_types[name] = inferred if name == target else None
    elif target != "_" and inferred is not None:
        var_types[target] = inferred


def _infer_go_expr(rhs, var_types, field_types, returns, mtypes):
    if rhs.startswith("range "):
        rhs = rhs[6:].strip()
        if match := re.match(r"^(?:\[\d*\]|map\[[^\]]+\])\*?([A-Za-z_]\w*)\b",
                             rhs):
            return match[1] if match[1] in mtypes else None
        rhs = rhs.split("{", 1)[0].strip()
    for pattern in (
            r"^(?:\[\d*\]|map\[[^\]]+\])\*?([A-Za-z_]\w*)\b",
            r"^\(?&?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\{",
            r"^new\(\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)",
            r"\.\(\s*\*?([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)"):
        if match := re.search(pattern, rhs):
            return match[1] if match[1] in mtypes else None
    if match := re.match(
            r"^(?:(?P<recv>[A-Za-z_]\w*)\.)?(?P<fn>[A-Za-z_]\w*)"
            r"(?:\[[^\]]*\])?\s*\(", rhs):
        rtype = var_types.get(match["recv"]) if match["recv"] else None
        return returns.get((rtype, match["fn"]))
    if match := re.match(
            r"^[&*]?\s*(?:(?P<recv>[A-Za-z_]\w*)\.)?(?P<v>[A-Za-z_]\w*)\s*$",
            rhs):
        return (field_types.get(match["v"]) if match["recv"]
                else var_types.get(match["v"]))
    return None


def _go_pkg_var_callees(top, free_funcs, methods, env):
    callees = {}
    for match in re.finditer(
            r"(?m)(?:\bvar[ \t]+|^[ \t]+)([A-Za-z_]\w*)(?:[ \t]+[^=\n]+)?[ \t]*=(?!=)",
            top):
        end = _go_stmt_end(top, match.end())
        found = []
        for ref in _GO_REF.finditer(top, match.end(), end):
            targets, _ = _go_ref_targets(top, ref, free_funcs, methods, env,
                                         (), {})
            found.extend(targets)
        if found:
            callees[match[1]] = tuple(dict.fromkeys(found))
    return callees


def _go_stmt_end(masked, start):
    depth = 0
    for i in range(start, len(masked)):
        depth += _BRACKETS.get(masked[i], 0)
        if depth < 0 or (depth == 0 and masked[i] in ";\n"):
            return i
    return len(masked)


def _go_functions(text):
    funcs, prev_end = [], 0
    for match in _GO_FUNC.finditer(text):
        name = match.group("name")
        if name is None or name == "func" or match.start() < prev_end:
            continue
        paren = _go_params_open(text, match.end() - 1, match.group("open"))
        params_end = (_closing(text, paren, len(text), _GO_TOKEN)
                      if paren >= 0 else None)
        body_open = _go_body_open(text, paren) if params_end is not None else -1
        body_end = (_closing(text, body_open, len(text), _GO_TOKEN,
                             {"{": 1, "}": -1})
                    if body_open >= 0 else None)
        if body_end is not None:
            funcs.append((name, match.group("recv"), paren, params_end,
                          body_open, body_end))
            prev_end = body_end + 1
    return funcs


def _go_params_open(text, pos, opener):
    if opener == "(":
        return pos
    end = _closing(text, pos, len(text), _GO_TOKEN, {"[": 1, "]": -1})
    if end is None:
        return -1
    i = end + 1
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i if i < len(text) and text[i] == "(" else -1


def _go_body_subtests(text, masked, start, end, env, methods):
    subtests, stack = [], []
    for match in _GO_RUN.finditer(text, start, end):
        if match.group("dot") is None:
            continue
        lit = match.group("lit")
        open_p = text.find("(", match.start())
        run_end = _closing_masked(masked, open_p)
        run_end = None if run_end < 0 or run_end > end else run_end
        if lit is None and not _is_computed_go_run(
                masked, match.start(), open_p, run_end, env, methods):
            continue
        while stack and stack[-1][1] <= match.start():
            stack.pop()
        segs = (None,) if lit is None else _go_segments(lit)
        rel = tuple(seg for parent, _ in stack for seg in parent) + segs
        indirect = (lit is None or (run_end is not None and _is_indirect_run(
            masked, open_p, run_end)))
        subtests.append((lit, rel, match.start(),
                         match.start() if run_end is None else run_end,
                         indirect))
        if run_end is not None:
            stack.append((segs, run_end))
    return subtests


def _go_run_args(masked, open_p, run_end):
    return [part.strip() for part in _split_top(masked[open_p + 1:run_end], ",")
            if part.strip()]


def _is_computed_go_run(masked, dot_pos, open_p, run_end, env, methods):
    if run_end is None or len(_go_run_args(masked, open_p, run_end)) != 2:
        return False
    return (_go_recv_type(masked, dot_pos, *env), "Run") not in methods


def _is_indirect_run(masked, open_p, run_end):
    args = _go_run_args(masked, open_p, run_end)
    return len(args) == 2 and not re.match(r"func\s*\(", args[1])


def _go_body_calls(masked, start, end, subtests, free_funcs, methods, env,
                   shadowed, pkg_callees, self_idx):
    edges = []
    indirect = list(dict.fromkeys(rel for _, rel, _, _, ind in subtests if ind))
    for match in _GO_REF.finditer(masked, start + 1, end):
        targets, is_call = _go_ref_targets(
            masked, match, free_funcs, methods, env, shadowed, pkg_callees)
        if not targets:
            continue
        prefix = next((rel for _, rel, a, b, _ in reversed(subtests)
                       if a <= match.start() <= b), ())
        prefixes = (prefix,) if is_call or prefix else ((), *indirect)
        edges.extend((p, idx) for p in prefixes for idx in targets
                     if idx != self_idx)
    return list(dict.fromkeys(edges))


def _go_ref_targets(masked, match, free_funcs, methods, env, shadowed,
                    pkg_callees):
    name = match.group("name")
    is_call = _after_call_open(masked, match.end())
    if match.group("dot") is not None:
        if not methods or (not is_call and not _after_value_end(masked, match.end())):
            return (), False
        idx = methods.get((_go_recv_type(masked, match.start(), *env), name))
        return ((idx,), is_call) if idx is not None else ((), False)
    if name in shadowed:
        return (), False
    if name in free_funcs and (is_call or _is_go_value_ref(
            masked, match.start(), match.end())):
        return (free_funcs[name],), is_call
    if name in pkg_callees and not _after_colon(masked, match.end()):
        return pkg_callees[name], False
    return (), False


def _after_call_open(masked, pos):
    j = pos
    while j < len(masked) and masked[j] in " \t\r\n":
        j += 1
    if j < len(masked) and masked[j] == "[":
        close = _closing_masked(masked, j)
        if close < 0:
            return False
        j = close + 1
        while j < len(masked) and masked[j] in " \t\r\n":
            j += 1
    return j < len(masked) and masked[j] == "("


def _after_value_end(masked, pos):
    j = pos
    while j < len(masked) and masked[j] in " \t":
        j += 1
    return j >= len(masked) or masked[j] in ",)};\n\r"


def _after_colon(masked, pos):
    j = pos
    while j < len(masked) and masked[j] in " \t":
        j += 1
    return j < len(masked) and masked[j] == ":"


def _is_go_value_ref(masked, start, end):
    if not _after_value_end(masked, end):
        return False
    i = start - 1
    while i >= 0 and masked[i] in " \t\r\n":
        i -= 1
    if i < 0:
        return False
    if masked[i] in "(,{:=":
        return True
    k = i
    while k >= 0 and (masked[k].isalnum() or masked[k] == "_"):
        k -= 1
    return masked[k + 1:i + 1] == "return"


def _go_recv_type(masked, end_pos, var_types, field_types, returns, mtypes):
    i = end_pos - 1
    while i >= 0 and masked[i] in " \t\r\n":
        i -= 1
    if i < 0:
        return None
    if masked[i] == ")":
        open_p = _matching_open(masked, i)
        return (_go_paren_recv(masked, open_p, i, var_types, field_types,
                               returns, mtypes) if open_p >= 0 else None)
    if masked[i] == "}":
        open_b = _matching_open(masked, i)
        return _go_type_before(masked, open_b, mtypes) if open_b >= 0 else None
    if masked[i] == "]":
        open_s = _matching_open(masked, i)
        return (_go_recv_type(masked, open_s, var_types, field_types,
                              returns, mtypes) if open_s >= 0 else None)
    return _go_ident_recv(masked, i, var_types, field_types)


def _go_paren_recv(masked, open_p, close_p, var_types, field_types, returns,
                   mtypes):
    j = _skip_ws_and_brackets_back(masked, open_p - 1)
    if j >= 0 and (masked[j].isalnum() or masked[j] == "_"):
        k = j
        while k >= 0 and (masked[k].isalnum() or masked[k] == "_"):
            k -= 1
        fn = masked[k + 1:j + 1]
        if fn == "new":
            inner = re.sub(r"\[[^\]]*\]", "", masked[open_p + 1:close_p]).strip()
            return inner if inner in mtypes else None
        prev = _skip_ws_back(masked, k)
        rtype = (_go_recv_type(masked, prev, var_types, field_types, returns,
                               mtypes)
                 if prev >= 0 and masked[prev] == "." else None)
        return returns.get((rtype, fn))
    if j >= 0 and masked[j] == ".":
        inner = re.sub(r"\[[^\]]*\]", "",
                       masked[open_p + 1:close_p]).strip().lstrip("*").strip()
        return inner if inner in mtypes else None
    return _go_recv_type(masked, close_p, var_types, field_types, returns, mtypes)


def _go_type_before(masked, open_b, mtypes):
    j = _skip_ws_and_brackets_back(masked, open_b - 1)
    if j < 0 or not (masked[j].isalnum() or masked[j] == "_"):
        return None
    k = j
    while k >= 0 and (masked[k].isalnum() or masked[k] == "_"):
        k -= 1
    prev = _skip_ws_back(masked, k)
    if prev >= 0 and masked[prev] == ".":
        return None
    name = masked[k + 1:j + 1]
    return name if name in mtypes else None


def _go_ident_recv(masked, end, var_types, field_types):
    if not (masked[end].isalnum() or masked[end] == "_"):
        return None
    k = end
    while k >= 0 and (masked[k].isalnum() or masked[k] == "_"):
        k -= 1
    name = masked[k + 1:end + 1]
    prev = _skip_ws_back(masked, k)
    if prev >= 0 and masked[prev] == ".":
        return field_types.get(name)
    return var_types.get(name)


def _skip_ws_back(masked, i):
    while i >= 0 and masked[i] in " \t\r\n":
        i -= 1
    return i


def _skip_ws_and_brackets_back(masked, i):
    i = _skip_ws_back(masked, i)
    if i >= 0 and masked[i] == "]":
        return _skip_ws_back(masked, _matching_open(masked, i) - 1)
    return i


def _walk_go_paths(idx, prefix, stack, seen, subtests, edges, paths, reached):
    state = (idx, prefix)
    if state in seen:
        return
    seen.add(state)
    reached.add(idx)
    for name, rel, _, _, _ in subtests[idx]:
        if name is not None:
            _add_go_path(paths, name, (prefix + rel, True))
    for call_prefix, callee in edges[idx]:
        if callee not in stack:
            _walk_go_paths(callee, prefix + call_prefix, stack | {callee},
                           seen, subtests, edges, paths, reached)


def _add_orphan_go_runs(text, funcs, paths):
    spans = [(body_open, body_end) for _, _, _, _, body_open, body_end in funcs]
    for match in _GO_NAMES.finditer(text):
        if match[2] is not None and not any(a <= match.start() <= b
                                            for a, b in spans):
            _add_go_path(paths, match[2], (_go_segments(match[2]), False))


def _add_go_path(paths, name, entry):
    entries = paths.setdefault(name, [])
    if entry not in entries:
        entries.append(entry)
