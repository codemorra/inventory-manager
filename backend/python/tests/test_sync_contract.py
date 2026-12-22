"""Reproduce the language-neutral sync contract vectors in ``contracts/sync/vectors``."""

import hashlib
import json
import unittest
from pathlib import Path

from inventory_domain.records import Attachment, Field, Group, Inventory, Item, ItemValue, Option, Template
from inventory_domain.sync.canonical import (
    ContractError, canonical_bytes, canonical_text, content_hash, parse_message, values_equal,
)
from inventory_domain.sync.cases import open_case, resolve
from inventory_domain.sync.merge import merge
from inventory_domain.sync.protocol import (
    ERRORS, assemble_snapshot, batch_base, check_batch, check_cursor, check_replacement_page, classify_operation,
    negotiate, replacement_digest, unresolved_references,
)
from inventory_domain.sync.projection import (
    attachment_document, field_document, group_document, inventory_document, item_document,
    option_document, template_document, tombstone_document, valid_order_key,
)


VECTORS = Path(__file__).resolve().parents[3] / "contracts" / "sync" / "vectors"


def vectors(name: str) -> dict:
    content = json.loads((VECTORS / name).read_text(encoding="utf-8"))
    assert content["format"] == "inventory-sync-vectors" and content["contract"] == 1
    return content


def project(case: dict) -> dict:
    """Build the 1.1.0 record of a vector case and project it."""
    record, kind = case["record"], case["kind"]
    match kind:
        case "group":
            return group_document(Group(**record))
        case "inventory":
            return inventory_document(Inventory(**record))
        case "field":
            field = Field(**record | {"options": tuple(Option(**option) for option in record["options"])})
            return field_document(field, case["order_key"])
        case "option":
            return option_document(Option(**record), case["order_key"])
        case "template":
            return template_document(Template(**record | {"fields": tuple(record["fields"])}))
        case "item":
            item = Item(**record | {
                "values": tuple(ItemValue(**value) for value in record["values"]),
                "attachments": tuple(Attachment(**entry) for entry in record["attachments"]),
            })
            return item_document(item, case["order_key"])
        case "attachment":
            return attachment_document(Attachment(**record))
    raise AssertionError(f"Unknown kind {kind}")


class CanonicalVectorsTest(unittest.TestCase):
    def test_canonical_bytes_and_hashes(self) -> None:
        for case in vectors("canonical.json")["canonical"]:
            with self.subTest(case["name"]):
                if "error" in case:
                    with self.assertRaises(ContractError) as raised:
                        parse_message(case["input"])
                    self.assertEqual(raised.exception.code, case["error"])
                    continue
                value = parse_message(case["input"])
                self.assertEqual(canonical_bytes(value), case["bytes"].encode("utf-8"))
                self.assertEqual(content_hash(value), case["sha256"])
                self.assertEqual(hashlib.sha256(case["bytes"].encode("utf-8")).hexdigest(), case["sha256"])

    def test_equality(self) -> None:
        for case in vectors("canonical.json")["equality"]:
            with self.subTest(case["name"]):
                left, right = parse_message(case["left"]), parse_message(case["right"])
                self.assertIs(values_equal(left, right, case.get("field_type")), case["equal"])
                self.assertIs(values_equal(right, left, case.get("field_type")), case["equal"])

    def test_values_that_json_cannot_carry_are_rejected(self) -> None:
        for value, code in (
            (float("nan"), "non-finite"), (float("-inf"), "non-finite"), (10**400, "non-finite"),
            ({1: "a"}, "unsupported-type"), ({"a": {1, 2}}, "unsupported-type"), (b"x", "unsupported-type"),
        ):
            with self.subTest(value=repr(value)[:20]):
                with self.assertRaises(ContractError) as raised:
                    canonical_text(value)
                self.assertEqual(raised.exception.code, code)

    def test_python_values_outside_the_safe_range_become_doubles(self) -> None:
        self.assertEqual(canonical_text([2**53, -(2**60), 1e21, -0.0]), "[9007199254740992,-1152921504606847000,1e+21,0]")


class ProjectionVectorsTest(unittest.TestCase):
    def test_documents(self) -> None:
        content = vectors("projection.json")
        for case in content["documents"]:
            with self.subTest(case["name"]):
                document = project(case)
                self.assertEqual(canonical_text(document), canonical_text(case["document"]))
                self.assertEqual(canonical_bytes(document), case["bytes"].encode("utf-8"))
                self.assertEqual(content_hash(document), case["sha256"])
        for case in content["tombstones"]:
            with self.subTest(case["name"]):
                document = tombstone_document(case["kind"], case["id"])
                self.assertEqual(canonical_bytes(document), case["bytes"].encode("utf-8"))
                self.assertEqual(content_hash(document), case["sha256"])

    def test_errors(self) -> None:
        for case in vectors("projection.json")["errors"]:
            with self.subTest(case["name"]):
                with self.assertRaises(ContractError) as raised:
                    project(case)
                self.assertEqual(raised.exception.code, case["error"])

    def test_valid_order_keys(self) -> None:
        for key in vectors("projection.json")["valid_order_keys"]:
            with self.subTest(key=key[:10]):
                self.assertTrue(valid_order_key(key))


