"""Check the shared value rules against outputs recorded from Node.js 24 and Zod 4."""

import unittest

from inventory_domain import json_values
from inventory_domain.errors import DomainError, InputError, Issue
from inventory_domain.items import next_number
from inventory_domain.validation import UNDEFINED, integer_value, name_value


class JsonValuesTest(unittest.TestCase):
    def test_numbers_are_written_like_json_stringify(self) -> None:
        cases = {
            1e21: "1e+21", 1e-7: "1e-7", 1.5e-6: "0.0000015", 1.2345678901234568e20: "123456789012345680000",
            -0.0: "0", 0.1: "0.1", 5e-324: "5e-324", 1.7976931348623157e308: "1.7976931348623157e+308",
            9007199254740994.0: "9007199254740994", 100.0: "100", -2.5: "-2.5", 123e-20: "1.23e-18",
            float("inf"): "null", 2**60: "1152921504606847000",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(json_values.number_text(value), expected)

    def test_strings_keep_unicode_and_escape_lone_surrogates(self) -> None:
        self.assertEqual(json_values.dumps("Gerät  \x7f\x01\"\\"), '"Gerät  \x7f\\u0001\\"\\\\"')
        self.assertEqual(json_values.dumps("\ud800x"), '"\\ud800x"')
        self.assertEqual(json_values.dumps("😀"), '"\U0001f600"')

    def test_parsing_follows_javascript_doubles(self) -> None:
        parsed = json_values.loads('[1.0, -0, 9007199254740993, 1e400, 1.5, {"a": 2}]')
        self.assertEqual(parsed, [1, 0, 9007199254740992.0, float("inf"), 1.5, {"a": 2}])
        self.assertIs(type(parsed[0]), int)
        self.assertIs(type(parsed[2]), float)
        self.assertEqual(json_values.dumps(parsed), '[1,0,9007199254740992,null,1.5,{"a":2}]')
        for text in ("NaN", "[Infinity]", "[" * 100_000):
            with self.subTest(text=text[:10]), self.assertRaises(ValueError):
                json_values.loads(text)


class ValidationTest(unittest.TestCase):
    def assertIssues(self, call, *issues: tuple[str, str]) -> None:
        with self.assertRaises(InputError) as raised:
            call()
        self.assertEqual(raised.exception.issues, tuple(Issue((), kind, msg) for kind, msg in issues))

    def test_names_are_trimmed_and_bounded(self) -> None:
        self.assertEqual(name_value(" a "), "a")
        self.assertEqual(name_value("　b\n"), "b")
        self.assertEqual(name_value("﻿c"), "﻿c")
        self.assertEqual(name_value("x" * 255), "x" * 255)
        self.assertIssues(lambda: name_value(5), ("invalid_type", "Invalid input: expected string, received number"))
        self.assertIssues(
            lambda: name_value(UNDEFINED), ("invalid_type", "Invalid input: expected string, received undefined")
        )
        self.assertIssues(lambda: name_value("  "), ("value_error", "Name must not be empty."))
        self.assertIssues(lambda: name_value("x" * 256), ("value_error", "Name must contain at most 255 characters."))

    def test_integers_accept_the_legacy_input_forms(self) -> None:
        for value, expected in (("3", 3), (" 4 ", 4), ("1_0", 10), ("1.00", 1), (True, 1), ("-0", 0), (2.0, 2)):
            with self.subTest(value=value):
                self.assertEqual(integer_value(value, 0, 10), expected)
        self.assertIssues(lambda: integer_value(1.5, 0, 10), ("invalid_type", "Invalid input: expected int, received number"))
        self.assertIssues(lambda: integer_value(-1, 0, 10), ("too_small", "Too small: expected number to be >=0"))
        self.assertIssues(lambda: integer_value(11, 0, 10), ("too_big", "Too big: expected number to be <=10"))
        for value, kind in (("x", "string"), ("٣", "string"), ("1e2", "string"), (None, "null"), (float("inf"), "Infinity")):
            with self.subTest(value=value):
                self.assertIssues(
                    lambda: integer_value(value, 0), ("invalid_type", f"Invalid input: expected number, received {kind}")
                )
        self.assertIssues(
            lambda: integer_value(2.0**60, 0, 10),
            ("too_big", "Too big: expected int to be <=9007199254740991"),
            ("too_big", "Too big: expected number to be <=10"),
        )
        self.assertIssues(
            lambda: integer_value(-(2.0**60), -5),
            ("too_small", "Too small: expected int to be >=-9007199254740991"),
            ("too_small", "Too small: expected number to be >=-5"),
        )


class AutomaticIdTest(unittest.TestCase):
    def test_numbers_continue_or_fill_the_smallest_gap(self) -> None:
        self.assertEqual(next_number(None, 7), 8)
        self.assertEqual(next_number([], 7), 1)
        self.assertEqual(next_number([1, 2, 4], 9), 3)
        self.assertEqual(next_number([2, 3], 3), 1)
        with self.assertRaises(DomainError) as exhausted:
            next_number(None, json_values.MAX_SAFE_INTEGER)
        self.assertEqual(exhausted.exception.code, "automatic_id_exhausted")
