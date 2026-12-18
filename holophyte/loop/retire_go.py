"""Go subtest protection for the retire pass."""
import re
from typing import NamedTuple

from holophyte.loop.retire_go_types import (
    _BRACKETS,
    _assign_pairs,
    _binding_scope_end,
    _closing_brace,
    _closing_masked,
    _go_assignments,
    _go_env_at,
    _go_func_env,
    _go_pkg_vars,
    _go_recv_type,
    _go_simple_ident,
    _go_struct_info,
    _go_test_params,
    _GoEnv,
    _ident_back,
    _is_shadowed,
    _lookup_embedded,
    _matching_open,
    _scope_lookup,
    _skip_ws_back,
    _skip_ws_fwd,
    _split_top_spans,
)
from holophyte.review.criterion_ids import numbered
from holophyte.review.reply_parsing import (
    _GO_NAMES,
    _GO_TOKEN,
    _scan_go_subtest,
)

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
_GO_RUN = re.compile(r"\.Run\s*\(")
_GO_DQ_LIT = re.compile(r'^"((?:[^"\\\n]|\\.)*)"$')
_GO_RAW_LIT = re.compile(r"^`([^`]*)`$")
_GO_LEAD_DQ = re.compile(r'^"((?:[^"\\\n]|\\.)*)"')
_GO_REF = re.compile(r"(?P<dot>\.)?(?P<name>[A-Za-z_]\w*)")


class _GoNode(NamedTuple):
    name: str | None
    recv: str | None
    paren: int
    params_end: int
    body_open: int
    body_end: int
    parent_env: _GoEnv | None = None
    parent_callees: dict | None = None
    parent_t_paths: dict | None = None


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
        if depth == 0 and char in "{});,\n":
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
    return (any(_pat_exact(pat[:k], tgt, multi=pat[k - 1] is not None)
                for k in range(1, len(pat) + 1))
            or any(_pat_exact(pat, tgt[:k], multi=pat[-1] is not None)
                   for k in range(1, len(tgt))))


def _go_subtest_reason(entries, matched, parents):
    if any(_matches_go_criterion(pat, rooted, tgt)
           for pat, rooted in entries for tgt in matched):
        return "named by a claimed criterion"
    for label, parent in sorted(parents):
        if any(rooted and any(_pat_exact(pat[:k], parent,
                                         multi=pat[k - 1] is not None)
                              for k in range(1, len(pat)))
               for pat, rooted in entries):
            return f"subtest of protected {label}"
    return None


def _criterion_go_mentions(text):
    starts = [match.start() for match in _CRITERION_GO_START.finditer(text)]
    groups = []
    for index, start in enumerate(starts):
        ws = re.search(r"\s", text[start:])
        end = start + ws.start() if ws else len(text)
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


def _no_comments(text):
    return _GO_TOKEN.sub(
        lambda m: " " if m[2] is not None else m[0], text).strip()


def _mask_spans(masked, spans):
    if not spans:
        return masked
    parts, pos = [], 0
    for start, stop in sorted(spans):
        if start > pos:
            parts.append(masked[pos:start])
        if stop > pos:
            parts.append(re.sub(r"[^\n]", " ", masked[max(start, pos):stop]))
            pos = stop
    parts.append(masked[pos:])
    return "".join(parts)


