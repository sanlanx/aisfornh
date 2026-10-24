"""HiFleet 底图瓦片：本地代理 + 离线批量下载。

HiFleet 网页地图是 Leaflet + wmts.hifleet.com 的 XYZ 瓦片（Web 墨卡托，256px）。
每个瓦片 URL 必须带 auth_key，否则 403。auth_key 的算法来自网页前端 JS：
    ts   = 当前时间 + 3600
    hash = md5(f"{path}-{ts}-0-0-hiFleet2025")
    auth_key = f"{ts}-0-0-{hash}"
签名一小时后过期，所以不能把 URL 写死，要在请求时现签。

用法：
    # 1) 起本地瓦片代理，然后打开 http://127.0.0.1:8100/ 用滚轮缩放（按需抓取并缓存到磁盘）
    python hifleet/hifleet_tiles.py serve

    # 2) 离线下载某个范围、某些层级的瓦片（经度/纬度范围，层级范围）
    python hifleet/hifleet_tiles.py download --bbox 102 3 122 23 --zoom 2-10
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import time
from pathlib import Path

import aiohttp
from aiohttp import web

HOST = "https://wmts.hifleet.com"
SIGN_KEY = "hiFleet2025"
# 与网页「地图」切换面板中的图层一致；网页的 maxZoom 都是 18。
LAYERS = {
    "street-zh": ("/wmts/google-street-zh/osm_grid", "png"),   # 网页默认（中文）
    "street-en": ("/wmts/google-street-en/osm_grid", "png"),
    "sat-zh": ("/wmts/google-sat-zh/osm_grid", "jpg"),          # 卫星图（返回 JPEG）
    "sat-en": ("/wmts/google-sat-en/osm_grid", "jpg"),
}
# 中文地图去掉南海诸岛红色虚线的版本（虚线已由 coastline.py 改画成蓝色轮廓）。
# 不是 HiFleet 的图层：由 street-zh 原图处理得到，见 tile_clean.py。
CLEAN_LAYER = "street-zh-clean"
MIN_ZOOM, MAX_ZOOM = 2, 18
CACHE_DIR = Path(__file__).with_name("tiles_cache")
VIEWER = Path(__file__).with_name("map.html")
HEADERS = {
    "Referer": "https://www.hifleet.com/",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140 Safari/537.36",
}


def sign(path: str) -> str:
    ts = int(time.time()) + 3600
    digest = hashlib.md5(f"{path}-{ts}-0-0-{SIGN_KEY}".encode()).hexdigest()
    return f"{HOST}{path}?auth_key={ts}-0-0-{digest}"


def tile_path(layer: str, z: int, x: int, y: int) -> str:
    # 网页里卫星图的 URL 也写成 .png，只是服务端返回 JPEG。
    return f"{LAYERS[layer][0]}/{z}/{x}/{y}.png"


def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    lat = max(min(lat, 85.0511), -85.0511)
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


class TileStore:
    """先读磁盘缓存，没有就去 HiFleet 拉取并写入缓存。"""

    def __init__(self, session: aiohttp.ClientSession, cache_dir: Path = CACHE_DIR):
        self.session = session
        self.cache_dir = cache_dir
        self.sem = asyncio.Semaphore(8)  # 控制并发，避免给对方服务器太大压力

    def file(self, layer: str, z: int, x: int, y: int) -> Path:
        return self.cache_dir / layer / str(z) / str(x) / f"{y}.{LAYERS[layer][1]}"

    async def get(self, layer: str, z: int, x: int, y: int) -> bytes | None:
        f = self.file(layer, z, x, y)
        if f.exists():
            return f.read_bytes()
        async with self.sem:
            for attempt in range(3):
                try:
                    async with self.session.get(sign(tile_path(layer, z, x, y)), headers=HEADERS) as r:
                        if r.status == 404:
                            return None
                        r.raise_for_status()
                        data = await r.read()
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if attempt == 2:
                        return None
                    await asyncio.sleep(1 + attempt)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        return data

    async def get_clean(self, z: int, x: int, y: int) -> bytes | None:
        """中文地图去掉南海诸岛红色虚线后的版本，单独缓存；原图缓存保持不变。"""
        f = self.cache_dir / CLEAN_LAYER / str(z) / str(x) / f"{y}.png"
        if f.exists():
            return f.read_bytes()
        raw = await self.get("street-zh", z, x, y)
        if raw is None:
            return None
        # 依赖 scipy/scikit-image，只有用到这个图层时才导入。server.py 按包导入，直接运行脚本时按模块导入。
        try:
            from .tile_clean import remove_dashes
        except ImportError:
            from tile_clean import remove_dashes
        data = await asyncio.to_thread(remove_dashes, raw, z, x, y)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        return data


# ---------- serve：本地瓦片代理 ----------

async def handle_tile(request: web.Request) -> web.Response:
    layer = request.match_info["layer"]
    if layer not in LAYERS and layer != CLEAN_LAYER:
        raise web.HTTPNotFound()
    try:
        z, x = int(request.match_info["z"]), int(request.match_info["x"])
        y = int(request.match_info["y"].split(".")[0])
    except ValueError:
        raise web.HTTPBadRequest()
    if not (MIN_ZOOM <= z <= MAX_ZOOM and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise web.HTTPNotFound()
    store = request.app["store"]
    if layer == CLEAN_LAYER:
        data = await store.get_clean(z, x, y)
    else:
        data = await store.get(layer, z, x, y)
    if data is None:
        raise web.HTTPNotFound()
    ctype = "image/jpeg" if LAYERS.get(layer, ("", "png"))[1] == "jpg" else "image/png"
    return web.Response(body=data, content_type=ctype,
                        headers={"Cache-Control": "public, max-age=86400",
                                 "Access-Control-Allow-Origin": "*"})


async def handle_index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(VIEWER)


async def _on_startup(app: web.Application) -> None:
    app["session"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    app["store"] = TileStore(app["session"])


async def _on_cleanup(app: web.Application) -> None:
    await app["session"].close()


def setup(app: web.Application) -> None:
    """把瓦片代理挂到任意 aiohttp 应用上：GET /tiles/<layer>/{z}/{x}/{y}.png。"""
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_get("/tiles/{layer}/{z}/{x}/{y}", handle_tile)


def serve(host: str, port: int) -> None:
    app = web.Application()
    setup(app)
    app.router.add_get("/", handle_index)
    print(f"打开 http://{host}:{port}/   瓦片接口: /tiles/<layer>/{{z}}/{{x}}/{{y}}.png  layer={list(LAYERS)}")
    web.run_app(app, host=host, port=port, print=None)


# ---------- download：离线批量下载 ----------

async def download(layer: str, bbox: tuple[float, float, float, float], z0: int, z1: int) -> None:
    west, south, east, north = bbox
    jobs = []
    for z in range(z0, z1 + 1):
        x0, y0 = lonlat_to_tile(west, north, z)
        x1, y1 = lonlat_to_tile(east, south, z)
        jobs += [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
    print(f"{layer}: z{z0}-{z1} 共 {len(jobs)} 张瓦片 -> {CACHE_DIR / layer}")
    if len(jobs) > 200_000:
        raise SystemExit("瓦片数量过多，请缩小范围或层级（每升一级数量约 ×4）。")

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        store = TileStore(session)
        done = failed = 0
        for i in range(0, len(jobs), 200):
            batch = jobs[i:i + 200]
            res = await asyncio.gather(*(store.get(layer, *j) for j in batch))
            done += len(batch)
            failed += sum(r is None for r in res)
            print(f"\r{done}/{len(jobs)}  失败/不存在 {failed}", end="", flush=True)
    print()


def main() -> None:
    ap = argparse.ArgumentParser(description="HiFleet 底图瓦片代理与下载")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="启动本地瓦片代理和地图页面")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8100)
    d = sub.add_parser("download", help="按经纬度范围离线下载瓦片")
    d.add_argument("--layer", default="street-zh", choices=list(LAYERS))
    d.add_argument("--bbox", nargs=4, type=float, metavar=("WEST", "SOUTH", "EAST", "NORTH"),
                   default=(102, 3, 122, 23), help="默认南海：102 3 122 23")
    d.add_argument("--zoom", default="2-8", help="层级范围，如 2-10 或 12")
    args = ap.parse_args()

    if args.cmd == "serve":
        serve(args.host, args.port)
    else:
        lo, _, hi = args.zoom.partition("-")
        z0, z1 = int(lo), int(hi or lo)
        if not (MIN_ZOOM <= z0 <= z1 <= MAX_ZOOM):
            raise SystemExit(f"层级需在 {MIN_ZOOM}-{MAX_ZOOM} 之间")
        asyncio.run(download(args.layer, tuple(args.bbox), z0, z1))


if __name__ == "__main__":
    main()
