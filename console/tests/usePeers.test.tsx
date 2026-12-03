import { expect, test } from "bun:test";
import { z } from "zod";
import type { ContractBodies } from "../src/app/fleet";
import { pollPeers } from "../src/hooks/usePeers";
import { attentionSchema, hostAttentionSchema, hostStatusSchema, statusSchema } from "../src/lib/contract.gen";
import { mergeHosts, type PollResult } from "../src/lib/hosts";
import { tokenedFetch, type Fetch, type PollSchemas } from "../src/lib/poll";
import { forgetToken, storeToken } from "../src/lib/token";
import type { Attention, HostStatus, Status } from "../src/lib/types";
import { NO_ATTENTION, fixture, peersFetch } from "./harness";

const ORIGIN = "http://writer:7710";
const working = await fixture<Status>("working.json");
const serveStatus = (await Bun.file(new URL("../../tests/fixtures/serve/status.json", import.meta.url)).json()) as Status;
const serveAttention = (await Bun.file(new URL("../../tests/fixtures/serve/attention.json", import.meta.url)).json()) as Attention;
const serveHost = (await Bun.file(new URL("../../tests/fixtures/serve/host-status.json", import.meta.url)).json()) as HostStatus;

const unchecked: PollSchemas<{ status: Status; attention: Attention; host: HostStatus; hostAttention: Attention }> = {
  status: z.custom<Status>(),
  attention: z.custom<Attention>(),
  host: z.custom<HostStatus>(),
  hostAttention: z.custom<Attention>(),
};

const strictSchemas: PollSchemas<ContractBodies> = {
  status: statusSchema,
  attention: attentionSchema,
  host: hostStatusSchema,
  hostAttention: hostAttentionSchema,
};

test("a /peers that hangs to the deadline does not mark a known, healthy peer unreachable", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });
  // Abort-aware: a request whose signal is already aborted, or aborts while
  // pending, rejects the way the browser's fetch does.
  const abortAware: Fetch = (url, init) =>
    new Promise<Response>((resolve, reject) => {
      const signal = init?.signal;
      const fail = () => reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
      if (signal?.aborted) return fail();
      signal?.addEventListener("abort", fail, { once: true });
      if (url.endsWith("/peers")) return; // discovery never answers
      good(url, init).then(resolve, reject);
    });
  const known = mergeHosts(
    [],
    [
      { address: "writer:7710", base: ORIGIN, ok: true, status: working, attention: NO_ATTENTION },
      { address: "second:7710", base: PEER, ok: true, status: working, attention: NO_ATTENTION },
    ],
    0,
  );
  const results = await pollPeers(ORIGIN, known, { fetch: abortAware }, 30, unchecked);
  expect(results.map((result) => [result.address, result.ok])).toEqual([
    ["writer:7710", true],
    ["second:7710", true],
  ]);
});

test("a peer whose /status fails immediately does not wait for a slow /attention, while a valid /status still awaits /attention and keeps parsed identity on failure", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });

  let attentionStarted = false;
  let attentionSettled = false;
  let releaseAttention: ((response: Response) => void) | undefined;
  const slowAttentionFetch: Fetch = (url, init) => {
    if (url === `${PEER}/status`) return Promise.resolve(new Response("unavailable", { status: 503 }));
    if (url === `${PEER}/attention`) {
      attentionStarted = true;
      return new Promise<Response>((resolve) => {
        releaseAttention = (response) => {
          attentionSettled = true;
          resolve(response);
        };
      });
    }
    return good(url, init);
  };

  let timer: ReturnType<typeof setTimeout> | undefined;
  const poll = pollPeers(ORIGIN, [], { fetch: slowAttentionFetch }, 2_000, unchecked);
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("pollPeers waited for slow /attention")), 200);
  });
  try {
    const results = await Promise.race([poll, timeout]);
    expect(attentionStarted).toBe(true);
    expect(attentionSettled).toBe(false);
    expect(results).toEqual([
      { address: "writer:7710", base: ORIGIN, ok: true, status: working, attention: NO_ATTENTION },
      expect.objectContaining({ address: "second:7710", base: PEER, ok: false, status: 503 }),
    ]);
  } finally {
    if (timer != null) clearTimeout(timer);
    releaseAttention?.(new Response("unavailable", { status: 503 }));
  }
  await new Promise((resolve) => setTimeout(resolve, 0));

  let releaseSecondAttention!: (response: Response) => void;
  let secondAttentionStarted!: () => void;
  const attentionReady = new Promise<void>((resolve) => {
    secondAttentionStarted = resolve;
  });
  const failingAttentionFetch: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) {
      return new Promise<Response>((resolve) => {
        releaseSecondAttention = resolve;
        secondAttentionStarted();
      });
    }
    return good(url, init);
  };
  const withIdentity = pollPeers(ORIGIN, [], { fetch: failingAttentionFetch }, 2_000, unchecked);
  await attentionReady;
  releaseSecondAttention(new Response("unavailable", { status: 503 }));
  const identityResults = await withIdentity;
  expect(identityResults[1]).toMatchObject({
    address: "second:7710",
    base: PEER,
    ok: false,
    status: 503,
    project: "/srv/dev/second",
  });
});

