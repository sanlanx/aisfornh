"""岛礁安防威胁度模型：态势（位置、运动、船首向、行为、外方集群）× 身份（船型、船旗）。

威胁度 = 100 × S × (identityFloor + (1 − identityFloor) × I)，等级取分数阈值与硬规则下限中较高者。
附近的我方船只不降低威胁度，只降低处置优先级。参数全部在 security_model.yaml，编号与 README 对应。

区域来自现有 zones.geojson；距离/航迹在南海区域 AEQD 投影中近似计算。
分层在他国 24 海里处收住：不在任何分层里的船（200 海里外，或在他国 24 海里内）位置因子为 0，
逗留、作业、漂航、静默等按距离判断的行为也不计分；到轮廓的实际距离仍照常报告。
预测为最长 6 小时的匀速航迹，不外推未来机动。所有内部距离单位为米。
"""
from __future__ import annotations

import json
import math
import time
from collections import deque, namedtuple
from pathlib import Path

import yaml
from pyproj import Geod, Transformer
from shapely import STRtree, get_coordinates, make_valid, shortest_line, union_all
from shapely.geometry import LineString, Point, shape
from shapely.ops import transform

try:
    from hifleet.flags import flag_info  # 作为 hifleet 包导入（server.py、测试）
except ImportError:
    from flags import flag_info

NM = 1852.0
LEVELS = ("normal", "attention", "warning", "urgent")
LABELS = {"normal": "常态", "attention": "关注", "warning": "预警", "urgent": "紧急", "unknown": "待评估"}
SIDES = {"own_force": "我方力量", "own_civil": "我方民船", "concern": "关注方", "neutral": "中立", "unknown": "未知"}
OWN_SIDES = ("own_force", "own_civil")
CONFIDENCE = ("低", "中", "高")

# 配置文件的完整键集合：缺项或多出未知项都拒绝启动，避免拼写错误被静默忽略。
SCHEMA = {
    "score": {"identityFloor", "situationWeights", "thresholds", "upgradeSeconds", "downgradeSeconds"},
    "data": {"freshSeconds", "staleSeconds", "historyMinutes", "sampleSeconds"},
    "position": {"curve"},
    "approach": {"predictionMinutes", "predictionStepMinutes", "minSpeedKn", "timeScaleMinutes",
                 "entry24Factor", "cpaScaleNm", "closingReportKn"},
    "heading": {"lowSpeedKn", "rayNm", "lowSpeedFloor", "turnWindowMinutes", "turnTowardDeg",
                "turnTowardMaxOffsetDeg", "turnTowardFactor"},
    "behavior": {
        "loiterSpeedKn", "loiterMinutes", "loiterZoneNm", "loiterScore", "loiterScoreInner",
        "turnDeg", "turnCount", "turnMinSpeedKn", "turnScore",
        "workSpeedKn", "workMinutes", "workScore",
        "typicalMaxSpeedKn", "mismatchRatio", "mismatchMinutes", "mismatchScore",
        "driftMinSpeedKn", "maxCurrentKn", "driftMarginDeg", "driftWindowMinutes", "driftMinSamples",
        "driftZoneNm", "driftScore", "headingStuckDeg", "headingStuckCogDeg", "reverseMinDeg",
        "towTypes", "towDistanceNm", "towSpeedDiffKn", "towCourseDiffDeg", "driftExplainedNavStatus",
        "kinematicMinSeconds", "kinematicMaxSeconds", "kinematicSteadyDeg", "kinematicSpeedDiffKn",
        "kinematicSpeedDiffRatio", "kinematicCourseDiffDeg", "jumpSpeedKn", "kinematicMinCount",
        "kinematicScore",
        "gapMinutes", "gapZoneNm", "gapScore", "gapMemoryMinutes", "gapForgetHours",
        "protectTypes", "protectWeights",
    },
    "neighbors": {
        "radiusNm", "distanceScaleNm", "gridDeg", "clusterSaturation", "clusterSameCountry",
        "clusterSameGroup", "clusterCourseDiffDeg", "clusterSpeedDiffKn", "clusterLoose",
        "clusterExcludeTypes", "escortTargetTypes", "escortTypes", "escortNm", "escortTypeFactor",
        "controlWeights", "controlMaxReduction", "standoffTypes", "standoffNm", "standoffBoost",
    },
    "identity": {"typeFactors", "flagGroups", "otherFlagFactor", "unknownFlagFactor", "ownGroups",
                 "ownForceTypes", "concernGroups"},
    "rules": {"sensitiveTypes", "sensitiveEntryMinutes", "foreignInsideLevel", "foreignInsideTransitExempt",
              "foreignEntryMinutes", "dredgeTypes", "closeApproachNm", "closeApproachMinutes",
              "foreignLoiterLevel", "harassTypes", "harassTargetTypes", "harassNm", "unknownFlagIsForeign"},
    "confidence": {"highObservedMinutes", "unknownTypeCap", "anomalyDowngrade"},
}

# 历史样本。kin 为与较早船位推算结果的不一致类型：None / "speed" / "course" / "jump"。
Sample = namedtuple("Sample", "t sog cog heading dist x y bearing kin")


def number(value, low=-math.inf, high=math.inf):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) and low <= value <= high else None
    except (TypeError, ValueError):
        return None


def angle_difference(a, b):
    return abs((a - b + 180) % 360 - 180)


def spread(angles):
    """一组角度两两之间的最大差值。"""
    return max((angle_difference(a, b) for a in angles for b in angles), default=0.)


def circular_mean(*angles):
    return math.degrees(math.atan2(sum(math.sin(math.radians(a)) for a in angles),
                                   sum(math.cos(math.radians(a)) for a in angles))) % 360


def json_load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def zone_distance(geo):
    """按分层判断用的距离：不在我方分层里（含他国 24 海里内）时视为无穷远。"""
    return geo["distanceNm"] if geo["band"] is not None else math.inf


def run_minutes(samples, predicate):
    """从最新样本往前，连续满足条件的时长（分钟）。"""
    run = []
    for s in reversed(samples):
        if not predicate(s):
            break
        run.append(s)
    return (run[0].t - run[-1].t) / 60 if len(run) > 1 else 0.


