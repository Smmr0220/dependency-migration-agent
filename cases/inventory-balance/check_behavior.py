import unittest

from app import Stock
from pydantic import ValidationError


class StockTest(unittest.TestCase):
    def test_all_items_reserved(self):
        stock = Stock(total=5, reserved=5)
        self.assertEqual(stock.reserved, 5)

    def test_rejects_overbooking(self):
        with self.assertRaises(ValidationError):
            Stock(total=5, reserved=6)
