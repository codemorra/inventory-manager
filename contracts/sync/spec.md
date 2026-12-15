# Inventory sync contract

Contract version **1** (draft until 1.2.0 is released).

This document is the normative, language-neutral contract between inventory
sync servers (profiles Sync and Full) and their devices (the Local profile and
later clients). It defines what is synchronized, how content is encoded and
compared, and which identities exist. Transport, storage schema and
credentials are not part of it. The key words MUST, MUST NOT, SHOULD and MAY
are used as in RFC 2119.

Part 1 (sections 1–8) defines scope, identities, capabilities, the content
projection and canonical bytes. Comparison and merge rules, open cases and the
protocol cases (handshake, cursor, snapshots, retries, errors) follow in later
parts of this draft. The test vectors in `vectors/` are part of the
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
recognized. Deleting a parent deletes its dependants with it (inventory:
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
