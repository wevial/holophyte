"""Go type, struct field, and receiver resolution for the retire pass."""
import re
from typing import NamedTuple

_BRACKETS = {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}
_GO_ASSIGN = re.compile(
    r"\bvar[ \t]+(?P<vnames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)"
    r"|(?P<lhs>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*"
    r"(?P<op>:=|(?<![=!<>])=(?!=))")
_GO_NAMED_DECL = re.compile(
    r"^\s*(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+(?P<typ>.+?)\s*$",
    re.S)


class _GoEnv(NamedTuple):
    vars: dict
    fields: dict
    embeds: dict
    returns: dict
    types: frozenset
    structs: dict


def _split_top_spans(masked, start, end, seps):
    spans, pos, depth = [], start, 0
    for i in range(start, end):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0 and masked[i] in seps:
            spans.append((pos, i))
            pos = i + 1
    spans.append((pos, end))
    return spans


def _closing_masked(masked, open_pos):
    depth = 0
    for i in range(open_pos, len(masked)):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0:
            return i
    return -1


def _matching_open(masked, close_pos, target=0, bound=0):
    depth = 0
    for i in range(close_pos, bound - 1, -1):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == target:
            return i
    return -1


def _ident_back(masked, end):
    if end < 0 or not (masked[end].isalnum() or masked[end] == "_"):
        return None, end
    k = end
    while k >= 0 and (masked[k].isalnum() or masked[k] == "_"):
        k -= 1
    return masked[k + 1:end + 1], k


def _preceded_by_kw(masked, end, kw):
    name, _ = _ident_back(masked, _skip_ws_back(masked, end))
    return name == kw


def _skip_ws_back(masked, i):
    while i >= 0 and masked[i] in " \t\r\n":
        i -= 1
    return i


def _skip_ws_fwd(masked, i, limit=None):
    limit = len(masked) if limit is None else limit
    while i < limit and masked[i] in " \t\r\n":
        i += 1
    return i


def _skip_ws_and_brackets_back(masked, i):
    i = _skip_ws_back(masked, i)
    if i >= 0 and masked[i] == "]":
        return _skip_ws_back(masked, _matching_open(masked, i) - 1)
    return i


def _go_struct_info(masked, start, end, base_types, base_structs):
    found = {}
    for match in re.finditer(r"\bstruct\s*\{", masked[start:end]):
        brace = start + match.end() - 1
        close = _closing_masked(masked, brace)
        if close < 0 or close > end:
            continue
        name = _go_struct_name(masked, start + match.start(), start)
        found[brace] = (name or f"__anon_struct_{brace}", close)
    types = base_types | {name for name, _ in found.values()}
    structs = {**base_structs, **{b: name for b, (name, _) in found.items()}}
    fields, embeds = {}, {}
    for brace, (owner, close) in found.items():
        _parse_struct_fields(masked, brace + 1, close, owner, types, structs,
                             fields, embeds)
    return fields, embeds, structs, types


def _go_struct_name(masked, struct_pos, bound):
    name, k = _ident_back(masked, _skip_ws_and_brackets_back(masked, struct_pos - 1))
    if not name:
        return None
    if _preceded_by_kw(masked, k, "type"):
        return name
    open_p = _matching_open(masked, k, target=1, bound=bound)
    if (open_p >= 0 and masked[open_p] == "("
            and _preceded_by_kw(masked, open_p - 1, "type")):
        return name
    return None


def _parse_struct_fields(masked, start, end, owner, types, structs, fields,
                         embeds):
    for fstart, fend in _split_top_spans(masked, start, end, "\n;"):
        raw = masked[fstart:fend]
        if em := re.fullmatch(r"\s*\*?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*", raw):
            if em[1] in types:
                fields[(owner, em[1])] = em[1]
                embeds.setdefault(owner, []).append(em[1])
            continue
        if match := _GO_NAMED_DECL.match(raw):
            resolved = _resolve_go_type(
                masked, fstart + match.start("typ"), fstart + match.end("typ"),
                types, structs)
            if resolved:
                for fname in match["names"].split(","):
                    fields[(owner, fname.strip())] = resolved


def _resolve_go_type(masked, start, end, types, structs):
    i = _skip_ws_fwd(masked, start, end)
    text = masked[i:end].strip()
    if sm := re.match(r"^(?:\*|\[\d*\]|map\[[^\]]+\])*\s*\*?\s*struct\s*\{",
                      text):
        return structs.get(i + sm.end() - 1)
    tmatch = re.match(
        r"^(?:\*|\[\d*\]|map\[[^\]]+\]|\.\.\.)*\s*\*?\s*([A-Za-z_]\w*)"
        r"(?:\[[^\]]*\])?\s*$", text)
    return tmatch[1] if tmatch and tmatch[1] in types else None


def _lookup_embedded(table, embeds, rtype, name):
    if rtype is None or not table:
        return None
    queue, seen = [rtype], {rtype}
    while queue:
        cur = queue.pop(0)
        if (val := table.get((cur, name))) is not None:
            return val
        for emb in embeds.get(cur, ()):
            if emb not in seen:
                seen.add(emb)
                queue.append(emb)
    return None


