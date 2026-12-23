import type { TFunction } from "i18next";
import type {
  SyncCase,
  SyncCaseChoice,
  SyncCaseDocument,
  SyncDocument,
  SyncNumbers,
  SyncObjectRef,
  SyncResolution,
  SyncUnit,
} from "../types/sync";
import { formatDuration } from "./duration";
import { isUrlInput, urlDisplayText } from "./url";

/** What names and formats the values of one conflict. */
export interface CaseContext {
  documents: Map<string, SyncDocument>;
  t: TFunction;
  locale: string;
}

/** One value of a conflict on both sides. */
export interface CaseRow {
  key: string;
  /** The object the value belongs to when it is not the conflict's own object. */
  object: string | null;
  member: string;
  confirmed: string;
  proposed: string;
}

// Field types whose value can name a row.
const nameTypes = new Set(["text", "id", "number", "url"]);
const knownAnswerErrors = new Set([
  "stale-case",
  "number-changed",
  "number-exhausted",
  "invalid-choice",
  "invalid-resolution",
]);
const knownIntegrityReasons = new Set([
  "kind-mismatch",
  "revived-tombstone",
  "immutable-member",
]);

/**
 * Whether a value is a whole synchronized document.
 * @param value Any value of a conflict.
 * @returns True for an object with a string kind and ID.
 */
function isDocument(value: unknown): value is SyncDocument {
  return (
    !!value &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    typeof (value as { id?: unknown }).id === "string" &&
    typeof (value as { kind?: unknown }).kind === "string"
  );
}

/**
 * A non-empty string, or null.
 * @param value Any value.
 * @returns The string when it is one and not empty.
 */
function text(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

/**
 * Serialize a value with sorted object keys, so equal values compare equal.
 * @param value Any JSON value.
 * @returns Its canonical text.
 */
function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object")
    return `{${Object.keys(value)
      .sort()
      .map(
        (key) =>
          `${JSON.stringify(key)}:${canonical((value as Record<string, unknown>)[key])}`,
      )
      .join(",")}}`;
  return JSON.stringify(value) ?? "undefined";
}

/**
 * Collect the documents that name the objects of a conflict: the confirmed ones, then the
 * conflict's own documents for objects that are deleted or exist only as the alternative.
 * @param entry The stored conflict.
 * @returns Live documents by ID.
 */
export function caseDocuments(entry: SyncCase): Map<string, SyncDocument> {
  const found = new Map<string, SyncDocument>();
  const add = (value: unknown) => {
    if (isDocument(value) && !value.deleted && !found.has(value.id))
      found.set(value.id, value);
  };
  Object.values(entry.objects).forEach(add);
  const document = entry.document;
  add(document.confirmed);
  const units = [
    ...(document.deleted ?? []),
    ...document.withheld,
    ...(Array.isArray(document.confirmed) ? document.confirmed : []),
  ];
  for (const unit of units)
    if (unit.path.length === 0) {
      add(unit.base);
      add(unit.confirmed);
      add(unit.proposed);
    }
  return found;
}

/**
 * Name a row by its first filled text, number, ID or link value in field order.
 * @param item The row document.
 * @param context The conflict's documents.
 * @returns The name, or null when no such value is filled or known.
 */
function itemName(
  item: SyncDocument | undefined,
  context: CaseContext,
): string | null {
  if (!item) return null;
  const cells = (item.cells ?? {}) as Record<string, unknown>;
  const fields = [...context.documents.values()]
    .filter(
      (document) =>
        document.kind === "field" &&
        document.inventory_id === item.inventory_id &&
        nameTypes.has(String(document.field_type)),
    )
    .sort((a, b) =>
      String(a.order_key) < String(b.order_key)
        ? -1
        : String(a.order_key) > String(b.order_key)
          ? 1
          : 0,
    );
  for (const field of fields) {
    const value = cells[field.id];
    if (isUrlInput(value)) return urlDisplayText(value);
    if (typeof value === "string" && value) return value;
    if (typeof value === "number") return String(value);
  }
  return null;
}

/**
 * Describe an object of a conflict so the user finds it in the app.
 * @param ref The object.
 * @param context The conflict's documents and the translation.
 * @returns For example `Field "Place" in "Tools"`.
 */
