import contextlib
import contextvars
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from holophyte import deadline
from holophyte.config import config_tables
from holophyte.loop.gates import InfraFailure
from holophyte.redact import known_secrets, outbound
from holophyte.tickets import ticket_template

REMOTE = "origin"
BASE = "main"
# Both are names `gh` itself honours, so an operator sets one thing.
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
GH = "gh"
GH_NEVER_CONNECTED = ("dial tcp", "connection refused", "no such host",
                      "network is unreachable")
GH_RETRY_S = (5, 15)
API = "https://api.github.com"
JSON = "application/vnd.github+json"
HTML_JSON = "application/vnd.github.html+json"
TERMINAL_ESCAPE = re.compile(r"\x1b(?:\][^\x07\x1b\n]*(?:\x07|\x1b\\)?"
                             r"|\[[0-?]*[ -/]*[@-~]|[ -/]*[0-~]?)")
# A call unanswered this long is a route down: fail rather than hold a lease.
PR_TIMEOUT = 120
CHECK_POLL_S = 30
CHECK_WAIT_S = 1800
SLEEP = time.sleep
NO_AUTHOR = "ci"

REPLY_MUTATION = """
mutation($thread: ID!, $body: String!) {
  addPullRequestReviewThreadReply(
      input: {pullRequestReviewThreadId: $thread, body: $body}) {
    comment { url }
  }
}"""
RESOLVE_MUTATION = """
mutation($thread: ID!) {
  resolveReviewThread(input: {threadId: $thread}) { thread { isResolved } }
}"""
REACT_MUTATION = """
mutation($subject: ID!) {
  addReaction(input: {subjectId: $subject, content: EYES}) {
    reaction { content }
  }
}"""
OPEN_PULL_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $branch, states: OPEN, first: 1) {
      nodes { url }
    }
  }
}"""


class MergeRefused(Exception):
    pass


_BEFORE_MERGE = contextvars.ContextVar("_BEFORE_MERGE", default=None)


@dataclass(frozen=True)
class PullRequest:
    host: str
    owner: str
    name: str
    number: int
    url: str
    awaited: tuple = ()

    @property
    def repo(self):
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Comment:
    author: str
    body: str
    author_kind: str = "unknown"
    node_id: str = ""
    acknowledged: bool = False


@dataclass(frozen=True)
class Thread:
    id: str
    path: str
    line: int | None
    author: str
    body: str
    url: str
    outdated: bool = False
    replies: tuple = ()
    # Unknown authors (including deleted accounts) are treated as people.
    author_kind: str = "unknown"
    kind: str = "review"
    classification: str = ""
    request: str = ""
    intent: str = "unmarked"
    triage: dict | None = None
    node_id: str = ""
    acknowledged: bool = False

    @property
    def comments(self):
        return (Comment(self.author, self.body, self.author_kind, self.node_id,
                        self.acknowledged),) + self.replies


@dataclass(frozen=True)
class PrState:
    """UNKNOWN `mergeable` is never a license to merge."""

    threads: tuple
    checks: str  # "success", "pending" or "failure"
    head_sha: str | None
    merged: bool = False
    merge_sha: str | None = None
    closed_by: str | None = None
    closed: bool = False
    mergeable: str = "UNKNOWN"
    updated_at: int | None = None
    review: str | None = None
    pending_contexts: tuple = ()
    failed_checks: tuple = ()
    optional_failures: tuple = ()
    missing_checks: tuple = ()
    awaiting: tuple = ()
    draft: bool = False
    node_id: str = ""
    console_answers: tuple = ()
    notes: tuple = ()


def origin_url(target):
    r = subprocess.run(["git", "remote", "get-url", REMOTE], cwd=target.path,
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def token_from_env(environ=None):
    """The value goes to the request header and nowhere else."""
    environ = os.environ if environ is None else environ
    for name in TOKEN_VARS:
        value = environ.get(name, "").strip()
        if value:
            return value
    return None


def check_pr_route(target):
    """`gh auth status` probes, never writes; with no `gh` no token is sent."""
    if origin_url(target) is None:
        raise SystemExit(
            f"[holo2] {target.config_path}: [merge] mode = \"pr\" pushes the task "
            f"branch to `{REMOTE}`, and {target.path} has no `{REMOTE}` remote "
            f"-- add one (`git remote add {REMOTE} URL`) or set [merge] mode "
            "to \"local\"")
    if shutil.which(GH) is not None:
        try:
            probe = subprocess.run([GH, "auth", "status"], cwd=target.path,
                                   capture_output=True, text=True,
                                   timeout=PR_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise SystemExit(
                f"[holo2] {target.config_path}: [merge] mode = \"pr\" opens pull "
                f"requests through `{GH}`, and `{GH} auth status` did not answer "
                f"in {PR_TIMEOUT}s") from None
        if probe.returncode:
            detail = (probe.stderr or probe.stdout).strip().splitlines()
            reason = detail[-1] if detail else f"exit {probe.returncode}"
            raise SystemExit(
                f"[holo2] {target.config_path}: [merge] mode = \"pr\" opens pull "
                f"requests through `{GH}`, and `{GH} auth status` failed: "
                f"{reason} -- run `{GH} auth login` or set [merge] mode to "
                "\"local\"")
        return
    if token_from_env() is None:
        names = " or ".join(TOKEN_VARS)
        raise SystemExit(
            f"[holo2] {target.config_path}: [merge] mode = \"pr\" opens pull "
            f"requests through `{GH}` or the GitHub API, and there is no "
            f"executable {GH!r} on PATH and no {names} in the environment -- "
            f"install `{GH}`, export a token, or set [merge] mode to \"local\"")


def pr_title(task_id, task):
    return f"{task_id}: {task}"


def pr_body_stub(task, reason, issue_url, native=False):
    summary = ticket_template.parse(task.get("body") or "").sections.get(
        "Summary", "").strip()
    paragraph = []
    for line in summary.splitlines():
        if not line.strip():
            break
        paragraph.append(line.strip())
    summary = " ".join(paragraph)[:600]
    reason = " ".join(reason.split())
    text = f"The description could not be written: {reason}"
    if summary:
        text = f"{summary}\n\n{text}"
    return pr_body_written(text, task["id"], issue_url, native)


# GitHub truncates past 256; a title longer than this is a paragraph.
PR_TITLE_MAX = 120


def parse_pr_text(reply, *, title_optional=False):
    if not reply:
        return None
    lines = reply.splitlines()
    for n, line in enumerate(lines):
        if line.lstrip().startswith("TITLE:"):
            title = line.lstrip()[len("TITLE:"):].strip()
            if not title or len(title) > PR_TITLE_MAX:
                return None
            return title, "\n".join(lines[n + 1:]).strip()
    return ("", reply.strip()) if title_optional else None


def pr_body_written(body, task_id, issue_url, native=False):
    body = (body or "").strip()
    link = f"Ticket: {task_id}" if native else f"Linear: {task_id}"
    if issue_url and not native:
        link = f"{link} ({issue_url})"
    return f"{body}\n\n{link}" if body else link


FOOTER_START = (r"^(?:Linear:|Ticket: "
                rf"{config_tables.NATIVE_KEY_SHAPE.pattern}-\d+[ \t]*\r?$)")
TICKET_LINE = re.compile(FOOTER_START + r"[^\n]*(?:\n|$)", re.MULTILINE)


def split_pr_body(body):
    """The first HTML comment after the ticket line starts externally owned text."""
    footer = TICKET_LINE.search(body)
    if footer is None:
        return body, "", "", ""
    tail_start = body.find("<!--", footer.end())
    region = body if tail_start < 0 else body[:tail_start]
    heading = re.search(r"^## Evidence[ \t]*\r?$", region, re.MULTILINE)
    evidence = ""
    if heading:
        end = re.search(rf"^## |{FOOTER_START}|<!--", body[heading.end():],
                        re.MULTILINE)
        cut = heading.end() + end.start() if end else len(body)
        evidence = body[heading.start():cut]
        body = body[:heading.start()] + body[cut:]
        footer = TICKET_LINE.search(body)
    own, link = body[:footer.start()], footer.group()
    rest = body[footer.end():]
    space = len(rest) - len(rest.lstrip("\r\n"))
    link += rest[:space]
    return own, link, evidence, rest[space:]


def replace_pr_text(body, text):
    _, link, evidence, tail = split_pr_body(body)
    before_linear = evidence and body.index(evidence) < body.index(link)
    preserved = evidence + link if before_linear else link + evidence
    return text.rstrip() + ("\n\n" if link else "") + preserved + tail


def replace_pr_evidence(body, section):
    own, link, evidence, tail = split_pr_body(body)
    section = section.rstrip()
    if not evidence:
        if not link:
            return f"{body.rstrip()}\n\n{section}"
        return (own.rstrip() + "\n\n" if own.strip() else "") + (
            f"{section}\n\n{link}{tail}")
    start = body.index(evidence)
    space = evidence[len(evidence.rstrip()):]
    return body[:start] + section + space + body[start + len(evidence):]


def edit_pr_body(target, pull, body):
    from holophyte.leak_guard import refuse_private_text

    refuse_private_text(target, pull_request_body=body)
    body = outbound(body, known_secrets(target.config()))
    if shutil.which(GH) is None:
        rest(target, pull, "PATCH", f"repos/{pull.repo}/pulls/{pull.number}",
             {"body": body})
        return
    try:
        result = subprocess.run(
            [GH, "pr", "edit", pull.url, "--body-file", "-"],
            cwd=target.path, input=body, capture_output=True, text=True,
            timeout=PR_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise InfraFailure(f"{GH} pr edit did not answer in {PR_TIMEOUT}s") from None
    if result.returncode:
        detail = " ".join((result.stderr or result.stdout).split())[-500:]
        raise InfraFailure(f"{GH} pr edit failed: {detail}")


def push_branch(target, branch, notes=(), sha=None):
    from holophyte.pr.pullrequest import _prepare_push

    ref = _prepare_push(target, branch, notes, sha)
    refspec = f"{ref}:refs/heads/{branch}" if ref != branch else branch
    try:
        r = subprocess.run(["git", "push", REMOTE, refspec], cwd=target.path,
                           capture_output=True, text=True, timeout=PR_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise InfraFailure(f"git push {REMOTE} {branch} did not answer in "
                           f"{PR_TIMEOUT}s; branch preserved") from None
    if r.returncode:
        detail = " ".join((r.stderr or r.stdout).split())[-500:]
        raise InfraFailure(f"git push {REMOTE} {branch} failed: {detail};"
                           " branch preserved, no pull request opened")


def create_pull_request(target, branch, title, body, draft=False):
    from holophyte.leak_guard import refuse_private_text

    refuse_private_text(target, pull_request_title=title,
                        pull_request_body=body)
    secrets = known_secrets(target.config())
    title, body = outbound(title, secrets), outbound(body, secrets)
    if shutil.which(GH) is not None:
        return _create_with_gh(target, branch, title, body, draft)
    token = token_from_env()
    if token is None:
        raise InfraFailure(f"no {GH!r} on PATH and no "
                           f"{' or '.join(TOKEN_VARS)} in the environment;"
                           f" branch {branch} pushed and preserved, no pull"
                           " request opened")
    return _create_with_api(target, branch, title, body, token, draft)


def _create_with_gh(target, branch, title, body, draft):
    """Without `--repo`, `gh` opens the PR in its own default repository."""
    repo = origin_url(target)
    if repo is None:
        raise InfraFailure(f"no `{REMOTE}` remote to open the pull request"
                           f" in; branch {branch} preserved")
    argv = [GH, "pr", "create", "--repo", repo, "--base", BASE,
            "--head", branch, *(["--draft"] if draft else []),
            "--title", title, "--body-file", "-"]
    try:
        r = subprocess.run(argv, cwd=target.path, input=body,
                           capture_output=True, text=True, timeout=PR_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise InfraFailure(f"{GH} pr create did not answer in {PR_TIMEOUT}s;"
                           f" branch {branch} pushed and preserved") from None
    url = _url_in(r.stdout) if r.returncode == 0 else None
    if url is None:
        detail = " ".join((r.stderr or r.stdout).split())[-500:]
        detail = detail or "no URL in its output"
        raise InfraFailure(f"{GH} pr create failed: {detail}; branch {branch}"
                           " pushed and preserved")
    return url


def _create_with_api(target, branch, title, body, token, draft):
    repo = repo_of(origin_url(target))
    if repo is None:
        raise InfraFailure(f"cannot read OWNER/REPO off the {REMOTE} URL;"
                           f" branch {branch} pushed and preserved")
    payload = json.dumps({"title": title, "body": body, "head": branch,
                          "base": BASE, **({"draft": True} if draft else {})}).encode()
    request = urllib.request.Request(
        f"{API}/repos/{repo}/pulls", data=payload, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "holophyte"})
    try:
        with urllib.request.urlopen(request, timeout=PR_TIMEOUT) as response:
            answer = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        # The answer names the refusal; the token's header is not in it.
        detail = " ".join(e.read().decode("utf-8", "replace").split())[-500:]
        raise InfraFailure(f"GitHub refused the pull request ({e.code}):"
                           f" {detail}; branch {branch} pushed and"
                           " preserved") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise InfraFailure(f"GitHub did not answer the pull request:"
                           f" {e}; branch {branch} pushed and"
                           " preserved") from None
    url = answer.get("html_url") if isinstance(answer, dict) else None
    if not url:
        raise InfraFailure("GitHub answered the pull request without a URL;"
                           f" branch {branch} pushed and preserved")
    return url


def repo_of(url):
    if not url:
        return None
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _url_in(text):
    """`gh pr create` prints progress first and the PR URL last."""
    urls = re.findall(r"https://\S+", text or "")
    return urls[-1] if urls else None


def open_pull_request(target, branch):
    # Imported at the call: `pr_status` imports this module at its top.
    from holophyte.pr.pr_status import parse_pr_url
    pull = _origin_pull(target)
    if pull is None:
        return None
    data = graphql(target, pull, OPEN_PULL_QUERY,
                   {"owner": pull.owner, "name": pull.name,
                    "branch": branch})
    repository = data.get("repository") if isinstance(data, dict) else None
    nodes = (((repository or {}).get("pullRequests") or {})
             .get("nodes"))
    if not nodes:
        return None
    first = nodes[0]
    url = first.get("url") if isinstance(first, dict) else None
    if not isinstance(url, str) or parse_pr_url(url) is None:
        raise InfraFailure(f"GitHub answered the open pull requests of"
                           f" {branch} without a readable URL:"
                           f" {_short(first)}")
    return url


def _origin_pull(target):
    # Imported at the call: `pr_status` imports this module at its top.
    from holophyte.pr.pr_status import parse_pr_url
    if not (url := origin_url(target)):
        return None
    text = re.sub(r"^(ssh://git@[^/:]+):\d+/", r"\1/", url.strip())
    ssh = re.match(r"(?:ssh://)?git@(?:ssh\.(?=github\.com[:/]))?"
                   r"([^/:]+)[:/](.*)", text)
    if ssh:
        text = f"https://{ssh.group(1)}/{ssh.group(2)}"
    text = re.sub(r"\.git$", "", text.rstrip("/"))
    return parse_pr_url(f"{text}/pull/0")


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0 else None


def _comment_url(node):
    nodes = (node.get("comments") or {}).get("nodes") or ()
    first = next((c for c in nodes if isinstance(c, dict)), None)
    return first.get("url") if first else None


def acknowledged(node):
    groups = node.get("reactionGroups") if isinstance(node, dict) else None
    return any(isinstance(g, dict) and g.get("content") == "EYES"
               and g.get("viewerHasReacted") is True for g in groups or ())


def react_eyes(target, pull, node_id):
    graphql(target, pull, REACT_MUTATION, {"subject": node_id})


def reply_thread(target, pull, thread_id, body):
    graphql(target, pull, REPLY_MUTATION, {"thread": thread_id, "body": body})


def comment_on_pull(target, pull, body):
    return rest(target, pull, "POST",
                f"repos/{pull.repo}/issues/{pull.number}/comments", {"body": body})


def resolve_thread(target, pull, thread_id):
    graphql(target, pull, RESOLVE_MUTATION, {"thread": thread_id})


def add_label(target, pull, label):
    return rest(target, pull, "POST",
                f"repos/{pull.repo}/issues/{pull.number}/labels",
                {"labels": [label]})


def remove_label(target, pull, label):
    return rest(target, pull, "DELETE",
                f"repos/{pull.repo}/issues/{pull.number}/labels/"
                f"{urllib.parse.quote(label, safe='')}")


def rerun_workflow_run(target, pull, workflow_run_id):
    return rest(target, pull, "POST",
                f"repos/{pull.repo}/actions/runs/{workflow_run_id}/rerun")


def merge_pull_request(target, pull, sha):
    method = config_tables.merge_config(target).pr_merge_method
    payload = {"merge_method": method, "sha": sha}
    if method in {"squash", "merge"}:
        details = rest(target, pull, "GET", f"repos/{pull.repo}/pulls/{pull.number}")
        summary = re.search(r"^## Summary\s*\n(.*?)(?=^## |\Z)",
                            details.get("body") or "", re.MULTILINE | re.DOTALL)
        payload.update(
            commit_title=f"{details['title']} (#{pull.number})",
            commit_message=re.split(r"\n\s*\n", summary.group(1).strip())[0]
            if summary else "")
    if (hook := _BEFORE_MERGE.get()) is not None:
        hook()
    path = f"repos/{pull.repo}/pulls/{pull.number}/merge"
    try:
        answer = rest(target, pull, "PUT", path, payload)
    except InfraFailure as e:
        # `_call` folds every non-2xx into one exception: read the status off it.
        msg, gh_prefix = str(e), f"{GH} api {path} failed: "
        refused = re.match(
            rf"GitHub refused PUT {re.escape(path)} \((405|409|422)\):", msg)
        if refused or (msg.startswith(gh_prefix) and re.search(
                r"\bHTTP (405|409|422)\b", msg[len(gh_prefix):], re.I)):
            raise MergeRefused(msg) from None
        raise
    sha = answer.get("sha") if isinstance(answer, dict) else None
    if not sha or not answer.get("merged"):
        raise MergeRefused(f"GitHub did not merge {pull.url}:"
                           f" {_short(answer)}")
    return sha


def graphql(target, pull, query, variables):
    answer = _call(target, pull.host, "POST", "graphql",
                   {"query": query, "variables": variables})
    if not isinstance(answer, dict):
        raise InfraFailure(f"GitHub GraphQL answered {_short(answer)}")
    if errors := answer.get("errors"):
        first = errors[0] if isinstance(errors, list) else errors
        msg = first.get("message") if isinstance(first, dict) else str(first)
        err = InfraFailure(f"GitHub GraphQL refused: {msg}")
        err.graphql_answer = answer
        raise err
    return answer.get("data") or {}


def rest(target, pull, method, path, payload=None, *, timeout=None):
    if timeout is None:
        return _call(target, pull.host, method, path, payload)
    return _call(target, pull.host, method, path, payload, timeout=timeout)


def pull_body_html(target, pull):
    answer = _call(target, pull.host, "GET",
                   f"repos/{pull.repo}/pulls/{pull.number}", None,
                   accept=HTML_JSON)
    return answer.get("body_html") or ""


def job_log(target, pull, job_id, query=""):
    """The endpoint redirects to plain text, not JSON."""
    path = f"repos/{pull.owner}/{pull.name}/actions/jobs/{job_id}/logs"
    path += f"?{query}" if query else ""
    if shutil.which(GH) is not None:
        text = _gh_output(target, pull.host, "GET", path, None,
                          flags=["--allow-escape-sequences"])
    else:
        text = _api_output(pull.host, "GET", path, None, _route_token())
    return TERMINAL_ESCAPE.sub("", text)


def artifact_zip(target, pull, artifact_id):
    path = (f"repos/{pull.owner}/{pull.name}/actions/artifacts/"
            f"{artifact_id}/zip")
    if shutil.which(GH) is None:
        return _api_bytes(pull.host, "GET", path, None, _route_token(), JSON)
    deadline.admit(f"GitHub's GET {path} request")
    try:
        r = subprocess.run([GH, "api", "--hostname", pull.host, "--method",
                            "GET", path], cwd=target.path, input=b"",
                           capture_output=True, timeout=PR_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise InfraFailure(f"{GH} api {path} did not answer in"
                           f" {PR_TIMEOUT}s") from None
    if r.returncode:
        detail = " ".join(r.stderr.decode("utf-8", "replace").split())[-500:]
        raise InfraFailure(f"{GH} api {path} failed: {detail or 'no output'}")
    return r.stdout


def _call(target, host, method, path, payload, accept=JSON, timeout=None):
    if shutil.which(GH) is not None:
        return _call_with_gh(target, host, method, path, payload, accept, timeout)
    return _call_with_api(host, method, path, payload, _route_token(), accept,
                          timeout)


def _route_token():
    token = token_from_env()
    if token is None:
        raise InfraFailure(f"no {GH!r} on PATH and no "
                           f"{' or '.join(TOKEN_VARS)} in the environment")
    return token


def _call_with_gh(target, host, method, path, payload, accept, timeout=None):
    stdout = _gh_output(target, host, method, path, payload, accept, timeout=timeout)
    try:
        return json.loads(stdout) if stdout.strip() else {}
    except ValueError:
        raise InfraFailure(f"{GH} api {path} answered something that is not"
                           f" JSON: {_short(stdout)}") from None


def _gh_output(target, host, method, path, payload, accept=JSON, flags=(),
               timeout=None):
    deadline.admit(f"GitHub's {method} {path} request")
    argv = [GH, "api", *flags, "--hostname", host, "--method", method, path]
    if accept != JSON:
        argv[2:2] = ["-H", f"Accept: {accept}"]
    body = None
    if payload is not None:
        argv += ["--input", "-"]
        body = json.dumps(payload)
    end = None if timeout is None else time.monotonic() + timeout
    for wait in (*GH_RETRY_S, None):
        r = (_gh_run(target, argv, body, path) if end is None else
             _gh_run(target, argv, body, path,
                     timeout=end - time.monotonic(), bound=timeout))
        if not r.returncode:
            return r.stdout
        if wait is None or not _never_connected(r.stderr):
            break
        if end is not None and end - time.monotonic() <= wait:
            break
        SLEEP(wait)
        deadline.admit(f"GitHub's {method} {path} request")
    if path == "graphql" and _graphql_errors(r.stdout):
        return r.stdout
    detail = " ".join((r.stderr or r.stdout).split())[-500:]
    raise InfraFailure(f"{GH} api {path} failed: {detail or 'no output'}")


def _graphql_errors(stdout):
    try:
        answer = json.loads(stdout)
    except ValueError:
        return False
    return isinstance(answer, dict) and bool(answer.get("errors"))


def _gh_run(target, argv, body, path, timeout=None, bound=None):
    limit = PR_TIMEOUT if timeout is None else timeout
    shown = limit if bound is None else bound
    message = f"{GH} api {path} did not answer in {shown:g}s"
    if limit <= 0:
        raise InfraFailure(message)
    try:
        return subprocess.run(argv, cwd=target.path, input=body or "",
                              capture_output=True, text=True,
                              timeout=limit)
    except subprocess.TimeoutExpired:
        raise InfraFailure(message) from None


def _never_connected(stderr):
    text = (stderr or "").lower()
    if re.search(r"\bhttp \d{3}\b", text):
        return False
    return any(pattern in text for pattern in GH_NEVER_CONNECTED)


def _call_with_api(host, method, path, payload, token, accept, timeout=None):
    text = _api_output(host, method, path, payload, token, accept, timeout)
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        raise InfraFailure(f"GitHub answered {method} {path} with something"
                           f" that is not JSON: {_short(text)}") from None


class _TokenStaysHome(urllib.request.HTTPRedirectHandler):
    """The job-log redirect leaves the API host: the token stays behind."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Past the host sweep's bound, the redirect is refused like the first.
        deadline.admit(f"GitHub's redirect to"
                       f" {urllib.parse.urlsplit(newurl).netloc}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and (urllib.parse.urlsplit(newurl).netloc
                                != urllib.parse.urlsplit(req.full_url).netloc):
            new.remove_header("Authorization")
        return new


