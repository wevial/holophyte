"""Go type, struct field, and receiver resolution for the retire pass."""
import re
import unicodedata
from typing import NamedTuple

_BRACKETS = {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}
_GO_TYPE_KWS = frozenset({"func", "struct", "interface", "map", "chan"})
_GO_ASSIGN = re.compile(
    r"(?P<vblock>\bvar\s*\()"
    r"|\bvar[ \t]+(?P<vnames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)"
    r"|(?P<lhs>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*"
    r"(?P<op>:=|(?<![=!<>])=(?!=))")
_GO_NAMED_DECL = re.compile(
    r"^\s*(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+(?P<typ>.+?)\s*$",
    re.S)


def _is_go_ident_start(ch):
    return ch == "_" or unicodedata.category(ch)[0] == "L"


def _is_go_ident_cont(ch):
    cat = unicodedata.category(ch)
    return ch == "_" or cat[0] == "L" or cat == "Nd"


def _go_ident_end(text, start):
    if start >= len(text) or not _is_go_ident_start(text[start]):
        return start
    i = start + 1
    while i < len(text) and _is_go_ident_cont(text[i]):
        i += 1
    return i


def _is_go_ident(text):
    return bool(text) and _go_ident_end(text, 0) == len(text)


def _is_go_test_type(typ):
    text = typ.strip()
    if text.startswith("*"):
        text = text[1:].lstrip()
    pkg, sep, name = text.partition(".")
    return (bool(sep) and _is_go_ident(pkg.rstrip())
            and name.lstrip() in ("T", "B", "F", "TB"))


class _GoEnv(NamedTuple):
    vars: dict
    fields: dict
    embeds: dict
    returns: dict
    types: frozenset
    structs: dict
    scoped: dict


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