def _go_paths(text):
    masked = _mask_go(text)
    funcs = _go_functions(text)
    free_funcs, methods, mtypes, recvs = _go_func_headers(funcs)
    top = _mask_spans(masked, [(s, e + 1) for s, *_, e in funcs])
    pkg_fields, pkg_embeds, pkg_structs, pkg_types = _go_struct_info(
        top, 0, len(top), frozenset(mtypes), {})
    returns, func_returners = _go_func_returns(masked, funcs, recvs, pkg_types)
    nodes = [_GoNode(name, recv, paren, pend, bopen, bend)
             for _, name, recv, paren, pend, bopen, bend in funcs]
    top_closures = _find_closures(text, top, 0, len(top))
    top_indexed = _append_closures(nodes, top, top_closures)
    top_clean = _mask_spans(top, [(bo + 1, be) for _, _, _, bo, be in top_closures])
    base_env = _GoEnv({}, pkg_fields, pkg_embeds, returns, pkg_types,
                      pkg_structs, {})
    pkg_env = base_env._replace(vars=_go_pkg_vars(top_clean, base_env))
    pkg_callees = _go_pkg_var_callees(
        top_clean, free_funcs, methods, pkg_env, top_indexed, func_returners)
    subtests, edges = _build_go_graph(
        text, masked, nodes, recvs, free_funcs, methods, pkg_env, pkg_callees,
        func_returners)
    return _collect_go_paths(text, nodes, subtests, edges)


def _t_paths_at(t_paths, base_t_paths, pos):
    snap = dict(base_t_paths)
    for name in t_paths:
        val = _scope_lookup(t_paths, base_t_paths, name, pos)
        if val is None:
            snap.pop(name, None)
        else:
            snap[name] = val
    return snap


def _append_closures(nodes, masked, closures, parent_env=None, t_paths=None,
                     base_t_paths=None):
    indexed = []
    for f_pos, paren, pend, bopen, bend in closures:
        indexed.append((f_pos, len(nodes)))
        c_env = _go_env_at(parent_env, f_pos) if parent_env is not None else None
        has_test = bool(_go_test_params(masked, paren + 1, pend))
        c_t_paths = (_t_paths_at(t_paths, base_t_paths or {}, f_pos)
                     if not has_test and t_paths is not None else None)
        nodes.append(_GoNode(None, None, paren, pend, bopen, bend,
                             c_env, None, c_t_paths))
    return indexed


def _build_go_graph(text, masked, nodes, recvs, free_funcs, methods, pkg_env,
                    pkg_callees, func_returners):
    subtests, edges, idx = [], [], 0
    while idx < len(nodes):
        node = nodes[idx]
        recv = recvs[idx] if idx < len(recvs) else (None, None)
        closures = _find_closures(text, masked, node.body_open + 1, node.body_end)
        body_masked = _mask_spans(
            masked, [(bo + 1, be) for _, _, _, bo, be in closures])
        env, shadowed = _go_func_env(
            body_masked, recv, node.paren, node.params_end,
            node.body_open, node.body_end, node.parent_env or pkg_env)
        extra = _find_method_run_closures(
            text, body_masked, node.body_open + 1, node.body_end, env, methods)
        if extra:
            closures = sorted(closures + extra)
            body_masked = _mask_spans(
                masked, [(bo + 1, be) for _, _, _, bo, be in closures])
        base_t_paths = node.parent_t_paths or {}
        subs, t_paths = _go_body_subtests(
            text, body_masked, node, env, methods)
        child_indexed = _append_closures(
            nodes, body_masked, closures, env, t_paths, base_t_paths)
        local_callees, binding_spans, lhs_spans = _go_local_callees(
            body_masked, node.body_open, node.body_end, subs, free_funcs,
            methods, env, shadowed, pkg_callees, node.parent_callees or {},
            child_indexed, func_returners)
        for _, child_idx in child_indexed:
            nodes[child_idx] = nodes[child_idx]._replace(
                parent_callees=local_callees)
        subtests.append(subs)
        edges.append(_go_body_calls(
            body_masked, node.body_open, node.body_end, subs, free_funcs,
            methods, env, shadowed, pkg_callees, local_callees, child_indexed,
            binding_spans, lhs_spans, idx, nodes, t_paths, base_t_paths))
        idx += 1
    return subtests, edges


