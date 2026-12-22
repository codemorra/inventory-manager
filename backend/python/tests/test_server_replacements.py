"""Replacement of account data by a device (sync contract section 11.7) on SQLite and PostgreSQL."""

import hashlib
import io
import json
import threading
import unittest
from datetime import datetime, timedelta

from sqlalchemy import text

from inventory_domain.sync.canonical import content_hash, parse_message
from inventory_domain.sync.protocol import replacement_digest
from inventory_server import backups, commands, replacements as replacement_module, sync_service
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.files import add_reference
from inventory_server.replacements import Replacements
from inventory_server.database import write_connection

from server_dialects import PostgresDatabase, SqliteDatabase, new_id, requires_postgresql, run, snapshot, STAMP
from test_server_sync import group, tombstone
from test_server_sync_operations import OperationFixture, attachment, batch, field, inventory, item

REPLACEMENT_TABLES = ("replacements", "replacement_pages", "replacement_documents")


def without_replacements(state: dict) -> dict:
    """A database snapshot without the replacement tables, which every request may write."""
    return {**state, "rows": {table: rows for table, rows in state["rows"].items() if table not in REPLACEMENT_TABLES}}


class ReplacementFixture(OperationFixture):
    """An account with a registered device, the sync API with the replacement service; mixed with a database class."""

    reserve = 0

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(setattr, replacement_module, "stage_hook", None)
        self.service = Replacements(self.db, self.paths, self.root / "backups", self.reserve)
        self.addCleanup(self.service.join)
        self.app = create_app("sync", (), Access(self.db, replacements=self.service))

    def send(self, path: str, message: dict, device: dict | None = None) -> tuple[int, dict, dict]:
        status, headers, content = self.call("POST", f"/api/v1/sync/replacements{path}", {"contract": 1, **message},
                                             bearer=(device or self.device)["credential"])
        return status, json.loads(content), headers

    def start(self, replacement_id: str, head: int | None = None, generation: int = 1, device: dict | None = None,
              data_id: str | None = None) -> tuple[int, dict]:
        message = {
            "replacement_id": replacement_id, "account_data": {"id": data_id or self.data_id, "generation": generation},
            "head": self.head() if head is None else head,
        }
        return self.send("", message, device)[:2]

    def stage(self, replacement_id: str, page: int, documents: list[dict], device: dict | None = None) -> tuple[int, dict]:
        return self.send("/stage", {"replacement_id": replacement_id, "page": page, "documents": documents}, device)[:2]

    def activate(self, replacement_id: str, documents: list[dict], pages: int, device: dict | None = None,
                 changes: dict | None = None) -> tuple[int, dict, dict]:
        message = {
            "replacement_id": replacement_id, "pages": pages, "objects": len(documents),
            "digest": replacement_digest(documents), **(changes or {}),
        }
        return self.send("/activate", message, device)

    def status(self, replacement_id: str, device: dict | None = None) -> tuple[int, dict]:
        status, _, content = self.call(
            "GET", f"/api/v1/sync/replacements?contract=1&replacement_id={replacement_id}",
            bearer=(device or self.device)["credential"],
        )
        return status, json.loads(content)

    def replace(self, documents: list[dict], page_size: int = 500, device: dict | None = None) -> tuple[str, dict]:
        """Start, stage and activate a replacement by ``documents``; return its ID and the activation answer."""
        replacement_id = new_id()
        self.assertEqual(self.start(replacement_id, device=device)[0], 200)
        pages = [documents[start:start + page_size] for start in range(0, len(documents), page_size)]
        for number, page in enumerate(pages, 1):
            self.assertEqual(self.stage(replacement_id, number, page, device)[0], 200)
        status, answer, _ = self.activate(replacement_id, documents, len(pages), device)
        self.assertEqual(status, 200, answer)
        return replacement_id, answer

    def account_data(self) -> tuple:
        with self.db.connect() as connection:
            return tuple(connection.execute(text(
                "SELECT data_id, generation, feed_head, retained_after FROM account_data"
            )).one())

    def store_original(self, data: bytes) -> str:
        """Store a published original of the account with its bytes, as an upload would."""
        sha256, instance = hashlib.sha256(data).hexdigest(), new_id()
        directory = self.paths.originals / self.home.id / "files"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / instance).write_bytes(data)
        run(self.db, "INSERT INTO file_instances VALUES (:a, :i, :s, :b, 'published', :n)",
            a=self.home.id, i=instance, s=sha256, b=len(data), n=STAMP)
        return sha256

    def rows(self, table: str) -> int:
        with self.db.connect() as connection:
            return connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


