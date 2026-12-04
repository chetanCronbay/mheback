from django.test import SimpleTestCase

from util.gstin import gstin_error, normalize_gstin


class GstinTests(SimpleTestCase):
    def test_valid_gstin_passes(self):
        self.assertIsNone(gstin_error("29ABCDE1234F1ZW"))

    def test_normalizes_case_and_spaces(self):
        self.assertEqual(normalize_gstin(" 29abcde 1234-f1zw "), "29ABCDE1234F1ZW")

    def test_wrong_check_character_is_a_typo(self):
        self.assertIn("typo", gstin_error("29ABCDE1234F1ZX"))

    def test_wrong_length(self):
        self.assertIn("15 characters", gstin_error("29ABCDE1234F1Z"))

    def test_wrong_format(self):
        self.assertIn("doesn't look like", gstin_error("ABCDEFGHIJKLMNO"))

    def test_unknown_state_code(self):
        self.assertIn("state code", gstin_error("45ABCDE1234F1ZW"))
