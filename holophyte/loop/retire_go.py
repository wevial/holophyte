"""Go subtest protection for the retire pass."""
import re
from typing import NamedTuple

from holophyte.loop.retire_go_flow import (
    _GO_BUILTINS,
    _call_arg_t_paths,
    _CallSite,
    _closure_snap,
    _dispatch_value,
    _emit_known_calls,
    _enclosing_call,
    _enclosing_sub_idx,
    _filter_closure_snap,
    _go_local_callees,
    _go_param_spec,
    _iife_rhs_sites,
    _in_binding_only,
    _make_iife_site,
    _place_rhs_target,
    _record_iife_cells,
)
from holophyte.loop.retire_go_types import (
    _BRACKETS,
    _after_call_open,
    _after_colon,
    _after_type_args,
    _after_value_end,
    _assign_pairs,
    _binding_scope_end,
    _call_arg_spans,
    _call_parens,
    _chain_is_call,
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
    _iife_call_spans,
    _is_go_value_ref,
    _is_shadowed,
    _lookup_embedded,
    _matching_open,
    _preceded_by_kw,
    _scope_lookup,
    _skip_ws_back,
    _skip_ws_fwd,
    _split_go_named_param,
    _split_top_spans,
)
from holophyte.loop.retire_go_walk import (
    _build_ancestors,
    _closure_fallback,
    _go_subtest_reason,
    _matched_go_criteria,
    _resolve_cited_go,
    _ResolveCtx,
    _trimmed_go_targets,
    _walk_go_paths,
    go_key,
)
from holophyte.review.criterion_ids import numbered
from holophyte.review.reply_parsing import _GO_TOKEN

_CRITERION_GO_START = re.compile(r"(?<![\w/.-])Test\w*/")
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
_GO_REF = re.compile(r"(?P<dot>\.)?(?P<name>[^\W\d]\w*)")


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
    parent_idx: int | None = None


class _GoSubtest(NamedTuple):
    name: str | None
    owner: int
    rel: tuple
    dot_pos: int
    run_end: int
    indirect: bool
    arg1_span: tuple | None


def _decode_go_escape(match):
    if match[1] is not None:
        return _GO_SIMPLE_ESC[match[1]].encode("utf-8")
    if match[2] is not None or match[5] is not None:
        byte = int(match[2] or match[5], 8 if match[5] else 16)
        return bytes((byte,)) if byte <= 0xFF else match[0].encode("utf-8")
    code = int(match[3] or match[4], 16)
    if code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
        return chr(code).encode("utf-8")
    return match[0].encode("utf-8")


def _go_ctrl(ch):
    if ch in ("\a", "\b"):
        return r"\a" if ch == "\a" else r"\b"
    code = ord(ch)
    if code < 0x100:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}"


def go_unescape(raw):
    buf, pos = bytearray(), 0
    for match in _GO_ESC.finditer(raw):
        buf.extend(raw[pos:match.start()].encode("utf-8"))
        buf.extend(_decode_go_escape(match))
        pos = match.end()
    buf.extend(raw[pos:].encode("utf-8"))
    return "".join(ch if ch.isprintable() or ch.isspace() else _go_ctrl(ch)
                   for ch in buf.decode("utf-8", errors="replace"))


def criterion_go_tests(conn, run_id, criteria):
    return [group for _, text in numbered(conn, run_id, criteria)
            for group in _criterion_go_mentions(text)]


def _held_go_parents(wt, held_entry, read_tree):
    if not held_entry:
        return set()
    held_sha, held_path, held_names = held_entry
    if not held_names:
        return set()
    _, held_text = read_tree(wt, held_sha, held_path)
    held_paths = _go_paths(held_text)
    return {("/".join(p or "*" for p in pat), pat)
            for name in held_names
            for pat in held_paths.get(name, ())}