def _collect_go_paths(text, nodes, subtests, edges):
    paths, reached = {}, set()
    for i, node in enumerate(nodes):
        if node.name is not None and node.recv is None and node.name.startswith("Test"):
            _add_go_path(paths, node.name, ((go_key(node.name),), True))
            _walk_go_paths(i, (go_key(node.name),), {i}, set(), subtests,
                           edges, paths, reached)
    for i, items in enumerate(subtests):
        if i not in reached:
            for name, rel, _, _, _ in items:
                if name is not None:
                    _add_go_path(paths, name, (rel, False))
    spans = [(node.body_open, node.body_end) for node in nodes]
    for match in _GO_NAMES.finditer(text):
        if match[2] is not None and not any(a <= match.start() <= b
                                            for a, b in spans):
            _add_go_path(paths, match[2], (_go_segments(match[2]), False))
    return paths


def _go_func_headers(funcs):
    free_funcs, methods, mtypes, recvs = {}, {}, set(), []
    for i, (_, name, recv, _, _, _, _) in enumerate(funcs):
        rm = _GO_RECV.match(recv) if recv else None
        rvar, rtype = (rm["var"], rm["type"]) if rm else (None, None)
        recvs.append((rvar, rtype))
        if rtype:
            methods[(rtype, name)] = i
            mtypes.add(rtype)
        elif recv is None:
            free_funcs[name] = i
    return free_funcs, methods, mtypes, recvs


def _go_func_returns(masked, funcs, recvs, types):
    returns, func_returners = {}, set()
    for i, (_, name, _, _, params_end, body_open, _) in enumerate(funcs):
        ret_text = masked[params_end + 1:body_open]
        part = ret_text.strip()
        if part.startswith("(") and part.endswith(")"):
            part = part[1:-1].split(",", 1)[0].strip()
        tokens = re.findall(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?",
                            re.sub(r"\[[^\]]*\]", "", part))
        if tokens and tokens[-1] in types:
            returns[(recvs[i][1], name)] = tokens[-1]
        if re.match(r"\s*(?:\(\s*)?func\s*\(", ret_text):
            func_returners.add(i)
    return returns, func_returners


def _go_pkg_var_callees(top, free_funcs, methods, env, top_closures,
                        func_returners):
    callees = {}
    for _, _, names, _, _, rhs_start, rhs_end in _go_assignments(
            top, 0, len(top)):
        if rhs_start is None:
            continue
        found = [idx for f_pos, idx in top_closures
                 if rhs_start <= f_pos < rhs_end]
        for ref in _GO_REF.finditer(top, rhs_start, rhs_end):
            targets, is_call = _go_ref_targets(
                top, ref, free_funcs, methods, env, {}, {}, {})
            if targets and (not is_call or any(t in func_returners
                                               for t in targets)):
                found.extend(targets)
        if found:
            uniq = tuple(dict.fromkeys(found))
            for name in names:
                if name != "_":
                    callees[name] = uniq
    return callees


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
            funcs.append((match.start(), name, match.group("recv"), paren,
                          params_end, body_open, body_end))
            prev_end = body_end + 1
    return funcs


def _go_params_open(text, pos, opener):
    if opener == "(":
        return pos
    end = _closing(text, pos, len(text), _GO_TOKEN, {"[": 1, "]": -1})
    if end is None:
        return -1
    i = _skip_ws_fwd(text, end + 1)
    return i if i < len(text) and text[i] == "(" else -1


def _find_closures(text, masked, start, end):
    closures, prev_end = [], start
    for match in re.finditer(r"\bfunc\s*\(", masked[start:end]):
        f_pos = start + match.start()
        if f_pos < prev_end:
            continue
        prev = _skip_ws_back(masked, f_pos - 1)
        if prev >= 0 and masked[prev] == "]":
            continue
        span = _closure_span(text, masked, f_pos, start + match.end() - 1, end)
        if span is None:
            continue
        body_end = span[4]
        nxt = _skip_ws_fwd(masked, body_end + 1, end)
        if (nxt < end and masked[nxt] == "(") or _is_inline_run_cb(
                text, masked, f_pos, body_end, start):
            continue
        closures.append(span)
        prev_end = body_end + 1
    return closures


