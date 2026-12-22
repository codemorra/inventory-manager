import { type SyntheticEvent, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { disconnectSync, pairDevice, readSyncStatus } from "../services/sync";
import type { SyncStatus } from "../types/sync";
import { Modal } from "./Modal";
import { SyncComparisonDialog } from "./SyncComparisonDialog";
import {
  bindingDescription,
  failureCode,
  needsComparison,
  syncErrorKey,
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
 * Show and control the connection of this installation to a sync server.
 * @returns Pairing, credential warnings, the comparison entry, the connected state and disconnect.
 */
export function SyncSettings() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<SyncStatus | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [comparing, setComparing] = useState(false);
  const [changing, setChanging] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [notice, setNotice] = useState("");
  const controller = useRef<AbortController | null>(null);

  /**
   * Read the current status, discarding replies of superseded reads.
   * @returns Completion once the status or the load error is shown.
   */
  async function load() {
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    try {
      const result = await readSyncStatus(abort.signal);
      if (abort.signal.aborted) return;
      setStatus(result);
      setLoadError(false);
    } catch {
      if (!abort.signal.aborted) setLoadError(true);
    }
  }

  useEffect(() => {
    void Promise.resolve().then(load);
    return () => controller.current?.abort();
    // The settings read the status once when they open.
  }, []);

  if (!status) {
    return loadError ? (
      <div className="space-y-3">
        <p
          role="alert"
          className="rounded-md bg-danger-soft p-3 text-sm text-danger"
        >
          {t("sync.loadFailed")}
        </p>
        <button
          type="button"
          onClick={() => void load()}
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
            setStatus(next);
            setNotice("sync.disconnected");
          }}
        />
      )}
    </div>
  );
}
