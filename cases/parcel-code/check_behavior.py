import unittest

from app import Parcel
from pydantic import ValidationError


class ParcelTest(unittest.TestCase):
    def test_accepts_label(self):
        self.assertEqual(Parcel(code="PK-0382").code, "PK-0382")

    def test_rejects_trailing_digit(self):
        with self.assertRaises(ValidationError):
            Parcel(code="PK-03821")
