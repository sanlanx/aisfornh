"""用单个合成岛礁测试接近预测、缺失数据、观察窗口和告警状态。"""
import json
import tempfile
import unittest
from pathlib import Path

from pyproj import Geod, Transformer
from shapely.geometry import box, mapping
from shapely.ops import transform
from shapely import STRtree

from hifleet.security import SecurityModel, load_config


class SecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        crs = "+proj=aeqd +lat_0=13 +lon_0=114 +datum=WGS84 +units=m"
        inverse = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform
        island = box(-500, -500, 500, 500)
        def feature(geom, props):
            return {"type": "Feature", "properties": props, "geometry": mapping(transform(inverse, geom))}
        coast = {"type": "FeatureCollection", "features": [feature(island, {"name": "测试岛"})]}
        (cls.root / "coastline.geojson").write_text(json.dumps(coast))
        zones = [feature(island, {"band": 0})]
        previous = island
        for band in (12, 24, 200):
            area = island.buffer(band * 1852, quad_segs=64)
            zones.append(feature(area.difference(previous), {"band": band}))
            previous = area
        (cls.root / "zones.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": zones}))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.model = SecurityModel(self.root)
        self.assertIsNone(self.model.error)

    def vessel(self, distance=18, speed=20, course=270, **extra):
        lon, lat, _ = Geod(ellps="WGS84").fwd(114, 13, 90, distance * 1852 + 500)
        return {"mmsi": 123456789, "latitude": lat, "longitude": lon, "sog": speed,
                "cog": course, "receivedAt": 1000, **extra}

    def test_approaching_18nm_warns_before_entry(self):
        r = self.model.evaluate(self.vessel(), now=1000)
        self.assertEqual(r["level"], "warning")
        self.assertAlmostEqual(r["distanceNm"], 18, delta=.03)
        self.assertAlmostEqual(r["entryMinutes"]["12"], 18, delta=.3)
        self.assertAlmostEqual(r["closingKn"], 20, delta=.2)
        self.assertAlmostEqual(r["dcpaNm"], 0, delta=.02)
        self.assertAlmostEqual(r["tcpaMinutes"], 54, delta=.3)

    def test_nearer_departing_ship_has_lower_risk(self):
        away = self.model.evaluate(self.vessel(10, course=90), now=1000)
        toward = self.model.evaluate(self.vessel(mmsi=223456789), now=1000)
        self.assertLess(away["score"], toward["score"])
        self.assertLess(away["closingKn"], 0)
        self.assertEqual(away["tcpaMinutes"], 0)
        self.assertEqual(away["entryMinutes"]["12"], 0)

    def test_urgent_entry_and_dangerous_approach(self):
        r = self.model.evaluate(self.vessel(14), now=1000)
        self.assertEqual(r["level"], "urgent")
        r = self.model.evaluate(self.vessel(5, mmsi=223456789), now=1000)
        self.assertEqual(r["ruleLevel"], "urgent")
        self.assertTrue(any("危险接近" in x for x in r["reasons"]))

    def test_heading_cannot_replace_missing_cog(self):
        r = self.model.evaluate(self.vessel(course=None, heading=270), now=1000)
        self.assertIsNone(r["tcpaMinutes"])
        self.assertEqual(r["confidence"], "低")
        self.assertIsNone(r["dcpaNm"])
        self.assertEqual(r["components"]["approach"], 0)

    def test_multiple_intersections_choose_earliest_island(self):
        # 从东向西会先经过新增轮廓。不能依赖空间索引在零距离并列时的返回顺序。
        early = box(10 * 1852 - 500, -500, 10 * 1852 + 500, 500)
        self.model.islands.append(early)
        self.model.targets.append({"id": "early", "name": "首先接近的轮廓"})
        self.model.tree = STRtree(self.model.islands)
        r = self.model.evaluate(self.vessel(18), now=1000)
        self.assertEqual(r["predictedTarget"]["id"], "early")
        self.assertAlmostEqual(r["tcpaMinutes"], 24, delta=.3)
        self.assertEqual(r["ruleLevel"], "urgent")

    def test_outside_prediction_horizon_and_stationary_jitter(self):
        r = self.model.evaluate(self.vessel(230, course=270, speed=1), now=1000)
        self.assertIsNone(r["band"])
        self.assertIsNone(r["entryMinutes"]["12"])
        self.assertEqual(r["level"], "normal")
        for offset, cog in [(0, 0), (30, 90), (60, 180)]:
            r = self.model.evaluate(self.vessel(8, speed=.2, course=cog, receivedAt=1000 + offset), now=1000 + offset)
        self.assertEqual(r["turnCount"], 0)
        self.assertEqual(r["components"]["behavior"], 0)

    def test_zero_course_valid_stationary_and_invalid_speed(self):
        for speed, course in [(0, None), (None, 270), (float("nan"), 270), (103, 270)]:
            r = self.model.evaluate(self.vessel(speed=speed, course=course), now=1000)
            self.assertIsNone(r["tcpaMinutes"])
            json.dumps(r, allow_nan=False)
        r = self.model.evaluate(self.vessel(course=0), now=1000)
        self.assertIsNotNone(r["dcpaNm"])

    def test_delayed_positions_disable_prediction_and_expiry_clears_state(self):
        v = self.vessel()
        self.model.evaluate(v, now=1000)
        r = self.model.evaluate(v, now=1121)
        self.assertEqual(r["confidence"], "低")
        self.assertIsNone(r["dcpaNm"])
        self.assertEqual(r["entryMinutes"], {})
        r = self.model.evaluate(v, now=1600)
        self.assertEqual(r["level"], "unknown")
        self.assertNotIn(v["mmsi"], self.model.history)

    def test_upgrade_downgrade_confirmation(self):
        v = self.vessel(10, course=90)
        r = self.model.evaluate(v, now=1000)
        self.assertEqual(r["pendingLevel"], "attention")
        self.assertEqual(r["level"], "normal")
        self.assertEqual(self.model.evaluate(v, now=1030)["level"], "attention")
        far = self.vessel(230, course=90, receivedAt=1031)
        r = self.model.evaluate(far, now=1031)
        self.assertEqual(r["level"], "attention")
        self.assertEqual(r["pendingLevel"], "normal")
        self.assertEqual(self.model.evaluate(far, now=1151)["level"], "normal")

    def test_history_duplicates_gaps_and_low_speed_loiter(self):
        v = self.vessel(8, speed=1)
        self.model.evaluate(v, now=1000)
        self.model.evaluate(v, now=1100)
        self.assertEqual(len(self.model.history[v["mmsi"]]), 1)
        for offset in range(30, 631, 30):
            r = self.model.evaluate(self.vessel(8, speed=1, receivedAt=1000 + offset), now=1000 + offset)
        self.assertGreaterEqual(r["loiterMinutes"], 10)
        self.assertEqual(r["components"]["behavior"], 20)
        r = self.model.evaluate(self.vessel(8, speed=1, receivedAt=1900), now=1900)
        self.assertEqual(r["samples"], 1)
        self.assertEqual(r["loiterMinutes"], 0)

    def test_repeated_large_turns_only_count_while_underway(self):
        for offset, cog in [(0, 0), (30, 90), (60, 180)]:
            r = self.model.evaluate(self.vessel(20, course=cog, receivedAt=1000 + offset), now=1000 + offset)
        self.assertEqual(r["turnCount"], 2)
        self.assertEqual(r["components"]["behavior"], 10)

    def test_missing_regions_report_unavailable(self):
        with tempfile.TemporaryDirectory() as folder:
            m = SecurityModel(Path(folder))
            self.assertFalse(m.metadata()["available"])
            self.assertEqual(m.evaluate(self.vessel(), now=1000)["level"], "unknown")

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            for invalid in [{"weights": {"spatial": 1}}, {"thresholds": {"urgent": 10}},
                            {"freshSeconds": 700}, {"predictionMinutes": 500}, {"bogus": 1}]:
                path.write_text(json.dumps(invalid))
                with self.assertRaises(ValueError):
                    load_config(path)


if __name__ == "__main__":
    unittest.main()