def _closure_span(text, masked, f_pos, paren, end):
    params_end = _closing_masked(masked, paren)
    body_open = (_go_body_open(text, paren)
                 if 0 <= params_end < end else -1)
    body_end = _closing_masked(masked, body_open) if 0 <= body_open < end else -1
    return ((f_pos, paren, params_end, body_open, body_end)
            if 0 <= body_end < end else None)


def _is_inline_run_cb(text, masked, f_pos, body_end, bound):
    prev = _skip_ws_back(masked, f_pos - 1)
    if prev < bound or masked[prev] != ",":
        return False
    open_p = _matching_open(masked, f_pos - 1, target=1, bound=bound)
    if open_p < bound or masked[open_p] != "(":
        return False
    if not re.search(r"\.Run\s*$", masked[bound:open_p]):
        return False
    run_end = _closing_masked(masked, open_p)
    if run_end < 0 or masked[body_end + 1:run_end].strip() not in ("", ","):
        return False
    return len(_go_run_args(text, masked, open_p, run_end)) == 2


def _find_method_run_closures(text, masked, start, end, env, methods):
    if not methods:
        return []
    found = []
    for match in _GO_RUN.finditer(masked, start, end):
        if _lookup_embedded(methods, env.embeds,
                            _go_recv_type(masked, match.start(), env),
                            "Run") is None:
            continue
        run_end = _closing_masked(masked, match.end() - 1)
        args = (_go_run_args(text, masked, match.end() - 1, run_end)
                if 0 <= run_end <= end else ())
        if len(args) != 2 or not args[1][3].endswith("}"):
            continue
        a1_start, a1_end = args[1][0], args[1][1]
        if fm := re.match(r"\s*func\s*\(", masked[a1_start:a1_end]):
            f_pos = _skip_ws_fwd(masked, a1_start, a1_end)
            if span := _closure_span(text, masked, f_pos,
                                     a1_start + fm.end() - 1, end):
                found.append(span)
    return found


def _go_run_args(text, masked, open_p, run_end):
    return [(s, e, code, masked[s:e].strip())
            for s, e in _split_top_spans(masked, open_p + 1, run_end, ",")
            if (code := _no_comments(text[s:e]))]


def _go_run_first_arg(arg0_code):
    if m := _GO_DQ_LIT.match(arg0_code):
        return m[1], _go_segments(m[1])
    if m := _GO_RAW_LIT.match(arg0_code):
        return None, tuple(go_key(m[1]).split("/"))
    lead = _GO_LEAD_DQ.match(arg0_code)
    return (lead[1] if lead else None), (None,)


def _go_cb_param_span(text, masked, a1_start, a1_end):
    fm = re.match(r"\s*func\s*\(", masked[a1_start:a1_end])
    if not fm:
        return None, -1, -1
    open_p = a1_start + fm.end() - 1
    params_end = _closing_masked(masked, open_p)
    bopen = _go_body_open(text, open_p) if 0 <= params_end < a1_end else -1
    bend = _closing_brace(masked, bopen, a1_end) if 0 <= bopen < a1_end else -1
    if bopen < 0 or bend >= a1_end:
        return None, -1, -1
    params = _go_test_params(masked, open_p + 1, params_end)
    if not params:
        m = re.match(r"\s*([A-Za-z_]\w*)\s+\S", masked[open_p + 1:params_end])
        params = [m[1]] if m and m[1] != "_" else []
    return (params[0] if params else None), bopen, bend


def _param_names(masked, start, end):
    names, pending = [], []
    for pstart, pend in _split_top_spans(masked, start, end, ","):
        raw = masked[pstart:pend].strip()
        if not raw:
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", raw):
            pending.append(raw)
        elif m := re.match(r"([A-Za-z_]\w*)\s+\S", raw):
            names.extend((*pending, m[1]))
            pending.clear()
        else:
            pending.clear()
    return names


