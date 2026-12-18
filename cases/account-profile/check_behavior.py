import unittest
from types import SimpleNamespace

from app import read_profile
from pydantic import ValidationError


class ProfileTest(unittest.TestCase):
    def test_reads_record_attributes(self):
        profile = read_profile(SimpleNamespace(user_id=12, name="Jin"))
        self.assertEqual((profile.user_id, profile.name), (12, "Jin"))

    def test_requires_id(self):
        with self.assertRaises(ValidationError):
            read_profile(SimpleNamespace(name="Jin"))
