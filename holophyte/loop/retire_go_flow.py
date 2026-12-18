"""Flow-sensitive Go callback binding resolution for the retire pass."""
import re
from typing import NamedTuple

from holophyte.loop.retire_go_types import (
    _BRACKETS,
    _assign_pairs,
    _closing_brace,
    _closing_masked,
    _go_inline_body_open,
    _go_range_end,
    _go_rhs_end,
    _go_simple_ident,
    _go_var_block_items,
    _ident_back,
    _is_lit_brace,
    _is_shadowed,
    _scope_lookup,
    _skip_ws_back,
    _skip_ws_fwd,
    _split_go_named_param,
    _split_top_spans,
    _top_level_eq,
)

_GO_REF = re.compile(r"(?P<dot>\.)?(?P<name>[A-Za-z_]\w*)")
_GO_BUILTINS = frozenset({
    "append", "cap", "clear", "close", "complex", "copy", "delete", "imag",
    "len", "make", "max", "min", "new", "panic", "print", "println", "real",
    "recover",
})
_STMT_VAR = re.compile(
    r"var[ \t]+(?P<vnames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)")
_STMT_ASSIGN = re.compile(
    r"(?P<lhs>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*(?P<op>:=|=(?!=))")


class _CallSite(NamedTuple):
    start: int
    open_p: int
    close_p: int
    args: tuple
    kind: str
    targets: tuple
    t_prefix: tuple
    arg_t_paths: tuple
    chained: tuple | None
    is_defer: bool


class _FlowResult(NamedTuple):
    ref_callees: dict
    ref_cells: dict
    closure_bindings: dict
    closure_cells: dict
    exit_cells: dict
    binding_spans: set
    lhs_spans: set
    return_spans: set


def _enclosing_sub_idx(subtests, pos):
    return next((i for i in range(len(subtests) - 1, -1, -1)
                 if subtests[i].dot_pos <= pos <= subtests[i].run_end), None)


def _go_param_spec(masked, start, end):
    names, pending, variadic = [], [], False
    for pstart, pend in _split_top_spans(masked, start, end, ","):
        raw = masked[pstart:pend].strip()
        if not raw:
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", raw):
            pending.append(raw)
        elif parsed := _split_go_named_param(raw):
            names.extend((*pending, parsed[0]))
            variadic = variadic or parsed[2].startswith("...")
            pending.clear()
        else:
            variadic = variadic or raw.startswith("...")
            pending.clear()
    return tuple(names), variadic


def _param_names(masked, start, end):
    return list(_go_param_spec(masked, start, end)[0])


def _param_index(spec, arg_idx):
    pnames, variadic = spec
    if not pnames:
        return None
    if arg_idx < len(pnames):
        return arg_idx
    return len(pnames) - 1 if variadic else None


def _skip_bracket(masked, i, limit):
    close = _closing_masked(masked, i)
    return limit if close < 0 or close >= limit else close + 1


def _at_word(masked, i, start, limit, word):
    end = i + len(word)
    return (masked.startswith(word, i)
            and (i == start or not (masked[i - 1].isalnum() or masked[i - 1] == "_"))
            and (end >= limit or not (masked[end].isalnum() or masked[end] == "_")))


def _flow_body_open(masked, start, limit, env):
    i = _skip_ws_fwd(masked, start, limit)
    while i < limit:
        ch = masked[i]
        if ch == "}":
            return -1
        if ch in "([":
            i = _skip_bracket(masked, i, limit)
        elif masked[i:i + 2] == ":=":
            i = _go_rhs_end(masked, i + 2, limit)
        elif ch == "r" and _at_word(masked, i, start, limit, "range"):
            i = _go_range_end(masked, i + 5, limit)
        elif ch == "{":
            if not _is_lit_brace(masked, i, env):
                return i
            i = _skip_bracket(masked, i, limit)
        else:
            i += 1
    return -1


