# Inventory sync contract

Contract version **1** (draft until 1.2.0 is released).

This document is the normative, language-neutral contract between inventory
sync servers (profile Sync) and their devices (the Local profile and
later clients). It defines what is synchronized, how content is encoded and
compared, and which identities exist. Transport, storage schema and
credentials are not part of it. The key words MUST, MUST NOT, SHOULD and MAY
are used as in RFC 2119.

Part 1 (sections 1–8) defines scope, identities, capabilities, the content
projection and canonical bytes. Part 2 (section 9) defines the three-way
merge. Part 3 defines open cases and their resolution (section 10), the
protocol decisions (section 11) and the error codes (section 12). The test vectors in `vectors/` are part of the
contract; an implementation conforms only if it reproduces every vector.

## 1. Versioning

- The contract version is a positive integer carried in every sync message as
  `contract`. Until 1.2.0 is released, version 1 may still change together
  with its vectors. After that, the text and vectors of a released version
  MUST NOT change.
- An additive extension that a peer may ignore or preserve is announced as a
  capability (section 4). Any change that an older peer would misinterpret
  requires a new contract version.
- Every vector file is a UTF-8 JSON object with the members `format`
  (`"inventory-sync-vectors"`), `contract` (the version it belongs to) and its
  cases. Vectors of a released version stay in the repository unchanged.
- Protocol version, data format version and application version are separate
  (a 1.2.x application may speak several contract versions).

## 2. Scope

Synchronized are the inventory contents of exactly one **account**: groups,
inventories, fields with their options, templates, items with their cells and
automatic numbers, attachment metadata, business order and deletions. The
original bytes of attachments are transferred separately and identified by
their SHA-256 (section 5.7).

Local to each device and never synchronized: application settings, view
preferences (`inventory_views`), themes, window state, storage paths, backup
policy and backup files, logs, temporary data, local revision counters and the
internal row identities of cells.

Every operation is scoped to the account of a verified credential. An object
ID or a content hash grants no access; the same bytes in two accounts are
unrelated objects.

## 3. Identities

| Identity        | Form                            | Meaning                                                                                                                                                                                                                         |
| --------------- | ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Server          | UUID                            | One server installation. Changes only with a new installation.                                                                                                                                                                  |
| Account         | UUID                            | The owner of one inventory data set on a server. Every other identity below exists inside one account.                                                                                                                          |
| Account data    | UUID + generation (integer ≥ 1) | The validity scope of the account's data. A restore of an older state or a full replacement starts a new generation; cursors, receipts, file claims and device batches of an older generation are never applied to a newer one. |
| Device          | UUID                            | One paired installation of a client in one account.                                                                                                                                                                             |
| Device sequence | integer ≥ 1                     | Strictly increasing number of the operations a device sends within one account data generation. Together with the device identity and a payload hash it identifies an operation for replay and receipts.                        |
| Object          | kind + UUID                     | One synchronized object (section 5). The same UUID always denotes the same object of the same kind; it is never reused.                                                                                                         |
| Object revision | integer ≥ 1                     | Assigned by the server per object on every confirmed change; used for write preconditions. It is not content and unrelated to local revision counters.                                                                          |
| Cursor          | opaque, server-issued           | A position in the account's feed of confirmed changes in commit order, bound to an account data generation.                                                                                                                     |

- UUIDs are written as 36-character lowercase hexadecimal text with hyphens
  (`8-4-4-4-12`). Identity comparison is exact string comparison.
- Object UUIDs are created by whoever creates the object (device or server)
  and kept by every peer; sync is identity-preserving. 1.1.0 data keeps its
  existing UUIDs.
- Timestamps never decide a conflict, an order or which change is newer.

## 4. Capabilities

- A capability is a name matching `[a-z][a-z0-9-]*(\.[a-z0-9-]+)*`, for
  example `field-type.rating`. Everything defined by a contract version is
  implied by that version and has no capability name.
- Each peer announces the capabilities it supports. A message or an object
  document MAY list the capabilities needed to
  understand it in a member `requires` (array of names, sorted, no
  duplicates).
- A receiver that does not support every name in `requires` MUST NOT apply,
  write or confirm that content. It keeps the content unapplied, reports an
  update lock and continues all local work that does not depend on it.
- Members of an object document that a receiver does not know and that are
  not covered by `requires` are optional. The receiver MUST preserve them
  byte-exactly (they are part of the content hash and are sent back
  unchanged) or, if it cannot store them, treat them as required and lock as
  above. Silently dropping unknown content is never allowed.
- The 13 field types of 1.1.0 (`text`, `number`, `boolean`, `checkbox`,
  `date`, `time`, `datetime`, `duration`, `select`, `multiselect`, `url`,
  `attachment`, `id`) are part of contract 1. A new field type requires the
  capability `field-type.<name>` on its field document.

## 5. Content projection

Each synchronized object is represented by one **object document**: a JSON
object with the members `kind` and `id` plus the content members of its kind.
The content members listed below are always present (with `null` where the
value is empty), except inside `cells`. Member names follow the 1.1.0 API.

### 5.1 Group

`{"kind":"group","id":…,"name":string}`

### 5.2 Inventory

`{"kind":"inventory","id":…,"name":string,"description":string|null,"group_id":UUID|null}`

### 5.3 Field

`{"kind":"field","id":…,"inventory_id":UUID,"name":string,"field_type":string,"max_length":integer|null,"is_required":boolean,"is_sortable":boolean,"reuse_deleted_ids":boolean,"last_assigned_id":integer,"order_key":string}`