test("a peer whose /attention fails with 503 while /status is stalled reports the attention failure promptly without waiting for timers or the /status deadline", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });

  let statusStarted = false;
  let statusSettled = false;
  let releaseStatus: ((response: Response) => void) | undefined;
  const stalledStatusFetch: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) return Promise.resolve(new Response("unavailable", { status: 503 }));
    if (url === `${PEER}/status`) {
      statusStarted = true;
      return new Promise<Response>((resolve, reject) => {
        const signal = init?.signal;
        const fail = () => {
          statusSettled = true;
          reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        };
        if (signal?.aborted) return fail();
        signal?.addEventListener("abort", fail, { once: true });
        releaseStatus = (response) => {
          statusSettled = true;
          resolve(response);
        };
      });
    }
    return good(url, init);
  };

  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  const heldTimers = new Map<number, () => void>();
  let nextTimerId = 1;
  globalThis.setTimeout = ((fn: TimerHandler) => {
    const id = nextTimerId++;
    if (typeof fn === "function") heldTimers.set(id, fn as () => void);
    return id as unknown as ReturnType<typeof setTimeout>;
  }) as unknown as typeof setTimeout;
  globalThis.clearTimeout = ((id: ReturnType<typeof setTimeout>) => {
    heldTimers.delete(id as unknown as number);
  }) as unknown as typeof clearTimeout;

  let timer: ReturnType<typeof setTimeout> | undefined;
  const late: PollResult<{ status: Status; attention: Attention; host: HostStatus; hostAttention: Attention }>[] = [];
  const poll = pollPeers(ORIGIN, [], { fetch: stalledStatusFetch }, 2_000, unchecked, (updated) => late.push(updated));
  const timeout = new Promise<never>((_, reject) => {
    timer = realSetTimeout(() => reject(new Error("pollPeers waited for a timer or stalled /status")), 200);
  });
  try {
    const results = await Promise.race([poll, timeout]);
    expect(heldTimers.size).toBe(0);
    expect(statusStarted).toBe(true);
    expect(statusSettled).toBe(false);
    expect(results).toEqual([
      { address: "writer:7710", base: ORIGIN, ok: true, status: working, attention: NO_ATTENTION },
      expect.objectContaining({
        address: "second:7710",
        base: PEER,
        ok: false,
        status: 503,
        error: `${PEER}/attention answered 503`,
      }),
    ]);
    releaseStatus?.(Response.json({ ...working, host: "second", project: "/srv/dev/second" }));
    await new Promise((resolve) => realSetTimeout(resolve, 10));
    expect(late).toEqual([
      expect.objectContaining({
        address: "second:7710",
        base: PEER,
        ok: false,
        status: 503,
        error: `${PEER}/attention answered 503`,
        project: "/srv/dev/second",
      }),
    ]);
  } finally {
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
    if (timer != null) realClearTimeout(timer);
    if (!statusSettled) releaseStatus?.(Response.json(working));
  }
  await new Promise((resolve) => setTimeout(resolve, 0));
});

test("an immediate /attention 401 is reported promptly when /status is stalled, driving needs_token and token_rejected", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });
  let statusSettled = false;
  const releasers: (() => void)[] = [];
  const stallingStatus: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) return Promise.resolve(new Response("Unauthorized", { status: 401 }));
    if (url === `${PEER}/status`) {
      return new Promise<Response>((_, reject) => {
        const signal = init?.signal;
        const fail = () => {
          statusSettled = true;
          reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        };
        if (signal?.aborted) return fail();
        signal?.addEventListener("abort", fail, { once: true });
        releasers.push(fail);
      });
    }
    return good(url, init);
  };

  const racePrompt = async <T,>(promise: Promise<T>): Promise<T> => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error("pollPeers waited for stalled /status")), 200);
    });
    try {
      return await Promise.race([promise, timeout]);
    } finally {
      if (timer != null) clearTimeout(timer);
    }
  };

  localStorage.clear();
  try {
    const bare = await racePrompt(pollPeers(ORIGIN, [], { fetch: tokenedFetch(stallingStatus) }, 2_000, unchecked));
    expect(statusSettled).toBe(false);
    expect(bare[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: false });
    const bareHosts = mergeHosts([], bare, 1000);
    expect(bareHosts[1]).toMatchObject({ error: null, needs_token: true, token_rejected: false });

    storeToken("second:7710", "stale-secret");
    const carried = await racePrompt(pollPeers(ORIGIN, [], { fetch: tokenedFetch(stallingStatus) }, 2_000, unchecked));
    expect(statusSettled).toBe(false);
    expect(carried[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: true });
    const carriedHosts = mergeHosts([], carried, 2000);
    expect(carriedHosts[1]).toMatchObject({ error: null, needs_token: true, token_rejected: true });
  } finally {
    for (const release of releasers) release();
    forgetToken("second:7710");
    localStorage.clear();
  }
});