def _go_stmt_span(masked, start, limit):
    depth = 0
    for i in range(start, limit):
        ch = masked[i]
        depth += _BRACKETS.get(ch, 0)
        if depth < 0:
            return i
        if depth != 0:
            continue
        if ch == ";" or (ch == ":" and masked[i:i + 2] != ":="):
            return i
        if ch == "\n":
            prev = _skip_ws_back(masked, i - 1)
            if prev < start or masked[prev] not in "=,.":
                return i
    return limit


def _go_parse_assign(masked, start, end):
    if m := _STMT_VAR.match(masked, start, end):
        lstart, lend = m.start("vnames"), m.end("vnames")
        names = [n.strip() for n in m["vnames"].split(",")]
        eq_pos = _top_level_eq(masked, lend, end)
        rhs = (eq_pos + 1, end) if eq_pos is not None else (None, None)
        return lstart, lend, names, "var", *rhs
    if m := _STMT_ASSIGN.match(masked, start, end):
        names = [n.strip() for n in m["lhs"].split(",")]
        return m.start("lhs"), m.end("lhs"), names, m["op"], m.end(), end
    return None


def _top_level_colon(masked, start, end):
    depth = 0
    for i in range(start, end):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0 and masked[i] == ":" and masked[i:i + 2] != ":=":
            return i
    return -1


def _go_switch_clauses(masked, start, end):
    marks, depth = [], 0
    for i in range(start, end):
        depth += _BRACKETS.get(masked[i], 0)
        if depth != 0:
            continue
        if masked[i] == "c" and _at_word(masked, i, start, end, "case"):
            marks.append((False, i, i + 4))
        elif masked[i] == "d" and _at_word(masked, i, start, end, "default"):
            marks.append((True, i, i + 7))
    clauses = []
    for idx, (is_def, _, kw_end) in enumerate(marks):
        clause_end = marks[idx + 1][1] if idx + 1 < len(marks) else end
        colon = _top_level_colon(masked, kw_end, clause_end)
        if colon < 0:
            continue
        body_tail = masked[colon + 1:clause_end].rstrip(" \t\r\n;")
        falls = bool(re.search(r"\bfallthrough$", body_tail))
        clauses.append((is_def, kw_end, colon, colon + 1, clause_end, falls))
    return clauses


def _go_inline_func_spans(masked, start, end, skip_positions):
    found, prev_end = [], start
    for match in re.finditer(r"\bfunc\s*\(", masked[start:end]):
        f_pos = start + match.start()
        if f_pos < prev_end or f_pos in skip_positions:
            continue
        prev = _skip_ws_back(masked, f_pos - 1)
        if prev >= 0 and masked[prev] == "]":
            continue
        open_p = start + match.end() - 1
        params_end = _closing_masked(masked, open_p)
        bopen = (_go_inline_body_open(masked, params_end, end)
                 if 0 <= params_end < end else -1)
        bend = _closing_brace(masked, bopen, end) if 0 <= bopen < end else -1
        if 0 <= bopen < bend < end:
            found.append((f_pos, open_p, params_end, bopen, bend))
            prev_end = bend + 1
    return found


def _env_view(bindings, cells):
    return {name: cells.get(slot, ()) for name, slot in bindings.items()}


def _copy_state(state):
    return dict(state[0]), dict(state[1])


def _merge_states(states, pkg_callees):
    bindings = {}
    for b, _ in states:
        bindings.update(b)
    slots = {slot for _, c in states for slot in c}
    cells = {}
    for slot in slots:
        vals = []
        for _, c in states:
            if slot in c:
                vals.extend(c[slot])
            elif slot[0] == "pkg":
                vals.extend(pkg_callees.get(slot[1], ()))
        cells[slot] = tuple(dict.fromkeys(vals))
    return bindings, cells


def _restore_scope(bindings, saved, declared):
    for name in declared:
        if name in saved:
            bindings[name] = saved[name]
        else:
            bindings.pop(name, None)


