import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useCaseContext } from "../hooks/useCaseContext";
import { syncCasesKey } from "../hooks/useSyncStatus";
import {
  dismissSyncCase,
  readSyncCaseChoices,
  resolveSyncCase,
} from "../services/sync";
import type { SyncCase, SyncCaseChoice } from "../types/sync";
import { Modal } from "./Modal";
import {
  caseKindKey,
  caseRows,
  caseTitle,
  choiceName,
  integrityReasonKey,
  numberLines,
  resolutionState,
} from "./syncCases";
import { failureCode, syncErrorKey } from "./syncPresentation";

const secondaryButton =
  "rounded-md border border-shell px-3 py-2 text-sm enabled:hover:bg-control-hover enabled:hover:border-accent/50 focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-50";
const primaryButton =
  "rounded-md bg-accent px-3 py-2 text-sm font-semibold text-surface enabled:hover:bg-accent-hover focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-50";

// Refusals after which the choices are loaded again.
const outdated = new Set(["sync_case_changed", "sync_choices_outdated"]);

/**
 * Show both sides of a conflict and let the user decide it, or dismiss an earlier one.
 * @param entry The conflict as the list shows it.
 * @param onClose Dismiss the dialog.
 * @param onDecided Called with the conflict and its pending decision.
 * @param onDismissed Called once an earlier conflict is deleted.
 * @returns The conflict dialog.
 */
