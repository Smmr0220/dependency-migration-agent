"""公开反例：西经坐标导出后仍应为负数。"""

import unittest

from geojson_pydantic import Point


class WesternPointWktTest(unittest.TestCase):
    def test_preserves_negative_longitude(self):
        point = Point(type="Point", coordinates=[-73.5, 40.75])
        self.assertEqual(point.wkt, "POINT (-73.5 40.75)")


if __name__ == "__main__":
    unittest.main()