class _CalleeFlow:
    def __init__(self, masked, subtests, env, pkg_callees, child_closures,
                 rhs_callees):
        self.masked = masked
        self.subtests = subtests
        self.env = env
        self.pkg_callees = pkg_callees
        self.child_closures = child_closures
        self.closure_pos = {f_pos for f_pos, _ in child_closures}
        self.rhs_callees = rhs_callees
        self.ref_callees = {}
        self.ref_cells = {}
        self.closure_bindings = {}
        self.closure_cells = {}
        self.binding_spans = set()
        self.lhs_spans = set()
        self.return_spans = set()
        self.inline_depth = 0

    def _snapshot(self, start, end, state):
        bindings, cells = state
        view = _env_view(bindings, cells)
        b_snap, c_snap = dict(bindings), dict(cells)
        for ref in _GO_REF.finditer(self.masked, start, end):
            pos = ref.start()
            self.ref_callees[pos] = view
            self.ref_cells[pos] = c_snap
        for f_pos, cidx in self.child_closures:
            if start <= f_pos < end:
                self.closure_bindings[cidx] = b_snap
                self.closure_cells[cidx] = c_snap

    def _eval_expr(self, start, end, state):
        pos = start
        for _, open_p, params_end, bopen, bend in _go_inline_func_spans(
                self.masked, start, end, self.closure_pos):
            self._snapshot(pos, bopen, state)
            bindings, cells = state
            saved = dict(bindings)
            pnames = [p for p in _param_names(
                self.masked, open_p + 1, params_end) if p != "_"]
            inner_b, inner_c = dict(bindings), dict(cells)
            for pname in pnames:
                slot = (open_p, pname)
                inner_b[pname] = slot
                inner_c[slot] = ()
            self.inline_depth += 1
            inner_b, inner_c = self._eval_block(
                bopen + 1, bend, (inner_b, inner_c))
            self.inline_depth -= 1
            _restore_scope(inner_b, saved, pnames)
            state = (inner_b, inner_c)
            pos = bend + 1
        self._snapshot(pos, end, state)
        return state

    def _write_var(self, bindings, cells, declared, lstart, name, op, val):
        if op in (":=", "var") and name not in declared:
            declared.add(name)
            slot = (lstart, name)
            bindings[name] = slot
        elif name in bindings:
            slot = bindings[name]
        else:
            slot = ("pkg", name)
            bindings[name] = slot
        cells[slot] = val

    def _apply_assign(self, lstart, lend, names, op, rhs_start, rhs_end,
                      state, declared):
        self.lhs_spans.add((lstart, lend))
        bindings, cells = state
        if rhs_start is None:
            for name in names:
                if name != "_":
                    self._write_var(bindings, cells, declared, lstart, name,
                                    op, ())
            return bindings, cells
        asub = _enclosing_sub_idx(self.subtests, rhs_start)
        self.binding_spans.add((rhs_start, rhs_end, asub))
        pairs, _ = _assign_pairs(self.masked, names, rhs_start, rhs_end)
        view = _env_view(bindings, cells)
        new_vals = {
            name: tuple(dict.fromkeys(
                self.rhs_callees(pstart, pend, asub, view)))
            for name, (pstart, pend) in pairs if name != "_"}
        bindings, cells = self._eval_expr(rhs_start, rhs_end, (bindings, cells))
        for name in names:
            if name != "_":
                self._write_var(bindings, cells, declared, lstart, name,
                                op, new_vals.get(name, ()))
        return bindings, cells

    def _eval_block(self, start, end, state):
        saved, declared = dict(state[0]), set()
        bindings, cells = self._eval_stmts(start, end, state, declared)
        _restore_scope(bindings, saved, declared)
        return bindings, cells

    def _eval_stmts(self, start, end, state, declared):
        i = start
        while i < end:
            while i < end and self.masked[i] in " \t\r\n;":
                i += 1
            if i >= end:
                break
            if self.masked[i] == "{":
                close = _closing_brace(self.masked, i, end)
                state = self._eval_block(i + 1, close, state)
                i = close + 1
            elif m := re.match(r"[A-Za-z_]\w*[ \t]*:(?!=)", self.masked[i:end]):
                i += m.end()
            elif ctrl := self._eval_ctrl(i, end, state):
                state, i = ctrl
            else:
                state, i = self._eval_regular(i, end, state, declared)
        return state

    def _eval_ctrl(self, i, end, state):
        tail = self.masked[i:end]
        if re.match(r"if\b", tail):
            return self._eval_if(i, end, state)
        if re.match(r"for\b", tail):
            return self._eval_for(i, end, state)
        if re.match(r"(?:switch|select)\b", tail):
            return self._eval_switch(i, end, state)
        return None

    def _eval_regular(self, i, end, state, declared):
        if m := re.match(r"var\s*\(", self.masked[i:end]):
            close = _closing_masked(self.masked, i + m.end() - 1)
            if close < 0 or close > end:
                return state, end
            for ls, le, names, _, op, rs, re_ in _go_var_block_items(
                    self.masked, i + m.end() - 1, close):
                state = self._apply_assign(ls, le, names, op, rs, re_,
                                           state, declared)
            return state, close + 1
        stmt_end = _go_stmt_span(self.masked, i, end)
        if (self.inline_depth == 0
                and re.match(r"return\b", self.masked[i:stmt_end])):
            self.return_spans.add((i + 6, stmt_end))
            state = self._eval_expr(i, stmt_end, state)
        elif parsed := _go_parse_assign(self.masked, i, stmt_end):
            state = self._apply_assign(*parsed, state, declared)
        else:
            state = self._eval_expr(i, stmt_end, state)
        return state, max(stmt_end + 1, i + 1)

    def _eval_if(self, pos, end, state):
        hdr_open = _flow_body_open(self.masked, pos + 2, end, self.env)
        if hdr_open < 0:
            stmt_end = _go_stmt_span(self.masked, pos, end)
            return self._eval_expr(pos, stmt_end, state), max(stmt_end + 1, pos + 1)
        then_close = _closing_brace(self.masked, hdr_open, end)
        saved, if_decl = dict(state[0]), set()
        hdr_state = self._eval_stmts(pos + 2, hdr_open, _copy_state(state), if_decl)
        then_out = self._eval_block(hdr_open + 1, then_close, _copy_state(hdr_state))
        else_out, next_i = self._eval_else(then_close, end, hdr_state)
        merged_b, merged_c = _merge_states((then_out, else_out), self.pkg_callees)
        _restore_scope(merged_b, saved, if_decl)
        return (merged_b, merged_c), next_i

    def _eval_else(self, then_close, end, hdr_state):
        nxt = _skip_ws_fwd(self.masked, then_close + 1, end)
        if not re.match(r"else\b", self.masked[nxt:end]):
            return _copy_state(hdr_state), then_close + 1
        after = _skip_ws_fwd(self.masked, nxt + 4, end)
        if re.match(r"if\b", self.masked[after:end]):
            return self._eval_if(after, end, _copy_state(hdr_state))
        if after < end and self.masked[after] == "{":
            else_close = _closing_brace(self.masked, after, end)
            return (self._eval_block(after + 1, else_close, _copy_state(hdr_state)),
                    else_close + 1)
        return _copy_state(hdr_state), after

    def _eval_for(self, pos, end, state):
        hdr_open = _flow_body_open(self.masked, pos + 3, end, self.env)
        if hdr_open < 0:
            stmt_end = _go_stmt_span(self.masked, pos, end)
            return self._eval_expr(pos, stmt_end, state), max(stmt_end + 1, pos + 1)
        loop_close = _closing_brace(self.masked, hdr_open, end)
        saved, for_decl = dict(state[0]), set()
        parts = _split_top_spans(self.masked, pos + 3, hdr_open, ";")
        cur = (self._eval_stmts(*parts[0], _copy_state(state), for_decl)
               if len(parts) == 3
               else self._eval_stmts(pos + 3, hdr_open, _copy_state(state), for_decl))
        for _ in range(4):
            body_in = (self._eval_expr(*parts[1], _copy_state(cur))
                       if len(parts) == 3 else _copy_state(cur))
            body_out = self._eval_block(hdr_open + 1, loop_close, body_in)
            if len(parts) == 3:
                body_out = self._eval_stmts(*parts[2], body_out, for_decl)
            merged = _merge_states((cur, body_out), self.pkg_callees)
            if merged == cur:
                break
            cur = merged
        _restore_scope(cur[0], saved, for_decl)
        return cur, loop_close + 1

    def _eval_switch(self, pos, end, state):
        hdr_open = _flow_body_open(self.masked, pos + 6, end, self.env)
        if hdr_open < 0:
            stmt_end = _go_stmt_span(self.masked, pos, end)
            return self._eval_expr(pos, stmt_end, state), max(stmt_end + 1, pos + 1)
        is_select = self.masked.startswith("select", pos)
        sw_close = _closing_brace(self.masked, hdr_open, end)
        saved, sw_decl = dict(state[0]), set()
        base = self._eval_stmts(pos + 6, hdr_open, _copy_state(state), sw_decl)
        exits, has_default, carry = [], False, None
        for is_def, hs, he, bs, be, falls in _go_switch_clauses(
                self.masked, hdr_open + 1, sw_close):
            has_default = has_default or is_def
            entry = (_copy_state(base) if carry is None
                     else _merge_states((base, carry), self.pkg_callees))
            c_saved, c_decl = dict(entry[0]), set()
            out = self._eval_stmts(hs, he, entry, c_decl)
            out = self._eval_stmts(bs, be, out, c_decl)
            _restore_scope(out[0], c_saved, c_decl)
            if falls:
                carry = out
            else:
                exits.append(out)
                carry = None
        if carry is not None:
            exits.append(carry)
        if (not is_select and not has_default) or not exits:
            exits.append(_copy_state(base))
        merged_b, merged_c = _merge_states(exits, self.pkg_callees)
        _restore_scope(merged_b, saved, sw_decl)
        return (merged_b, merged_c), sw_close + 1


