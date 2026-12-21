"""Sync handshake, feed and snapshots of the Sync server on SQLite and PostgreSQL."""

import json
import unittest

from sqlalchemy import text

from inventory_domain.sync.canonical import canonical_text
from inventory_domain.sync.protocol import assemble_snapshot
from inventory_server import accounts, devices, sync_service
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.database import prepare_database
from inventory_server.http import SYNC_BODY_LIMIT
from inventory_server.store import ObjectChange, account_transaction
from inventory_server.sync_service import encode_cursor

from asgi import request
from server_dialects import PostgresDatabase, SqliteDatabase, new_id, requires_postgresql, run


def group(object_id: str, name: str = "g") -> dict:
    return {"kind": "group", "id": object_id, "name": name}


def tombstone(kind: str, object_id: str) -> dict:
    return {"kind": kind, "id": object_id, "deleted": True}


def change(document: dict) -> ObjectChange:
    kind = document["kind"] if document["kind"] in sync_service.KIND_RANK else "case"
    return ObjectChange(kind, document)


class SyncFixture:
    """An account with one paired device and the sync API; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home")
        self.app = create_app("sync", (), Access(self.db))
        self.device = self.pair(self.home.id)
        with self.db.connect() as connection:
            self.data_id = connection.execute(
                text("SELECT data_id FROM account_data WHERE account_id = :a"), {"a": self.home.id}
            ).scalar_one()

    def pair(self, account_id: str) -> dict:
        paired = devices.redeem(self.db, devices.create_pairing_code(self.db, account_id).code, "Laptop")
        return {"id": paired.device.id, "credential": paired.credential}

    def call(self, method: str, path: str, body: object = None, bearer: str | None = None, raw: bytes | None = None,
             ) -> tuple[int, dict, bytes]:
        headers = {"authorization": f"Bearer {bearer or self.device['credential']}"}
        if raw is None and body is not None:
            raw = json.dumps(body).encode()
        status, response_headers, content = request(self.app, method, path, headers=headers, body=raw)
        return status, response_headers, content

    def answer(self, method: str, path: str, body: object = None, **options) -> tuple[int, dict]:
        status, _, content = self.call(method, path, body, **options)
        return status, json.loads(content)

    def hello(self, account_data: object = None, device: dict | None = None, **members) -> tuple[int, dict]:
        message = {"contract": 1, "contracts": [1], "capabilities": [], "requires": [], "account_data": account_data, **members}
        return self.answer("POST", "/api/v1/sync/hello", message, bearer=(device or self.device)["credential"])

    def publish(self, *documents: dict, account: str | None = None) -> None:
        with account_transaction(self.db, account or self.home.id, 1) as transaction:
            transaction.publish([change(document) for document in documents])

    def registered(self) -> list[tuple]:
        with self.db.connect() as connection:
            return [tuple(row) for row in connection.execute(text(
                "SELECT device_id, generation, last_sequence, lower_bound, confirmed_position, confirmed_at FROM sync_devices"
            ))]

    def state(self) -> dict[str, str]:
        """The confirmed state now: object ID to canonical document text."""
        with self.db.connect() as connection:
            return dict(connection.execute(
                text("SELECT id, document FROM objects WHERE account_id = :a"), {"a": self.home.id}
            ).all())

    def snapshot(self, max_objects: int = 1000) -> tuple[list[dict], dict]:
        """Read a complete snapshot page by page through the service; return the pages and the assembled result."""
        pages = [json.loads(sync_service.snapshot_page(self.db, self.home.id, None, 1, max_objects).body())]
        while not pages[-1]["last"]:
            answer = sync_service.snapshot_page(self.db, self.home.id, pages[0]["snapshot"], len(pages) + 1, max_objects)
            pages.append(json.loads(answer.body()))
        return pages, assemble_snapshot(pages)

    def feed(self, cursor: str, max_objects: int = 1000) -> dict:
        return json.loads(sync_service.feed_page(self.db, self.home.id, cursor, max_objects).body())


class SyncTests(SyncFixture):
    """Sync rules of both dialects; mixed with a database class."""

    # Handshake.

    def test_a_first_connection_registers_the_device_once_and_announces_the_limits(self) -> None:
        status, answer = self.hello()
        self.assertEqual((status, answer), (200, {
            "contract": 1, "status": "ok", "capabilities": [], "binding": "first-connection",
            "account_data": {"id": self.data_id, "generation": 1},
            "limits": {"max_batch_objects": 500, "max_page_objects": 1000, "max_message_bytes": SYNC_BODY_LIMIT},
            "device": {"last_sequence": 0, "lower_bound": 0, "position": 0},
        }))
        self.assertEqual(SYNC_BODY_LIMIT, 16 * 1024 * 1024)
        self.assertEqual(self.registered(), [(self.device["id"], 1, 0, 0, 0, None)])
        status, answer = self.hello({"id": self.data_id, "generation": 1})
        self.assertEqual((status, answer["binding"]), (200, "bound"))
        self.assertEqual(len(self.registered()), 1)

    def test_handshake_refusals_name_their_code_and_register_nothing(self) -> None:
        for name, message, expected in (
            ("no common contract", {"contracts": [2]}, (400, {"error": "unsupported-contract", "contracts": [1]})),
            ("malformed capability", {"capabilities": ["Bad"]}, (400, {"error": "invalid-message"})),
            ("server lacks a capability", {"requires": ["x.y"]}, (400, {"error": "server-update-required", "missing": ["x.y"]})),
            ("foreign data", {"account_data": {"id": new_id(), "generation": 1}}, (410, {"error": "foreign-account-data"})),
            ("newer generation", {"account_data": {"id": self.data_id, "generation": 2}},
             (410, {"error": "unknown-generation", "generation": 1})),
            ("missing contract", {"contract": None}, (400, {"error": "invalid-message"})),
            ("boolean contract", {"contract": True}, (400, {"error": "invalid-message"})),
        ):
            with self.subTest(name):
                status, answer = self.hello(**{"account_data": None, **message})
                self.assertEqual((status, answer), (expected[0], {"contract": 1, "status": "error", **expected[1]}))
        for name, raw in (
            ("not json", b"{"), ("duplicate member", b'{"contract":1,"contract":1}'), ("NaN", b'{"contract":NaN}'),
            ("too deep", b'{"contract":1,"x":' + b"[" * 64 + b"]" * 64 + b"}"), ("array", b"[1]"),
        ):
            with self.subTest(name):
                status, _, content = self.call("POST", "/api/v1/sync/hello", raw=raw)
                self.assertEqual((status, json.loads(content)), (400, {"contract": 1, "status": "error", "error": "invalid-message"}))
        self.assertEqual(self.registered(), [])

    def test_an_older_device_generation_must_read_a_new_snapshot(self) -> None:
        run(self.db, "UPDATE account_data SET generation = 2")
        status, answer = self.hello({"id": self.data_id, "generation": 1})
        self.assertEqual((status, answer["error"], answer["generation"]), (410, "generation-changed", 2))
        self.assertEqual(self.hello()[0], 200)
        self.assertEqual([row[1] for row in self.registered()], [2])

    def test_sync_routes_need_a_valid_device_and_accept_messages_up_to_the_announced_size(self) -> None:
        status, body = self.answer("POST", "/api/v1/sync/hello", {"contract": 1}, bearer=f"{new_id()}.{'a' * 43}")
        self.assertEqual((status, body["detail"]["code"]), (401, "not_authenticated"))
        devices.revoke(self.db, self.home.id, self.device["id"])
        self.assertEqual(self.answer("GET", "/api/v1/sync/snapshot?contract=1")[0], 401)
        self.device = self.pair(self.home.id)
        padding = "x" * (200 * 1024)
        status, answer = self.hello(padding=padding)
        self.assertEqual((status, answer["status"]), (200, "ok"))
        message = json.dumps({"contract": 1, "padding": "x" * SYNC_BODY_LIMIT}).encode()
        status, _, content = self.call("POST", "/api/v1/sync/hello", raw=message)
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (413, "body_too_large"))
        # Other API bodies keep their smaller limit.
        status, _, _ = self.call("POST", "/api/v1/uploads", raw=b"{" + b" " * (65 * 1024) + b"}")
        self.assertEqual(status, 413)

    def test_body_less_requests_name_a_supported_contract(self) -> None:
        for path, expected in (
            ("/api/v1/sync/feed?cursor=x", (400, "invalid-message")),
            ("/api/v1/sync/feed?contract=2&cursor=x", (400, "unsupported-contract")),
            ("/api/v1/sync/snapshot?contract=one", (400, "invalid-message")),
            ("/api/v1/sync/snapshot?contract=1&page=0", (400, "invalid-message")),
            ("/api/v1/sync/snapshot?contract=1&page=2", (400, "invalid-message")),
            ("/api/v1/sync/snapshot?contract=1&snapshot=xyz&page=1", (400, "invalid-message")),
        ):
            with self.subTest(path):
                status, answer = self.answer("GET", path)
                self.assertEqual((status, answer["error"], answer["contract"]), (*expected, 1))

    # Feed.

    def test_feed_pages_hold_whole_commits_with_each_object_once_as_of_the_page_end(self) -> None:
        a, b, c, d, e, f = (new_id() for _ in range(6))
        self.publish(group(a, "a1"), group(b, "b1"))                      # positions 1–2
        self.publish(group(c, "c1"), group(d, "d1"), group(a, "a2"))      # 3–5
        self.publish(group(a, "a3"))                                      # 6
        self.publish(tombstone("group", d), group(e, "e1"), group(f, "f1"))  # 7–9
        start = encode_cursor(self.data_id, 1, 0)
        first = self.feed(start, max_objects=3)
        # The second commit would make four objects: the page ends after the first commit.
        self.assertEqual((first["position"], first["head"]), (2, 9))
        self.assertEqual(first["objects"], [group(a, "a1"), group(b, "b1")])
        second = self.feed(first["cursor"], max_objects=3)
        self.assertEqual(second["position"], 6)
        self.assertEqual(second["objects"], [group(c, "c1"), group(d, "d1"), group(a, "a3")])
        third = self.feed(second["cursor"], max_objects=3)
        self.assertEqual((third["position"], third["objects"]), (9, [tombstone("group", d), group(e, "e1"), group(f, "f1")]))
        end = self.feed(third["cursor"], max_objects=3)
        self.assertEqual((end["position"], end["objects"], end["cursor"]), (9, [], third["cursor"]))
        # A commit larger than the page limit is never split.
        whole = self.feed(start, max_objects=1)
        self.assertEqual((whole["position"], len(whole["objects"])), (2, 2))
        # The default limit delivers everything at once, each object as of the page end.
        everything = self.feed(start)
        self.assertEqual(everything["position"], 9)
        self.assertEqual(everything["objects"], [
            group(b, "b1"), group(c, "c1"), group(a, "a3"), tombstone("group", d), group(e, "e1"), group(f, "f1"),
        ])

    def test_feed_documents_are_sent_byte_exactly_as_stored(self) -> None:
        document = {"kind": "group", "id": new_id(), "name": "\u00e9", "future": {"z": 1e21, "a": 0.5, "s": "\ud800"}}
        self.publish(document)
        status, _, content = self.call("GET", f"/api/v1/sync/feed?contract=1&cursor={encode_cursor(self.data_id, 1, 0)}")
        self.assertEqual(status, 200)
        self.assertIn(canonical_text(document).encode(), content)
        self.assertIn(b'"future":{"a":0.5,"s":"\\ud800","z":1e+21}', content)

    def test_cursor_errors_carry_the_feed_bounds(self) -> None:
        for _ in range(3):
            self.publish(group(new_id()))
        run(self.db, "UPDATE account_data SET retained_after = 2")
        bounds = {"head": 3, "retained_after": 2}
        for name, cursor, expected in (
            ("expired", encode_cursor(self.data_id, 1, 1), (410, {"error": "cursor-expired"})),
            ("beyond the head", encode_cursor(self.data_id, 1, 4), (410, {"error": "invalid-cursor"})),
            ("malformed", "c1-not-a-cursor", (410, {"error": "invalid-cursor"})),
            ("snapshot id", sync_service._snapshot_id(self.data_id, 1, 2), (410, {"error": "invalid-cursor"})),
            ("missing", None, (410, {"error": "invalid-cursor"})),
            ("other data", encode_cursor(new_id(), 1, 2), (410, {"error": "foreign-account-data"})),
            ("newer generation", encode_cursor(self.data_id, 2, 2), (410, {"error": "unknown-generation", "generation": 1})),
        ):
            with self.subTest(name):
                query = "" if cursor is None else f"&cursor={cursor}"
                status, answer = self.answer("GET", f"/api/v1/sync/feed?contract=1{query}")
                self.assertEqual((status, answer), (expected[0], {"contract": 1, "status": "error", **expected[1], **bounds}))
        status, answer = self.answer("GET", f"/api/v1/sync/feed?contract=1&cursor={encode_cursor(self.data_id, 1, 2)}")
        self.assertEqual((status, answer["position"], len(answer["objects"])), (200, 3, 1))
        run(self.db, "UPDATE account_data SET generation = 2")
        status, answer = self.answer("GET", f"/api/v1/sync/feed?contract=1&cursor={encode_cursor(self.data_id, 1, 2)}")
        self.assertEqual((status, answer["error"], answer["generation"]), (410, "generation-changed", 2))

    # Snapshots.

    def test_a_snapshot_is_the_state_at_its_head_while_writes_continue_between_pages(self) -> None:
        ids = sorted(new_id() for _ in range(7))
        inventory, deleted, case_id = new_id(), new_id(), new_id()
        case = {"id": case_id, "version": 1, "status": "open", "kind": "content", "files": []}
        self.publish(*(group(object_id, f"n{index}") for index, object_id in enumerate(ids)))
        self.publish({"kind": "inventory", "id": inventory, "name": "i", "description": None, "group_id": ids[0]},
                     group(deleted), case)
        self.publish(tombstone("group", deleted))
        at_head = self.state()
        first = json.loads(sync_service.snapshot_page(self.db, self.home.id, None, 1, 3).body())
        self.assertEqual((first["page"], first["last"]), (1, False))
        # Groups in ID order come first, then the inventory, then the case.
        self.assertEqual([doc["id"] for doc in first["objects"]], sorted([*ids, deleted])[:3])
        # Changes after page 1: edits (twice), a creation, a deletion, a revived tombstone and a new case version.
        late = new_id()
        self.publish(group(ids[5], "changed"), group(late))
        self.publish(group(ids[5], "again"), tombstone("group", ids[6]), group(deleted, "back"))
        self.publish({**case, "version": 2, "status": "resolved"})
        pages = [first]
        while not pages[-1]["last"]:
            answer = sync_service.snapshot_page(self.db, self.home.id, first["snapshot"], len(pages) + 1, 3)
            pages.append(json.loads(answer.body()))
        self.assertEqual(len(pages), 4)
        result = assemble_snapshot(pages)
        self.assertEqual(result["status"], "complete")
        self.assertEqual({key: canonical_text(doc) for key, doc in result["objects"].items()}, at_head)
        self.assertEqual([doc["id"] for doc in pages[-1]["objects"]], [case_id])
        self.assertEqual((pages[-1]["position"], pages[-1]["cursor"]), (11, encode_cursor(self.data_id, 1, 11)))
        # A page read again is identical, and the feed continues after the snapshot's head.
        again = json.loads(sync_service.snapshot_page(self.db, self.home.id, first["snapshot"], 2, 3).body())
        self.assertEqual(again, pages[1])
        continued = self.feed(result["cursor"])
        self.assertEqual({doc["id"] for doc in continued["objects"]}, {ids[5], ids[6], late, deleted, case_id})

    def test_an_empty_account_has_one_snapshot_page_and_the_api_serves_snapshots(self) -> None:
        status, page = self.answer("GET", "/api/v1/sync/snapshot?contract=1")
        self.assertEqual((status, page), (200, {
            "contract": 1, "status": "ok", "snapshot": page["snapshot"], "page": 1, "last": True, "objects": [],
            "cursor": encode_cursor(self.data_id, 1, 0), "position": 0,
        }))
        self.publish(group(new_id()))
        status, again = self.answer("GET", f"/api/v1/sync/snapshot?contract=1&snapshot={page['snapshot']}&page=1")
        self.assertEqual((status, again["objects"], again["position"]), (200, [], 0))
        status, now = self.answer("GET", "/api/v1/sync/snapshot?contract=1")
        self.assertEqual((status, len(now["objects"]), now["position"]), (200, 1, 1))

    def test_an_expired_or_foreign_read_set_is_refused_with_the_feed_bounds(self) -> None:
        for _ in range(3):
            self.publish(group(new_id()))
        first = json.loads(sync_service.snapshot_page(self.db, self.home.id, None, 1, 2).body())
        self.publish(group(new_id()))
        run(self.db, "UPDATE account_data SET retained_after = 4")
        for name, snapshot, expected in (
            ("expired", first["snapshot"], {"error": "snapshot-expired"}),
            ("beyond the head", sync_service._snapshot_id(self.data_id, 1, 9), {"error": "invalid-message"}),
            ("other data", sync_service._snapshot_id(new_id(), 1, 4), {"error": "foreign-account-data"}),
            ("newer generation", sync_service._snapshot_id(self.data_id, 2, 4), {"error": "unknown-generation", "generation": 1}),
        ):
            with self.subTest(name):
                status, answer = self.answer("GET", f"/api/v1/sync/snapshot?contract=1&snapshot={snapshot}&page=2")
                self.assertEqual(status, 400 if name == "beyond the head" else 410)
                self.assertEqual(answer, {"contract": 1, "status": "error", **expected, "head": 4, "retained_after": 4})

    def test_status_lists_the_feed_bounds_and_registered_devices(self) -> None:
        self.hello()
        self.publish(group(new_id()))
        status = sync_service.sync_status(self.db, self.home.id)
        self.assertEqual((status.generation, status.head, status.retained_after, status.open_cases), (1, 1, 0, 0))
        self.assertEqual(
            [(d.device_id, d.name, d.revoked, d.confirmed_position, d.last_sequence, d.lower_bound, d.confirmed_at)
             for d in status.devices],
            [(self.device["id"], "Laptop", False, 0, 0, 0, None)],
        )


class SqliteSyncTests(SyncTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresSyncTests(SyncTests, PostgresDatabase, unittest.TestCase):
    def test_another_accounts_cursor_or_snapshot_is_answered_like_an_unknown_one(self) -> None:
        other = accounts.create_account(self.db, "other")
        self.publish(group(new_id()), account=other.id)
        self.publish(group(new_id()))
        with self.db.connect() as connection:
            other_data = connection.execute(
                text("SELECT data_id FROM account_data WHERE account_id = :a"), {"a": other.id}
            ).scalar_one()
        for route, foreign, unknown in (
            ("feed?contract=1&cursor=", encode_cursor(other_data, 1, 1), encode_cursor(new_id(), 1, 1)),
            ("snapshot?contract=1&page=1&snapshot=", sync_service._snapshot_id(other_data, 1, 1),
             sync_service._snapshot_id(new_id(), 1, 1)),
        ):
            with self.subTest(route):
                answers = [self.call("GET", f"/api/v1/sync/{route}{token}") for token in (foreign, unknown)]
                self.assertEqual(answers[0][0::2], answers[1][0::2])
                self.assertEqual(json.loads(answers[0][2])["error"], "foreign-account-data")
        # The other account's own device reads its own feed only.
        device = self.pair(other.id)
        status, page = self.answer("GET", "/api/v1/sync/snapshot?contract=1", bearer=device["credential"])
        self.assertEqual((status, len(page["objects"]), page["cursor"]), (200, 1, encode_cursor(other_data, 1, 1)))


if __name__ == "__main__":
    unittest.main()
