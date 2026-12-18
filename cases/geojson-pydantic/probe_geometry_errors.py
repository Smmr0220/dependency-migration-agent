"""Additional public regression for the exception-construction defect found after the WKT checks."""

import unittest

from geojson_pydantic.geometries import parse_geometry_obj
from pydantic import ValidationError


class GeometryErrorTest(unittest.TestCase):
    def assert_type_error_location(self, payload):
        with self.assertRaises(ValidationError) as caught:
            parse_geometry_obj(payload)
        self.assertEqual(caught.exception.errors()[0]["loc"], ("type",))

    def test_missing_geometry_type(self):
        self.assert_type_error_location({})

    def test_unknown_geometry_type(self):
        self.assert_type_error_location({"type": "unknown"})
