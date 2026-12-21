"""Case resolution, device confirmation and feed compaction of the Sync server on SQLite and PostgreSQL."""

import http.client
import json
import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from inventory_domain.sync.canonical import content_hash
from inventory_server import accounts, devices
from inventory_server.files import add_reference
from inventory_server.store import account_transaction
from inventory_server.sync_compaction import compact_account
from inventory_server.sync_service import encode_cursor

from server_dialects import PostgresDatabase, SqliteDatabase, new_id, requires_postgresql, run, serving, snapshot
from test_server_sync import change, group, tombstone
from test_server_sync_operations import OperationFixture, attachment, batch, field, inventory, item


def resolution(case: dict, choice: str, version: int | None = None, **members) -> dict:
    return {"type": "resolution", "case_id": case["id"], "case_version": version or case["version"], "choice": choice, **members}


class ResolutionTests(OperationFixture):
    """Resolution rules of both dialects; mixed with a database class."""

    def content_case(self) -> tuple[str, dict]:
        """A group named "b" on the server and "c" on the device, from base "a"; the device's sequence 1 is used."""
        object_id = new_id()
        self.publish(group(object_id, "a"))
        self.publish(group(object_id, "b"))
        self.assertEqual(self.operation(batch(1, group(object_id, "c")), 1)[0], 200)
        (case,) = self.cases()
        return object_id, case

    def case(self, case_id: str) -> dict:
        return self.documents()[case_id]

    def test_a_content_case_is_resolved_with_the_proposed_values_and_published_with_the_resolved_case(self) -> None:
        object_id, case = self.content_case()
        status, answer, _ = self.operation(resolution(case, "proposed"), 2)
        self.assertEqual((status, answer["status"]), (200, "applied"))
        self.assertEqual(answer["changed"], [{"kind": "group", "id": object_id, "revision": 3}])
        self.assertEqual(answer["cases"], [{"id": case["id"], "version": 2}])
        resolved = self.case(case["id"])
        self.assertEqual((resolved["status"], resolved["version"], resolved["resolution"]),
                         ("resolved", 2, {"choice": "proposed", "case_version": 1}))
        self.assertEqual(self.documents()[object_id]["name"], "c")
        # Both documents are in one commit of the feed.
        with self.db.connect() as connection:
            commits = connection.execute(text(
                "SELECT DISTINCT commit_start FROM feed_entries WHERE position > :p"), {"p": answer["position"] - 2}
            ).scalars().all()
        self.assertEqual(len(commits), 1)

    def test_late_equal_and_different_decisions_and_stale_versions(self) -> None:
        object_id, case = self.content_case()
        other = self.second_device()
        self.assertEqual(self.operation(resolution(case, "confirmed"), 1, other)[1]["status"], "applied")
        before = snapshot(self.db)
        # The overtaken device decided on the same version: equal choice confirmed, other choice superseded.
        status, answer, _ = self.operation(resolution(case, "proposed"), 2)
        self.assertEqual((status, answer), (200, {
            "contract": 1, "status": "superseded", "resolution": {"choice": "confirmed", "case_version": 1},
        }))
        status, answer, _ = self.operation(resolution(case, "confirmed"), 3)
        self.assertEqual((status, answer["status"]), (200, "confirmed"))
        status, answer, _ = self.operation(resolution(case, "confirmed", version=2), 4)
        self.assertEqual((status, answer), (409, {"contract": 1, "status": "error", "error": "stale-case", "case_version": 2}))
        status, answer, _ = self.operation(resolution({"id": new_id(), "version": 1}, "confirmed"), 5)
        self.assertEqual((status, answer["error"]), (400, "invalid-resolution"))
        status, answer, _ = self.operation({"type": "resolution", "case_id": case["id"]}, 6)
        self.assertEqual((status, answer["error"]), (400, "invalid-message"))
        # Decisions without effect are stored as receipts; a malformed one consumes no sequence.
        self.assertEqual(self.sequence(), (5, 5))
        self.assertEqual(self.documents()[object_id]["name"], "b")
        self.assertEqual(
            {table: rows for table, rows in snapshot(self.db)["rows"].items() if table not in ("sync_devices", "sync_receipts")},
            {table: rows for table, rows in before["rows"].items() if table not in ("sync_devices", "sync_receipts")},
        )

    def test_a_stale_version_of_an_open_case_is_refused_with_the_current_version(self) -> None:
        object_id, case = self.content_case()
        # A change of another object leaves the case; one of its object gives it the next version.
        self.assertEqual(self.operation(batch(self.head(), group(new_id())), 2)[0], 200)
        current = self.case(case["id"])
        self.assertEqual(current["version"], 1)
        self.assertEqual(self.operation(batch(self.head(), group(object_id, "device")), 3)[0], 200)
        current = self.case(case["id"])
        self.assertEqual(current["version"], 2)
        status, answer, _ = self.operation(resolution(case, "proposed"), 4)
        self.assertEqual((status, answer["error"], answer["case_version"]), (409, "stale-case", 2))
        self.assertEqual(self.operation(resolution(current, "proposed"), 5)[1]["status"], "applied")

    def test_a_lost_resolution_answer_is_replayed_after_another_device_undid_the_result(self) -> None:
        object_id, case = self.content_case()
        payload = resolution(case, "proposed")
        status, _, first = self.operation(payload, 2)
        self.assertEqual(status, 200)
        other = self.second_device()
        self.assertEqual(self.operation(batch(self.head(), group(object_id, "b")), 1, other)[0], 200)
        before = snapshot(self.db)
        status, _, again = self.operation(payload, 2)
        self.assertEqual((status, again), (200, first))
        self.assertEqual(snapshot(self.db), before)
        self.assertEqual(self.documents()[object_id]["name"], "b")

    def test_keeping_both_rows_copies_the_row_and_its_attachments_without_a_second_upload(self) -> None:
        inv, text_field, file_field, number, x, a1 = (new_id() for _ in range(6))
        sha = "c" * 64
        self.publish_file(sha)
        self.publish(inventory(inv), field(text_field, inv), field(file_field, inv, "attachment", "b"),
                     field(number, inv, "id", "c", last=1), item(x, inv, {text_field: "a", number: 1}))
        base_position = self.head()
        self.publish(item(x, inv, {text_field: "b", number: 1}))
        payload = batch(base_position, item(x, inv, {text_field: "c", number: 1, file_field: [a1]}),
                        attachment(a1, inv, file_field, x, sha))
        self.assertEqual(self.operation(payload, 1)[0], 200)
        (case,) = self.cases()
        self.assertEqual(case["kind"], "content")
        copy, a2 = new_id(), new_id()
        new_ids = {x: copy, a1: a2}
        for sequence, (name, members) in enumerate((
            ("ID in use", {"new_ids": {x: a1, a1: a2}, "order_key": "b"}),
            ("duplicate new IDs", {"new_ids": {x: a2, a1: a2}, "order_key": "b"}),
            ("invalid order key", {"new_ids": new_ids, "order_key": "b0"}),
            ("no order key", {"new_ids": new_ids}),
        ), start=2):
            with self.subTest(name):
                status, answer, _ = self.operation(resolution(case, "both", **members), sequence)
                self.assertEqual((status, answer["error"]), (400, "invalid-resolution"))
        status, answer, _ = self.operation(resolution(case, "both", new_ids=new_ids, order_key="b"), 6)
        self.assertEqual((status, answer["error"], answer["numbers"]), (409, "number-changed", {copy: {number: 2}}))
        status, answer, _ = self.operation(resolution(case, "both", new_ids=new_ids, order_key="b", numbers={copy: {number: 2}}), 7)
        self.assertEqual((status, answer["status"]), (200, "applied"))
        documents = self.documents()
        self.assertEqual(documents[x]["cells"], {text_field: "b", number: 1, file_field: [a1]})
        self.assertEqual(documents[copy]["cells"], {text_field: "c", number: 2, file_field: [a2]})
        self.assertEqual((documents[a2]["item_id"], documents[a2]["sha256"]), (copy, sha))
        self.assertEqual(documents[number]["last_assigned_id"], 2)
        self.assertEqual(self.references(), sorted([(sha, "attachment", a1), (sha, "attachment", a2)]))

    def test_a_confirmed_deletion_is_undone_by_restoring_what_it_removed(self) -> None:
        inv, text_field, file_field, x, a1 = (new_id() for _ in range(5))
        sha = "d" * 64
        self.publish_file(sha)
        self.publish(inventory(inv), field(text_field, inv), field(file_field, inv, "attachment", "b"), item(x, inv, {text_field: "old"}))
        base_position = self.head()
        self.publish(*(tombstone(kind, object_id) for kind, object_id in (
            ("inventory", inv), ("field", text_field), ("field", file_field), ("item", x),
        )))
        self.operation(batch(base_position, item(x, inv, {text_field: "new", file_field: [a1]}),
                             attachment(a1, inv, file_field, x, sha)), 1)
        (case,) = self.cases()
        self.assertEqual(self.references(), [(sha, "case", case["id"])])
        status, answer, _ = self.operation(resolution(case, "proposed"), 2)
        self.assertEqual((status, answer["status"]), (200, "applied"))
        documents = self.documents()
        self.assertEqual(documents[inv]["name"], "Inv")
        self.assertEqual(documents[x]["cells"], {text_field: "new", file_field: [a1]})
        self.assertEqual(documents[a1]["sha256"], sha)
        # The case releases its hold; the restored attachment holds the original instead.
        self.assertEqual(self.references(), [(sha, "attachment", a1)])

    def test_a_proposed_deletion_is_applied_with_its_cascade(self) -> None:
        inv, text_field, x = new_id(), new_id(), new_id()
        self.publish(inventory(inv), field(text_field, inv), item(x, inv, {text_field: "old"}))
        base_position = self.head()
        self.publish(item(x, inv, {text_field: "edited on the server"}))
        self.operation(batch(base_position, tombstone("inventory", inv), tombstone("field", text_field), tombstone("item", x)), 1)
        (case,) = self.cases()
        self.assertEqual((case["kind"], case["deleted_by"]), ("deletion", "proposed"))
        self.assertEqual(self.documents()[x]["cells"], {text_field: "edited on the server"})
        self.assertEqual(self.operation(resolution(case, "proposed"), 2)[1]["status"], "applied")
        documents = self.documents()
        self.assertEqual([documents[key] for key in (inv, text_field, x)],
                         [tombstone("inventory", inv), tombstone("field", text_field), tombstone("item", x)])

    def test_a_number_case_assigns_the_next_number_after_the_device_saw_it(self) -> None:
        inv, number, holder, other, mine = (new_id() for _ in range(5))
        self.publish(inventory(inv), field(number, inv, "id", last=5), item(holder, inv, {number: 5}))
        base_position = self.head()
        self.publish(field(number, inv, "id", last=6), item(other, inv, {number: 6}, "b"))
        self.operation(batch(base_position, field(number, inv, "id", last=6), item(mine, inv, {number: 6}, "c")), 1)
        (case,) = self.cases()
        status, answer, _ = self.operation(resolution(case, "proposed"), 2)
        self.assertEqual((status, answer["error"], answer["numbers"]), (409, "number-changed", {other: {number: 7}}))
        status, answer, _ = self.operation(resolution(case, "proposed", numbers={other: {number: 7}}), 3)
        self.assertEqual((status, answer["status"]), (200, "applied"))
        documents = self.documents()
        self.assertEqual((documents[mine]["cells"], documents[other]["cells"], documents[number]["last_assigned_id"]),
                         ({number: 6}, {number: 7}, 7))

    def test_creation_and_integrity_cases_offer_their_allowed_choices(self) -> None:
        created, inv, text_field = new_id(), new_id(), new_id()
        self.publish(inventory(inv), field(text_field, inv))
        base_position = self.head()
        self.publish(group(created, "server"))
        changed_type = {**field(text_field, inv), "field_type": "number"}
        self.operation(batch(base_position, group(created, "device"), changed_type), 1)
        cases = {case["kind"]: case for case in self.cases()}
        self.assertEqual(set(cases), {"creation", "integrity"})
        status, answer, _ = self.operation(resolution(cases["integrity"], "proposed"), 2)
        self.assertEqual((status, answer["error"]), (400, "invalid-choice"))
        self.assertEqual(self.operation(resolution(cases["integrity"], "confirmed"), 3)[1]["status"], "applied")
        self.assertEqual(self.operation(resolution(cases["creation"], "proposed"), 4)[1]["status"], "applied")
        self.assertEqual(self.documents()[created]["name"], "device")
        self.assertEqual(self.documents()[text_field]["field_type"], "text")
        self.assertEqual(self.sequence(), (4, 4))

    # Confirmation.

    def confirm(self, position: int, sequence: int, device: dict | None = None, cursor: str | None = None) -> tuple[int, dict]:
        message = {"contract": 1, "cursor": cursor or encode_cursor(self.data_id, 1, position), "sequence": sequence}
        return self.answer("POST", "/api/v1/sync/confirm", message, bearer=(device or self.device)["credential"])

    def test_confirmation_advances_both_bounds_monotonically_and_drops_confirmed_receipts(self) -> None:
        object_id = new_id()
        self.publish(group(object_id, "a"))
        for sequence in (1, 2, 3):
            self.assertEqual(self.operation(batch(self.head(), group(object_id, f"v{sequence}")), sequence)[0], 200)
        status, answer = self.confirm(3, 2)
        self.assertEqual((status, answer), (200, {"contract": 1, "status": "ok", "position": 3, "lower_bound": 2}))
        self.assertEqual(self.sequence(), (3, 1))
        self.assertEqual(self.confirm(1, 1)[1]["position"], 3)
        self.assertEqual(self.confirm(1, 1)[1]["lower_bound"], 2)
        for name, call, expected in (
            ("beyond the head", lambda: self.confirm(9, 3), (410, "invalid-cursor")),
            ("sequence not applied", lambda: self.confirm(4, 4), (400, "invalid-message")),
            ("malformed cursor", lambda: self.confirm(0, 1, cursor="x"), (410, "invalid-cursor")),
            ("other data", lambda: self.confirm(0, 1, cursor=encode_cursor(new_id(), 1, 1)), (410, "foreign-account-data")),
            ("unregistered device", lambda: self.confirm(1, 0, self.pair(self.home.id)), (410, "unknown-device")),
        ):
            with self.subTest(name):
                status, answer = call()
                self.assertEqual((status, answer["error"]), expected)
        # A confirmed operation is no longer replayed.
        status, answer, _ = self.operation(batch(1, group(object_id, "v2")), 2)
        self.assertEqual((status, answer["error"]), (400, "sequence-compacted"))
        with self.db.connect() as connection:
            row = connection.execute(text("SELECT confirmed_position, lower_bound, confirmed_at FROM sync_devices")).one()
        self.assertEqual(row[:2], (3, 2))
        self.assertIsNotNone(row[2])
        # A device that binds anew learns where it stands and continues after its last sequence.
        status, answer = self.answer("POST", "/api/v1/sync/hello", {
            "contract": 1, "contracts": [1], "capabilities": [], "requires": [], "account_data": None,
        })
        self.assertEqual((status, answer["device"]), (200, {"last_sequence": 3, "lower_bound": 2, "position": 3}))

    # Compaction.

    def test_compaction_keeps_what_devices_still_need_and_drops_the_rest_after_retention(self) -> None:
        inv, file_field, x, kept, gone, object_id = (new_id() for _ in range(6))
        sha = "e" * 64
        self.publish_file(sha)
        self.publish(inventory(inv), field(file_field, inv, "attachment"), item(x, inv, {file_field: [kept, gone]}),
                     attachment(kept, inv, file_field, x, sha), attachment(gone, inv, file_field, x, sha))   # 1–5
        with account_transaction(self.db, self.home.id, 1) as transaction:
            for attachment_id in (kept, gone):
                add_reference(transaction.connection, self.home.id, sha, "attachment", attachment_id)
        self.publish(item(x, inv, {file_field: [kept]}), tombstone("attachment", gone))                       # 6–7
        self.publish(group(object_id, "a"))                                                                    # 8
        self.operation(batch(8, group(object_id, "device")), 1)                                                # 9
        self.publish(group(object_id, "server"))                                                               # 10
        self.operation(batch(9, group(object_id, "conflict")), 2)                                              # 11: case
        (case,) = self.cases()
        other = self.second_device()
        self.operation(batch(11, group(new_id())), 1, other)                                                   # 12
        self.assertEqual((self.confirm(5, 0)[0], self.confirm(11, 0, other)[0]), (200, 200))
        now = datetime.now(UTC)
        self.assertEqual(compact_account(self.db, self.home.id, 90, now), 5)
        with self.db.connect() as connection:
            positions = connection.execute(text("SELECT position FROM feed_entries ORDER BY position")).scalars().all()
        self.assertEqual(positions, list(range(6, 13)))
        # The deleted attachment's deletion entry is still kept, and so is its reference.
        self.assertIn((sha, "attachment", gone), self.references())
        status, answer = self.answer("GET", f"/api/v1/sync/feed?contract=1&cursor={encode_cursor(self.data_id, 1, 4)}")
        self.assertEqual((status, answer["error"], answer["head"], answer["retained_after"]), (410, "cursor-expired", 12, 5))
        # A revoked device holds nothing and its receipts go.
        devices.revoke(self.db, self.home.id, self.device["id"])
        self.assertEqual(compact_account(self.db, self.home.id, 90, now), 11)
        self.assertNotIn((sha, "attachment", gone), self.references())
        with self.db.connect() as connection:
            receipts = connection.execute(text("SELECT device_id, sequence FROM sync_receipts ORDER BY device_id")).all()
        self.assertEqual([tuple(row) for row in receipts], [(other["id"], 1)])
        # After the retention period nothing holds entries, but objects, cases and their originals stay.
        self.assertEqual(compact_account(self.db, self.home.id, 90, now + timedelta(days=91)), 12)
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM feed_entries")).scalar_one(), 0)
        documents = self.documents()
        self.assertEqual(documents[gone], tombstone("attachment", gone))
        self.assertEqual(documents[case["id"]]["status"], "open")
        self.assertIn((sha, "attachment", kept), self.references())
        self.assertEqual(self.sequence(other), (1, 1))
        # A snapshot still delivers the complete state.
        pages, result = self.snapshot()
        self.assertEqual((result["status"], len(result["objects"])), ("complete", len(documents)))

    def test_entries_older_than_the_retention_period_go_even_for_a_device_that_confirmed_less(self) -> None:
        for _ in range(3):
            self.publish(group(new_id()))
        self.assertEqual(self.confirm(1, 0)[0], 200)
        later = datetime.now(UTC) + timedelta(days=2)
        confirmed_at = (later - timedelta(hours=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        run(self.db, "UPDATE sync_devices SET confirmed_at = :t", t=confirmed_at)
        # The device confirmed within one day of ``later``, but every entry is older than one day.
        self.assertEqual(compact_account(self.db, self.home.id, 1, later), 3)
        self.assertEqual(compact_account(self.db, self.home.id, 90, later), 3)


class SqliteResolutionTests(ResolutionTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresResolutionTests(ResolutionTests, PostgresDatabase, unittest.TestCase):
    pass


class RestartTests:
    """Operations across a server restart against real Uvicorn processes; mixed with a database class."""

    def test_receipts_sequences_cases_and_late_decisions_survive_a_restart(self) -> None:
        self.setUpDatabase()
        environment = self.environment()

        def call(port: int, path: str, body: dict, credential: str) -> tuple[int, bytes]:
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                client.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {credential}"})
                answer = client.getresponse()
                return answer.status, answer.read()
            finally:
                client.close()

        def operation(sequence: int, payload: dict, device: str | None = None) -> dict:
            return {"contract": 1, "device_id": device or device_id, "generation": 1, "sequence": sequence,
                    "payload_sha256": content_hash(payload), "payload": payload}

        with serving("sync", self.root, environment) as readiness:
            engine = self.engine()
            home = accounts.bootstrap(engine, "home")
            credential = devices.redeem(engine, devices.create_pairing_code(engine, home.id).code, "A").credential
            device_id = credential.split(".")[0]
            other = devices.redeem(engine, devices.create_pairing_code(engine, home.id).code, "B").credential
            other_id = other.split(".")[0]
            hello = {"contract": 1, "contracts": [1], "capabilities": [], "requires": [], "account_data": None}
            self.assertEqual(call(readiness["port"], "/api/v1/sync/hello", hello, credential)[0], 200)
            self.assertEqual(call(readiness["port"], "/api/v1/sync/hello", hello, other)[0], 200)
            object_id = new_id()
            with account_transaction(engine, home.id, 1) as transaction:
                transaction.publish([change(group(object_id, "a"))])
            with account_transaction(engine, home.id, 1) as transaction:
                transaction.publish([change(group(object_id, "b"))])
            first = operation(1, batch(1, group(object_id, "c")))
            status, answer = call(readiness["port"], "/api/v1/sync/operations", first, credential)
            self.assertEqual(status, 200)
        with serving("sync", self.root, environment) as readiness:
            # The lost answer of sequence 1 is replayed by the restarted server; the case is still open.
            self.assertEqual(call(readiness["port"], "/api/v1/sync/operations", first, credential), (200, answer))
            case_id = json.loads(answer)["cases"][0]["id"]
            decided = operation(2, {"type": "resolution", "case_id": case_id, "case_version": 1, "choice": "proposed"})
            status, applied = call(readiness["port"], "/api/v1/sync/operations", decided, credential)
            self.assertEqual((status, json.loads(applied)["status"]), (200, "applied"))
            # Device B undoes the result while A's answer is lost; A's resend replays the stored answer.
            undo = operation(1, batch(json.loads(applied)["position"], group(object_id, "b")), other_id)
            self.assertEqual(call(readiness["port"], "/api/v1/sync/operations", undo, other)[0], 200)
            self.assertEqual(call(readiness["port"], "/api/v1/sync/operations", decided, credential), (200, applied))
            # B's decision on the same case version was overtaken by A's.
            late = {"type": "resolution", "case_id": case_id, "case_version": 1, "choice": "confirmed"}
            status, body = call(readiness["port"], "/api/v1/sync/operations", operation(2, late, other_id), other)
            self.assertEqual((status, json.loads(body)["status"], json.loads(body)["resolution"]["choice"]),
                             (200, "superseded", "proposed"))
            with engine.connect() as connection:
                names = [json.loads(document)["name"] for document in connection.execute(
                    text("SELECT document FROM objects WHERE kind = 'group'")).scalars()]
            self.assertEqual(names, ["b"])
            gap = operation(4, batch(1))
            status, body = call(readiness["port"], "/api/v1/sync/operations", gap, credential)
            self.assertEqual((status, json.loads(body)["expected"]), (409, 3))


class SqliteRestartTests(RestartTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresRestartTests(RestartTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