`field_type` and `max_length` are fixed when the field is created.
`last_assigned_id` is the automatic number high-water mark (0 when no number
was ever assigned); it is meaningful for `id` fields and carried unchanged for
all others.

### 5.4 Option

`{"kind":"option","id":…,"field_id":UUID,"name":string,"order_key":string}`

### 5.5 Template

`{"kind":"template","id":…,"name":string,"description":string|null,"fields":array}`

`fields` is the stored ordered array of field blueprints exactly as kept by
the source (in 1.1.0 objects with `name`, `field_type`, `max_length`,
`is_required`, `is_sortable`, `reuse_deleted_ids` and `options`). It is one
value; its order is meaningful.

### 5.6 Item

`{"kind":"item","id":…,"inventory_id":UUID,"order_key":string,"cells":{field UUID: value}}`

- A cell is identified by its item and field. Local row identities of cells
  are not content.
- `cells` holds one member per present cell, including automatic numbers of
  `id` fields. An absent member means the item has no cell for that field; a
  present JSON `null` is a different, stored value (section 7).
- Cell values are carried as stored. Values that today's input rules would
  reject but that were historically accepted stay valid content.
- An `attachment` cell is the ordered array of the attachment UUIDs bound to
  it; its order is meaningful.
- A `multiselect` cell is an array of option UUIDs. Its order is not
  meaningful: two multiselect values are equal when they contain the same
  UUIDs with the same multiplicity. When they are equal, the confirmed bytes
  are kept.

### 5.7 Attachment

`{"kind":"attachment","id":…,"inventory_id":UUID,"field_id":UUID,"item_id":UUID,"filename":string,"media_type":string,"byte_size":integer,"sha256":string}`

- `sha256` is the lowercase hexadecimal SHA-256 of the original bytes and
  `byte_size` their length (integer ≥ 0). An attachment is projected only
  once it is bound to an item; staged uploads are local.
- An active local attachment without a hash is an integrity error of the
  local data: the device reports it and does not publish that attachment.
- A device reports content as synchronized only once every original it
  references is stored and verified locally.

### 5.8 Business order

- Fields of an inventory, options of a field and items of an inventory are
  ordered by their `order_key`, compared by UTF-16 code units, and by `id`
  for equal keys. Groups, inventories and templates have no business order
  (they are listed by name).
- An `order_key` is 1 to 128 characters from `0-9A-Za-z` and MUST NOT end
  with `0`, so that a key strictly between any two distinct keys and a key
  before any key always exist. How a key is chosen is up to the writer;
  moving or inserting an object changes only that object's key. A writer
  that would exceed 128 characters assigns new keys to a run of neighbours;
  each such key change counts as a move of that object.
- Local integer positions are not content; a device maps them to and from
  keys.

### 5.9 Deletion

A deleted object is represented by a **tombstone document**
`{"kind":…,"id":…,"deleted":true}`. A tombstone keeps the identity forever
within an account data generation so that late operations on the object are
recognized. Only the resolution of an open case (section 10) restores a
deleted object, under its old identity. Deleting a parent deletes its dependants with it (inventory:
fields, options, items, attachments; field: its options, its cells and the
attachments bound through it); deleting a group detaches its inventories
(`group_id` becomes `null`) and deleting an option keeps cells that reference
it. Absence of an object from a response, a page or a snapshot is never a
deletion.

### 5.10 Informational metadata

An object may travel together with `meta` members outside its document, such
as `created_at` (section 8). Metadata is never compared, hashed or used to
decide a conflict, an order or a version.

## 6. Canonical bytes and hashes

The canonical bytes of a JSON value follow RFC 8785 (JSON Canonicalization
Scheme), with one deliberate deviation for unpaired surrogates:

- UTF-8, no insignificant whitespace.
- Object members sorted by their names compared as arrays of UTF-16 code
  units (so `"😀"` (`D83D DE00`) sorts before `""`).
- Strings: `"` and `\` escaped as `\"` and `\\`; U+0008, U+0009, U+000A,
  U+000C, U+000D as `\b`, `\t`, `\n`, `\f`, `\r`; other characters below
  U+0020 as `\u00xx` with lowercase hex; every other character written
  unescaped, including U+007F and non-ASCII.
- **Deviation:** an unpaired surrogate code unit is written as `\uxxxx` with
  lowercase hex, as ECMAScript `JSON.stringify` does, instead of being
  rejected. Historically stored values may contain them and must stay
  representable.
- Numbers in the ECMAScript `Number::toString` form: the shortest digits that
  round-trip to the same IEEE 754 double, in plain decimal notation when the
  value is at least 10^-6 and below 10^21 in magnitude (`0.000001`, `12.5`,
  `100000000000000000000`), otherwise in exponent notation with an explicit
  sign (`1e-7`, `1.5e-7`, `1e+21`); `-0` written as `0`. `1.0` and `1` are the
  same number.
- Literals `true`, `false`, `null`.

The **content hash** of an object document is the lowercase hexadecimal
SHA-256 of its canonical bytes. Equality of two documents, cells or values is
equality of their canonical bytes, with the multiselect exception of
section 5.6. Equality of a language's native values MUST NOT be used (it
would, for example, treat `false` and `0` as equal).

Parsers of sync messages MUST reject duplicate member names, non-standard
literals (`NaN`, `Infinity`) and nesting beyond 64 levels.

## 7. Values

- **Numbers:** every number is an IEEE 754 double; non-finite values are not
  representable. Integers are exact only up to 2^53 − 1
  (`9007199254740991`); a larger literal denotes the nearest double and is
  written in its canonical form (`9007199254740992`, `1e+21`). Counters
  (object revisions, generations, device sequences, automatic numbers,
  `last_assigned_id`) are integers in 0..2^53 − 1; a value outside that range
  is invalid.
