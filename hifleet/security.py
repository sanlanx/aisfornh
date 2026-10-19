"""可解释的岛礁安防关注评分。没有身份敌意分类，也不把缺失信息当作正常。

区域来自现有 zones.geojson；距离/航迹在南海区域 AEQD 投影中近似计算。
预测为最长 6 小时的匀速航迹，不外推未来机动。所有内部距离单位为米。
"""
from __future__ import annotations

import json
import math
import time
from collections import deque
from pathlib import Path

from pyproj import Geod, Transformer
from shapely import STRtree, get_coordinates, make_valid, shortest_line, union_all
from shapely.geometry import LineString, Point, shape
from shapely.ops import transform

NM = 1852.0
LEVELS = ("normal", "attention", "warning", "urgent")
LABELS = {"normal": "常态", "attention": "关注", "warning": "预警", "urgent": "紧急", "unknown": "待评估"}
DEFAULTS = {
    "weights": {"spatial": .35, "approach": .45, "behavior": .20},
    "thresholds": {"attention": 25, "warning": 50, "urgent": 75},
    "predictionMinutes": 360, "warningEntryMinutes": 30, "urgentEntryMinutes": 10,
    "closeApproachNm": 1, "closeApproachMinutes": 30,
    "upgradeSeconds": 30, "downgradeSeconds": 120,
    "freshSeconds": 120, "staleSeconds": 600,
    "historyMinutes": 30, "loiterMinutes": 10,
}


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


def load_config(path):
    config = json.loads(json.dumps(DEFAULTS))
    if path.exists():
        supplied = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(supplied, dict) or supplied.keys() - config.keys():
            raise ValueError("security_model.json 包含未知配置项")
        for key, value in supplied.items():
            if isinstance(config.get(key), dict):
                if not isinstance(value, dict) or value.keys() - config[key].keys():
                    raise ValueError(f"无效配置: {key}")
                config[key].update(value)
            else:
                config[key] = value
    for group in (config["weights"], config["thresholds"]):
        if any(number(v, 0, 100) is None for v in group.values()):
            raise ValueError("权重或等级阈值无效")
    if not math.isclose(sum(config["weights"].values()), 1, abs_tol=1e-6):
        raise ValueError("安防评分权重之和必须为 1")
    thresholds = config["thresholds"]
    if not 0 < thresholds["attention"] < thresholds["warning"] < thresholds["urgent"] <= 100:
        raise ValueError("等级阈值必须递增且位于 0–100")
    for key, value in config.items():
        if not isinstance(value, dict) and number(value, .01, 10000) is None:
            raise ValueError(f"无效配置: {key}")
    if config["predictionMinutes"] > 360 or config["historyMinutes"] > 120:
        raise ValueError("预测最长 360 分钟，历史最长 120 分钟")
    if config["freshSeconds"] >= config["staleSeconds"]:
        raise ValueError("freshSeconds 必须小于 staleSeconds")
    if config["urgentEntryMinutes"] > config["warningEntryMinutes"]:
        raise ValueError("紧急进入时间必须小于等于预警进入时间")
    if config["loiterMinutes"] > config["historyMinutes"]:
        raise ValueError("逗留观察时间不能超过历史窗口")
    return config


