"""Device operations of the Sync server (receipts, batches, cases, file claims) on SQLite and PostgreSQL."""

import asyncio
import http.client
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import text

from inventory_domain.sync.canonical import canonical_text, content_hash, parse_message
from inventory_domain.sync.merge import merge
from inventory_domain.sync.projection import KINDS
from inventory_server import accounts, devices, sync_operations
from inventory_server.devices import DeviceRevoked
from inventory_server.http import SYNC_BODY_LIMIT
from inventory_server.store import account_transaction

from asgi import response
from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, new_id, requires_postgresql, run, serving, snapshot, STAMP
from test_server_sync import SyncFixture, change, group, tombstone


def inventory(object_id: str, name: str = "Inv") -> dict:
    return {"kind": "inventory", "id": object_id, "name": name, "description": None, "group_id": None}


def field(object_id: str, inventory_id: str, field_type: str = "text", order_key: str = "a", last: int = 0) -> dict:
    return {
        "kind": "field", "id": object_id, "inventory_id": inventory_id, "name": f"F{order_key}", "field_type": field_type,
        "max_length": None, "is_required": False, "is_sortable": True, "reuse_deleted_ids": False, "last_assigned_id": last,
        "order_key": order_key,
    }


def item(object_id: str, inventory_id: str, cells: dict, order_key: str = "a") -> dict:
    return {"kind": "item", "id": object_id, "inventory_id": inventory_id, "order_key": order_key, "cells": cells}


def attachment(object_id: str, inventory_id: str, field_id: str, item_id: str, sha256: str) -> dict:
    return {
        "kind": "attachment", "id": object_id, "inventory_id": inventory_id, "field_id": field_id, "item_id": item_id,
        "filename": "a.pdf", "media_type": "application/pdf", "byte_size": 3, "sha256": sha256,
    }


def batch(base_position: int, *changes: dict, base: dict | None = None, **members) -> dict:
    payload = {"type": "batch", "base_position": base_position, "changes": list(changes), **members}
    if base is not None:
        payload["base"] = base
    return payload


class OperationFixture(SyncFixture):
    """A registered device that sends operations; mixed with a database class."""

    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.hello()[0], 200)

    def operation(self, payload: dict, sequence: int, device: dict | None = None, **envelope) -> tuple[int, dict, bytes]:
        device = device or self.device
        message = {
            "contract": 1, "device_id": device["id"], "generation": 1, "sequence": sequence,
            "payload_sha256": content_hash(payload), "payload": payload, **envelope,
        }
        status, _, content = self.call("POST", "/api/v1/sync/operations", message, bearer=device["credential"])
        return status, json.loads(content), content

    def head(self) -> int:
        with self.db.connect() as connection:
            return connection.execute(text("SELECT feed_head FROM account_data")).scalar_one()

    def documents(self) -> dict[str, dict]:
        return {key: parse_message(value) for key, value in self.state().items()}

    def cases(self) -> list[dict]:
        return [doc for doc in self.documents().values() if doc["kind"] in ("integrity", "creation", "deletion", "content", "number")]

    def references(self) -> list[tuple[str, str, str]]:
        with self.db.connect() as connection:
            return sorted(tuple(row) for row in connection.execute(text(
                "SELECT i.sha256, r.holder_kind, r.holder_id FROM file_references r "
                "JOIN file_instances i ON i.account_id = r.account_id AND i.id = r.instance_id"
            )))

    def sequence(self, device: dict | None = None) -> tuple[int, int]:
        with self.db.connect() as connection:
            last = connection.execute(
                text("SELECT last_sequence FROM sync_devices WHERE device_id = :d"), {"d": (device or self.device)["id"]}
            ).scalar_one()
            receipts = connection.execute(
                text("SELECT count(*) FROM sync_receipts WHERE device_id = :d"), {"d": (device or self.device)["id"]}
            ).scalar_one()
        return last, receipts

    def publish_file(self, sha256: str) -> None:
        run(self.db, "INSERT INTO file_instances VALUES (:a, :i, :s, 3, 'published', :n)", a=self.home.id, i=new_id(), s=sha256, n=STAMP)

    def second_device(self) -> dict:
        device = self.pair(self.home.id)
        self.assertEqual(self.hello(device=device)[0], 200)
        return device


