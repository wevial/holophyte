"""Iterative Go callback resolution and path walking for the retire pass."""
import re
from typing import NamedTuple

from holophyte.loop.retire_go_flow import _param_index, _specialize_target

_MAX_ACTIVE_CUR = 8
_MAX_WALK_EXT = 1
_MAX_WALK_REENTRY = 8
_GO_TRAILING_PUNCT = ".,;:!?)]}'\"*`/"
_GO_DISAMBIG = re.compile(r"^(?P<base>.*)#(?P<num>0[0-9]|[1-9][0-9]+)$")
_GO_CITE_RE = re.compile(
    r"(?P<path>/?[\w.][\w./()\[\]-]*_test\.go)::"
    r"(?:\"(?P<title>(?:[^\"\\\n]|\\.)+)\""
    r"|(?P<ident>\w+(?:/[^\s`\"'()\[\],;]+)*))")


def go_key(part):
    return re.sub(r"\s", "_", part)


def _trimmed_go_targets(raw):
    targets, current = [], go_key(raw)
    while "/" in current:
        if current.partition("/")[2]:
            targets.append(current)
        if current[-1] not in _GO_TRAILING_PUNCT:
            break
        current = current[:-1]
    return targets


def cited_go_groups(note):
    found = []
    for match in _GO_CITE_RE.finditer(note or ""):
        path = match.group("path")
        if match.group("title") is not None:
            title = re.sub(r"\\(.)", r"\1", match.group("title"))
            found.append((path, (go_key(title),)))
            continue
        ident = match.group("ident")
        if "/" in ident:
            targets = _trimmed_go_targets(ident)
            group = tuple(dict.fromkeys(targets)) or (
                go_key(ident.partition("/")[0]),)
        else:
            group = (go_key(ident),)
        found.append((path, group))
    return found


def _go_seg_matches(pat_seg, tgt_seg, *, disambig=False):
    if tgt_seg == pat_seg:
        return True
    if not disambig or not isinstance(tgt_seg, str):
        return False
    match = _GO_DISAMBIG.match(tgt_seg)
    if not match or match["base"] != pat_seg:
        return False
    return match["num"] != "00" or pat_seg == ""


def _pat_exact(pat, tgt, *, multi=True, root=True):
    if not pat:
        return not tgt
    if pat[0] is not None:
        return (bool(tgt)
                and _go_seg_matches(pat[0], tgt[0], disambig=not root)
                and _pat_exact(pat[1:], tgt[1:], multi=multi, root=False))
    if not multi:
        return (bool(tgt)
                and _pat_exact(pat[1:], tgt[1:], multi=False, root=False))
    return any(_pat_exact(pat[1:], tgt[k:], multi=True, root=False)
               for k in range(1, len(tgt) + 1))


def _resolves_go_target(all_entries, target):
    tgt = tuple(target.split("/"))
    return any(pat[k - 1] is not None and _pat_exact(pat[:k], tgt)
               for pat in all_entries
               for k in range(1, len(pat) + 1))


def _standalone_go_paths(go_paths, all_entries, target, unescape):
    found = set()
    for cand_name, pats in go_paths.items():
        if (_go_seg_matches(go_key(cand_name), target, disambig=True)
                or _go_seg_matches(go_key(unescape(cand_name)), target,
                                   disambig=True)):
            found.update(pats)
    tgt = tuple(target.split("/"))
    for pat in all_entries:
        for start in range(1, len(pat)):
            for stop in range(start + 1, len(pat) + 1):
                if pat[stop - 1] is not None and _pat_exact(
                        pat[start:stop], tgt, root=False):
                    found.add(pat[:stop])
    return found


def _resolve_cited_go(go_paths, cited_groups, unescape):
    all_entries = {pat for pats in go_paths.values() for pat in pats}
    cited_rooted, cited_standalone, cited_keys, parents = (
        set(), set(), set(), set())
    for group in cited_groups:
        rooted = next((t for t in group
                       if _resolves_go_target(all_entries, t)), None)
        if rooted is not None:
            tgt = tuple(rooted.split("/"))
            cited_rooted.add((rooted, tgt))
            parents.add((rooted, tgt))
            continue
        found = next(((t, pats) for t in group
                      if (pats := _standalone_go_paths(
                          go_paths, all_entries, t, unescape))), None)
        if found is not None:
            label, pats = found
            cited_keys.add(label)
            for pat in pats:
                cited_standalone.add((label, pat))
                parents.add((label, pat))
            continue
        fallback = group[-1]
        cited_keys.add(fallback)
        cited_keys.update(fallback.split("/"))
        parents.add((fallback, tuple(fallback.split("/"))))
    return cited_rooted, cited_standalone, cited_keys, parents