def protect_go_subtests(wt, sha, by_file, reasons, cited_go, held_go,
                        criterion_targets, read_tree):
    for path, items in by_file.items():
        _, text = read_tree(wt, sha, path)
        go_paths = _go_paths(text)
        matched = _matched_go_criteria(go_paths, criterion_targets)
        cited_rooted, cited_standalone, cited_keys, cited_parents = (
            _resolve_cited_go(go_paths, cited_go.get(path, ()), go_unescape))
        held_entry = held_go.get(path)
        held_names = held_entry[2] if held_entry else set()
        parents = cited_parents | _held_go_parents(wt, held_entry, read_tree)
        for test, name in items:
            if why := _go_subtest_reason(
                    name, go_paths.get(name, ()), matched, parents,
                    cited_rooted, cited_standalone, cited_keys, held_names,
                    go_unescape):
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
    top_indexed = _append_closures(
        nodes, top, top_closures, func_returners=func_returners)
    top_iifes = _iife_call_spans(top, top_closures, top_indexed, 0, len(top))
    top_clean = _mask_closures(top, top_closures)
    base_env = _GoEnv({}, pkg_fields, pkg_embeds, returns, pkg_types,
                      pkg_structs, {})
    pkg_env = base_env._replace(vars=_go_pkg_vars(top_clean, base_env))
    pkg_callees = _go_pkg_var_callees(
        top_clean, free_funcs, methods, pkg_env, top_indexed, top_iifes,
        func_returners)
    (subtests, edges, ret_targets, param_specs,
     test_param_idxs, closure_owners) = _build_go_graph(
        text, masked, nodes, recvs, free_funcs, methods, pkg_env, pkg_callees,
        func_returners)
    return _collect_go_paths(nodes, subtests, edges, ret_targets,
                             param_specs, test_param_idxs, closure_owners)


def _t_paths_at(t_paths, base_t_paths, pos):
    snap = dict(base_t_paths)
    for name in t_paths:
        val = _scope_lookup(t_paths, base_t_paths, name, pos)
        if val is None:
            snap.pop(name, None)
        else:
            snap[name] = val
    return snap


def _returns_func(masked, params_end, body_open):
    return bool(re.match(
        r"\s*(?:\(\s*(?:[^\W\d]\w*\s+)?)?func\s*\(",
        masked[params_end + 1:body_open]))


def _mask_closures(masked, closures):
    spans = []
    for _, paren, pend, bopen, bend in closures:
        spans.append((paren + 1, pend))
        spans.append((pend + 1, bopen))
        spans.append((bopen + 1, bend))
    return _mask_spans(masked, spans)


def _append_closures(nodes, masked, closures, parent_env=None, t_paths=None,
                     base_t_paths=None, owner_idx=None, func_returners=None):
    indexed = []
    for f_pos, paren, pend, bopen, bend in closures:
        cidx = len(nodes)
        indexed.append((f_pos, cidx))
        c_env = _go_env_at(parent_env, f_pos) if parent_env is not None else None
        c_t_paths = (_t_paths_at(t_paths, base_t_paths or {}, f_pos)
                     if t_paths is not None else None)
        nodes.append(_GoNode(None, None, paren, pend, bopen, bend,
                             c_env, None, c_t_paths, owner_idx))
        if func_returners is not None and _returns_func(masked, pend, bopen):
            func_returners.add(cidx)
    return indexed


def _prepare_go_node(text, masked, nodes, idx, recvs, methods, pkg_env,
                     closure_owners, templates, func_returners):
    node = nodes[idx]
    recv = recvs[idx] if idx < len(recvs) else (None, None)
    closures = _find_closures(text, masked, node.body_open + 1, node.body_end)
    body_masked = _mask_closures(masked, closures)
    env, shadowed = _go_func_env(
        body_masked, recv, node.paren, node.params_end,
        node.body_open, node.body_end, node.parent_env or pkg_env)
    extra = _find_method_run_closures(
        text, body_masked, node.body_open + 1, node.body_end, env, methods)
    if extra:
        closures = sorted(closures + extra)
        body_masked = _mask_closures(masked, closures)
    spec = _go_param_spec(body_masked, node.paren + 1, node.params_end)
    test_params = _go_test_params(body_masked, node.paren + 1, node.params_end)
    base_t_paths = node.parent_t_paths or {}
    subs, t_paths, tp_idxs = _go_body_subtests(
        text, body_masked, node, idx, env, methods, spec[0], test_params)
    child_indexed = _append_closures(
        nodes, masked, closures, env, t_paths, base_t_paths, idx,
        func_returners=func_returners)
    child_iifes = _iife_call_spans(
        body_masked, closures, child_indexed, node.body_open + 1, node.body_end)
    if child_indexed:
        closure_owners.add(idx)
        templates.update(cidx for _, cidx in child_indexed)
    return (body_masked, env, shadowed, subs, t_paths, base_t_paths,
            child_indexed, child_iifes, spec, test_params, tp_idxs)