def _go_local_callees(masked, start, end, subtests, env, shadowed,
                      pkg_callees, parent_callees, child_closures,
                      rhs_callees, self_idx, pnames, test_params):
    bindings, cells = {}, {}
    for k, v in parent_callees.items():
        if not _is_shadowed(shadowed, k, start):
            slot = ("parent", k)
            bindings[k] = slot
            cells[slot] = v
    test_set = set(test_params)
    for p_idx, pname in enumerate(pnames):
        if pname != "_" and pname not in test_set:
            slot = ("param_slot", pname)
            bindings[pname] = slot
            cells[slot] = (("param", self_idx, p_idx),)
    flow = _CalleeFlow(masked, subtests, env, pkg_callees, child_closures,
                       rhs_callees)
    _, exit_cells = flow._eval_stmts(start + 1, end, (bindings, cells), set())
    return _FlowResult(
        flow.ref_callees, flow.ref_cells, flow.closure_bindings,
        flow.closure_cells, exit_cells, flow.binding_spans, flow.lhs_spans,
        flow.return_spans)


def _closure_snap(cidx, node_idx, cells, all_closure_bindings, nodes):
    c_bind = all_closure_bindings.get(cidx)
    if c_bind is None:
        return {}
    snap = {slot[1]: val for slot, val in cells.items()
            if slot[0] == "pkg" and slot[1] not in c_bind}
    if nodes[cidx].parent_idx == node_idx:
        for name, slot in c_bind.items():
            if slot in cells:
                snap[name] = cells[slot]
    else:
        for name in c_bind:
            if ("parent", name) in cells:
                snap[name] = cells[("parent", name)]
    return snap