- **Unicode:** strings are compared as written, code unit by code unit. No
  normalization and no case folding apply to content: `e` + U+0301 and `é`
  are different values. Case-insensitive name rules of the domain decide
  validity of new input only.
- **Missing values:** within `cells`, an absent member, `null`, `""`,
  `false`, `0` and `[]` are six different values. A writer that clears a cell
  removes its member; it does not substitute another empty form.
- **Booleans** are only `true` and `false`; `0`, `1` and strings are not
  booleans.

## 8. Times

- Protocol timestamps and informational metadata use UTC in the form
  `YYYY-MM-DDTHH:MM:SS.sssZ` (as ECMAScript `Date.prototype.toISOString`).
  They are informational only.
- Values of `date`, `time` and `datetime` cells are opaque strings carried
  and compared as stored; they are never converted between time zones or
  formats.
- Equality, base and conflict decisions use content documents and object
  revisions, never local revision counters or timestamps. Two documents with
  equal canonical bytes are the same content, whatever revisions or times
  either peer recorded for them.

## 9. Three-way merge

The merge decides which changes of a **proposed** state (a device) apply to
the **confirmed** state (the server) relative to the **base**, the last state
both confirmed. It is defined over complete states (object ID → document);
an implementation MAY work incrementally but MUST produce the same result.
Vectors: `vectors/merge.json`.

### 9.1 Principle

- The merged state is the confirmed state plus every proposed change that is
  clearly compatible. A proposed change that is not is **withheld**: the
  confirmed state stays and an open case keeps the proposed alternative
  (section 9.6). Nothing is lost and nothing is decided silently.
- A side that lacks an object of the base left it unchanged (section 5.9).
- A proposed change is a difference between the proposed and the base
  document by canonical bytes. Compatible changes converge: if no case
  opens, swapping the roles of both sides gives the same merged state (up to
  the order inside multiselect values, see step 3 below).
- Timestamps, local revisions and the order in which changes were made play
  no part.

### 9.2 Objects and members

For each object with a proposed change, in the order group, inventory,
field, option, template, item, attachment and then by ID:

1. **New object** (no base): applied if the confirmed side lacks it; if both
   sides created it with equal content, nothing changes; otherwise a
   `creation` case. Withheld cells and a withheld `group_id` (section 9.3)
   are left out of it (`group_id` becomes `null`), also for this comparison.
2. **Deletion** (proposed tombstone): applied unless section 9.3 withholds it.
3. **Change of a live object**: each member, and for items each cell, merges
   on its own. With `b`, `c`, `p` the base, confirmed and proposed value
   (absent counts as a value of its own):
   - `c = p` or `p = b`: keep `c` (for multiselect cells compared as
     multisets, the confirmed bytes stay);
   - `c = b`: take `p`;
   - otherwise the member conflicts: `c` stays and a `content` case lists
     the member with its base, confirmed and proposed value.
4. `last_assigned_id` of a field never conflicts: the merged value is the
   larger of both sides, so numbers assigned on either side stay reserved.
   This also holds for a field both sides created and for one whose other
   changes are withheld.
5. `order_key` merges like any member: different objects moved on both
   sides all keep their new keys; the same object moved to different keys
   is a `content` case for that object; new objects never move others.

### 9.3 Deletions

A **dependency** of a change is what it relies on to stay valid:

| Change                            | Depends on                        |
| --------------------------------- | --------------------------------- |
| New or changed object             | the object itself and its parents |
| Changed cell (incl. removed)      | the cell's field                  |
| Cell that newly selects an option | that option                       |
| `group_id` newly naming a group   | that group                        |

Structural parents: field → inventory; option → field; item → inventory;
attachment → inventory, item and field. Groups are no structural parent.

- **Deleted on the confirmed side:** every proposed change with a dependency
  that the confirmed side deleted since the base is withheld. The case is
  rooted at the topmost structural ancestor (or the object itself) that the
  confirmed side deleted, so one decision covers a deleted inventory and all
  rows edited in it (`deletion`, `deleted_by: "confirmed"`).
- **Dependency on a withheld object:** a proposed change that depends on an
  object that is withheld itself and not live on the confirmed side is
  withheld into the same case (the options of a new field in a deleted
  inventory, for example). A device SHOULD send a new field and its options
  in one batch.
- **Deleted on the proposed side:** proposed deletions are grouped under
  their topmost deleted ancestor, together with the proposed cell changes
  that depend on a deleted field. If any confirmed change since the base
  depends on an object of the group, the whole group is withheld; the case
  lists the confirmed changes (`deletion`, `deleted_by: "proposed"`). The
  whole group is also withheld if an object the confirmed side keeps, because
  its deletion or the change concerned is withheld, still names an object of
  the group as parent, `group_id` or cell field; the case then lists these
  references of the confirmed side.
- Otherwise a deletion applies and cascades as in section 5.9: deleting a
  group detaches inventories; cells keep references to deleted options,
  unless a proposed change newly selects one.
- A change of a deleted object is never applied by the merge; only a
  resolution can restore an object.

### 9.4 Automatic numbers

