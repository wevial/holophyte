import { expect, test } from "bun:test";
import { hostItems, mergeHosts, peerAddresses, type PollResult } from "../src/lib/hosts";
import type { PollBodies } from "../src/lib/poll";
import type { Attention, HostStatus, Status } from "../src/lib/types";
import { NO_ATTENTION, fixture } from "./harness";

const working = await fixture<Status>("working.json");
const second = await fixture<Status>("idle_second_host.json");
const hostFixture = (await Bun.file(new URL("../../tests/fixtures/serve/host-status.json", import.meta.url)).json()) as HostStatus;

const ok = (address: string, status: Status): PollResult<PollBodies & { status: Status }> => ({
  address,
  base: `http://${address}`,
  ok: true,
  status,
  attention: NO_ATTENTION,
});
const down = (address: string, error: string): PollResult<PollBodies & { status: Status }> => ({ address, base: `http://${address}`, ok: false, error });

test("/peers lists the origin first and each peer once; the origin's own address is never repeated", () => {
  const hosts = peerAddresses("http://writer:7710", { self: "writer:7710", peers: ["writer-2:7710", "writer:7710"] });
  expect(hosts).toEqual([
    { address: "writer:7710", base: "http://writer:7710" },
    { address: "writer-2:7710", base: "http://writer-2:7710" },
  ]);
  expect(peerAddresses("http://writer:7710", { daemons: ["writer-2:7710"] }).map((host) => host.address)).toEqual([
    "writer:7710",
    "writer-2:7710",
  ]);
  expect(peerAddresses("http://writer:7710", null)).toEqual([{ address: "writer:7710", base: "http://writer:7710" }]);
});

test("a timed-out peer keeps its last good status beside the error, and the next good answer clears it", () => {
  const first = mergeHosts([], [ok("writer:7710", working), ok("writer-2:7710", second)], 1_000);
  expect(first.map((host) => [host.address, host.project, host.error, host.seen_ms])).toEqual([
    ["writer:7710", "/srv/dev/writer", null, 1_000],
    ["writer-2:7710", "/srv/dev/writer-2", null, 1_000],
  ]);

  const then = mergeHosts(first, [ok("writer:7710", working), down("writer-2:7710", "http://writer-2:7710/status timed out")], 11_000);
  const [, lost] = then;
  expect(lost!.error).toBe("http://writer-2:7710/status timed out");
  expect(lost!.status).toEqual(second);
  expect(lost!.project).toBe("/srv/dev/writer-2");
  expect(lost!.seen_ms).toBe(1_000);
  expect(lost!.polled_ms).toBe(11_000);
  // The unreachable row is one critical item on the host's project, aged from the last good answer.
  const items = hostItems(lost!, 51_000);
  expect(items.length).toBe(1);
  expect(items[0]).toMatchObject({ kind: "unreachable", level: "critical", project: "/srv/dev/writer-2", last_seen_ms: 1_000 });

  const back = mergeHosts(then, [ok("writer:7710", working), ok("writer-2:7710", second)], 21_000);
  expect(back[1]!.error).toBeNull();
  expect(back[1]!.seen_ms).toBe(21_000);

  // A peer that has never answered is a record with no status at all.
  const never = mergeHosts(first, [ok("writer:7710", working), down("writer-3:7710", "connection refused")], 31_000);
  expect(never[1]).toMatchObject({ address: "writer-3:7710", status: null, project: null, seen_ms: null, error: "connection refused" });
});