def _is_node_ancestor(nodes, anc, desc):
    cur = nodes[desc].parent_idx
    while cur is not None:
        if cur == anc:
            return True
        cur = nodes[cur].parent_idx
    return False


def _snap_val_valid(val, cidx, nodes):
    if isinstance(val, int):
        return True
    if val[0] == "param":
        return _is_node_ancestor(nodes, val[1], cidx)
    if val[0] == "ret":
        return all(_snap_val_valid(v, cidx, nodes)
                   for _, vs in val[2] for v in vs)
    return True


def _filter_closure_snap(snap, cidx, nodes):
    return {
        name: tuple(v for v in vals if _snap_val_valid(v, cidx, nodes))
        for name, vals in snap.items()
    }


def _specialize_target(tgt, self_idx, cells, specialize):
    if isinstance(tgt, int):
        return specialize(tgt, self_idx, cells)
    if tgt[0] == "ret":
        new_args = tuple(
            (j, tuple(dict.fromkeys(
                _specialize_target(v, self_idx, cells, specialize)
                for v in vals)))
            for j, vals in tgt[2])
        return ("ret", tgt[1], new_args)
    return tgt


def _call_parens(masked, pos, *, chain=False):
    i, n = pos, len(masked)
    while i < n:
        i = _skip_ws_fwd(masked, i, n)
        if i < n and masked[i] == "(":
            close = _closing_masked(masked, i)
            return (i, close) if close >= 0 else (-1, -1)
        if i < n and masked[i] == "[":
            close = _closing_masked(masked, i)
            if close < 0:
                return -1, -1
            i = close + 1
        elif chain and i < n and masked[i] == ".":
            i = _skip_ws_fwd(masked, i + 1, n)
            m = re.match(r"[A-Za-z_]\w*", masked[i:])
            if not m:
                return -1, -1
            i += m.end()
        else:
            return -1, -1
    return -1, -1


