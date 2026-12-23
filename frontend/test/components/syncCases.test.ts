import { expect, test } from "vitest";
import i18n from "../../src/i18n";
import {
  caseDocuments,
  caseRows,
  caseTitle,
  type CaseContext,
  numberLines,
  resolutionState,
} from "../../src/components/syncCases";
import type {
  SyncCase,
  SyncCaseDocument,
  SyncDocument,
  SyncResolution,
} from "../../src/types/sync";

const inventory = "10000000-0000-4000-8000-000000000001";
const name = "20000000-0000-4000-8000-000000000001";
const color = "20000000-0000-4000-8000-000000000002";
const done = "20000000-0000-4000-8000-000000000003";
const time = "20000000-0000-4000-8000-000000000004";
const files = "20000000-0000-4000-8000-000000000005";
const number = "20000000-0000-4000-8000-000000000006";
const item = "30000000-0000-4000-8000-000000000001";
const other = "30000000-0000-4000-8000-000000000002";
const red = "40000000-0000-4000-8000-000000000001";
const blue = "40000000-0000-4000-8000-000000000002";
const photo = "50000000-0000-4000-8000-000000000001";
const scan = "50000000-0000-4000-8000-000000000002";

const field = (id: string, label: string, type: string, order: string) => ({
  kind: "field" as const,
  id,
  inventory_id: inventory,
  name: label,
  field_type: type,
  order_key: order,
});

const objects: Record<string, SyncDocument> = {
  [inventory]: { kind: "inventory", id: inventory, name: "Tools" },
  [name]: field(name, "Name", "text", "b"),
  [number]: field(number, "No.", "id", "a"),
  [color]: field(color, "Color", "select", "c"),
  [done]: field(done, "Done", "boolean", "d"),
  [time]: field(time, "Time", "duration", "e"),
  [files]: field(files, "Files", "attachment", "f"),
  [red]: { kind: "option", id: red, field_id: color, name: "Red" },
  [blue]: { kind: "option", id: blue, field_id: color, name: "Blue" },
  [photo]: { kind: "attachment", id: photo, filename: "photo.jpg" },
  [item]: {
    kind: "item",
    id: item,
    inventory_id: inventory,
    cells: { [name]: "Hammer", [color]: red },
  },
  [other]: {
    kind: "item",
    id: other,
    inventory_id: inventory,
    cells: { [number]: 7 },
  },
};

/**
 * Build a stored conflict over the shared objects.
 * @param document The members of the case document.
 * @param changes Members of the entry that differ.
 * @returns The conflict.
 */
function conflict(
  document: Partial<SyncCaseDocument>,
  changes: Partial<SyncCase> = {},
): SyncCase {
  return {
    id: "case-1",
    status: "open",
    version: 1,
    stored_at: "2030-01-01T10:00:00.000Z",
    account_data: { id: "data-1", generation: 1 },
    earlier: false,
    resolution: null,
    objects,
    document: {
      id: "case-1",
      version: 1,
      status: "open",
      kind: "content",
      withheld: [],
      ...document,
    },
    ...changes,
  };
}

/**
 * The presentation context of a conflict in English.
 * @param entry The conflict.
 * @returns Its context.
 */
function context(entry: SyncCase): CaseContext {
  return {
    documents: caseDocuments(entry),
    t: i18n.t.bind(i18n),
    locale: "en",
  };
}