def _matched_go_criteria(go_paths, target_groups):
    all_entries = {pat for pats in go_paths.values() for pat in pats}
    matched = set()
    for group in target_groups:
        found = next((target for target in group
                      if _resolves_go_target(all_entries, target)), None)
        if found is not None:
            matched.add(tuple(found.split("/")))
    return matched


def _matches_go_criterion(pat, tgt):
    return (any(_pat_exact(pat[:k], tgt, multi=pat[k - 1] is not None)
                for k in range(1, len(pat) + 1))
            or any(_pat_exact(pat, tgt[:k], multi=pat[-1] is not None)
                   for k in range(1, len(tgt))))


def _parent_sort_key(item):
    label, pat = item
    return label, tuple((p is None, p or "") for p in pat)


def _is_go_directly_cited(name, entries, cited_rooted, cited_standalone,
                          cited_keys, unescape):
    if any(_pat_exact(pat, tgt[:k], multi=pat[-1] is not None)
           for pat in entries for _, tgt in cited_rooted
           for k in range(1, len(tgt) + 1)):
        return True
    if any(pat == sp for pat in entries for _, sp in cited_standalone):
        return True
    raw_key, unesc_key = go_key(name), go_key(unescape(name))
    return any(_go_seg_matches(raw_key, key, disambig=True)
               or _go_seg_matches(unesc_key, key, disambig=True)
               for key in cited_keys)


def _go_subtest_reason(name, entries, matched, parents, cited_rooted,
                       cited_standalone, cited_keys, held_names, unescape):
    if _is_go_directly_cited(name, entries, cited_rooted, cited_standalone,
                             cited_keys, unescape):
        return "cited by the approving review"
    if name in held_names:
        return "held at the reproduction commit"
    if any(_matches_go_criterion(pat, tgt)
           for pat in entries for tgt in matched):
        return "named by a claimed criterion"
    for label, parent in sorted(parents, key=_parent_sort_key):
        if any(any(_pat_exact(pat[:k], parent, multi=pat[k - 1] is not None)
                   for k in range(1, len(pat)))
               for pat in entries):
            return f"subtest of protected {label}"
    for label, sp in sorted(cited_standalone, key=_parent_sort_key):
        if any(any(_pat_exact(pat, sp[:k], multi=pat[-1] is not None)
                   for k in range(1, len(sp)))
               for pat in entries):
            return f"parent of protected {label}"
    return None


class _ResolveCtx(NamedTuple):
    ret_targets: list
    param_specs: list
    closure_owners: set
    ancestors: tuple
    memo: dict


class _RetFrame:
    __slots__ = ("cur", "pvals", "key", "kind", "fn_idx", "phase",
                 "arg_items", "grouped", "cur_slot", "sub_pvals",
                 "ret_it", "out", "cycled")

    def __init__(self, cur, pvals, ctx):
        self.cur = cur
        self.pvals = pvals
        self.key = (cur, pvals)
        self.kind = cur[0]
        self.fn_idx = cur[1]
        self.phase = "args"
        self.arg_items = iter(_frame_arg_items(cur, ctx.param_specs))
        self.grouped = {}
        self.cur_slot = None
        self.sub_pvals = ()
        self.ret_it = None
        self.out = []
        self.cycled = False


def _closure_fallback(cidx, self_idx, cells, snap, nodes, fallbacks,
                      in_progress, specialize):
    active_names = tuple(sorted(name for name, vals in snap.items() if vals))
    empty_names = tuple(sorted(name for name, vals in snap.items() if not vals))
    fb_key = (cidx, active_names, empty_names)
    if fb_key not in fallbacks:
        fb_idx = len(nodes)
        fb_callees = {name: () for name in empty_names}
        for k, name in enumerate(active_names):
            fb_callees[name] = (("param", fb_idx, -1 - k),)
        nodes.append(nodes[cidx]._replace(parent_callees=fb_callees))
        fallbacks[fb_key] = fb_idx
    fb_idx = fallbacks[fb_key]
    if not active_names or cidx in in_progress:
        return fb_idx
    in_progress.add(cidx)
    snap_args = []
    for k, name in enumerate(active_names):
        spec = tuple(dict.fromkeys(
            _specialize_target(v, self_idx, cells, specialize)
            for v in snap[name]))
        if spec:
            snap_args.append((-1 - k, spec))
    in_progress.remove(cidx)
    return ("snap", fb_idx, tuple(snap_args))