class OperationTests(OperationFixture):
    """Operation rules of both dialects; mixed with a database class."""

    # Receipts.

    def test_a_lost_response_is_replayed_from_its_receipt_after_another_device_reverted_the_value(self) -> None:
        object_id = new_id()
        self.publish(group(object_id, "a"))
        payload = batch(1, group(object_id, "b"))
        status, first, raw = self.operation(payload, 1)
        self.assertEqual((status, first), (200, {
            "contract": 1, "status": "ok", "position": 2, "changed": [{"kind": "group", "id": object_id, "revision": 2}],
            "cases": [],
        }))
        other = self.second_device()
        self.assertEqual(self.operation(batch(2, group(object_id, "a")), 1, other)[0], 200)
        before = snapshot(self.db)
        # The device lost the first response and resends: the receipt answers, the reverted value stays.
        status, _, again = self.operation(payload, 1)
        self.assertEqual((status, again), (200, raw))
        self.assertEqual(snapshot(self.db), before)
        self.assertEqual(self.documents()[object_id]["name"], "a")
        for name, sent, expected in (
            ("other payload", (batch(1, group(object_id, "c")), 1), (400, "replay-mismatch")),
            ("gap", (batch(3, group(object_id, "c")), 3), (409, "sequence-gap")),
            ("other device", (batch(3, group(object_id, "c")), 2, None), (410, "unknown-device")),
            ("other generation", (batch(3, group(object_id, "c")), 2, None), (410, "generation-changed")),
        ):
            with self.subTest(name):
                envelope = {"device_id": other["id"]} if name == "other device" else {"generation": 2} if name == "other generation" else {}
                status, answer, _ = self.operation(*sent[:2], **envelope)
                self.assertEqual((status, answer["error"]), expected)
                if name == "gap":
                    self.assertEqual(answer["expected"], 2)
                self.assertEqual(snapshot(self.db), before)
        self.assertEqual(self.sequence(), (1, 1))

    def test_refused_operations_write_nothing_and_consume_no_sequence(self) -> None:
        object_id = new_id()
        self.publish(group(object_id, "a"), group(new_id()))
        run(self.db, "UPDATE account_data SET retained_after = 1")
        before = snapshot(self.db)
        rating = {**field(new_id(), new_id()), "field_type": "rating", "requires": ["field-type.rating"]}
        for name, payload, envelope, expected in (
            ("wrong payload hash", batch(2, group(object_id, "b")), {"payload_sha256": "0" * 64}, (400, {"error": "invalid-message"})),
            ("invalid document", batch(2, {**group(object_id), "name": 1}), {}, (400, {"error": "invalid-message"})),
            ("unknown type", {"type": "resolution"}, {}, (400, {"error": "invalid-message"})),
            ("too many objects", batch(2, *(group(new_id()) for _ in range(501))), {}, (400, {"error": "invalid-message"})),
            ("unsupported capability", batch(2, rating), {},
             (400, {"error": "server-update-required", "missing": ["field-type.rating"]})),
            ("expired base", batch(0, group(object_id, "b")), {}, (410, {"error": "cursor-expired", "head": 2, "retained_after": 1})),
            ("override of an unknown object", batch(2, group(object_id, "b"), base={(x := new_id()): group(x)}), {},
             (400, {"error": "invalid-message"})),
            ("override of another kind", batch(2, group(object_id, "b"), base={object_id: inventory(object_id)}), {},
             (400, {"error": "invalid-message"})),
            ("unsupported contract", batch(2), {"contract": 2}, (400, {"error": "unsupported-contract", "contracts": [1]})),
        ):
            with self.subTest(name):
                status, answer, _ = self.operation(payload, 1, **envelope)
                self.assertEqual((status, answer), (expected[0], {"contract": 1, "status": "error", **expected[1]}))
                self.assertEqual(snapshot(self.db), before)
        status, answer, _ = self.operation(batch(2, group(object_id, "b")), 1)
        self.assertEqual((status, answer["position"]), (200, 3))
        self.assertEqual(self.sequence(), (1, 1))

    def test_an_operation_needs_the_registered_device_of_the_current_generation(self) -> None:
        unregistered = self.pair(self.home.id)
        status, answer, _ = self.operation(batch(0), 1, unregistered)
        self.assertEqual((status, answer["error"]), (410, "unknown-device"))
        run(self.db, "UPDATE account_data SET generation = 2")
        status, answer, _ = self.operation(batch(0), 1)
        self.assertEqual((status, answer["error"], answer["generation"]), (410, "generation-changed", 2))
        status, answer, _ = self.operation(batch(0), 1, generation=2)
        self.assertEqual((status, answer["error"]), (410, "unknown-device"))

    def test_a_revocation_or_lock_before_the_commit_refuses_the_operation(self) -> None:
        device = devices.authenticate(self.db, f"Bearer {self.device['credential']}")
        before = snapshot(self.db)
        message = {"device_id": device.id, "generation": 1, "sequence": 1}
        payload = batch(0, group(new_id()))
        message |= {"payload": payload, "payload_sha256": content_hash(payload)}
        accounts.lock_account(self.db, self.home.id)
        with self.assertRaises(DeviceRevoked):
            sync_operations.operate(self.db, device, message)
        accounts.unlock_account(self.db, self.home.id)
        devices.revoke(self.db, self.home.id, device.id)
        with self.assertRaises(DeviceRevoked):
            sync_operations.operate(self.db, device, message)
        self.assertEqual(
            {table: rows for table, rows in snapshot(self.db)["rows"].items() if table not in ("devices", "account_profiles")},
            {table: rows for table, rows in before["rows"].items() if table not in ("devices", "account_profiles")},
        )
        self.assertEqual(self.operation(payload, 1)[0], 401)

    def test_a_message_over_the_announced_size_is_refused_before_it_is_read(self) -> None:
        payload = batch(0, {**group(new_id()), "padding": "x" * SYNC_BODY_LIMIT})
        status, _, content = self.call("POST", "/api/v1/sync/operations", raw=json.dumps({"contract": 1, "payload": payload}).encode())
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (413, "body_too_large"))
        self.assertEqual(self.sequence(), (0, 0))

    def test_no_database_lock_is_held_while_a_message_body_is_still_arriving(self) -> None:
        payload = batch(0, group(new_id()))
        message = json.dumps({
            "contract": 1, "device_id": self.device["id"], "generation": 1, "sequence": 1,
            "payload_sha256": content_hash(payload), "payload": payload,
        }).encode()
        writer = self.engine()

        def write() -> None:
            with account_transaction(writer, self.home.id, 1) as transaction:
                transaction.publish([change(group(new_id()))])

        async def scenario() -> list[dict]:
            sent: list[dict] = []
            half, rest, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
            chunks = [
                {"type": "http.request", "body": message[:20], "more_body": True},
                {"type": "http.request", "body": message[20:], "more_body": False},
            ]

            async def receive() -> dict:
                if chunks:
                    if len(chunks) == 1:
                        half.set()
                        await rest.wait()
                    return chunks.pop(0)
                await finished.wait()
                return {"type": "http.disconnect"}

            async def send(item: dict) -> None:
                sent.append(item)
                if item["type"] == "http.response.body" and not item.get("more_body", False):
                    finished.set()

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": "/api/v1/sync/operations", "raw_path": b"/api/v1/sync/operations", "query_string": b"",
                "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 41000),
                "headers": [(b"host", b"127.0.0.1:41000"), (b"content-length", str(len(message)).encode()),
                            (b"authorization", f"Bearer {self.device['credential']}".encode())],
            }
            task = asyncio.create_task(self.app(scope, receive, send))
            await half.wait()
            # While the rest of the body is outstanding another writer commits at once.
            await asyncio.wait_for(asyncio.to_thread(write), timeout=5)
            rest.set()
            await task
            return sent

        status, _, content = response(asyncio.run(scenario()))
        self.assertEqual((status, json.loads(content)["position"]), (200, 2))

    # Batches.

    def test_a_batch_on_an_older_base_merges_like_the_complete_state_merge(self) -> None:
        inv, text_field, x, y = new_id(), new_id(), new_id(), new_id()
        self.publish(inventory(inv), field(text_field, inv), item(x, inv, {text_field: "x"}), item(y, inv, {text_field: "y"}, "b"))
        at_base = self.documents()
        base_position = self.head()
        self.publish(item(x, inv, {text_field: "server"}), item(z := new_id(), inv, {}, "c"))
        self.publish(tombstone("item", y))
        self.publish(group(g := new_id(), "late"))
        confirmed = self.documents()
        proposed = [
            item(x, inv, {text_field: "device"}), item(y, inv, {text_field: "edited"}, "b"), item(w := new_id(), inv, {}, "d"),
            group(g, "late"),
        ]
        expected = merge(at_base, confirmed, {doc["id"]: doc for doc in proposed})
        status, answer, _ = self.operation(batch(base_position, *proposed), 1)
        self.assertEqual(status, 200)
        after = self.documents()
        self.assertEqual(
            {key: canonical_text(doc) for key, doc in after.items() if doc["kind"] in KINDS},
            {key: canonical_text(doc) for key, doc in expected.documents.items()},
        )
        opened = sorted(self.cases(), key=lambda case: case["kind"])
        self.assertEqual(
            [{key: value for key, value in case.items() if key not in ("id", "version", "status", "files")} for case in opened],
            sorted(expected.cases, key=lambda case: case["kind"]),
        )
        self.assertEqual([case["kind"] for case in opened], ["content", "deletion"])
        self.assertEqual([(entry["id"], entry["revision"]) for entry in answer["changed"]], [(w, 1)])
        self.assertEqual(sorted(entry["id"] for entry in answer["cases"]), sorted(case["id"] for case in opened))
        self.assertIn(z, after)

    def test_after_an_expired_cursor_base_overrides_restore_the_devices_base(self) -> None:
        object_id = new_id()
        self.publish(group(object_id, "a"))
        self.publish(group(object_id, "b"), group(created := new_id(), "new"))
        run(self.db, "UPDATE account_data SET retained_after = 2")
        status, answer, _ = self.operation(batch(1, group(object_id, "c")), 1)
        self.assertEqual((status, answer["error"]), (410, "cursor-expired"))
        # The device read a snapshot at 3; its own base still names "a" and lacks the new group.
        payload = batch(3, group(object_id, "c"), group(created, "mine"),
                        base={object_id: group(object_id, "a"), created: {"kind": "group", "id": created, "absent": True}})
        status, answer, _ = self.operation(payload, 1)
        self.assertEqual((status, answer["changed"]), (200, []))
        cases = sorted(self.cases(), key=lambda case: case["kind"])
        self.assertEqual([case["kind"] for case in cases], ["content", "creation"])
        self.assertEqual(cases[0]["members"], [{"path": ["name"], "base": "a", "confirmed": "b", "proposed": "c"}])
        self.assertEqual(self.documents()[object_id]["name"], "b")

    def test_a_child_edited_offline_under_a_deleted_parent_opens_one_deletion_case_holding_its_files(self) -> None:
        inv, text_field, file_field, x, new_file = new_id(), new_id(), new_id(), new_id(), new_id()
        sha = "a" * 64
        self.publish_file(sha)
        self.publish(inventory(inv), field(text_field, inv), field(file_field, inv, "attachment", "b"), item(x, inv, {text_field: "old"}))
        base_position = self.head()
        self.publish(*(tombstone(kind, object_id) for kind, object_id in (
            ("inventory", inv), ("field", text_field), ("field", file_field), ("item", x),
        )))
        before = self.state()
        status, answer, _ = self.operation(batch(
            base_position, item(x, inv, {text_field: "new", file_field: [new_file]}), attachment(new_file, inv, file_field, x, sha),
        ), 1)
        self.assertEqual((status, answer["changed"], len(answer["cases"])), (200, [], 1))
        (case,) = self.cases()
        self.assertEqual((case["kind"], case["root"], case["deleted_by"], case["files"]), (
            "deletion", {"kind": "inventory", "id": inv}, "confirmed", [sha],
        ))
        self.assertEqual({key: value for key, value in self.state().items() if key != case["id"]}, before)
        self.assertEqual(self.references(), [(sha, "case", case["id"])])

    def test_a_colliding_automatic_number_opens_a_number_case(self) -> None:
        inv, number, holder, other = new_id(), new_id(), new_id(), new_id()
        self.publish(inventory(inv), field(number, inv, "id", last=5), item(holder, inv, {number: 5}))
        base_position = self.head()
        self.publish(field(number, inv, "id", last=6), item(other, inv, {number: 6}, "b"))
        mine = new_id()
        status, answer, _ = self.operation(batch(base_position, field(number, inv, "id", last=6), item(mine, inv, {number: 6}, "c")), 1)
        self.assertEqual(status, 200)
        (case,) = self.cases()
        self.assertEqual((case["kind"], case["collisions"]), ("number", [{"field_id": number, "number": 6, "holders": [other]}]))
        self.assertNotIn(mine, self.documents())
        self.assertEqual(answer["cases"], [{"id": case["id"], "version": 1}])

    def test_attachments_hold_their_originals_and_a_missing_original_refuses_the_whole_batch(self) -> None:
        inv, file_field, x, first, second = new_id(), new_id(), new_id(), new_id(), new_id()
        sha = "b" * 64
        self.publish(inventory(inv), field(file_field, inv, "attachment"), item(x, inv, {}))
        base_position = self.head()
        payload = batch(base_position, item(x, inv, {file_field: [first]}), attachment(first, inv, file_field, x, sha))
        before = snapshot(self.db)
        status, answer, _ = self.operation(payload, 1)
        self.assertEqual((status, answer), (409, {"contract": 1, "status": "error", "error": "missing-file", "files": [sha]}))
        self.assertEqual(snapshot(self.db), before)
        self.assertEqual(self.sequence(), (0, 0))
        # After the upload the same operation is sent again and applies.
        self.publish_file(sha)
        status, answer, _ = self.operation(payload, 1)
        self.assertEqual((status, [entry["id"] for entry in answer["changed"]]), (200, [x, first]))
        self.assertEqual(self.references(), [(sha, "attachment", first)])
        # The same original bound twice, then one binding deleted: both references stay until compaction.
        position = answer["position"]
        self.assertEqual(self.operation(batch(
            position, item(x, inv, {file_field: [first, second]}), attachment(second, inv, file_field, x, sha),
        ), 2)[0], 200)
        status, answer, _ = self.operation(batch(position + 2, item(x, inv, {file_field: [first]}), tombstone("attachment", second)), 3)
        self.assertEqual(status, 200)
        self.assertEqual(self.documents()[second], tombstone("attachment", second))
        self.assertEqual(self.references(), sorted([(sha, "attachment", first), (sha, "attachment", second)]))

    def test_an_open_case_gets_its_next_version_when_a_confirmed_change_touches_its_object(self) -> None:
        object_id, other = new_id(), new_id()
        self.publish(group(object_id, "a"), group(other, "o"))
        self.publish(group(object_id, "b"))
        status, answer, _ = self.operation(batch(1, group(object_id, "c")), 1)
        (opened,) = answer["cases"]
        self.assertEqual(opened["version"], 1)
        status, answer, _ = self.operation(batch(answer["position"], group(other, "o2")), 2)
        self.assertEqual(answer["cases"], [])
        status, answer, _ = self.operation(batch(answer["position"], group(object_id, "d")), 3)
        self.assertEqual(status, 200)
        self.assertEqual(answer["cases"], [{"id": opened["id"], "version": 2}])
        (case,) = self.cases()
        self.assertEqual((case["id"], case["version"], case["status"]), (opened["id"], 2, "open"))

    def test_a_change_under_a_kept_deletion_gives_its_case_the_next_version(self) -> None:
        inv, other_inv, name, note, row, home = (new_id() for _ in range(6))
        documents = [
            group(home, "Home"), inventory(inv), inventory(other_inv), field(name, inv), field(note, inv, order_key="b"),
            item(row, inv, {name: "x"}),
        ]
        self.publish(*documents)
        head = self.head()
        self.publish(inventory(inv, "Renamed"), item(row, inv, {name: "x", note: "seen"}), {**inventory(other_inv), "group_id": home})
        status, answer, _ = self.operation(batch(
            head, tombstone("group", home), tombstone("inventory", inv), tombstone("field", name), tombstone("field", note), tombstone("item", row),
        ), 1)
        self.assertEqual((status, {case["version"] for case in answer["cases"]}), (200, {1}))
        roots = {case["id"]: case["root"]["id"] for case in self.cases()}
        self.assertEqual(sorted(roots.values()), sorted([home, inv]))
        added, outside = new_id(), new_id()
        for sequence, (document, touched) in enumerate((
            (item(added, inv, {name: "new"}), inv),  # A new row the device did not see when it deleted.
            (item(added, inv, {name: "newer"}), inv),
            (item(outside, other_inv, {}), None),
            ({**inventory(new_id()), "group_id": home}, home),
        ), 2):
            with self.subTest(document=document):
                before = {case["id"]: case["version"] for case in self.cases()}
                status, answer, _ = self.operation(batch(self.head(), document), sequence)
                self.assertEqual(status, 200, answer)
                self.assertEqual([(roots[case["id"]], case["version"] - before[case["id"]]) for case in answer["cases"]],
                                 [] if touched is None else [(touched, 1)])

    def test_two_clients_sending_concurrently_both_apply_and_conflict_in_exactly_one_case(self) -> None:
        inv, first_field, second_field = new_id(), new_id(), new_id()
        items = [new_id() for _ in range(4)]
        self.publish(inventory(inv), field(first_field, inv), field(second_field, inv, order_key="b"),
                     *(item(object_id, inv, {}, f"{index + 1}") for index, object_id in enumerate(items)))
        base_position = self.head()
        other = self.second_device()
        clients = [
            (devices.authenticate(engine, f"Bearer {device['credential']}"), engine, cell, value)
            for device, engine, cell, value in (
                (self.device, self.engine(), first_field, "A"), (other, self.engine(), second_field, "B"),
            )
        ]
        barrier = Barrier(2)

        def send(client) -> list[str]:
            device, engine, cell, value = client
            barrier.wait()
            outcomes = []
            for sequence, object_id in enumerate(items, start=1):
                cells = {cell: value}
                if object_id == items[-1]:
                    cells[first_field] = value  # Both clients set this cell: one of them conflicts.
                payload = batch(base_position, item(object_id, inv, cells, f"{items.index(object_id) + 1}"))
                message = {"device_id": device.id, "generation": 1, "sequence": sequence, "payload": payload,
                           "payload_sha256": content_hash(payload)}
                outcomes.append(sync_operations.operate(engine, device, message).members["status"])
            return outcomes

        with ThreadPoolExecutor(2) as threads:
            results = list(threads.map(send, clients))
        self.assertEqual(results, [["ok"] * 4, ["ok"] * 4])
        documents = self.documents()
        for object_id in items[:-1]:
            self.assertEqual(documents[object_id]["cells"], {first_field: "A", second_field: "B"})
        self.assertEqual(documents[items[-1]]["cells"][second_field], "B")
        (case,) = self.cases()
        self.assertEqual((case["kind"], case["object"]["id"]), ("content", items[-1]))
        with self.db.connect() as connection:
            positions = connection.execute(text("SELECT position FROM feed_entries ORDER BY position")).scalars().all()
        self.assertEqual(positions, list(range(1, self.head() + 1)))
        self.assertEqual((self.sequence(), self.sequence(other)), ((4, 4), (4, 4)))


