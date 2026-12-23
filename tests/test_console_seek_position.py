import unittest
from unittest.mock import patch

from nf.ncm_console import NcmConsole


class ConsolePositionReadback(unittest.TestCase):
    def read(self, fields):
        client = NcmConsole()
        with patch.object(client, "_get", return_value={"id": 42, **fields}):
            return client.state()

    def test_explicit_zero_and_missing_position_are_distinct(self):
        self.assertTrue(self.read({"positionMs": 0, "positionKnown": True})["positionKnown"])
        for fields in ({}, {"positionMs": 0}, {"positionMs": 0, "positionKnown": False},
                       {"positionKnown": True}, {"positionMs": None, "positionKnown": True}):
            with self.subTest(fields=fields):
                state = self.read(fields)
                self.assertFalse(state["positionKnown"])
                self.assertEqual(state["positionMs"], 0)

    def test_legacy_positive_positions_and_explicit_unavailable(self):
        self.assertTrue(self.read({"positionMs": 1234})["positionKnown"])
        self.assertEqual(self.read({"positionMs": 1234})["positionMs"], 1234)
        self.assertFalse(self.read({"positionMs": 1234, "positionKnown": False})["positionKnown"])

    def test_invalid_values_never_confirm_a_position(self):
        for value in ("", "bad", -1, -.1, False, float("nan"), float("inf")):
            with self.subTest(value=value):
                state = self.read({"positionMs": value, "positionKnown": True})
                self.assertFalse(state["positionKnown"])