def _call_arg_spans(masked, open_p, close_p):
    return tuple(_split_top_spans(masked, open_p + 1, close_p, ","))


def _enclosing_call(call_sites, pos):
    best = None
    for site in call_sites:
        if site.open_p < pos < site.close_p and (
                best is None
                or site.close_p - site.open_p < best.close_p - best.open_p):
            best = site
    if best is None:
        return None, -1
    for idx, (astart, aend) in enumerate(best.args):
        if astart <= pos < aend:
            return best, idx
    return best, -1


def _place_rhs_target(known, site_args, found, pos, targets):
    site, arg_idx = _enclosing_call(known, pos)
    if site is not None and arg_idx >= 0:
        site_args[site.open_p].setdefault(arg_idx, []).extend(targets)
    elif site is None:
        found.extend(targets)


def _call_arg_t_paths(masked, open_p, close_p, t_paths, base_t_paths):
    found = []
    for idx, (astart, aend) in enumerate(
            _split_top_spans(masked, open_p + 1, close_p, ",")):
        rname, rpos = _go_simple_ident(masked, aend, astart, whole=True)
        if rname:
            val = _scope_lookup(t_paths, base_t_paths, rname, rpos)
            if val is not None:
                found.append((idx, val))
    return tuple(found)


def _in_binding_only(pos, sub_idx, site, binding_spans):
    if not any(rs <= pos < re_ and sub_idx == asub
               for rs, re_, asub in binding_spans):
        return False
    return site is None or not any(
        rs <= site.open_p < re_ for rs, re_, _ in binding_spans)


def _dispatch_value(pos, tgts, site, arg_idx, cells, return_spans, site_args,
                    edges, rets, self_idx, specialize):
    spec_tgts = [_specialize_target(t, self_idx, cells, specialize)
                 for t in tgts]
    if site is not None:
        if site.kind == "known" and arg_idx >= 0:
            site_args[site.open_p].setdefault(arg_idx, []).extend(spec_tgts)
        elif (site.kind == "t_run" and arg_idx == 1) or site.kind == "external":
            for tgt in spec_tgts:
                edges.append((site.t_prefix[0], site.t_prefix[1], tgt, (), ()))
    elif any(rs <= pos < re_ for rs, re_ in return_spans):
        rets.extend(spec_tgts)