def _closure_spec(cidx, spec_cache, text, masked, nodes, free_funcs, methods,
                  pkg_env, pkg_callees, func_returners, closure_owners,
                  templates):
    if cidx in spec_cache:
        return spec_cache[cidx]
    if not (0 <= cidx < len(nodes)) or nodes[cidx].name is not None:
        spec_cache[cidx] = None
        return None
    cnode = nodes[cidx]
    c_closures = _find_closures(
        text, masked, cnode.body_open + 1, cnode.body_end)
    c_masked = _mask_closures(masked, c_closures)
    c_env, c_sh = _go_func_env(
        c_masked, (None, None), cnode.paren, cnode.params_end,
        cnode.body_open, cnode.body_end, cnode.parent_env or pkg_env)
    c_extra = _find_method_run_closures(
        text, c_masked, cnode.body_open + 1, cnode.body_end, c_env, methods)
    if c_extra:
        c_closures = sorted(c_closures + c_extra)
        c_masked = _mask_closures(masked, c_closures)
    c_pnames, c_variadic = _go_param_spec(
        c_masked, cnode.paren + 1, cnode.params_end)
    c_owner = cnode.parent_idx
    c_indexed = _append_closures(
        nodes, masked, c_closures, c_env, {}, cnode.parent_t_paths,
        c_owner, func_returners=func_returners)
    c_iifes = _iife_call_spans(
        c_masked, c_closures, c_indexed, cnode.body_open + 1, cnode.body_end)
    if c_indexed:
        if c_owner is not None:
            closure_owners.add(c_owner)
        templates.update(idx for _, idx in c_indexed)

    def c_rhs(s, e, asub, state, _bm=c_masked, _env=c_env, _sh=c_sh,
              _ci=c_indexed, _ii=c_iifes):
        return _rhs_callees(
            _bm, s, e, asub, (), free_funcs, methods, _env, _sh,
            pkg_callees, state, _ci, _ii, func_returners)

    res = (c_masked, c_env, c_pnames, c_variadic, c_indexed, c_iifes,
           c_rhs, cnode.body_open, cnode.body_end)
    spec_cache[cidx] = res
    return res


def _build_go_graph(text, masked, nodes, recvs, free_funcs, methods, pkg_env,
                    pkg_callees, func_returners):
    subtests, edges, ret_targets, param_specs, test_param_idxs = (
        [], [], [], [], [])
    closure_owners, all_cbindings, all_iife_cells = set(), {}, {}
    templates, variants, variant_counts = set(), {}, {}
    fallbacks, in_progress, spec_cache = {}, set(), {}

    def closure_spec(cidx):
        return _closure_spec(
            cidx, spec_cache, text, masked, nodes, free_funcs, methods,
            pkg_env, pkg_callees, func_returners, closure_owners, templates)

    def specialize(cidx, self_idx, cells):
        if cidx not in all_cbindings:
            return cidx
        if cidx in all_iife_cells:
            self_idx, cells = all_iife_cells[cidx]
        snap = _filter_closure_snap(
            _closure_snap(cidx, self_idx, cells, all_cbindings, nodes),
            cidx, nodes)
        key = (cidx, tuple(sorted(snap.items())))
        if key in variants:
            return variants[key]
        if variant_counts.get(cidx, 0) >= 64:
            res = _closure_fallback(
                cidx, self_idx, cells, snap, nodes, fallbacks, in_progress,
                specialize)
            fb_idx = res if isinstance(res, int) else res[1]
            if cidx in func_returners:
                func_returners.add(fb_idx)
            return res
        v_idx = len(nodes)
        nodes.append(nodes[cidx]._replace(parent_callees=snap))
        if cidx in func_returners:
            func_returners.add(v_idx)
        variants[key] = v_idx
        variant_counts[cidx] = variant_counts.get(cidx, 0) + 1
        return v_idx

    next_new = 0
    while next_new < len(nodes):
        if next_new in templates:
            subtests.append(())
            edges.append([])
            ret_targets.append(())
            param_specs.append(((), False))
            test_param_idxs.append(())
            next_new += 1
            continue
        (body_masked, env, shadowed, subs, t_paths, base_t_paths,
         child_indexed, child_iifes, spec, test_params, tp_idxs) = (
            _prepare_go_node(
                text, masked, nodes, next_new, recvs, methods, pkg_env,
                closure_owners, templates, func_returners))
        subtests.append(subs)
        param_specs.append(spec)
        test_param_idxs.append(tp_idxs)
        node = nodes[next_new]

        def rhs_callees(s, e, asub, state, _bm=body_masked, _subs=subs,
                        _env=env, _sh=shadowed, _ci=child_indexed,
                        _ii=child_iifes):
            return _rhs_callees(
                _bm, s, e, asub, _subs, free_funcs, methods, _env, _sh,
                pkg_callees, state, _ci, _ii, func_returners)

        flow = _go_local_callees(
            body_masked, node.body_open, node.body_end, subs, env, shadowed,
            pkg_callees, node.parent_callees or {}, child_indexed, rhs_callees,
            next_new, spec[0], test_params, iife_calls=child_iifes,
            closure_spec=closure_spec, all_cbindings=all_cbindings)
        all_cbindings.update(flow.closure_bindings)
        _record_iife_cells(
            body_masked, next_new, child_iifes, flow, all_iife_cells)
        n_edges, n_rets = _go_body_calls(
            body_masked, node.body_open, node.body_end, subs, free_funcs,
            methods, env, shadowed, pkg_callees, func_returners, flow,
            child_indexed, child_iifes, next_new, t_paths, base_t_paths,
            specialize)
        edges.append(n_edges)
        ret_targets.append(n_rets)
        next_new += 1
    return (subtests, edges, ret_targets, param_specs,
            test_param_idxs, closure_owners)