def _go_func_env(masked, recv, paren, params_end, body_open, body_end,
                 base_env):
    local_fields, local_embeds, structs, types = _go_struct_info(
        masked, body_open + 1, body_end, base_env.types, base_env.structs)
    embeds = {**base_env.embeds}
    for k, vals in local_embeds.items():
        embeds[k] = list(dict.fromkeys((*embeds.get(k, ()), *vals)))
    env = _GoEnv(dict(base_env.vars), {**base_env.fields, **local_fields},
                 embeds, base_env.returns, types, structs)
    shadowed = set()
    rvar, rtype = recv
    if rvar and rvar != "_":
        env.vars[rvar] = rtype
        shadowed.add(rvar)
    for name, typ in _go_param_types(masked, paren + 1, params_end, env).items():
        env.vars[name] = typ
        shadowed.add(name)
    env.vars.update(_go_var_block_types(masked, body_open + 1, body_end, env))
    var_types, local_shadowed = _go_var_types(
        masked, body_open + 1, body_end, env.vars, env)
    return env._replace(vars=var_types), shadowed | local_shadowed


def _go_param_types(masked, start, end, env):
    types, pending = {}, []
    for pstart, pend in _split_top_spans(masked, start, end, ","):
        raw = masked[pstart:pend]
        part = raw.strip()
        if not part:
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", part):
            pending.append(part)
            continue
        match = _GO_NAMED_DECL.match(raw)
        if not match or "," in match["names"]:
            pending.clear()
            continue
        resolved = _resolve_go_type(
            masked, pstart + match.start("typ"), pstart + match.end("typ"),
            env.types, env.structs)
        for name in (*pending, match["names"]):
            if name != "_":
                types[name] = resolved
        pending.clear()
    return types


def _go_var_block_types(masked, start, end, env):
    if not env.types:
        return {}
    found = {}
    for match in re.finditer(r"\bvar\s*\(", masked[start:end]):
        open_p = start + match.end() - 1
        close = _closing_masked(masked, open_p)
        if close < 0 or close > end:
            continue
        for lstart, lend in _split_top_spans(masked, open_p + 1, close, "\n;"):
            raw = masked[lstart:lend]
            if "=" in raw:
                continue
            if vm := _GO_NAMED_DECL.match(raw):
                resolved = _resolve_go_type(
                    masked, lstart + vm.start("typ"), lstart + vm.end("typ"),
                    env.types, env.structs)
                if resolved:
                    for vname in vm["names"].split(","):
                        found[vname.strip()] = resolved
    return found


def _go_assignments(masked, start, end):
    items, skip_until = [], start
    for match in _GO_ASSIGN.finditer(masked, start, end):
        if match.start() < skip_until:
            continue
        if match["vnames"] is not None:
            lstart, lend = match.start("vnames"), match.end("vnames")
            names = [n.strip() for n in match["vnames"].split(",")]
            stmt_end = _go_stmt_end(masked, lend, end)
            eq_pos = _top_level_eq(masked, lend, stmt_end)
            rhs = (eq_pos + 1, stmt_end) if eq_pos is not None else (None, None)
            items.append((lstart, lend, names,
                          (lend, eq_pos if eq_pos is not None else stmt_end),
                          "var", *rhs))
            skip_until = eq_pos + 1 if eq_pos is not None else stmt_end
        else:
            lstart, lend = match.start("lhs"), match.end("lhs")
            names = [n.strip() for n in match["lhs"].split(",")]
            items.append((lstart, lend, names, None, match["op"],
                          match.end(), _go_rhs_end(masked, match.end(), end)))
    return items


def _top_level_eq(masked, start, end):
    depth = 0
    for i in range(start, end):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0 and masked[i] == "=":
            prev = masked[i - 1] if i > start else ""
            nxt = masked[i + 1] if i + 1 < end else ""
            if prev not in "=!<>:" and nxt != "=":
                return i
    return None


def _assign_pairs(masked, names, rhs_start, rhs_end):
    parts = _split_top_spans(masked, rhs_start, rhs_end, ",")
    if len(parts) == len(names) and len(names) > 1:
        return list(zip(names, parts)), None
    lead = masked[rhs_start:rhs_end].lstrip()
    target = (names[1] if lead.startswith("range ") and len(names) > 1
              else names[0])
    return [(target, (rhs_start, rhs_end))], target


def _go_var_types(masked, start, end, base_vars, env):
    var_types, shadowed = dict(base_vars), set()
    cur_env = env._replace(vars=var_types)
    for _, _, names, type_span, op, rhs_start, rhs_end in _go_assignments(
            masked, start, end):
        explicit = (_resolve_go_type(masked, type_span[0], type_span[1],
                                     env.types, env.structs)
                    if type_span else None)
        if op == "var":
            for name in names:
                if name != "_":
                    shadowed.add(name)
                    var_types[name] = explicit
            if explicit is not None or rhs_start is None:
                continue
        _bind_go_assign(masked, names, op, rhs_start, rhs_end, var_types,
                        shadowed, cur_env)
    return var_types, shadowed