export function objectLabel(ref: SyncObjectRef, context: CaseContext): string {
  const { documents, t } = context;
  const document = documents.get(ref.id);
  const unknown = t("sync.cases.unknownName");
  const name = text(document?.name) ?? unknown;
  const inventory =
    text(documents.get(String(document?.inventory_id))?.name) ?? unknown;
  switch (ref.kind) {
    case "item": {
      const named = itemName(document, context);
      return named
        ? t("sync.cases.objects.item", { name: named, inventory })
        : t("sync.cases.objects.itemUnnamed", { inventory });
    }
    case "field":
      return t("sync.cases.objects.field", { name, inventory });
    case "option":
      return t("sync.cases.objects.option", {
        name,
        field: text(documents.get(String(document?.field_id))?.name) ?? unknown,
      });
    case "attachment":
      return t("sync.cases.objects.attachment", {
        name: text(document?.filename) ?? unknown,
      });
    default:
      return t(`sync.cases.objects.${ref.kind}`, { name });
  }
}

/**
 * Name a value's member: a cell by its field, others by their meaning.
 * @param path The member path; empty for the whole object.
 * @param context The conflict's documents and the translation.
 * @returns The label.
 */
export function memberLabel(path: string[], context: CaseContext): string {
  const { documents, t } = context;
  if (path.length === 0) return t("sync.cases.members.object");
  if (path[0] === "cells" && path[1])
    return text(documents.get(path[1])?.name) ?? t("sync.cases.unknownName");
  return t(`sync.cases.members.${path[0]}`, { defaultValue: path.join(".") });
}

/**
 * Format a value of a conflict as the app shows it, by the type of its field.
 * @param value The value; `undefined` when the member is not set on that side.
 * @param field The field of a cell, if the value is one.
 * @param context The conflict's documents, the translation and the locale.
 * @returns The displayed text.
 */
export function formatSyncValue(
  value: unknown,
  field: SyncDocument | undefined,
  context: CaseContext,
): string {
  const { documents, t, locale } = context;
  if (value === undefined) return t("sync.cases.notSet");
  if (
    value === null ||
    value === "" ||
    (Array.isArray(value) && value.length === 0)
  )
    return "—";
  const option = (id: unknown) =>
    text(documents.get(String(id))?.name) ?? t("items.unavailableOption");
  switch (field?.field_type) {
    case "select":
      return option(value);
    case "multiselect":
      if (Array.isArray(value)) return value.map(option).join(", ");
      break;
    case "attachment":
      if (Array.isArray(value))
        return value
          .map(
            (id) =>
              text(documents.get(String(id))?.filename) ??
              t("sync.cases.unknownName"),
          )
          .join(", ");
      break;
    case "duration":
      if (typeof value === "number") return formatDuration(value, locale);
      break;
  }
  if (typeof value === "boolean")
    return t(value ? "common.values.yes" : "common.values.no");
  if (typeof value === "number") return String(value);
  if (typeof value === "string") {
    // References to other objects (group, inventory, field) are shown by name.
    const referenced = documents.get(value);
    return referenced ? objectLabel(referenced, context) : value;
  }
  if (isUrlInput(value)) return urlDisplayText(value);
  if (isDocument(value))
    return value.deleted
      ? t("sync.cases.deleted")
      : objectLabel(value, context);
  if (Array.isArray(value))
    return value
      .map((entry) => formatSyncValue(entry, undefined, context))
      .join(", ");
  return text((value as { name?: unknown }).name) ?? JSON.stringify(value);
}

/**
 * Read a member of a document.
 * @param document The document.
 * @param path The member path.
 * @returns The value, or `undefined` when it is not set.
 */
function valueAt(document: unknown, path: string[]): unknown {
  let current = document;
  for (const key of path) {
    if (!current || typeof current !== "object" || Array.isArray(current))
      return undefined;
    current = (current as Record<string, unknown>)[key];
  }
  return current;
}

/**
 * Build one row with both sides' values formatted for its member.
 * @param object The object when it is not the conflict's own, else null.
 * @param path The member path.
 * @param confirmed The current value, or the text to show instead.
 * @param proposed The value that was not applied, or the text to show instead.
 * @param context The conflict's documents, the translation and the locale.
 * @param shown Texts that replace a side's formatted value.
 * @returns The row.
 */