def _closing_brace(masked, open_pos, limit=None):
    limit = len(masked) if limit is None else limit
    depth = 0
    for i in range(open_pos, limit):
        if masked[i] == "{":
            depth += 1
        elif masked[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return limit


def _matching_open_brace(masked, pos, bound):
    depth = 0
    for i in range(pos, bound - 1, -1):
        if masked[i] == "}":
            depth -= 1
        elif masked[i] == "{":
            depth += 1
            if depth == 1:
                return i
    return bound


def _scope_lookup(scoped, fallback, name, pos, default=None):
    best, found, result = -1, False, default
    for eff_start, scope_end, val in scoped.get(name, ()):
        if eff_start <= pos < scope_end and eff_start >= best:
            best, found, result = eff_start, True, val
    return result if found else fallback.get(name, default)


def _go_env_at(env, pos):
    if not env.scoped:
        return env
    snap = dict(env.vars)
    for name in env.scoped:
        snap[name] = _scope_lookup(env.scoped, env.vars, name, pos)
    return env._replace(vars=snap, scoped={})


def _is_shadowed(shadowed, name, pos):
    return any(start <= pos < end for start, end in shadowed.get(name, ()))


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
    scoped, shadowed = {}, {}
    env = _GoEnv(dict(base_env.vars), {**base_env.fields, **local_fields},
                 embeds, base_env.returns, types, structs, scoped)
    rvar, rtype = recv
    if rvar and rvar != "_":
        scoped.setdefault(rvar, []).append((body_open, body_end, rtype))
        shadowed.setdefault(rvar, []).append((body_open, body_end))
    for name, typ in _go_param_types(masked, paren + 1, params_end, env).items():
        scoped.setdefault(name, []).append((body_open, body_end, typ))
        shadowed.setdefault(name, []).append((body_open, body_end))
    _go_inline_func_params(masked, body_open + 1, body_end, env, scoped,
                           shadowed)
    _go_scoped_vars(masked, body_open, body_end, env, scoped, shadowed)
    return env, shadowed


def _go_inline_body_open(masked, params_end, limit):
    i, depth = params_end + 1, 0
    while i < limit:
        ch = masked[i]
        if depth == 0 and ch in "{});,=\n":
            return i if ch == "{" else -1
        depth += {"(": 1, ")": -1}.get(ch, 0)
        i += 1
    return -1


def _go_inline_func_params(masked, start, end, env, scoped, shadowed):
    for match in re.finditer(r"\bfunc\s*\(", masked[start:end]):
        open_p = start + match.end() - 1
        params_end = _closing_masked(masked, open_p)
        bopen = (_go_inline_body_open(masked, params_end, end)
                 if 0 <= params_end < end else -1)
        bend = _closing_brace(masked, bopen, end) if 0 <= bopen < end else -1
        if bopen < 0 or bend >= end:
            continue
        for name, typ in _go_param_types(masked, open_p + 1, params_end,
                                         env).items():
            scoped.setdefault(name, []).append((bopen, bend, typ))
            shadowed.setdefault(name, []).append((bopen, bend))


def _split_go_named_param(raw):
    start = _skip_ws_fwd(raw, 0)
    end = _go_ident_end(raw, start)
    name = raw[start:end]
    if not name or name in _GO_TYPE_KWS:
        return None
    rest = raw[end:]
    typ = rest.strip()
    if not rest or not typ:
        return None
    if rest[0].isspace() or rest.startswith(("*", "...", "<-", "(")):
        return name, end, typ
    if rest[0] == "[":
        close = _closing_masked(rest, 0)
        if close >= 0 and rest[close + 1:].strip():
            return name, end, typ
    return None


def _go_param_types(masked, start, end, env):
    types, pending = {}, []
    for pstart, pend in _split_top_spans(masked, start, end, ","):
        raw = masked[pstart:pend]
        part = raw.strip()
        if not part:
            continue
        if _is_go_ident(part):
            pending.append(part)
            continue
        parsed = _split_go_named_param(raw)
        if parsed is None:
            pending.clear()
            continue
        pname, typ_off, _ = parsed
        resolved = _resolve_go_type(
            masked, pstart + typ_off, pend, env.types, env.structs)
        for name in (*pending, pname):
            if name != "_":
                types[name] = resolved
        pending.clear()
    return types


def _go_var_block_items(masked, open_p, close):
    items = []
    for lstart, lend in _split_top_spans(masked, open_p + 1, close, "\n;"):
        m = re.match(r"\s*(?P<vnames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)",
                     masked[lstart:lend])
        if not m:
            continue
        nstart, nend = lstart + m.start("vnames"), lstart + m.end("vnames")
        names = [n.strip() for n in m["vnames"].split(",")]
        eq_pos = _top_level_eq(masked, nend, lend)
        rhs = (eq_pos + 1, lend) if eq_pos is not None else (None, None)
        items.append((nstart, nend, names,
                      (nend, eq_pos if eq_pos is not None else lend),
                      "var", *rhs))
    return items


def _go_assignments(masked, start, end):
    items, skip_until = [], start
    for match in _GO_ASSIGN.finditer(masked, start, end):
        if match.start() < skip_until:
            continue
        if match["vblock"] is not None:
            open_p = match.end() - 1
            close = _closing_masked(masked, open_p)
            if 0 <= close <= end:
                items.extend(_go_var_block_items(masked, open_p, close))
                skip_until = close + 1
        elif match["vnames"] is not None:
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


def _prev_stmt_start(masked, pos, bound):
    i, depth = pos, 0
    while i > bound:
        ch = masked[i]
        if ch in ")]}":
            depth -= 1
        elif ch in "([{":
            depth += 1
            if depth > 0:
                return i + 1
        elif depth == 0 and ch in ";\n:":
            return i + 1
        i -= 1
    return bound + 1


def _semi_header_kw(masked, pos, bound):
    s1 = _prev_stmt_start(masked, pos, bound)
    if m := re.match(r"\s*(for|switch)\b", masked[s1:pos + 1]):
        return m[1]
    if s1 > bound + 1 and masked[s1 - 1] == ";":
        s2 = _prev_stmt_start(masked, s1 - 2, bound)
        if re.match(r"\s*for\b", masked[s2:s1 - 1]):
            return "for"
    return None


def _ctrl_header_kw(masked, lstart, block_open):
    j = _skip_ws_back(masked, lstart - 1)
    if j < block_open:
        return None
    word, _ = _ident_back(masked, j)
    if word in ("if", "for", "switch"):
        return word
    return _semi_header_kw(masked, j - 1, block_open) if masked[j] == ";" else None


def _is_lit_brace(masked, pos, env):
    prev = _skip_ws_back(masked, pos - 1)
    if prev < 0:
        return False
    if masked[prev] == "]":
        return True
    name, k = _ident_back(masked, prev)
    if name in ("struct", "interface"):
        return True
    if name and name in env.types:
        before = _skip_ws_back(masked, k)
        return before < 0 or masked[before] in "=&,(:"
    return False


def _ctrl_body_open(masked, start, limit, env):
    i = _skip_ws_fwd(masked, start, limit)
    if i < limit and masked[i] == "{":
        return i
    while i < limit:
        ch = masked[i]
        if ch == "}":
            return -1
        if ch in "([":
            close = _closing_masked(masked, i)
            i = limit if close < 0 or close >= limit else close + 1
            continue
        if ch == ":" and i + 1 < limit and masked[i + 1] == "=":
            i = _go_stmt_end(masked, i + 2, limit)
            continue
        if ch == "{":
            if not _is_lit_brace(masked, i, env):
                return i
            close = _closing_masked(masked, i)
            i = limit if close < 0 or close >= limit else close + 1
            continue
        i += 1
    return -1


def _if_chain_end(masked, hdr_close, limit, env):
    while True:
        nxt = _skip_ws_fwd(masked, hdr_close + 1, limit)
        if not re.match(r"else\b", masked[nxt:limit]):
            return hdr_close
        after = _skip_ws_fwd(masked, nxt + 4, limit)
        next_open = _ctrl_body_open(masked, after, limit, env)
        if next_open < 0:
            return hdr_close
        hdr_close = _closing_brace(masked, next_open, limit)


def _next_case_pos(masked, start, limit):
    i, depth = start, 0
    while i < limit:
        ch = masked[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return i
        elif depth == 0 and ch in "cd":
            prev_ok = i == 0 or not (masked[i - 1].isalnum() or masked[i - 1] == "_")
            if prev_ok and re.match(r"(?:case|default)\b", masked[i:limit]):
                return i
        i += 1
    return limit


def _binding_scope_end(masked, lstart, eff_start, body_open, body_end, env):
    block_open = _matching_open_brace(masked, lstart - 1, body_open)
    block_close = _closing_brace(masked, block_open, body_end)
    kw = _ctrl_header_kw(masked, lstart, block_open)
    if kw is not None:
        hdr_open = _ctrl_body_open(masked, eff_start, block_close, env)
        if hdr_open >= 0:
            hdr_close = _closing_brace(masked, hdr_open, block_close)
            if kw == "if":
                hdr_close = _if_chain_end(masked, hdr_close, block_close, env)
            return hdr_close
    return _next_case_pos(masked, eff_start, block_close)


def _go_pkg_vars(masked, base_env):
    var_types = dict(base_env.vars)
    cur_env = base_env._replace(vars=var_types)
    assigns = _go_assignments(masked, 0, len(masked))
    explicit_idx = set()
    for idx, (_, _, names, type_span, op, _, _) in enumerate(assigns):
        if op == "var" and type_span:
            explicit = _resolve_go_type(
                masked, type_span[0], type_span[1],
                base_env.types, base_env.structs)
            if explicit is not None:
                explicit_idx.add(idx)
                for name in names:
                    if name != "_":
                        var_types[name] = explicit
    for idx, (_, _, names, _, _, rhs_start, rhs_end) in enumerate(assigns):
        if idx in explicit_idx or rhs_start is None or not base_env.types:
            continue
        pairs, _ = _assign_pairs(masked, names, rhs_start, rhs_end)
        for name, (s, e) in pairs:
            if name != "_" and (inferred := _infer_go_expr(masked, s, e, cur_env)):
                var_types[name] = inferred
    return var_types


def _go_scoped_vars(masked, body_open, body_end, env, scoped, shadowed):
    for lstart, _, names, type_span, op, rhs_start, rhs_end in _go_assignments(
            masked, body_open + 1, body_end):
        eff_start = rhs_end if rhs_end is not None else type_span[1]
        scope_end = _binding_scope_end(
            masked, lstart, eff_start, body_open, body_end, env)
        explicit = (_resolve_go_type(masked, type_span[0], type_span[1],
                                     env.types, env.structs)
                    if type_span else None)
        if op == "var":
            for name in names:
                if name != "_":
                    shadowed.setdefault(name, []).append((eff_start, scope_end))
            if explicit is not None or rhs_start is None:
                for name in names:
                    if name != "_":
                        scoped.setdefault(name, []).append(
                            (eff_start, scope_end, explicit))
                continue
        _bind_go_scoped(masked, names, op, rhs_start, rhs_end,
                        eff_start, scope_end, scoped, shadowed, env)


def _bind_go_scoped(masked, names, op, rhs_start, rhs_end, eff_start,
                    scope_end, scoped, shadowed, env):
    pairs, single_target = _assign_pairs(masked, names, rhs_start, rhs_end)
    inferred_map = {
        name: (_infer_go_expr(masked, s, e, env) if env.types else None)
        for name, (s, e) in pairs}
    iter_names = names if single_target is not None else [n for n, _ in pairs]
    for name in iter_names:
        if name == "_":
            continue
        inferred = inferred_map.get(name)
        if op in (":=", "var"):
            if op == ":=":
                shadowed.setdefault(name, []).append((eff_start, scope_end))
            scoped.setdefault(name, []).append((eff_start, scope_end, inferred))
        elif inferred is not None:
            scoped.setdefault(name, []).append((eff_start, scope_end, inferred))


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


def _after_type_guard(masked, pos, start):
    close = _skip_ws_back(masked, pos - 1)
    if close < start or masked[close] != ")":
        return False
    open_p = _matching_open(masked, close, bound=start)
    if open_p < start or masked[open_p + 1:close].strip() != "type":
        return False
    dot = _skip_ws_back(masked, open_p - 1)
    return dot >= start and masked[dot] == "."


def _go_stmt_end(masked, start, limit=None):
    limit = len(masked) if limit is None else limit
    depth = 0
    for i in range(start, limit):
        ch = masked[i]
        if depth == 0 and ch == "{" and _after_type_guard(masked, i, start):
            return i
        depth += _BRACKETS.get(ch, 0)
        if depth < 0 or (depth == 0 and (
                ch in ";\n"
                or (ch == ":" and masked[i:i + 2] != ":="))):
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


def _go_test_params(masked, start, end):
    found, pending = [], []
    for pstart, pend in _split_top_spans(masked, start, end, ","):
        raw = masked[pstart:pend]
        part = raw.strip()
        if not part:
            continue
        if _is_go_ident(part):
            pending.append(part)
            continue
        parsed = _split_go_named_param(raw)
        if parsed is None:
            pending.clear()
            continue
        pname, _, typ = parsed
        if _is_go_test_type(typ):
            found.extend(n for n in (*pending, pname) if n != "_")
        pending.clear()
    return found


def _go_simple_ident(masked, end_pos, bound=0, *, whole=False):
    i = _skip_ws_back(masked, end_pos - 1)
    while i >= bound and masked[i] == ")":
        open_p = _matching_open(masked, i, bound=bound)
        if open_p < bound:
            return None, -1
        prev = _skip_ws_back(masked, open_p - 1)
        if whole:
            if prev >= bound:
                return None, -1
            bound = open_p + 1
        elif prev >= bound and (masked[prev].isalnum() or masked[prev] in "_])."):
            return None, -1
        i = _skip_ws_back(masked, i - 1)
    name, k = _ident_back(masked, i)
    if not name or k + 1 < bound:
        return None, -1
    prev = _skip_ws_back(masked, k)
    if whole:
        return (name, k + 1) if prev < bound else (None, -1)
    if prev >= bound and masked[prev] == ".":
        return None, -1
    return name, k + 1


def _go_ident_recv(masked, end, env):
    name, k = _ident_back(masked, end)
    if not name:
        return None
    prev = _skip_ws_back(masked, k)
    if prev >= 0 and masked[prev] == ".":
        return _lookup_embedded(env.fields, env.embeds,
                                _go_recv_type(masked, prev, env), name)
    return _scope_lookup(env.scoped, env.vars, name, k + 1)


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


def _preceded_by_call_target(masked, paren_pos, bound):
    prev = _skip_ws_back(masked, paren_pos - 1)
    if prev < bound:
        return False
    if masked[prev] in ")]}":
        return True
    name, _ = _ident_back(masked, prev)
    return bool(name) and name not in ("return", "go", "defer", "case")


def _iife_call_span(masked, f_pos, bend, bound, limit):
    lo, hi = f_pos, bend
    while True:
        prev = _skip_ws_back(masked, lo - 1)
        nxt = _skip_ws_fwd(masked, hi + 1, limit)
        if (prev >= bound and masked[prev] == "("
                and nxt < limit and masked[nxt] == ")"
                and not _preceded_by_call_target(masked, prev, bound)):
            lo, hi = prev, nxt
        else:
            break
    nxt = hi + 1
    while nxt < limit and masked[nxt] in " \t\r":
        nxt += 1
    if nxt < limit and masked[nxt] == "(":
        close = _closing_masked(masked, nxt)
        if 0 <= close <= limit:
            return lo, nxt, close
    return None


def _iife_call_spans(masked, closures, indexed, bound, limit):
    calls = {}
    for (_, _, _, _, bend), (f_pos, cidx) in zip(closures, indexed):
        if span := _iife_call_span(masked, f_pos, bend, bound, limit):
            calls[cidx] = span
    return calls