class _BoundedRedirectHandler(_TokenStaysHome):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            raise urllib.error.HTTPError(
                newurl, code,
                f"{msg} - Redirection to url '{newurl}' is not allowed",
                headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


class _DeadlineStream(io.RawIOBase):
    def __init__(self, sock, raw, end):
        self._sock, self._raw, self._end = sock, raw, end

    def readable(self):
        return True

    def readinto(self, b):
        self._sock.settimeout(_remaining(self._end))
        return self._raw.readinto(b)

    def fileno(self):
        return self._raw.fileno()

    def close(self):
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


class _DeadlineSocket:
    def __init__(self, sock, end):
        self._sock, self._end = sock, end

    def sendall(self, data):
        with memoryview(data) as view, view.cast("B") as raw:
            pos = 0
            while pos < len(raw):
                self._sock.settimeout(_remaining(self._end))
                sent = self._sock.send(raw[pos:])
                if not sent:
                    raise ConnectionResetError("socket connection broken")
                pos += sent

    def makefile(self, mode="r", buffering=None, *args, **kwargs):
        if mode != "rb" or args or kwargs:
            return self._sock.makefile(mode, buffering, *args, **kwargs)
        raw = self._sock.makefile("rb", buffering=0)
        stream = _DeadlineStream(self._sock, raw, self._end)
        if buffering == 0:
            return stream
        size = io.DEFAULT_BUFFER_SIZE if buffering in (None, -1) else buffering
        return io.BufferedReader(stream, size)

    def close(self):
        self._sock.close()

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _quiet(fn, *args):
    with contextlib.suppress(OSError):
        fn(*args)


def _call_deadline(fn, end, *, on_timeout=lambda: None,
                   on_discard=lambda: None):
    lock = threading.Lock()
    done = timed_out = False
    result, error = [], []

    def run():
        nonlocal done
        try:
            value = fn()
        except BaseException as exc:
            with lock:
                on_discard()
                error.append(exc)
                done = True
        else:
            with lock:
                if timed_out:
                    on_discard()
                else:
                    result.append(value)
                done = True

    try:
        wait = _remaining(end)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
    except BaseException:
        on_discard()
        raise
    try:
        thread.join(wait)
    finally:
        with lock:
            if not done:
                timed_out = True
                on_timeout()
    if timed_out:
        raise TimeoutError("timed out")
    if error:
        raise error[0]
    return result[0]


def _https_context(end):
    return _call_deadline(
        lambda: urllib.request.HTTPSHandler()._context
        or ssl._create_default_https_context(), end)


def _connect_deadline(address, _timeout=None, source_address=None, *, end):
    host, port = address
    infos = _call_deadline(
        lambda: socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM), end)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    last_err = None
    for af, socktype, proto, _canon, sa in infos:
        left = _remaining(end)
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(left)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return _DeadlineSocket(sock, end)
        except BaseException as exc:
            if sock is not None:
                sock.close()
            if not isinstance(exc, OSError):
                raise
            last_err = exc
    raise last_err


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, end, **kwargs):
        self._end = end
        super().__init__(*args, **kwargs)
        self._create_connection = (
            lambda *a, **kw: _connect_deadline(*a, end=end, **kw))


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, end, context=None, **kwargs):
        self._end = end
        super().__init__(*args, context=context or _https_context(end),
                         **kwargs)
        self._create_connection = (
            lambda *a, **kw: _connect_deadline(*a, end=end, **kw))

    def connect(self):
        http.client.HTTPConnection.connect(self)
        raw = self.sock._sock
        raw.settimeout(_remaining(self._end))
        wrapped = self._context.wrap_socket(
            raw, server_hostname=self._tunnel_host or self.host,
            do_handshake_on_connect=False)
        self.sock = None
        _call_deadline(
            wrapped.do_handshake, self._end,
            on_timeout=lambda: _quiet(socket.socket.shutdown, wrapped,
                                      socket.SHUT_RDWR),
            on_discard=lambda: _quiet(wrapped.close))
        self.sock = _DeadlineSocket(wrapped, self._end)