After the members are merged, two live items of one `id` field must not hold
the same number. A proposed item whose number collides with another item is
withheld (a new item completely, an existing item's number cell only) in a
`number` case that names the field, the number and the items holding it.
Only a number the proposed side assigned and the merge took counts as
proposed.
Numbers that neither side changed since the base are never checked, so
historical duplicates stay valid. The merged high-water mark of a field is at
least every number a merged item got since the base, so none is assigned a
second time.

### 9.5 Integrity

A proposed change is withheld in an `integrity` case when it changes the
kind of an object (`kind-mismatch`), turns a base tombstone live
(`revived-tombstone`), or changes a member fixed at creation
(`immutable-member`: a field's `inventory_id`, `field_type` and
`max_length`; an option's `field_id`; an item's `inventory_id`; any member of
an attachment).

### 9.6 Withheld changes and files

- Proposed attachment changes (new or deleted) follow their cell: if the
  cell's change or the whole item is withheld, the attachment change is
  withheld into the same case, so the original stays referenced as a
  candidate and an attachment still referenced by the merged cell stays live.
- A merged state never references a deleted object (parent, cell field,
  group or attachment); an implementation that would produce one is wrong.
- Every case lists its withheld units as `{"object": {kind, id}, "path":
[...], "proposed": value}`; `path` is empty for a whole document,
  `["cells", field ID]` for a cell or `[member]`; `proposed` is omitted for
  an absent value. Case kinds are ordered `integrity`, `creation`,
  `deletion`, `content`, `number`, then by object or root ID. The final case
  format, case versions and resolutions are defined in section 10.
- Values that today's input rules would reject but that were historically
  valid are merged like any other value. A merged required field without a
  value stays valid, as in 1.1.0.

## 10. Open cases and resolution

Vectors: `vectors/cases.json`, `vectors/numbers.json`.

### 10.1 Stored case

The server opens every case of a merge with a new UUID `id`, `version` 1,
`status` `"open"` and `files`: the sorted SHA-256 values of every attachment
document the case holds (withheld, deleted or confirmed alternatives). Those
originals MUST stay stored while the case is open, also when no live document
references them. The other members come from the merge:

| Kind        | Members                                                                                                                                                                             |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `integrity` | `object`, `reason`, `confirmed` (document), `withheld`                                                                                                                              |
| `creation`  | `object`, `confirmed` (document), `withheld`                                                                                                                                        |
| `deletion`  | `root`, `deleted_by`, `deleted` (if `confirmed`: what the deletion removed, as base values), `confirmed` (if `proposed`: the confirmed changes that depend on the root), `withheld` |
| `content`   | `object`, `members` (`path` with `base`, `confirmed`, `proposed` values), `withheld`                                                                                                |
| `number`    | `object`, `collisions` (`field_id`, `number`, `holders`), `withheld`                                                                                                                |

Units in `deleted` and `confirmed` have the shape of withheld units with the
value in `base` or `confirmed`; `deleted` leaves out objects the base lacks. The server increments `version` on every
change of a case: when a later merge adds to it, when a confirmed change
touches an object it lists, and when it is resolved. For a `deletion` case
with `deleted_by` `proposed` it does so also when a confirmed change depends
(section 9.3) on the root or an object below it: deleting the root would now
remove something the deciding device may not have seen.

### 10.2 Resolution

A resolution names `case_id`, the `case_version` it was decided on and a
`choice`:

| Kind        | `confirmed`                                                                                           | `proposed`                                                                                                                                                          | `both` (items only)       |
| ----------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------- |
| `integrity` | keep the confirmed state                                                                              | not allowed                                                                                                                                                         | not allowed               |
| `creation`  | keep the confirmed document                                                                           | take the proposed document                                                                                                                                          | not allowed               |
| `deletion`  | keep the confirmed state (`deleted_by` `confirmed`: the deletion stays; `proposed`: the object stays) | `deleted_by` `confirmed`: restore every `deleted` unit, then apply the withheld units; `deleted_by` `proposed`: delete the root now with the effects of section 5.9 | not allowed               |
| `content`   | keep the confirmed values                                                                             | set every member to its proposed value and apply the withheld units; attachments the item's cells no longer reference are deleted                                   | add a copy (section 10.3) |
| `number`    | the holders keep the number; the proposed row gets the next number                                    | the proposed row keeps the number; every holder gets the next number                                                                                                | not allowed               |

- A choice that drops withheld units discards them; originals that only they
  referenced may be released once the case is resolved.
- The resolved case gets `status` `"resolved"`, the next `version` and
  `resolution`: `choice`, `case_version` and, where used, `numbers`,
  `new_ids` and `order_key`. The server publishes the resolved case and the
  changed documents in one transaction.
- A content resolution applies to all conflicting members of its object at
  once; there is no choice per member.

The confirmed state may have changed since the case was opened. The documents
a resolution publishes reference live objects only (section 9.6):

- Parts whose field, group, row or attachment no longer exists are left out
  and the rest applies: a cell of a deleted field, an attachment that was
  deleted in an attachment cell (also one the confirmed side had deleted
  before the case was opened; an attachment cell without entries is removed),
  a `group_id` (the confirmed group stays) and a unit of a deleted object.
- A choice other than `confirmed` is rejected with `invalid-resolution` if
  the case's object or root is deleted and the choice does not restore it, if
  its parent no longer exists, or if parts were left out and nothing of the
  alternative remains.
- `confirmed` is always possible. For a `number` case whose row can no longer
  exist it publishes the resolved case only.
- A restore (`deletion`, `deleted_by` `confirmed`) publishes a base value
  only for what is not live. Of a withheld document whose object is live
  again and has a base in `deleted`, only the members and cells that differ
  from that base are applied.

### 10.3 Keeping both rows

The confirmed row stays unchanged. A copy is added: the confirmed row with
the proposed values of all conflicting members (without the parts section
10.2 leaves out), under the UUID that the
resolution names in `new_ids` for the row, with the resolution's `order_key`
(SHOULD sort directly after the original). Every attachment in the copy's
attachment cells becomes a new attachment document with the UUID from
`new_ids`, bound to the copy, with the same metadata and original (no second
upload). Every `id` field of the inventory assigns the copy a new number
(section 10.4). Missing IDs, an ID already in use or a missing order key
reject the resolution with `invalid-resolution`.

### 10.4 Automatic numbers

Numbers are assigned when the resolution is decided, over the current
confirmed state, in the order of the field IDs and one row after another: a
field without reuse assigns its high-water mark + 1, a field with reuse the
smallest positive number no live row holds; the high-water mark advances when
the number exceeds it; a number beyond 2^53 − 1 rejects the resolution with
`number-exhausted`. A collision whose number no other live row holds any
more needs no new number.

Whatever the choice, a row it adds, restores or changes gets a new number in
an `id` field if a row that was live before the resolution holds its number,
or if any other live row does and the number is not the row's base value in
`deleted`; rows restored together thus keep numbers they shared before. These
rows follow in the order of their IDs, after the collisions of the case. No
resolution lowers `last_assigned_id`: a published field has at least its
confirmed value and the largest number of the rows the resolution publishes.

The resolution MUST carry in `numbers` (`{item ID: {field ID: number}}`)
exactly the numbers the device showed; `{}` or no member when none are
assigned. If they differ from the numbers computed at decision time (another
resolution or device took one meanwhile, a holder was deleted, or the device
sent none), nothing changes and the answer is `number-changed` with the new
proposal in `numbers`. The device shows it and resolves again with the case
version unchanged.

### 10.5 Late and stale decisions

- If the case is resolved and the resolution names the version that was
  decided: the same `choice` is answered `confirmed` (no further effect; the
  device takes the published result, including new IDs); a different choice
  is answered `superseded`. The device then keeps its alternative and
  proposes it again as a change against the current state, so a conflicting
  late decision ends in a new case instead of being lost or overwriting the
  first. Objects a superseded restore brings back are proposed on their base
  in `deleted` (or on none, section 11.5), which gives a new `deletion` case.
  An attachment the alternative had to leave out is left out of that base
  too: the late decision did not remove it. Changes the device made since it
  decided win over the alternative; a deletion that would remove one of them
  is not proposed again.
- Any other version mismatch is answered `stale-case` with the current
  version; the device reloads the case and decides again.
- A resolution naming another case is `invalid-resolution`; a choice not
  allowed for the case is `invalid-choice`.

## 11. Protocol decisions

Vectors: `vectors/protocol.json`. Every message and every answer carries
`contract`, the version it is written in. The decisions below precede any data
access. This section defines the message shapes independently of a transport;
how a profile carries them (routes, query parameters, status codes) is the
profile's choice.

An answer is either a result with `status` and the members below, or a refusal
`{"contract", "status": "error", "error": code, …details}` with a code of
section 12. Feed positions are integers (0 before the first entry) that
devices may read from answers; the cursor and snapshot identifiers that encode
them are opaque.

### 11.1 Handshake

The device sends `contracts` (supported versions), `capabilities`,
`requires` (capabilities the server must support) and `account_data`: its
binding `{id, generation}`, or `null` before the first connection. The server
answers with the same members plus `limits` (`max_batch_objects`,
`max_page_objects`, `max_message_bytes`). Decided in this order:

1. Malformed lists or capability names: `invalid-message`.
2. No common contract: `unsupported-contract` (with the server's list).
   Otherwise the highest common version is used.
3. A capability the server requires that the device lacks:
   `client-update-required` with `missing`. The device keeps working locally
   but MUST NOT apply, write or confirm server content.
4. A capability the device requires that the server lacks:
   `server-update-required` with `missing`.
5. Binding: another account data ID is `foreign-account-data`; an older
   generation on the device is `generation-changed`; a newer generation than
   the server's is `unknown-generation`. In each case the device pauses,
   protects its pending work and rejoins only through a comparison (section
   11.8).
6. Otherwise `ok` with the contract, the common capabilities, `binding`
   (`first-connection` or `bound`), the account data, the limits and
   `device`. Optional capabilities only one side knows are compatible. A first
   connection never merges automatically (section 9 applies only with a
   confirmed base).

Message: `{"contract", "contracts", "capabilities", "requires",
"account_data"}`; the decision uses `contracts`, `contract` names the version
the hello itself is written in. Answer: the result of the decision above with
`contract`. An `ok` registers the device for the current account data
generation (no operation applied yet, nothing confirmed) and carries
`device`: `{"last_sequence", "lower_bound", "position"}`, the device's state
in the current generation after the registration (the last applied sequence,
the receipt lower bound and the confirmed feed position; `0`, `0`, `0` when
new). A device that binds anew continues at `last_sequence + 1` and never
resends operations it retired. Limits:
`max_batch_objects` (objects in one batch), `max_page_objects` (objects in one
feed or snapshot page) and `max_message_bytes` (encoded size of one message).

### 11.2 Feed and cursor

The feed lists the account's confirmed changes in commit order, positions
1, 2, … within one account data generation. A cursor is opaque to devices; it
decodes to `data_id`, `generation` and `position` (0 before the first entry).
The server keeps every entry after `retained_after`. A cursor continues at
`position + 1` if it names the current data and generation and
`retained_after ≤ position ≤ head`; otherwise: `foreign-account-data`,
`generation-changed`/`unknown-generation`, `invalid-cursor` (beyond the head
or malformed) or `cursor-expired`. After `cursor-expired` or `invalid-cursor`
the device reads a complete snapshot and its pending changes keep their real
base (section 9); entries that are gone never count as deletions. After
`generation-changed` (or `foreign-account-data`, `unknown-generation`) the
device pauses and rejoins through a comparison (section 11.8).

Message: `{"contract", "cursor"}`. Answer (`status` `ok`): `objects`, the
documents of every object changed after the cursor position up to the page end
Q (cases included, as in section 11.3), each object once with its document as
of Q, ordered by the position of its last change; `cursor` and `position` name Q; `head` is the last position of
the feed. A page ends after whole commits only: a device never sees part of a
commit. It lists at most `max_page_objects` objects unless its first commit
alone changed more. An empty `objects` with `position` = `head` means the
device is up to date. A cursor that names the account data of another account
is answered exactly like one of unknown account data (`foreign-account-data`).
Cursor errors carry `head` and `retained_after` of the device's own feed.

### 11.3 Snapshots

A snapshot is read from one fixed read set and delivered in pages
`{snapshot, page (from 1), last, objects, cursor (last page only)}`. A device
uses it only when pages 1 to the last are all present: a gap or no last page
is `snapshot-incomplete`, pages of two read sets or a repeated page with other
content are `snapshot-mixed`, an object on two pages is `invalid-message`. A
read set the server no longer keeps is `snapshot-expired`. In each case the
device discards the pages and starts again; it never treats a missing object
as deleted. The server MUST NOT hold a database transaction open across
network pauses to serve pages.

Message: `{"contract"}` starts a snapshot at the current head H and returns
page 1; `{"contract", "snapshot", "page"}` returns a further page. Answer
(`status` `ok`): `snapshot`, `page`, `last` and `objects`; the last page also
carries `cursor` and `position` for H. A snapshot is the state at H: every
object that existed at H with its document at H, tombstones and cases
included, objects created later omitted. Objects are ordered by kind (group,
inventory, field, option, template, item, attachment, then cases) and then by
ID, at most `max_page_objects` per page; a page read again is identical. A
case appears as its stored document (section 10.1), whose `kind` is a case
kind; case kinds and object kinds never share a name. A read set is kept while
every feed entry after H is retained; a snapshot of another account is
answered like one of unknown account data. A page number beyond the last page
or a malformed snapshot identifier is `invalid-message`. Snapshot errors carry
`head` and `retained_after` of the device's own feed.

### 11.4 Operations and receipts

Every device operation carries `device_id`, `generation`, `sequence` and
`payload_sha256`, the content hash (section 6) of its canonical payload.
Sequences start at 1 and increase by exactly 1 per operation within a
generation. The server stores with each applied operation a receipt (payload
hash and response) in the same transaction, and keeps receipts above the
device's `lower_bound`; the bound advances only after the device confirmed it
received the responses.

The server decides before looking at any data:

| Situation                                    | Answer                                                      |
| -------------------------------------------- | ----------------------------------------------------------- |
| Receipt for the sequence, same payload hash  | `replay` with the stored response; nothing is applied again |
| Receipt for the sequence, other payload hash | `replay-mismatch`                                           |
| Sequence = last applied + 1                  | `new`: apply                                                |
| Sequence > last applied + 1                  | `sequence-gap` with `expected`                              |
| Sequence ≤ lower bound                       | `sequence-compacted`                                        |
| Other device or generation                   | `unknown-device`, `generation-changed`                      |

After any unclear outcome (timeout, lost response) the device resends the
same operation with the same sequence and payload until it gets an answer. A
replay is recognized by its receipt even if the data meanwhile returned to
its earlier value through another device; comparing today's value,
timestamps or ETags is not sufficient.

Message: `{"contract", "device_id", "generation", "sequence",
"payload_sha256", "payload"}`. `payload` has a `type`; contract 1 defines
`batch` (below) and `resolution` (section 10.2). The answer of an applied
operation is stored as its receipt and sent unchanged on every replay. An
operation refused with `invalid-message` (also for a payload whose hash does
not match), `server-update-required`, `cursor-expired`, `missing-file` or
`busy` writes nothing and consumes no sequence: the device fixes, waits or
uploads and sends the same sequence again.

### 11.5 Batches

A batch proposes changes against the device's base; the server merges it
(section 9) inside the operation. Vectors: `vectors/protocol.json`
(`bases`, `batches`).

`{"type": "batch", "base_position", "base", "changes", "requires"}`:

- `base_position` is the feed position the device's base was confirmed at
  (the `position` of its last applied feed page or snapshot).
- `base` (optional) maps object IDs to the device's base document where it
  differs from the state at `base_position`: a document, a tombstone or
  `{"kind", "id", "absent": true}` for an object the base lacks. A device that
  read a snapshot after `cursor-expired` or after a long time offline sends
  the snapshot's position together with the base it really had, so its
  changes are merged against that base.
- `changes` lists the proposed documents and tombstones, each object once.
- `requires` (optional) lists capabilities the whole batch needs.

The server checks before it reads any document: malformed members, more than
`max_batch_objects` objects in `base` and `changes` together, or a
structurally invalid document is `invalid-message`. Structural validity means
the members of section 5 with their types (strings, `null` where allowed,
lowercase UUIDs, booleans, integers, valid order keys, a lowercase SHA-256 and
a size for attachments), the kind and ID of the document, and no other field
type than those of contract 1 unless its `requires` names it; today's input
rules never apply and further members are kept. A capability in `requires`
of the batch or of a document that the server does not support is
`server-update-required` with `missing`. A `base_position` beyond the head is
`invalid-message`, one before `retained_after` is `cursor-expired` (with
`head` and `retained_after`).

The base is the state at `base_position` (for each object changed later the
document before its first later entry; objects created later are absent),
overlaid by `base`. An override for an object the server does not know, or of
another kind, is `invalid-message`. The server merges `changes` onto its
confirmed state relative to that base, publishes every object whose merged
document differs, opens every case of the merge (section 10.1) and publishes
the next version of every open case that lists a changed object, all in one
commit. `precondition-failed` is not used by batches.

Files: every live attachment that the batch makes new needs its original on
the server, and so does every original an opened case lists. If any is
missing, the batch is refused with `missing-file` and `files`, the sorted
SHA-256 values to upload; the device uploads them and sends the same operation
again. An attachment deleted through sync keeps its original until the feed
entry of its deletion is compacted. An opened case may therefore need an
original that only `base` names: the device uploads it if it still holds it,
and otherwise sends the sequence again with a batch whose `base` leaves that
attachment out.

Answer (`status` `ok`): `position` (the head after the commit), `changed`
(`kind`, `id` and new `revision` of every published object) and `cases` (`id`
and `version` of every opened or updated case). Documents arrive through the
feed.

### 11.6 Resolutions and confirmations

A resolution is an operation with the payload `{"type": "resolution",
"case_id", "case_version", "choice", "numbers", "new_ids", "order_key"}`
(section 10.2; the last three only where used). Malformed members are
`invalid-message`. An applied resolution answers `{"status": "applied"}` with
`position`, `changed` and `cases` like a batch; the changed documents and the
resolved case are one commit, the case releases its originals and every
attachment the resolution makes live holds its original. A late decision
answers `{"status": "confirmed" | "superseded", "resolution"}` with the
decision that was taken; `stale-case`, `invalid-choice`,
`invalid-resolution`, `number-changed` and `number-exhausted` are errors.
Every one of these answers is stored as the operation's receipt and consumes
its sequence. New IDs that are already used by any object or case are
`invalid-resolution`.

A device confirms with `{"contract", "cursor", "sequence"}`: the feed
position it has durably applied and the highest sequence whose answer it has
stored. Answer: `{"status": "ok", "position", "lower_bound"}`, the device's
bounds after the confirmation. Both bounds only move forward; a cursor beyond
the head is `invalid-cursor`, a sequence above the last applied one
`invalid-message`. Receipts at or below the lower bound are dropped, so a
resend of such a sequence is `sequence-compacted`.

The server keeps every feed entry after `retained_after`. It advances
`retained_after` to the lowest position confirmed by the devices that are not
revoked and confirmed within the server's retention period, and past every
entry older than that period. Objects, tombstones, cases and their originals
and receipts above a device's lower bound are never dropped with the feed; an
attachment deleted through sync releases its original once the feed entry of
its deletion is dropped. A device whose cursor fell behind reads a snapshot and
sends its real base in `base` (section 11.5).

### 11.7 Replacement of account data

A device MAY replace the confirmed state of its account by its own live
objects, after a comparison showed what the replacement discards. The
replacement starts a new account data generation, so every other device gets
`generation-changed` and rejoins with a comparison of its own. Vectors:
`vectors/protocol.json` (`replacement_pages`, `replacement_digests`,
`replacement_references`).

A replacement has an ID that the starting device chooses (a new UUID). It
belongs to that device: only it can stage, activate or query the replacement.
Every answer of this section that is not a refusal is `{"contract", "status",
"replacement_id", …}` with the replacement's state as `status` and that
state's members:

| State        | Members                                                                                                   |
| ------------ | --------------------------------------------------------------------------------------------------------- |
| `staging`    | `pages`, `objects`: the pages and documents staged so far                                                 |
| `backing-up` | none: the server accepted the replacement and backs up the account                                        |
| `activated`  | `account_data` (the new binding `{id, generation}`), `cursor` and `position` of the new generation's feed |
| `failed`     | `reason`: `backup-failed`, `precondition-failed` or `interrupted`; nothing changed                        |

**Start** `{"contract", "replacement_id", "account_data", "head"}` names the
binding `{id, generation}` and the feed head the comparison was made against.
Decided in this order:

1. Malformed members: `invalid-message`.
2. A replacement of the device with this ID: its state if `account_data` and
   `head` are the same, otherwise `invalid-message`. An ID another device of
   the account uses is `invalid-message`.
3. The account data as in the handshake (section 11.1 step 5):
   `foreign-account-data`, `generation-changed` or `unknown-generation`.
4. A replacement of the account is backing up: `busy`.
5. Another head than the current one: `precondition-failed` with `head`.
6. Otherwise the replacement starts as `staging`. An earlier replacement of
   the device that is staging or failed is dropped.

**Stage** `{"contract", "replacement_id", "page", "documents"}` stages one
page, numbered from 1, of at most `max_batch_objects` live object documents
within `max_message_bytes`. Decided in this order:

1. Malformed members, a tombstone, a structurally invalid document (as for
   batches, section 11.5) or an object twice on the page: `invalid-message`;
   a capability a document requires that the server lacks:
   `server-update-required` with `missing`.
2. A replacement the device does not have: `unknown-replacement`.
3. A replacement that is no longer staging: its state.
4. A page staged before: its state if the page holds the same documents in
   the same order, otherwise `invalid-message`.
5. An object staged on another page: `invalid-message`.
6. Otherwise the page is staged and the answer is the state `staging`.

**Activate** `{"contract", "replacement_id", "pages", "objects", "digest"}`
names the number of pages and documents staged and their `digest`: the
lowercase hexadecimal SHA-256 of the UTF-8 text formed by the content hashes
(section 6) of all staged documents ordered by object ID, each followed by a
line feed (U+000A). Decided in this order:

1. Malformed members: `invalid-message`.
2. A replacement the device does not have: `unknown-replacement`.
3. A replacement that is no longer staging: its state (an activation sent
   again).
4. Staged pages other than 1 to `pages`, another number of objects or another
   digest; a staged ID that the account holds as an object of another kind
   or as a case; or a reference of a staged document (structural parent,
   group, cell field, attachment of an attachment cell; section 9.6) to an
   object that is not staged as a live object of the expected kind:
   `invalid-message`.
5. Another account data generation or head than at the start:
   `precondition-failed` with `head`; the replacement fails
   (`precondition-failed`).
6. A staged attachment whose original the account does not hold:
   `missing-file` with `files` (sorted SHA-256 values); the device uploads
   them and activates again.
7. Another replacement of the account is backing up, or the server cannot
   back up now: `busy`.
8. Otherwise the replacement is accepted: the answer is the state
   `backing-up`.

An accepted replacement first writes a backup of the account's confirmed
state, cases and originals that the server operator can restore; if that
fails, the replacement fails (`backup-failed`). The server then activates it
in one transaction, after checking again that generation and head are those
of the start (otherwise it fails with `precondition-failed`):

- every staged document becomes its object's document; the object revision
  advances when the document changes, a new object gets revision 1;
- every other object of the account becomes a tombstone (tombstones stay)
  and every case of the account is dropped;
- the account data keeps its ID and gets the next generation with an empty
  feed (head and `retained_after` 0); cursors, operations and confirmations
  of earlier generations get `generation-changed` (sections 11.2, 11.4);
- the starting device is registered in the new generation like after a
  handshake (`last_sequence`, `lower_bound` and `position` 0);
- staged attachments hold their originals, and the replacement becomes
  `activated`.

While a replacement backs up and activates, operations and confirmations of
the account are answered `busy`; handshakes, feed and snapshot reads
continue. A replacement interrupted before its activation committed, for
example by a server stop, fails (`interrupted`) with nothing changed. Several
devices may stage at once; the first activation wins and the others fail
with `precondition-failed`.

**Status** `{"contract", "replacement_id"}`: the replacement's state, or
`unknown-replacement`. A device that lost an answer or restarted asks for the
state. A replacement that is not activated within 24 hours of its start is
dropped; an activated or failed one is kept for at least 30 days. A dropped
replacement is unknown.

After `activated` the device binds to the new account data: it reads a
snapshot of the new generation as its base, continues with sequence 1 and
never sends an operation of the earlier generation. Local changes made after
it read the state it staged are proposed against the staged documents as
their base. After `failed` or `unknown-replacement` its earlier binding is
unchanged; it compares again before it starts another replacement.

### 11.8 Rejoining

A device whose binding no longer matches the server's account data
(`generation-changed`, `foreign-account-data`, `unknown-generation`,
`unknown-device`, or a new pairing with another server or device) pauses: it
sends nothing more and keeps its pending changes with their edit bases, its
pending operations, its stored cases and the originals they protect. It never
resends an operation of the earlier binding. It resumes only after a
comparison of its local data with a complete snapshot of the current account
data that the user confirms with one of these choices:

- a union merge: a new binding at the snapshot's position on which every live
  local object is proposed without a base (section 9.2 rule 1 decides; objects
  equal on both sides are not proposed);
- a replacement of the server's data by the device's (section 11.7);
- a replacement of the device's data by the snapshot.

When one side holds no data, the new binding needs no choice. A new binding
retires the earlier binding's operations; their originals are released only
after it committed. Cases stored under the earlier binding stay with the
device as earlier conflicts: they are never sent and can only be dismissed.

## 12. Error codes

Stable codes and what the receiving peer does next. Vectors list the same
catalogue.

| Code                     | Next step                                                                                                     |
| ------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `invalid-message`        | fix: an implementation error, not retried unchanged                                                           |
| `unsupported-contract`   | update the application                                                                                        |
| `client-update-required` | update the device; local work continues                                                                       |
| `server-update-required` | update the server                                                                                             |
| `foreign-account-data`   | pause, protect pending work, rejoin through a comparison (section 11.8)                                       |
| `generation-changed`     | pause, protect pending work, rejoin through a comparison (section 11.8)                                       |
| `unknown-generation`     | pause, protect pending work, rejoin through a comparison (section 11.8)                                       |
| `invalid-cursor`         | read a complete snapshot                                                                                      |
| `cursor-expired`         | read a complete snapshot                                                                                      |
| `snapshot-incomplete`    | restart the snapshot                                                                                          |
| `snapshot-mixed`         | restart the snapshot                                                                                          |
| `snapshot-expired`       | restart the snapshot                                                                                          |
| `unknown-device`         | pause, protect pending work, rejoin through a comparison (section 11.8)                                       |
| `sequence-gap`           | resend from the expected sequence                                                                             |
| `sequence-compacted`     | fix: the device resent an operation it already confirmed                                                      |
| `replay-mismatch`        | fix: a sequence was reused for another payload                                                                |
| `stale-case`             | reload the case and decide again                                                                              |
| `invalid-choice`         | fix                                                                                                           |
| `invalid-resolution`     | fix                                                                                                           |
| `number-changed`         | show the new numbers and confirm again                                                                        |
| `number-exhausted`       | decide differently (no safe number left)                                                                      |
| `precondition-failed`    | the confirmed state changed: merge against it (section 9) or, for a replacement, compare again (section 11.7) |
| `busy`                   | retry the same request later                                                                                  |
| `missing-file`           | upload the listed originals, then resend the operation                                                        |
| `unknown-replacement`    | compare again before starting another replacement                                                             |