def _bind_go_assign(masked, names, op, rhs_start, rhs_end, var_types, shadowed,
                    env):
    pairs, single_target = _assign_pairs(masked, names, rhs_start, rhs_end)
    inferred_map = {
        name: (_infer_go_expr(masked, s, e, env) if env.types else None)
        for name, (s, e) in pairs}
    iter_names = names if single_target is not None else [n for n, _ in pairs]
    for name in iter_names:
        if name == "_":
            continue
        inferred = inferred_map.get(name)
        if op == ":=":
            shadowed.add(name)
            var_types[name] = inferred
        elif inferred is not None:
            var_types[name] = inferred


def _infer_go_expr(masked, start, end, env):
    i = _skip_ws_fwd(masked, start, end)
    if re.match(r"range\b", masked[i:end]):
        i = _skip_ws_fwd(masked, i + 5, end)
    if i >= end or _has_top_cmp(masked, i, end):
        return None
    if mm := re.match(r"make\s*\(\s*(?:\[\d*\]|map\[[^\]]+\])\*?([A-Za-z_]\w*)\b",
                      masked[i:end]):
        return mm[1] if mm[1] in env.types else None
    return _go_recv_type(masked, end, env)


def _has_top_cmp(masked, start, end):
    depth = 0
    for i in range(start, end):
        depth += _BRACKETS.get(masked[i], 0)
        if depth == 0 and masked[i:i + 2] in ("==", "!=", "&&", "||", "<=", ">="):
            return True
    return False


def _go_stmt_end(masked, start, limit=None):
    limit = len(masked) if limit is None else limit
    depth = 0
    for i in range(start, limit):
        depth += _BRACKETS.get(masked[i], 0)
        if depth < 0 or (depth == 0 and masked[i] in ";\n"):
            return i
    return limit


def _go_rhs_end(masked, start, limit):
    i = _skip_ws_fwd(masked, start, limit)
    if re.match(r"range\b", masked[i:limit]):
        return _go_range_end(masked, i + 5, limit)
    return _go_stmt_end(masked, start, limit)


def _go_range_end(masked, start, limit):
    i, seen_type, lit_done = start, False, False
    while i < limit:
        ch = masked[i]
        if ch in ";\n":
            return i
        if ch in "([":
            prev = _skip_ws_back(masked, i - 1)
            if ch == "[" and (prev < start or _preceded_by_kw(masked, i - 1, "map")):
                seen_type = True
            close = _closing_masked(masked, i)
            i = limit if close < 0 or close >= limit else close + 1
            continue
        if ch == "{":
            is_struct = _preceded_by_kw(masked, i - 1, "struct")
            if not is_struct and not (seen_type and not lit_done):
                return i
            if not is_struct:
                lit_done = True
            close = _closing_masked(masked, i)
            i = limit if close < 0 else close + 1
            continue
        i += 1
    return limit


def _go_recv_type(masked, end_pos, env):
    i = _skip_ws_back(masked, end_pos - 1)
    if i < 0:
        return None
    if masked[i] == ")":
        open_p = _matching_open(masked, i)
        return _go_paren_recv(masked, open_p, i, env) if open_p >= 0 else None
    if masked[i] == "}":
        open_b = _matching_open(masked, i)
        return _go_type_before(masked, open_b, env) if open_b >= 0 else None
    if masked[i] == "]":
        open_s = _matching_open(masked, i)
        return _go_recv_type(masked, open_s, env) if open_s >= 0 else None
    return _go_ident_recv(masked, i, env)


def _go_paren_recv(masked, open_p, close_p, env):
    j = _skip_ws_and_brackets_back(masked, open_p - 1)
    fn, k = _ident_back(masked, j)
    if fn:
        if fn == "new":
            inner = re.sub(r"\[[^\]]*\]", "", masked[open_p + 1:close_p]).strip()
            return inner if inner in env.types else None
        prev = _skip_ws_back(masked, k)
        rtype = (_go_recv_type(masked, prev, env)
                 if prev >= 0 and masked[prev] == "." else None)
        return env.returns.get((rtype, fn))
    if j >= 0 and masked[j] == ".":
        inner = re.sub(r"\[[^\]]*\]", "",
                       masked[open_p + 1:close_p]).strip().lstrip("*").strip()
        return inner if inner in env.types else None
    return _go_recv_type(masked, close_p, env)


def _go_type_before(masked, open_b, env):
    j = _skip_ws_and_brackets_back(masked, open_b - 1)
    if j >= 0 and masked[j] == "}":
        brace = _matching_open(masked, j)
        return env.structs.get(brace) if brace >= 0 else None
    name, k = _ident_back(masked, j)
    if not name:
        return None
    prev = _skip_ws_back(masked, k)
    if prev >= 0 and masked[prev] == ".":
        return None
    return name if name in env.types else None


def _go_ident_recv(masked, end, env):
    name, k = _ident_back(masked, end)
    if not name:
        return None
    prev = _skip_ws_back(masked, k)
    if prev >= 0 and masked[prev] == ".":
        return _lookup_embedded(env.fields, env.embeds,
                                _go_recv_type(masked, prev, env), name)
    return env.vars.get(name)