class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, end):
        super().__init__()
        self._end = end

    def http_open(self, req):
        return self.do_open(_DeadlineHTTPConnection, req, end=self._end)


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, end):
        urllib.request.AbstractHTTPHandler.__init__(
            self, http.client.HTTPSConnection.debuglevel)
        self._end, self._context = end, None

    def https_open(self, req):
        self._context = self._context or _https_context(self._end)
        return self.do_open(_DeadlineHTTPSConnection, req, end=self._end,
                            context=self._context)


def _bounded_opener(end):
    proxies = {k: v for k, v in urllib.request.getproxies().items()
               if k.lower() in ("http", "https")}
    opener = urllib.request.OpenerDirector()
    for handler in (
            urllib.request.ProxyHandler(proxies),
            urllib.request.UnknownHandler(),
            _DeadlineHTTPHandler(end), _DeadlineHTTPSHandler(end),
            urllib.request.HTTPDefaultErrorHandler(),
            _BoundedRedirectHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def _timeout_detail(err, limit):
    reason = err.reason if isinstance(err, urllib.error.URLError) else err
    if isinstance(reason, TimeoutError):
        return f"timed out in {limit:g}s"
    return str(err)


def _api_output(host, method, path, payload, token, accept=JSON, timeout=None):
    return _api_bytes(host, method, path, payload, token, accept,
                      timeout=timeout).decode("utf-8", "replace")


def _api_read_default(request, method, path):
    try:
        opener = urllib.request.build_opener(_TokenStaysHome)
        with opener.open(request, timeout=PR_TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        try:
            detail = " ".join(
                e.read().decode("utf-8", "replace").split())[-500:]
        finally:
            e.close()
        raise InfraFailure(f"GitHub refused {method} {path} ({e.code}):"
                           f" {detail}") from None
    except (urllib.error.URLError, OSError) as e:
        raise InfraFailure(f"GitHub did not answer {method} {path}:"
                           f" {e}") from None


def _api_read_bounded(request, method, path, timeout):
    try:
        if timeout <= 0:
            raise TimeoutError("timed out")
        with _bounded_opener(time.monotonic() + timeout).open(
                request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        try:
            detail = (" ".join(
                e.read().decode("utf-8", "replace").split())[-500:]
                      or e.reason)
        except (OSError, http.client.HTTPException) as err:
            detail = _timeout_detail(err, timeout)
        finally:
            e.close()
        raise InfraFailure(f"GitHub refused {method} {path} ({e.code}):"
                           f" {detail}") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise InfraFailure(f"GitHub did not answer {method} {path}:"
                           f" {_timeout_detail(e, timeout)}") from None


def _api_bytes(host, method, path, payload, token, accept, timeout=None):
    deadline.admit(f"GitHub's {method} {path} request")
    base = API if host == "github.com" else f"https://{host}/api/v3"
    if path == "graphql":
        url = (f"{API}/graphql" if host == "github.com"
               else f"https://{host}/api/graphql")
    else:
        url = f"{base}/{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": accept,
                 "Content-Type": "application/json",
                 "User-Agent": "holophyte"})
    if timeout is None:
        return _api_read_default(request, method, path)
    return _api_read_bounded(request, method, path, timeout)


def _short(value):
    text = value if isinstance(value, str) else json.dumps(value)
    return " ".join(text.split())[:300]