test("content values are formatted by field type and the row is named by its first value", () => {
  const entry = conflict({
    object: { kind: "item", id: item },
    members: [
      {
        object: { kind: "item", id: item },
        path: ["cells", color],
        base: red,
        confirmed: red,
        proposed: blue,
      },
      {
        object: { kind: "item", id: item },
        path: ["cells", done],
        confirmed: true,
        proposed: false,
      },
      {
        object: { kind: "item", id: item },
        path: ["cells", time],
        confirmed: 3725,
        proposed: null,
      },
      {
        object: { kind: "item", id: item },
        path: ["cells", files],
        confirmed: [photo],
        proposed: [photo, scan],
      },
    ],
    withheld: [
      {
        object: { kind: "attachment", id: scan },
        path: [],
        proposed: { kind: "attachment", id: scan, filename: "scan.pdf" },
      },
    ],
  });
  const shown = context(entry);
  expect(caseTitle(entry, shown)).toBe(
    'Different changes to Item "Hammer" in "Tools"',
  );
  expect(
    caseRows(entry, shown).map(({ member, confirmed, proposed }) => [
      member,
      confirmed,
      proposed,
    ]),
  ).toEqual([
    ["Color", "Red", "Blue"],
    ["Done", "Yes", "No"],
    ["Time", "1 h 2 min 5 s", "—"],
    // The new file exists only in the alternative; the case names it.
    ["Files", "photo.jpg", "photo.jpg, scan.pdf"],
  ]);
});

test("a deletion shows the deleted state against the changes that were not applied", () => {
  const entry = conflict(
    {
      kind: "deletion",
      root: { kind: "item", id: item },
      deleted_by: "confirmed",
      deleted: [
        {
          object: { kind: "item", id: item },
          path: [],
          base: objects[item],
        },
      ],
      withheld: [
        {
          object: { kind: "item", id: item },
          path: ["cells", name],
          proposed: "Big hammer",
        },
      ],
    },
    // The device's base holds only the tombstone of the row.
    {
      objects: {
        ...objects,
        [item]: { kind: "item", id: item, deleted: true },
      },
    },
  );
  const shown = context(entry);
  expect(caseTitle(entry, shown)).toBe(
    'Item "Hammer" in "Tools" was deleted while it was changed elsewhere',
  );
  expect(caseRows(entry, shown)).toEqual([
    {
      key: "/cells/" + name,
      object: null,
      member: "Name",
      confirmed: "deleted",
      proposed: "Big hammer",
    },
  ]);
});

test("numbers name their item and field, the copy of keep both as such", () => {
  const entry = conflict({
    kind: "number",
    object: { kind: "item", id: item },
    collisions: [{ field_id: number, number: 7, holders: [other] }],
  });
  const shown = context(entry);
  expect(
    caseRows(entry, shown).map((row) => [
      row.member,
      row.confirmed,
      row.proposed,
    ]),
  ).toEqual([["No.", '7: Item "7" in "Tools"', '7: Item "Hammer" in "Tools"']]);
  const copy = "30000000-0000-4000-8000-000000000009";
  expect(
    numberLines(
      { [item]: { [number]: 8 }, [copy]: { [number]: 9 } },
      { [item]: copy },
      shown,
    ),
  ).toEqual(['Item "Hammer" in "Tools", No.: 8', "the copy, No.: 9"]);
});

test("a decision blocks another one until its answer is an error", () => {
  const sent: SyncResolution = {
    sequence: 4,
    state: "pending",
    case_version: 1,
    choice: "proposed",
    numbers: {},
    answer: null,
  };
  expect(resolutionState(null)).toEqual({ notice: null, decidable: true });
  expect(resolutionState(sent)).toEqual({
    notice: "sync.cases.resolution.pending",
    decidable: false,
  });
  const answered = (answer: SyncResolution["answer"], choice = sent.choice) =>
    resolutionState({ ...sent, state: "answered", choice, answer });
  expect(answered({ status: "applied" }).decidable).toBe(false);
  expect(answered({ status: "superseded" }).notice).toBe(
    "sync.cases.resolution.supersededProposed",
  );
  expect(answered({ status: "superseded" }, "confirmed").notice).toBe(
    "sync.cases.resolution.superseded",
  );
  expect(answered({ status: "error", error: "number-changed" })).toEqual({
    notice: "sync.cases.resolution.errors.number-changed",
    decidable: true,
  });
  expect(answered({ status: "error", error: "something-new" }).notice).toBe(
    "sync.cases.resolution.errors.other",
  );
});
