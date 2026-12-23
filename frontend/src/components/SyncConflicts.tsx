import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useCaseContext } from "../hooks/useCaseContext";
import {
  syncCasesKey,
  syncStatusKey,
  useSyncCases,
  useSyncIntegrityReports,
} from "../hooks/useSyncStatus";
import type { SyncCase, SyncStatus } from "../types/sync";
import { SyncCaseDialog } from "./SyncCaseDialog";
import { caseTitle, choiceName, resolutionState } from "./syncCases";

const secondaryButton =
  "rounded-md border border-shell px-3 py-2 text-sm enabled:hover:bg-control-hover enabled:hover:border-accent/50 focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-50";
const knownProblems = new Set([
  "missing-hash",
  "duplicate-cell",
  "unsupported-requires",
  "original-missing",
  "batch-limit",
]);

/**
 * One conflict in a list, with the state of its latest decision.
 * @param entry The stored conflict.
 * @param onOpen Show the conflict.
 * @returns The list item.
 */
function CaseItem({ entry, onOpen }: { entry: SyncCase; onOpen: () => void }) {
  const { t } = useTranslation();
  const context = useCaseContext(entry);
  const decision = resolutionState(entry.resolution);
  const decidable = !entry.earlier && decision.decidable;
  return (
    <li className="flex flex-wrap items-start justify-between gap-3 rounded-md border border-shell p-3 text-sm">
      <span className="min-w-0">
        <span className="block font-medium">{caseTitle(entry, context)}</span>
        {decision.notice && entry.resolution && !entry.earlier && (
          <span className="block text-muted">
            {t(decision.notice, {
              choice: t(choiceName(entry.resolution.choice)),
            })}
          </span>
        )}
      </span>
      <button type="button" onClick={onOpen} className={secondaryButton}>
        {t(decidable ? "sync.cases.open" : "sync.cases.show")}
      </button>
    </li>
  );
}

/**
 * List the open conflicts of the connection and the earlier conflicts, and open their dialog.
 * @param status The polled sync status.
 * @returns The conflict lists, or nothing without conflicts.
 */
export function SyncConflicts({ status }: { status: SyncStatus }) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const cases = useSyncCases(status);
  const [shownId, setShownId] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const all = cases.data ?? [];
  const open = all.filter((entry) => !entry.earlier && entry.status === "open");
  const earlier = all.filter((entry) => entry.earlier);
  const shown = all.find((entry) => entry.id === shownId);

  /**
   * Show a changed or removed conflict at once and the counts with the next status.
   * @param change The new list.
   */
  function update(change: (list: SyncCase[]) => SyncCase[]) {
    client.setQueryData<SyncCase[]>(syncCasesKey, (list) => change(list ?? []));
    void client.invalidateQueries({ queryKey: syncStatusKey });
  }

  if (status.open_cases + status.earlier_conflicts === 0 && !notice)
    return null;
  return (
    <div className="space-y-5">
      {notice && (
        <p role="status" className="text-sm text-success">
          {t(notice)}
        </p>
      )}
      {cases.isError && (
        <p
          role="alert"
          className="rounded-md bg-danger-soft p-3 text-sm text-danger"
        >
          {t("sync.cases.loadFailed")}
        </p>
      )}
      {open.length > 0 && (
        <section aria-label={t("sync.cases.openTitle")} className="space-y-2">
          <h3 className="text-base font-semibold text-heading">
            {t("sync.cases.openTitle")}
          </h3>
          <p className="text-sm text-muted">{t("sync.cases.openHelp")}</p>
          <ul className="space-y-2">
            {open.map((entry) => (
              <CaseItem
                key={entry.id}
                entry={entry}
                onOpen={() => {
                  setNotice("");
                  setShownId(entry.id);
                }}
              />
            ))}
          </ul>
        </section>
      )}
      {earlier.length > 0 && (
        <section
          aria-label={t("sync.cases.earlierTitle")}
          className="space-y-2"
        >
          <h3 className="text-base font-semibold text-heading">
            {t("sync.cases.earlierTitle")}
          </h3>
          <p className="text-sm text-muted">{t("sync.cases.earlierHelp")}</p>
          <ul className="space-y-2">
            {earlier.map((entry) => (
              <CaseItem
                key={entry.id}
                entry={entry}
                onOpen={() => {
                  setNotice("");
                  setShownId(entry.id);
                }}
              />
            ))}
          </ul>
        </section>
      )}
      {shown && (
        <SyncCaseDialog
          entry={shown}
          onClose={() => setShownId(null)}
          onDecided={(next) => {
            setShownId(null);
            setNotice("sync.cases.decided");
            update((list) =>
              list.map((entry) => (entry.id === next.id ? next : entry)),
            );
          }}
          onDismissed={() => {
            setShownId(null);
            setNotice("sync.cases.dismissed");
            update((list) => list.filter((entry) => entry.id !== shown.id));
          }}
        />
      )}
    </div>
  );
}

/**
 * List the local objects that cannot be sent, with what is wrong and what to do.
 * @param status The polled sync status.
 * @returns The reports, or nothing without reports.
 */
export function SyncIntegrityReports({ status }: { status: SyncStatus }) {
  const { t } = useTranslation();
  const reports = useSyncIntegrityReports(status);
  if (status.integrity_reports === 0) return null;
  return (
    <section
      aria-label={t("sync.integrity.title")}
      className="space-y-2 text-sm"
    >
      <h3 className="text-base font-semibold text-heading">
        {t("sync.integrity.title")}
      </h3>
      <p className="text-muted">{t("sync.integrity.help")}</p>
      {reports.isError && (
        <p role="alert" className="rounded-md bg-danger-soft p-3 text-danger">
          {t("sync.integrity.loadFailed")}
        </p>
      )}
      <ul className="space-y-2">
        {(reports.data ?? []).map((report) => {
          const kind = t(`sync.cases.kinds.${report.kind}`);
          const object = report.name
            ? t("sync.integrity.named", { kind, name: report.name })
            : kind;
          return (
            <li
              key={`${report.kind}/${report.id}/${report.problem}`}
              className="rounded-md border border-shell p-3"
            >
              <span className="block font-medium">
                {report.inventory
                  ? t("sync.integrity.inInventory", {
                      object,
                      inventory: report.inventory,
                    })
                  : object}
              </span>
              <span className="block text-muted">
                {t(
                  `sync.integrity.problems.${knownProblems.has(report.problem) ? report.problem : "other"}`,
                  { detail: report.detail ?? report.problem },
                )}
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