def _find_inline_iifes(text, masked, start, end):
    found = []
    for match in re.finditer(r"\bfunc\s*\(", masked[start:end]):
        f_pos = start + match.start()
        open_p = start + match.end() - 1
        params_end = _closing_masked(masked, open_p)
        bopen = _go_body_open(text, open_p) if 0 <= params_end < end else -1
        bend = _closing_brace(masked, bopen, end) if 0 <= bopen < end else -1
        if bopen < 0 or bend >= end:
            continue
        call_open = _skip_ws_fwd(masked, bend + 1, end)
        if call_open < end and masked[call_open] == "(":
            call_end = _closing_masked(masked, call_open)
            if 0 <= call_end <= end:
                found.append((f_pos, open_p, params_end, bopen, bend,
                              call_open, call_end))
    return found


def _bind_iife_t_paths(masked, payload, t_paths, base_t_paths):
    _, open_p, params_end, bopen, bend, call_open, call_end = payload
    pnames = _param_names(masked, open_p + 1, params_end)
    args = _split_top_spans(masked, call_open + 1, call_end, ",")
    for idx, pname in enumerate(pnames):
        if pname == "_":
            continue
        val = None
        if idx < len(args):
            rname, rpos = _go_simple_ident(
                masked, args[idx][1], args[idx][0], whole=True)
            if rname:
                val = _scope_lookup(t_paths, base_t_paths, rname, rpos)
        t_paths.setdefault(pname, []).append((bopen, bend, val))


def _bind_t_path_assign(masked, item, body_open, body_end, env,
                        t_paths, base_t_paths):
    lstart, _, names, type_span, op, rhs_start, rhs_end = item
    eff_start = rhs_end if rhs_end is not None else type_span[1]
    scope_end = _binding_scope_end(
        masked, lstart, eff_start, body_open, body_end, env)
    if rhs_start is None:
        if op == "var":
            for name in names:
                if name != "_":
                    t_paths.setdefault(name, []).append(
                        (eff_start, scope_end, None))
        return
    pairs, single_target = _assign_pairs(masked, names, rhs_start, rhs_end)
    resolved = {}
    for name, (s, e) in pairs:
        rname, rpos = _go_simple_ident(masked, e, s, whole=True)
        if rname:
            resolved[name] = _scope_lookup(t_paths, base_t_paths, rname, rpos)
    iter_names = names if single_target is not None else [n for n, _ in pairs]
    for name in iter_names:
        if name == "_":
            continue
        val = resolved.get(name)
        if op in (":=", "var") or val is not None:
            t_paths.setdefault(name, []).append((eff_start, scope_end, val))


def _record_go_run(text, masked, match, body_open, body_end, env, methods,
                   subtests, t_paths, base_t_paths):
    dot_pos, open_p = match.start(), match.end() - 1
    if _lookup_embedded(methods, env.embeds,
                        _go_recv_type(masked, dot_pos, env),
                        "Run") is not None:
        return
    run_end = _closing_masked(masked, open_p)
    args = (_go_run_args(text, masked, open_p, run_end)
            if 0 <= run_end <= body_end else ())
    if len(args) != 2:
        return
    rname, rpos = _go_simple_ident(masked, dot_pos, body_open + 1)
    recv_prefix = (_scope_lookup(t_paths, base_t_paths, rname, rpos)
                   if rname else None)
    name, segs = _go_run_first_arg(args[0][2])
    rel = (recv_prefix or ()) + segs
    arg1 = args[1][3]
    indirect = not (re.match(r"func\s*\(", arg1) and arg1.endswith("}"))
    subtests.append((name, rel, dot_pos, run_end, indirect))
    if not indirect:
        cb_param, cb_open, cb_end = _go_cb_param_span(
            text, masked, args[1][0], args[1][1])
        if cb_param:
            t_paths.setdefault(cb_param, []).append((cb_open, cb_end, rel))