def _collect_go_paths(nodes, subtests, edges, ret_targets, param_specs,
                      test_param_idxs, closure_owners):
    ctx = _ResolveCtx(ret_targets, param_specs, closure_owners,
                      _build_ancestors(nodes), {})
    paths = {}
    for i, node in enumerate(nodes):
        if node.name is not None and node.recv is None and node.name.startswith("Test"):
            _add_go_path(paths, node.name, (go_key(node.name),))
            _walk_go_paths(i, (go_key(node.name),), subtests, edges,
                           test_param_idxs, ctx, paths, _add_go_path)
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
        if _returns_func(masked, params_end, body_open):
            func_returners.add(i)
    return returns, func_returners


def _pkg_rhs_callees(top, start, end, free_funcs, methods, env, top_closures,
                     top_iifes, func_returners):
    return tuple(dict.fromkeys(_rhs_callees(
        top, start, end, None, (), free_funcs, methods, env, {}, {}, {},
        top_closures, top_iifes, func_returners)))


def _go_pkg_var_callees(top, free_funcs, methods, env, top_closures,
                        top_iifes, func_returners):
    callees = {}
    for _, _, names, _, _, rhs_start, rhs_end in _go_assignments(
            top, 0, len(top)):
        if rhs_start is None:
            continue
        parts = _split_top_spans(top, rhs_start, rhs_end, ",")
        if len(parts) == len(names):
            for name, (pstart, pend) in zip(names, parts):
                if name != "_" and (found := _pkg_rhs_callees(
                        top, pstart, pend, free_funcs, methods, env,
                        top_closures, top_iifes, func_returners)):
                    callees[name] = found
        elif found := _pkg_rhs_callees(
                top, rhs_start, rhs_end, free_funcs, methods, env,
                top_closures, top_iifes, func_returners):
            for name in names:
                if name != "_":
                    callees[name] = found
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
        if _is_inline_run_cb(text, masked, f_pos, body_end, start):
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
        parsed = _split_go_named_param(masked[open_p + 1:params_end])
        params = [parsed[0]] if parsed and parsed[0] != "_" else []
    return (params[0] if params else None), bopen, bend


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


def _record_go_run(text, masked, match, body_open, body_end, self_idx, env,
                   methods, subtests, t_paths, base_t_paths):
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
    recv_info = (_scope_lookup(t_paths, base_t_paths, rname, rpos)
                 if rname else None)
    owner, recv_prefix = (recv_info if recv_info is not None
                          else ((self_idx, -1), ()))
    name, segs = _go_run_first_arg(args[0][2])
    rel = recv_prefix + segs
    arg1 = args[1][3]
    indirect = not (re.match(r"func\s*\(", arg1) and arg1.endswith("}"))
    arg1_span = (args[1][0], args[1][1]) if indirect else None
    subtests.append(_GoSubtest(
        name, owner, rel, dot_pos, run_end, indirect, arg1_span))
    if not indirect:
        cb_param, cb_open, cb_end = _go_cb_param_span(
            text, masked, args[1][0], args[1][1])
        if cb_param:
            t_paths.setdefault(cb_param, []).append(
                (cb_open, cb_end, (owner, rel)))