def _check_numbers(node, where):
    """所有数值必须是非负有限数；布尔值单独校验。"""
    if isinstance(node, dict):
        for key, value in node.items():
            _check_numbers(value, f"{where}.{key}" if where else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _check_numbers(value, f"{where}[{i}]")
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        if not math.isfinite(node) or node < 0:
            raise ValueError(f"{where} 必须是非负有限数")


def load_config(path):
    path = Path(path)
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"无法读取 {path.name}: {exc}") from exc
    if not isinstance(config, dict) or set(config) != set(SCHEMA):
        raise ValueError(f"{path.name} 顶层必须且只能包含: {', '.join(SCHEMA)}")
    for section, keys in SCHEMA.items():
        got = config[section]
        if not isinstance(got, dict) or set(got) != keys:
            got = set(got) if isinstance(got, dict) else set()
            raise ValueError(f"{section} 配置项不匹配：缺少 {sorted(keys - got)}，未知 {sorted(got - keys)}")
    _check_numbers(config, "")

    score, data = config["score"], config["data"]
    weights = score["situationWeights"]
    if set(weights) != {"position", "approach", "behavior", "cluster"} or any(v > 1 for v in weights.values()):
        raise ValueError("situationWeights 必须包含 position/approach/behavior/cluster，且位于 0–1")
    if score["identityFloor"] > 1:
        raise ValueError("identityFloor 必须位于 0–1")
    t = score["thresholds"]
    if set(t) != {"attention", "warning", "urgent"} or not 0 < t["attention"] < t["warning"] < t["urgent"] <= 100:
        raise ValueError("等级阈值必须递增且位于 0–100")
    if data["freshSeconds"] >= data["staleSeconds"]:
        raise ValueError("freshSeconds 必须小于 staleSeconds")
    if not 0 < data["historyMinutes"] <= 120:
        raise ValueError("历史最长 120 分钟")

    curve = config["position"]["curve"]
    if (not isinstance(curve, list) or len(curve) < 2 or any(not isinstance(p, list) or len(p) != 2 for p in curve)
            or curve[0][0] != 0 or any(a[0] >= b[0] for a, b in zip(curve, curve[1:]))
            or any(p[1] > 1 for p in curve)):
        raise ValueError("position.curve 必须是从 0 开始、距离递增的 [距离, P] 列表，P 位于 0–1")

    ap, hd, bh, nb = config["approach"], config["heading"], config["behavior"], config["neighbors"]
    if not 0 < ap["predictionMinutes"] <= 360:
        raise ValueError("预测最长 360 分钟")
    for where, value in [("predictionStepMinutes", ap["predictionStepMinutes"]),
                         ("timeScaleMinutes", ap["timeScaleMinutes"]), ("cpaScaleNm", ap["cpaScaleNm"]),
                         ("distanceScaleNm", nb["distanceScaleNm"]), ("gridDeg", nb["gridDeg"]),
                         ("clusterSaturation", nb["clusterSaturation"]), ("sampleSeconds", data["sampleSeconds"])]:
        if value <= 0:
            raise ValueError(f"{where} 必须大于 0")
    for section in (ap, hd, bh, nb):
        for key, value in section.items():
            if key.endswith(("Score", "Factor", "Floor", "Inner", "Reduction")) and value > 1:
                raise ValueError(f"{key} 必须位于 0–1")
    for key in ("loiterMinutes", "workMinutes", "mismatchMinutes", "driftWindowMinutes"):
        if bh[key] > data["historyMinutes"]:
            raise ValueError(f"{key} 不能超过历史窗口 historyMinutes")
    if hd["turnWindowMinutes"] > data["historyMinutes"]:
        raise ValueError("turnWindowMinutes 不能超过历史窗口 historyMinutes")
    if bh["kinematicMinSeconds"] >= bh["kinematicMaxSeconds"]:
        raise ValueError("kinematicMinSeconds 必须小于 kinematicMaxSeconds")
    if any(not isinstance(r, list) or len(r) != 2 or r[0] > r[1] for r in bh["workSpeedKn"].values()):
        raise ValueError("workSpeedKn 每项必须是 [下限, 上限]")
    if "default" not in bh["protectWeights"]:
        raise ValueError("protectWeights 必须包含 default")

    ident = config["identity"]
    if any(v > 1 for v in ident["typeFactors"].values()) or not {"未知类型", "其他船舶"} <= set(ident["typeFactors"]):
        raise ValueError("typeFactors 位于 0–1，且必须包含“未知类型”和“其他船舶”")
    groups = ident["flagGroups"]
    if (not isinstance(groups, list)
            or any(not isinstance(g, dict) or set(g) != {"key", "label", "factor", "countries"} or g["factor"] > 1
                   or not isinstance(g["countries"], list) for g in groups)):
        raise ValueError("flagGroups 每项必须包含 key/label/factor/countries，factor 位于 0–1")
    keys = [g["key"] for g in groups]
    if len(set(keys)) != len(keys) or {"unknown", "other"} & set(keys):
        raise ValueError("flagGroups 的 key 不能重复，也不能使用保留字 unknown / other")
    if not set(ident["ownGroups"]) | set(ident["concernGroups"]) <= set(keys):
        raise ValueError("ownGroups / concernGroups 引用了不存在的船旗分组")
    if set(ident["ownGroups"]) & set(ident["concernGroups"]):
        raise ValueError("同一船旗分组不能既是我方又是关注方")
    if ident["otherFlagFactor"] > 1 or ident["unknownFlagFactor"] > 1:
        raise ValueError("船旗系数必须位于 0–1")

    rules = config["rules"]
    if rules["foreignInsideLevel"] not in LEVELS or rules["foreignLoiterLevel"] not in LEVELS:
        raise ValueError(f"规则等级必须是 {', '.join(LEVELS)} 之一")
    if config["confidence"]["unknownTypeCap"] not in CONFIDENCE:
        raise ValueError("unknownTypeCap 必须是 高 / 中 / 低")
    for where, value in [("unknownFlagIsForeign", rules["unknownFlagIsForeign"]),
                         ("anomalyDowngrade", config["confidence"]["anomalyDowngrade"])]:
        if not isinstance(value, bool):
            raise ValueError(f"{where} 必须是 true / false")
    return config


