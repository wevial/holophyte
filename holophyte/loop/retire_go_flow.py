"""Flow-sensitive Go callback binding resolution for the retire pass."""
import re

from holophyte.loop.retire_go_types import (
    _BRACKETS,
    _assign_pairs,
    _closing_brace,
    _closing_masked,
    _go_inline_body_open,
    _go_range_end,
    _go_rhs_end,
    _go_var_block_items,
    _is_lit_brace,
    _is_shadowed,
    _skip_ws_back,
    _skip_ws_fwd,
    _split_top_spans,
    _top_level_eq,
)

_GO_REF = re.compile(r"(?P<dot>\.)?(?P<name>[A-Za-z_]\w*)")
_STMT_VAR = re.compile(
    r"var[ \t]+(?P<vnames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)")
_STMT_ASSIGN = re.compile(
    r"(?P<lhs>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*(?P<op>:=|=(?!=))")


def _enclosing_sub_idx(subtests, pos):
    return next((i for i in range(len(subtests) - 1, -1, -1)
                 if subtests[i][2] <= pos <= subtests[i][3]), None)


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


def _merge_callees(states, pkg_callees):
    keys = {k for st in states for k in st}
    merged = {}
    for k in keys:
        vals = []
        for st in states:
            vals.extend(st[k] if k in st else pkg_callees.get(k, ()))
        merged[k] = tuple(dict.fromkeys(vals))
    return merged