def _go_body_subtests(text, masked, node, self_idx, env, methods, pnames,
                      test_params):
    start, end = node.body_open, node.body_end
    base_t_paths = node.parent_t_paths or {}
    t_paths, test_set, tp_idxs = {}, set(test_params), []
    for p_idx, pname in enumerate(pnames):
        if pname == "_":
            continue
        if pname in test_set:
            t_paths.setdefault(pname, []).append(
                (start, end, ((self_idx, p_idx), ())))
            tp_idxs.append(p_idx)
        else:
            t_paths.setdefault(pname, []).append((start, end, None))
    events = (
        [(m.start(), 0, m) for m in _GO_RUN.finditer(masked, start + 1, end)]
        + [(item[0], 1, item) for item in _go_assignments(masked, start + 1, end)]
    )
    events.sort(key=lambda entry: (entry[0], entry[1]))
    subtests = []
    for _, kind, payload in events:
        if kind == 0:
            _record_go_run(text, masked, payload, start, end, self_idx, env,
                           methods, subtests, t_paths, base_t_paths)
        else:
            _bind_t_path_assign(masked, payload, start, end, env,
                                t_paths, base_t_paths)
    return subtests, t_paths, tuple(tp_idxs)


def _rhs_callees(masked, start, end, asub, subtests, free_funcs, methods, env,
                 shadowed, pkg_callees, local_callees, child_closures,
                 iife_calls, func_returners):
    known, refs, seen_open = [], [], set()
    for ref in _GO_REF.finditer(masked, start, end):
        if _enclosing_sub_idx(subtests, ref.start()) != asub:
            continue
        targets, is_call = _go_ref_targets(
            masked, ref, free_funcs, methods, env, shadowed, pkg_callees,
            local_callees, allow_chain=True)
        if not targets:
            continue
        if is_call:
            open_p, close_p = _call_parens(masked, ref.end(), chain=True)
            if 0 <= open_p and open_p not in seen_open:
                seen_open.add(open_p)
                known.append(_CallSite(
                    ref.start(), open_p, close_p,
                    _call_arg_spans(masked, open_p, close_p),
                    "known", targets, (), (), None, False))
        else:
            refs.append((ref.start(), targets))
    known.extend(_iife_rhs_sites(
        masked, start, end, asub, subtests, child_closures, iife_calls,
        seen_open))
    found, site_args = [], {s.open_p: {} for s in known}
    for f_pos, idx in child_closures:
        if (idx not in iife_calls and start <= f_pos < end
                and _enclosing_sub_idx(subtests, f_pos) == asub):
            _place_rhs_target(known, site_args, found, f_pos, (idx,))
    for pos, targets in refs:
        _place_rhs_target(known, site_args, found, pos, targets)
    for site in sorted(known, key=lambda s: s.close_p - s.open_p):
        call_args = tuple((j, tuple(dict.fromkeys(vs)))
                          for j, vs in sorted(site_args[site.open_p].items()))
        ret_vals = [("ret", t, call_args) for t in site.targets
                    if isinstance(t, int) and t in func_returners]
        if ret_vals:
            _place_rhs_target(known, site_args, found, site.start, ret_vals)
    return found


def _recv_t_path(masked, dot_pos, bound, t_paths, base_t_paths):
    rname, rpos = _go_simple_ident(masked, dot_pos, bound)
    return _scope_lookup(t_paths, base_t_paths, rname, rpos) if rname else None


def _collect_call_sites(masked, start, end, subtests, free_funcs, methods, env,
                        shadowed, pkg_callees, flow, child_closures,
                        iife_calls, self_idx, t_paths, base_t_paths):
    sites, value_refs, seen_open = [], [], set()
    run_dots = {sub.dot_pos for sub in subtests}
    for sub in subtests:
        if sub.indirect:
            open_p = masked.find("(", sub.dot_pos, sub.run_end)
            if open_p >= 0:
                seen_open.add(open_p)
                sites.append(_CallSite(
                    sub.dot_pos, open_p, sub.run_end,
                    _call_arg_spans(masked, open_p, sub.run_end),
                    "t_run", (), (sub.owner, sub.rel), (), None, False))
    for f_pos, cidx in child_closures:
        if call := iife_calls.get(cidx):
            call_start, open_p, close_p = call
            if open_p not in seen_open:
                seen_open.add(open_p)
                sites.append(_make_iife_site(
                    masked, f_pos, call_start, open_p, close_p, cidx, end,
                    subtests, self_idx, t_paths, base_t_paths))
    for match in _GO_REF.finditer(masked, start + 1, end):
        pos = match.start()
        if (pos in run_dots
                or (match.group("dot") is None and match.group("name") == "func")
                or any(ls <= pos < le for ls, le in flow.lhs_spans)):
            continue
        targets, is_call = _go_ref_targets(
            masked, match, free_funcs, methods, env, shadowed, pkg_callees,
            flow.ref_callees.get(pos, {}), allow_chain=True)
        if targets and not is_call:
            value_refs.append((pos, targets))
            continue
        open_p, close_p = _call_parens(masked, match.end(), chain=bool(targets))
        if open_p < 0 or open_p in seen_open:
            continue
        seen_open.add(open_p)
        sites.append(_make_call_site(
            masked, match, open_p, close_p, targets, start, end, subtests,
            self_idx, t_paths, base_t_paths))
    return sites, value_refs