test("an /attention 401 is reported when /status returns JSON that fails schema validation, driving needs_token and token_rejected", async () => {
  const PEER = "http://second:7710";
  const validAttention = { ...NO_ATTENTION, project: "/srv/dev/second" };
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: validAttention },
  });
  const badStatusBody = { project: 42 };
  const makeFetch = (attentionResponse: () => Promise<Response>): Fetch => (url, init) => {
    if (url === `${PEER}/status`) return Promise.resolve(Response.json(badStatusBody));
    if (url === `${PEER}/attention`) return attentionResponse();
    return good(url, init);
  };

  localStorage.clear();
  try {
    const schemaOnly = await pollPeers(ORIGIN, [], { fetch: makeFetch(() => Promise.resolve(Response.json(validAttention))) }, 2_000, strictSchemas);
    expect(schemaOnly[1]).toMatchObject({
      address: "second:7710",
      base: PEER,
      ok: false,
      contract_error: true,
      error: `Response contract mismatch: ${PEER}/status at project`,
    });

    const immediate401 = makeFetch(() => Promise.resolve(new Response("Unauthorized", { status: 401 })));
    const bare = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(immediate401) }, 2_000, strictSchemas);
    expect(bare[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: false });
    expect(mergeHosts([], bare, 1000)[1]).toMatchObject({ error: null, needs_token: true, token_rejected: false });

    storeToken("second:7710", "stale-secret");
    const carried = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(immediate401) }, 2_000, strictSchemas);
    expect(carried[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: true });
    expect(mergeHosts([], carried, 2000)[1]).toMatchObject({ error: null, needs_token: true, token_rejected: true });

    const delayed401 = makeFetch(() => new Promise<Response>((resolve) => {
      setTimeout(() => resolve(new Response("Unauthorized", { status: 401 })), 5);
    }));
    const delayed = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(delayed401) }, 2_000, strictSchemas);
    expect(delayed[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: true });
    expect(mergeHosts([], delayed, 3000)[1]).toMatchObject({ error: null, needs_token: true, token_rejected: true });

    const badHost401: Fetch = (url, init) => {
      if (url === `${PEER}/status`) return Promise.resolve(Response.json({ projects: ["invalid"] }));
      if (url === `${PEER}/attention`) return Promise.resolve(new Response("Unauthorized", { status: 401 }));
      return good(url, init);
    };
    const hostResult = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(badHost401) }, 2_000, strictSchemas);
    expect(hostResult[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: true });
    expect(mergeHosts([], hostResult, 4000)[1]).toMatchObject({ error: null, needs_token: true, token_rejected: true });
  } finally {
    forgetToken("second:7710");
    localStorage.clear();
  }
});

test("when /attention fails with 503 before a pending /status returns 401, pollPeers preserves the attention 503 instead of triggering token handling", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });

  const attentionFirstFetch: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) return Promise.resolve(new Response("unavailable", { status: 503 }));
    if (url === `${PEER}/status`) return Promise.resolve().then(() => new Response("Unauthorized", { status: 401 }));
    return good(url, init);
  };
  const statusFirstFetch: Fetch = (url, init) => {
    if (url === `${PEER}/status`) return Promise.resolve(new Response("Unauthorized", { status: 401 }));
    if (url === `${PEER}/attention`) return Promise.resolve().then(() => new Response("unavailable", { status: 503 }));
    return good(url, init);
  };

  localStorage.clear();
  try {
    storeToken("second:7710", "stale-secret");
    const attentionFirst = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(attentionFirstFetch) }, 2_000, unchecked);
    expect(attentionFirst[1]).toMatchObject({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 503,
      error: `${PEER}/attention answered 503`,
    });
    expect(mergeHosts([], attentionFirst, 1000)[1]).toMatchObject({
      error: `${PEER}/attention answered 503`,
      needs_token: false,
      token_rejected: false,
    });

    const statusFirst = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(statusFirstFetch) }, 2_000, unchecked);
    expect(statusFirst[1]).toMatchObject({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 401,
      token_sent: true,
    });
    expect(mergeHosts([], statusFirst, 2000)[1]).toMatchObject({
      error: null,
      needs_token: true,
      token_rejected: true,
    });
  } finally {
    forgetToken("second:7710");
    localStorage.clear();
  }
});