class SqliteOperationTests(OperationTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresOperationTests(OperationTests, PostgresDatabase, unittest.TestCase):
    pass


class RealServerTests:
    """Two devices against a real Uvicorn server on loopback; mixed with a database class."""

    def test_two_devices_merge_concurrently_through_a_running_server(self) -> None:
        self.setUpDatabase()
        environment = self.environment()

        def command(*arguments: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
                cwd=PYTHON, capture_output=True, text=True, timeout=60, env={**os.environ, **environment},
            )

        def call(port: int, path: str, body: dict, credential: str) -> tuple[int, dict]:
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                client.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {credential}"})
                answer = client.getresponse()
                return answer.status, json.load(answer)
            finally:
                client.close()

        with serving("sync", self.root, environment) as readiness:
            port = readiness["port"]
            self.assertEqual(command("bootstrap", "home").returncode, 0)
            engine = self.engine()
            home = accounts.find_account(engine, "home")
            credentials = [devices.redeem(engine, devices.create_pairing_code(engine, home.id).code, name).credential
                           for name in ("A", "B")]
            hello = {"contract": 1, "contracts": [1], "capabilities": [], "requires": [], "account_data": None}
            for credential in credentials:
                self.assertEqual(call(port, "/api/v1/sync/hello", hello, credential)[0], 200)
            inv, cell, rows = new_id(), new_id(), [new_id() for _ in range(6)]
            with account_transaction(engine, home.id, 1) as transaction:
                transaction.publish([change(doc) for doc in (
                    inventory(inv), field(cell, inv), *(item(row, inv, {}, f"{index + 1}") for index, row in enumerate(rows)),
                )])
            barrier = Barrier(2)

            def send(index: int) -> list[int]:
                credential = credentials[index]
                device_id = credential.split(".")[0]
                barrier.wait()
                statuses = []
                for sequence, row in enumerate(rows[index::2], start=1):
                    payload = batch(8, item(row, inv, {cell: f"device {index}"}, f"{rows.index(row) + 1}"))
                    message = {"contract": 1, "device_id": device_id, "generation": 1, "sequence": sequence,
                               "payload_sha256": content_hash(payload), "payload": payload}
                    statuses.append(call(port, "/api/v1/sync/operations", message, credential)[0])
                return statuses

            with ThreadPoolExecutor(2) as threads:
                self.assertEqual(list(threads.map(send, range(2))), [[200] * 3, [200] * 3])
            # One device deletes the inventory while the other still edits a row in it.
            deleted = batch(14, tombstone("inventory", inv), tombstone("field", cell),
                            *(tombstone("item", row) for row in rows))
            device_a = credentials[0].split(".")[0]
            message = {"contract": 1, "device_id": device_a, "generation": 1, "sequence": 4,
                       "payload_sha256": content_hash(deleted), "payload": deleted}
            self.assertEqual(call(port, "/api/v1/sync/operations", message, credentials[0])[0], 200)
            edit = batch(14, item(rows[1], inv, {cell: "late"}, "2"))
            message = {"contract": 1, "device_id": credentials[1].split(".")[0], "generation": 1, "sequence": 4,
                       "payload_sha256": content_hash(edit), "payload": edit}
            status, answer = call(port, "/api/v1/sync/operations", message, credentials[1])
            self.assertEqual((status, answer["changed"], len(answer["cases"])), (200, [], 1))
            with engine.connect() as connection:
                kinds = connection.execute(text("SELECT kind, count(*) FROM objects GROUP BY kind ORDER BY kind")).all()
            self.assertEqual([tuple(row) for row in kinds], [("case", 1), ("field", 1), ("inventory", 1), ("item", 6)])


class SqliteRealServerTests(RealServerTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresRealServerTests(RealServerTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
