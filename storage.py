"""把船舶档案和轨迹点写入 MySQL（表结构见 schema.sql）。

收到的数据先放进内存缓冲，后台每隔 DB_FLUSH_SECONDS 秒批量写一次，
不会拖慢实时推送。数据库连不上时只记日志、下一轮重试，地图照常运行。

连接参数读取项目目录下的 mysql.yaml（不纳入版本控制），环境变量可覆盖：
    MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DATABASE
两处都没有配置密码时不写库。

轨迹抽稀：同一艘船两个点的报文时间至少相隔 DB_POSITION_INTERVAL 秒（默认 30）才写入，
设为 0 则每条位置报文都写。两个数据源重复推送的同一条报文由唯一键 (mmsi, reported_at) 去重。
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import math
import os
import re
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiomysql
import pymysql
import yaml

logger = logging.getLogger("ais-map.storage")
# INSERT IGNORE 跳过重复轨迹点、VALUES() 写法已弃用，MySQL 都会返回警告，属预期，不打印。
warnings.filterwarnings("ignore", category=pymysql.Warning)

CONFIG_FILE = Path(os.getenv("MYSQL_CONFIG_FILE", str(Path(__file__).resolve().parent / "mysql.yaml")))
FLUSH_SECONDS = float(os.getenv("DB_FLUSH_SECONDS", "5"))
POSITION_INTERVAL = float(os.getenv("DB_POSITION_INTERVAL", "30"))
# 数据库长时间连不上时，缓冲最多保留这么多轨迹点，超出的丢弃最旧的。
MAX_BUFFERED_POSITIONS = 100_000

# Open Waters / AISStream 的 time_utc 形如 "2026-10-24 02:15:07.123456789 +0000 UTC"。
_TIME_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?")

# 用 VALUES(col) 而不是 8.0.19 的 "AS new" 别名：PyMySQL 的 executemany 只有在语句以
# "ON DUPLICATE" 紧跟 VALUES (...) 时才会合并成一条多行 INSERT。
# 新值为空时保留库里的旧值，避免 HiFleet 还没查到时把已有档案清空。
UPSERT_VESSEL = """
INSERT INTO vessel (mmsi, imo, vessel_type, length_m, width_m, dwt, flag_code, flag_name,
                    first_seen_at, last_seen_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
  imo           = COALESCE(VALUES(imo), imo),
  vessel_type   = COALESCE(VALUES(vessel_type), vessel_type),
  length_m      = COALESCE(VALUES(length_m), length_m),
  width_m       = COALESCE(VALUES(width_m), width_m),
  dwt           = COALESCE(VALUES(dwt), dwt),
  flag_code     = COALESCE(VALUES(flag_code), flag_code),
  flag_name     = COALESCE(VALUES(flag_name), flag_name),
  first_seen_at = LEAST(first_seen_at, VALUES(first_seen_at)),
  last_seen_at  = GREATEST(last_seen_at, VALUES(last_seen_at))
"""

# 按船和时间段查轨迹，走唯一键 uk_point (mmsi, reported_at)。
SELECT_TRACK = """
SELECT reported_at, latitude, longitude, sog, cog
FROM vessel_position
WHERE mmsi = %s AND reported_at >= %s
ORDER BY reported_at
LIMIT %s
"""
# 库里最新的报文时间（走 idx_reported_at）。上限是当前时间往后 5 分钟，排除时钟错乱的报文。
SELECT_NEWEST = "SELECT MAX(reported_at) FROM vessel_position WHERE reported_at <= %s"
# 报文时间不早于 %s 的船，各取最后一个点。
SELECT_LATEST = """
SELECT p.mmsi, p.reported_at, p.received_at, p.latitude, p.longitude,
       p.sog, p.cog, p.heading, p.nav_status
FROM vessel_position p
JOIN (SELECT mmsi, MAX(reported_at) AS t FROM vessel_position
      WHERE reported_at >= %s GROUP BY mmsi) last
  ON p.mmsi = last.mmsi AND p.reported_at = last.t
"""
# 一次最多返回这么多轨迹点，按 30 秒抽稀约 3 天。
MAX_TRACK_POINTS = 10_000

# 历史查询：时间段 [start, end) 内出现过的船，每艘带段内点数、首末时间和最后一个点，再接上档案。
SELECT_RANGE_VESSELS = """
SELECT s.mmsi, v.imo, v.vessel_type, v.length_m, v.width_m, v.dwt, v.first_seen_at, v.last_seen_at,
       p.reported_at, p.latitude, p.longitude, p.sog, p.cog, p.heading, p.nav_status,
       s.n, s.first_at
FROM (SELECT mmsi, COUNT(*) AS n, MIN(reported_at) AS first_at, MAX(reported_at) AS last_at
      FROM vessel_position WHERE reported_at >= %s AND reported_at < %s GROUP BY mmsi) s
JOIN vessel_position p ON p.mmsi = s.mmsi AND p.reported_at = s.last_at
LEFT JOIN vessel v ON v.mmsi = s.mmsi
ORDER BY s.last_at DESC
LIMIT %s
"""
# 时间段内全部船的轨迹点，按船、时间排序，方便逐船分组。
SELECT_RANGE_TRACKS = """
SELECT mmsi, reported_at, latitude, longitude, sog, cog
FROM vessel_position
WHERE reported_at >= %s AND reported_at < %s
ORDER BY mmsi, reported_at
LIMIT %s
"""
SELECT_RANGE_TYPES = """
SELECT mmsi, vessel_type FROM vessel
WHERE mmsi IN (SELECT DISTINCT mmsi FROM vessel_position WHERE reported_at >= %s AND reported_at < %s)
"""
# 按船型查档案，每艘带库里最后一个点（走 uk_point）。vessel_type 为空和 'unknown' 都算未知船型。
SELECT_BY_TYPE = """
SELECT v.mmsi, v.imo, v.vessel_type, v.length_m, v.width_m, v.dwt, v.first_seen_at, v.last_seen_at,
       p.reported_at, p.latitude, p.longitude, p.sog, p.cog, p.heading, p.nav_status
FROM vessel v
LEFT JOIN vessel_position p ON p.mmsi = v.mmsi
  AND p.reported_at = (SELECT MAX(reported_at) FROM vessel_position WHERE mmsi = v.mmsi)
WHERE COALESCE(NULLIF(v.vessel_type, ''), 'unknown') = %s
ORDER BY v.last_seen_at DESC
LIMIT %s
"""
# 历史查询一次最多返回的船数；轨迹最多读取的点数，以及抽稀后返回的点数。
MAX_RANGE_VESSELS = 10_000
MAX_RANGE_ROWS = 500_000
MAX_RANGE_POINTS = 50_000

INSERT_POSITION = """
INSERT IGNORE INTO vessel_position (mmsi, reported_at, received_at, latitude, longitude,
                                    sog, cog, heading, nav_status)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def load_config(path: Path = CONFIG_FILE) -> dict[str, Any] | None:
    """读取连接参数；没有配置密码时返回 None，表示不启用写库。"""

    config: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as handle:
            content = yaml.safe_load(handle) or {}
        if isinstance(content, dict):
            config.update({str(key).lower(): value for key, value in content.items()})
    for key in ("host", "port", "user", "password", "database"):
        value = os.getenv(f"MYSQL_{key.upper()}")
        if value:
            config[key] = value
    if config.get("password") in (None, ""):
        return None
    return {
        "host": str(config.get("host", "127.0.0.1")),
        "port": int(config.get("port", 3306)),
        "user": str(config.get("user", "root")),
        "password": str(config["password"]),
        "db": str(config.get("database", "aisfornh")),
    }


def parse_ais_time(value: Any) -> datetime | None:
    """把 AIS 报文时间转成不带时区的 UTC datetime；解析不了返回 None。"""

    if not isinstance(value, str):
        return None
    match = _TIME_PATTERN.match(value.strip())
    if match is None:
        return None
    date, clock, fraction = match.groups()
    micros = (fraction or "0")[:6].ljust(6, "0")
    try:
        return datetime.fromisoformat(f"{date} {clock}.{micros}")
    except ValueError:
        return None


def utc_from_epoch(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)


def _positive(value: Any) -> Any:
    """HiFleet 里尺寸、载重吨为 0 表示没登记，存成空。"""

    return value if isinstance(value, (int, float)) and value > 0 else None


def _epoch(value: datetime | None) -> float | None:
    return value.replace(tzinfo=timezone.utc).timestamp() if value is not None else None


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _vessel_record(row: tuple) -> dict[str, Any]:
    """SELECT_RANGE_VESSELS / SELECT_BY_TYPE 前 15 列 → 档案 + 最后位置。"""

    (mmsi, imo, vessel_type, length, width, dwt, first_seen, last_seen,
     reported, lat, lon, sog, cog, heading, nav_status) = row[:15]
    return {
        "mmsi": mmsi,
        "imo": imo,
        "vesselType": vessel_type,
        "length": _float(length), "width": _float(width), "dwt": dwt,
        "firstSeenAt": _epoch(first_seen), "lastSeenAt": _epoch(last_seen),
        "lastPosition": None if reported is None else {
            "time": _epoch(reported),
            "latitude": float(lat), "longitude": float(lon),
            "sog": _float(sog), "cog": _float(cog),
            "heading": heading, "navStatus": nav_status,
        },
    }


def sample_tracks(rows: Any, max_points: int) -> tuple[list[dict[str, Any]], int]:
    """把按 (mmsi, 时间) 排好序的轨迹行分成每船一条，总点数超过 max_points 时每 stride 个点取一个。

    每条轨迹总会保留第一个和最后一个点。返回 (轨迹列表, stride)。
    """

    stride = max(1, math.ceil(len(rows) / max_points)) if max_points > 0 else 1
    tracks = []
    for mmsi, group in itertools.groupby(rows, key=lambda row: row[0]):
        group = list(group)
        kept = group[::stride]
        if kept[-1] is not group[-1]:
            kept.append(group[-1])
        tracks.append({
            "mmsi": mmsi,
            "pointCount": len(group),
            "points": [
                [round(_epoch(reported), 3), float(lat), float(lon), _float(sog), _float(cog)]
                for _, reported, lat, lon, sog, cog in kept
            ],
        })
    return tracks, stride


class VesselStorage:
    """内存缓冲 + 后台批量写入。"""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.pool: aiomysql.Pool | None = None
        self.vessels: dict[int, tuple] = {}
        self.positions: list[tuple] = []
        # MMSI → 上次写入轨迹点的报文时间，用于抽稀。
        self.last_point: dict[int, datetime] = {}
        self.task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        # 退出前把缓冲里剩下的写掉。
        await self.flush()
        if self.pool is not None:
            self.pool.close()
            await self.pool.wait_closed()

    def add(self, vessel: dict[str, Any], hifleet: dict[str, Any] | None) -> None:
        """记录一条合并后的船位：更新船舶档案，必要时追加一个轨迹点。"""

        mmsi = vessel.get("mmsi")
        if mmsi is None:
            return
        received = utc_from_epoch(vessel.get("receivedAt") or 0.0)
        reported = parse_ais_time(vessel.get("timestamp")) or received

        info = hifleet if hifleet is not None and hifleet.get("status") in ("ok", "unknown") else {}
        if info.get("status") == "unknown":
            vessel_type = "unknown"
        else:
            vessel_type = info.get("vesselType")
        flag = vessel.get("flag") or {}
        previous = self.vessels.get(mmsi)
        self.vessels[mmsi] = (
            mmsi,
            vessel.get("imo") or info.get("imo"),
            vessel_type,
            _positive(info.get("length")),
            _positive(info.get("width")),
            _positive(info.get("dwt")),
            flag.get("code"),
            flag.get("name") if flag.get("code") else None,
            min(previous[8], received) if previous else received,
            received,
        )

        last = self.last_point.get(mmsi)
        if last is not None and (reported - last).total_seconds() < POSITION_INTERVAL:
            return
        self.last_point[mmsi] = reported
        self.positions.append((
            mmsi, reported, received,
            round(vessel["latitude"], 6), round(vessel["longitude"], 6),
            vessel.get("sog"), vessel.get("cog"),
            int(vessel["heading"]) if vessel.get("heading") is not None else None,
            vessel.get("navStatus"),
        ))
        if len(self.positions) > MAX_BUFFERED_POSITIONS:
            del self.positions[: len(self.positions) - MAX_BUFFERED_POSITIONS]

    def forget(self, mmsi: int) -> None:
        """船舶过期清理时一并丢掉抽稀记录，避免字典无限增长。"""

        self.last_point.pop(mmsi, None)

    async def _get_pool(self) -> aiomysql.Pool:
        if self.pool is None:
            self.pool = await aiomysql.create_pool(
                minsize=1, maxsize=3, autocommit=False, charset="utf8mb4", connect_timeout=5,
                # 让 updated_at 的 CURRENT_TIMESTAMP 也按 UTC 填，和其他时间列一致。
                init_command="SET time_zone = '+00:00'", **self.config
            )
            logger.info("Connected to MySQL %s:%s/%s",
                        self.config["host"], self.config["port"], self.config["db"])
        return self.pool

    async def track(self, mmsi: int, hours: float) -> list[dict[str, Any]]:
        """读取一艘船最近 hours 小时的轨迹点，按时间升序；时间返回 Unix 秒。"""

        since = utc_from_epoch(time.time() - hours * 3600)
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(SELECT_TRACK, (mmsi, since, MAX_TRACK_POINTS))
                rows = await cur.fetchall()
            await conn.commit()  # 结束只读事务，下次查询能看到新写入的点
        points = [
            {
                "time": reported.replace(tzinfo=timezone.utc).timestamp(),
                "latitude": float(lat), "longitude": float(lon),
                "sog": float(sog) if sog is not None else None,
                "cog": float(cog) if cog is not None else None,
            }
            for reported, lat, lon, sog, cog in rows
        ]
        # 还在缓冲里、没写进库的点也带上，轨迹能接到当前位置。
        pending = [row for row in self.positions if row[0] == mmsi and row[1] >= since]
        if points:
            pending = [row for row in pending if row[1].replace(tzinfo=timezone.utc).timestamp() > points[-1]["time"]]
        points.extend(
            {
                "time": row[1].replace(tzinfo=timezone.utc).timestamp(),
                "latitude": float(row[3]), "longitude": float(row[4]),
                "sog": row[5], "cog": row[6],
            }
            for row in pending
        )
        return points

    async def latest_positions(self, window_seconds: float) -> list[dict[str, Any]]:
        """取库里最后一批船位：最新报文时间往前 window_seconds 秒内出现过的船，每艘一个最新点。

        返回的字典和 server.normalize_position 的字段一致（不含船名、船型）。
        """

        pool = await self._get_pool()
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(SELECT_NEWEST, (utc_from_epoch(time.time() + 300),))
                (newest,) = await cur.fetchone()
                rows = []
                if newest is not None:
                    since = newest - timedelta(seconds=window_seconds)
                    await cur.execute(SELECT_LATEST, (since,))
                    rows = await cur.fetchall()
            await conn.commit()
        return [
            {
                "mmsi": mmsi,
                "latitude": float(lat), "longitude": float(lon),
                "sog": float(sog) if sog is not None else None,
                "cog": float(cog) if cog is not None else None,
                "heading": heading,
                "navStatus": nav_status,
                "timestamp": reported.strftime("%Y-%m-%d %H:%M:%S +0000 UTC"),
                "receivedAt": received.replace(tzinfo=timezone.utc).timestamp(),
            }
            for mmsi, reported, received, lat, lon, sog, cog, heading, nav_status in rows
        ]

    async def _query(self, sql: str, params: tuple) -> tuple:
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
            await conn.commit()
        return rows

    async def vessels_between(self, start: float, end: float) -> list[dict[str, Any]]:
        """时间段 [start, end)（Unix 秒）内有轨迹点的船：档案、段内点数、首末时间、段内最后一个点。

        只查库，不含还在写库缓冲里的最近几秒数据。按段内最后出现时间倒序。
        """

        rows = await self._query(SELECT_RANGE_VESSELS,
                                 (utc_from_epoch(start), utc_from_epoch(end), MAX_RANGE_VESSELS))
        records = []
        for row in rows:
            record = _vessel_record(row)
            record["pointCount"], record["firstInRange"] = row[15], _epoch(row[16])
            records.append(record)
        return records

    async def tracks_between(self, start: float, end: float) -> dict[str, Any]:
        """时间段 [start, end) 内所有船的轨迹，点数超过 MAX_RANGE_POINTS 时等间隔抽稀。

        每个点是 [Unix 秒, 纬度, 经度, 航速, 航向]。读到 MAX_RANGE_ROWS 行仍没读完时 truncated 为真。
        """

        since, until = utc_from_epoch(start), utc_from_epoch(end)
        rows = await self._query(SELECT_RANGE_TRACKS, (since, until, MAX_RANGE_ROWS + 1))
        truncated = len(rows) > MAX_RANGE_ROWS
        rows = rows[:MAX_RANGE_ROWS]
        types = dict(await self._query(SELECT_RANGE_TYPES, (since, until))) if rows else {}
        tracks, stride = sample_tracks(rows, MAX_RANGE_POINTS)
        for track in tracks:
            track["vesselType"] = types.get(track["mmsi"])
        return {"tracks": tracks, "rows": len(rows), "stride": stride, "truncated": truncated}

    async def vessels_by_type(self, vessel_type: str, limit: int = MAX_RANGE_VESSELS) -> list[dict[str, Any]]:
        """按库里的 vessel_type 查船（'unknown' 包含船型为空的船），每艘带库里最后一个点。"""

        rows = await self._query(SELECT_BY_TYPE, (vessel_type, limit))
        return [_vessel_record(row) for row in rows]

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            await self.flush()

    async def flush(self) -> None:
        if not self.vessels and not self.positions:
            return
        vessels, positions = list(self.vessels.values()), self.positions
        self.vessels, self.positions = {}, []
        try:
            pool = await self._get_pool()
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    if vessels:
                        await cur.executemany(UPSERT_VESSEL, vessels)
                    if positions:
                        await cur.executemany(INSERT_POSITION, positions)
                await conn.commit()
            logger.debug("Wrote %d vessels and %d positions", len(vessels), len(positions))
        except Exception as exc:  # 网络、认证、SQL 错误都只记日志，下一轮重试
            logger.warning("MySQL write failed, will retry: %s", exc)
            # 把没写进去的数据放回缓冲；期间又收到的同一艘船档案更新，以新的为准。
            for row in vessels:
                newer = self.vessels.get(row[0])
                self.vessels[row[0]] = row if newer is None else newer[:8] + (min(row[8], newer[8]), newer[9])
            self.positions[:0] = positions
            if self.pool is not None:
                self.pool.close()
                self.pool = None