test("a prompt /attention 503 reports immediately while delivering a late schema-valid /status identity, and ignores a late schema-invalid /status", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: serveStatus, attention: serveAttention },
    [PEER]: { status: { ...serveStatus, host: "second", project: "/srv/dev/second" }, attention: serveAttention },
  });

  const runDelayed = async (statusBody: object) => {
    let statusSettled = false;
    let releaseStatus!: () => void;
    const late: PollResult<ContractBodies>[] = [];
    const delayedFetch: Fetch = (url, init) => {
      if (url === `${PEER}/attention`) return Promise.resolve(new Response("unavailable", { status: 503 }));
      if (url === `${PEER}/status`) {
        return new Promise<Response>((resolve) => {
          releaseStatus = () => {
            statusSettled = true;
            resolve(Response.json(statusBody));
          };
        });
      }
      return good(url, init);
    };
    const results = await pollPeers(ORIGIN, [], { fetch: delayedFetch }, 2_000, strictSchemas, (updated) => late.push(updated));
    expect(statusSettled).toBe(false);
    expect(results[1]).toMatchObject({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 503,
      error: `${PEER}/attention answered 503`,
    });
    expect(late).toEqual([]);

    releaseStatus();
    await new Promise((resolve) => setTimeout(resolve, 10));
    return late;
  };

  const validProject = await runDelayed({ ...serveStatus, host: "second", project: "/srv/dev/second" });
  expect(validProject).toEqual([
    expect.objectContaining({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 503,
      error: `${PEER}/attention answered 503`,
      project: "/srv/dev/second",
    }),
  ]);

  const validHost = await runDelayed(serveHost);
  expect(validHost).toEqual([
    expect.objectContaining({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 503,
      error: `${PEER}/attention answered 503`,
      host: serveHost,
    }),
  ]);

  const invalidStatus = await runDelayed({ project: 42 });
  expect(invalidStatus).toEqual([]);
});

test("a /status 503 reports promptly while surfacing validated /attention project identity immediately or via onIdentity, ignoring host attention bodies", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: serveStatus, attention: serveAttention },
    [PEER]: { status: { ...serveStatus, host: "second", project: "/srv/dev/second" }, attention: { ...serveAttention, project: "/srv/dev/croton" } },
  });

  let releaseAttention!: () => void;
  const late: PollResult<ContractBodies>[] = [];
  const delayedAttentionFetch: Fetch = (url, init) => {
    if (url === `${PEER}/status`) return Promise.resolve(new Response("unavailable", { status: 503 }));
    if (url === `${PEER}/attention`) {
      return new Promise<Response>((resolve) => {
        releaseAttention = () => resolve(Response.json({ ...serveAttention, project: "/srv/dev/croton" }));
      });
    }
    return good(url, init);
  };
  const delayedResults = await pollPeers(ORIGIN, [], { fetch: delayedAttentionFetch }, 2_000, strictSchemas, (updated) => late.push(updated));
  expect(delayedResults[1]).toMatchObject({
    address: "second:7710",
    base: PEER,
    ok: false,
    status: 503,
    error: `${PEER}/status answered 503`,
  });
  expect(late).toEqual([]);

  releaseAttention();
  await new Promise((resolve) => setTimeout(resolve, 10));
  expect(late).toEqual([
    expect.objectContaining({
      address: "second:7710",
      base: PEER,
      ok: false,
      status: 503,
      error: `${PEER}/status answered 503`,
      attention_project: "/srv/dev/croton",
    }),
  ]);

  const immediateAttentionFetch: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) return Promise.resolve(Response.json({ ...serveAttention, project: "/srv/dev/croton" }));
    if (url === `${PEER}/status`) return Promise.resolve().then(() => new Response("unavailable", { status: 503 }));
    return good(url, init);
  };
  const immediateResults = await pollPeers(ORIGIN, [], { fetch: immediateAttentionFetch }, 2_000, strictSchemas);
  expect(immediateResults[1]).toMatchObject({
    address: "second:7710",
    base: PEER,
    ok: false,
    status: 503,
    attention_project: "/srv/dev/croton",
  });

  const hostAttentionLate: PollResult<ContractBodies>[] = [];
  const hostAttentionFetch: Fetch = (url, init) => {
    if (url === `${PEER}/status`) return Promise.resolve(new Response("unavailable", { status: 503 }));
    if (url === `${PEER}/attention`) return Promise.resolve(Response.json({ level: "none", now: 1000, items: [] }));
    return good(url, init);
  };
  const hostResults = await pollPeers(ORIGIN, [], { fetch: hostAttentionFetch }, 2_000, strictSchemas, (updated) => hostAttentionLate.push(updated));
  await new Promise((resolve) => setTimeout(resolve, 10));
  expect((hostResults[1] as { attention_project?: string }).attention_project).toBeUndefined();
  expect(hostAttentionLate).toEqual([]);
});