test("when a daemon or host-project route switches projects on a failed poll with validated identity, mergeHosts prefers the new project path and drops prior project data", () => {
  type TestBodies = PollBodies & { status: Status };
  const activeAttention: Attention = {
    level: "attention",
    now: 1_000,
    items: [{ kind: "blocked", level: "attention", ticket: "OLD-1", run: 1, project: "/srv/dev/writer-2" }],
  };

  const initialProject = mergeHosts<TestBodies>(
    [],
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: true, status: second, attention: activeAttention }],
    1_000,
  );
  const sameProjectFailed = mergeHosts<TestBodies>(
    initialProject,
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: false, status: 503, error: "http://writer-2:7710/attention answered 503", project: "/srv/dev/writer-2" }],
    2_000,
  );
  expect(sameProjectFailed[0]).toMatchObject({
    project: "/srv/dev/writer-2",
    status: second,
    attention: activeAttention,
    seen_ms: 1_000,
    error: "http://writer-2:7710/attention answered 503",
  });

  const switchedProjectFailed = mergeHosts<TestBodies>(
    initialProject,
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: false, status: 503, error: "http://writer-2:7710/attention answered 503", project: "/srv/dev/new-proj" }],
    3_000,
  );
  expect(switchedProjectFailed).toHaveLength(1);
  expect(switchedProjectFailed[0]).toMatchObject({
    key: "writer-2:7710",
    base: "http://writer-2:7710",
    project: "/srv/dev/new-proj",
    status: null,
    attention: null,
    seen_ms: null,
    error: "http://writer-2:7710/attention answered 503",
  });

  const oldApp = { ...hostFixture.projects[0]!, name: "app", path: "/srv/dev/old", host: "writer-2", runs: [] };
  const keepEntry = { ...hostFixture.projects[0]!, name: "keep", path: "/srv/dev/keep", host: "writer-2", runs: [] };
  const initialHost = mergeHosts<TestBodies>(
    [],
    [{
      address: "writer-2:7710",
      base: "http://writer-2:7710",
      ok: true,
      host: { ...hostFixture, projects: [oldApp, keepEntry] },
      host_attention: NO_ATTENTION,
      projects: [
        { name: "app", path: "/srv/dev/old", ok: true, status: { ...second, project: "/srv/dev/old" }, attention: activeAttention },
        { name: "keep", path: "/srv/dev/keep", ok: true, status: { ...working, project: "/srv/dev/keep" }, attention: NO_ATTENTION },
      ],
    }],
    1_000,
  );

  const newApp = { ...oldApp, path: "/srv/dev/new" };
  const hostRootFailed = mergeHosts<TestBodies>(
    initialHost,
    [{
      address: "writer-2:7710",
      base: "http://writer-2:7710",
      ok: false,
      status: 503,
      error: "http://writer-2:7710/attention answered 503",
      host: { ...hostFixture, projects: [newApp, keepEntry] },
    }],
    2_000,
  );
  expect(hostRootFailed).toHaveLength(2);
  expect(hostRootFailed[0]).toMatchObject({
    name: "app",
    project: "/srv/dev/new",
    status: null,
    attention: null,
    seen_ms: null,
    root_failed: true,
    root_status_ok: true,
  });
  expect(hostRootFailed[1]).toMatchObject({
    name: "keep",
    project: "/srv/dev/keep",
    status: { ...working, project: "/srv/dev/keep" },
    attention: NO_ATTENTION,
    seen_ms: 1_000,
    root_failed: true,
    root_status_ok: true,
  });

  const hostProjectFailed = mergeHosts<TestBodies>(
    initialHost,
    [{
      address: "writer-2:7710",
      base: "http://writer-2:7710",
      ok: true,
      host: { ...hostFixture, projects: [newApp, keepEntry] },
      host_attention: NO_ATTENTION,
      projects: [
        { name: "app", path: "/srv/dev/new", ok: false, error: "no store yet" },
        { name: "keep", path: "/srv/dev/keep", ok: true, status: { ...working, project: "/srv/dev/keep" }, attention: NO_ATTENTION },
      ],
    }],
    3_000,
  );
  expect(hostProjectFailed[0]).toMatchObject({
    name: "app",
    project: "/srv/dev/new",
    status: null,
    attention: null,
    seen_ms: null,
    error: "no store yet",
  });

  const hostSwitchedToProject = mergeHosts<TestBodies>(
    initialHost,
    [{
      address: "writer-2:7710",
      base: "http://writer-2:7710",
      ok: false,
      status: 503,
      error: "http://writer-2:7710/attention answered 503",
      project: "/srv/dev/standalone",
    }],
    4_000,
  );
  expect(hostSwitchedToProject).toHaveLength(1);
  expect(hostSwitchedToProject[0]).toMatchObject({
    key: "writer-2:7710",
    base: "http://writer-2:7710",
    project: "/srv/dev/standalone",
    status: null,
    attention: null,
    seen_ms: null,
  });
  expect(hostSwitchedToProject[0]!.host_status).toBeUndefined();

  const unseenAttentionOnly = mergeHosts<TestBodies>(
    [],
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: false, status: 503, error: "http://writer-2:7710/status answered 503", attention_project: "/srv/dev/writer-2" }],
    5_000,
  );
  expect(unseenAttentionOnly[0]).toMatchObject({ project: null, status: null, error: "http://writer-2:7710/status answered 503" });

  const sameAttentionProject = mergeHosts<TestBodies>(
    initialProject,
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: false, status: 503, error: "http://writer-2:7710/status answered 503", attention_project: "/srv/dev/writer-2" }],
    6_000,
  );
  expect(sameAttentionProject[0]).toMatchObject({
    project: "/srv/dev/writer-2",
    status: second,
    attention: activeAttention,
    seen_ms: 1_000,
  });

  const switchedAttentionProject = mergeHosts<TestBodies>(
    initialProject,
    [{ address: "writer-2:7710", base: "http://writer-2:7710", ok: false, status: 503, error: "http://writer-2:7710/status answered 503", attention_project: "/srv/dev/new-proj" }],
    7_000,
  );
  expect(switchedAttentionProject[0]).toMatchObject({
    project: "/srv/dev/new-proj",
    status: null,
    attention: null,
    seen_ms: null,
    error: "http://writer-2:7710/status answered 503",
  });
});

