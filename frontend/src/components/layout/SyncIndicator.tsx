import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { syncStatusKey } from "../../hooks/useSyncStatus";
import { resumeSync, runSync } from "../../services/sync";
import type { SyncStatus } from "../../types/sync";
import {
  failureCode,
  syncControls,
  syncErrorKey,
  syncIndicator,
  type SyncIndicatorState,
} from "../syncPresentation";

// The dot only repeats the text's meaning.
const tones: Record<SyncIndicatorState, string> = {
  synchronized: "bg-success",
  syncing: "bg-accent animate-pulse motion-reduce:animate-none",
  offline: "bg-muted",
  paused: "bg-muted",
  compare: "bg-danger",
  update: "bg-danger",
  error: "bg-danger",
  notConnected: "bg-muted",
};
// Most runs end between two polls: show each one long enough to be noticed.
const shownFor = 1500;

/**
 * Show the sync state and the open conflicts in the navigation as one button that synchronizes
 * now or retries after a stop. Every run is shown, also those in the background. When no
 * run is possible (a pause by the user, a needed comparison), it is plain text.
 * @param status The polled sync status.
 * @returns The indicator, or nothing when this device is neither paired nor connected.
 */
export function SyncIndicator({ status }: { status: SyncStatus }) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const lastEnd = status.automatic?.last_run?.finished_at ?? null;
  const [sending, setSending] = useState(false);
  // The end of the last run when a run was requested; a later end means the request is done.
  const [requestedAfter, setRequestedAfter] = useState<string | null>();
  // The end of the last run already shown; a later end was a run to show now.
  const [shownEnd, setShownEnd] = useState(lastEnd);
  const [error, setError] = useState("");

  useEffect(() => {
    if (shownEnd === lastEnd) return;
    const timer = window.setTimeout(() => setShownEnd(lastEnd), shownFor);
    return () => window.clearTimeout(timer);
  }, [lastEnd, shownEnd]);

  const state = syncIndicator(status);
  if (!state) return null;

  const waiting =
    requestedAfter === lastEnd && status.automatic?.enabled === true;
  const ended = lastEnd !== null && lastEnd !== shownEnd;
  const syncing = state === "syncing" || sending || waiting || ended;
  const shown = syncing ? "syncing" : state;
  const controls = syncControls(status);
  const retry = controls.resume === "retry";
  const action = t(retry ? "sync.retry" : "sync.runNow");

  /**
   * Request a run at once and show the answered status.
   * @returns Completion once requested or the refusal is shown.
   */
  async function synchronize() {
    setSending(true);
    setError("");
    try {
      const next = await (retry ? resumeSync() : runSync());
      client.setQueryData(syncStatusKey, next);
      setRequestedAfter(lastEnd);
    } catch (failure) {
      setError(syncErrorKey(failureCode(failure)));
    } finally {
      setSending(false);
    }
  }

  const actionable = controls.run || retry;
  const layout =
    "flex w-full items-center gap-3 rounded-md px-3 py-2 text-left text-sm font-medium text-muted";
  const content = (
    <>
      {/* As wide as the icon of the settings link below, so both texts align. */}
      <span
        aria-hidden="true"
        className="flex size-4 shrink-0 items-center justify-center"
      >
        <span className={`size-2.5 rounded-full ${tones[shown]}`} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="block whitespace-nowrap">
          {t(`sync.indicator.${shown}`)}
        </span>
        {status.open_cases > 0 && (
          <span className="block text-xs font-normal text-danger">
            {t("sync.indicator.conflicts", { count: status.open_cases })}
          </span>
        )}
      </span>
    </>
  );

  if (!actionable) return <div className={layout}>{content}</div>;
  return (
    <div>
      <button
        type="button"
        title={action}
        disabled={syncing}
        onClick={() => void synchronize()}
        className={`${layout} transition enabled:hover:bg-control-hover enabled:hover:text-foreground focus-visible:outline-2 focus-visible:outline-accent`}
      >
        {content} <span className="sr-only">{action}</span>
        <svg
          aria-hidden="true"
          className={`size-4 shrink-0 ${syncing ? "animate-spin motion-reduce:animate-none" : ""}`}
          fill="none"
          stroke="currentColor"
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth="1.7"
          viewBox="0 0 24 24"
        >
          <path d="M20 12a8 8 0 1 1-2.34-5.66L20 8.7M20 4v4.7h-4.7" />
        </svg>
      </button>
      {error && (
        <p role="alert" className="px-3 pb-1 text-xs text-danger">
          {t(error)}
        </p>
      )}
    </div>
  );
}
