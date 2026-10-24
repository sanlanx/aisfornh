"""由 coastline.geojson 的蓝色岛礁轮廓生成 12 / 24 / 200 海里分层，输出 zones.geojson。

分层是到最近岛礁轮廓的距离：
    0–12 海里   band=12   （红）
    12–24 海里  band=24   （橙）
    24–200 海里 band=200  （绿）
蓝色轮廓内部是岛礁本身（band=0），不画分层；前端判断预警时把它算作最高一级（12 海里内）。
这是按轮廓直接外扩的距离分层，不是按领海基线划定的法律界线。

另外为每个岛礁轮廓单独输出它自己的 12 / 24 海里范围，写入 island_zones.geojson：
地图平时只画融合后的分层，有船进入某个岛礁 12 / 24 海里时，前端用它画出这个岛礁的边界线。
要素属性 target 是轮廓编号（coastline.geojson 里的顺序，从 1 起，和安防模型的“轮廓 #n”一致）。

距离要按地球表面算：每个轮廓投影到以它自己为中心的等距方位投影（AEQD）里外扩，
再转回经纬度合并。200 海里内这种投影的距离误差在千分之一以下。

用法：
    python hifleet/zones.py            # 读取 coastline.geojson，写出 zones.geojson 和 island_zones.geojson
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import shapely
from pyproj import Transformer
from shapely.geometry import mapping, shape
from shapely.ops import transform

NM = 1852.0  # 1 海里 = 1852 米
BANDS = (12, 24, 200)
# 化简容差（度）：12/24 海里约 50 米，200 海里约 200 米，远小于分层宽度。
SIMPLIFY = {12: 0.0005, 24: 0.0005, 200: 0.002}
# 单个岛礁的 12 / 24 海里范围只用于显示边界线和判断船靠近哪个岛礁。
ISLAND_BANDS = (12, 24)
ROOT = Path(__file__).resolve().parent.parent


def buffer_nm(poly, nm: float):
    """在以 poly 中心为原点的等距方位投影里外扩 nm 海里，返回经纬度多边形。"""
    c = poly.centroid
    proj = f"+proj=aeqd +lat_0={c.y} +lon_0={c.x} +datum=WGS84 +units=m"
    fwd = Transformer.from_crs("EPSG:4326", proj, always_xy=True).transform
    inv = Transformer.from_crs(proj, "EPSG:4326", always_xy=True).transform
    return transform(inv, transform(fwd, poly).buffer(nm * NM, quad_segs=16))


def rounded(geom, ndigits: int = 5):
    """GeoJSON 坐标保留 5 位小数（约 1 米）。"""
    def rnd(v):
        return [rnd(x) for x in v] if isinstance(v, (list, tuple)) else round(v, ndigits)
    g = mapping(geom)
    return {"type": g["type"], "coordinates": rnd(g["coordinates"])}


def polygonal(geom):
    """差集运算可能顺带产生线、点碎片，只保留面，保证输出是 Polygon / MultiPolygon。"""
    parts = [g for g in getattr(geom, "geoms", [geom]) if g.geom_type in ("Polygon", "MultiPolygon")]
    return shapely.union_all(parts) if parts else shapely.Polygon()


def build(coastline: dict) -> dict:
    polys = [shapely.make_valid(shape(f["geometry"])) for f in coastline["features"]]
    # 挖掉岛礁内部用的轮廓稍作化简（约 11 米），否则 12 海里层要带上全部高精度轮廓，文件大 30 倍。
    # 前端蓝线画在分层上面，这点差别看不出来。
    islands = shapely.union_all(polys).simplify(0.0001)
    cumulative = {}
    for nm in BANDS:
        cumulative[nm] = shapely.union_all([buffer_nm(p, nm) for p in polys]).simplify(SIMPLIFY[nm])
        print(f"{nm} 海里外扩完成")
    bands = {
        12: cumulative[12].difference(islands),
        24: cumulative[24].difference(cumulative[12]),
        200: cumulative[200].difference(cumulative[24]),
    }
    labels = {12: "12 海里内", 24: "12–24 海里", 200: "24–200 海里"}
    # band=0 是岛礁本身（蓝色轮廓内部）：前端不画，只用来判断船是否在岛礁上（按 12 海里内预警）。
    features = [{"type": "Feature", "properties": {"band": 0, "label": "岛礁"},
                 "geometry": rounded(polygonal(islands))}]
    features += [{"type": "Feature", "properties": {"band": nm, "label": labels[nm]},
                  "geometry": rounded(polygonal(bands[nm]))} for nm in BANDS]
    return {"type": "FeatureCollection",
            "properties": {"source": "coastline.geojson", "bandsNm": list(BANDS),
                           "note": "到岛礁轮廓的距离分层，非法律界线"},
            "features": features}


def build_islands(coastline: dict) -> dict:
    """每个岛礁轮廓各自的 12 / 24 海里范围（含岛礁本身），不同岛礁之间不合并。"""
    features = []
    for i, f in enumerate(coastline["features"], start=1):
        poly = shapely.make_valid(shape(f["geometry"]))
        if poly.is_empty:
            continue
        group = f.get("properties", {}).get("group", "岛礁")
        for nm in ISLAND_BANDS:
            geom = polygonal(buffer_nm(poly, nm).simplify(SIMPLIFY[nm]))
            features.append({"type": "Feature",
                             "properties": {"target": i, "group": group, "band": nm},
                             "geometry": rounded(geom)})
    return {"type": "FeatureCollection",
            "properties": {"source": "coastline.geojson", "bandsNm": list(ISLAND_BANDS),
                           "note": "单个岛礁轮廓的距离范围，非法律界线"},
            "features": features}


def main() -> None:
    ap = argparse.ArgumentParser(description="由岛礁轮廓生成 12/24/200 海里分层")
    ap.add_argument("-i", "--input", type=Path, default=ROOT / "coastline.geojson")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "zones.geojson")
    ap.add_argument("--islands-output", type=Path, default=ROOT / "island_zones.geojson")
    ap.add_argument("--islands-only", action="store_true", help="只生成 island_zones.geojson")
    args = ap.parse_args()
    coastline = json.loads(args.input.read_text(encoding="utf-8"))
    if not args.islands_only:
        fc = build(coastline)
        args.output.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        sizes = {f["properties"]["band"]: len(json.dumps(f["geometry"])) // 1024 for f in fc["features"]}
        print(f"分层 {list(BANDS)} 海里 -> {args.output}（各层约 {sizes} KB）")
    islands = build_islands(coastline)
    text = json.dumps(islands, ensure_ascii=False, separators=(",", ":"))
    args.islands_output.write_text(text, encoding="utf-8")
    print(f"单岛 {list(ISLAND_BANDS)} 海里范围 {len(islands['features'])} 个 -> {args.islands_output}（约 {len(text) // 1024} KB）")


if __name__ == "__main__":
    main()
