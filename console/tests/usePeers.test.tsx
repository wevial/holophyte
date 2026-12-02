import { expect, test } from "bun:test";
import { z } from "zod";
import { pollPeers } from "../src/hooks/usePeers";
import { mergeHosts } from "../src/lib/hosts";
import { tokenedFetch, type Fetch, type PollSchemas } from "../src/lib/poll";
import { forgetToken, storeToken } from "../src/lib/token";
import type { Attention, HostStatus, Status } from "../src/lib/types";
import { NO_ATTENTION, fixture, peersFetch } from "./harness";

const ORIGIN = "http://writer:7710";
const working = await fixture<Status>("working.json");

const unchecked: PollSchemas<{ status: Status; attention: Attention; host: HostStatus; hostAttention: Attention }> = {
  status: z.custom<Status>(),
  attention: z.custom<Attention>(),
  host: z.custom<HostStatus>(),
  hostAttention: z.custom<Attention>(),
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

test("an immediate /attention 401 is preserved when /status stalls to the deadline, driving needs_token and token_rejected", async () => {
  const PEER = "http://second:7710";
  const good = peersFetch(ORIGIN, {
    [ORIGIN]: { status: working, attention: NO_ATTENTION },
    [PEER]: { status: { ...working, host: "second", project: "/srv/dev/second" }, attention: NO_ATTENTION },
  });
  const stallingStatus: Fetch = (url, init) => {
    if (url === `${PEER}/attention`) return Promise.resolve(new Response("Unauthorized", { status: 401 }));
    if (url === `${PEER}/status`) {
      return new Promise<Response>((_, reject) => {
        const signal = init?.signal;
        const fail = () => reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        if (signal?.aborted) return fail();
        signal?.addEventListener("abort", fail, { once: true });
      });
    }
    return good(url, init);
  };

  localStorage.clear();
  try {
    const bare = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(stallingStatus) }, 50, unchecked);
    expect(bare[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: false });
    const bareHosts = mergeHosts([], bare, 1000);
    expect(bareHosts[1]).toMatchObject({ error: null, needs_token: true, token_rejected: false });

    storeToken("second:7710", "stale-secret");
    const carried = await pollPeers(ORIGIN, [], { fetch: tokenedFetch(stallingStatus) }, 50, unchecked);
    expect(carried[1]).toMatchObject({ address: "second:7710", base: PEER, ok: false, status: 401, token_sent: true });
    const carriedHosts = mergeHosts([], carried, 2000);
    expect(carriedHosts[1]).toMatchObject({ error: null, needs_token: true, token_rejected: true });
  } finally {
    forgetToken("second:7710");
    localStorage.clear();
  }
});