function row(
  object: SyncObjectRef | null,
  path: string[],
  confirmed: unknown,
  proposed: unknown,
  context: CaseContext,
  shown: { confirmed?: string; proposed?: string } = {},
): CaseRow {
  const field =
    path[0] === "cells" && path[1] ? context.documents.get(path[1]) : undefined;
  return {
    key: `${object?.id ?? ""}/${path.join("/")}`,
    object: object ? objectLabel(object, context) : null,
    member: memberLabel(path, context),
    confirmed: shown.confirmed ?? formatSyncValue(confirmed, field, context),
    proposed: shown.proposed ?? formatSyncValue(proposed, field, context),
  };
}

/**
 * Compare two versions of one document member by member, cells by field.
 * @param confirmed The current document.
 * @param proposed The document that was not applied.
 * @param context The conflict's documents, the translation and the locale.
 * @returns A row per member that differs.
 */
function documentRows(
  confirmed: SyncDocument | undefined,
  proposed: SyncDocument | undefined,
  context: CaseContext,
): CaseRow[] {
  const rows: CaseRow[] = [];
  const keys = new Set([
    ...Object.keys(confirmed ?? {}),
    ...Object.keys(proposed ?? {}),
  ]);
  for (const key of keys) {
    if (key === "kind" || key === "id") continue;
    if (key === "cells") {
      const fields = new Set([
        ...Object.keys((confirmed?.cells ?? {}) as object),
        ...Object.keys((proposed?.cells ?? {}) as object),
      ]);
      for (const field of fields) {
        const path = ["cells", field];
        if (
          canonical(valueAt(confirmed, path)) !==
          canonical(valueAt(proposed, path))
        )
          rows.push(
            row(
              null,
              path,
              valueAt(confirmed, path),
              valueAt(proposed, path),
              context,
            ),
          );
      }
    } else if (canonical(confirmed?.[key]) !== canonical(proposed?.[key]))
      rows.push(row(null, [key], confirmed?.[key], proposed?.[key], context));
  }
  return rows;
}

/**
 * The object a conflict is about.
 * @param document The conflict.
 * @returns Its object, or the root of a deletion.
 */
export function caseObject(document: SyncCaseDocument): SyncObjectRef {
  return (document.object ?? document.root)!;
}

/**
 * List the values of a conflict on both sides: the current state and what was not applied.
 * @param entry The stored conflict.
 * @param context The conflict's documents, the translation and the locale.
 * @returns The rows to show.
 */
export function caseRows(entry: SyncCase, context: CaseContext): CaseRow[] {
  const document = entry.document;
  const own = caseObject(document);
  const other = (unit: SyncUnit) =>
    unit.object.id === own.id ? null : unit.object;
  const { t } = context;
  switch (document.kind) {
    case "content":
      return (document.members ?? []).map((member) =>
        row(null, member.path, member.confirmed, member.proposed, context),
      );
    case "creation":
    case "integrity": {
      const confirmed = isDocument(document.confirmed)
        ? document.confirmed
        : undefined;
      const whole = document.withheld.find(
        (unit) => unit.object.id === own.id && unit.path.length === 0,
      );
      if (whole)
        return documentRows(
          confirmed,
          isDocument(whole.proposed) ? whole.proposed : undefined,
          context,
        );
      return document.withheld.map((unit) =>
        row(
          other(unit),
          unit.path,
          other(unit) ? undefined : valueAt(confirmed, unit.path),
          unit.proposed,
          context,
        ),
      );
    }
    case "deletion": {
      const deleted = { confirmed: t("sync.cases.deleted") };
      if (document.deleted_by === "confirmed")
        return document.withheld.map((unit) =>
          row(
            other(unit),
            unit.path,
            undefined,
            unit.proposed,
            context,
            unit.path.length === 0
              ? { ...deleted, proposed: t("sync.cases.changed") }
              : deleted,
          ),
        );
      const changes = Array.isArray(document.confirmed)
        ? document.confirmed
        : [];
      const removal = { proposed: t("sync.cases.deleted") };
      if (changes.length === 0)
        return [
          row(null, [], undefined, undefined, context, {
            ...removal,
            confirmed: t("sync.cases.kept"),
          }),
        ];
      return changes.map((unit) =>
        row(
          other(unit),
          unit.path,
          unit.confirmed,
          undefined,
          context,
          unit.path.length === 0
            ? { ...removal, confirmed: t("sync.cases.changed") }
            : removal,
        ),
      );
    }
    case "number":
      return (document.collisions ?? []).map((collision) =>
        row(
          null,
          ["cells", collision.field_id],
          undefined,
          undefined,
          context,
          {
            confirmed: t("sync.cases.heldBy", {
              number: collision.number,
              items: collision.holders
                .map((id) => objectLabel({ kind: "item", id }, context))
                .join(", "),
            }),
            proposed: t("sync.cases.heldBy", {
              number: collision.number,
              items: objectLabel(own, context),
            }),
          },
        ),
      );
  }
}