def _restore_scope(state, saved, declared):
    for name in declared:
        if name in saved:
            state[name] = saved[name]
        else:
            state.pop(name, None)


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
        self.closure_callees = {}
        self.binding_spans = set()
        self.lhs_spans = set()

    def _snapshot(self, start, end, state):
        snap = dict(state)
        for ref in _GO_REF.finditer(self.masked, start, end):
            self.ref_callees[ref.start()] = snap
        for f_pos, cidx in self.child_closures:
            if start <= f_pos < end:
                self.closure_callees[cidx] = snap

    def _eval_expr(self, start, end, state):
        pos = start
        for _, open_p, params_end, bopen, bend in _go_inline_func_spans(
                self.masked, start, end, self.closure_pos):
            self._snapshot(pos, bopen, state)
            saved = dict(state)
            pnames = [p for p in _param_names(
                self.masked, open_p + 1, params_end) if p != "_"]
            inner = dict(state)
            for pname in pnames:
                inner[pname] = ()
            state = self._eval_block(bopen + 1, bend, inner)
            _restore_scope(state, saved, pnames)
            pos = bend + 1
        self._snapshot(pos, end, state)
        return state

    def _apply_assign(self, lstart, lend, names, op, rhs_start, rhs_end,
                      state, declared):
        self.lhs_spans.add((lstart, lend))
        if rhs_start is None:
            for name in names:
                if name != "_":
                    if op in (":=", "var"):
                        declared.add(name)
                    state[name] = ()
            return state
        asub = _enclosing_sub_idx(self.subtests, rhs_start)
        self.binding_spans.add((rhs_start, rhs_end, asub))
        pairs, _ = _assign_pairs(self.masked, names, rhs_start, rhs_end)
        new_vals = {
            name: tuple(dict.fromkeys(
                self.rhs_callees(pstart, pend, asub, state)))
            for name, (pstart, pend) in pairs if name != "_"}
        state = self._eval_expr(rhs_start, rhs_end, state)
        for name in names:
            if name != "_":
                if op in (":=", "var"):
                    declared.add(name)
                state[name] = new_vals.get(name, ())
        return state

    def _eval_block(self, start, end, state):
        saved, declared = dict(state), set()
        out = self._eval_stmts(start, end, state, declared)
        _restore_scope(out, saved, declared)
        return out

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
        if parsed := _go_parse_assign(self.masked, i, stmt_end):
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
        saved, if_decl = dict(state), set()
        hdr_state = self._eval_stmts(pos + 2, hdr_open, dict(state), if_decl)
        then_out = self._eval_block(hdr_open + 1, then_close, dict(hdr_state))
        else_out, next_i = self._eval_else(then_close, end, hdr_state)
        merged = _merge_callees((then_out, else_out), self.pkg_callees)
        _restore_scope(merged, saved, if_decl)
        return merged, next_i

    def _eval_else(self, then_close, end, hdr_state):
        nxt = _skip_ws_fwd(self.masked, then_close + 1, end)
        if not re.match(r"else\b", self.masked[nxt:end]):
            return dict(hdr_state), then_close + 1
        after = _skip_ws_fwd(self.masked, nxt + 4, end)
        if re.match(r"if\b", self.masked[after:end]):
            return self._eval_if(after, end, dict(hdr_state))
        if after < end and self.masked[after] == "{":
            else_close = _closing_brace(self.masked, after, end)
            return (self._eval_block(after + 1, else_close, dict(hdr_state)),
                    else_close + 1)
        return dict(hdr_state), after

    def _eval_for(self, pos, end, state):
        hdr_open = _flow_body_open(self.masked, pos + 3, end, self.env)
        if hdr_open < 0:
            stmt_end = _go_stmt_span(self.masked, pos, end)
            return self._eval_expr(pos, stmt_end, state), max(stmt_end + 1, pos + 1)
        loop_close = _closing_brace(self.masked, hdr_open, end)
        saved, for_decl = dict(state), set()
        parts = _split_top_spans(self.masked, pos + 3, hdr_open, ";")
        cur = (self._eval_stmts(*parts[0], dict(state), for_decl)
               if len(parts) == 3
               else self._eval_stmts(pos + 3, hdr_open, dict(state), for_decl))
        for _ in range(4):
            body_in = (self._eval_expr(*parts[1], dict(cur))
                       if len(parts) == 3 else dict(cur))
            body_out = self._eval_block(hdr_open + 1, loop_close, body_in)
            if len(parts) == 3:
                body_out = self._eval_stmts(*parts[2], body_out, for_decl)
            merged = _merge_callees((cur, body_out), self.pkg_callees)
            if merged == cur:
                break
            cur = merged
        _restore_scope(cur, saved, for_decl)
        return cur, loop_close + 1

    def _eval_switch(self, pos, end, state):
        hdr_open = _flow_body_open(self.masked, pos + 6, end, self.env)
        if hdr_open < 0:
            stmt_end = _go_stmt_span(self.masked, pos, end)
            return self._eval_expr(pos, stmt_end, state), max(stmt_end + 1, pos + 1)
        sw_close = _closing_brace(self.masked, hdr_open, end)
        saved, sw_decl = dict(state), set()
        base = self._eval_stmts(pos + 6, hdr_open, dict(state), sw_decl)
        exits, has_default, carry = [], False, None
        for is_def, hs, he, bs, be, falls in _go_switch_clauses(
                self.masked, hdr_open + 1, sw_close):
            has_default = has_default or is_def
            entry = (dict(base) if carry is None
                     else _merge_callees((base, carry), self.pkg_callees))
            c_saved, c_decl = dict(entry), set()
            out = self._eval_stmts(hs, he, entry, c_decl)
            out = self._eval_stmts(bs, be, out, c_decl)
            _restore_scope(out, c_saved, c_decl)
            if falls:
                carry = out
            else:
                exits.append(out)
                carry = None
        if carry is not None:
            exits.append(carry)
        if not has_default or not exits:
            exits.append(dict(base))
        merged = _merge_callees(exits, self.pkg_callees)
        _restore_scope(merged, saved, sw_decl)
        return merged, sw_close + 1


def _go_local_callees(masked, start, end, subtests, env, shadowed,
                      pkg_callees, parent_callees, child_closures,
                      rhs_callees):
    init = {k: v for k, v in parent_callees.items()
            if not _is_shadowed(shadowed, k, start)}
    flow = _CalleeFlow(masked, subtests, env, pkg_callees, child_closures,
                       rhs_callees)
    flow._eval_stmts(start + 1, end, init, set())
    return (flow.ref_callees, flow.closure_callees,
            flow.binding_spans, flow.lhs_spans)