def _emit_known_calls(masked, sites, site_args, flow, func_returners, t_paths,
                      base_t_paths, edges, rets, self_idx, specialize):
    known = sorted((s for s in sites if s.kind == "known"),
                   key=lambda s: s.close_p - s.open_p)
    for site in known:
        call_args = tuple((j, tuple(dict.fromkeys(vs)))
                          for j, vs in sorted(site_args[site.open_p].items()))
        cells = (flow.exit_cells if site.is_defer
                 else flow.ref_cells.get(site.start, {}))
        for tgt in site.targets:
            spec_tgt = _specialize_target(tgt, self_idx, cells, specialize)
            edges.append((site.t_prefix[0], site.t_prefix[1], spec_tgt,
                          call_args, site.arg_t_paths))
        ret_vals = [("ret", t, call_args) for t in site.targets
                    if isinstance(t, int) and t in func_returners]
        if not ret_vals:
            continue
        if site.chained is not None:
            ch_tps = _call_arg_t_paths(masked, site.chained[0], site.chained[1],
                                       t_paths, base_t_paths)
            ctp = ch_tps[0][1] if ch_tps else site.t_prefix
            for rv in ret_vals:
                edges.append((ctp[0], ctp[1], rv, (), ch_tps))
        outer, outer_idx = _enclosing_call(sites, site.start)
        _dispatch_value(
            site.start, ret_vals, outer, outer_idx, cells, flow.return_spans,
            site_args, edges, rets, self_idx, specialize)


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


def _after_type_args(masked, pos):
    j = pos
    while j < len(masked) and masked[j] in " \t":
        j += 1
    if j < len(masked) and masked[j] == "[":
        close = _closing_masked(masked, j)
        return close + 1 if close >= 0 else len(masked)
    return pos


def _after_call_open(masked, pos):
    j = _skip_ws_fwd(masked, _after_type_args(masked, pos))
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


def _bind_param_vals_inner(callee, call_args, param_vals, ret_targets,
                           param_specs, closure_owners, active, memo):
    if not call_args:
        return (), False
    spec = param_specs[callee]
    grouped, cycled = {}, False
    for arg_idx, vals in call_args:
        p_idx = _param_index(spec, arg_idx)
        if p_idx is None:
            continue
        bucket = grouped.setdefault(p_idx, [])
        for val in vals:
            res, hit = _resolve_one(
                val, param_vals, ret_targets, param_specs, closure_owners,
                active, memo)
            bucket.extend(res)
            cycled = cycled or hit
    return tuple((p_idx, tuple(sorted(dict.fromkeys(vs))))
                 for p_idx, vs in sorted(grouped.items()) if vs), cycled


def _resolve_one(cur, pvals, ret_targets, param_specs, closure_owners,
                 active, memo):
    if isinstance(cur, int):
        return (cur,), False
    key = (cur, pvals)
    if key in memo:
        return memo[key], False
    if key in active:
        return (), True
    active.add(key)
    out, cycled = [], False
    if cur[0] == "param":
        for val in dict(pvals).get((cur[1], cur[2]), ()):
            res, hit = _resolve_one(
                val, pvals, ret_targets, param_specs, closure_owners,
                active, memo)
            out.extend(res)
            cycled = cycled or hit
    elif cur[0] == "ret":
        _, fn_idx, raw_args = cur
        bound, cycled = _bind_param_vals_inner(
            fn_idx, raw_args, pvals, ret_targets, param_specs, closure_owners,
            active, memo)
        sub_pvals = {k: v for k, v in pvals if k[0] in closure_owners}
        for p_idx, vals in bound:
            sub_pvals[(fn_idx, p_idx)] = vals
        sub_key = tuple(sorted(sub_pvals.items()))
        for rt in ret_targets[fn_idx]:
            res, hit = _resolve_one(
                rt, sub_key, ret_targets, param_specs, closure_owners,
                active, memo)
            out.extend(res)
            cycled = cycled or hit
    active.remove(key)
    result = tuple(dict.fromkeys(out))
    if not cycled:
        memo[key] = result
    return result, cycled


