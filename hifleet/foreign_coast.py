"""从 Natural Earth 1:10m 国家边界提取南海周边他国陆地，输出 foreign_coastline.geojson。

zones.py 用它外扩他国 24 / 200 海里：我方分层遇到他国 24 海里就收住，他国 200 海里在地图上半透明标出。
这是按陆地轮廓外扩的近似范围，不是各国按领海基线主张的法律界线。

不输出中国（含港澳台），也不输出 Natural Earth 里归属待定的南沙群岛、黄岩岛：这些由 coastline.py 提取。
只保留地图范围外扩 200 海里以内的陆地（再远的外扩不到地图里）。
外扩用的是整块国土（含陆上国界），内陆国没有海域，要排除；印度在范围内只剩东北内陆一角，也排除。

用法：
    python hifleet/foreign_coast.py                       # 下载 Natural Earth 数据并生成
    python hifleet/foreign_coast.py -i ne_10m_admin_0_countries.geojson   # 用已下载的文件
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path

import shapely
from shapely.geometry import box, mapping, shape

URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/"
       "geojson/ne_10m_admin_0_countries.geojson")
# 中国、港澳台，Natural Earth 里归属待定的南沙群岛、黄岩岛，内陆国老挝，以及只剩内陆一角的印度。
EXCLUDE = {"CHN", "HKG", "MAC", "TWN", "PGA", "SCR", "LAO", "IND"}
# 地图范围（server.py 订阅 102–122°E、3–23°N，前端最大可拖到 100–127°E、1–25°N）外扩约 4°。
CLIP = (96.0, -3.0, 131.0, 29.0)
# 化简容差（度），约 100 米，远小于 24 海里。
SIMPLIFY = 0.001
ROOT = Path(__file__).resolve().parent.parent


def rounded(geom, ndigits: int = 4):
    def rnd(v):
        return [rnd(x) for x in v] if isinstance(v, (list, tuple)) else round(v, ndigits)
    g = mapping(geom)
    return {"type": g["type"], "coordinates": rnd(g["coordinates"])}


def build(countries: dict) -> dict:
    clip = box(*CLIP)
    features = []
    for f in countries["features"]:
        p = f["properties"]
        if p["ADM0_A3"] in EXCLUDE:
            continue
        geom = shapely.make_valid(shape(f["geometry"]))
        if not geom.intersects(clip):
            continue
        geom = geom.intersection(clip).simplify(SIMPLIFY)
        if geom.is_empty or geom.area == 0:
            continue
        code = p["ISO_A2_EH"] if p["ISO_A2_EH"] != "-99" else p["ADM0_A3"]
        features.append({"type": "Feature",
                         "properties": {"code": code, "name": p.get("NAME_ZH") or p["ADMIN"]},
                         "geometry": rounded(geom)})
    return {"type": "FeatureCollection",
            "properties": {"source": "Natural Earth 1:10m admin 0 countries", "clip": list(CLIP),
                           "note": "他国陆地轮廓，用于外扩近似的 24 / 200 海里范围，非法律界线"},
            "features": features}


def main() -> None:
    ap = argparse.ArgumentParser(description="提取南海周边他国陆地轮廓")
    ap.add_argument("-i", "--input", type=Path, help="已下载的 ne_10m_admin_0_countries.geojson；不给时从网上下载")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "foreign_coastline.geojson")
    args = ap.parse_args()
    if args.input:
        countries = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        print(f"下载 {URL}")
        with urllib.request.urlopen(URL, timeout=120) as resp:
            countries = json.loads(resp.read().decode("utf-8"))
    fc = build(countries)
    text = json.dumps(fc, ensure_ascii=False, separators=(",", ":"))
    args.output.write_text(text, encoding="utf-8")
    names = "、".join(f["properties"]["name"] for f in fc["features"])
    print(f"他国陆地 {len(fc['features'])} 个（{names}）-> {args.output}（约 {len(text) // 1024} KB）")


if __name__ == "__main__":
    main()