def _go_body_subtests(text, masked, node, env, methods):
    start, end = node.body_open, node.body_end
    base_t_paths = node.parent_t_paths or {}
    t_paths = {}
    for pname in _go_test_params(masked, node.paren + 1, node.params_end):
        t_paths.setdefault(pname, []).append((start, end, ()))
    events = (
        [(m.start(), 0, m) for m in _GO_RUN.finditer(masked, start + 1, end)]
        + [(item[0], 1, item) for item in _go_assignments(masked, start + 1, end)]
        + [(item[0], 2, item)
           for item in _find_inline_iifes(text, masked, start + 1, end)]
    )
    events.sort(key=lambda entry: (entry[0], entry[1]))
    subtests = []
    for _, kind, payload in events:
        if kind == 0:
            _record_go_run(text, masked, payload, start, end, env, methods,
                           subtests, t_paths, base_t_paths)
        elif kind == 1:
            _bind_t_path_assign(masked, payload, start, end, env,
                                t_paths, base_t_paths)
        else:
            _bind_iife_t_paths(masked, payload, t_paths, base_t_paths)
    return subtests, t_paths


def _enclosing_sub_idx(subtests, pos):
    return next((i for i in range(len(subtests) - 1, -1, -1)
                 if subtests[i][2] <= pos <= subtests[i][3]), None)


def _go_local_callees(masked, start, end, subtests, free_funcs, methods, env,
                      shadowed, pkg_callees, parent_callees, child_closures,
                      func_returners):
    local = {k: v for k, v in parent_callees.items()
             if not _is_shadowed(shadowed, k, start)}
    binding_spans, lhs_spans = [], []
    for lstart, lend, names, _, _, rhs_start, rhs_end in _go_assignments(
            masked, start + 1, end):
        lhs_spans.append((lstart, lend))
        if rhs_start is None:
            continue
        asub = _enclosing_sub_idx(subtests, rhs_start)
        binding_spans.append((rhs_start, rhs_end, asub))
        pairs, _ = _assign_pairs(masked, names, rhs_start, rhs_end)
        for name, (pstart, pend) in pairs:
            if name == "_":
                continue
            found = _rhs_callees(
                masked, pstart, pend, asub, subtests, free_funcs, methods, env,
                shadowed, pkg_callees, local, child_closures, func_returners)
            if found:
                local[name] = tuple(dict.fromkeys((*local.get(name, ()), *found)))
    return local, binding_spans, lhs_spans


def _rhs_callees(masked, start, end, asub, subtests, free_funcs, methods, env,
                 shadowed, pkg_callees, local_callees, child_closures,
                 func_returners):
    found = [idx for f_pos, idx in child_closures
             if start <= f_pos < end and _enclosing_sub_idx(subtests, f_pos) == asub]
    for ref in _GO_REF.finditer(masked, start, end):
        if _enclosing_sub_idx(subtests, ref.start()) != asub:
            continue
        targets, is_call = _go_ref_targets(
            masked, ref, free_funcs, methods, env, shadowed, pkg_callees,
            local_callees, allow_chain=True)
        if targets and (not is_call or any(t in func_returners for t in targets)):
            found.extend(targets)
    return found


def _call_args_prefix(masked, pos, t_paths, base_t_paths):
    j = _skip_ws_fwd(masked, pos)
    if j < len(masked) and masked[j] == "[":
        close = _closing_masked(masked, j)
        j = _skip_ws_fwd(masked, close + 1) if close >= 0 else len(masked)
    if j >= len(masked) or masked[j] != "(":
        return None
    end = _closing_masked(masked, j)
    if end < 0:
        return None
    for astart, aend in _split_top_spans(masked, j + 1, end, ","):
        rname, rpos = _go_simple_ident(masked, aend, astart, whole=True)
        if rname:
            val = _scope_lookup(t_paths, base_t_paths, rname, rpos)
            if val is not None:
                return val
    return None


def _edge_prefixes(is_call, arg_prefix, fallback, indirect, node):
    if is_call and arg_prefix is not None:
        return (arg_prefix,)
    if is_call and node.parent_t_paths is not None:
        return ((),)
    return (fallback,) if is_call or fallback else ((), *indirect)