def _resolve_targets(target, param_vals, ret_targets, param_specs,
                     closure_owners):
    res, _ = _resolve_one(
        target, param_vals, ret_targets, param_specs, closure_owners,
        set(), {})
    return res


def _bind_param_vals(callee, call_args, param_vals, ret_targets, param_specs,
                     closure_owners):
    bound, _ = _bind_param_vals_inner(
        callee, call_args, param_vals, ret_targets, param_specs,
        closure_owners, set(), {})
    return bound


def _node_frame_map(idx, prefix, t_frames, cframes, test_param_idxs):
    frame_map = dict(cframes)
    frame_map[(idx, -1)] = prefix
    t_dict = dict(t_frames)
    for p_idx in test_param_idxs[idx]:
        frame_map[(idx, p_idx)] = t_dict.get(p_idx, prefix)
    for p_idx, path in t_frames:
        frame_map[(idx, p_idx)] = path
    return frame_map


def _walk_go_paths(start_idx, start_prefix, subtests, edges, ret_targets,
                   param_specs, test_param_idxs, closure_owners, paths,
                   add_path):
    seen, active = set(), set()
    work = [(start_idx, start_prefix, (), (), (), None)]
    while work:
        idx, prefix, t_frames, cframes, pvals, it = work[-1]
        if it is None:
            state = (idx, prefix, t_frames, cframes, pvals)
            if state in seen:
                work.pop()
                continue
            seen.add(state)
            active.add((idx, pvals))
            frame_map = _node_frame_map(
                idx, prefix, t_frames, cframes, test_param_idxs)
            for sub in subtests[idx]:
                if sub.name is not None:
                    add_path(paths, sub.name,
                             frame_map.get(sub.owner, prefix) + sub.rel)
            work[-1] = (idx, prefix, t_frames, cframes, pvals, iter(edges[idx]))
            continue
        nxt = next(it, None)
        if nxt is None:
            active.remove((idx, pvals))
            work.pop()
            continue
        _push_walk_edge(idx, prefix, t_frames, cframes, pvals, nxt,
                        ret_targets, param_specs, test_param_idxs,
                        closure_owners, active, work)


def _push_walk_edge(idx, prefix, t_frames, cframes, pvals, edge, ret_targets,
                    param_specs, test_param_idxs, closure_owners, active, work):
    p_owner, p_rel, raw_callee, call_args, arg_t_paths = edge
    frame_map = _node_frame_map(idx, prefix, t_frames, cframes, test_param_idxs)
    callee_prefix = frame_map.get(p_owner, prefix) + p_rel
    next_cframes = (tuple(sorted(frame_map.items()))
                    if idx in closure_owners else cframes)
    kept_pvals = {k: v for k, v in pvals if k[0] in closure_owners}
    for callee in _resolve_targets(raw_callee, pvals, ret_targets, param_specs,
                                   closure_owners):
        spec = param_specs[callee]
        callee_t_frames = tuple(sorted({
            p_idx: frame_map.get(a_owner, prefix) + a_rel
            for arg_idx, (a_owner, a_rel) in arg_t_paths
            if (p_idx := _param_index(spec, arg_idx)) is not None
        }.items()))
        bound = _bind_param_vals(
            callee, call_args, pvals, ret_targets, param_specs, closure_owners)
        cal_pvals = dict(kept_pvals)
        for p_idx, vals in bound:
            cal_pvals[(callee, p_idx)] = vals
        next_pvals = tuple(sorted(cal_pvals.items()))
        if (callee, next_pvals) not in active:
            work.append((callee, callee_prefix, callee_t_frames, next_cframes,
                         next_pvals, None))