def _build_ancestors(nodes):
    ancestors = []
    for i in range(len(nodes)):
        anc, cur = set(), nodes[i].parent_idx
        while cur is not None:
            anc.add(cur)
            cur = nodes[cur].parent_idx
        ancestors.append(frozenset(anc))
    return tuple(ancestors)


def _frame_arg_items(cur, param_specs):
    kind, fn_idx, raw_args = cur
    items = []
    spec = param_specs[fn_idx] if kind == "ret" else None
    for slot_or_idx, vals in raw_args:
        slot = (_param_index(spec, slot_or_idx)
                if spec is not None and slot_or_idx >= 0 else slot_or_idx)
        if slot is not None:
            for val in vals:
                items.append((slot, val))
    return items


def _capture_pvals(node_idx, pvals, ancestors):
    anc = ancestors[node_idx]
    if not anc or not pvals:
        return ()
    return tuple((k, v) for k, v in pvals if k[0] in anc)


def _resolve_immediate(cur, pvals, ancestors):
    if isinstance(cur, int):
        return ((cur, _capture_pvals(cur, pvals, ancestors)),)
    if isinstance(cur[0], int):
        return (cur,)
    if cur[0] == "param":
        return tuple(dict(pvals).get((cur[1], cur[2]), ()))
    return None


def _finish_frame_args(frame, ctx):
    if frame.kind == "snap":
        cap = dict(_capture_pvals(frame.fn_idx, frame.pvals, ctx.ancestors))
        for slot, vs in frame.grouped.items():
            if vs:
                cap[(frame.fn_idx, slot)] = tuple(sorted(dict.fromkeys(vs)))
        frame.out.append((frame.fn_idx, tuple(sorted(cap.items()))))
        frame.phase = "done"
        return
    sub_pvals = {k: v for k, v in frame.pvals if k[0] in ctx.closure_owners}
    for slot, vs in frame.grouped.items():
        if vs:
            sub_pvals[(frame.fn_idx, slot)] = tuple(sorted(dict.fromkeys(vs)))
    frame.sub_pvals = tuple(sorted(sub_pvals.items()))
    frame.ret_it = iter(ctx.ret_targets[frame.fn_idx])
    frame.phase = "rets"


def _push_resolve(cur, pvals, ctx, active, active_cur, stack):
    imm = _resolve_immediate(cur, pvals, ctx.ancestors)
    if imm is not None:
        return imm, False
    key = (cur, pvals)
    if key in ctx.memo:
        return ctx.memo[key], False
    if key in active or active_cur.get(cur, 0) >= _MAX_ACTIVE_CUR:
        return (), True
    active.add(key)
    active_cur[cur] = active_cur.get(cur, 0) + 1
    stack.append(_RetFrame(cur, pvals, ctx))
    return None


def _pop_resolve(stack, ctx, active, active_cur):
    frame = stack.pop()
    active.remove(frame.key)
    left = active_cur[frame.cur] - 1
    if left:
        active_cur[frame.cur] = left
    else:
        del active_cur[frame.cur]
    result = tuple(dict.fromkeys(frame.out))
    if not frame.cycled:
        ctx.memo[frame.key] = result
    if not stack:
        return result
    parent = stack[-1]
    parent.cycled = parent.cycled or frame.cycled
    if parent.phase == "args":
        parent.grouped.setdefault(parent.cur_slot, []).extend(result)
    else:
        parent.out.extend(result)
    return None


def _step_resolve(frame, ctx, active, active_cur, stack):
    if frame.phase == "args":
        for slot, val in frame.arg_items:
            res = _push_resolve(val, frame.pvals, ctx, active, active_cur, stack)
            if res is None:
                frame.cur_slot = slot
                return False
            frame.grouped.setdefault(slot, []).extend(res[0])
            frame.cycled = frame.cycled or res[1]
        _finish_frame_args(frame, ctx)
        return False
    if frame.phase == "rets":
        for rt in frame.ret_it:
            res = _push_resolve(rt, frame.sub_pvals, ctx, active, active_cur,
                                stack)
            if res is None:
                return False
            frame.out.extend(res[0])
            frame.cycled = frame.cycled or res[1]
    return True