class SecurityModel:
    def __init__(self, root: Path):
        self.config = load_config(root / "security_model.json")
        self.history = {}
        self.states = {}
        self.cache = {}
        self.error = None
        self.geod = Geod(ellps="WGS84")
        crs = "+proj=aeqd +lat_0=13 +lon_0=114 +datum=WGS84 +units=m"
        self.forward = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
        self.inverse = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform
        self.islands, self.targets, self.bands, self.areas = [], [], {}, {}
        try:
            coast = json.loads((root / "coastline.geojson").read_text(encoding="utf-8"))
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
            zones = json.loads((root / "zones.geojson").read_text(encoding="utf-8"))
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
        return {"version": "1.0", "available": self.error is None, "error": self.error,
                "config": self.config, "targetCount": len(self.islands),
                "note": "基于现有岛礁轮廓的安防关注评分，非敌意认定；距离为区域投影近似，分区非法律界线。"}

    def forget(self, mmsi):
        for store in (self.history, self.states, self.cache):
            store.pop(mmsi, None)

    def _history(self, key, vessel, now, distance):
        samples = self.history.setdefault(key, deque(maxlen=600))
        stamp = number(vessel.get("receivedAt"), 0, now + 5)
        sog = number(vessel.get("sog"), 0, 102.2)
        cog = number(vessel.get("cog"), 0, 359.999999)
        if stamp is not None and now - stamp <= self.config["freshSeconds"]:
            # 两个数据源的重复推送、静态资料刷新不积累观察时长。
            if samples and stamp - samples[-1][0] > self.config["freshSeconds"]:
                samples.clear()
            if not samples or stamp - samples[-1][0] >= 15:
                samples.append((stamp, sog, cog, distance))
        cutoff = now - self.config["historyMinutes"] * 60
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        turns = sum(1 for a, b in zip(samples, list(samples)[1:])
                    if a[1] is not None and b[1] is not None and min(a[1], b[1]) >= 2
                    and a[2] is not None and b[2] is not None and angle_difference(a[2], b[2]) >= 45)
        slow = []
        for s in reversed(samples):
            if s[1] is None or s[1] > 2 or s[3] > 12:
                break
            slow.append(s)
        loiter = (slow[0][0] - slow[-1][0]) / 60 if len(slow) > 1 else 0
        observed = (samples[-1][0] - samples[0][0]) / 60 if len(samples) > 1 else 0
        return {"samples": len(samples), "observedMinutes": round(observed, 1),
                "turnCount": turns, "loiterMinutes": round(loiter, 1)}

    def _level(self, key, desired, now, immediate=False):
        state = self.states.setdefault(key, {"level": "normal", "pending": None, "since": now})
        if desired == state["level"]:
            state["pending"] = None
        elif immediate and LEVELS.index(desired) > LEVELS.index(state["level"]):
            state.update(level=desired, pending=None)
        else:
            if state["pending"] != desired:
                state.update(pending=desired, since=now)
            upgrade = LEVELS.index(desired) > LEVELS.index(state["level"])
            delay = self.config["upgradeSeconds" if upgrade else "downgradeSeconds"]
            if now - state["since"] >= delay:
                state.update(level=desired, pending=None)
        return state

    def evaluate(self, vessel, now=None):
        now = time.time() if now is None else now
        key = vessel["mmsi"]
        lat, lon = number(vessel.get("latitude"), -90, 90), number(vessel.get("longitude"), -180, 180)
        stamp = number(vessel.get("receivedAt"), 0, now + 5)
        age = max(0, now - stamp) if stamp is not None else None
        if self.error or lat is None or lon is None or age is None or age >= self.config["staleSeconds"]:
            self.forget(key)
            return {"level": "unknown", "label": LABELS["unknown"], "score": None,
                    "confidence": "低", "dataAgeSeconds": round(age) if age is not None else None,
                    "reasons": [self.error or "船位缺失、无效或已过期"], "evaluatedAt": now}

        sog = number(vessel.get("sog"), 0, 102.2)
        cog = number(vessel.get("cog"), 0, 359.999999)
        # 静态资料更新复用几何；时间状态和历史仍重新评估。
        signature = (lat, lon, sog, cog)
        cached = self.cache.get(key)
        if cached and cached[0] == signature:
            geo = cached[1]
        else:
            geo = self._geometry(lat, lon, sog, cog)
            self.cache[key] = (signature, geo)
        history = self._history(key, vessel, now, geo["distanceNm"])
        reasons, limits = [], []
        band = geo["band"]
        spatial = {0: 1, 12: 1, 24: .65, 200: .2, None: 0}[band]
        reasons.append({0: "船位位于岛礁轮廓内", 12: "位于 12 海里近域", 24: "位于 12–24 海里重点区域",
                        200: "位于 24–200 海里监测区域", None: "位于 200 海里分区外"}[band])
        approach, floor = 0., "normal"
        entry = geo["entryMinutes"].get("12")
        if entry is not None and entry > 0:
            approach = max(0, 1 - entry / self.config["predictionMinutes"])
            reasons.append(f"按当前航迹，约 {entry:.1f} 分钟后进入 12 海里区域")
            if entry <= self.config["urgentEntryMinutes"]:
                floor = "urgent"
            elif entry <= self.config["warningEntryMinutes"]:
                floor = "warning"
        if geo["closingKn"] is not None and geo["closingKn"] > .5 and band in (0, 12):
            approach = max(approach, .7)
            reasons.append(f"正以约 {geo['closingKn']:.1f} kn 接近最近轮廓")
        if (geo["dcpaNm"] is not None and geo["dcpaNm"] <= self.config["closeApproachNm"]
                and geo["tcpaMinutes"] <= self.config["closeApproachMinutes"]):
            floor, approach = "urgent", 1.
            reasons.append("预测航迹将危险接近岛礁轮廓")
        behavior = 0.
        if history["turnCount"] >= 2 and band in (0, 12, 24):
            behavior = .5
            reasons.append(f"观察窗口内出现 {history['turnCount']} 次大幅转向（≥45°）")
        if history["loiterMinutes"] >= self.config["loiterMinutes"]:
            behavior = 1.
            reasons.append(f"12 海里近域低速持续约 {history['loiterMinutes']:.0f} 分钟")
        if history["observedMinutes"] < self.config["loiterMinutes"]:
            limits.append("历史观察不足，逗留与机动特征尚不完整")
        if sog is None or (sog >= .5 and cog is None):
            limits.append("航速或对地航向缺失，无法预测接近轨迹")
        elif sog < .5:
            limits.append("当前近似静止，不预测未来机动")
        if age > self.config["freshSeconds"]:
            limits.append("船位更新延迟，预测已停用，需核实最新位置")
            approach, floor = 0., "normal"
        heading = number(vessel.get("heading"), 0, 359.999999)
        if heading is not None and cog is not None and sog is not None and sog >= 2 and angle_difference(heading, cog) >= 45:
            limits.append("船首向与对地航向差异较大，可能受风流或设备影响")
        if vessel.get("sogValidation") == "有差异":
            limits.append("多个数据源航速存在差异")
        factors = {"spatial": spatial, "approach": approach, "behavior": behavior}
        components = {k: round(v * self.config["weights"][k] * 100, 2) for k, v in factors.items()}
        score = round(sum(components.values()), 1)
        desired = "normal"
        for level, threshold in self.config["thresholds"].items():
            if score >= threshold and LEVELS.index(level) > LEVELS.index(desired):
                desired = level
        if LEVELS.index(floor) > LEVELS.index(desired):
            desired = floor
        state = self._level(key, desired, now, immediate=floor != "normal")
        confidence = "低" if age > self.config["freshSeconds"] or sog is None or (sog >= .5 and cog is None) else "中"
        if confidence != "低" and history["observedMinutes"] >= self.config["loiterMinutes"] and vessel.get("sogValidation") == "一致":
            confidence = "高"
        result = {**geo, **history, "score": score, "components": components, "weights": self.config["weights"],
                  "level": state["level"], "label": LABELS[state["level"]], "rawLevel": desired,
                  "pendingLevel": state["pending"], "ruleLevel": floor, "confidence": confidence,
                  "dataAgeSeconds": round(age), "reasons": reasons, "limitations": limits, "evaluatedAt": now}
        if age > self.config["freshSeconds"]:
            result.update(closingKn=None, dcpaNm=None, tcpaMinutes=None, entryMinutes={}, predictedPosition=None)
        return result

    def _geometry(self, lat, lon, sog, cog):
        point = Point(*self.forward(lon, lat))
        index = int(self.tree.nearest(point))
        island = self.islands[index]
        distance = point.distance(island) / NM
        band = next((b for b in (0, 12, 24, 200) if self.bands[b].covers(point)), None)
        result = {"distanceNm": round(distance, 3), "band": band, "nearestTarget": self.targets[index],
                  "closingKn": None, "dcpaNm": None, "tcpaMinutes": None,
                  "entryMinutes": {}, "predictedPosition": None,
                  "predictionMinutes": self.config["predictionMinutes"]}
        if sog is None or sog < .5 or cog is None:
            return result
        # 每 5 分钟采样一段大地线，投影后与多边形求交；不使用船首向替代 COG。
        horizon = self.config["predictionMinutes"]
        steps = max(1, math.ceil(horizon / 5))
        coords = [point.coords[0]]
        for step in range(1, steps + 1):
            x, y, _ = self.geod.fwd(lon, lat, cog, sog * NM * horizon / 60 * step / steps)
            coords.append(self.forward(x, y))
        path = LineString(coords)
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
