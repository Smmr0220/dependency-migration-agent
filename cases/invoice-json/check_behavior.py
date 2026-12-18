import json
import unittest

from app import invoice_json


class InvoiceTest(unittest.TestCase):
    def test_fractional_amount(self):
        self.assertEqual(json.loads(invoice_json("12.50")), {"amount": 12.5})

    def test_zero_amount(self):
        self.assertEqual(json.loads(invoice_json("0")), {"amount": 0})