def _resolve_targets(target, pvals, ctx):
    imm = _resolve_immediate(target, pvals, ctx.ancestors)
    if imm is not None:
        return imm
    key = (target, pvals)
    if key in ctx.memo:
        return ctx.memo[key]
    active, active_cur = {key}, {target: 1}
    stack = [_RetFrame(target, pvals, ctx)]
    while stack:
        if _step_resolve(stack[-1], ctx, active, active_cur, stack):
            done = _pop_resolve(stack, ctx, active, active_cur)
            if done is not None:
                return done
    return ()


def _bind_param_vals(callee, call_args, pvals, ctx):
    if not call_args:
        return ()
    spec = ctx.param_specs[callee]
    grouped = {}
    for arg_idx, vals in call_args:
        p_idx = _param_index(spec, arg_idx)
        if p_idx is None:
            continue
        bucket = grouped.setdefault(p_idx, [])
        for val in vals:
            bucket.extend(_resolve_targets(val, pvals, ctx))
    return tuple((p_idx, tuple(sorted(dict.fromkeys(vs))))
                 for p_idx, vs in sorted(grouped.items()) if vs)


def _node_frame_map(idx, prefix, t_frames, cframes, test_param_idxs):
    frame_map = dict(cframes)
    frame_map[(idx, -1)] = prefix
    t_dict = dict(t_frames)
    for p_idx in test_param_idxs[idx]:
        frame_map[(idx, p_idx)] = t_dict.get(p_idx, prefix)
    for p_idx, path in t_frames:
        frame_map[(idx, p_idx)] = path
    return frame_map


def _enter_walk_call(call_key, prefix, t_frames, active_calls):
    cur_paths = frozenset((prefix, *(p for _, p in t_frames)))
    entries = active_calls.get(call_key)
    if entries:
        ext = entries[-1][1] + int(not cur_paths.issubset(entries[0][0]))
        if ext > _MAX_WALK_EXT or len(entries) >= _MAX_WALK_REENTRY:
            return False
    else:
        ext = 0
    active_calls.setdefault(call_key, []).append((cur_paths, ext))
    return True


def _leave_walk_call(call_key, active_calls):
    entries = active_calls[call_key]
    entries.pop()
    if not entries:
        del active_calls[call_key]


def _walk_go_paths(start_idx, start_prefix, subtests, edges, test_param_idxs,
                   ctx, paths, add_path):
    seen, active_calls = set(), {}
    work = [(start_idx, start_prefix, (), (), (), None)]
    while work:
        idx, prefix, t_frames, cframes, pvals, it = work[-1]
        call_key = (idx, pvals)
        if it is None:
            state = (idx, prefix, t_frames, cframes, pvals)
            if state in seen or not _enter_walk_call(
                    call_key, prefix, t_frames, active_calls):
                work.pop()
                continue
            seen.add(state)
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
            _leave_walk_call(call_key, active_calls)
            work.pop()
            continue
        _push_walk_edge(idx, prefix, t_frames, cframes, pvals, nxt,
                        test_param_idxs, ctx, seen, work)


def _push_walk_edge(idx, prefix, t_frames, cframes, pvals, edge,
                    test_param_idxs, ctx, seen, work):
    p_owner, p_rel, raw_callee, call_args, arg_t_paths = edge
    frame_map = _node_frame_map(idx, prefix, t_frames, cframes, test_param_idxs)
    callee_prefix = frame_map.get(p_owner, prefix) + p_rel
    next_cframes = (tuple(sorted(frame_map.items()))
                    if idx in ctx.closure_owners else cframes)
    for callee, cap_pvals in _resolve_targets(raw_callee, pvals, ctx):
        spec = ctx.param_specs[callee]
        callee_t_frames = tuple(sorted({
            p_idx: frame_map.get(a_owner, prefix) + a_rel
            for arg_idx, (a_owner, a_rel) in arg_t_paths
            if (p_idx := _param_index(spec, arg_idx)) is not None
        }.items()))
        bound = _bind_param_vals(callee, call_args, pvals, ctx)
        cal_pvals = dict(cap_pvals)
        for p_idx, vals in bound:
            cal_pvals[(callee, p_idx)] = vals
        next_pvals = tuple(sorted(cal_pvals.items()))
        next_state = (callee, callee_prefix, callee_t_frames, next_cframes,
                      next_pvals)
        if next_state not in seen:
            work.append((*next_state, None))
