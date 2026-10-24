"""按 MMSI 从 HiFleet 查询船舶档案（船型、船名、IMO、呼号、尺寸、船旗），结果按 MMSI 落盘缓存。

同一个 MMSI 查一次就记下来：
    hifleet/ship_info_cache.json  {"ships": {"477996280": {...}, ...}}
服务运行时，每出现一个缓存里没有的 MMSI，就排队查询一次。

查询走的是 HiFleet 网页点击 Search 后调用的同一个接口 sameShipSearch.do，
不用启动浏览器，一次 HTTP 请求就能拿到船型。受限船舶（sameShipSearch 拒绝返回）
或船型为 Unknown 时，再用搜索框下拉建议接口 getShipSuggest.do 补一个中文船型。
浏览器版爬虫见 hifleet_search.py。

命令行单独查询：
    python hifleet/hifleet_info.py 477996280 412320512
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp

try:
    from hifleet.flags import flag_info  # 作为 hifleet 包导入（server.py）
except ImportError:
    from flags import flag_info  # python hifleet/hifleet_info.py

logger = logging.getLogger("hifleet-info")

API = "https://www.hifleet.com/hifleetapi/"
SEARCH_URL = API + "sameShipSearch.do?dataType=json&i18n=en"
SUGGEST_URL = API + "getShipSuggest.do?i18n=en"
HEADERS = {
    "Referer": "https://www.hifleet.com/web/",
    "Origin": "https://www.hifleet.com",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36",
}
CACHE_FILE = Path(
    os.getenv("HIFLEET_SHIP_CACHE_FILE", str(Path(__file__).with_name("ship_info_cache.json")))
)
# 两次查询之间的最小间隔，避免给 HiFleet 造成压力。
REQUEST_INTERVAL = 1.5
# MMSI 偶尔会被重新分配给别的船，查到的档案过一段时间重查一次。
OK_REFRESH_SECONDS = 90 * 24 * 3600
# 查不到 / 受限 / 船型未知的 MMSI 也记下来，但过一段时间允许重查（HiFleet 可能后来收录）。
NEGATIVE_RETRY_SECONDS = 7 * 24 * 3600
# 网络错误不落盘，只在内存里冷却一段时间再允许重试。
ERROR_RETRY_SECONDS = 10 * 60
SAVE_INTERVAL = 30


def valid_imo(value: Any) -> int | None:
    """校验 IMO：7 位数字，前 6 位依次乘 7..2 求和，个位等于第 7 位。"""

    try:
        imo = int(value)
    except (TypeError, ValueError):
        return None
    if not 1_000_000 <= imo <= 9_999_999:
        return None
    digits = [int(ch) for ch in str(imo)]
    checksum = sum(d * w for d, w in zip(digits[:6], range(7, 1, -1))) % 10
    return imo if checksum == digits[6] else None


def ship_mmsi(value: Any) -> int | None:
    """只接受船舶 MMSI（9 位，MID 首位 2–7）；岸台、航标、搜救飞机等不查。"""

    try:
        mmsi = int(value)
    except (TypeError, ValueError):
        return None
    return mmsi if 200_000_000 <= mmsi <= 799_999_999 else None


# HiFleet 船型（英文 type 大类 + minotype 细类，或建议接口的中文船型）→ 地图的船型类别。
# 按顺序匹配关键词，先查细类再查大类；顺序有讲究：
# Passenger_ro_ro_cargo_ship / 客滚船 要先命中“客船”，Fish_carrier / 运鱼船 要先命中“捕捞船”。
HIFLEET_TYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("引航船", ("pilot", "引航")),
    ("疏浚/水下作业", ("dredg", "疏浚", "水下作业")),
    ("潜水作业", ("diving", "潜水")),
    ("帆船", ("sailboat", "sailing", "帆船")),
    ("高速船", ("high speed", "wing-in-ground", "hsc", "高速", "地效翼")),
    ("军舰", ("naval", "military", "navy", "warship", "军")),
    # 执法/公务船、科考/调查船从服务船中拆出，威胁度模型对它们单独计分；放在捕捞船前，渔政船归执法。
    ("执法/公务船", ("law enforcement", "coast guard", "coastguard", "patrol", "official",
                   "government", "执法", "海警", "海监", "渔政", "公务")),
    ("科考/调查船", ("research", "survey", "科考", "科研", "调查", "测量")),
    ("搜救船", ("rescue", "搜救")),
    ("捕捞船", ("fish", "渔", "鱼")),
    ("拖船", ("tug", "towing", "pusher", "拖")),
    ("油轮", ("tanker", "fso", "fpso", "lng", "lpg", "gas_carrier", "油", "液化")),
    ("客船", ("passenger", "ferry", "cruise", "客")),
    ("游艇", ("pleasure", "yacht", "游艇")),
    ("货船", ("cargo", "carrier", "container", "ro_ro", "bulk", "reefer", "semisubmersible",
              "货", "集装箱", "滚装", "半潜")),
    ("服务船", ("service", "offshore", "supply", "anti-pollution", "medical",
                "服务", "工程", "供应", "防污染")),
    ("其他船舶", ("other", "其他")),
)
UNKNOWN_TYPE_NAMES = {"", "unknown", "未知", "未知类型", "未知类型船舶", "-"}


def hifleet_category(*names: Any) -> str | None:
    """把 HiFleet 的船型名归入地图的船型类别；按参数顺序优先，全是未知时返回 None。"""

    for raw in names:
        text = str(raw or "").strip().casefold()
        if text in UNKNOWN_TYPE_NAMES:
            continue
        for label, keywords in HIFLEET_TYPE_RULES:
            if any(keyword in text for keyword in keywords):
                return label
    return None


def _first_text(item: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip() not in ("", "-"):
            return value.strip()
    return None


def _pick(items: list[dict[str, Any]], mmsi: int) -> dict[str, Any] | None:
    for item in items:
        if str(item.get("mmsi")) == str(mmsi):
            return item
    return None


async def _post_json(session: aiohttp.ClientSession, url: str, data: dict[str, str]) -> Any:
    async with session.post(url, data=data, headers=HEADERS) as resp:
        resp.raise_for_status()
        return json.loads(await resp.text())


async def fetch_ship(session: aiohttp.ClientSession, mmsi: int) -> dict[str, Any]:
    """查询一个 MMSI，返回可直接写入缓存的条目。网络/解析错误会抛异常。"""

    payload = await _post_json(session, SEARCH_URL, {"keyword": str(mmsi)})
    now = time.time()
    # 船旗按 MMSI 前三位 MID 推断，不依赖 HiFleet 是否返回档案。
    entry: dict[str, Any] = {"mmsi": mmsi, "fetchedAt": now, "flag": flag_info(mmsi)}
    if str(payload.get("status")) != "1":
        # 例如受法规限制不展示的船舶，msg 里是原因。
        entry.update(status="restricted", msg=payload.get("msg", ""))
    else:
        items = payload.get("data")
        item = _pick(items, mmsi) if isinstance(items, list) else None
        if item is None:
            entry["status"] = "notfound"
        else:
            type_name, minotype = item.get("type"), item.get("minotype")
            entry.update(
                status="ok",
                name=item.get("name"),
                imo=valid_imo(item.get("imo")),
                callSign=item.get("callsign") if item.get("callsign") not in ("", "-") else None,
                hifleetType=type_name,
                hifleetSubtype=minotype,
                vesselType=hifleet_category(minotype, type_name),
                dwt=item.get("dwt"),
                length=item.get("length"),
                width=item.get("width"),
                # HiFleet 档案里登记的船旗名（字段名随接口版本可能不同），和 MID 推断互为参照。
                hifleetFlag=_first_text(item, "flag", "flagname", "flagName", "dn", "country",
                                        "countryname", "countryName", "nationality"),
            )
    if entry.get("vesselType"):
        return entry

    # 受限或船型未知：搜索框建议接口往往仍给出中文船型（如受限船也会返回“干货船”）。
    suggestions = await _post_json(session, SUGGEST_URL, {"q": str(mmsi)})
    hit = _pick(suggestions, mmsi) if isinstance(suggestions, list) else None
    label = hifleet_category(hit.get("t")) if hit else None
    if label:
        entry.update(
            status="ok",
            name=entry.get("name") or hit.get("name"),
            imo=entry.get("imo") or valid_imo(hit.get("imo")),
            hifleetType=hit.get("t"),
            vesselType=label,
            typeFrom="suggest",
        )
    elif entry["status"] == "ok":
        entry["status"] = "unknown"  # HiFleet 收录了但船型未知，按负结果过期重查
    return entry


class ShipInfoStore:
    """MMSI → HiFleet 档案的磁盘缓存 + 后台串行查询队列。"""

    def __init__(self, path: Path = CACHE_FILE):
        self.path = path
        self.ships: dict[int, dict[str, Any]] = {}
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.pending: set[int] = set()
        self.failed_at: dict[int, float] = {}
        self.dirty = False
        self.saved_at = 0.0
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed to read HiFleet ship cache %s: %s", self.path, exc)
            return
        for key, entry in (raw.get("ships") or {}).items():
            mmsi = ship_mmsi(key)
            if mmsi is not None and isinstance(entry, dict):
                # 旧版缓存没有船旗，按 MID 补上，下次落盘时写回。
                if "flag" not in entry:
                    entry["flag"] = flag_info(mmsi)
                    self.dirty = True
                # 船型规则调整后（如拆出执法/公务船），按缓存里的 HiFleet 原始船型重新归类。
                label = hifleet_category(entry.get("hifleetSubtype"), entry.get("hifleetType"))
                if entry.get("status") == "ok" and label and label != entry.get("vesselType"):
                    entry["vesselType"] = label
                    self.dirty = True
                self.ships[mmsi] = entry
        logger.info("Loaded %d HiFleet ship records from %s", len(self.ships), self.path)

    def save(self) -> None:
        payload = {"savedAt": time.time(), "ships": {str(k): v for k, v in self.ships.items()}}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            self.dirty = False
            self.saved_at = time.time()
        except OSError as exc:
            logger.warning("Failed to write HiFleet ship cache %s: %s", self.path, exc)

    def get(self, mmsi: int | None) -> dict[str, Any] | None:
        return self.ships.get(mmsi) if mmsi is not None else None

    def needs_fetch(self, mmsi: int, now: float) -> bool:
        if mmsi in self.pending or now - self.failed_at.get(mmsi, 0.0) < ERROR_RETRY_SECONDS:
            return False
        entry = self.ships.get(mmsi)
        if entry is None:
            return True
        ttl = OK_REFRESH_SECONDS if entry.get("status") == "ok" else NEGATIVE_RETRY_SECONDS
        return now - entry.get("fetchedAt", 0) > ttl

    def request(self, mmsi: Any) -> None:
        """有船出现时调用；非船舶 MMSI、已缓存或已在队列中的直接忽略。"""

        mmsi = ship_mmsi(mmsi)
        if mmsi is not None and self.needs_fetch(mmsi, time.time()):
            self.pending.add(mmsi)
            self.queue.put_nowait(mmsi)

    async def run(self, on_update: Callable[[int, dict[str, Any]], Any] | None = None) -> None:
        """后台任务：逐个查询队列里的 MMSI，查到后回调 on_update(mmsi, entry)。"""

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                while True:
                    try:
                        mmsi = await asyncio.wait_for(self.queue.get(), timeout=SAVE_INTERVAL)
                    except asyncio.TimeoutError:
                        if self.dirty:
                            self.save()
                        continue
                    try:
                        entry = await fetch_ship(session, mmsi)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # 网络抖动、接口改版等，稍后重试
                        logger.warning("HiFleet lookup failed for MMSI %s: %s", mmsi, exc)
                        self.failed_at[mmsi] = time.time()
                        entry = None
                    finally:
                        self.pending.discard(mmsi)
                    if entry is not None:
                        self.ships[mmsi] = entry
                        self.dirty = True
                        logger.debug("HiFleet MMSI %s -> %s (%s / %s)", mmsi, entry.get("vesselType"),
                                     entry.get("hifleetType"), entry.get("hifleetSubtype"))
                        if on_update is not None:
                            result = on_update(mmsi, entry)
                            if asyncio.iscoroutine(result):
                                await result
                    if self.dirty and (self.queue.empty() or time.time() - self.saved_at > SAVE_INTERVAL):
                        self.save()
                    await asyncio.sleep(REQUEST_INTERVAL)
            finally:
                if self.dirty:
                    self.save()


async def _cli(values: list[str]) -> None:
    store = ShipInfoStore()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        for raw in values:
            mmsi = ship_mmsi(raw)
            if mmsi is None:
                print(json.dumps({"mmsi": raw, "error": "不是船舶 MMSI（应为 9 位，首位 2–7）"},
                                 ensure_ascii=False))
                continue
            entry = store.get(mmsi)
            if entry is None or store.needs_fetch(mmsi, time.time()):
                entry = await fetch_ship(session, mmsi)
                store.ships[mmsi] = entry
                store.dirty = True
                await asyncio.sleep(REQUEST_INTERVAL)
            print(json.dumps(entry, ensure_ascii=False))
    if store.dirty:
        store.save()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    asyncio.run(_cli(sys.argv[1:]))
