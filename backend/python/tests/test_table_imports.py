"""Exercise CSV and Markdown table imports: reading, mapping and publication."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.errors import DomainError
from inventory_domain.table_files import parse_table


class TableReaderTest(unittest.TestCase):
    def code(self, content: bytes, table_format: str = "csv", delimiter: str = ",") -> str:
        with self.assertRaises(DomainError) as raised:
            parse_table(content, table_format, delimiter)
        return raised.exception.code

    def test_csv_keeps_quoted_breaks_and_whitespace_and_skips_blank_lines(self) -> None:
        table = parse_table(
            '﻿Name;Note\r\n\r\n" a ";"x;""y""\nz"\n"";\n'.encode(), "csv", ";"
        )
        self.assertEqual(table.headers, ["Name", "Note"])
        self.assertEqual(table.rows, [[" a ", 'x;"y"\nz'], ["", ""]])
        self.assertEqual(parse_table(b"a\tb\n1\t2", "csv", "\t").rows, [["1", "2"]])

    def test_markdown_decodes_escapes_entities_and_breaks_once(self) -> None:
        table = parse_table((
            "\n| Name | Note |\n|:---|---:|\n| a \\| b | x<br/>&amp;lt; &#65;&#x42; &#0; \\*y\\* |\n\n"
        ).encode(), "markdown")
        self.assertEqual(table.headers, ["Name", "Note"])
        self.assertEqual(table.rows, [["a | b", "x\n&lt; AB � *y*"]])

    def test_structure_errors_are_reported_by_code(self) -> None:
        self.assertEqual(self.code(b"\xff"), "invalid_table_encoding")
        self.assertEqual(self.code(b" , \n1,2"), "empty_table")
        self.assertEqual(self.code(b'a\n"open'), "invalid_csv")
        self.assertEqual(self.code(b'a\nx"y'), "invalid_csv")
        self.assertEqual(self.code(b'a\n"x"y'), "invalid_csv")
        self.assertEqual(self.code(b"a,b\n1"), "inconsistent_table_columns")
        self.assertEqual(self.code(",".join(["x"] * 1001).encode()), "table_too_large")
        self.assertEqual(self.code(b"| a |\n| -- |", "markdown"), "invalid_markdown_table")
        self.assertEqual(self.code(b"| a |\n| --- |\n\n| b |", "markdown"), "invalid_markdown_table")
        self.assertEqual(self.code(b"text", "markdown"), "invalid_markdown_table")


class TableImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)

    def call(self, method: str, path: str, body: object = None, content_type: str = "application/json"):
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = content_type
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        status, response_headers, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, response_headers, json.loads(content) if content else None

    def ok(self, method: str, path: str, body: object = None, status: int = 200, **options: str) -> object:
        actual, headers, result = self.call(method, path, body, **options)
        self.assertEqual(actual, status, result)
        self.assertEqual(headers.get("cache-control"), "no-store")
        return result

    def test_mapping_is_validated_then_published_once(self) -> None:
        source = (
            "Name,Count,Tags,Link,Done\n"
            "Lamp,2,red;Blue,Docs (https://example.com),true\n"
            "Desk,x,blue;RED,,maybe\n"
        ).encode()
        prepared = self.ok("POST", "/inventory-table-imports?format=csv", source, 201, content_type="text/csv")
        self.assertEqual({key: prepared[key] for key in ("format", "column_count", "row_count", "status")},
                         {"format": "csv", "column_count": 5, "row_count": 2, "status": "ready"})
        base = f"/inventory-table-imports/{prepared['id']}"
        page = self.ok("GET", f"{base}/rows?offset=1&limit=1")
        self.assertEqual((page["total_rows"], page["rows"]), (2, [["Desk", "x", "blue;RED", "", "maybe"]]))
        self.assertEqual(self.ok("GET", f"{base}/rows?limit=0x", status=422)["detail"][0]["msg"],
                         "Invalid input: expected number, received NaN")
        columns = [
            {"column": 4, "name": "Done", "field_type": "boolean"},
            {"column": 0, "name": "Name", "field_type": "text"},
            {"column": 1, "name": "Count", "field_type": "number"},
            {"column": 2, "name": "Tags", "field_type": "multiselect"},
            {"column": 3, "name": "Link", "field_type": "url"},
        ]
        self.assertEqual(self.ok("POST", f"{base}/validate", {"columns": columns}), {"valid": False, "issues": [
            {"row": 1, "column": 1, "code": "invalid_value"},
            {"row": 1, "column": 2, "code": "conflicting_option_name"},
            {"row": 1, "column": 4, "code": "invalid_value"},
        ]})
        self.assertEqual(self.ok("POST", f"{base}/confirm", {"name": "Imported", "columns": columns}, 422)["detail"]
                         ["code"], "invalid_inventory_table_values")
        valid = [column for column in columns if column["column"] in {0, 3}]
        self.assertEqual(self.ok("POST", f"{base}/validate", {"columns": [*valid, {
            "column": 9, "name": "Gone", "field_type": "text",
        }]}, status=422)["detail"], [{"type": "value_error", "loc": ["body", 2, "column"],
                            "msg": "The mapped source column does not exist."}])
        created = self.ok("POST", f"{base}/confirm", {"name": "Imported", "columns": valid})
        self.assertEqual(self.ok("POST", f"{base}/confirm", {"name": "Imported", "columns": valid[::-1]})["id"],
                         created["id"])
        self.assertEqual(self.ok("POST", f"{base}/confirm", {"name": "Other", "columns": valid}, 409)["detail"]
                         ["code"], "inventory_import_conflict")
        self.assertEqual(self.ok("GET", f"{base}/rows", status=409)["detail"]["code"], "inventory_import_conflict")
        self.assertEqual(self.ok("GET", base)["inventory_id"], created["id"])
        _, _, rows = self.call("GET", f"/inventories/{created['id']}/items")
        self.assertEqual([[cell["value"] for cell in row["values"]] for row in rows], [
            ["Lamp", {"label": "Docs", "url": "https://example.com"}], ["Desk"],
        ])

    def test_uploads_need_a_table_type_and_valid_options(self) -> None:
        self.assertEqual(self.ok("POST", "/inventory-table-imports?format=csv", b"a", 415, content_type="text/html"),
                         {"detail": "A text/csv, text/markdown, text/plain or application/octet-stream file body "
                                    "is required."})
        detail = self.ok("POST", "/inventory-table-imports?format=xml&delimiter=%09&x=1", b"a", 422,
                         content_type="text/plain")["detail"]
        self.assertEqual([issue["type"] for issue in detail], ["invalid_value", "unrecognized_keys"])
        self.assertEqual(self.ok("POST", "/inventory-table-imports?format=csv", b"a,b\n1", 422,
                                 content_type="text/plain")["detail"],
                         {"code": "inconsistent_table_columns",
                          "message": "The file cannot be read as a supported table."})
        prepared = self.ok("POST", "/inventory-table-imports?format=markdown", b"| a |\n|---|\n| |", 201,
                           content_type="text/markdown")
        base = f"/inventory-table-imports/{prepared['id']}"
        self.assertEqual(self.ok("POST", f"{base}/validate", {"columns": [
            {"column": 0, "name": "A", "field_type": "select"},
        ]}), {"valid": False, "issues": [{"column": 0, "code": "missing_options"}]})
        self.ok("DELETE", base, status=204)
        self.assertEqual(self.ok("GET", base, status=404)["detail"]["code"], "inventory_import_not_found")


if __name__ == "__main__":
    unittest.main()
