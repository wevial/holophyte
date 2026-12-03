import { QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import { pollPeers, type PeersState } from "../hooks/usePeers";
import { useTick } from "../hooks/useTick";
import {
  attentionSchema,
  hostAttentionSchema,
  hostStatusSchema,
  statusSchema,
  type Attention,
  type HostAttention,
  type HostStatus,
  type PrOpenItem,
  type Status,
} from "../lib/contract.gen";
import { addressOf, mergeHosts, oldestPoll, type HostRecord, type PollResult } from "../lib/hosts";
import {
  carriedToken,
  POLL_INTERVAL_MS,
  REQUEST_TIMEOUT_MS,
  TICK_MS,
  type PollBodies,
  type PollDeps,
  type PollSchemas,
} from "../lib/poll";
import { forgetToken, tokenFor } from "../lib/token";

/** The daemon's bodies as the generated contract types them. */
export interface ContractBodies {
  status: Status;
  attention: Attention;
  host: HostStatus;
  hostAttention: HostAttention;
}

const contractSchemas: PollSchemas<ContractBodies> = {
  status: statusSchema,
  attention: attentionSchema,
  host: hostStatusSchema,
  hostAttention: hostAttentionSchema,
};

interface Fleet {
  hosts: HostRecord<ContractBodies>[];
  polls: number;
}

/** Changes the cached `pr_open` item of `run` on the record at `base`, ahead
 *  of the read that confirms it. */
export function patchFleetItem(client: QueryClient, base: string, run: number, change: (item: PrOpenItem) => PrOpenItem) {
  client.setQueriesData<Fleet>({ queryKey: ["fleet"] }, (fleet) =>
    fleet && {
      ...fleet,
      hosts: fleet.hosts.map((host) =>
        host.base !== base || host.attention == null
          ? host
          : { ...host, attention: { ...host.attention, items: host.attention.items.map((item) => (item.kind === "pr_open" && item.run === run ? change(item) : item)) } },
      ),
    },
  );
}

/** The new console's one cache. A failed read is not retried: the next
 *  poll is the retry, and the failure shows at once. */
export function consoleQueryClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

const pollGenerations = new WeakMap<QueryClient, Map<string, number>>();

function nextPollToken(client: QueryClient, origin: string): number {
  let byOrigin = pollGenerations.get(client);
  if (!byOrigin) {
    byOrigin = new Map();
    pollGenerations.set(client, byOrigin);
  }
  const next = (byOrigin.get(origin) ?? 0) + 1;
  byOrigin.set(origin, next);
  return next;
}

function isLatestPoll(client: QueryClient, origin: string, token: number): boolean {
  return pollGenerations.get(client)?.get(origin) === token;
}

function replaceAddressHosts<B extends PollBodies>(
  currentHosts: HostRecord<B>[],
  known: HostRecord<B>[],
  updated: PollResult<B>,
  now: number,
): HostRecord<B>[] {
  const firstIndex = currentHosts.findIndex((host) => host.address === updated.address);
  if (firstIndex === -1) return currentHosts;
  const knownForAddress = known.filter((host) => host.address === updated.address);
  const replacement = mergeHosts(knownForAddress, [updated], now);
  const before = currentHosts.slice(0, firstIndex);
  const after = currentHosts.slice(firstIndex).filter((host) => host.address !== updated.address);
  return [...before, ...replacement, ...after];
}

function clearSwitchedRoutes(
  client: QueryClient,
  previous: HostRecord<ContractBodies>[],
  next: HostRecord<ContractBodies>[],
) {
  const nextByBase = new Map(next.map((host) => [host.base, host.project]));
  for (const prev of previous) {
    if (prev.project == null) continue;
    const current = nextByBase.get(prev.base);
    if (current == null) {
      client.removeQueries({ queryKey: ["route", prev.base] });
    } else if (current !== prev.project) {
      void client.resetQueries({ queryKey: ["route", prev.base] });
    }
  }
}

/** Every daemon `/peers` names, as `pollPeers()` polls it, but as one query
 *  per origin: every view that reads it shares one poll every
 *  `POLL_INTERVAL_MS`, and each body is parsed with the generated contract. */
export function useFleet(origin: string, deps: PollDeps): PeersState<ContractBodies> {
  const client = useQueryClient();
  const depsRef = useRef(deps);
  depsRef.current = deps;
  const queryKey = ["fleet", origin];
  const { data } = useQuery({
    queryKey,
    queryFn: async (): Promise<Fleet> => {
      const token = nextPollToken(client, origin);
      const previous = client.getQueryData<Fleet>(queryKey);
      const known = previous?.hosts ?? [];
      const pollNumber = (previous?.polls ?? 0) + 1;
      const rejected = new Map<string, string | null>();
      const fetch: PollDeps["fetch"] = async (url, init) => {
        const address = addressOf(url);
        const savedToken = tokenFor(address);
        const response = await depsRef.current.fetch(url, init);
        if (response.status === 401 && carriedToken(response)) rejected.set(address, savedToken);
        return response;
      };
      let committed = false;
      let pollNow = 0;
      const pendingLate = new Map<string, PollResult<ContractBodies>>();
      const applyLate = (updated: PollResult<ContractBodies>) => {
        if (!isLatestPoll(client, origin, token)) return;
        if (!committed) {
          pendingLate.set(updated.address, updated);
          return;
        }
        const apply = () => {
          if (!isLatestPoll(client, origin, token)) return;
          const current = client.getQueryData<Fleet>(queryKey);
          if (current == null || current.polls < pollNumber) {
            if (client.getQueryState(queryKey)?.fetchStatus === "fetching") queueMicrotask(apply);
            return;
          }
          if (current.polls !== pollNumber) return;
          let switchedFrom: HostRecord<ContractBodies>[] | undefined;
          let nextHosts: HostRecord<ContractBodies>[] | undefined;
          client.setQueryData<Fleet>(queryKey, (latest) => {
            if (latest == null || latest.polls !== pollNumber) return latest;
            const hosts = replaceAddressHosts(latest.hosts, known, updated, pollNow);
            if (hosts === latest.hosts) return latest;
            switchedFrom = latest.hosts;
            nextHosts = hosts;
            return { ...latest, hosts };
          });
          if (switchedFrom && nextHosts) clearSwitchedRoutes(client, switchedFrom, nextHosts);
        };
        apply();
      };
      const results = await pollPeers(origin, known, { fetch }, REQUEST_TIMEOUT_MS, contractSchemas, applyLate);
      for (const result of results) {
        const address = addressOf(result.base);
        if (!result.ok && result.status === 401 && result.token_sent && tokenFor(address) === rejected.get(address)) forgetToken(address);
      }
      pollNow = depsRef.current.now();
      const mergedResults = results.map((result) => pendingLate.get(result.address) ?? result);
      pendingLate.clear();
      committed = true;
      const hosts = mergeHosts(known, mergedResults, pollNow);
      if (isLatestPoll(client, origin, token)) clearSwitchedRoutes(client, known, hosts);
      return { hosts, polls: pollNumber };
    },
    refetchInterval: POLL_INTERVAL_MS,
    staleTime: POLL_INTERVAL_MS,
  });
  useTick(TICK_MS);
  const now = deps.now();
  const hosts = data?.hosts ?? [];
  const oldest = oldestPoll(hosts);
  return {
    hosts,
    polls: data?.polls ?? 0,
    now,
    polledAgo: oldest == null ? null : Math.max(0, now - oldest),
  };
}
