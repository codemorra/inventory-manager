import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { queryClient } from "../queryClient";
import {
  compareSyncData,
  confirmSyncComparison,
  readSyncStatus,
} from "../services/sync";
import type { SyncChoice, SyncJob, SyncPreview } from "../types/sync";
import { archiveSize } from "./archiveMessages";
import { Modal } from "./Modal";
import {
  choiceImpact,
  failureCode,
  replaces,
  syncCategories,
  syncErrorKey,
  syncKinds,
} from "./syncPresentation";

/**
 * Compare the local data with the server's, let the user choose and carry the choice out.
 * @param onClose Dismiss the dialog; the settings reload their status.
 * @param pollInterval Milliseconds between status reads while the choice is carried out.
 * @returns The comparison, the choices with their impact, progress and result.
 */
export function SyncComparisonDialog({
  onClose,
  pollInterval = 1000,
}: {
  onClose: () => void;
  pollInterval?: number;
}) {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage ?? "en";
  const [preview, setPreview] = useState<SyncPreview | null>(null);
  const [comparing, setComparing] = useState(true);
  const [choice, setChoice] = useState<SyncChoice | null>(null);
  const [understood, setUnderstood] = useState(false);
  const [job, setJob] = useState<SyncJob | null>(null);
  const [reload, setReload] = useState(false);
  const [error, setError] = useState<{ key: string; reason?: string } | null>(
    null,
  );
  const [trigger] = useState(() => document.activeElement);
  const mounted = useRef(true);

  /**
   * Read a fresh comparison, replacing an earlier one.
   * @returns Completion once the preview or its error is shown.
   */
  async function compare() {
    setComparing(true);
    setPreview(null);
    setChoice(null);
    setUnderstood(false);
    setJob(null);
    setError(null);
    try {
      const result = await compareSyncData();
      if (!mounted.current) return;
      setPreview(result);
      setChoice(result.mode === "connect" ? "connect" : null);
    } catch (failure) {
      if (mounted.current)
        setError({ key: syncErrorKey(failureCode(failure)) });
    } finally {
      if (mounted.current) setComparing(false);
    }
  }

  useEffect(() => {
    mounted.current = true;
    void Promise.resolve().then(() => {
      if (mounted.current) return compare();
    });
    return () => {
      mounted.current = false;
      if (trigger instanceof HTMLElement && trigger.isConnected)
        trigger.focus();
    };
    // The dialog compares once when it opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * Show a job state and act on its outcome.
   * @param next The job as last read.
   * @param replaced Whether the data generation of this installation changed meanwhile.
   */
  function follow(next: SyncJob, replaced = false) {
    setJob(next);
    if (next.state === "succeeded") {
      // Taking the server's data changes the data generation: the open pages must reload.
      if (next.choice === "take-server" || replaced) setReload(true);
      else void queryClient.invalidateQueries();
    } else if (next.state === "failed" && next.error) {
      setError({
        key: syncErrorKey(next.error.code),
        ...(next.error.reason ? { reason: next.error.reason } : {}),
      });
    }
  }

  useEffect(() => {
    if (job?.state !== "running") return;
    const timer = window.setTimeout(() => {
      readSyncStatus(undefined, true)
        .then((status) => {
          if (mounted.current && status.job?.id === job.id) follow(status.job);
        })
        .catch((failure: unknown) => {
          if (!mounted.current) return;
          if (failureCode(failure) === "application_data_changed")
            follow({ ...job, state: "succeeded" }, true);
          else setJob({ ...job });
        });
    }, pollInterval);
    return () => window.clearTimeout(timer);
  }, [job, pollInterval]);

  /**
   * Start the chosen action for the displayed comparison.
   * @returns Completion once the job runs or its refusal is shown.
   */
  async function confirm() {
    if (!preview || !choice) return;
    setError(null);
    try {
      follow(await confirmSyncComparison(preview.id, choice));
    } catch (failure) {
      setError({ key: syncErrorKey(failureCode(failure)) });
    }
  }

  const running = job?.state === "running";
  const finished = job?.state === "succeeded";
  // A confirmed preview is used up: after a failure only a new comparison helps.
  const used =
    job?.state === "failed" ||
    error?.key === "sync.errors.sync_preview_outdated" ||
    error?.key === "sync.errors.sync_preview_not_found";

  /**
   * Format a transfer for a description.
   * @param transfer Files and bytes.
   * @returns The interpolation values.
   */
  function sized(transfer: { files: number; bytes: number }) {
    return { files: transfer.files, size: archiveSize(transfer.bytes, locale) };
  }

  return (
    <Modal
      title={t("sync.comparison.title")}
      closeDisabled={running}
      onClose={onClose}
    >
      <div className="space-y-4">
        {comparing && (
          <p role="status" className="text-sm text-muted">
            {t("sync.comparison.comparing")}
          </p>
        )}
        {preview && !finished && (
          <>
            <p className="text-xs text-muted">
              {t("sync.comparison.expires", {
                time: new Intl.DateTimeFormat(locale, {
                  timeStyle: "short",
                }).format(new Date(preview.expires_at)),
              })}
            </p>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <caption className="sr-only">
                  {t("sync.comparison.tableCaption")}
                </caption>
                <thead>
                  <tr className="text-left text-xs text-muted">
                    <th scope="col" className="py-1 pr-3 font-medium">
                      {t("sync.comparison.kind")}
                    </th>
                    {syncCategories.map((category) => (
                      <th
                        key={category}
                        scope="col"
                        className="px-2 py-1 text-right font-medium"
                      >
                        {t(`sync.comparison.categories.${category}`)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {syncKinds.map((kind) => (
                    <tr key={kind} className="border-t border-shell">
                      <th
                        scope="row"
                        className="py-1 pr-3 text-left font-normal"
                      >
                        {t(`sync.comparison.kinds.${kind}`)}
                      </th>
                      {syncCategories.map((category) => (
                        <td key={category} className="px-2 py-1 text-right">
                          {preview.counts[kind][category]}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <ul className="space-y-1 text-sm text-muted">
              {preview.local.pending_changes > 0 && (
                <li>
                  {t("sync.comparison.pendingChanges", {
                    count: preview.local.pending_changes,
                  })}
                </li>
              )}
              {preview.server.open_cases > 0 && (
                <li>
                  {t("sync.comparison.serverCases", {
                    count: preview.server.open_cases,
                  })}
                </li>
              )}
              {preview.local.earlier_conflicts > 0 && (
                <li>
                  {t("sync.comparison.earlierConflicts", {
                    count: preview.local.earlier_conflicts,
                  })}
                </li>
              )}
              {preview.local.unpublishable.length > 0 && (
                <li>
                  {t("sync.comparison.unpublishable", {
                    count: preview.local.unpublishable.length,
                  })}
                </li>
              )}
            </ul>
            {preview.server.requires.length > 0 && (
              <p
                role="alert"
                className="rounded-md bg-danger-soft p-3 text-sm text-danger"
              >
                {t("sync.comparison.requires")}
              </p>
            )}
            {preview.mode === "connect" ? (
              <p className="text-sm">
                {preview.server.empty && preview.local.empty
                  ? t("sync.comparison.connectBothEmpty")
                  : preview.server.empty
                    ? t(
                        "sync.comparison.connectServerEmpty",
                        sized(preview.transfers.upload),
                      )
                    : t(
                        "sync.comparison.connectLocalEmpty",
                        sized(preview.transfers.download),
                      )}
              </p>
            ) : (
              <fieldset className="space-y-2" disabled={running}>
                <legend className="mb-1 text-sm font-medium">
                  {t("sync.comparison.chooseLabel")}
                </legend>
                {preview.choices.map((option) => {
                  const impact = choiceImpact(preview, option);
                  return (
                    <label
                      key={option}
                      className={`flex gap-3 rounded-md border p-3 text-sm ${choice === option ? "border-accent" : "border-shell"}`}
                    >
                      <input
                        type="radio"
                        name="sync-choice"
                        value={option}
                        checked={choice === option}
                        onChange={() => {
                          setChoice(option);
                          setUnderstood(false);
                        }}
                        className="mt-1 size-4 shrink-0 accent-accent"
                      />
                      <span>
                        <span className="block font-medium">
                          {t(`sync.comparison.choices.${option}.title`)}
                        </span>
                        <span className="block text-muted">
                          {t(`sync.comparison.choices.${option}.description`, {
                            ...impact,
                            uploadFiles: impact.upload.files,
                            uploadSize: archiveSize(
                              impact.upload.bytes,
                              locale,
                            ),
                            downloadFiles: impact.download.files,
                            downloadSize: archiveSize(
                              impact.download.bytes,
                              locale,
                            ),
                          })}
                        </span>
                      </span>
                    </label>
                  );
                })}
              </fieldset>
            )}
            {choice && replaces(choice) && !running && (
              <label className="flex gap-3 rounded-md border border-danger bg-danger-soft p-3 text-sm text-danger">
                <input
                  type="checkbox"
                  checked={understood}
                  onChange={(event) => setUnderstood(event.target.checked)}
                  className="mt-1 size-4 shrink-0 accent-accent"
                />
                <span>{t(`sync.comparison.confirmReplace.${choice}`)}</span>
              </label>
            )}
          </>
        )}
        {running && (
          <p role="status" className="text-sm text-muted">
            {t(`sync.comparison.phases.${job.phase}`, {
              defaultValue: t("sync.comparison.running"),
            })}
          </p>
        )}
        {finished && (
          <p role="status" className="text-sm text-success">
            {t(
              reload
                ? "sync.comparison.reloadNeeded"
                : "sync.comparison.succeeded",
            )}
          </p>
        )}
        {error && (
          <p
            role="alert"
            className="rounded-md bg-danger-soft p-3 text-sm text-danger"
          >
            {t(error.key, { reason: error.reason ?? "" })}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-2">
          {!finished && (
            <button
              type="button"
              disabled={running}
              onClick={onClose}
              className="rounded-md border border-shell px-3 py-2 text-sm enabled:hover:bg-control-hover disabled:opacity-50"
            >
              {t("common.actions.cancel")}
            </button>
          )}
          {!comparing && (!preview || used) && !running && (
            <button
              type="button"
              onClick={() => void compare()}
              className="rounded-md border border-shell px-3 py-2 text-sm enabled:hover:bg-control-hover"
            >
              {t(
                preview
                  ? "sync.comparison.compareAgain"
                  : "common.actions.retry",
              )}
            </button>
          )}
          {preview && !finished && !used && (
            <button
              type="button"
              disabled={
                running ||
                !choice ||
                (replaces(choice) && !understood) ||
                preview.server.requires.length > 0
              }
              onClick={() => void confirm()}
              className={`rounded-md px-3 py-2 text-sm font-semibold disabled:opacity-50 ${choice && replaces(choice) ? "bg-danger-soft text-danger enabled:hover:bg-danger/25" : "bg-accent text-surface enabled:hover:bg-accent-hover"}`}
            >
              {t(
                preview.mode === "connect"
                  ? "sync.comparison.connect"
                  : "sync.comparison.confirm",
              )}
            </button>
          )}
          {finished && !reload && (
            <button
              type="button"
              onClick={onClose}
              className="rounded-md bg-accent px-3 py-2 text-sm font-semibold text-surface enabled:hover:bg-accent-hover"
            >
              {t("sync.comparison.done")}
            </button>
          )}
          {reload && (
            <button
              type="button"
              onClick={() => window.location.assign("/")}
              className="rounded-md bg-accent px-3 py-2 text-sm font-semibold text-surface enabled:hover:bg-accent-hover"
            >
              {t("sync.comparison.reload")}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
}
