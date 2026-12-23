import { useQueryClient } from "@tanstack/react-query";
import { type SyntheticEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { syncStatusKey, useSyncStatus } from "../hooks/useSyncStatus";
import {
  disconnectSync,
  pairDevice,
  pauseSync,
  readSyncStatus,
  resumeSync,
  runSync,
} from "../services/sync";
import type { SyncStatus } from "../types/sync";
import { Modal } from "./Modal";
import { SyncComparisonDialog } from "./SyncComparisonDialog";
import { SyncConflicts, SyncIntegrityReports } from "./SyncConflicts";
import {
  bindingDescription,
  failureCode,
  needsComparison,
  syncControls,
  syncErrorKey,
  syncIndicator,
} from "./syncPresentation";

const inputClass =
  "mt-1.5 w-full rounded-md border border-shell bg-surface px-3 py-2 text-foreground outline-none focus:border-accent focus:ring-2 focus:ring-accent/20";
const secondaryButton =
  "rounded-md border border-shell px-3 py-2 text-sm enabled:hover:bg-control-hover enabled:hover:border-accent/50 focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-50";
const primaryButton =
  "rounded-md bg-accent px-3 py-2 text-sm font-semibold text-surface enabled:hover:bg-accent-hover focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-50";

/**
 * Pair this device with a server using a one-time pairing code.
 * @param deviceName The suggested device name.
 * @param warning Shown above the form when pairing replaces an existing connection.
 * @param onPaired Called after the credential is stored.
 * @param onCancel Shown as a cancel button when given.
 * @returns The pairing form with explained errors.
 */
function PairingForm({
  deviceName,
  warning,
  onPaired,
  onCancel,
}: {
  deviceName: string;
  warning?: string;
  onPaired: () => void;
  onCancel?: () => void;
}) {
  const { t } = useTranslation();
  const [origin, setOrigin] = useState("https://");
  const [code, setCode] = useState("");
  const [name, setName] = useState(deviceName);
  const [pairing, setPairing] = useState(false);
  const [error, setError] = useState("");

  /**
   * Pair with the entered server.
   * @param event The form submission.
   * @returns Completion once paired or the error is shown.
   */
  async function submit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    setPairing(true);
    setError("");
    try {
      await pairDevice(origin.trim(), code.trim(), name.trim());
      onPaired();
    } catch (failure) {
      setError(syncErrorKey(failureCode(failure)));
    } finally {
      setPairing(false);
    }
  }

  return (
    <form className="space-y-4" onSubmit={(event) => void submit(event)}>
      {warning && (
        <p className="rounded-md border border-shell bg-surface-muted p-3 text-sm">
          {warning}
        </p>
      )}
      <p className="text-sm text-muted">{t("sync.pairHelp")}</p>
      <label className="block text-sm font-medium">
        {t("sync.origin")}
        <input
          className={inputClass}
          type="url"
          inputMode="url"
          autoComplete="url"
          required
          disabled={pairing}
          value={origin}
          onChange={(event) => setOrigin(event.target.value)}
        />
        <span className="mt-1 block text-xs font-normal text-muted">
          {t("sync.originHelp")}
        </span>
      </label>
      <label className="block text-sm font-medium">
        {t("sync.code")}
        <input
          className={inputClass}
          autoComplete="one-time-code"
          spellCheck={false}
          required
          disabled={pairing}
          value={code}
          onChange={(event) => setCode(event.target.value)}
        />
      </label>
      <label className="block text-sm font-medium">
        {t("sync.deviceName")}
        <input
          className={inputClass}
          required
          maxLength={100}
          disabled={pairing}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      {error && (
        <p
          role="alert"
          className="rounded-md bg-danger-soft p-3 text-sm text-danger"
        >
          {t(error)}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        {onCancel && (
          <button
            type="button"
            disabled={pairing}
            onClick={onCancel}
            className={secondaryButton}
          >
            {t("common.actions.cancel")}
          </button>
        )}
        <button
          type="submit"
          disabled={pairing || !origin.trim() || !code.trim() || !name.trim()}
          className={primaryButton}
        >
          {pairing ? t("sync.pairing") : t("sync.pair")}
        </button>
      </div>
    </form>
  );
}

/**
 * Confirm removing the connection after showing what is still unsent.
 * @param status The current status with its counts.
 * @param onClose Dismiss without disconnecting.
 * @param onDisconnected Called with the status after disconnecting.
 * @returns The disconnect confirmation dialog.
 */
function DisconnectDialog({
  status,
  onClose,
  onDisconnected,
}: {
  status: SyncStatus;
  onClose: () => void;
  onDisconnected: (status: SyncStatus) => void;
}) {
  const { t } = useTranslation();
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");

  /**
   * Remove binding and credential.
   * @returns Completion once disconnected or the error is shown.
   */
  async function disconnect() {
    setWorking(true);
    setError("");
    try {
      onDisconnected(await disconnectSync());
    } catch (failure) {
      setError(syncErrorKey(failureCode(failure)));
      setWorking(false);
    }
  }

  return (
    <Modal
      title={t("sync.disconnectTitle")}
      size="small"
      closeDisabled={working}
      onClose={onClose}
    >
      <div className="space-y-4 text-sm">
        <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1">
          <dt>{t("sync.unsentChanges")}</dt>
          <dd className="text-right">{status.pending_changes}</dd>
          <dt>{t("sync.unansweredOperations")}</dt>
          <dd className="text-right">{status.pending_operations}</dd>
          <dt>{t("sync.openConflicts")}</dt>
          <dd className="text-right">{status.open_cases}</dd>
        </dl>
        <p>{t("sync.disconnectKeeps")}</p>
        <p className="text-muted">{t("sync.disconnectOperator")}</p>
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
            {t("common.actions.cancel")}
          </button>
          <button
            type="button"
            disabled={working}
            onClick={() => void disconnect()}
            className="rounded-md bg-danger-soft px-3 py-2 text-sm font-semibold text-danger enabled:hover:bg-danger/25 disabled:opacity-50"
          >
            {working ? t("sync.disconnecting") : t("sync.confirmDisconnect")}
          </button>
        </div>
      </div>
    </Modal>
  );
}

/**
 * Format a moment of the sync status.
 * @param value An ISO 8601 time.
 * @param locale The display language.
 * @returns Date and time with seconds.
 */
function moment(value: string, locale: string): string {
  return new Intl.DateTimeFormat(locale, {
    dateStyle: "short",
    timeStyle: "medium",
  }).format(new Date(value));
}

/**
 * Show the automatic runs and offer sync now, pause, resume and retry.
 * @param status The polled sync status of a connected device.
 * @param onStatus Called with the status a control answered.
 * @returns The run state and its controls.
 */
function SyncRuns({
  status,
  onStatus,
}: {
  status: SyncStatus;
  onStatus: (status: SyncStatus) => void;
}) {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage ?? "en";
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const state = syncIndicator(status);
  const controls = syncControls(status);
  const automatic = status.automatic;
  const last = automatic?.last_run ?? null;

  /**
   * Carry out a control and show the status it answered.
   * @param action The control's request.
   * @returns Completion once done or the refusal is shown.
   */
  async function act(action: () => Promise<SyncStatus>) {
    setWorking(true);
    setError("");
    try {
      onStatus(await action());
    } catch (failure) {
      setError(syncErrorKey(failureCode(failure)));
    } finally {
      setWorking(false);
    }
  }

  return (
    <section aria-label={t("sync.runsTitle")} className="space-y-3">
      <h3 className="text-base font-semibold text-heading">
        {t("sync.runsTitle")}
      </h3>
      <dl className="grid max-w-xl grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt className="text-muted">{t("sync.stateLabel")}</dt>
        <dd>{state ? t(`sync.indicator.${state}`) : "—"}</dd>
        <dt className="text-muted">{t("sync.lastRun")}</dt>
        <dd>
          {last ? (
            <>
              {t("sync.runOutcome", {
                time: moment(last.finished_at, locale),
                outcome: t(`sync.runs.${last.outcome}`, {
                  defaultValue: last.outcome,
                }),
              })}
              {last.code &&
                last.outcome !== "synchronized" &&
                ` (${last.code})`}
              <span className="block text-muted">
                {t("sync.runCounts", {
                  sent: last.sent,
                  applied: last.applied,
                  uploaded: last.uploaded,
                  downloaded: last.downloaded,
                })}
              </span>
            </>
          ) : (
            t("sync.noRunYet")
          )}
        </dd>
        <dt className="text-muted">{t("sync.nextRun")}</dt>
        <dd>
          {automatic?.running
            ? t("sync.runningNow")
            : automatic?.next_run
              ? moment(automatic.next_run, locale)
              : "—"}
        </dd>
      </dl>
      {error && (
        <p
          role="alert"
          className="max-w-xl rounded-md bg-danger-soft p-3 text-sm text-danger"
        >
          {t(error)}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        {controls.run && (
          <button
            type="button"
            disabled={working}
            onClick={() => void act(runSync)}
            className={primaryButton}
          >
            {t("sync.runNow")}
          </button>
        )}
        {controls.pause && (
          <button
            type="button"
            disabled={working}
            onClick={() => void act(pauseSync)}
            className={secondaryButton}
          >
            {t("sync.pause")}
          </button>
        )}
        {controls.resume && (
          <button
            type="button"
            disabled={working}
            onClick={() => void act(resumeSync)}
            className={primaryButton}
          >
            {t(controls.resume === "resume" ? "sync.resume" : "sync.retry")}
          </button>
        )}
      </div>
    </section>
  );
}

/**
 * Show and control the connection of this installation to a sync server.
 * @param conflictsLink Identifies the followed link to the open conflicts, if any.
 * @returns Pairing, credential warnings, the comparison entry, the connected state, automatic
 *   runs, conflicts, integrity reports and disconnect.
 */
export function SyncSettings({
  conflictsLink = null,
}: {
  conflictsLink?: string | null;
}) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const query = useSyncStatus();
  const status = query.data;
  const [comparing, setComparing] = useState(false);
  const [changing, setChanging] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [notice, setNotice] = useState("");

  /**
   * Show a status a request answered.
   * @param next The status.
   */
  function show(next: SyncStatus) {
    client.setQueryData(syncStatusKey, next);
  }

  /**
   * Read the status at once after an action; unlike the poll, a replaced data generation
   * raises the global reload prompt here.
   * @returns Completion once read; a failure leaves the next poll to retry.
   */
  async function load() {
    try {
      show(await readSyncStatus());
    } catch {
      // The poll reads again and shows a lasting failure.
    }
  }

  if (!status) {
    return query.isError ? (
      <div className="space-y-3">
        <p
          role="alert"
          className="rounded-md bg-danger-soft p-3 text-sm text-danger"
        >
          {t("sync.loadFailed")}
        </p>
        <button
          type="button"
          onClick={() => void query.refetch()}
          className={secondaryButton}
        >
          {t("common.actions.retry")}
        </button>
      </div>
    ) : (
      <p role="status" className="text-sm text-muted">
        {t("sync.loading")}
      </p>
    );
  }

  const credential = status.credential.credential;
  const binding = status.binding;
  const described = binding ? bindingDescription(binding) : null;

  return (
    <div className="space-y-5">
      <p className="text-sm text-muted">{t("sync.description")}</p>
      {notice && (
        <p role="status" className="text-sm text-success">
          {t(notice)}
        </p>
      )}
      {credential && !status.credential.persistent && (
        <p className="rounded-md border border-shell bg-surface-muted p-3 text-sm">
          {t("sync.credentialMemory")}
        </p>
      )}
      {credential &&
        status.credential.persistent &&
        !status.credential.protected && (
          <p className="rounded-md border border-shell bg-surface-muted p-3 text-sm">
            {t("sync.credentialUnprotected")}
          </p>
        )}
      {!credential && binding && (
        <p className="rounded-md border border-shell bg-surface-muted p-3 text-sm">
          {t("sync.credentialLost")}
        </p>
      )}
      {(!credential || changing) && (
        <section
          aria-label={t(changing ? "sync.changeServerTitle" : "sync.pairTitle")}
          className="max-w-xl"
        >
          <h3 className="mb-3 text-base font-semibold text-heading">
            {t(changing ? "sync.changeServerTitle" : "sync.pairTitle")}
          </h3>
          <PairingForm
            deviceName={status.device_name}
            {...(changing
              ? {
                  warning: t("sync.changeServerWarning"),
                  onCancel: () => setChanging(false),
                }
              : {})}
            onPaired={() => {
              setChanging(false);
              setNotice("sync.paired");
              void load();
            }}
          />
        </section>
      )}
      {credential && !changing && (
        <section aria-label={t("sync.connectionTitle")} className="space-y-4">
          <dl className="grid max-w-xl grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt className="text-muted">{t("sync.server")}</dt>
            <dd className="break-all">{credential.origin}</dd>
            <dt className="text-muted">{t("sync.account")}</dt>
            <dd className="break-all">{credential.account_id}</dd>
            <dt className="text-muted">{t("sync.device")}</dt>
            <dd className="break-all">{credential.device_id}</dd>
            <dt className="text-muted">{t("sync.stateLabel")}</dt>
            <dd>{described ? t(described.state) : t("sync.notConnected")}</dd>
          </dl>
          {described?.reason && binding && (
            <p className="rounded-md border border-shell bg-surface-muted p-3 text-sm">
              {t(described.reason, { reason: binding.reason ?? "" })}
            </p>
          )}
          {binding && (
            <p className="text-sm text-muted">
              {t("sync.counts", {
                changes: status.pending_changes,
                cases: status.open_cases,
              })}
            </p>
          )}
          {status.replacement && (
            <p className="text-sm text-muted">{t("sync.replacementPending")}</p>
          )}
          {binding && !needsComparison(status) && (
            <SyncRuns status={status} onStatus={show} />
          )}
          {needsComparison(status) && (
            <div className="space-y-2">
              <p className="text-sm">{t("sync.compareHelp")}</p>
              <button
                type="button"
                onClick={() => {
                  setNotice("");
                  setComparing(true);
                }}
                className={primaryButton}
              >
                {t("sync.compare")}
              </button>
            </div>
          )}
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => {
                setNotice("");
                setChanging(true);
              }}
              className={secondaryButton}
            >
              {t("sync.changeServer")}
            </button>
            <button
              type="button"
              onClick={() => {
                setNotice("");
                setDisconnecting(true);
              }}
              className={secondaryButton}
            >
              {t("sync.disconnect")}
            </button>
          </div>
        </section>
      )}
      <SyncConflicts status={status} link={conflictsLink} />
      <SyncIntegrityReports status={status} />
      {comparing && (
        <SyncComparisonDialog
          onClose={() => {
            setComparing(false);
            void load();
          }}
        />
      )}
      {disconnecting && (
        <DisconnectDialog
          status={status}
          onClose={() => setDisconnecting(false)}
          onDisconnected={(next) => {
            setDisconnecting(false);
            show(next);
            setNotice("sync.disconnected");
          }}
        />
      )}
    </div>
  );
}