class SecurityModel:
    def __init__(self, root: Path, config_path: Path | None = None):
        self.config = load_config(config_path or Path(root) / "security_model.yaml")
        # 国家代码 → 船旗分组；倒序写入，让配置里靠前的分组优先。
        self.flag_groups = {code: g for g in reversed(self.config["identity"]["flagGroups"]) for code in g["countries"]}
        self.history, self.states, self.cache, self.gaps = {}, {}, {}, {}
        self.snapshots, self.grid = {}, {}   # 邻船索引：MMSI → 最近一次评估的摘要；网格 → MMSI 集合
        self.last_seen, self.pruned_at = {}, 0.
        self.error = None
        self.geod = Geod(ellps="WGS84")
        crs = "+proj=aeqd +lat_0=13 +lon_0=114 +datum=WGS84 +units=m"
        self.forward = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
        self.inverse = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform
        self.islands, self.targets, self.bands, self.areas = [], [], {}, {}
        try:
            coast = json_load(Path(root) / "coastline.geojson")
            for i, feature in enumerate(coast["features"]):
                geom = transform(self.forward, make_valid(shape(feature["geometry"]))).simplify(15)
                if geom.is_empty:
                    continue
                props = feature.get("properties", {})
                self.islands.append(geom)
                self.targets.append({"id": f"outline-{i + 1}", "name": props.get("name") or f"{props.get('group', '岛礁')}轮廓 #{i + 1}"})
            if not self.islands:
                raise ValueError("没有可用岛礁轮廓")
            self.tree = STRtree(self.islands)
            zones = json_load(Path(root) / "zones.geojson")
            for feature in zones["features"]:
                band = feature["properties"]["band"]
                self.bands[band] = transform(self.forward, make_valid(shape(feature["geometry"])))
            if set(self.bands) != {0, 12, 24, 200} or any(g.is_empty for g in self.bands.values()):
                raise ValueError("区域文件缺少 0/12/24/200 分区")
            for band in (12, 24, 200):
                self.areas[band] = union_all([g for b, g in self.bands.items() if b <= band])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.error = f"岛礁区域不可用: {exc}"

    def metadata(self):
        return {"version": "2.0", "available": self.error is None, "error": self.error,
                "config": self.config, "targetCount": len(self.islands),
                "note": "基于 AIS 的岛礁安防威胁度评分，用于排序关注优先级，非敌意认定；"
                        "船旗按 MMSI 推断，距离为区域投影近似，分区非法律界线。"}

    def forget(self, mmsi):
        """船位过期时清除状态。保留最后出现时间，用于识别 AIS 静默后重现。"""
        for store in (self.history, self.states, self.cache, self.gaps):
            store.pop(mmsi, None)
        snap = self.snapshots.pop(mmsi, None)
        if snap is not None:
            self.grid.get(snap["cell"], set()).discard(mmsi)

    def _cell(self, lat, lon):
        g = self.config["neighbors"]["gridDeg"]
        return math.floor(lat / g), math.floor(lon / g)

    def _store_snapshot(self, key, snap):
        old = self.snapshots.get(key)
        if old is not None and old["cell"] != snap["cell"]:
            self.grid.get(old["cell"], set()).discard(key)
        self.grid.setdefault(snap["cell"], set()).add(key)
        self.snapshots[key] = snap

    def _neighbors(self, key, lat, lon, xy, now):
        """radiusNm 内、数据新鲜的邻船，按距离排序；信息取邻船上一次评估的结果。"""
        nc = self.config["neighbors"]
        g, radius = nc["gridDeg"], nc["radiusNm"]
        dlat = radius / 60
        dlon = dlat / max(.1, math.cos(math.radians(lat)))
        found = []
        for i in range(math.floor((lat - dlat) / g), math.floor((lat + dlat) / g) + 1):
            for j in range(math.floor((lon - dlon) / g), math.floor((lon + dlon) / g) + 1):
                for other in self.grid.get((i, j), ()):
                    snap = self.snapshots[other]
                    if other == key or now - snap["t"] > self.config["data"]["freshSeconds"]:
                        continue
                    distance = math.hypot(snap["x"] - xy[0], snap["y"] - xy[1]) / NM
                    if distance <= radius:
                        found.append({**snap, "mmsi": other, "distanceNm": distance,
                                      "w": math.exp(-distance / nc["distanceScaleNm"])})
        return sorted(found, key=lambda n: n["distanceNm"])

    def _identity(self, vessel):
        ic = self.config["identity"]
        flag = vessel.get("flag") or flag_info(vessel.get("mmsi"))
        code = flag.get("code")
        group = self.flag_groups.get(code)
        if code is None:
            gkey, glabel, cflag = "unknown", "未知船旗", ic["unknownFlagFactor"]
        elif group is None:
            gkey, glabel, cflag = "other", "其他国家", ic["otherFlagFactor"]
        else:
            gkey, glabel, cflag = group["key"], group["label"], group["factor"]
        vtype = vessel.get("vesselType") or "未知类型"
        factors = ic["typeFactors"]
        if gkey in ic["ownGroups"]:
            side = "own_force" if vtype in ic["ownForceTypes"] else "own_civil"
        elif gkey == "unknown":
            side = "unknown"
        else:
            side = "concern" if gkey in ic["concernGroups"] else "neutral"
        foreign = side in ("concern", "neutral") or (side == "unknown" and self.config["rules"]["unknownFlagIsForeign"])
        return {"code": code, "country": flag.get("name") or "未知", "group": gkey, "groupLabel": glabel,
                "flagFactor": cflag, "type": vtype, "typeFactor": factors.get(vtype, factors["其他船舶"]),
                "side": side, "sideLabel": SIDES[side], "foreign": foreign}

    def _position(self, distance):
        curve = self.config["position"]["curve"]
        for (d0, p0), (d1, p1) in zip(curve, curve[1:]):
            if distance <= d1:
                return p0 + (p1 - p0) * (max(distance, d0) - d0) / (d1 - d0)
        return 0.

    def _level(self, key, desired, now, immediate=False):
        sc = self.config["score"]
        state = self.states.setdefault(key, {"level": "normal", "pending": None, "since": now})
        if desired == state["level"]:
            state["pending"] = None
        elif immediate and LEVELS.index(desired) > LEVELS.index(state["level"]):
            state.update(level=desired, pending=None)
        else:
            if state["pending"] != desired:
                state.update(pending=desired, since=now)
            upgrade = LEVELS.index(desired) > LEVELS.index(state["level"])
            if now - state["since"] >= sc["upgradeSeconds" if upgrade else "downgradeSeconds"]:
                state.update(level=desired, pending=None)
        return state

    def _history(self, key, now, stamp, geo, xy, sog, cog, heading):
        dc, bc = self.config["data"], self.config["behavior"]
        samples = self.history.setdefault(key, deque(maxlen=600))
        if now - stamp <= dc["freshSeconds"]:
            # 两个数据源的重复推送、静态资料刷新不积累观察时长；接收中断则重新开始连续观察。
            if samples and stamp - samples[-1].t > dc["freshSeconds"]:
                samples.clear()
            if not samples or stamp - samples[-1].t >= dc["sampleSeconds"]:
                last = self.last_seen.get(key)
                if last is not None and stamp - last > bc["gapMinutes"] * 60 and zone_distance(geo) <= bc["gapZoneNm"]:
                    self.gaps[key] = (stamp + bc["gapMemoryMinutes"] * 60, (stamp - last) / 60)
                if last is None or stamp > last:
                    self.last_seen[key] = stamp
                kin = self._kinematic(samples, stamp, sog, cog, xy)
                samples.append(Sample(stamp, sog, cog, heading, zone_distance(geo), xy[0], xy[1], geo["bearing"], kin))
        cutoff = now - dc["historyMinutes"] * 60
        while samples and samples[0].t < cutoff:
            samples.popleft()
        if now - self.pruned_at > 600:
            self.pruned_at = now
            forget_before = now - bc["gapForgetHours"] * 3600
            self.last_seen = {k: t for k, t in self.last_seen.items() if t >= forget_before}
        return list(samples)

    def _kinematic(self, samples, stamp, sog, cog, xy):
        """用较早船位推算航速、航向，与报告的 SOG / COG 比较（同一船位序列内部的一致性）。"""
        bc = self.config["behavior"]
        anchor = next((s for s in reversed(samples) if stamp - s.t >= bc["kinematicMinSeconds"]), None)
        if anchor is None or stamp - anchor.t > bc["kinematicMaxSeconds"] or sog is None or anchor.sog is None:
            return None
        dt = stamp - anchor.t
        dx, dy = xy[0] - anchor.x, xy[1] - anchor.y
        derived = math.hypot(dx, dy) / NM / (dt / 3600)
        if derived > bc["jumpSpeedKn"]:
            return "jump"
        reported = (sog + anchor.sog) / 2
        steady = cog is not None and anchor.cog is not None and angle_difference(cog, anchor.cog) <= bc["kinematicSteadyDeg"]
        stationary = max(sog, anchor.sog) < self.config["approach"]["minSpeedKn"]
        # 转向中位移比航程短，推算航速会偏低，只检查船位跳变。
        if not (steady or stationary):
            return None
        if abs(derived - reported) > max(bc["kinematicSpeedDiffKn"], bc["kinematicSpeedDiffRatio"] * reported):
            return "speed"
        if steady and reported >= bc["driftMinSpeedKn"]:
            course = math.degrees(math.atan2(dx, dy)) % 360
            if angle_difference(course, circular_mean(cog, anchor.cog)) > bc["kinematicCourseDiffDeg"]:
                return "course"
        return None

    def _drift(self, samples, nav_status, neighbors):
        """船首向与对地航向持续背离：先排除风流压、传感器、倒车、拖带，返回 (类别, 说明) 或 None。"""
        bc = self.config["behavior"]
        last_t = samples[-1].t
        window = [s for s in samples if s.t >= last_t - bc["driftWindowMinutes"] * 60 and s.heading is not None
                  and s.cog is not None and s.sog is not None and s.sog >= bc["driftMinSpeedKn"]]

        def allowed(s):
            # 横流造成的最大偏角约为 asin(海流 / 航速)，再加余量；船越慢允许越大。
            return math.degrees(math.asin(min(1., bc["maxCurrentKn"] / s.sog))) + bc["driftMarginDeg"]

        over = [s for s in window if angle_difference(s.heading, s.cog) > allowed(s)]
        if len(over) < bc["driftMinSamples"]:
            return None
        last = window[-1]
        diff = angle_difference(last.heading, last.cog)
        if (spread([s.heading for s in window]) < bc["headingStuckDeg"]
                and spread([s.cog for s in window]) > bc["headingStuckCogDeg"]):
            return "limit", "船首向长时间不变而对地航向在变，疑似船首向传感器卡死"
        if diff >= bc["reverseMinDeg"]:
            return "limit", f"船首向与对地航向相差约 {diff:.0f}°，疑似倒车或罗经安装方向配置错误"
        if nav_status in bc["driftExplainedNavStatus"]:
            return "note", f"船首向与对地航向背离约 {diff:.0f}°，AIS 导航状态为受限操纵，按作业或拖带处理"
        for n in neighbors:
            if (n["type"] in bc["towTypes"] and n["distanceNm"] <= bc["towDistanceNm"]
                    and n["sog"] is not None and n["cog"] is not None
                    and abs(n["sog"] - last.sog) < bc["towSpeedDiffKn"]
                    and angle_difference(n["cog"], last.cog) < bc["towCourseDiffDeg"]):
                return "note", (f"船首向与对地航向背离约 {diff:.0f}°，{n['distanceNm']:.1f} 海里处有"
                                f"{n['type']} {n['name'] or n['mmsi']} 同速同向，按被拖带处理")
        return "score", f"船首向与对地航向持续背离约 {diff:.0f}°（风流压允许约 {allowed(last):.0f}°），原因不明"

    def _turn_toward(self, samples):
        """转向先兆：窗口内船头明显转向最近轮廓，而对地航向还没跟上。返回 (分钟, 转向角) 或 None。"""
        hc, ac = self.config["heading"], self.config["approach"]
        last_t = samples[-1].t
        window = [s for s in samples if s.t >= last_t - hc["turnWindowMinutes"] * 60
                  and s.heading is not None and s.bearing is not None]
        if len(window) < 2:
            return None
        first, last = window[0], window[-1]
        before = angle_difference(first.heading, first.bearing)
        after = angle_difference(last.heading, last.bearing)
        cog_following = (last.cog is not None and last.sog is not None and last.sog >= ac["minSpeedKn"]
                         and angle_difference(last.cog, last.bearing) <= hc["turnTowardMaxOffsetDeg"])
        if before - after >= hc["turnTowardDeg"] and after <= hc["turnTowardMaxOffsetDeg"] and not cog_following:
            return (last.t - first.t) / 60, before - after
        return None

    def evaluate(self, vessel, now=None):
        now = time.time() if now is None else now
        c = self.config
        ap, hc, bc, nc, rc = c["approach"], c["heading"], c["behavior"], c["neighbors"], c["rules"]
        key = vessel["mmsi"]
        lat, lon = number(vessel.get("latitude"), -90, 90), number(vessel.get("longitude"), -180, 180)
        stamp = number(vessel.get("receivedAt"), 0, now + 5)
        age = max(0, now - stamp) if stamp is not None else None
        if self.error or lat is None or lon is None or age is None or age >= c["data"]["staleSeconds"]:
            self.forget(key)
            return {"level": "unknown", "label": LABELS["unknown"], "score": None, "priority": None,
                    "confidence": "低", "dataAgeSeconds": round(age) if age is not None else None,
                    "reasons": [self.error or "船位缺失、无效或已过期"], "limitations": [], "evaluatedAt": now}

        fresh = age <= c["data"]["freshSeconds"]
        sog = number(vessel.get("sog"), 0, 102.2)
        cog = number(vessel.get("cog"), 0, 359.999999)
        heading = number(vessel.get("heading"), 0, 359.999999)
        # 静态资料更新复用几何；时间状态、历史和邻船仍重新评估。
        signature = (lat, lon, sog, cog, heading)
        cached = self.cache.get(key)
        if cached and cached[0] == signature:
            geo = cached[1]
        else:
            geo = self._geometry(lat, lon, sog, cog, heading)
            self.cache[key] = (signature, geo)
        xy = self.forward(lon, lat)
        ident = self._identity(vessel)
        vtype, foreign, side = ident["type"], ident["foreign"], ident["side"]
        samples = self._history(key, now, stamp, geo, xy, sog, cog, heading)
        neighbors = self._neighbors(key, lat, lon, xy, now)
        reasons, limits, rules = [], [], []
        floor = "normal"

        def rule(level, why):
            nonlocal floor
            rules.append(f"{LABELS[level]}：{why}")
            if LEVELS.index(level) > LEVELS.index(floor):
                floor = level

        # 3. 位置因子 P：只在我方分层（地图上的红、橙、绿区）内计分
        d, band = geo["distanceNm"], geo["band"]
        zd = zone_distance(geo)
        inner = band in (0, 12)
        position = self._position(zd)
        # 200 海里内却不在分层里：在他国 24 海里内，或在被它隔开的另一侧海域。
        outside = "位于他国 24 海里收住线外，不在我方分层" if d <= 200 else "位于 200 海里分区外"
        reasons.append({0: "船位位于岛礁轮廓内", 12: "位于 12 海里近域", 24: "位于 12–24 海里重点区域",
                        200: "位于 24–200 海里监测区域"}.get(band, outside)
                       + (f"，距最近轮廓 {d:.1f} 海里" if d > 0 else ""))

        # 4. 运动因子 A：只对区域外的船算进入时间，已在区域内的靠最近会遇判断是否更逼近。
        tau = ap["timeScaleMinutes"]
        moving = fresh and sog is not None and cog is not None and sog >= ap["minSpeedKn"]
        entry = geo["entryMinutes"] if moving else {}
        t12, t24 = entry.get("12"), entry.get("24")
        approach = 0.
        if moving:
            a12 = math.exp(-t12 / tau) if t12 else 0.
            a24 = ap["entry24Factor"] * math.exp(-t24 / tau) if t24 else 0.
            acpa = 0.
            dcpa, tcpa = geo["dcpaNm"], geo["tcpaMinutes"]
            if dcpa is not None and d > 0 and dcpa < d:
                # 乘以“将缩短的距离占当前距离的比例”，平行擦过的船不会因为本来就近而得高分。
                acpa = max(0., 1 - dcpa / ap["cpaScaleNm"]) * math.exp(-tcpa / tau) * (d - dcpa) / d
            approach = max(a12, a24, acpa)
            if a12:
                reasons.append(f"按当前航迹，约 {t12:.1f} 分钟后进入 12 海里区域")
            elif a24:
                reasons.append(f"按当前航迹，约 {t24:.1f} 分钟后进入 24 海里区域")
            if acpa >= .05 and acpa >= max(a12, a24):
                reasons.append(f"预测约 {tcpa:.0f} 分钟后距轮廓 {dcpa:.1f} 海里")
            if inner and geo["closingKn"] is not None and geo["closingKn"] > ap["closingReportKn"]:
                reasons.append(f"正以约 {geo['closingKn']:.1f} kn 接近最近轮廓")

        # 5. 船首向因子
        if fresh and sog is not None and sog < hc["lowSpeedKn"] and geo["headingRayHit"]:
            approach = max(approach, hc["lowSpeedFloor"])
            reasons.append(f"低速状态下船首向指向岛礁轮廓（{hc['rayNm']:g} 海里内）")
        turn = self._turn_toward(samples) if fresh and samples else None
        if turn:
            approach = max(approach, hc["turnTowardFactor"] * position)
            reasons.append(f"近 {turn[0]:.0f} 分钟船首向转向岛礁约 {turn[1]:.0f}°，对地航向尚未跟随")

        # 6. 行为因子 B：各项取最大值
        items = []
        observed = (samples[-1].t - samples[0].t) / 60 if len(samples) > 1 else 0.
        loiter = run_minutes(samples, lambda s: s.sog is not None and s.sog <= bc["loiterSpeedKn"] and s.dist <= bc["loiterZoneNm"])
        loitering = loiter >= bc["loiterMinutes"]
        if loitering:
            zone = "12" if inner else f"{bc['loiterZoneNm']:g}"
            items.append((bc["loiterScoreInner"] if inner else bc["loiterScore"],
                          f"{zone} 海里内低速（≤{bc['loiterSpeedKn']:g} kn）持续约 {loiter:.0f} 分钟"))
        turns = sum(1 for a, b in zip(samples, samples[1:])
                    if a.sog is not None and b.sog is not None and min(a.sog, b.sog) >= bc["turnMinSpeedKn"]
                    and a.cog is not None and b.cog is not None and angle_difference(a.cog, b.cog) >= bc["turnDeg"])
        if turns >= bc["turnCount"] and zd <= bc["loiterZoneNm"]:
            items.append((bc["turnScore"], f"观察窗口内出现 {turns} 次大幅转向（≥{bc['turnDeg']:g}°）"))
        working = False
        if vtype in bc["workSpeedKn"]:
            lo, hi = bc["workSpeedKn"][vtype]
            work = run_minutes(samples, lambda s: s.sog is not None and lo <= s.sog <= hi and s.dist <= 12)
            working = work >= bc["workMinutes"]
            if working:
                items.append((bc["workScore"], f"12 海里内以 {lo:g}–{hi:g} kn 作业航速持续约 {work:.0f} 分钟（{vtype}）"))
        mismatch = False
        if vtype in bc["typicalMaxSpeedKn"]:
            limit = bc["typicalMaxSpeedKn"][vtype] * bc["mismatchRatio"]
            fast = run_minutes(samples, lambda s: s.sog is not None and s.sog > limit)
            mismatch = fast >= bc["mismatchMinutes"]
            if mismatch:
                items.append((bc["mismatchScore"], f"航速持续高于{vtype}典型上限（>{limit:.0f} kn），船型或身份存疑"))
        if samples:
            drift = self._drift(samples, vessel.get("navStatus"), neighbors)
            if drift and drift[0] == "limit":
                limits.append(drift[1])
            elif drift and drift[0] == "score" and zd <= bc["driftZoneNm"]:
                items.append((bc["driftScore"], drift[1]))
            elif drift:
                reasons.append(drift[1])
        kin = [s.kin for s in samples if s.kin]
        anomaly = len(kin) >= bc["kinematicMinCount"]
        if anomaly:
            kinds = "、".join(sorted({{"speed": "航速不符", "course": "航向不符", "jump": "船位跳变"}[k] for k in kin}))
            items.append((bc["kinematicScore"], f"船位与报告运动不一致 {len(kin)} 次（{kinds}），疑似数据异常或伪造"))
        gap = self.gaps.get(key)
        if gap and gap[0] > now:
            items.append((bc["gapScore"], f"AIS 静默约 {gap[1]:.0f} 分钟后重新出现在 {bc['gapZoneNm']:g} 海里内"))
        if foreign and vtype in bc["protectTypes"]:
            civil = [n for n in neighbors if n["side"] == "own_civil"]
            pr = sum(bc["protectWeights"].get(n["type"], bc["protectWeights"]["default"]) * n["w"] for n in civil)
            if pr >= .05:
                items.append((min(1., pr), f"附近有我方民船 {len(civil)} 艘（最近 {civil[0]['distanceNm']:.1f} 海里）"))
        behavior = max((score for score, _ in items), default=0.)
        reasons.extend(why for _, why in sorted(items, key=lambda item: -item[0]))

        # 7. 邻船：护渔编队、外方集群
        roles = {}
        type_factor = ident["typeFactor"]
        if foreign and ident["code"]:
            same = [n for n in neighbors if n["code"] == ident["code"] and n["distanceNm"] <= nc["escortNm"]]
            if vtype in nc["escortTargetTypes"]:
                escort = [n for n in same if n["type"] in nc["escortTypes"]]
                if escort:
                    type_factor = max(type_factor, nc["escortTypeFactor"])
                    roles.update({n["mmsi"]: "护航" for n in escort})
                    reasons.append(f"疑似护渔编队：{escort[0]['distanceNm']:.1f} 海里处有同国{escort[0]['type']}")
            if vtype in nc["escortTypes"]:
                escorted = [n for n in same if n["type"] in nc["escortTargetTypes"]]
                if escorted:
                    roles.update({n["mmsi"]: "伴随" for n in escorted})
                    reasons.append(f"伴随本国{escorted[0]['type']} {len(escorted)} 艘")
        cluster = 0.
        if foreign and vtype not in nc["clusterExcludeTypes"]:
            raw, members = 0., []
            for n in neighbors:
                if n["side"] in OWN_SIDES or n["type"] in nc["clusterExcludeTypes"]:
                    continue
                if ident["code"] and n["code"] == ident["code"]:
                    g = nc["clusterSameCountry"]
                elif n["group"] == ident["group"] and ident["group"] in c["identity"]["concernGroups"]:
                    g = nc["clusterSameGroup"]
                else:
                    continue
                together = (sog is not None and cog is not None and n["sog"] is not None and n["cog"] is not None
                            and min(sog, n["sog"]) >= ap["minSpeedKn"]
                            and angle_difference(cog, n["cog"]) < nc["clusterCourseDiffDeg"]
                            and abs(sog - n["sog"]) < nc["clusterSpeedDiffKn"])
                m = 1. if (loitering and n["loitering"]) or together else nc["clusterLoose"]
                raw += g * m * n["w"]
                members.append(n)
                roles.setdefault(n["mmsi"], "集群")
            cluster = 1 - math.exp(-raw / nc["clusterSaturation"])
            if cluster >= .05:
                reasons.append(f"{nc['radiusNm']:g} 海里内有同国或同组外籍船 {len(members)} 艘（集群强度 {cluster:.2f}）")

        # 8. 身份因子 I；我方力量为 0，只保留安全类告警
        identity = 0. if side == "own_force" else math.sqrt(type_factor * ident["flagFactor"])
        w = c["score"]["situationWeights"]
        situation = 1 - ((1 - w["position"] * position) * (1 - w["approach"] * approach)
                         * (1 - w["behavior"] * behavior) * (1 - w["cluster"] * cluster))
        id_floor = c["score"]["identityFloor"]
        score = round(100 * situation * (id_floor + (1 - id_floor) * identity), 1)

        # 9. 硬规则
        who = f"外籍{vtype}（{ident['country']}）" if vtype != "未知类型" else f"外籍船（{ident['country']}）"
        if foreign and vtype in rc["sensitiveTypes"]:
            if inner:
                rule("urgent", f"{who}位于 12 海里内")
            elif t12 is not None and 0 < t12 <= rc["sensitiveEntryMinutes"]:
                rule("urgent", f"{who}预计 {t12:.0f} 分钟内进入 12 海里")
        if foreign and inner:
            transit = sog is not None and sog > bc["loiterSpeedKn"] and not loitering and not working
            if vtype in rc["foreignInsideTransitExempt"] and transit:
                reasons.append(f"{who}在 12 海里内航行，按过境处理，不触发进入预警")
            else:
                rule(rc["foreignInsideLevel"], f"{who}进入 12 海里")
        if foreign and t12 is not None and 0 < t12 <= rc["foreignEntryMinutes"]:
            rule("warning", f"{who}预计 {t12:.0f} 分钟内进入 12 海里")
        if foreign and vtype in rc["dredgeTypes"] and working:
            rule("warning", f"{who}在 12 海里内低速作业")
        if (moving and geo["dcpaNm"] is not None and d > rc["closeApproachNm"]
                and geo["dcpaNm"] <= rc["closeApproachNm"] and geo["tcpaMinutes"] <= rc["closeApproachMinutes"]):
            own = side in OWN_SIDES
            rule("attention" if own else "urgent", f"预测 {geo['tcpaMinutes']:.0f} 分钟内距岛礁轮廓不足 "
                 f"{rc['closeApproachNm']:g} 海里" + ("（我方船只，按航行安全提示）" if own else ""))
        if foreign and loitering:
            rule(rc["foreignLoiterLevel"], f"{who}在 {bc['loiterZoneNm']:g} 海里内逗留")
        if foreign and vtype in rc["harassTypes"]:
            near = [n for n in neighbors if n["side"] == "own_civil" and n["type"] in rc["harassTargetTypes"]
                    and n["distanceNm"] <= rc["harassNm"]]
            if near:
                roles.update({n["mmsi"]: "被贴近" for n in near})
                rule("warning", f"{who}在 {near[0]['distanceNm']:.1f} 海里内贴近我方{near[0]['type']} {len(near)} 艘，"
                     "可能实施驱离或登临")

        # 我方力量的等级只由硬规则（航行安全）决定，分数仅供参考。
        desired = "normal"
        for level, threshold in c["score"]["thresholds"].items():
            if side != "own_force" and score >= threshold and LEVELS.index(level) > LEVELS.index(desired):
                desired = level
        if LEVELS.index(floor) > LEVELS.index(desired):
            desired = floor
        state = self._level(key, desired, now, immediate=floor != "normal")

        # 7.9–7.10 处置优先级：我方船只只影响这里，不改威胁度
        control, standoff, priority, control_note = 0., [], score, None
        if foreign:
            ours = [n for n in neighbors if n["side"] in OWN_SIDES and n["type"] in nc["controlWeights"]]
            control = 1 - math.exp(-sum(nc["controlWeights"][n["type"]] * n["w"] for n in ours))
            for n in ours:
                roles.setdefault(n["mmsi"], "我方管控")
            if vtype in nc["standoffTypes"]:
                standoff = [n for n in neighbors if n["side"] == "own_force" and n["distanceNm"] <= nc["standoffNm"]]
                for n in standoff:
                    roles[n["mmsi"]] = "对峙"
            priority = score * (1 - nc["controlMaxReduction"] * control)
            if standoff:
                priority = min(100., priority * nc["standoffBoost"])
            control_note = (f"AIS 可见我方船只 {len(ours)} 艘，管控度 {control:.2f}" if ours
                            else f"{nc['radiusNm']:g} 海里内 AIS 未见我方力量")
            if standoff:
                control_note += f"；与我方{standoff[0]['type']}相距 {standoff[0]['distanceNm']:.1f} 海里，处于对峙"

        if observed < bc["loiterMinutes"]:
            limits.append("历史观察不足，逗留与机动特征尚不完整")
        if sog is None or (sog >= ap["minSpeedKn"] and cog is None):
            limits.append("航速或对地航向缺失，无法预测接近轨迹")
        elif sog < ap["minSpeedKn"]:
            limits.append("当前近似静止，不预测未来机动")
        if not fresh:
            limits.append("船位更新延迟，预测已停用，需核实最新位置")
        if vessel.get("sogValidation") == "有差异":
            limits.append("多个数据源航速存在差异")
        if vtype == "未知类型":
            limits.append("船型未知，按未知类型系数计算")
        if ident["code"] is None:
            limits.append("MMSI 无法推断船旗")

        conf = 0 if not fresh or sog is None or (sog >= ap["minSpeedKn"] and cog is None) else 1
        if conf and observed >= c["confidence"]["highObservedMinutes"] and vessel.get("sogValidation") == "一致":
            conf = 2
        if vtype == "未知类型":
            conf = min(conf, CONFIDENCE.index(c["confidence"]["unknownTypeCap"]))
        if c["confidence"]["anomalyDowngrade"] and (mismatch or anomaly):
            conf = max(0, conf - 1)

        self._store_snapshot(key, {"cell": self._cell(lat, lon), "x": xy[0], "y": xy[1], "t": stamp,
                                   "sog": sog, "cog": cog, "type": vtype, "code": ident["code"],
                                   "group": ident["group"], "side": side, "loitering": loitering,
                                   "name": vessel.get("name")})
        listed = [{"mmsi": n["mmsi"], "name": n["name"], "distanceNm": round(n["distanceNm"], 2), "type": n["type"],
                   "side": n["side"], "sideLabel": SIDES[n["side"]], "role": roles[n["mmsi"]]}
                  for n in neighbors if n["mmsi"] in roles][:10]
        result = {**geo, "samples": len(samples), "observedMinutes": round(observed, 1), "turnCount": turns,
                  "loiterMinutes": round(loiter, 1), "score": score, "priority": round(priority, 1),
                  "factors": {k: round(v, 3) for k, v in [("position", position), ("approach", approach),
                              ("behavior", behavior), ("cluster", cluster), ("situation", situation),
                              ("identity", identity)]},
                  "identity": {"side": side, "sideLabel": SIDES[side], "country": ident["country"],
                               "flagGroup": ident["group"], "flagGroupLabel": ident["groupLabel"],
                               "flagFactor": ident["flagFactor"], "type": vtype, "typeFactor": round(type_factor, 3)},
                  "control": round(control, 3), "controlNote": control_note, "standoff": bool(standoff),
                  "neighbors": listed, "neighborCount": len(neighbors),
                  "level": state["level"], "label": LABELS[state["level"]], "rawLevel": desired,
                  "pendingLevel": state["pending"], "ruleLevel": floor, "rules": rules,
                  "confidence": CONFIDENCE[conf], "dataAgeSeconds": round(age), "reasons": reasons,
                  "limitations": limits, "evaluatedAt": now}
        if not fresh:
            result.update(closingKn=None, dcpaNm=None, tcpaMinutes=None, entryMinutes={}, predictedPosition=None)
        return result

    def _geometry(self, lat, lon, sog, cog, heading):
        ap = self.config["approach"]
        point = Point(*self.forward(lon, lat))
        index = int(self.tree.nearest(point))
        island = self.islands[index]
        distance = point.distance(island) / NM
        band = next((b for b in (0, 12, 24, 200) if self.bands[b].covers(point)), None)
        # β：船指向最近轮廓上最近点的方位（不是岛礁中心）；船在轮廓内时没有意义。
        bearing = None
        if distance > 0:
            q_lon, q_lat = self.inverse(*shortest_line(point, island).coords[1])
            bearing = round(self.geod.inv(lon, lat, q_lon, q_lat)[0] % 360, 1)
        # 船首向射线与任意轮廓相交即视为“船头对着岛礁”，不依赖单个最近点，狭长礁盘也适用。
        ray_hit = False
        if heading is not None and 0 < distance <= self.config["heading"]["rayNm"]:
            end_lon, end_lat, _ = self.geod.fwd(lon, lat, heading, self.config["heading"]["rayNm"] * NM)
            ray = LineString([point.coords[0], self.forward(end_lon, end_lat)])
            ray_hit = len(self.tree.query(ray, predicate="intersects")) > 0
        result = {"distanceNm": round(distance, 3), "band": band, "nearestTarget": self.targets[index],
                  "bearing": bearing, "headingRayHit": ray_hit,
                  "closingKn": None, "dcpaNm": None, "tcpaMinutes": None,
                  "entryMinutes": {}, "predictedPosition": None,
                  "predictionMinutes": ap["predictionMinutes"]}
        if sog is None or sog < ap["minSpeedKn"] or cog is None:
            return result
        # 按步长采样一段大地线，投影后与多边形求交；不使用船首向替代 COG。
        horizon = ap["predictionMinutes"]
        steps = max(1, math.ceil(horizon / ap["predictionStepMinutes"]))
        coords = [point.coords[0]]
        for step in range(1, steps + 1):
            x, y, _ = self.geod.fwd(lon, lat, cog, sog * NM * horizon / 60 * step / steps)
            coords.append(self.forward(x, y))
        path = LineString(coords)
        # 接近速度用“1 秒后到轮廓的距离变化”，等价于 SOG·cos θ，但不受最近点跳变影响。
        next_lon, next_lat, _ = self.geod.fwd(lon, lat, cog, sog * NM / 3600)
        future = Point(*self.forward(next_lon, next_lat))
        closing = (point.distance(island) - future.distance(island)) / NM * 3600
        closest_index = int(self.tree.nearest(path))
        closest = self.islands[closest_index]
        connector = shortest_line(path, closest)
        closest_point = Point(connector.coords[0])
        hits = self.tree.query(path, predicate="intersects")
        if len(hits):
            # 多个岛礁都与航迹相交时，选最早接触者；STRtree 的等距顺序无时间含义。
            contacts = []
            for hit_index in hits:
                for c in get_coordinates(path.intersection(self.islands[int(hit_index)])):
                    hit_point = Point(c)
                    contacts.append((path.project(hit_point), int(hit_index), hit_point))
            _, closest_index, closest_point = min(contacts, key=lambda item: item[0])
            closest = self.islands[closest_index]
        tcpa = path.project(closest_point) / path.length * horizon
        result.update(closingKn=round(closing, 2), dcpaNm=round(path.distance(closest) / NM, 3),
                      tcpaMinutes=round(tcpa, 1), predictedTarget=self.targets[closest_index],
                      predictedPosition=list(reversed(self.inverse(*closest_point.coords[0]))))
        for b, area in self.areas.items():
            if area.covers(point):
                result["entryMinutes"][str(b)] = 0.
            else:
                intersection = path.intersection(area)
                if intersection.is_empty:
                    result["entryMinutes"][str(b)] = None
                else:
                    elapsed = min(path.project(Point(c)) for c in get_coordinates(intersection)) / path.length * horizon
                    result["entryMinutes"][str(b)] = round(elapsed, 1)
        return result
