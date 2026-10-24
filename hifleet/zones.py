"""由 coastline.geojson 的蓝色岛礁轮廓生成 12 / 24 / 200 海里分层，输出 zones.geojson。

分层是到最近岛礁轮廓的距离：
    0–12 海里   band=12   （红）
    12–24 海里  band=24   （橙）
    24–200 海里 band=200  （绿）
蓝色轮廓内部是岛礁本身（band=0），不画分层；前端判断预警时把它算作最高一级（12 海里内）。
这是按轮廓直接外扩的距离分层，不是按领海基线划定的法律界线。

遇到他国 24 海里就收住：24 / 200 海里层扣掉他国陆地外扩 24 海里的范围，
扣完后不再连着我方岛礁的碎块（被他国 24 海里隔开的另一侧海域）一并去掉。12 海里层不扣。
他国陆地来自 foreign_coastline.geojson（hifleet/foreign_coast.py 生成）。
他国 200 海里范围（扣掉陆地）单独写入 foreign_zones.geojson，前端用半透明白色叠在分层下面，
和我方绿色重叠的部分就是双方 200 海里重叠区。

另外为每个岛礁轮廓单独输出它自己的 12 / 24 海里范围，写入 island_zones.geojson：
地图平时只画融合后的分层，有船进入某个岛礁 12 / 24 海里时，前端用它画出这个岛礁的边界线。
24 海里范围同样在他国 24 海里处收住。
要素属性 target 是轮廓编号（coastline.geojson 里的顺序，从 1 起，和安防模型的“轮廓 #n”一致）。

距离要按地球表面算：每个轮廓投影到以它自己为中心的等距方位投影（AEQD）里外扩，
再转回经纬度合并。200 海里内这种投影的距离误差在千分之一以下。
他国大块陆地（越南、加里曼丹等）先按 2° 网格切开再外扩，保证每块离投影中心都不远。

用法：
    python hifleet/foreign_coast.py    # 先生成他国陆地（只需一次）
    python hifleet/zones.py            # 写出 zones.geojson、island_zones.geojson 和 foreign_zones.geojson
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import shapely
from pyproj import Transformer
from shapely.geometry import box, mapping, shape
from shapely.ops import transform

NM = 1852.0  # 1 海里 = 1852 米
BANDS = (12, 24, 200)
# 化简容差（度）：12/24 海里约 50 米，200 海里约 200 米，远小于分层宽度。
SIMPLIFY = {12: 0.0005, 24: 0.0005, 200: 0.002}
# 单个岛礁的 12 / 24 海里范围只用于显示边界线和判断船靠近哪个岛礁。
ISLAND_BANDS = (12, 24)
# 他国陆地切块外扩用的网格（度）。
GRID = 2.0
# 他国 200 海里范围扣陆地时，陆地化简容差（度，约 500 米），只影响显示。
LAND_SIMPLIFY = 0.005
ROOT = Path(__file__).resolve().parent.parent


def buffer_nm(poly, nm: float):
    """在以 poly 中心为原点的等距方位投影里外扩 nm 海里，返回经纬度多边形。"""
    c = poly.centroid
    proj = f"+proj=aeqd +lat_0={c.y} +lon_0={c.x} +datum=WGS84 +units=m"
    fwd = Transformer.from_crs("EPSG:4326", proj, always_xy=True).transform
    inv = Transformer.from_crs(proj, "EPSG:4326", always_xy=True).transform
    return transform(inv, transform(fwd, poly).buffer(nm * NM, quad_segs=16))


def rounded(geom, ndigits: int = 5):
    """GeoJSON 坐标保留 5 位小数（约 1 米）。

    先按同样精度对齐网格（set_precision 会修好对齐后贴在一起的边），直接四舍五入可能产生自相交。
    """
    geom = polygonal(shapely.set_precision(geom, 10 ** -ndigits))
    def rnd(v):
        return [rnd(x) for x in v] if isinstance(v, (list, tuple)) else round(v, ndigits)
    g = mapping(geom)
    return {"type": g["type"], "coordinates": rnd(g["coordinates"])}


def polygonal(geom):
    """差集运算可能顺带产生线、点碎片，只保留面，保证输出是 Polygon / MultiPolygon。"""
    parts = [g for g in getattr(geom, "geoms", [geom]) if g.geom_type in ("Polygon", "MultiPolygon")]
    return shapely.union_all(parts) if parts else shapely.Polygon()


def pieces(geom, size: float = GRID):
    """把面拆成单个多边形；跨度超过 size 度的按网格切开，切开后的外扩并集不变。"""
    for poly in getattr(geom, "geoms", [geom]):
        x0, y0, x1, y1 = poly.bounds
        if x1 - x0 <= size and y1 - y0 <= size:
            yield poly
            continue
        gx, gy = int(x0 // size), int(y0 // size)
        for i in range(gx, int(x1 // size) + 1):
            for j in range(gy, int(y1 // size) + 1):
                part = poly.intersection(box(i * size, j * size, (i + 1) * size, (j + 1) * size))
                for q in getattr(part, "geoms", [part]):
                    if q.geom_type == "Polygon" and not q.is_empty:
                        yield q


def foreign_ranges(foreign: dict):
    """他国陆地并集，以及陆地外扩 24 / 200 海里的范围（含陆地）。"""
    land = shapely.union_all([shapely.make_valid(shape(f["geometry"])) for f in foreign["features"]])
    parts = list(pieces(land))
    ranges = {nm: shapely.union_all([buffer_nm(p, nm) for p in parts]).simplify(SIMPLIFY[nm]) for nm in (24, 200)}
    return land, ranges


def connected(geom, islands):
    """只保留和我方岛礁相连的部分：被他国 24 海里隔开的碎块不算我方分层。"""
    return shapely.union_all([g for g in getattr(geom, "geoms", [geom]) if g.intersects(islands)])


def zone_areas(coastline: dict, foreign: dict):
    """返回 (岛礁并集, 收住后的 12/24/200 累计范围, 他国陆地, 他国 24/200 范围)。"""
    polys = [shapely.make_valid(shape(f["geometry"])) for f in coastline["features"]]
    # 挖掉岛礁内部用的轮廓稍作化简（约 11 米），否则 12 海里层要带上全部高精度轮廓，文件大 30 倍。
    # 前端蓝线画在分层上面，这点差别看不出来。
    islands = shapely.union_all(polys).simplify(0.0001)
    cumulative = {}
    for nm in BANDS:
        cumulative[nm] = shapely.union_all([buffer_nm(p, nm) for p in polys]).simplify(SIMPLIFY[nm])
        print(f"{nm} 海里外扩完成")
    land, ranges = foreign_ranges(foreign)
    print("他国 24 / 200 海里外扩完成")
    # 12 海里层不让；24 / 200 海里层扣掉他国 24 海里，再去掉不连着岛礁的碎块。
    allowed = connected(polygonal(cumulative[200].difference(ranges[24]).union(cumulative[12])), islands)
    for nm in (24, 200):
        cumulative[nm] = polygonal(cumulative[nm].intersection(allowed))
    return islands, cumulative, land, ranges


def build(islands, cumulative) -> dict:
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
                           "note": "到岛礁轮廓的距离分层，在他国 24 海里处收住，非法律界线"},
            "features": features}


def build_foreign(land, ranges) -> dict:
    """他国 200 海里范围（扣掉陆地），前端半透明白色显示。"""
    geom = polygonal(ranges[200].difference(land.simplify(LAND_SIMPLIFY)))
    return {"type": "FeatureCollection",
            "properties": {"source": "foreign_coastline.geojson", "bandsNm": [200],
                           "note": "他国陆地外扩 200 海里的近似范围，非法律界线"},
            "features": [{"type": "Feature", "properties": {"band": 200, "label": "他国 200 海里"},
                          "geometry": rounded(geom)}]}


def build_islands(coastline: dict, allowed24) -> dict:
    """每个岛礁轮廓各自的 12 / 24 海里范围（含岛礁本身），不同岛礁之间不合并。

    24 海里范围和融合分层一样，在他国 24 海里处收住（与收住后的 24 海里累计范围求交）。
    """
    features = []
    for i, f in enumerate(coastline["features"], start=1):
        poly = shapely.make_valid(shape(f["geometry"]))
        if poly.is_empty:
            continue
        group = f.get("properties", {}).get("group", "岛礁")
        for nm in ISLAND_BANDS:
            geom = buffer_nm(poly, nm).simplify(SIMPLIFY[nm])
            if nm == 24 and not allowed24.contains(geom):
                geom = geom.intersection(allowed24)
            features.append({"type": "Feature",
                             "properties": {"target": i, "group": group, "band": nm},
                             "geometry": rounded(polygonal(geom))})
    return {"type": "FeatureCollection",
            "properties": {"source": "coastline.geojson", "bandsNm": list(ISLAND_BANDS),
                           "note": "单个岛礁轮廓的距离范围，在他国 24 海里处收住，非法律界线"},
            "features": features}


def write(path: Path, fc: dict) -> str:
    text = json.dumps(fc, ensure_ascii=False, separators=(",", ":"))
    path.write_text(text, encoding="utf-8")
    return text


def main() -> None:
    ap = argparse.ArgumentParser(description="由岛礁轮廓生成 12/24/200 海里分层")
    ap.add_argument("-i", "--input", type=Path, default=ROOT / "coastline.geojson")
    ap.add_argument("--foreign", type=Path, default=ROOT / "foreign_coastline.geojson",
                    help="他国陆地轮廓（hifleet/foreign_coast.py 生成）")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "zones.geojson")
    ap.add_argument("--islands-output", type=Path, default=ROOT / "island_zones.geojson")
    ap.add_argument("--foreign-output", type=Path, default=ROOT / "foreign_zones.geojson")
    args = ap.parse_args()
    if not args.foreign.exists():
        raise SystemExit(f"缺少 {args.foreign}，请先运行 python hifleet/foreign_coast.py")
    coastline = json.loads(args.input.read_text(encoding="utf-8"))
    foreign = json.loads(args.foreign.read_text(encoding="utf-8"))
    islands, cumulative, land, ranges = zone_areas(coastline, foreign)
    fc = build(islands, cumulative)
    write(args.output, fc)
    sizes = {f["properties"]["band"]: len(json.dumps(f["geometry"])) // 1024 for f in fc["features"]}
    print(f"分层 {list(BANDS)} 海里 -> {args.output}（各层约 {sizes} KB）")
    text = write(args.foreign_output, build_foreign(land, ranges))
    print(f"他国 200 海里范围 -> {args.foreign_output}（约 {len(text) // 1024} KB）")
    islands_fc = build_islands(coastline, cumulative[24])
    text = write(args.islands_output, islands_fc)
    print(f"单岛 {list(ISLAND_BANDS)} 海里范围 {len(islands_fc['features'])} 个 -> {args.islands_output}（约 {len(text) // 1024} KB）")


if __name__ == "__main__":
    main()