def _make_call_site(masked, match, open_p, close_p, targets, start, end,
                    subtests, self_idx, t_paths, base_t_paths):
    pos = match.start()
    is_dot = match.group("dot") is not None
    recv_tp = (_recv_t_path(masked, pos, start + 1, t_paths, base_t_paths)
               if is_dot else None)
    arg_t_paths = _call_arg_t_paths(
        masked, open_p, close_p, t_paths, base_t_paths)
    arg_tp = arg_t_paths[0][1] if arg_t_paths else None
    sub_idx = _enclosing_sub_idx(subtests, pos)
    fallback = ((subtests[sub_idx].owner, subtests[sub_idx].rel)
                if sub_idx is not None else ((self_idx, -1), ()))
    t_prefix = arg_tp or recv_tp or fallback
    if targets:
        kind = "known"
    elif not is_dot and match.group("name") in _GO_BUILTINS:
        kind = "noop"
    elif is_dot and recv_tp is not None:
        kind = "external" if match.group("name") == "Cleanup" else "noop"
    else:
        kind = "external"
    nxt = _skip_ws_fwd(masked, close_p + 1, end)
    chained = None
    if nxt < end and masked[nxt] == "(":
        close2 = _closing_masked(masked, nxt)
        if close2 >= 0:
            chained = (nxt, close2)
    return _CallSite(
        pos, open_p, close_p, _call_arg_spans(masked, open_p, close_p),
        kind, targets, t_prefix, arg_t_paths, chained,
        _preceded_by_kw(masked, pos - 1, "defer"))


def _go_body_calls(masked, start, end, subtests, free_funcs, methods, env,
                   shadowed, pkg_callees, func_returners, flow, child_closures,
                   iife_calls, self_idx, t_paths, base_t_paths, specialize):
    sites, value_refs = _collect_call_sites(
        masked, start, end, subtests, free_funcs, methods, env, shadowed,
        pkg_callees, flow, child_closures, iife_calls, self_idx, t_paths,
        base_t_paths)
    edges, rets = [], []
    site_args = {s.open_p: {} for s in sites if s.kind == "known"}
    items = [(f_pos, (cidx,), flow.closure_cells.get(cidx, {}))
             for f_pos, cidx in child_closures if cidx not in iife_calls]
    items.extend((pos, tgts, flow.ref_cells.get(pos, {}))
                 for pos, tgts in value_refs)
    for pos, tgts, pos_cells in items:
        sub_idx = _enclosing_sub_idx(subtests, pos)
        site, arg_idx = _enclosing_call(sites, pos)
        if _in_binding_only(pos, sub_idx, site, flow.binding_spans):
            continue
        cells = flow.exit_cells if (site and site.is_defer) else pos_cells
        _dispatch_value(
            pos, tgts, site, arg_idx, cells, flow.return_spans, site_args,
            edges, rets, self_idx, specialize)
    _emit_known_calls(
        masked, sites, site_args, flow, func_returners, t_paths, base_t_paths,
        edges, rets, self_idx, specialize)
    return list(dict.fromkeys(edges)), tuple(dict.fromkeys(rets))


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
            masked, match.start(), _after_type_args(masked, match.end()))):
        return (free_funcs[name],), is_call
    if name in pkg_callees and not _after_colon(masked, match.end()):
        return pkg_callees[name], is_call or _chain_is_call(masked, match.end())
    return (), False


def _add_go_path(paths, name, entry):
    entries = paths.setdefault(name, [])
    if entry not in entries:
        entries.append(entry)
