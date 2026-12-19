+++
# The ticket's typed fields, in TOML. Leave an optional field out, or
# uncomment and fill it.
#
# ui_change: "none" when the ticket changes no UI, "minor" for copy, a
# button style or spacing, "major" for a new or reworked layout, which
# needs an approved [mockup] on a project that sets [merge] ui_paths.
ui_change = "none"
# blast_radius: "high" or "medium" when the change is riskier than its
# diff shows. The factory sets each review round's tier from the diff;
# this field can raise the tier and never lower it.
# blast_radius = "medium"
# estimate: whole minutes, at most 90; split anything larger.
estimate = 30
# depends_on: the ticket keys this one waits on, like ["HOLO-7"]. The loop
# enforces only Linear blocks relations; anything outside Linear (DNS,
# human review, hardware) gates via triage: the ticket stays in Backlog
# until resolved, then moves to Todo. Keep it in sync with the relations.
depends_on = []
# orchestration: "off", "subagents" or "workflow" overrides the project's
# [agents.implementer] orchestration for this ticket's implement turn.
# orchestration = "subagents"
# implementer: a NAME runs the ticket on the
# [agents.implementer_profiles.NAME] profile; filing refuses a NAME the
# project does not configure.
# implementer = "NAME"
#
# [mockup]: only with ui_change = "major". url is the approved mock-up
# (https://claude.ai/artifact/ID, https://claude.ai/code/artifact/ID or a
# Lotuspod page, https://lotuspod.DOMAIN/NAME.html), approved the date it
# was approved and note what was approved.
# [mockup]
# url = "https://claude.ai/artifact/ID"
# approved = 2026-10-19
# note = "what was approved"
# [[mockup.boards]]: one entry per exported board. url is a .png snapshot,
# or the boards' .dc.html sources, canvas.json and PNGs as one .zip
# bundle, uploaded under the project's [merge.media_bucket] public_base;
# on a project with ui_paths and a bucket a major change needs at least
# one. The factory downloads them for the implementer. caption is optional.
# [[mockup.boards]]
# url = "https://media.example/board.png"
# caption = "board name"
# [[evidence]]: only when the ticket needs specific visual evidence; at
# most six entries, in capture order. file is NN-slug.png for a state or
# NN-slug.webm for a recorded flow, numbered from 01, which the implementer
# writes under [merge] ui_capture_dir (default e2e/capture); state is the
# page, state and interaction the capture shows.
# [[evidence]]
# file = "01-slug.png"
# state = "the page, state and interaction it shows"
+++
# {{TITLE}}

## Summary

<Describe the outcome in one or two sentences.>

## What / Why / How

**What:** <What observable behavior or capability are we delivering?>

**Why:** <What problem does this solve, for whom? Optional for personal projects.>

**How:** <Intended technical direction, important constraints, and existing patterns to reuse — without over-specifying incidental implementation details.>

## Reproduce

<!-- OPTIONAL: keep only for a bug report; its presence makes this a bug
     ticket, whose first turn commits a failing test before any fix.
     Delete the whole section otherwise. -->

<Steps that show the reported behaviour, and where it was seen: the deployment, URL or commit.>

## In scope

<!-- Scope caps, enforced by ticket_template.py: max 6 entries here, 10 acceptance criteria, 90 min estimate. Every list entry counts, whatever its marker. Split anything larger. -->

- <Behavior, surface, route, data, or integration included in this ticket.>

## Out of scope

- <Adjacent work or future enhancement that is explicitly excluded.>

## Acceptance criteria

- [ ] Given <starting condition>, when <action>, then <observable result>.
- [ ] <Only meaningful success, failure, empty, or permission outcomes.>
- [ ] <Existing behavior that must remain unchanged, when relevant.>

> Rules the reviewer enforces (each learned from a failed run):
> 1. Every behavioral claim needs a mechanical witness: a "default X" / "sorted
>    by Y" criterion must be pinned by a test or check that asserts the
>    observable order/behavior, written "(a test in FILE witnesses X)" —
>    presence alone lets the claim silently regress (KO-138).
> 2. A criterion is a closed list of named cases, never "every" or "any" over
>    an unstated set — the reviewer cannot witness an open set (run 138).
> 3. A ticket that adds a parser, matcher, classifier or protection rule lists
>    its supported forms, states the fail-safe behaviour for any unlisted form
>    (for example "when unsure, keep the test"), and puts "other forms are
>    follow-ups" in Out of scope.
> 4. "The suite and ruff pass" is never a criterion: the verify block already
>    enforces it and the reviewer cannot reproduce it in the container
>    (runs 92 and 93).
> 5. A grep pattern in the verify block never starts with a slash; write `[/]`
>    for a literal one (`grep -q 'GET [/]peers'`) — the validator reads a
>    quoted pattern beginning with a slash as an absolute path and refuses it.
> 6. After filing, the body changes only through `--file-ticket --update`, so
>    the stored contract and the validated file never drift apart.

## Verify command(s)

```
<Exact runnable command(s). Exit code 0 = pass. The factory runs these
mechanically before review and before merge; they must be non-interactive
and depend only on the repo plus its declared toolchain.>

Rules:
- Run from the repo/worktree root; use RELATIVE paths only (never `cd` to an
  absolute repo path — the factory executes these inside a per-task worktree).
- Assert BEHAVIOR (a command succeeds, output is valid, tests pass), not
  implementation details (specific filenames, internal structure). Where the
  code lives is the implementer's call if behavior holds.
- Keep each command deterministic and idempotent.
- Never assume an ambient interpreter: bare `python`, `python3`, or `pip`
  resolve to whatever is on PATH, which on a factory host may be another
  project's venv (holophyte-bugs.md #5). A command that needs the project
  venv must activate it first (`. .venv/bin/activate && ...`) or use the
  venv's interpreter path (`.venv/bin/python -m ...`).
- Name the focused test modules (`python3 -m unittest discover -s tests -p
  'test_x.py'` works for every module), never the whole suite: the pull
  request's checks run it.
```

## Contract checks

<!-- OPTIONAL: keep only if this ticket has a literal value that must not
     drift (a port, a URL, a version). Delete the whole section otherwise. -->

```
<relative/path/to/file>: <exact literal that must appear in that file>

Rules:
- One declaration per line: a RELATIVE repo path, a colon, then the literal.
- The literal is compared verbatim as a substring — no globs, no regex, no
  shell. The gate fails naming the path and the literal when it is absent.
```

## Implementation notes

- <Known constraints, dependencies, risks, rollout concerns, or useful code landmarks.>

## Story

<!-- OPTIONAL: keep only for a story's child ticket. It holds one line
     naming the child's role: `Role: completes W2`, `Role: advances W1, W3`
     or `Role: scaffolding`. Delete the whole section otherwise. -->

<Role: completes W2>

## Open questions

- None  <!-- must read exactly this before the ticket enters the pickable queue -->