export function SyncCaseDialog({
  entry,
  onClose,
  onDecided,
  onDismissed,
}: {
  entry: SyncCase;
  onClose: () => void;
  onDecided: (entry: SyncCase) => void;
  onDismissed: () => void;
}) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const context = useCaseContext(entry);
  const [choice, setChoice] = useState<SyncCaseChoice | null>(null);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const decision = resolutionState(entry.resolution);
  const decidable =
    !entry.earlier && entry.status === "open" && decision.decidable;
  const choices = useQuery({
    queryKey: ["sync-case-choices", entry.id],
    queryFn: () => readSyncCaseChoices(entry.id),
    enabled: decidable,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  const offered = choices.data?.choices ?? [];
  const selected = offered.find((option) => option.choice === choice);

  // Choices of a newer version than the list knows: show that version's values.
  const version = choices.data?.case_version;
  useEffect(() => {
    if (version !== undefined && version !== entry.version)
      void client.invalidateQueries({ queryKey: syncCasesKey });
  }, [client, entry.version, version]);

  const kind = caseKindKey(entry.document);
  const reason = integrityReasonKey(entry.document);
  const rows = caseRows(entry, context);

  /**
   * Queue the selected decision with the numbers and copy IDs it showed.
   * @returns Completion once queued or the refusal is shown.
   */
  async function decide() {
    if (!selected || selected.error !== undefined || !choices.data) return;
    setWorking(true);
    setError("");
    try {
      onDecided(
        await resolveSyncCase(entry.id, {
          case_version: choices.data.case_version,
          choice: selected.choice,
          numbers: selected.numbers,
          ...(selected.new_ids ? { new_ids: selected.new_ids } : {}),
          ...(selected.order_key ? { order_key: selected.order_key } : {}),
        }),
      );
    } catch (failure) {
      const code = failureCode(failure);
      setError(syncErrorKey(code));
      if (code && outdated.has(code)) {
        setChoice(null);
        void choices.refetch();
        void client.invalidateQueries({ queryKey: syncCasesKey });
      }
      setWorking(false);
    }
  }

  /**
   * Delete the earlier conflict.
   * @returns Completion once deleted or the refusal is shown.
   */
  async function dismiss() {
    setWorking(true);
    setError("");
    try {
      await dismissSyncCase(entry.id);
      onDismissed();
    } catch (failure) {
      setError(syncErrorKey(failureCode(failure)));
      setWorking(false);
    }
  }

  return (
    <Modal
      title={caseTitle(entry, context)}
      closeDisabled={working}
      onClose={onClose}
    >
      <div className="space-y-4 text-sm">
        {entry.earlier && <p>{t("sync.cases.earlierHelp")}</p>}
        {reason && <p>{t(reason)}</p>}
        <p className="text-muted">{t(`sync.cases.explanations.${kind}`)}</p>
        {rows.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <caption className="sr-only">
                {t("sync.cases.tableCaption")}
              </caption>
              <thead>
                <tr className="text-left text-xs text-muted">
                  <th scope="col" className="py-1 pr-3 font-medium">
                    {t("sync.cases.member")}
                  </th>
                  <th scope="col" className="px-2 py-1 font-medium">
                    {t("sync.cases.confirmed")}
                  </th>
                  <th scope="col" className="px-2 py-1 font-medium">
                    {t("sync.cases.proposed")}
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.key} className="border-t border-shell align-top">
                    <th scope="row" className="py-1 pr-3 text-left font-normal">
                      {row.object && (
                        <span className="block text-xs text-muted">
                          {row.object}
                        </span>
                      )}
                      {row.member}
                    </th>
                    <td className="break-words px-2 py-1">{row.confirmed}</td>
                    <td className="break-words px-2 py-1">{row.proposed}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {decision.notice && entry.resolution && !entry.earlier && (
          <p
            role="status"
            className="rounded-md border border-shell bg-surface-muted p-3"
          >
            {t(decision.notice, {
              choice: t(choiceName(entry.resolution.choice)),
            })}
          </p>
        )}
        {decidable && choices.isPending && (
          <p role="status" className="text-muted">
            {t("sync.cases.loadingChoices")}
          </p>
        )}
        {decidable && choices.isError && (
          <p role="alert" className="rounded-md bg-danger-soft p-3 text-danger">
            {t(syncErrorKey(failureCode(choices.error)))}
          </p>
        )}
        {decidable && offered.length > 0 && (
          <fieldset className="space-y-2" disabled={working}>
            <legend className="mb-1 font-medium">
              {t("sync.cases.chooseLabel")}
            </legend>
            {offered.map((option) => {
              const lines =
                option.error === undefined
                  ? numberLines(option.numbers, option.new_ids, context)
                  : [];
              return (
                <label
                  key={option.choice}
                  className={`flex gap-3 rounded-md border p-3 ${choice === option.choice ? "border-accent" : "border-shell"} ${option.error !== undefined ? "opacity-60" : ""}`}
                >
                  <input
                    type="radio"
                    name="sync-case-choice"
                    value={option.choice}
                    checked={choice === option.choice}
                    disabled={option.error !== undefined}
                    onChange={() => setChoice(option.choice)}
                    className="mt-1 size-4 shrink-0 accent-accent"
                  />
                  <span>
                    <span className="block font-medium">
                      {t(choiceName(option.choice))}
                    </span>
                    <span className="block text-muted">
                      {t(`sync.cases.choices.${kind}.${option.choice}`)}
                    </span>
                    {lines.length > 0 && (
                      <span className="mt-1 block">
                        {t("sync.cases.numbers")}
                        <span className="block">
                          {lines.map((line) => (
                            <span key={line} className="block">
                              {line}
                            </span>
                          ))}
                        </span>
                      </span>
                    )}
                    {option.error !== undefined && (
                      <span className="mt-1 block text-danger">
                        {t(
                          `sync.cases.choiceErrors.${option.error === "number-exhausted" ? "number-exhausted" : "other"}`,
                        )}
                      </span>
                    )}
                  </span>
                </label>
              );
            })}
          </fieldset>
        )}
        {error && (
          <p role="alert" className="rounded-md bg-danger-soft p-3 text-danger">
            {t(error)}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-2">
          <button
            type="button"
            disabled={working}
            onClick={onClose}
            className={secondaryButton}
          >
            {t(
              decidable || entry.earlier
                ? "common.actions.cancel"
                : "sync.cases.close",
            )}
          </button>
          {entry.earlier && (
            <button
              type="button"
              disabled={working}
              onClick={() => void dismiss()}
              className="rounded-md bg-danger-soft px-3 py-2 text-sm font-semibold text-danger enabled:hover:bg-danger/25 disabled:opacity-50"
            >
              {working ? t("sync.cases.dismissing") : t("sync.cases.dismiss")}
            </button>
          )}
          {decidable && (
            <button
              type="button"
              disabled={working || !selected || selected.error !== undefined}
              onClick={() => void decide()}
              className={primaryButton}
            >
              {working ? t("sync.cases.deciding") : t("sync.cases.decide")}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
}