class MergeVectorsTest(unittest.TestCase):
    def test_merges(self) -> None:
        for case in vectors("merge.json")["merges"]:
            with self.subTest(case["name"]):
                sides = [{doc["id"]: doc for doc in case[side]} for side in ("base", "confirmed", "proposed")]
                result = merge(*sides)
                self.assertEqual(canonical_text(list(result.documents.values())), canonical_text(case["merged"]))
                self.assertEqual(canonical_text(result.cases), canonical_text(case["cases"]))

    def test_compatible_changes_converge_regardless_of_role(self) -> None:
        for case in vectors("merge.json")["merges"]:
            if case["cases"]:
                continue
            with self.subTest(case["name"]):
                base, confirmed, proposed = ({doc["id"]: doc for doc in case[side]} for side in ("base", "confirmed", "proposed"))
                swapped = merge(base, proposed, confirmed)
                self.assertEqual(swapped.cases, [])
                # Equal multiselect values keep the confirmed bytes, so only their order may differ.
                multiselect = {doc["id"] for doc in case["base"] if doc.get("field_type") == "multiselect"}

                def normalized(documents: list[dict]) -> str:
                    return canonical_text([
                        doc | {"cells": {
                            key: sorted(value) if key in multiselect else value for key, value in doc["cells"].items()
                        }} if "cells" in doc else doc
                        for doc in documents
                    ])

                self.assertEqual(normalized(list(swapped.documents.values())), normalized(case["merged"]))

    def test_unchanged_proposal_returns_the_confirmed_state(self) -> None:
        for case in vectors("merge.json")["merges"]:
            with self.subTest(case["name"]):
                base = {doc["id"]: doc for doc in case["base"]}
                confirmed = base | {doc["id"]: doc for doc in case["confirmed"]}
                result = merge(base, confirmed, {})
                self.assertEqual(result.cases, [])
                self.assertEqual(canonical_text(result.documents), canonical_text(confirmed))


class CaseVectorsTest(unittest.TestCase):
    def test_open(self) -> None:
        for case in vectors("cases.json")["open"]:
            with self.subTest(case["name"]):
                self.assertEqual(canonical_text(open_case(case["found"], case["case_id"])), canonical_text(case["expected"]))

    def test_resolutions(self) -> None:
        for name in ("cases.json", "numbers.json"):
            for case in vectors(name)["resolutions"]:
                with self.subTest(case["name"]):
                    documents = {doc["id"]: doc for doc in case["documents"]}
                    result = resolve(case["case"], case["resolution"], documents)
                    self.assertEqual(canonical_text(result), canonical_text(case["expected"]))


class ProtocolVectorsTest(unittest.TestCase):
    def test_decisions(self) -> None:
        content = vectors("protocol.json")
        groups = (
            ("handshakes", lambda case: negotiate(case["client"], case["server"])),
            ("cursors", lambda case: check_cursor(case["cursor"], case["feed"])),
            ("snapshots", lambda case: assemble_snapshot(case["pages"])),
            ("operations", lambda case: classify_operation(case["operation"], case["device"])),
            ("bases", lambda case: batch_base(case["current"], case["later"], case["overrides"])),
            ("batches", lambda case: check_batch(case["payload"], case["server"])),
            ("replacement_pages", lambda case: check_replacement_page(case["message"], case["server"])),
            ("replacement_references", lambda case: unresolved_references({doc["id"]: doc for doc in case["documents"]})),
        )
        for group, decide in groups:
            for case in content[group]:
                with self.subTest(f"{group}: {case['name']}"):
                    self.assertEqual(canonical_text(decide(case)), canonical_text(case["expected"]))

    def test_replacement_digests(self) -> None:
        for case in vectors("protocol.json")["replacement_digests"]:
            with self.subTest(case["name"]):
                self.assertEqual(replacement_digest(case["documents"]), case["digest"])

    def test_error_catalogue(self) -> None:
        catalogue = {entry["code"]: entry["action"] for entry in vectors("protocol.json")["errors"]}
        self.assertEqual(catalogue, ERRORS)
        used = set()
        for name in ("cases.json", "numbers.json", "protocol.json"):
            for group in vectors(name).values():
                for case in group if isinstance(group, list) else ():
                    if isinstance(case.get("expected"), dict) and "error" in case["expected"]:
                        used.add(case["expected"]["error"])
        self.assertLessEqual(used, set(catalogue))


if __name__ == "__main__":
    unittest.main()
