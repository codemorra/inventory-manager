import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import {
  readSyncCases,
  readSyncIntegrityReports,
  readSyncStatus,
} from "../services/sync";
import type { SyncStatus } from "../types/sync";

export const syncStatusKey = ["sync-status"] as const;
export const syncCasesKey = ["sync-cases"] as const;
export const syncIntegrityReportsKey = ["sync-integrity-reports"] as const;

// While automatic sync is on, its runs, also short ones in the background, show up at once.
const activeInterval = 2000;
const idleInterval = 10000;

/**
 * Whether sync runs on its own or a confirmed comparison is carried out.
 * @param status The sync status.
 * @returns True while the status can change without a user action.
 */
function active(status: SyncStatus | undefined): boolean {
  return (
    !!status &&
    (status.automatic?.enabled === true ||
      status.job?.state === "running" ||
      status.replacement !== null)
  );
}

/**
 * Poll the sync status, shared by the navigation indicator and the sync settings.
 * The poll never raises the global reload prompt: a confirmed comparison that replaced the
 * data handles that itself, and the next data request raises it otherwise.
 * @returns The status query.
 */
export function useSyncStatus() {
  return useQuery({
    queryKey: syncStatusKey,
    queryFn: ({ signal }) => readSyncStatus(signal, true),
    refetchInterval: (query) =>
      active(query.state.data) ? activeInterval : idleInterval,
  });
}

/**
 * Refresh every displayed query when sync wrote local data or conflicts.
 * Drafts keep their own copy, so a later save meets the existing revision conflict instead.
 * @param status The polled status.
 */
export function useSyncDataRefresh(status: SyncStatus | undefined) {
  const client = useQueryClient();
  const seen = useRef<number | null>(null);
  const version = status?.data_version;
  useEffect(() => {
    if (version === undefined) return;
    if (seen.current !== null && seen.current !== version)
      void client.invalidateQueries({
        predicate: (query) => query.queryKey[0] !== syncStatusKey[0],
      });
    seen.current = version;
  }, [client, version]);
}

/**
 * Read a query again when the status shows that what it lists changed without new data,
 * for example a stored answer to a decision or a new integrity report. It is also read once
 * more when nothing is left to list, so that the query does not keep what is gone.
 * @param refetch The query's refetch.
 * @param enabled Whether the query is enabled.
 * @param marker Status members whose change means the list may have changed.
 */
function useRefetchOn(
  refetch: () => unknown,
  enabled: boolean,
  marker: string,
) {
  const seen = useRef({ enabled, marker });
  useEffect(() => {
    const before = seen.current;
    if (before.marker === marker) return;
    seen.current = { enabled, marker };
    if (enabled || before.enabled) void refetch();
  }, [enabled, marker, refetch]);
}

/**
 * Load the stored conflicts while the sync settings show them.
 * @param status The polled status.
 * @returns The conflicts query.
 */
export function useSyncCases(status: SyncStatus) {
  const enabled = status.open_cases + status.earlier_conflicts > 0;
  const query = useQuery({
    queryKey: syncCasesKey,
    queryFn: ({ signal }) => readSyncCases(signal),
    enabled,
  });
  useRefetchOn(
    query.refetch,
    enabled,
    [
      status.open_cases,
      status.earlier_conflicts,
      status.pending_operations,
      status.automatic?.last_run?.finished_at,
    ].join("/"),
  );
  return query;
}

/**
 * Load the local objects that cannot be sent while the sync settings show them.
 * @param status The polled status.
 * @returns The integrity reports query.
 */
export function useSyncIntegrityReports(status: SyncStatus) {
  const enabled = status.integrity_reports > 0;
  const query = useQuery({
    queryKey: syncIntegrityReportsKey,
    queryFn: ({ signal }) => readSyncIntegrityReports(signal),
    enabled,
  });
  useRefetchOn(
    query.refetch,
    enabled,
    [status.integrity_reports, status.automatic?.last_run?.finished_at].join(
      "/",
    ),
  );
  return query;
}