def _go_body_calls(masked, start, end, subtests, free_funcs, methods, env,
                   shadowed, pkg_callees, local_callees, child_closures,
                   binding_spans, lhs_spans, self_idx, nodes, t_paths,
                   base_t_paths):
    edges = []
    indirect = list(dict.fromkeys(rel for _, rel, _, _, ind in subtests if ind))
    for f_pos, child_idx in child_closures:
        sub_idx = _enclosing_sub_idx(subtests, f_pos)
        if not any(rs <= f_pos < re_ and sub_idx == asub
                   for rs, re_, asub in binding_spans):
            prefix = (() if nodes[child_idx].parent_t_paths is not None
                      else subtests[sub_idx][1] if sub_idx is not None else ())
            edges.append((prefix, child_idx))
    for match in _GO_REF.finditer(masked, start + 1, end):
        if any(ls <= match.start() < le for ls, le in lhs_spans):
            continue
        sub_idx = _enclosing_sub_idx(subtests, match.start())
        targets, is_call = _go_ref_targets(
            masked, match, free_funcs, methods, env, shadowed, pkg_callees,
            local_callees, in_run=sub_idx is not None)
        if not targets or (not is_call and any(
                rs <= match.start() < re_ and sub_idx == asub
                for rs, re_, asub in binding_spans)):
            continue
        arg_prefix = (_call_args_prefix(masked, match.end(), t_paths,
                                        base_t_paths) if is_call else None)
        fallback = subtests[sub_idx][1] if sub_idx is not None else ()
        for idx in targets:
            if idx != self_idx:
                for p in _edge_prefixes(is_call, arg_prefix, fallback,
                                        indirect, nodes[idx]):
                    edges.append((p, idx))
    return list(dict.fromkeys(edges))


def _go_ref_targets(masked, match, free_funcs, methods, env, shadowed,
                    pkg_callees, local_callees, *, in_run=False,
                    allow_chain=False):
    name = match.group("name")
    is_call = _after_call_open(masked, match.end())
    if match.group("dot") is not None:
        if not methods or (not is_call and not _after_value_end(masked, match.end())):
            return (), False
        idx = _lookup_embedded(methods, env.embeds,
                               _go_recv_type(masked, match.start(), env), name)
        return ((idx,), is_call) if idx is not None else ((), False)
    if name in local_callees and not _after_colon(masked, match.end()):
        call = is_call or _chain_is_call(masked, match.end())
        if (call or in_run or allow_chain
                or _is_go_value_ref(masked, match.start(), match.end())):
            return local_callees[name], call
        return (), False
    if _is_shadowed(shadowed, name, match.start()):
        return (), False
    if name in free_funcs and (is_call or _is_go_value_ref(
            masked, match.start(), match.end())):
        return (free_funcs[name],), is_call
    if name in pkg_callees and not _after_colon(masked, match.end()):
        return pkg_callees[name], False
    return (), False


def _chain_is_call(masked, pos):
    i, n = pos, len(masked)
    while i < n:
        i = _skip_ws_fwd(masked, i, n)
        if i < n and masked[i] == "(":
            return True
        if i < n and masked[i] == "[":
            close = _closing_masked(masked, i)
            if close < 0:
                return False
            i = close + 1
        elif i < n and masked[i] == ".":
            i = _skip_ws_fwd(masked, i + 1, n)
            m = re.match(r"[A-Za-z_]\w*", masked[i:])
            if not m:
                return False
            i += m.end()
        else:
            return False
    return False


def _after_call_open(masked, pos):
    j = _skip_ws_fwd(masked, pos)
    if j < len(masked) and masked[j] == "[":
        close = _closing_masked(masked, j)
        j = _skip_ws_fwd(masked, close + 1) if close >= 0 else len(masked)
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
    i = _skip_ws_back(masked, start - 1)
    if i < 0:
        return False
    if masked[i] in "(,{:=":
        return True
    name, _ = _ident_back(masked, i)
    return name == "return"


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


def _add_go_path(paths, name, entry):
    entries = paths.setdefault(name, [])
    if entry not in entries:
        entries.append(entry)
