"""Open Waters 和 AISStream 到浏览器的实时船位中转服务。

两个上游的 Token 只在本程序所在的后端读取。浏览器只连接本地 ``/ws``
接口，因此不会拿到任何上游凭据。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import yaml

from hifleet import hifleet_tiles
from hifleet.flags import flag_info
from hifleet.hifleet_info import ShipInfoStore, valid_imo
from hifleet.security import SecurityModel
import storage


# 项目根目录。网页文件和默认的 apikey.yaml 都放在这里。
BASE_DIR = Path(__file__).resolve().parent
# 可以通过环境变量修改监听地址和端口，例如 AIS_MAP_PORT=8001。
HOST = os.getenv("AIS_MAP_HOST", "127.0.0.1")
PORT = int(os.getenv("AIS_MAP_PORT", "8000"))
# 默认读取项目目录下的 apikey.yaml，也支持用环境变量指定其他文件。
API_KEY_FILE = Path(
    os.getenv(
        "OPENWATERS_APIKEY_FILE",
        os.getenv("AISSTREAM_APIKEY_FILE", str(BASE_DIR / "apikey.yaml")),
    )
)
OPENWATERS_URL = "wss://ais.openwaters.io/v0/stream"
AISSTREAM_URL = "wss://stream.aisstream.io/v0/stream"

# 注意：兼容流使用 [纬度, 经度]，而 GeoJSON 通常使用 [经度, 纬度]。
# 这里的两个角点分别是南海范围的西南角和东北角。
# Open Waters 个人 Token 的订阅面积上限为 400 平方度；20°×20° 正好达到上限。
# 东经 102°–122°：比原先的 99°–119° 东移 3°，覆盖到菲律宾西岸，南海诸岛东侧的 200 海里分层
# （最东约 121.3°E）完整落在范围内；西侧只少了泰国湾西部和马来半岛西岸。
SOUTH_CHINA_SEA_BBOX = [[[3.0, 102.0], [23.0, 122.0]]]
# 不同 AIS 船型使用不同的消息名。除了 Class A 的 PositionReport，
# 也订阅 Class B 和远距离 AIS 报文，避免漏掉部分船舶。
POSITION_MESSAGE_TYPES = [
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
    "LongRangeAisBroadcastMessage",
]
# 静态船舶报文包含船型编码。位置报文和静态报文分开处理，但使用同一个
# 订阅可以让浏览器在收到静态信息后立即更新已有船标记的颜色。
# - ShipStaticData（type 5）：Class A 船舶的完整静态报文；
# - StaticDataReport（type 24）：Class B 船舶（渔船、游艇等小船）的静态报文，
#   南海大量小船只发这一种，漏订阅会导致它们永远拿不到船型。
STATIC_MESSAGE_TYPES = ["ShipStaticData", "StaticDataReport"]
AIS_MESSAGE_TYPES = POSITION_MESSAGE_TYPES + STATIC_MESSAGE_TYPES
# 超过这个时间没有收到更新，就从后端缓存中清除船舶。
STALE_AFTER_SECONDS = 10 * 60
SOURCE_COMPARE_SECONDS = 5 * 60
# 船型一旦判明就记入全局缓存，即使船舶位置过期被清理，船型也会保留一段时间，
# 这样同一 MMSI 再次出现时能立刻恢复类型，而不是重新变回“未知类型”。
VESSEL_TYPE_TTL = 2 * 60 * 60
MAX_AIS_SOG = 102.2
# 船型缓存落盘路径。静态报文很稀疏（Class A 约每 6 分钟才播一次船型），
# 若只存在内存，服务一重启就全部丢失，要重新等几分钟才慢慢填回类型。
# 落盘后重启能立即恢复最近学到的船型。可用环境变量指定其他位置。
VESSEL_TYPE_CACHE_FILE = Path(
    os.getenv("VESSEL_TYPE_CACHE_FILE", str(BASE_DIR / "vessel_types_cache.json"))
)
# 每隔这么久把内存中的船型缓存写一次盘。
VESSEL_TYPE_SAVE_INTERVAL = 2 * 60

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("ais-map")


def _key_name(name: Any) -> str:
    """把配置键名统一成只包含小写字母和数字的形式。"""

    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def load_api_keys(path: Path = API_KEY_FILE) -> dict[str, str]:
    """读取两个上游 Token；Token 只留在后端内存中，不会返回给前端。"""

    if not path.exists():
        raise FileNotFoundError(f"AIS key file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        content = yaml.safe_load(handle)

    values: dict[str, str] = {}
    if isinstance(content, dict):
        for key, candidate in content.items():
            normalized = _key_name(key)
            if normalized in {"openwaters", "openwatersais"}:
                target = "openwaters"
            elif normalized in {"aisstream", "aissream"}:
                target = "aisstream"
            elif normalized in {"apikey", "apikeyvalue", "token"} and not values:
                target = "openwaters"
            else:
                continue
            if isinstance(candidate, str) and candidate.strip():
                values[target] = candidate.strip()
    elif isinstance(content, str):
        values["openwaters"] = content.strip()

    openwaters_env = os.getenv("OPENWATERS_API_KEY")
    aisstream_env = os.getenv("AISSTREAM_API_KEY")
    if openwaters_env and openwaters_env.strip():
        values["openwaters"] = openwaters_env.strip()
    if aisstream_env and aisstream_env.strip():
        values["aisstream"] = aisstream_env.strip()
    return values


def load_api_key(path: Path = API_KEY_FILE) -> str:
    """兼容旧调用：只读取 Open Waters Token。"""

    value = load_api_keys(path).get("openwaters")
    if not value:
        raise ValueError(
            f"{path} must contain an Open Waters token, for example: OpenWaters: <token>"
        )
    return value


def _get(mapping: Any, *names: str) -> Any:
    """从兼容流字典中读取字段，并兼容大小写或命名差异。"""

    if not isinstance(mapping, dict):
        return None
    normalized = {_key_name(key): value for key, value in mapping.items()}
    for name in names:
        value = normalized.get(_key_name(name))
        if value is not None:
            return value
    return None


def _number(value: Any) -> float | None:
    """将字段转换为浮点数；AIS 中的空值或异常值转换为 None。"""

    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _integer(value: Any) -> int | None:
    """将字段转换为整数。"""

    number = _number(value)
    return int(number) if number is not None else None


def _clean_text(value: Any) -> str | None:
    """清洗 AIS 文本字段：AIS 用定长字段，船名常带尾随空格或 '@' 填充。"""

    if not isinstance(value, str):
        return None
    cleaned = value.replace("@", " ").strip()
    return cleaned or None


def normalize_static(payload: dict[str, Any]) -> dict[str, Any] | None:
    """解析静态报文（ShipStaticData / StaticDataReport），提取 MMSI、IMO、船名和船型。"""

    message = payload.get("Message") or {}
    metadata = payload.get("MetaData") or payload.get("Metadata") or {}

    ship_static = _get(message, "ShipStaticData")
    class_b_report = _get(message, "StaticDataReport")

    if isinstance(ship_static, dict):
        # Class A 完整静态报文（type 5）。
        static = ship_static
        mmsi = _integer(_get(static, "UserID", "Mmsi", "MMSI") or _get(metadata, "MMSI", "mmsi"))
        name = _clean_text(_get(static, "Name", "ShipName")) or _clean_text(
            _get(metadata, "ShipName", "shipName", "name")
        )
        raw_type = _get(static, "Type", "ShipType", "ShipTypeCode")
        # IMO 只有 type 5 才有；没有 IMO 的船按规范填 0，校验位不对的视为录入错误丢弃。
        imo = valid_imo(_get(static, "ImoNumber", "IMO"))
        call_sign = _clean_text(_get(static, "CallSign", "Callsign"))
        destination = _clean_text(_get(static, "Destination"))
    elif isinstance(class_b_report, dict):
        # Class B 静态报文（type 24）分两部分发送：
        #   Part A 只有船名（ReportA.Name），Part B 才有船型（ReportB.ShipType）。
        # 所以每条 type 24 往往只带其中一半，另一半字段为空，需要分别处理。
        report_a = _get(class_b_report, "ReportA") or {}
        report_b = _get(class_b_report, "ReportB") or {}
        mmsi = _integer(
            _get(class_b_report, "UserID", "Mmsi", "MMSI") or _get(metadata, "MMSI", "mmsi")
        )
        name = _clean_text(_get(report_a, "Name")) or _clean_text(
            _get(metadata, "ShipName", "shipName", "name")
        )
        # 仅当 Part B 标记为有效时才信任其中的船型编码。
        raw_type = _get(report_b, "ShipType", "Type") if _get(report_b, "Valid") is True else None
        imo = destination = None
        call_sign = _clean_text(_get(report_b, "CallSign")) if _get(report_b, "Valid") is True else None
    else:
        return None

    if mmsi is None:
        return None
    if raw_type is None:
        raw_type = _get(metadata, "ShipType", "shipType", "ship_type")
    # 船型只用 HiFleet 档案；AIS 船型编码只保留原值供参考。
    code = _integer(raw_type) or None
    return {
        "mmsi": mmsi,
        "imo": imo,
        "callSign": call_sign,
        "destination": destination,
        "vesselTypeCode": code,
        "vesselType": "未知类型",
        "vesselTypeSource": "unknown",
        "receivedAt": time.time(),
    }


def normalize_position(payload: dict[str, Any]) -> dict[str, Any] | None:
    """把 Open Waters 兼容流的 PositionReport 转成网页使用的简化船位对象。"""

    # 兼容流报文主要分为 Message 和 MetaData 两部分。不同类型的
    # 位置报文名称不同，但内部都包含 UserID、Latitude、Longitude 等字段。
    message = payload.get("Message") or {}
    message_type = payload.get("MessageType")
    position = None
    for candidate_type in POSITION_MESSAGE_TYPES:
        candidate = _get(message, candidate_type)
        if isinstance(candidate, dict):
            position = candidate
            message_type = candidate_type
            break
    if position is None:
        return None
    metadata = payload.get("MetaData") or payload.get("Metadata") or {}

    mmsi = _integer(
        _get(position, "UserID", "Mmsi", "MMSI")
        or _get(metadata, "MMSI", "mmsi")
    )
    latitude = _number(_get(position, "Latitude", "Lat") or _get(metadata, "latitude", "lat"))
    longitude = _number(_get(position, "Longitude", "Lon") or _get(metadata, "longitude", "lon"))
    if mmsi is None or latitude is None or longitude is None:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None

    # ExtendedClassBPositionReport（type 19）自身带 Name，优先使用；否则取元数据。
    name = (
        _clean_text(_get(position, "Name", "ShipName"))
        or _clean_text(_get(metadata, "ShipName", "shipName", "name"))
        or "Unknown vessel"
    )
    raw_type = _get(position, "Type", "ShipType", "ShipTypeCode")
    if raw_type is None:
        raw_type = _get(metadata, "ShipType", "shipType", "ship_type")
    vessel_type_code = _integer(raw_type) or None
    timestamp = (
        _get(metadata, "time_utc", "timestamp")
        or _get(position, "Timestamp")
    )
    raw_sog = _number(_get(position, "Sog", "SOG"))
    sog = raw_sog if raw_sog is not None and 0 <= raw_sog <= MAX_AIS_SOG else None
    raw_cog = _number(_get(position, "Cog", "COG"))
    cog = raw_cog if raw_cog is not None and 0 <= raw_cog < 360 else None
    raw_heading = _number(_get(position, "TrueHeading", "Heading"))
    heading = raw_heading if raw_heading is not None and 0 <= raw_heading < 360 else None
    raw_nav_status = _integer(_get(position, "NavigationalStatus", "NavStatus"))
    nav_status = raw_nav_status if raw_nav_status is not None and 0 <= raw_nav_status <= 15 else None
    return {
        "mmsi": mmsi,
        "name": name,
        "latitude": latitude,
        "longitude": longitude,
        "sog": sog,
        "sogInputStatus": "有效" if sog is not None else ("缺失" if raw_sog is None else "越界"),
        "cog": cog,
        "cogInputStatus": "有效" if cog is not None else ("缺失" if raw_cog is None else "越界"),
        "heading": heading,
        "headingInputStatus": "有效" if heading is not None else ("缺失" if raw_heading is None else "越界"),
        "navStatus": nav_status,
        "vesselTypeCode": vessel_type_code,
        "vesselType": "未知类型",
        "vesselTypeSource": "unknown",
        "messageType": message_type,
        "timestamp": timestamp,
        "receivedAt": time.time(),
    }


def _is_known_type(vessel: dict[str, Any]) -> bool:
    return vessel.get("vesselType") not in (None, "", "未知类型")


# 船型来源的可信度排序：HiFleet 按 MMSI 查到的船型 > AIS 静态编码 > 船名关键词推断 > 未知。
# 缓存只会被同级或更可信的来源覆盖，避免可靠的船型被弱推断盖掉。
TYPE_SOURCE_RANK = {"hifleet": 3, "ais": 2, "name": 1, "unknown": 0}
# 静态报文里按 MMSI 记住的身份字段。
VESSEL_ID_FIELDS = ("imo", "callSign", "destination")


def _type_rank(vessel: dict[str, Any] | None) -> int:
    if vessel is None or not _is_known_type(vessel):
        return -1
    return TYPE_SOURCE_RANK.get(vessel.get("vesselTypeSource"), 0)


def remember_vessel_ids(app: web.Application, static: dict[str, Any]) -> None:
    """按 MMSI 记住静态报文里的 IMO、呼号、目的港。"""

    fields = {key: static[key] for key in VESSEL_ID_FIELDS if static.get(key) is not None}
    if not fields:
        return
    mmsi = static["mmsi"]
    entry = app["vessel_ids"].setdefault(mmsi, {})
    entry.update(fields)
    entry["receivedAt"] = time.time()


def apply_hifleet_info(app: web.Application, vessel: dict[str, Any]) -> None:
    """如果 HiFleet 档案里有这个 MMSI，用它的船型覆盖 AIS 船型；缓存里没有就排队去查。"""

    store: ShipInfoStore = app["ship_info"]
    store.request(vessel.get("mmsi"))
    info = store.get(vessel.get("mmsi"))
    if info is None or info.get("status") != "ok":
        return
    vessel["hifleetType"] = info.get("hifleetSubtype") or info.get("hifleetType")
    if info.get("hifleetFlag") and vessel.get("flag"):
        vessel["flag"]["hifleetName"] = info["hifleetFlag"]
    # AIS 没播 IMO / 呼号时（如 Class B 小船），用 HiFleet 档案补上。
    for key in ("imo", "callSign"):
        if vessel.get(key) is None and info.get(key) is not None:
            vessel[key] = info[key]
    if info.get("vesselType"):
        vessel["vesselType"] = info["vesselType"]
        vessel["vesselTypeSource"] = "hifleet"
        remember_vessel_type(app, vessel)


def remember_vessel_type(app: web.Application, vessel: dict[str, Any]) -> None:
    """把已判明的船型写入全局缓存，按 MMSI 记忆，与数据源无关。"""

    if not _is_known_type(vessel):
        return
    mmsi = vessel.get("mmsi")
    if mmsi is None:
        return
    source = vessel.get("vesselTypeSource", "ais")
    cache = app["vessel_types"]
    existing = cache.get(mmsi)
    if existing is not None and (
        TYPE_SOURCE_RANK.get(existing.get("vesselTypeSource"), 0)
        > TYPE_SOURCE_RANK.get(source, 0)
    ):
        return
    cache[mmsi] = {
        "vesselTypeCode": vessel.get("vesselTypeCode"),
        "vesselType": vessel["vesselType"],
        "vesselTypeSource": source,
        "receivedAt": time.time(),
    }


def apply_cached_type(app: web.Application, vessel: dict[str, Any]) -> dict[str, Any]:
    """当前记录仍为未知时，用全局缓存里记忆的船型兜底填充。"""

    if _is_known_type(vessel):
        return vessel
    cached = app["vessel_types"].get(vessel.get("mmsi"))
    if cached is not None and _is_known_type(cached):
        vessel["vesselTypeCode"] = cached["vesselTypeCode"]
        vessel["vesselType"] = cached["vesselType"]
        vessel["vesselTypeSource"] = cached["vesselTypeSource"]
    return vessel


def _best_known_static(app: web.Application, mmsi: int) -> dict[str, Any] | None:
    """跨所有数据源查找已判明船型的静态报文，优先 AIS 编码来源。"""

    best: dict[str, Any] | None = None
    best_rank = -1
    for source_records in app["source_static"].values():
        candidate = source_records.get(mmsi)
        if candidate is None or not _is_known_type(candidate):
            continue
        rank = TYPE_SOURCE_RANK.get(candidate.get("vesselTypeSource"), 0)
        if rank > best_rank:
            best, best_rank = candidate, rank
    return best


def merge_source_vessels(app: web.Application, mmsi: int) -> dict[str, Any] | None:
    """按 MMSI 合并两个数据源，并给航速生成交叉校验结果。"""

    records = [
        record
        for source_records in app["source_vessels"].values()
        if (record := source_records.get(mmsi)) is not None
    ]
    if not records:
        return None
    records.sort(key=lambda record: record.get("receivedAt", 0), reverse=True)
    latest = records[0]
    merged = dict(latest)
    merged["dataSources"] = sorted({record["dataSource"] for record in records})
    merged["sourceTimestamps"] = {
        record["dataSource"]: record.get("receivedAt") for record in records
    }
    for record in records:
        if _is_known_type(record):
            merged["vesselType"] = record["vesselType"]
            merged["vesselTypeCode"] = record.get("vesselTypeCode")
            merged["vesselTypeSource"] = record.get("vesselTypeSource", "ais")
            break
    # 实时记录没有船型，或全局缓存里有更可信的来源（如重启前查到的 HiFleet 船型）时，
    # 用缓存里记忆的类型。
    cached = app["vessel_types"].get(mmsi)
    if _type_rank(cached) > _type_rank(merged):
        merged["vesselType"] = cached["vesselType"]
        merged["vesselTypeCode"] = cached["vesselTypeCode"]
        merged["vesselTypeSource"] = cached["vesselTypeSource"]
    # IMO 等身份字段来自静态报文；HiFleet 档案里有这个 MMSI 时以它的船型为准。
    ids = app["vessel_ids"].get(mmsi, {})
    merged.update({key: ids[key] for key in VESSEL_ID_FIELDS if key in ids})
    # 船旗按 MMSI 的 MID 推断；HiFleet 档案登记了船旗名时一并附上。
    merged["flag"] = flag_info(mmsi)
    apply_hifleet_info(app, merged)

    speed_by_source = {
        record["dataSource"]: record["sog"]
        for record in records
        if record.get("sog") is not None
    }
    merged["sogBySource"] = speed_by_source
    valid_speeds = list(speed_by_source.values())
    if merged.get("sog") is None and valid_speeds:
        merged["sog"] = next(
            record["sog"] for record in records if record.get("sog") is not None
        )
    if len(valid_speeds) < 2:
        merged["sogValidation"] = "单一来源"
        merged["sogValidationDetail"] = "暂时只有一个数据源提供有效航速"
    else:
        speed_delta = max(valid_speeds) - min(valid_speeds)
        recent_records = [
            record for record in records
            if record.get("sog") is not None
            and latest.get("receivedAt", 0) - record.get("receivedAt", 0) <= SOURCE_COMPARE_SECONDS
        ]
        recent_speeds = [record["sog"] for record in recent_records]
        if len(recent_speeds) < 2:
            merged["sogValidation"] = "时间错开"
            merged["sogValidationDetail"] = "两个数据源的最近航速时间超过 5 分钟"
        else:
            tolerance = max(2.0, max(recent_speeds) * 0.35)
            merged["sogValidation"] = "一致" if speed_delta <= tolerance else "有差异"
            merged["sogValidationDetail"] = (
                f"数据源差值 {speed_delta:.1f} kn（允许误差 {tolerance:.1f} kn）"
            )
    merged["security"] = app["security_model"].evaluate(merged)
    return merged


def load_vessel_type_cache(path: Path = VESSEL_TYPE_CACHE_FILE) -> dict[int, dict[str, Any]]:
    """从磁盘读取上次保存的船型缓存，丢弃超过 TTL 的条目。"""

    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read vessel type cache %s: %s", path, exc)
        return {}
    cutoff = time.time() - VESSEL_TYPE_TTL
    cache: dict[int, dict[str, Any]] = {}
    entries = raw.get("vesselTypes", {}) if isinstance(raw, dict) else {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        mmsi = _integer(key)
        received = _number(entry.get("receivedAt")) or 0.0
        label = entry.get("vesselType")
        if mmsi is None or received < cutoff or label in (None, "", "未知类型"):
            continue
        # 只恢复 HiFleet 查到的船型，旧版缓存里的 AIS 编码和船名推断结果丢弃。
        if entry.get("vesselTypeSource") != "hifleet":
            continue
        cache[mmsi] = {
            "vesselTypeCode": entry.get("vesselTypeCode"),
            "vesselType": label,
            "vesselTypeSource": entry.get("vesselTypeSource", "ais"),
            "receivedAt": received,
        }
    logger.info("Loaded %d cached vessel types from %s", len(cache), path)
    return cache


def load_vessel_ids(path: Path = VESSEL_TYPE_CACHE_FILE) -> dict[int, dict[str, Any]]:
    """读取上次保存的 MMSI → IMO/呼号/目的港，丢弃超过 TTL 的条目。"""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("vesselIds") if isinstance(raw, dict) else None
    cutoff = time.time() - VESSEL_TYPE_TTL
    ids: dict[int, dict[str, Any]] = {}
    for key, entry in (entries or {}).items():
        mmsi = _integer(key)
        if mmsi is None or not isinstance(entry, dict):
            continue
        received = _number(entry.get("receivedAt")) or 0.0
        if received < cutoff:
            continue
        fields = {k: entry[k] for k in VESSEL_ID_FIELDS if entry.get(k) is not None}
        if "imo" in fields and valid_imo(fields["imo"]) is None:
            del fields["imo"]
        if fields:
            ids[mmsi] = {**fields, "receivedAt": received}
    return ids


def save_vessel_type_cache(app: web.Application, path: Path = VESSEL_TYPE_CACHE_FILE) -> None:
    """把内存中的船型缓存和 MMSI → IMO 映射原子写入磁盘，供下次启动恢复。"""

    cache = app.get("vessel_types") or {}
    payload = {
        "savedAt": time.time(),
        "vesselTypes": {str(mmsi): entry for mmsi, entry in cache.items()},
        "vesselIds": {str(mmsi): entry for mmsi, entry in (app.get("vessel_ids") or {}).items()},
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        tmp.replace(path)
    except OSError as exc:
        logger.warning("Failed to write vessel type cache %s: %s", path, exc)


def prune_source_vessels(app: web.Application, now: float) -> None:
    """清理两个数据源各自的过期位置，并同步删除合并缓存。"""

    # 上游 API 全部断开时不清理船位，地图保留最后一次收到的数据。重新连上后，
    # 断线前的船从重连时刻起算 STALE_AFTER_SECONDS，避免一连上就整片消失。
    live_since = app["status"].get("liveSince")
    for source_records in app["source_vessels"].values():
        if live_since is None:
            break
        expired = [
            mmsi for mmsi, vessel in source_records.items()
            if now - max(vessel.get("receivedAt", now), live_since) > STALE_AFTER_SECONDS
        ]
        for mmsi in expired:
            del source_records[mmsi]
    for source_records in app["source_static"].values():
        expired = [
            mmsi for mmsi, vessel in source_records.items()
            if now - vessel.get("receivedAt", now) > 6 * STALE_AFTER_SECONDS
        ]
        for mmsi in expired:
            del source_records[mmsi]
    for mmsi in list(app["vessels"]):
        if not any(mmsi in records for records in app["source_vessels"].values()):
            del app["vessels"][mmsi]
            app["security_model"].forget(mmsi)
            if app.get("storage") is not None:
                app["storage"].forget(mmsi)
    # 全局船型缓存单独按更长的 TTL 过期，船舶位置清掉后船型仍短期保留。
    type_cutoff = now - VESSEL_TYPE_TTL
    for mmsi in [
        mmsi for mmsi, entry in app["vessel_types"].items()
        if entry.get("receivedAt", now) < type_cutoff
    ]:
        del app["vessel_types"][mmsi]
    for mmsi in [
        mmsi for mmsi, entry in app["vessel_ids"].items()
        if entry.get("receivedAt", now) < type_cutoff
    ]:
        del app["vessel_ids"][mmsi]
    # 每隔 VESSEL_TYPE_SAVE_INTERVAL 把船型缓存写一次盘。
    if now - app.get("vessel_types_saved_at", 0.0) > VESSEL_TYPE_SAVE_INTERVAL:
        app["vessel_types_saved_at"] = now
        save_vessel_type_cache(app)


async def accept_position(app: web.Application, vessel: dict[str, Any], source: str) -> None:
    vessel = dict(vessel)
    vessel["dataSource"] = source
    mmsi = vessel["mmsi"]
    # 收到实时位置后，启动时从数据库恢复的旧船位就不再需要。
    app["source_vessels"]["database"].pop(mmsi, None)
    # 扩展 Class B 位置报文自身可能带船型，先记入全局缓存。
    remember_vessel_type(app, vessel)
    # 用任意数据源的静态报文补充船型（AIS 编码优先），不再局限于本数据源。
    static = _best_known_static(app, mmsi)
    if static is not None and (not _is_known_type(vessel) or static.get("vesselTypeSource") == "ais"):
        vessel.update({
            key: static[key]
            for key in ("vesselTypeCode", "vesselType", "vesselTypeSource")
            if key in static
        })
    # 仍为未知时，用全局缓存里记忆的历史船型兜底。
    apply_cached_type(app, vessel)
    app["source_vessels"][source][mmsi] = vessel
    merged = merge_source_vessels(app, mmsi)
    if merged is not None:
        publish_vessel(app, merged)
        await broadcast(app, {"type": "position", "vessel": merged})


async def accept_static(app: web.Application, static: dict[str, Any], source: str) -> None:
    static = dict(static)
    static["dataSource"] = source
    mmsi = static["mmsi"]
    # type 24 的 Part A 只带船名、不带船型。若之前已从 Part B 或 type 5 判明过船型，
    # 不要让这条只有船名的报文把已知船型覆盖成“未知类型”。
    existing = app["source_static"][source].get(mmsi)
    if existing is not None and _is_known_type(existing) and not _is_known_type(static):
        static["vesselTypeCode"] = existing.get("vesselTypeCode")
        static["vesselType"] = existing["vesselType"]
        static["vesselTypeSource"] = existing.get("vesselTypeSource", "ais")
    app["source_static"][source][mmsi] = static
    remember_vessel_type(app, static)
    remember_vessel_ids(app, static)
    type_fields = {
        key: static[key]
        for key in ("vesselTypeCode", "vesselType", "vesselTypeSource")
        if key in static
    }
    for source_records in app["source_vessels"].values():
        current = source_records.get(mmsi)
        if current is not None and (static["vesselType"] != "未知类型" or not _is_known_type(current)):
            current.update(type_fields)
    merged = merge_source_vessels(app, mmsi)
    if merged is not None:
        publish_vessel(app, merged)
        await broadcast(app, {"type": "position", "vessel": merged})


def app_status(
    app: web.Application, state: str, detail: str = "", source: str | None = None
) -> None:
    # 这里更新原有字典，而不是在服务启动后替换 app 的状态对象，
    # 这样可以避免 aiohttp 的 application state 警告。
    if source is not None:
        app["source_status"][source] = {"state": state, "detail": detail}
    states = [item["state"] for item in app["source_status"].values()]
    if states and any(item == "connected" for item in states):
        aggregate_state = "connected"
    elif any(item == "reconnecting" for item in states):
        aggregate_state = "reconnecting"
    elif any(item == "connecting" for item in states):
        aggregate_state = "connecting"
    else:
        aggregate_state = state
    # 任一上游连上的时刻；全部断开时为空。用于断线期间暂停清理过期船位。
    if aggregate_state != "connected":
        live_since = None
    else:
        live_since = app["status"].get("liveSince") or time.time()
    app["status"].update(
        {
            "state": aggregate_state,
            "liveSince": live_since,
            "detail": detail,
            "updatedAt": time.time(),
            "sources": dict(app["source_status"]),
        }
    )


def publish_vessel(app: web.Application, merged: dict[str, Any]) -> None:
    """更新内存里的最新船位，并交给写库模块（未配置数据库时跳过）。"""

    app["vessels"][merged["mmsi"]] = merged
    if app.get("storage") is not None:
        app["storage"].add(merged, app["ship_info"].get(merged["mmsi"]))


async def broadcast(app: web.Application, message: dict[str, Any]) -> None:
    """将状态或船位消息广播给所有已经打开地图页面的浏览器。"""

    clients: set[web.WebSocketResponse] = app["clients"]
    if not clients:
        return
    dead: list[web.WebSocketResponse] = []
    for client in tuple(clients):
        try:
            await client.send_json(message)
        except (ConnectionError, RuntimeError, aiohttp.WebSocketError):
            dead.append(client)
    for client in dead:
        clients.discard(client)


async def ais_source_loop(
    app: web.Application, source: str, url: str, api_key: str
) -> None:
    """保持一个 AIS 数据源长连接；网络异常时只重连该数据源。"""

    delay = 1
    last_prune = 0.0
    while True:
        try:
            # 建立连接并发送订阅范围。兼容接口的 BoundingBoxes 顺序是
            # [纬度, 经度]，FilterMessageTypes 同时订阅位置和静态船型报告。
            app_status(app, "connecting", source=source)
            await broadcast(app, {"type": "status", "status": app["status"]})
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                    url,
                    compress=15,
                    heartbeat=30,
                    max_msg_size=4 * 1024 * 1024,
                ) as upstream:
                    await upstream.send_json(
                        {
                            "APIKey": api_key,
                            "BoundingBoxes": SOUTH_CHINA_SEA_BBOX,
                            "FilterMessageTypes": AIS_MESSAGE_TYPES,
                        }
                    )
                    delay = 1
                    app_status(app, "connected", source=source)
                    await broadcast(app, {"type": "status", "status": app["status"]})

                    async for message in upstream:
                        # 压缩后服务可能返回二进制 WebSocket 帧；
                        # json.loads 同时支持 str 和 bytes，所以两种帧统一处理。
                        if message.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                            try:
                                payload = json.loads(message.data)
                            except json.JSONDecodeError:
                                logger.warning("Received non-JSON %s message", source)
                                continue
                            static = normalize_static(payload)
                            if static is not None:
                                await accept_static(app, static, source)
                                continue
                            vessel = normalize_position(payload)
                            if vessel is None:
                                continue
                            await accept_position(app, vessel, source)
                            # 定期清理长时间没有更新的船，避免缓存一直增大。
                            now = time.time()
                            if now - last_prune > 60:
                                prune_source_vessels(app, now)
                                last_prune = now
                        elif message.type == aiohttp.WSMsgType.ERROR:
                            raise upstream.exception() or ConnectionError(f"{source} error")
                        elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            raise ConnectionError(f"{source} connection closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 长连接运行时出现短暂异常是正常情况
            logger.warning("%s connection failed: %s", source, exc)
            app_status(app, "reconnecting", detail=str(exc), source=source)
            await broadcast(app, {"type": "status", "status": app["status"]})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def ais_stream_loop(app: web.Application) -> None:
    """兼容旧入口：只运行 Open Waters 数据源。"""

    api_key = load_api_key()
    await ais_source_loop(app, "openwaters", OPENWATERS_URL, api_key)


# Esri 的 arcgisonline 瓦片由后端转发：浏览器走系统代理时，Akamai 会对代理出口 IP
# 返回 403 Access Denied（浏览器里表现为图层全空、只剩深蓝背景）。只允许下面这几个服务。
ESRI_TILE_HOST = "https://server.arcgisonline.com/ArcGIS/rest/services"
ESRI_SERVICES = {
    "imagery": "World_Imagery",
    "topo": "World_Topo_Map",
    "ocean": "Ocean/World_Ocean_Base",
    "reference": "Reference/World_Boundaries_and_Places",
}


async def esri_tile(request: web.Request) -> web.Response:
    """转发 Esri 瓦片：GET /esri/<服务>/{z}/{y}/{x}，注意 Esri 的顺序是先 y 后 x。"""

    service = ESRI_SERVICES.get(request.match_info["service"])
    try:
        z, y, x = (int(request.match_info[key]) for key in ("z", "y", "x"))
    except ValueError:
        raise web.HTTPBadRequest()
    if service is None or not (0 <= z <= 23 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise web.HTTPNotFound()
    session: aiohttp.ClientSession = request.app["esri_session"]
    try:
        async with session.get(f"{ESRI_TILE_HOST}/{service}/MapServer/tile/{z}/{y}/{x}") as upstream:
            if upstream.status != 200:
                raise web.HTTPNotFound()
            body = await upstream.read()
            content_type = upstream.headers.get("Content-Type", "image/jpeg")
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise web.HTTPBadGateway()
    return web.Response(body=body, content_type=content_type.split(";")[0],
                        headers={"Cache-Control": "public, max-age=86400"})


async def open_esri_session(app: web.Application) -> None:
    app["esri_session"] = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20),
        connector=aiohttp.TCPConnector(limit=16),
    )


async def close_esri_session(app: web.Application) -> None:
    await app["esri_session"].close()


async def index(request: web.Request) -> web.StreamResponse:
    """返回前端地图页面。"""

    return web.FileResponse(BASE_DIR / "index.html")


def geojson_file(name: str):
    """返回项目根目录下生成好的 GeoJSON 文件；还没生成时返回空集合。"""

    async def handler(request: web.Request) -> web.StreamResponse:
        path = BASE_DIR / name
        if not path.exists():
            return web.json_response({"type": "FeatureCollection", "features": []})
        # 文件会被脚本重新生成，要求浏览器每次都校验，避免一直用旧缓存。
        return web.FileResponse(path, headers={"Content-Type": "application/geo+json",
                                               "Cache-Control": "no-cache"})

    return handler


async def healthz(request: web.Request) -> web.Response:
    """返回服务健康状态；这里不会返回 API Key。"""

    return web.json_response(
        {
            "status": request.app["status"],
            "vessels": len(request.app["vessels"]),
            "bbox": SOUTH_CHINA_SEA_BBOX,
            "securityModel": request.app["security_model"].metadata(),
        }
    )


async def security_model_info(request: web.Request) -> web.Response:
    return web.json_response(request.app["security_model"].metadata())


async def vessel_track(request: web.Request) -> web.Response:
    """从 MySQL 读一艘船最近的轨迹：/api/track/{mmsi}?hours=24，hours 取 1–72。"""

    store = request.app.get("storage")
    if store is None:
        return web.json_response({"error": "未配置数据库"}, status=503)
    mmsi = _integer(request.match_info["mmsi"])
    if mmsi is None or not 0 < mmsi < 1_000_000_000:
        return web.json_response({"error": "MMSI 无效"}, status=400)
    hours = _number(request.query.get("hours")) or 24.0
    hours = min(max(hours, 1.0), 72.0)
    try:
        points = await store.track(mmsi, hours)
    except Exception as exc:  # 数据库连不上等，前端只显示“轨迹读取失败”
        logger.warning("Failed to read track for %s: %s", mmsi, exc)
        return web.json_response({"error": "数据库读取失败"}, status=503)
    return web.json_response({"mmsi": mmsi, "hours": hours, "points": points})


# 历史查询的时间跨度上限：船只列表 31 天，全部船的轨迹 72 小时（3 天约 13 万点）。
MAX_RANGE_HOURS = 31 * 24
MAX_TRACKS_HOURS = 72
UNKNOWN_TYPE = "未知类型"


def _bad_request(message: str) -> web.HTTPBadRequest:
    return web.HTTPBadRequest(text=json.dumps({"error": message}, ensure_ascii=False),
                              content_type="application/json")


def _require_storage(request: web.Request) -> storage.VesselStorage:
    store = request.app.get("storage")
    if store is None:
        raise web.HTTPServiceUnavailable(text=json.dumps({"error": "未配置数据库"}, ensure_ascii=False),
                                         content_type="application/json")
    return store


def parse_time_param(value: str | None) -> float | None:
    """查询参数里的时间 → Unix 秒。接受 Unix 秒或 ISO 8601；ISO 不带时区时按 UTC（和库里一致）。"""

    if value is None or not value.strip():
        return None
    value = value.strip()
    number = _number(value)
    if number is not None:
        return number if math.isfinite(number) else None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def time_range(request: web.Request, max_hours: float) -> tuple[float, float]:
    """读取 ?start=&end=，校验后返回 (start, end) Unix 秒；不合法时抛 400。"""

    start = parse_time_param(request.query.get("start"))
    end = parse_time_param(request.query.get("end"))
    if start is None or end is None:
        raise _bad_request("start、end 必填，格式为 Unix 秒或 ISO 8601（如 2026-10-24T08:00:00+08:00）")
    if end <= start:
        raise _bad_request("end 必须晚于 start")
    if end - start > max_hours * 3600:
        raise _bad_request(f"时间跨度不能超过 {max_hours:g} 小时")
    return start, end


def vessel_details(app: web.Application, record: dict[str, Any]) -> dict[str, Any]:
    """给库里查到的船补上船名、呼号、目的港、船旗，以及它现在是否在实时地图上。"""

    mmsi = record["mmsi"]
    info = app["ship_info"].get(mmsi) or {}
    live = app["vessels"].get(mmsi) or {}
    ids = app["vessel_ids"].get(mmsi, {})
    live_name = live.get("name") if live.get("name") != "Unknown vessel" else None
    vessel_type = record.get("vesselType") or info.get("vesselType")
    record.update(
        name=live_name or info.get("name"),
        callSign=ids.get("callSign") or info.get("callSign"),
        destination=ids.get("destination"),
        imo=record.get("imo") or ids.get("imo") or info.get("imo"),
        vesselType=UNKNOWN_TYPE if vessel_type in (None, "", "unknown") else vessel_type,
        hifleetType=info.get("hifleetSubtype") or info.get("hifleetType"),
        flag=flag_info(mmsi),
        live=mmsi in app["vessels"],
    )
    return record


async def vessels_in_range(request: web.Request) -> web.Response:
    """时间段内出现过的船：/api/history/vessels?start=&end=，跨度最长 31 天。"""

    store = _require_storage(request)
    start, end = time_range(request, MAX_RANGE_HOURS)
    try:
        records = await store.vessels_between(start, end)
    except Exception as exc:
        logger.warning("Failed to read vessels in range: %s", exc)
        return web.json_response({"error": "数据库读取失败"}, status=503)
    vessels = [vessel_details(request.app, record) for record in records]
    return web.json_response({"start": start, "end": end, "count": len(vessels),
                              "limit": storage.MAX_RANGE_VESSELS, "vessels": vessels})


async def tracks_in_range(request: web.Request) -> web.Response:
    """时间段内所有船的轨迹：/api/history/tracks?start=&end=，跨度最长 72 小时。"""

    store = _require_storage(request)
    start, end = time_range(request, MAX_TRACKS_HOURS)
    try:
        result = await store.tracks_between(start, end)
    except Exception as exc:
        logger.warning("Failed to read tracks in range: %s", exc)
        return web.json_response({"error": "数据库读取失败"}, status=503)
    for track in result["tracks"]:
        info = vessel_details(request.app, {"mmsi": track["mmsi"], "vesselType": track["vesselType"]})
        track.update(name=info["name"], vesselType=info["vesselType"], flag=info["flag"])
    return web.json_response({"start": start, "end": end, **result})


async def vessels_of_type(request: web.Request) -> web.Response:
    """按船型查船及详细档案：/api/vessels/by-type?type=货船；type=未知类型 查船型未知的船。"""

    store = _require_storage(request)
    vessel_type = (request.query.get("type") or "").strip()
    if not vessel_type or len(vessel_type) > 16:
        raise _bad_request("type 必填，例如 货船、油轮、捕捞船、未知类型")
    db_type = "unknown" if vessel_type in (UNKNOWN_TYPE, "unknown") else vessel_type
    try:
        records = await store.vessels_by_type(db_type)
    except Exception as exc:
        logger.warning("Failed to read vessels of type %s: %s", vessel_type, exc)
        return web.json_response({"error": "数据库读取失败"}, status=503)
    vessels = [vessel_details(request.app, record) for record in records]
    return web.json_response({"type": vessel_type, "count": len(vessels),
                              "limit": storage.MAX_RANGE_VESSELS, "vessels": vessels})


async def security_refresh_loop(app: web.Application) -> None:
    """即使所有上游断线，也更新数据时效、告警状态并清理过期船位。"""
    while True:
        await asyncio.sleep(30)
        now = time.time()
        previous = set(app["vessels"])
        prune_source_vessels(app, now)
        removed = list(previous - set(app["vessels"]))
        updates = []
        for vessel in app["vessels"].values():
            vessel["security"] = app["security_model"].evaluate(vessel, now)
            updates.append({"mmsi": vessel["mmsi"], "security": vessel["security"]})
        if updates or removed:
            await broadcast(app, {"type": "security", "updates": updates, "removed": removed})


async def browser_ws(request: web.Request) -> web.WebSocketResponse:
    """处理浏览器 WebSocket，并推送实时船位。"""

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    app = request.app
    app["clients"].add(ws)
    await ws.send_json({"type": "status", "status": app["status"]})
    # 新页面先收到当前缓存，地图不必等下一条 AIS 报文才出现船。
    await ws.send_json({"type": "snapshot", "vessels": list(app["vessels"].values())})
    try:
        async for _ in ws:
            pass
    finally:
        app["clients"].discard(ws)
    return ws


async def restore_from_database(app: web.Application) -> None:
    """启动时从 MySQL 恢复最后一批船位，上游 API 连不上时地图上也有船。

    取库里最新报文时间往前 STALE_AFTER_SECONDS 内出现过的船，每艘取最后一个点。
    船名、船型、船旗按 MMSI 从 HiFleet 档案和船型缓存补上。
    """

    try:
        records = await app["storage"].latest_positions(STALE_AFTER_SECONDS)
    except Exception as exc:  # 数据库连不上不影响启动
        logger.warning("Failed to restore vessels from MySQL: %s", exc)
        return
    for vessel in records:
        info = app["ship_info"].get(vessel["mmsi"]) or {}
        vessel.update(
            name=info.get("name") or "Unknown vessel",
            vesselTypeCode=None, vesselType="未知类型", vesselTypeSource="unknown",
            dataSource="database",
        )
        app["source_vessels"]["database"][vessel["mmsi"]] = vessel
        merged = merge_source_vessels(app, vessel["mmsi"])
        if merged is not None:
            # 不经过 publish_vessel：这些点本来就在库里，不用再写一遍。
            app["vessels"][vessel["mmsi"]] = merged
    newest = max((v["receivedAt"] for v in records), default=None)
    app["status"]["restored"] = {"count": len(records), "newestAt": newest}
    logger.info("Restored %d vessels from MySQL", len(records))


async def on_hifleet_update(app: web.Application, mmsi: int, entry: dict[str, Any]) -> None:
    """HiFleet 查到一个 MMSI 后，立刻刷新地图上这条船的船型。"""

    if mmsi not in app["vessels"]:
        return
    merged = merge_source_vessels(app, mmsi)
    if merged is not None:
        publish_vessel(app, merged)
        await broadcast(app, {"type": "position", "vessel": merged})


async def on_startup(app: web.Application) -> None:
    # 在 HTTP 服务启动前先验证 Token 文件；Token 本身不会被记录或发送给浏览器。
    keys = load_api_keys()
    source_configs = (
        ("openwaters", OPENWATERS_URL),
        ("aisstream", AISSTREAM_URL),
    )
    app["ais_tasks"] = []
    for source, url in source_configs:
        api_key = keys.get(source)
        if not api_key:
            logger.warning("%s API key is not configured; source disabled", source)
            continue
        app["source_status"][source] = {"state": "starting", "detail": ""}
        app["ais_tasks"].append(asyncio.create_task(ais_source_loop(app, source, url, api_key)))
    if not app["ais_tasks"]:
        raise ValueError("No AIS source API key configured")
    # 后台按 MMSI 查 HiFleet 船型；已在 hifleet/ship_info_cache.json 里的 MMSI 不会重复查。
    app["hifleet_task"] = asyncio.create_task(
        app["ship_info"].run(lambda mmsi, entry: on_hifleet_update(app, mmsi, entry))
    )
    app["security_task"] = asyncio.create_task(security_refresh_loop(app))
    # 配置了 MySQL（mysql.yaml 或 MYSQL_* 环境变量）才写库，见 storage.py。
    db_config = storage.load_config()
    if db_config is None:
        logger.info("MySQL not configured; vessels are not saved to the database")
    else:
        app["storage"] = storage.VesselStorage(db_config)
        await restore_from_database(app)
        await app["storage"].start()
    app_status(app, "starting")


async def on_cleanup(app: web.Application) -> None:
    """服务退出时取消 AIS 后台任务，正常关闭长连接。"""

    tasks: list[asyncio.Task[None]] = list(app.get("ais_tasks", []))
    if app.get("hifleet_task") is not None:
        tasks.append(app["hifleet_task"])  # 取消时会把 HiFleet 档案落盘
    if app.get("security_task") is not None:
        tasks.append(app["security_task"])
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    # 退出前把最新的船型缓存落盘，把写库缓冲里剩下的数据写掉。
    save_vessel_type_cache(app)
    if app.get("storage") is not None:
        await app["storage"].close()


def create_app() -> web.Application:
    """创建 aiohttp 应用、路由和运行时共享状态。"""

    app = web.Application()
    app["clients"] = set()
    app["vessels"] = {}
    app["security_model"] = SecurityModel(BASE_DIR)
    # 启动时从磁盘恢复上次学到的船型，避免重启后又变回大片“未知类型”。
    app["vessel_types"] = load_vessel_type_cache()
    app["vessel_types_saved_at"] = time.time()
    # MMSI → IMO/呼号/目的港（来自 type 5 静态报文），以及按 MMSI 缓存的 HiFleet 档案。
    app["vessel_ids"] = load_vessel_ids()
    app["ship_info"] = ShipInfoStore()
    # database：启动时从 MySQL 恢复的最后船位，收到该船实时位置后移除。
    app["source_vessels"] = {"openwaters": {}, "aisstream": {}, "database": {}}
    app["source_static"] = {"openwaters": {}, "aisstream": {}}
    app["source_status"] = {}
    app["status"] = {}
    app_status(app, "starting")
    app.router.add_get("/", index)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/security/model", security_model_info)
    app.router.add_get("/api/track/{mmsi}", vessel_track)
    # 历史查询（MySQL）：时间段内的船、时间段内全部轨迹、按船型查船。
    app.router.add_get("/api/history/vessels", vessels_in_range)
    app.router.add_get("/api/history/tracks", tracks_in_range)
    app.router.add_get("/api/vessels/by-type", vessels_of_type)
    # 岛礁轮廓（hifleet/coastline.py 生成）和 12/24/200 海里分层（hifleet/zones.py 生成）。
    app.router.add_get("/coastline.geojson", geojson_file("coastline.geojson"))
    app.router.add_get("/zones.geojson", geojson_file("zones.geojson"))
    # 单个岛礁的 12/24 海里范围：有船靠近时前端画出该岛礁的边界线。
    app.router.add_get("/island_zones.geojson", geojson_file("island_zones.geojson"))
    # 他国 200 海里范围：前端半透明白色显示，和我方分层的重叠即双方 200 海里重叠区。
    app.router.add_get("/foreign_zones.geojson", geojson_file("foreign_zones.geojson"))
    app.router.add_get("/ws", browser_ws)
    # HiFleet 底图瓦片代理：后端现签 auth_key 并缓存到 hifleet/tiles_cache。
    hifleet_tiles.setup(app)
    # Esri 瓦片转发，原因见 esri_tile()。
    app.router.add_get("/esri/{service}/{z}/{y}/{x}", esri_tile)
    app.on_startup.append(open_esri_session)
    app.on_cleanup.append(close_esri_session)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=HOST, port=PORT)
