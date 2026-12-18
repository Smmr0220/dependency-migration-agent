"""公开行为用例：将 GeoJSON 点导出为 WKT，保留经度、纬度的顺序。"""

import unittest

from geojson_pydantic import Point


class PointWktTest(unittest.TestCase):
    def test_preserves_longitude_latitude_order(self):
        payload = {"type": "Point", "coordinates": [116.4, 39.9]}
        point = Point(**payload)

        self.assertEqual(point.wkt, "POINT (116.4 39.9)")


if __name__ == "__main__":
    unittest.main()