/**
 * The translation group of a conflict's kind; a deletion depends on the side that deleted.
 * @param document The conflict.
 * @returns For example `content` or `deletion-confirmed`.
 */
export function caseKindKey(document: SyncCaseDocument): string {
  return document.kind === "deletion"
    ? `deletion-${document.deleted_by ?? "confirmed"}`
    : document.kind;
}

/**
 * Explain why the change of an integrity conflict cannot be applied.
 * @param document The conflict.
 * @returns A key below `sync.cases.integrity`, or null for other kinds.
 */
export function integrityReasonKey(document: SyncCaseDocument): string | null {
  if (document.kind !== "integrity") return null;
  return `sync.cases.integrity.${knownIntegrityReasons.has(document.reason ?? "") ? document.reason : "other"}`;
}

/**
 * Describe the automatic numbers a choice assigns.
 * @param numbers `{item ID: {field ID: number}}`.
 * @param newIds The copy's IDs for "keep both": the copy is named as such.
 * @param context The conflict's documents and the translation.
 * @returns One line per assigned number.
 */
export function numberLines(
  numbers: SyncNumbers,
  newIds: Record<string, string> | undefined,
  context: CaseContext,
): string[] {
  const copies = new Set(Object.values(newIds ?? {}));
  const { t } = context;
  return Object.entries(numbers).flatMap(([item, fields]) =>
    Object.entries(fields).map(([field, number]) =>
      t("sync.cases.numberLine", {
        item: copies.has(item)
          ? t("sync.cases.copy")
          : objectLabel({ kind: "item", id: item }, context),
        field: memberLabel(["cells", field], context),
        number,
      }),
    ),
  );
}

/** What the latest decision on a conflict means for the user. */
export interface ResolutionState {
  /** A key below `sync.cases.resolution`, or null without a decision. */
  notice: string | null;
  /** Whether the user can decide (again). */
  decidable: boolean;
}

/**
 * Explain the latest decision and whether another one is possible.
 * @param resolution The latest decision sent or waiting to be sent.
 * @returns The notice and whether the conflict can be decided.
 */
export function resolutionState(
  resolution: SyncResolution | null,
): ResolutionState {
  if (!resolution) return { notice: null, decidable: true };
  const answer = resolution.answer;
  if (resolution.state === "pending" || !answer)
    return { notice: "sync.cases.resolution.pending", decidable: false };
  if (answer.status === "error")
    return {
      notice: `sync.cases.resolution.errors.${knownAnswerErrors.has(answer.error ?? "") ? answer.error : "other"}`,
      decidable: true,
    };
  if (answer.status === "superseded")
    return {
      notice:
        resolution.choice === "confirmed"
          ? "sync.cases.resolution.superseded"
          : "sync.cases.resolution.supersededProposed",
      decidable: false,
    };
  return { notice: "sync.cases.resolution.accepted", decidable: false };
}

/**
 * The name of a choice for notices.
 * @param choice The choice.
 * @returns A key below `sync.cases.choiceNames`.
 */
export function choiceName(choice: SyncCaseChoice): string {
  return `sync.cases.choiceNames.${choice}`;
}

/**
 * Title a conflict by its kind and object.
 * @param entry The stored conflict.
 * @param context The conflict's documents and the translation.
 * @returns For example `Different changes to Item "Hammer" in "Tools"`.
 */
export function caseTitle(entry: SyncCase, context: CaseContext): string {
  return context.t(`sync.cases.titles.${caseKindKey(entry.document)}`, {
    object: objectLabel(caseObject(entry.document), context),
  });
}
