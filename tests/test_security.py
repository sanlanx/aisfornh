"""用单个合成岛礁测试威胁度模型：接近预测、身份、船首向、行为、邻船、硬规则和告警状态。"""
import json
import tempfile
import unittest
from pathlib import Path

import yaml
from pyproj import Geod, Transformer
from shapely.geometry import box, mapping
from shapely.ops import transform
from shapely import STRtree

from hifleet.security import SecurityModel, load_config

CONFIG = Path(__file__).resolve().parent.parent / "security_model.yaml"
GEOD = Geod(ellps="WGS84")
UNKNOWN, CN, VN, US = 123456789, 412000001, 574000001, 366000001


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
        self.model = SecurityModel(self.root, CONFIG)
        self.assertIsNone(self.model.error)

    def vessel(self, distance=18, speed=20, course=270, north=0, mmsi=UNKNOWN, **extra):
        """岛礁正东 distance 海里（轮廓外缘起算），再向北偏移 north 海里。"""
        lon, lat, _ = GEOD.fwd(114, 13, 90, distance * 1852 + 500)
        if north:
            lon, lat, _ = GEOD.fwd(lon, lat, 0, north * 1852)
        return {"mmsi": mmsi, "latitude": lat, "longitude": lon, "sog": speed,
                "cog": course, "receivedAt": 1000, **extra}

    def track(self, model=None, seconds=660, step=30, start=1000, **kwargs):
        """按固定间隔连续评估同一艘船，返回最后一次结果。"""
        model = model or self.model
        for t in range(start, start + seconds + 1, step):
            r = model.evaluate(self.vessel(receivedAt=t, **kwargs), now=t)
        return r

    # ---------- 几何与运动因子 ----------
    def test_approaching_18nm_scores_warning_before_entry(self):
        r = self.model.evaluate(self.vessel(), now=1000)
        self.assertEqual(r["rawLevel"], "warning")
        self.assertAlmostEqual(r["distanceNm"], 18, delta=.03)
        self.assertAlmostEqual(r["entryMinutes"]["12"], 18, delta=.3)
        self.assertAlmostEqual(r["closingKn"], 20, delta=.2)
        self.assertAlmostEqual(r["dcpaNm"], 0, delta=.02)
        self.assertAlmostEqual(r["tcpaMinutes"], 54, delta=.3)
        self.assertAlmostEqual(r["bearing"], 270, delta=.5)
        self.assertAlmostEqual(r["factors"]["approach"], 0.741, delta=.01)

    def test_speed_raises_approach(self):
        fast = self.model.evaluate(self.vessel(40, speed=20), now=1000)
        slow = self.model.evaluate(self.vessel(40, speed=5, mmsi=UNKNOWN + 1), now=1000)
        self.assertGreater(fast["factors"]["approach"], 5 * slow["factors"]["approach"])

    def test_departing_ship_inside_12nm_has_no_approach(self):
        away = self.model.evaluate(self.vessel(10, course=90, mmsi=CN), now=1000)
        self.assertLess(away["closingKn"], 0)
        self.assertEqual(away["entryMinutes"]["12"], 0)
        self.assertEqual(away["factors"]["approach"], 0)
        toward = self.model.evaluate(self.vessel(10, mmsi=CN + 1), now=1000)
        self.assertGreater(toward["factors"]["approach"], .5)

    def test_position_factor_is_continuous(self):
        inside = self.model.evaluate(self.vessel(11.9, speed=0, mmsi=CN), now=1000)
        outside = self.model.evaluate(self.vessel(12.1, speed=0, mmsi=CN + 1), now=1000)
        self.assertLess(abs(inside["factors"]["position"] - outside["factors"]["position"]), .01)
        far = self.model.evaluate(self.vessel(230, speed=0, mmsi=CN + 2), now=1000)
        self.assertEqual(far["factors"]["position"], 0)

    def test_outside_clipped_zones_scores_no_position_or_loiter(self):
        # 分层在他国 24 海里处收住：200 海里内但不在任何分层里的船，位置因子为 0，逗留也不计分。
        model = SecurityModel(self.root, CONFIG)
        east = box(15 * 1852, -50 * 1852, 60 * 1852, 50 * 1852)
        model.bands = {b: g.difference(east) for b, g in model.bands.items()}
        model.areas = {b: g.difference(east) for b, g in model.areas.items()}
        r = model.evaluate(self.vessel(20, speed=0, mmsi=VN), now=1000)
        self.assertIsNone(r["band"])
        self.assertAlmostEqual(r["distanceNm"], 20, delta=.1)
        self.assertEqual(r["factors"]["position"], 0)
        self.assertIn("不在我方分层", r["reasons"][0])
        # 同一位置，不收住时按 24 海里内逗留计分；收住后不计。
        normal = self.track(distance=20, speed=0, mmsi=VN + 1)
        self.assertGreaterEqual(normal["loiterMinutes"], 10)
        clipped = self.track(model, distance=20, speed=0, mmsi=VN + 2)
        self.assertEqual(clipped["loiterMinutes"], 0)
        self.assertEqual(clipped["factors"]["behavior"], 0)
        self.assertFalse(any("逗留" in x for x in clipped["rules"]))

    def test_close_approach_is_urgent_but_only_attention_for_own_side(self):
        r = self.model.evaluate(self.vessel(5), now=1000)
        self.assertEqual(r["ruleLevel"], "urgent")
        self.assertTrue(any("不足 1 海里" in x for x in r["rules"]))
        own = self.model.evaluate(self.vessel(5, mmsi=CN, vesselType="货船"), now=1000)
        self.assertEqual(own["ruleLevel"], "attention")

    def test_heading_cannot_replace_missing_cog(self):
        r = self.model.evaluate(self.vessel(course=None, heading=270), now=1000)
        self.assertIsNone(r["tcpaMinutes"])
        self.assertEqual(r["confidence"], "低")
        self.assertIsNone(r["dcpaNm"])
        self.assertEqual(r["factors"]["approach"], 0)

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
        self.assertEqual(r["factors"]["behavior"], 0)

    def test_zero_course_valid_stationary_and_invalid_speed(self):
        for speed, course in [(0, None), (None, 270), (float("nan"), 270), (103, 270)]:
            r = self.model.evaluate(self.vessel(speed=speed, course=course), now=1000)
            self.assertIsNone(r["tcpaMinutes"])
            json.dumps(r, allow_nan=False)
        r = self.model.evaluate(self.vessel(course=0), now=1000)
        self.assertIsNotNone(r["dcpaNm"])

    # ---------- 身份与硬规则 ----------
    def test_identity_scales_same_situation(self):
        kwargs = dict(distance=8, speed=1, vesselType="捕捞船")
        vn = self.track(mmsi=VN, **kwargs)
        cn = self.track(mmsi=CN, **kwargs)
        self.assertEqual(vn["identity"]["side"], "concern")
        self.assertEqual(cn["identity"]["side"], "own_civil")
        self.assertGreater(vn["score"], cn["score"] + 25)
        self.assertEqual(vn["level"], "urgent")
        self.assertTrue(any("逗留" in x for x in vn["rules"]))
        self.assertEqual(cn["ruleLevel"], "normal")

    def test_own_force_has_zero_identity(self):
        r = self.model.evaluate(self.vessel(5, speed=0, mmsi=CN, vesselType="执法/公务船"), now=1000)
        self.assertEqual(r["identity"]["side"], "own_force")
        self.assertEqual(r["factors"]["identity"], 0)
        self.assertLess(r["score"], 30)
        self.assertEqual(r["rawLevel"], "normal")

    def test_foreign_entry_rules(self):
        soon = self.model.evaluate(self.vessel(14, mmsi=VN, vesselType="货船"), now=1000)
        self.assertEqual(soon["ruleLevel"], "warning")
        warship = self.model.evaluate(self.vessel(18, mmsi=US, vesselType="军舰"), now=1000)
        self.assertEqual(warship["ruleLevel"], "urgent")
        self.assertEqual(warship["level"], "urgent")
        inside = self.model.evaluate(self.vessel(10, speed=0, mmsi=VN + 1, vesselType="游艇"), now=1000)
        self.assertEqual(inside["ruleLevel"], "warning")

    def test_cargo_transit_exempt_from_inside_rule(self):
        r = self.model.evaluate(self.vessel(10, speed=12, course=0, mmsi=VN, vesselType="货船"), now=1000)
        self.assertEqual(r["ruleLevel"], "normal")
        self.assertTrue(any("过境" in x for x in r["reasons"]))

    def test_foreign_dredger_working_inside_12nm(self):
        r = self.track(distance=6, speed=1.5, course=0, mmsi=VN, vesselType="疏浚/水下作业")
        self.assertTrue(any("低速作业" in x for x in r["rules"]))
        self.assertGreaterEqual(r["factors"]["behavior"], .7)

    # ---------- 船首向 ----------
    def test_low_speed_heading_toward_island(self):
        toward = self.model.evaluate(self.vessel(10, speed=.3, heading=270, mmsi=CN), now=1000)
        away = self.model.evaluate(self.vessel(10, speed=.3, heading=90, mmsi=CN + 1), now=1000)
        self.assertTrue(toward["headingRayHit"])
        self.assertEqual(toward["factors"]["approach"], .3)
        self.assertEqual(away["factors"]["approach"], 0)

    def test_heading_turn_precursor(self):
        for offset, hdg in [(0, 0), (60, 300), (120, 270)]:
            r = self.model.evaluate(self.vessel(15, speed=5, course=0, heading=hdg, mmsi=CN,
                                                receivedAt=1000 + offset), now=1000 + offset)
        self.assertTrue(any("转向岛礁" in x for x in r["reasons"]))
        self.assertAlmostEqual(r["factors"]["approach"], .5 * r["factors"]["position"], delta=.01)

    def test_heading_course_divergence(self):
        r = self.track(distance=15, speed=10, course=0, heading=60, seconds=120, mmsi=CN)
        self.assertEqual(r["factors"]["behavior"], .3)
        self.assertTrue(any("原因不明" in x for x in r["reasons"]))
        m = SecurityModel(self.root, CONFIG)
        r = self.track(m, distance=15, speed=10, course=0, heading=60, seconds=120, mmsi=CN, navStatus=3)
        self.assertEqual(r["factors"]["behavior"], 0)
        self.assertTrue(any("受限操纵" in x for x in r["reasons"]))
        m = SecurityModel(self.root, CONFIG)
        r = self.track(m, distance=15, speed=10, course=0, heading=180, seconds=120, mmsi=CN)
        self.assertEqual(r["factors"]["behavior"], 0)
        self.assertTrue(any("倒车" in x for x in r["limitations"]))
        m = SecurityModel(self.root, CONFIG)
        r = self.track(m, distance=15, speed=4, course=0, heading=40, seconds=120, mmsi=CN)
        self.assertEqual(r["factors"]["behavior"], 0, "低速时 40° 偏角在风流压允许范围内")

    # ---------- 行为 ----------
    def test_reported_motion_inconsistent_with_positions(self):
        # 船位不动却报告 10 kn 稳定航向。
        r = self.track(distance=15, speed=10, course=0, seconds=300, mmsi=CN, sogValidation="一致")
        self.assertEqual(r["factors"]["behavior"], .6)
        self.assertTrue(any("不一致" in x for x in r["reasons"]))
        self.assertEqual(r["confidence"], "低")

    def test_ais_gap_then_reappear(self):
        self.model.evaluate(self.vessel(20, speed=0), now=1000)
        r = self.model.evaluate(self.vessel(20, speed=0, receivedAt=3000), now=3000)
        self.assertEqual(r["factors"]["behavior"], .7)
        self.assertTrue(any("静默" in x for x in r["reasons"]))
        r = self.track(distance=20, speed=0, start=3060, seconds=1680, step=60)
        self.assertTrue(any("静默" in x for x in r["reasons"]))
        r = self.model.evaluate(self.vessel(20, speed=0, receivedAt=4810), now=4810)
        self.assertFalse(any("静默" in x for x in r["reasons"]), "静默记忆超过 30 分钟后消失")

    def test_speed_mismatch_for_type(self):
        r = self.track(distance=100, speed=25, course=0, seconds=360, mmsi=CN, vesselType="捕捞船")
        self.assertTrue(any("典型上限" in x for x in r["reasons"]))

    def test_history_duplicates_gaps_and_low_speed_loiter(self):
        v = self.vessel(8, speed=1, mmsi=CN)
        self.model.evaluate(v, now=1000)
        self.model.evaluate(v, now=1100)
        self.assertEqual(len(self.model.history[v["mmsi"]]), 1)
        r = self.track(distance=8, speed=1, mmsi=CN, start=1030, seconds=600)
        self.assertGreaterEqual(r["loiterMinutes"], 10)
        self.assertEqual(r["factors"]["behavior"], 1)
        r = self.model.evaluate(self.vessel(8, speed=1, mmsi=CN, receivedAt=1900), now=1900)
        self.assertEqual(r["samples"], 1)
        self.assertEqual(r["loiterMinutes"], 0)

    def test_repeated_large_turns_only_count_while_underway(self):
        for offset, cog in [(0, 0), (30, 90), (60, 180)]:
            r = self.model.evaluate(self.vessel(20, course=cog, mmsi=CN, receivedAt=1000 + offset), now=1000 + offset)
        self.assertEqual(r["turnCount"], 2)
        self.assertEqual(r["factors"]["behavior"], .5)

    # ---------- 邻船 ----------
    def test_cluster_of_same_country(self):
        alone = self.model.evaluate(self.vessel(40, speed=8, course=0, mmsi=VN, vesselType="捕捞船"), now=1000)
        m = SecurityModel(self.root, CONFIG)
        for i in range(1, 5):
            m.evaluate(self.vessel(40, speed=8, course=0, north=i * .4, mmsi=VN + i, vesselType="捕捞船"), now=1000)
        group = m.evaluate(self.vessel(40, speed=8, course=0, mmsi=VN, vesselType="捕捞船"), now=1000)
        self.assertGreater(group["factors"]["cluster"], .4)
        self.assertGreater(group["score"], alone["score"])
        self.assertEqual(len([n for n in group["neighbors"] if n["role"] == "集群"]), 4)

    def test_cargo_neighbors_do_not_cluster(self):
        for i in range(1, 5):
            self.model.evaluate(self.vessel(40, speed=8, course=0, north=i * .4, mmsi=VN + i, vesselType="货船"), now=1000)
        r = self.model.evaluate(self.vessel(40, speed=8, course=0, mmsi=VN, vesselType="捕捞船"), now=1000)
        self.assertEqual(r["factors"]["cluster"], 0)

    def test_escorted_fishing_vessel(self):
        self.model.evaluate(self.vessel(40, speed=0, north=3, mmsi=VN + 1, vesselType="执法/公务船"), now=1000)
        r = self.model.evaluate(self.vessel(40, speed=0, mmsi=VN, vesselType="捕捞船"), now=1000)
        self.assertEqual(r["identity"]["typeFactor"], .8)
        self.assertTrue(any("护渔" in x for x in r["reasons"]))

    def test_foreign_warship_near_own_fishing_boat(self):
        self.model.evaluate(self.vessel(80, speed=0, north=1, mmsi=CN, vesselType="捕捞船"), now=1000)
        r = self.model.evaluate(self.vessel(80, speed=0, mmsi=US, vesselType="军舰"), now=1000)
        self.assertGreater(r["factors"]["behavior"], .5)
        self.assertEqual(r["ruleLevel"], "warning")
        self.assertTrue(any("贴近" in x for x in r["rules"]))

    def test_own_force_changes_priority_not_score(self):
        alone = self.model.evaluate(self.vessel(30, speed=0, mmsi=VN, vesselType="执法/公务船"), now=1000)
        self.assertEqual(alone["priority"], alone["score"])
        self.assertIn("未见我方力量", alone["controlNote"])
        m = SecurityModel(self.root, CONFIG)
        m.evaluate(self.vessel(30, speed=0, north=2, mmsi=CN, vesselType="执法/公务船"), now=1000)
        watched = m.evaluate(self.vessel(30, speed=0, mmsi=VN, vesselType="执法/公务船"), now=1000)
        self.assertEqual(watched["score"], alone["score"])
        self.assertLess(watched["priority"], watched["score"])
        self.assertFalse(watched["standoff"])
        m.evaluate(self.vessel(30, speed=0, north=.5, mmsi=CN + 1, vesselType="军舰"), now=1000)
        close = m.evaluate(self.vessel(30, speed=0, mmsi=VN, vesselType="执法/公务船"), now=1000)
        self.assertTrue(close["standoff"])
        self.assertEqual(close["score"], alone["score"])

    def test_stale_neighbors_and_forget(self):
        self.model.evaluate(self.vessel(30, speed=0, north=1, mmsi=CN, vesselType="捕捞船"), now=1000)
        r = self.model.evaluate(self.vessel(30, speed=0, mmsi=VN, receivedAt=1200), now=1200)
        self.assertEqual(r["neighborCount"], 0)
        self.model.forget(CN)
        self.assertNotIn(CN, self.model.snapshots)

    # ---------- 状态与配置 ----------
    def test_delayed_positions_disable_prediction_and_expiry_clears_state(self):
        v = self.vessel()
        self.model.evaluate(v, now=1000)
        r = self.model.evaluate(v, now=1121)
        self.assertEqual(r["confidence"], "低")
        self.assertIsNone(r["dcpaNm"])
        self.assertEqual(r["entryMinutes"], {})
        self.assertEqual(r["factors"]["approach"], 0)
        r = self.model.evaluate(v, now=1600)
        self.assertEqual(r["level"], "unknown")
        self.assertNotIn(v["mmsi"], self.model.history)

    def test_upgrade_downgrade_confirmation(self):
        v = self.vessel(10, course=90, mmsi=CN, vesselType="货船")
        r = self.model.evaluate(v, now=1000)
        self.assertEqual(r["pendingLevel"], "attention")
        self.assertEqual(r["level"], "normal")
        self.assertEqual(self.model.evaluate(v, now=1030)["level"], "attention")
        far = self.vessel(230, course=90, mmsi=CN, vesselType="货船", receivedAt=1031)
        r = self.model.evaluate(far, now=1031)
        self.assertEqual(r["level"], "attention")
        self.assertEqual(r["pendingLevel"], "normal")
        self.assertEqual(self.model.evaluate(far, now=1151)["level"], "normal")

    def test_missing_regions_report_unavailable(self):
        with tempfile.TemporaryDirectory() as folder:
            m = SecurityModel(Path(folder), CONFIG)
            self.assertFalse(m.metadata()["available"])
            self.assertEqual(m.evaluate(self.vessel(), now=1000)["level"], "unknown")

    def test_shipped_config_is_complete(self):
        config = load_config(CONFIG)
        self.assertEqual(config["score"]["thresholds"]["urgent"], 75)

    def test_config_validation(self):
        base = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        def edit(section, key, value):
            config = json.loads(json.dumps(base, ensure_ascii=False))
            if value is None:
                del config[section][key]
            else:
                config[section][key] = value
            return config
        invalid = [
            edit("score", "thresholds", {"attention": 25, "warning": 20, "urgent": 75}),
            edit("score", "identityFloor", 1.5),
            edit("data", "freshSeconds", 700),
            edit("approach", "predictionMinutes", 500),
            edit("behavior", "loiterScore", 2),
            edit("behavior", "loiterMinutes", None),
            edit("behavior", "bogus", 1),
            edit("position", "curve", [[0, 1], [24, .5], [12, .8]]),
            edit("identity", "ownGroups", ["nowhere"]),
            edit("rules", "foreignInsideLevel", "severe"),
            edit("rules", "unknownFlagIsForeign", "yes"),
            edit("neighbors", "distanceScaleNm", 0),
            edit("neighbors", "radiusNm", -1),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            for config in invalid:
                path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(path)


if __name__ == "__main__":
    unittest.main()