class ReplacementTests(ReplacementFixture):
    """Replacement rules of both dialects; mixed with a database class."""

    def test_a_replacement_backs_up_and_activates_the_staged_state_in_a_new_generation(self) -> None:
        kept, renamed, dropped, case_group = new_id(), new_id(), new_id(), new_id()
        inventory_id = new_id()
        self.publish(group(kept, "kept"), group(renamed, "old"), inventory(inventory_id), group(dropped, "dropped"))
        self.publish(group(case_group, "a"))
        self.publish(group(case_group, "b"))
        other = self.second_device()
        self.assertEqual(self.operation(batch(5, group(case_group, "c")), 1, other)[0], 200)
        (case,) = self.cases()
        revisions = self.revisions()
        added = new_id()
        staged = [group(kept, "kept"), group(renamed, "new"), inventory(inventory_id), group(added, "added")]

        replacement_id, answer = self.replace(staged, page_size=3)
        self.assertEqual(answer, {"contract": 1, "status": "backing-up", "replacement_id": replacement_id})
        self.service.join()

        status, answer = self.status(replacement_id)
        self.assertEqual((status, answer), (200, {
            "contract": 1, "status": "activated", "replacement_id": replacement_id,
            "account_data": {"id": self.data_id, "generation": 2},
            "cursor": sync_service.encode_cursor(self.data_id, 2, 0), "position": 0,
        }))
        self.assertEqual(self.account_data(), (self.data_id, 2, 0, 0))
        documents = self.documents()
        self.assertEqual(documents[renamed]["name"], "new")
        self.assertEqual(documents[dropped], tombstone("group", dropped))
        self.assertEqual(documents[case_group], tombstone("group", case_group))
        self.assertNotIn(case["id"], documents)
        self.assertEqual(self.revisions(), {
            kept: revisions[kept], renamed: revisions[renamed] + 1, inventory_id: revisions[inventory_id],
            dropped: revisions[dropped] + 1, case_group: revisions[case_group] + 1, added: 1,
        })
        self.assertEqual(self.rows("feed_entries"), 0)
        self.assertEqual(self.rows("replacement_documents") + self.rows("replacement_pages"), 0)
        with self.db.connect() as connection:
            registered = connection.execute(text(
                "SELECT generation, last_sequence, lower_bound, confirmed_position FROM sync_devices WHERE device_id = :d "
                "ORDER BY generation"
            ), {"d": self.device["id"]}).all()
        self.assertEqual([tuple(row) for row in registered], [(1, 0, 0, 0), (2, 0, 0, 0)])
        # The snapshot of the new generation is the staged state with tombstones for everything else.
        _, assembled = self.snapshot()
        self.assertEqual(assembled["cursor"], sync_service.encode_cursor(self.data_id, 2, 0))
        self.assertEqual(set(assembled["objects"]), {kept, renamed, inventory_id, dropped, case_group, added})
        # The account backup came first and is never pruned by retention.
        (backup,) = backups.list_backups(self.root / "backups")
        self.assertEqual((backup.manifest["kind"], backup.manifest["origin"], backup.manifest["accounts"]),
                         ("account", "pre-replacement", [self.home.id]))
        backups.verify_backup(backup.path)

        # The other device's binding, operations, cursors and confirmations belong to the earlier generation.
        status, answer = self.hello({"id": self.data_id, "generation": 1}, device=other)
        self.assertEqual((status, answer["error"], answer["generation"]), (410, "generation-changed", 2))
        status, answer, _ = self.operation(batch(6, group(kept, "x")), 2, other)
        self.assertEqual((status, answer["error"]), (410, "generation-changed"))
        status, answer = self.answer("GET", f"/api/v1/sync/feed?contract=1&cursor={sync_service.encode_cursor(self.data_id, 1, 6)}",
                                     bearer=other["credential"])
        self.assertEqual((status, answer["error"]), (410, "generation-changed"))
        status, answer = self.answer("POST", "/api/v1/sync/confirm", {
            "contract": 1, "cursor": sync_service.encode_cursor(self.data_id, 1, 6), "sequence": 1,
        }, bearer=other["credential"])
        self.assertEqual((status, answer["error"]), (410, "generation-changed"))
        # The starting device continues in the new generation with sequence 1.
        status, answer = self.hello({"id": self.data_id, "generation": 2})
        self.assertEqual((status, answer["device"]), (200, {"last_sequence": 0, "lower_bound": 0, "position": 0}))
        message = {"contract": 1, "device_id": self.device["id"], "generation": 2, "sequence": 1,
                   "payload": (payload := batch(0, group(added, "changed")))}
        message["payload_sha256"] = content_hash(payload)
        status, answer = self.answer("POST", "/api/v1/sync/operations", message)
        self.assertEqual((status, answer["position"]), (200, 1))

    def revisions(self) -> dict[str, int]:
        with self.db.connect() as connection:
            return dict(connection.execute(text("SELECT id, revision FROM objects WHERE kind != 'case'")).all())

    def test_repeated_starts_pages_and_activations_answer_the_current_state(self) -> None:
        documents = [group(new_id(), "a"), group(new_id(), "b"), group(new_id(), "c")]
        replacement_id, head = new_id(), self.head()
        expected = {"contract": 1, "status": "staging", "replacement_id": replacement_id, "pages": 0, "objects": 0}
        self.assertEqual(self.start(replacement_id), (200, expected))
        self.assertEqual(self.start(replacement_id), (200, expected))
        self.assertEqual(self.stage(replacement_id, 1, documents[:2]), (200, {**expected, "pages": 1, "objects": 2}))
        self.assertEqual(self.stage(replacement_id, 1, documents[:2]), (200, {**expected, "pages": 1, "objects": 2}))
        for name, sent in (
            ("start with another head", lambda: self.start(replacement_id, head=head + 1)),
            ("start with another generation", lambda: self.start(replacement_id, generation=2)),
            ("page with other content", lambda: self.stage(replacement_id, 1, [documents[0], group(documents[1]["id"], "x")])),
            ("object on another page", lambda: self.stage(replacement_id, 2, [documents[0]])),
            ("page with a tombstone", lambda: self.stage(replacement_id, 2, [tombstone("group", new_id())])),
        ):
            with self.subTest(name):
                status, answer = sent()
                self.assertEqual((status, answer["error"]), (400, "invalid-message"))
        status, answer = self.stage(replacement_id, 2, [{**documents[2], "requires": ["field-type.rating"]}])
        self.assertEqual((status, answer), (400, {
            "contract": 1, "status": "error", "error": "server-update-required", "missing": ["field-type.rating"],
        }))
        self.assertEqual(self.stage(replacement_id, 2, documents[2:])[0], 200)
        for name, members in (
            ("pages", {"pages": 3}), ("objects", {"objects": 2}), ("digest", {"digest": "0" * 64}),
        ):
            with self.subTest(f"another number of {name}"):
                status, answer, _ = self.activate(replacement_id, documents, 2, changes=members)
                self.assertEqual((status, answer["error"]), (400, "invalid-message"))
        status, first, _ = self.activate(replacement_id, documents, 2)
        self.assertEqual(first["status"], "backing-up")
        self.service.join()
        activated = self.status(replacement_id)
        self.assertEqual(activated[1]["status"], "activated")
        # A lost answer is repeated from the record, whatever was sent again.
        self.assertEqual(self.activate(replacement_id, documents, 2)[:2], activated)
        self.assertEqual(self.stage(replacement_id, 3, []), activated)
        self.assertEqual(self.start(replacement_id, head=head), activated)
        self.assertEqual(len(backups.list_backups(self.root / "backups")), 1)

    def test_replacements_belong_to_the_starting_device(self) -> None:
        other = self.second_device()
        replacement_id = new_id()
        self.assertEqual(self.start(replacement_id)[0], 200)
        status, answer = self.status(replacement_id, other)
        self.assertEqual((status, answer["error"]), (410, "unknown-replacement"))
        self.assertEqual(self.stage(replacement_id, 1, [], other)[1]["error"], "unknown-replacement")
        self.assertEqual(self.activate(replacement_id, [], 0, other)[1]["error"], "unknown-replacement")
        self.assertEqual(self.start(replacement_id, device=other)[1]["error"], "invalid-message")
        # A new start drops the device's earlier staging replacement.
        newer = new_id()
        self.assertEqual(self.start(newer)[0], 200)
        self.assertEqual(self.status(replacement_id)[1]["error"], "unknown-replacement")
        self.assertEqual(self.status(newer)[1]["status"], "staging")

    def test_a_start_follows_the_handshake_rules_and_needs_the_current_head(self) -> None:
        self.publish(group(new_id()))
        for name, arguments, expected in (
            ("foreign data", {"data_id": new_id()}, (410, {"error": "foreign-account-data"})),
            ("older generation", {"generation": 0}, (400, {"error": "invalid-message"})),
            ("newer generation", {"generation": 2}, (410, {"error": "unknown-generation", "generation": 1})),
            ("moved head", {"head": 0}, (409, {"error": "precondition-failed", "head": 1})),
        ):
            with self.subTest(name):
                status, answer = self.start(new_id(), **arguments)
                self.assertEqual((status, answer), (expected[0], {"contract": 1, "status": "error", **expected[1]}))
        self.assertEqual(self.rows("replacements"), 0)

    def test_an_activation_after_another_write_fails_with_the_new_head(self) -> None:
        documents = [group(new_id(), "mine")]
        replacement_id = new_id()
        self.assertEqual(self.start(replacement_id)[0], 200)
        self.assertEqual(self.stage(replacement_id, 1, documents)[0], 200)
        other = self.second_device()
        self.assertEqual(self.operation(batch(0, group(new_id(), "theirs")), 1, other)[0], 200)
        before = without_replacements(snapshot(self.db))
        status, answer, _ = self.activate(replacement_id, documents, 1)
        self.assertEqual((status, answer), (409, {"contract": 1, "status": "error", "error": "precondition-failed", "head": 1}))
        self.assertEqual(self.status(replacement_id)[1], {
            "contract": 1, "status": "failed", "replacement_id": replacement_id, "reason": "precondition-failed",
        })
        self.assertEqual(without_replacements(snapshot(self.db)), before)
        self.assertEqual(backups.list_backups(self.root / "backups"), [])

    def test_activation_checks_references_kinds_and_originals(self) -> None:
        inventory_id, field_id, item_id, attachment_id, case_id = new_id(), new_id(), new_id(), new_id(), new_id()
        group_id = new_id()
        self.publish({"kind": "content", "id": case_id, "version": 1, "status": "open", "files": []})
        self.publish(group(group_id))
        data = b"pdf"
        sha256 = hashlib.sha256(data).hexdigest()
        complete = [
            inventory(inventory_id), field(field_id, inventory_id, "attachment"),
            item(item_id, inventory_id, {field_id: [attachment_id]}), attachment(attachment_id, inventory_id, field_id, item_id, sha256),
        ]
        for name, documents in (
            ("missing parent", complete[1:]),
            ("missing attachment of a cell", complete[:3]),
            ("an object of another kind", [inventory(group_id)]),
            ("a case", [group(case_id)]),
        ):
            with self.subTest(name):
                replacement_id = new_id()
                self.assertEqual(self.start(replacement_id)[0], 200)
                self.assertEqual(self.stage(replacement_id, 1, documents)[0], 200)
                status, answer, _ = self.activate(replacement_id, documents, 1)
                self.assertEqual((status, answer["error"]), (400, "invalid-message"))
                self.assertEqual(self.status(replacement_id)[1]["status"], "staging")
        replacement_id = new_id()
        self.assertEqual(self.start(replacement_id)[0], 200)
        self.assertEqual(self.stage(replacement_id, 1, complete)[0], 200)
        status, answer, _ = self.activate(replacement_id, complete, 1)
        self.assertEqual((status, answer), (409, {"contract": 1, "status": "error", "error": "missing-file", "files": [sha256]}))
        self.assertEqual(self.status(replacement_id)[1]["status"], "staging")
        self.store_original(data)
        self.assertEqual(self.activate(replacement_id, complete, 1)[1]["status"], "backing-up")
        self.service.join()
        self.assertEqual(self.status(replacement_id)[1]["status"], "activated")
        self.assertEqual(self.references(), [(sha256, "attachment", attachment_id), (sha256, "upload", self.device["id"])])

    def test_originals_follow_the_new_state_and_cases_release_theirs(self) -> None:
        inventory_id, field_id, item_id = new_id(), new_id(), new_id()
        live, deleted, added, case_id = new_id(), new_id(), new_id(), new_id()
        live_sha, deleted_sha, added_sha, case_sha = (self.store_original(data) for data in (b"one", b"two", b"new", b"cas"))
        structure = [inventory(inventory_id), field(field_id, inventory_id, "attachment"),
                     item(item_id, inventory_id, {field_id: [live]})]
        self.publish(*structure, attachment(live, inventory_id, field_id, item_id, live_sha) | {"byte_size": 3},
                     attachment(deleted, inventory_id, field_id, item_id, deleted_sha))
        self.publish(tombstone("attachment", deleted))
        self.publish({"kind": "content", "id": case_id, "version": 1, "status": "open", "files": [case_sha]})
        with write_connection(self.db) as connection, connection.begin():
            for sha256, kind, holder in ((live_sha, "attachment", live), (deleted_sha, "attachment", deleted),
                                         (case_sha, "case", case_id)):
                add_reference(connection, self.home.id, sha256, kind, holder)
        staged = [*structure[:2], item(item_id, inventory_id, {field_id: [added]}),
                  attachment(added, inventory_id, field_id, item_id, added_sha)]

        self.replace(staged)
        self.service.join()

        self.assertEqual(self.documents()[live], tombstone("attachment", live))
        self.assertEqual([entry for entry in self.references() if entry[1] != "upload"], [(added_sha, "attachment", added)])
        # The backup written before the activation holds every original the earlier state needed.
        (backup,) = backups.list_backups(self.root / "backups")
        archived = {member["path"].rsplit("/", 1)[1] for member in backup.manifest["members"] if "table" not in member}
        self.assertEqual(archived, {live_sha, deleted_sha, case_sha})

    def test_a_failed_backup_fails_the_replacement_and_changes_nothing(self) -> None:
        self.service.free_space_reserve = 2**62
        self.publish(group(new_id(), "server"))
        before = without_replacements(snapshot(self.db))
        replacement_id, answer = self.replace([group(new_id(), "device")])
        self.assertEqual(answer["status"], "backing-up")
        self.service.join()
        self.assertEqual(self.status(replacement_id)[1], {
            "contract": 1, "status": "failed", "replacement_id": replacement_id, "reason": "backup-failed",
        })
        self.assertEqual(without_replacements(snapshot(self.db)), before)
        self.assertEqual(self.rows("replacement_documents"), 0)
        status, answer, _ = self.operation(batch(1, group(new_id())), 1)
        self.assertEqual((status, answer["position"]), (200, 2))

    def test_writes_of_the_account_are_busy_while_a_replacement_backs_up(self) -> None:
        release = threading.Event()
        replacement_module.stage_hook = lambda name: release.wait(30) if name == "accepted" else None
        self.publish(group(kept := new_id()))
        other = self.second_device()
        replacement_id, answer = self.replace([group(kept, "mine")])
        self.assertEqual(answer["status"], "backing-up")
        status, answer, raw = self.operation(batch(1, group(new_id())), 1, other)
        self.assertEqual((status, answer), (503, {"contract": 1, "status": "error", "error": "busy"}))
        _, headers, _ = self.call("POST", "/api/v1/sync/operations", {
            "contract": 1, "device_id": other["id"], "generation": 1, "sequence": 1,
            "payload_sha256": content_hash(payload := batch(1)), "payload": payload,
        }, bearer=other["credential"])
        self.assertEqual(headers["retry-after"], "10")
        status, answer = self.answer("POST", "/api/v1/sync/confirm", {
            "contract": 1, "cursor": sync_service.encode_cursor(self.data_id, 1, 1), "sequence": 0,
        }, bearer=other["credential"])
        self.assertEqual((status, answer["error"]), (503, "busy"))
        # Another replacement can neither start nor activate meanwhile; reads and handshakes continue.
        self.assertEqual(self.start(new_id(), device=other)[1]["error"], "busy")
        self.assertEqual(self.hello({"id": self.data_id, "generation": 1}, device=other)[0], 200)
        self.assertEqual(self.answer("GET", "/api/v1/sync/snapshot?contract=1", bearer=other["credential"])[0], 200)
        self.assertEqual(self.status(replacement_id)[1]["status"], "backing-up")
        self.assertEqual(sync_service.sync_status(self.db, self.home.id).replacements[0].state, "backing-up")
        release.set()
        self.service.join()
        self.assertEqual(self.status(replacement_id)[1]["status"], "activated")
        self.assertEqual(self.operation(batch(1, group(new_id())), 1, other)[1]["error"], "generation-changed")

    def test_the_first_of_concurrent_replacements_wins(self) -> None:
        release = threading.Event()
        replacement_module.stage_hook = lambda name: release.wait(30) if name == "accepted" else None
        other = self.second_device()
        mine, theirs = [group(new_id(), "mine")], [group(new_id(), "theirs")]
        second = new_id()
        self.assertEqual(self.start(second, device=other)[0], 200)
        self.assertEqual(self.stage(second, 1, theirs, other)[0], 200)
        first, answer = self.replace(mine)
        self.assertEqual(answer["status"], "backing-up")
        status, answer, headers = self.activate(second, theirs, 1, other)
        self.assertEqual((status, answer["error"], headers["retry-after"]), (503, "busy", "10"))
        release.set()
        self.service.join()
        self.assertEqual(self.status(first)[1]["status"], "activated")
        status, answer, _ = self.activate(second, theirs, 1, other)
        self.assertEqual((status, answer), (200, {
            "contract": 1, "status": "failed", "replacement_id": second, "reason": "precondition-failed",
        }))
        self.assertEqual({doc["name"] for doc in self.documents().values() if doc.get("kind") == "group"}, {"mine"})

    def test_a_replacement_interrupted_by_a_server_stop_fails_at_the_next_start(self) -> None:
        def stop(name: str) -> None:
            if name == "backed-up":
                raise SystemExit()

        replacement_module.stage_hook = stop
        self.publish(group(new_id(), "server"))
        before = without_replacements(snapshot(self.db))
        replacement_id, _ = self.replace([group(new_id(), "device")])
        self.service.join()
        self.assertEqual(self.status(replacement_id)[1]["status"], "backing-up")
        self.assertEqual(self.operation(batch(1, group(new_id())), 1)[1]["error"], "busy")
        replacement_module.stage_hook = None
        self.assertEqual(Replacements(self.db, self.paths, self.root / "backups").recover(), 1)
        self.assertEqual(self.status(replacement_id)[1], {
            "contract": 1, "status": "failed", "replacement_id": replacement_id, "reason": "interrupted",
        })
        self.assertEqual(without_replacements(snapshot(self.db)), before)
        self.assertEqual(self.operation(batch(1, group(new_id())), 1)[0], 200)

    def test_staging_replacements_expire_after_a_day_and_finished_ones_later(self) -> None:
        other = self.second_device()
        finished, staging = new_id(), new_id()
        self.assertEqual(self.start(finished)[0], 200)
        self.assertEqual(self.start(staging, device=other)[0], 200)
        self.assertEqual(self.stage(staging, 1, [group(new_id())], other)[0], 200)
        self.publish(group(new_id()))
        self.assertEqual(self.activate(finished, [], 0)[1]["error"], "precondition-failed")
        with self.db.connect() as connection:
            lifetimes = {row.id: (row.created_at, row.expires_at) for row in connection.execute(
                text("SELECT id, created_at, expires_at FROM replacements")
            )}
        lifetime = {key: datetime.fromisoformat(end) - datetime.fromisoformat(begin) for key, (begin, end) in lifetimes.items()}
        self.assertAlmostEqual(lifetime[staging], timedelta(hours=24), delta=timedelta(minutes=1))
        self.assertAlmostEqual(lifetime[finished], timedelta(days=30), delta=timedelta(minutes=1))
        run(self.db, "UPDATE replacements SET expires_at = :past WHERE id = :i", past=STAMP, i=staging)
        self.assertEqual(self.status(staging, other)[1]["error"], "unknown-replacement")
        self.assertEqual(self.stage(staging, 2, [], other)[1]["error"], "unknown-replacement")
        self.assertEqual(sync_service.sync_status(self.db, self.home.id).replacements, [])
        # The expired ID is free again for its device, even before expiry removed it.
        self.assertEqual(self.start(staging, device=other)[1], {
            "contract": 1, "status": "staging", "replacement_id": staging, "pages": 0, "objects": 0,
        })
        self.assertEqual(self.status(finished)[1]["status"], "failed")
        run(self.db, "UPDATE replacements SET expires_at = :past WHERE id = :i", past=STAMP, i=finished)
        self.assertEqual(self.service.expire(), 1)
        self.assertEqual((self.rows("replacements"), self.rows("replacement_documents")), (1, 0))
        self.assertEqual(self.status(finished)[1]["error"], "unknown-replacement")

    def test_sync_status_shows_unfinished_replacements(self) -> None:
        replacement_id = new_id()
        self.assertEqual(self.start(replacement_id)[0], 200)
        status = sync_service.sync_status(self.db, self.home.id)
        self.assertEqual([(entry.replacement_id, entry.device_name, entry.state) for entry in status.replacements],
                         [(replacement_id, "Laptop", "staging")])
        output = io.StringIO()
        commands._print_sync_status(status, output)
        self.assertIn(f"replacement {replacement_id} by Laptop ({self.device['id']}): staging since", output.getvalue())

    def test_without_the_service_the_replacement_routes_are_unavailable(self) -> None:
        self.app = create_app("sync", (), Access(self.db))
        status, answer, _ = self.send("", {"replacement_id": new_id(), "account_data": None, "head": 0})
        self.assertEqual((status, answer["detail"]["code"]), (503, "unavailable"))


class SqliteReplacementTests(ReplacementTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresReplacementTests(ReplacementTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
