"""Open Waters AIS 到浏览器的实时船位中转服务。

Token 只在本程序所在的后端读取。浏览器只连接本地 ``/ws`` 接口，
因此不会拿到 Open Waters 的凭据。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import yaml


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

# 注意：兼容流使用 [纬度, 经度]，而 GeoJSON 通常使用 [经度, 纬度]。
# 这里的两个角点分别是南海范围的西南角和东北角。
# Open Waters 个人 Token 的订阅面积上限为 400 平方度；20°×20° 正好达到上限。
SOUTH_CHINA_SEA_BBOX = [[[3.0, 99.0], [23.0, 119.0]]]
# 不同 AIS 船型使用不同的消息名。除了 Class A 的 PositionReport，
# 也订阅 Class B 和远距离 AIS 报文，避免漏掉部分船舶。
POSITION_MESSAGE_TYPES = [
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
    "LongRangeAisBroadcastMessage",
]
# 超过这个时间没有收到更新，就从后端缓存中清除船舶。
STALE_AFTER_SECONDS = 20 * 60

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("ais-map")


def _key_name(name: Any) -> str:
    """把配置键名统一成只包含小写字母和数字的形式。"""

    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def load_api_key(path: Path = API_KEY_FILE) -> str:
    """从 YAML 读取 Open Waters Token，但绝不写入日志或返回给前端。

    兼容 ``OpenWaters``、``AISStream``、``AISSream``、``api_key`` 等键名。
    """

    if not path.exists():
        raise FileNotFoundError(f"AISStream key file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        content = yaml.safe_load(handle)

    value: Any = None
    if isinstance(content, dict):
        accepted = {
            "openwaters",
            "openwatersais",
            "aisstream",
            "aissream",
            "apikey",
            "apikeyvalue",
            "token",
        }
        for key, candidate in content.items():
            if _key_name(key) in accepted:
                value = candidate
                break
    elif isinstance(content, str):
        value = content

    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"{path} must contain an Open Waters token, for example: OpenWaters: <token>"
        )
    return value.strip()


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

    timestamp = (
        _get(metadata, "time_utc", "timestamp")
        or _get(position, "Timestamp")
    )
    return {
        "mmsi": mmsi,
        "name": _get(metadata, "ShipName", "shipName", "name") or "Unknown vessel",
        "latitude": latitude,
        "longitude": longitude,
        "sog": _number(_get(position, "Sog", "SOG")),
        "cog": _number(_get(position, "Cog", "COG")),
        "heading": _number(_get(position, "TrueHeading", "Heading")),
        "navStatus": _integer(_get(position, "NavigationalStatus", "NavStatus")),
        "messageType": message_type,
        "timestamp": timestamp,
        "receivedAt": time.time(),
    }


def app_status(app: web.Application, state: str, detail: str = "") -> None:
    # 这里更新原有字典，而不是在服务启动后替换 app 的状态对象，
    # 这样可以避免 aiohttp 的 application state 警告。
    app["status"].update({"state": state, "detail": detail, "updatedAt": time.time()})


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


async def ais_stream_loop(app: web.Application) -> None:
    """保持 Open Waters AIS 长连接；网络异常时自动重连。"""

    api_key = load_api_key()
    delay = 1
    last_prune = 0.0
    while True:
        try:
            # 建立连接并发送订阅范围。兼容接口的 BoundingBoxes 顺序是
            # [纬度, 经度]，FilterMessageTypes 限制为位置报告。
            app_status(app, "connecting")
            await broadcast(app, {"type": "status", "status": app["status"]})
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                    OPENWATERS_URL,
                    compress=15,
                    heartbeat=30,
                    max_msg_size=4 * 1024 * 1024,
                ) as upstream:
                    await upstream.send_json(
                        {
                            "APIKey": api_key,
                            "BoundingBoxes": SOUTH_CHINA_SEA_BBOX,
                            "FilterMessageTypes": POSITION_MESSAGE_TYPES,
                        }
                    )
                    delay = 1
                    app_status(app, "connected")
                    await broadcast(app, {"type": "status", "status": app["status"]})

                    async for message in upstream:
                        # 压缩后服务可能返回二进制 WebSocket 帧；
                        # json.loads 同时支持 str 和 bytes，所以两种帧统一处理。
                        if message.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                            try:
                                payload = json.loads(message.data)
                            except json.JSONDecodeError:
                                logger.warning("Received non-JSON Open Waters message")
                                continue
                            vessel = normalize_position(payload)
                            if vessel is None:
                                continue
                            app["vessels"][vessel["mmsi"]] = vessel
                            # 定期清理长时间没有更新的船，避免缓存一直增大。
                            now = time.time()
                            if now - last_prune > 60:
                                expired = [
                                    mmsi
                                    for mmsi, cached in app["vessels"].items()
                                    if now - cached["receivedAt"] > STALE_AFTER_SECONDS
                                ]
                                for mmsi in expired:
                                    del app["vessels"][mmsi]
                                last_prune = now
                            await broadcast(app, {"type": "position", "vessel": vessel})
                        elif message.type == aiohttp.WSMsgType.ERROR:
                            raise upstream.exception() or ConnectionError("AISStream error")
                        elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            raise ConnectionError("AISStream connection closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 长连接运行时出现短暂异常是正常情况
            logger.warning("Open Waters connection failed: %s", exc)
            app_status(app, "reconnecting", str(exc))
            await broadcast(app, {"type": "status", "status": app["status"]})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def index(request: web.Request) -> web.StreamResponse:
    """返回前端地图页面。"""

    return web.FileResponse(BASE_DIR / "index.html")


async def healthz(request: web.Request) -> web.Response:
    """返回服务健康状态；这里不会返回 API Key。"""

    return web.json_response(
        {
            "status": request.app["status"],
            "vessels": len(request.app["vessels"]),
            "bbox": SOUTH_CHINA_SEA_BBOX,
        }
    )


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


async def on_startup(app: web.Application) -> None:
    # 在 HTTP 服务启动前先验证 Token 文件；Token 本身不会被记录或发送给浏览器。
    load_api_key()
    app["ais_task"] = asyncio.create_task(ais_stream_loop(app))


async def on_cleanup(app: web.Application) -> None:
    """服务退出时取消 AIS 后台任务，正常关闭长连接。"""

    task: asyncio.Task[None] = app["ais_task"]
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def create_app() -> web.Application:
    """创建 aiohttp 应用、路由和运行时共享状态。"""

    app = web.Application()
    app["clients"] = set()
    app["vessels"] = {}
    app["status"] = {}
    app_status(app, "starting")
    app.router.add_get("/", index)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/ws", browser_ws)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=HOST, port=PORT)
