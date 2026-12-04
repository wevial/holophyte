from holophyte.revert.checks import MAIN, dependent_lines, title_prefix
from holophyte.tickets.ticket_template import (
    FENCE_RE,
    LIST_ITEM_RE,
    MAX_IN_SCOPE,
    PLACEHOLDER_RE,
    _prose_paths,
)

ESTIMATE_MIN = 30


def plain(text):
    return text.replace("<", "&lt;").replace("{{", "{&#123;")


def shown(path):
    return plain(path) if PLACEHOLDER_RE.search(path) else f"`{path}`"


def html_code(text):
    return (text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace("`", "&#96;")
            .replace("{{", "{&#123;")
            .replace("~~~", "&#126;~~"))


def multiline_note(command, why):
    lines = command.split("\n")
    unsafe = (any(_prose_paths(command))
              or any(FENCE_RE.match(line.strip())
                     or (LIST_ITEM_RE.match(line.strip())
                         and PLACEHOLDER_RE.search(line))
                     for line in lines))
    if unsafe:
        escaped = [html_code(line) for line in lines]
        body = "\n".join(
            f"  <pre><code>{line}" if index == 0
            else (f"  {line}" if line else "")
            for index, line in enumerate(escaped))
        return f"- Dropped verify command ({why}):\n{body}\n  </code></pre>"
    body = "\n".join(f"  {line}" if line else "" for line in lines)
    return f"- Dropped verify command ({why}):\n  ```\n{body}\n  ```"


def dropped_note(item):
    why = (f"this revert removes {plain(item.path)}" if item.added else
           f"{MAIN} no longer has {plain(item.path)}")
    if "\n" in item.command:
        return multiline_note(item.command, why)
    raw = item.command.strip()
    if ("`" in raw or PLACEHOLDER_RE.search(raw)
            or any(_prose_paths(f"`{raw}`"))):
        cmd = f'"{plain(raw).replace("`", "&#96;")}"'
    else:
        cmd = f"`{raw}`"
    return f"- Dropped verify command {cmd}: {why}."


def revert_ticket(merge, reason, found):
    reason = plain(" ".join(reason.split()))
    mainline = " -m 1" if merge.parents > 1 else ""
    quoted = [shown(path) for path in merge.files]
    files = ", ".join(quoted)
    scope = ([f"- {path}" for path in quoted] if len(quoted) <= MAX_IN_SCOPE
             else [f"- {files}"])
    reverts_line = f"This reverts commit {merge.sha}"
    verify = merge.verify or (f"git log -1 --format=%B | grep -qF '{reverts_line}'",)
    how = (f"the verify commands are those of {merge.key}'s whose paths"
           " still hold after the revert"
           if merge.verify else
           f"none of {merge.key}'s verify commands still hold after the"
           " revert, so verify checks the revert commit")
    return "\n".join([
        "+++",
        'ui_change = "none"',
        f"estimate = {ESTIMATE_MIN}",
        "depends_on = []",
        "+++",
        f"# {title_prefix(merge.key)}{merge.title}",
        "",
        "## Summary",
        "",
        f"Undo {merge.key}'s merge: {reason}",
        "",
        f"Merge sha: `{merge.sha}`.",
        "",
        f"Files: {files}.",
        "",
        f"Dependents: {plain('; '.join(dependent_lines(found)))}.",
        "",
        f"Reverts: {merge.key} at {merge.sha}",
        "",
        "## What / Why / How",
        "",
        "**What:** Run `git -c revert.reference=false revert --no-edit"
        f"{mainline} {merge.sha}` in the"
        " task worktree and"
        " commit nothing else. If it conflicts, stop without resolving it"
        " and say so as an unmet criterion.",
        "",
        f"**Why:** {reason}",
        "",
        f"**How:** `git revert` alone; {how}.",
        "",
        "## In scope",
        "",
        *scope,
        "",
        "## Out of scope",
        "",
        "- Any change beyond the revert commit, a conflict's resolution"
        " included.",
        "",
        "## Acceptance criteria",
        "",
        "- [ ] The candidate is a single commit whose message carries"
        f" `{reverts_line}` and whose diff touches only"
        " the files listed under In scope.",
        "",
        "## Verify command(s)",
        "",
        "```",
        "\n".join(verify),
        "```",
        "",
        "## Implementation notes",
        "",
        "- A dependent above changed a file this revert restores, so the"
        " revert may conflict with it." if found else
        "- No later merge on main changed these files.",
        *(dropped_note(item) for item in merge.dropped_verify),
        "",
        "## Open questions",
        "",
        "- None",
        "",
    ])
