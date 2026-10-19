"""从 HiFleet 中文底图瓦片勾勒南海岛礁轮廓，输出 GeoJSON。

底图里有两种情况：
1. 白色陆地直接与蓝色海洋相接：沿陆海分界勾出闭合轮廓（kind=coast）；
2. 岛礁群用闭合的红色虚线画出：把每段虚线首尾相接串成闭合圈，再平滑成曲线；
   嵌套的小圈并入最外层，每个最大闭合图形输出一个闭合环（kind=reef）。
   岛外已有虚线圈时只输出虚线圈。

虚线在任何层级都是约 12 像素一段，层级越高一圈上的段数越多，轮廓越准：
z12 约 38 米/像素，z13 约 19 米/像素。

只处理南海诸岛（东沙、西沙、中沙、南沙，范围见 REGIONS），大陆沿岸和外国岛屿不输出。
流程：在 z12 上逐张瓦片找出所有虚线和白色小岛，归组后逐片在 z13 上提取。

用法：
    python hifleet/coastline.py --download                       # 全部南海诸岛，缺的瓦片自动下载
    python hifleet/coastline.py --bbox 111.55 16.40 111.80 16.60  # 只测试一小块
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as ndi
from scipy.spatial import cKDTree
from skimage import measure

from hifleet_tiles import CACHE_DIR, lonlat_to_tile

SEA = (170, 198, 238)
LAND = (245, 244, 238)
EIGHT = np.ones((3, 3), bool)


def stitch(z: int, bbox: tuple[float, float, float, float], layer: str = "street-zh"):
    """拼接 bbox 覆盖的瓦片，返回 RGB 数组、左上角瓦片号和缺失瓦片数。缺失瓦片按海洋处理。"""
    west, south, east, north = bbox
    x0, y0 = lonlat_to_tile(west, north, z)
    x1, y1 = lonlat_to_tile(east, south, z)
    img = np.empty(((y1 - y0 + 1) * 256, (x1 - x0 + 1) * 256, 3), np.uint8)
    img[:] = SEA
    missing = 0
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            f = CACHE_DIR / layer / str(z) / str(x) / f"{y}.png"
            if f.exists():
                img[(y - y0) * 256:(y - y0 + 1) * 256, (x - x0) * 256:(x - x0 + 1) * 256] = \
                    np.asarray(Image.open(f).convert("RGB"))
            else:
                missing += 1
    return img, (x0, y0), missing


def near(img: np.ndarray, color: tuple[int, int, int], tol: int) -> np.ndarray:
    return np.all(np.abs(img.astype(np.int16) - color) <= tol, axis=-1)


def disk(r: int) -> np.ndarray:
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    return xx * xx + yy * yy <= r * r


def land_pixels(img: np.ndarray):
    """返回 (确定是陆地的像素, 明显是陆地的像素, 红色像素)。

    很小的岛只有几个像素，被抗锯齿混成海色和米白之间的颜色，没有一个纯米白像素。
    这类像素落在“海色 → 米白”的颜色连线上：蓝通道基本不变（238），红绿按比例升高。
    注记白边 (252,252,252) 和海色混合时蓝通道也会升高，混合比例超过约 0.2 就超出蓝通道容差，
    所以要求每块陆地里至少有一个“明显”的像素（纯米白或混合比例 >= 0.3）。
    """
    r, g, b = (img[..., c].astype(np.int16) for c in range(3))
    red = (r - g > 70) & (r - b > 50)
    # 纯米白。注记文字与白边之间的中性灰也会落进容差，要求偏暖（红比蓝高）排除掉。
    beige = near(img, LAND, 6) & (r - b >= 4)
    t = (r - SEA[0]) / (LAND[0] - SEA[0])
    # 蓝通道必须接近海色、且红 < 蓝：注记文字的中性灰（如 232,232,232）红蓝相等，排除掉。
    blend = (np.abs(b - SEA[2]) <= 3) & (r < b) & \
        (np.abs(g - (SEA[1] + t * (LAND[1] - SEA[1]))) <= 6) & ~red
    certain = beige | (blend & (t >= 0.25))
    strong = beige | (blend & (t >= 0.3))
    return certain, strong, red


def classify(img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """返回陆地掩码和海上红色虚线掩码。"""
    certain, strong, red = land_pixels(img)
    sea = near(img, SEA, 8)
    # 注记白边、文字、红点、抗锯齿等其余像素，归给离它最近的确定像素（海或陆地）：
    # 海上的注记归海，压在岛上的注记（如黄岩岛）归陆地，不会在海岸线上挖出缺口。
    idx = ndi.distance_transform_edt(~(sea | certain), return_distances=False, return_indices=True)
    land = certain[idx[0], idx[1]]
    del idx, sea, certain
    # 只保留含“明显”陆地像素的块，去掉注记白边抗锯齿形成的细环。
    lab, n = ndi.label(land, EIGHT)
    if n:
        keep = ndi.maximum(strong, lab, np.arange(n + 1)) > 0
        keep[0] = False
        land = keep[lab]
    del strong
    # 几乎全落在陆地里的红色是城市符号或红色地名，不是虚线。
    lab, n = ndi.label(red, EIGHT)
    if n:
        keep = ndi.mean(land, lab, np.arange(n + 1)) < 0.8
        keep[0] = False
        red = keep[lab]
    return land, red


# ---------- 虚线：逐段识别，再首尾相接串成闭合圈 ----------

@dataclass
class Dashes:
    ends: np.ndarray  # (N, 2, 2) 每段虚线中心线的两个端点（行, 列）
    dirs: np.ndarray  # (N, 2, 2) 两个端点处朝外的单位方向


def find_dashes(red: np.ndarray, min_px: int = 3) -> Dashes:
    """每个红色连通块是一段虚线；用主成分方向求它的中心线和两个端点。"""
    lab, n = ndi.label(red, EIGHT)
    ys, xs = np.nonzero(lab)
    ids = lab[ys, xs]
    order = np.argsort(ids, kind="stable")
    ys, xs, ids = ys[order], xs[order], ids[order]
    bounds = np.searchsorted(ids, np.arange(1, n + 2))
    ends, dirs = [], []
    for a, b in zip(bounds[:-1], bounds[1:]):
        if b - a < min_px:
            continue
        pts = np.column_stack([ys[a:b], xs[a:b]]).astype(float)
        c = pts.mean(axis=0)
        axis = np.linalg.eigh(np.cov((pts - c).T))[1][:, -1]
        t = (pts - c) @ axis
        ends.append([c + axis * t.min(), c + axis * t.max()])
        dirs.append([-axis, axis])
    return Dashes(np.array(ends).reshape(-1, 2, 2), np.array(dirs).reshape(-1, 2, 2))


def endpoint_spacing(d: Dashes) -> float:
    """相邻两段虚线端点之间的典型距离（像素）。"""
    p = d.ends.reshape(-1, 2)
    dist, idx = cKDTree(p).query(p, k=3)
    # 最近的端点可能是自己这段的另一端，跳过同一段。
    other = np.where(idx[:, 1] // 2 != np.arange(len(p)) // 2, dist[:, 1], dist[:, 2])
    return float(np.median(other))


def link(d: Dashes, partner: np.ndarray, radius: float, min_cos: float) -> int:
    """把空闲端点两两连起来：距离近、且连接方向和两段虚线走向一致的优先。返回新增连接数。"""
    p, u = d.ends.reshape(-1, 2), d.dirs.reshape(-1, 2)
    free = np.nonzero(partner < 0)[0]
    if len(free) < 2:
        return 0
    pairs = cKDTree(p[free]).query_pairs(radius, output_type="ndarray")
    if not len(pairs):
        return 0
    a, b = free[pairs[:, 0]], free[pairs[:, 1]]
    keep = a // 2 != b // 2
    a, b = a[keep], b[keep]
    v = p[b] - p[a]
    dist = np.hypot(v[:, 0], v[:, 1])
    unit = v / np.maximum(dist, 1e-9)[:, None]
    # A 端点朝外的方向要指向 B，B 端点朝外的方向要指回 A。贴得很近时方向不可靠，不检查。
    close = dist < 2.5
    ca = np.where(close, 1.0, (u[a] * unit).sum(1))
    cb = np.where(close, 1.0, -(u[b] * unit).sum(1))
    ok = (ca > min_cos) & (cb > min_cos)
    a, b = a[ok], b[ok]
    cost = (dist * (1 + 2 * (2 - ca - cb)))[ok]
    added = 0
    for k in np.argsort(cost):
        i, j = a[k], b[k]
        if partner[i] < 0 and partner[j] < 0:
            partner[i], partner[j] = j, i
            added += 1
    return added


def other_end(partner: np.ndarray, e: int) -> int:
    """从空闲端点 e 沿链走到另一头，返回那一头的空闲端点；链本身闭合时返回 -1。"""
    cur = e
    while True:
        o = cur ^ 1  # 同一段虚线的另一端
        q = partner[o]
        if q < 0:
            return o
        if q == e:
            return -1
        cur = q


def close_chains(d: Dashes, partner: np.ndarray, radius: float, min_dashes: int = 6) -> int:
    """自闭合：未闭合链的头尾离得近就直接连上，不检查方向。

    钩形、细长礁盘在窄尖处掉头时，内外两条弧的末段虚线并排、方向相反，
    方向检查会拒绝连接，整圈因此断开。只连同一条链的首尾，不会把相邻的两个圈粘在一起。
    缺口必须小于链周长的 1/4，避免把一小段弧自己闭成假的小圈。
    """
    p = d.ends.reshape(-1, 2)
    added = 0
    for e in np.nonzero(partner < 0)[0]:
        if partner[e] >= 0:
            continue
        f = other_end(partner, e)
        if f < 0 or f == (e ^ 1):
            continue
        gap = np.hypot(*(p[e] - p[f]))
        if gap > radius:
            continue
        # 沿链统计段数和周长（虚线段长度加段间连接长度）。
        count, length, cur = 1, np.hypot(*(p[e] - p[e ^ 1])), e
        while (cur ^ 1) != f:
            nxt = partner[cur ^ 1]
            length += np.hypot(*(p[cur ^ 1] - p[nxt])) + np.hypot(*(p[nxt] - p[nxt ^ 1]))
            cur = nxt
            count += 1
        if count >= min_dashes and gap < 0.25 * (length + gap):
            partner[e], partner[f] = f, e
            added += 1
    return added


def chains(d: Dashes, partner: np.ndarray):
    """沿连接关系遍历，产出 (端点序列, 是否闭合, 段数)。"""
    n = len(d.ends)
    seen = np.zeros(n, bool)
    for s in range(n):
        if seen[s]:
            continue
        # 先从 s 的 0 端往回走到链头（或绕回 s 说明闭合）。
        cur, entry = s, 0
        closed = False
        while True:
            q = partner[2 * cur + entry]
            if q < 0:
                break
            cur, entry = q // 2, 1 - q % 2
            if cur == s:
                closed = True
                break
        # 再从链头正向走一遍，按顺序收集端点。
        start, entry = (s, 0) if closed else (cur, entry)
        pts, cur, count = [], start, 0
        while True:
            seen[cur] = True
            count += 1
            pts += [d.ends[cur, entry], d.ends[cur, 1 - entry]]
            q = partner[2 * cur + 1 - entry]
            if q < 0 or q // 2 == start:
                break
            cur, entry = q // 2, q % 2
        yield np.array(pts), closed, count


def chaikin(ring: np.ndarray, iterations: int = 3) -> np.ndarray:
    """Chaikin 割角平滑：闭合折线每次迭代点数翻倍，收敛成二次 B 样条曲线。"""
    for _ in range(iterations):
        q = np.roll(ring, -1, axis=0)
        out = np.empty((2 * len(ring), 2))
        out[0::2] = 0.75 * ring + 0.25 * q
        out[1::2] = 0.25 * ring + 0.75 * q
        ring = out
    return ring


def area(ring: np.ndarray) -> float:
    y, x = ring[:, 0], ring[:, 1]
    return 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def inside(ring: np.ndarray, outer: np.ndarray) -> bool:
    """ring 的点大多落在 outer 里，就认为被 outer 包住。"""
    sample = ring[:: max(1, len(ring) // 16)]
    return measure.points_in_poly(sample, outer).mean() > 0.8


def connect(d: Dashes, step: float) -> np.ndarray:
    """把所有虚线段的端点配对，返回 partner 数组（端点 -> 相连端点，-1 表示空闲）。"""
    partner = np.full(2 * len(d.ends), -1)
    # 先做局部连接：相邻虚线段，再补急转弯（离得近但转角大，一侧方向余弦只有 0.2~0.5）。
    link(d, partner, 2.5 * step, 0.5)
    link(d, partner, 1.5 * step, 0.15)
    # 局部就能闭合的圈先闭合，占住端点。否则后面的长距离连接可能把
    # 两个相邻圈共线的弧串到一起（如西礁和它南边的小圈），两个圈都断开。
    close_chains(d, partner, 6 * step)
    # 再放宽距离、收紧方向，补上被注记压断的缺口，最后再自闭合一次。
    link(d, partner, 8 * step, 0.8)
    link(d, partner, 20 * step, 0.9)
    close_chains(d, partner, 6 * step)
    return partner


def draw_polyline(canvas: np.ndarray, pts: np.ndarray, closed: bool) -> None:
    h, w = canvas.shape
    q = np.vstack([pts, pts[:1]]) if closed else pts
    for (y0, x0), (y1, x1) in zip(q[:-1], q[1:]):
        n = int(max(abs(y1 - y0), abs(x1 - x0))) + 2
        ys = np.clip(np.round(np.linspace(y0, y1, n)).astype(int), 0, h - 1)
        xs = np.clip(np.round(np.linspace(x0, x1, n)).astype(int), 0, w - 1)
        canvas[ys, xs] = True


def merge_touching(shape, rings: list[np.ndarray], opened: list[np.ndarray], step: float):
    """兜底：两两配对处理不了三条线交汇（大圈的弧接在另一个圈的边上，呈 T 形）。

    把未闭合的链和所有闭合圈按中心线画成细线，膨胀半个端点间距让交汇处连通，
    填充后取最外层轮廓，得到合并后的最大闭合图形。返回 (合并出的圈, 仍未闭合的链)。
    """
    if not opened:
        return [], opened
    r = int(math.ceil(step / 2)) + 1
    canvas = np.zeros(shape, bool)
    for pts in rings:
        draw_polyline(canvas, pts, True)
    for pts in opened:
        draw_polyline(canvas, pts, False)
    thick = ndi.binary_dilation(canvas, disk(r))
    del canvas
    filled = ndi.binary_fill_holes(thick)
    lab, _ = ndi.label(filled, EIGHT)
    del filled
    objs = ndi.find_objects(lab)
    merged, left = [], []
    done: set[int] = set()
    for pts in opened:
        iy = np.clip(np.round(pts[:, 0]).astype(int), 0, shape[0] - 1)
        ix = np.clip(np.round(pts[:, 1]).astype(int), 0, shape[1] - 1)
        k = int(np.bincount(lab[iy, ix]).argmax())
        sl = objs[k - 1] if k else None
        comp = (lab[sl] == k) if k else None
        # 真正围出了内部区域才算闭合；只是一段孤立的弧时仍然报告为未闭合。
        if not k or not (comp & ~thick[sl]).any():
            left.append(pts)
            continue
        if k in done:
            continue
        done.add(k)
        # 腐蚀回中心线位置，再取外轮廓、平滑。
        sub = ndi.binary_erosion(np.pad(comp, r + 1), disk(r))
        cs = measure.find_contours(sub.astype(np.float32), 0.5)
        if not cs:
            left.append(pts)
            continue
        ring = measure.approximate_polygon(max(cs, key=len), 1.0)[:-1]
        merged.append(ring + [sl[0].start - r - 1, sl[1].start - r - 1])
    return merged, left


def reef_rings(red: np.ndarray):
    """返回最外层闭合圈（已平滑）、未闭合的虚线链，以及统计信息。"""
    d = find_dashes(red)
    if len(d.ends) < 3:
        return [], [], {"dashes": len(d.ends)}
    step = endpoint_spacing(d)
    partner = connect(d, step)
    rings, opened, used = [], [], 0
    for pts, closed, count in chains(d, partner):
        if closed and count >= 3:
            rings.append(pts)
            used += count
        elif count >= 2:
            opened.append(pts)
    merged, opened = merge_touching(red.shape, rings, opened, step)
    used = len(d.ends) - sum(len(p) // 2 for p in opened)
    # 合并出的圈排在最前：它们包住了参与交汇的原有闭合圈，后者会作为嵌套被去掉。
    candidates = sorted(merged, key=area, reverse=True) + sorted(rings, key=area, reverse=True)
    outer: list[np.ndarray] = []
    for r in candidates:
        if not any(inside(r, o) for o in outer):
            outer.append(r)
    stats = {"dashes": len(d.ends), "dashesInRings": used, "rings": len(rings) + len(merged),
             "mergedRings": len(merged), "outerRings": len(outer), "endpointSpacing": round(step, 2)}
    return [chaikin(r) for r in outer], opened, stats


# ---------- 陆地海岸线 ----------

def land_rings(land: np.ndarray, tol: float):
    """每块陆地只取最外层轮廓（行, 列坐标，亚像素），已化简。一个像素的小岛也要输出。"""
    lab, _ = ndi.label(land, EIGHT)
    for i, sl in enumerate(ndi.find_objects(lab), start=1):
        sub = np.pad(lab[sl] == i, 1)
        c = max(measure.find_contours(ndi.binary_fill_holes(sub).astype(np.float32), 0.5), key=len)
        ring = measure.approximate_polygon(c, tol)[:-1]
        if len(ring) < 4:
            # 太小，化简后只剩几个点：用同样大小的小圆代替，地图上放大也能看到。
            cy, cx = c.mean(axis=0)
            rad = max(1.0, float(np.ptp(c, axis=0).max()) / 2)
            ang = np.linspace(0, 2 * math.pi, 12, endpoint=False)
            ring = np.column_stack([cy + rad * np.sin(ang), cx + rad * np.cos(ang)])
        yield ring + [sl[0].start - 1, sl[1].start - 1]


def to_lonlat(ring: np.ndarray, origin, z: int, close: bool = True) -> list[list[float]]:
    """像素坐标（行, 列，像素中心为整数）转经纬度。闭合环按 GeoJSON 要求首尾重复。"""
    n = 256 * 2 ** z
    gx = origin[0] * 256 + ring[:, 1] + 0.5
    gy = origin[1] * 256 + ring[:, 0] + 0.5
    lon = gx / n * 360.0 - 180.0
    lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * gy / n))))
    out = [[round(float(a), 6), round(float(b), 6)] for a, b in zip(lon, lat)]
    return out + out[:1] if close else out


def extract(z: int, bbox, tol: float, quiet: bool = False) -> dict:
    """把 bbox 当作一张图提取轮廓。"""
    img, origin, missing = stitch(z, bbox)
    if missing and not quiet:
        print(f"警告：z{z} 缺少 {missing} 张瓦片，按海洋处理。可加 --download 自动下载。")
    land, red = classify(img)
    del img
    reefs, opened, stats = reef_rings(red)
    del red
    features = []
    for r in reefs:
        features.append({"type": "Feature", "properties": {"kind": "reef"},
                         "geometry": {"type": "Polygon", "coordinates": [to_lonlat(r, origin, z)]}})
    # 已被虚线圈住的陆地不再单独勾勒。
    coasts = 0
    for r in land_rings(land, tol):
        if any(inside(r, o) for o in reefs):
            continue
        coasts += 1
        features.append({"type": "Feature", "properties": {"kind": "coast"},
                         "geometry": {"type": "Polygon", "coordinates": [to_lonlat(r, origin, z)]}})
    # 自检：没能串成闭合圈的虚线链，报告位置，方便定点复查。
    issues = []
    for pts in opened:
        c = pts.mean(axis=0)
        lon, lat = to_lonlat(c[None], origin, z, close=False)[0]
        issues.append({"lon": lon, "lat": lat, "dashes": len(pts) // 2})
    stats.update(coasts=coasts, unclosedChains=len(issues))
    if not quiet:
        print(f"虚线 {stats['dashes']} 段，其中 {stats.get('dashesInRings', 0)} 段串成 "
              f"{stats.get('rings', 0)} 个闭合圈，去掉嵌套后 {stats.get('outerRings', 0)} 个最大闭合图形；"
              f"端点间距 {stats.get('endpointSpacing', '-')} 像素")
        print(f"自检：未闭合的虚线链 {len(issues)} 处")
        for it in sorted(issues, key=lambda d: -d["dashes"])[:20]:
            print(f"  未闭合  经度 {it['lon']:.4f} 纬度 {it['lat']:.4f}  {it['dashes']} 段")
    return {"type": "FeatureCollection",
            "properties": {"source": "HiFleet street-zh", "zoom": z, "bbox": list(bbox),
                           "stats": stats, "unclosedDashes": issues},
            "features": features}


# ---------- 全南海：限定南海诸岛范围，低层级定位，高层级逐片提取 ----------

# 南海诸岛四个群岛的大致范围（经度, 纬度）。只是用来排除大陆沿岸和外国岛屿的筛选框，不是官方边界。
# 中沙北扩到神狐暗沙、一统暗沙（约 19.5°N），南扩到中南暗沙（约 14°N）；南沙东南边界外放到 115.9°E 一带。
REGIONS = {
    "东沙群岛": [(115.5, 20.2), (117.4, 20.2), (117.4, 21.5), (115.5, 21.5)],
    "西沙群岛": [(110.8, 15.4), (113.0, 15.4), (113.0, 17.4), (110.8, 17.4)],
    "中沙群岛": [(112.8, 13.8), (118.3, 13.8), (118.3, 19.6), (112.8, 19.6)],
    "南沙群岛": [(109.3, 7.0), (110.5, 9.5), (111.0, 12.0), (118.0, 12.0), (118.0, 10.9), (117.5, 9.9),
                 (116.7, 8.5), (116.0, 7.6), (115.9, 6.4), (115.0, 5.9), (114.0, 5.3), (113.0, 4.2),
                 (112.7, 3.4), (111.8, 3.4), (109.3, 6.0)],
}


def region_of(lon: float, lat: float) -> str | None:
    for name, poly in REGIONS.items():
        if measure.points_in_poly([[lon, lat]], np.array(poly))[0]:
            return name
    return None


def region_tiles(z: int) -> list[tuple[int, int]]:
    """和四个群岛范围相交（外扩一张瓦片）的全部瓦片。"""
    n = 2 ** z
    d = 360 / n
    out = set()
    for poly in REGIONS.values():
        p = np.array(poly)
        x0, y0 = lonlat_to_tile(p[:, 0].min(), p[:, 1].max(), z)
        x1, y1 = lonlat_to_tile(p[:, 0].max(), p[:, 1].min(), z)
        for x in range(x0 - 1, x1 + 2):
            for y in range(y0 - 1, y1 + 2):
                lon = (x + 0.5) / n * 360 - 180
                lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 0.5) / n))))
                pts = [(lon + a * d, lat + b * d) for a in (-1, 0, 1) for b in (-1, 0, 1)]
                if measure.points_in_poly(pts, p).any():
                    out.add((x, y))
    return sorted(out)


def scan(z: int) -> list[tuple[float, float, float, float]]:
    """在低层级上逐张瓦片找出所有岛礁的位置，返回互不相交的处理范围。

    种子是所有不是纯海色的像素（虚线、小岛、注记）。南海诸岛范围内没有大陆，不必区分。
    在永乐群岛实测：z15 上能看到的 14 个陆地块，z12 都有非海色像素（z11 只有 11 个）。
    逐张瓦片处理，不拼大图，内存很小。
    """
    tiles = region_tiles(z)
    nn = 256 * 2 ** z
    pts = []
    for x, y in tiles:
        f = CACHE_DIR / "street-zh" / str(z) / str(x) / f"{y}.png"
        if not f.exists():
            raise SystemExit(f"缺少扫描用的 z{z} 瓦片，请先加 --download 运行")
        img = np.asarray(Image.open(f).convert("RGB"))
        # 种子取所有不是纯海色的像素：小岛在 z12 上常常只剩一两个抗锯齿像素，
        # 颜色判断很难稳，宁可多框（海上注记也会成框，提取时会被当作海排除）。
        ys, xs = np.nonzero(~near(img, SEA, 3))
        if len(ys):
            # 同一张瓦片里的种子按 16 像素格子去重，减少点数。
            cells = np.unique(np.column_stack([ys // 16, xs // 16]), axis=0)
            gy, gx = y * 256 + cells[:, 0] * 16 + 8, x * 256 + cells[:, 1] * 16 + 8
            pts.append(np.column_stack([gx, gy]))
    if not pts:
        return []
    pts = np.vstack(pts).astype(float)
    # 相距 1.5 公里内的种子归成一组（并查集）。
    m_per_px = 40075016.7 / nn * math.cos(math.radians(12))
    gap = 1500 / m_per_px
    parent = np.arange(len(pts))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, j in cKDTree(pts).query_pairs(gap):
        ri, rj = root(i), root(j)
        if ri != rj:
            parent[ri] = rj
    roots = np.array([root(i) for i in range(len(pts))])
    # 每组外扩 3 倍归组距离，保证整圈虚线都在图内。
    m = 3 * gap
    boxes = []
    for r in np.unique(roots):
        g = pts[roots == r]
        x0, y0 = g.min(axis=0) - m
        x1, y1 = g.max(axis=0) + m
        lon0, lon1 = x0 / nn * 360 - 180, x1 / nn * 360 - 180
        lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y0 / nn))))
        lat0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y1 / nn))))
        boxes.append([lon0, lat0, lon1, lat1])
    return merge_boxes(boxes)


def merge_boxes(boxes: list[list[float]]) -> list[tuple[float, float, float, float]]:
    """反复合并相交的矩形，直到两两不相交。"""
    boxes = [list(b) for b in boxes]
    merged = True
    while merged:
        merged = False
        out: list[list[float]] = []
        for b in boxes:
            for o in out:
                if b[0] <= o[2] and o[0] <= b[2] and b[1] <= o[3] and o[1] <= b[3]:
                    o[:] = [min(o[0], b[0]), min(o[1], b[1]), max(o[2], b[2]), max(o[3], b[3])]
                    merged = True
                    break
            else:
                out.append(b)
        boxes = out
    return [tuple(b) for b in boxes]


def tiles_for(z: int, bbox):
    x0, y0 = lonlat_to_tile(bbox[0], bbox[3], z)
    x1, y1 = lonlat_to_tile(bbox[2], bbox[1], z)
    return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]


def download_tiles(z: int, tiles) -> None:
    """只下载缺的瓦片，复用 hifleet_tiles 的签名、限流和磁盘缓存。"""
    import asyncio
    import aiohttp
    from hifleet_tiles import TileStore
    todo = [t for t in tiles if not (CACHE_DIR / "street-zh" / str(z) / str(t[0]) / f"{t[1]}.png").exists()]
    if not todo:
        return
    print(f"下载 z{z} 瓦片 {len(todo)} 张")

    async def run():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            store = TileStore(s)
            for i in range(0, len(todo), 200):
                await asyncio.gather(*(store.get("street-zh", z, x, y) for x, y in todo[i:i + 200]))
    asyncio.run(run())


def extract_all(z: int, scan_z: int, tol: float, download: bool) -> dict:
    if download:
        download_tiles(scan_z, region_tiles(scan_z))
    groups = scan(scan_z)
    print(f"z{scan_z} 扫描到 {len(groups)} 片岛礁，逐片在 z{z} 上提取")
    if download:
        need = set()
        for b in groups:
            need.update(tiles_for(z, b))
        download_tiles(z, sorted(need))
    features, issues = [], []
    totals = {"dashes": 0, "dashesInRings": 0, "mergedRings": 0, "outerRings": 0, "coasts": 0}
    dropped = 0
    for k, b in enumerate(groups, start=1):
        fc = extract(z, b, tol, quiet=True)
        for f in fc["features"]:
            # 只保留南海诸岛范围内的轮廓（按轮廓中心判断），并记下所属群岛。
            c = np.array(f["geometry"]["coordinates"][0]).mean(axis=0)
            name = region_of(float(c[0]), float(c[1]))
            if name is None:
                dropped += 1
                continue
            f["properties"]["group"] = name
            features.append(f)
        issues += [it for it in fc["properties"]["unclosedDashes"] if region_of(it["lon"], it["lat"])]
        for key in totals:
            totals[key] += fc["properties"]["stats"].get(key, 0)
        print(f"\r{k}/{len(groups)}", end="", flush=True)
    print()
    print(f"虚线 {totals['dashes']} 段，其中 {totals['dashesInRings']} 段串成闭合圈"
          f"（{totals['dashesInRings'] / max(totals['dashes'], 1):.1%}），交汇合并 {totals['mergedRings']} 个")
    print(f"去掉南海诸岛范围外的轮廓 {dropped} 个")
    print(f"自检：未闭合的虚线链 {len(issues)} 处")
    for it in sorted(issues, key=lambda d: -d["dashes"])[:30]:
        print(f"  未闭合  经度 {it['lon']:.4f} 纬度 {it['lat']:.4f}  {it['dashes']} 段")
    totals["unclosedChains"] = len(issues)
    return {"type": "FeatureCollection",
            "properties": {"source": "HiFleet street-zh", "zoom": z, "regions": list(REGIONS),
                           "stats": totals, "unclosedDashes": issues},
            "features": features}


def main() -> None:
    ap = argparse.ArgumentParser(description="从 HiFleet 底图勾勒南海岛礁轮廓")
    ap.add_argument("--zoom", type=int, default=13, help="提取用的层级（13 约 19 米/像素）")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("WEST", "SOUTH", "EAST", "NORTH"),
                    help="只提取这个范围（当作一张图，适合小范围测试）；不给时处理全部南海诸岛")
    ap.add_argument("--scan-zoom", type=int, default=12, help="定位岛礁用的低层级")
    ap.add_argument("--download", action="store_true", help="自动下载缺少的高层级瓦片")
    ap.add_argument("--tol", type=float, default=0.5, help="陆地海岸线化简容差（像素）")
    ap.add_argument("-o", "--output", type=Path,
                    default=Path(__file__).resolve().parent.parent / "coastline.geojson")
    args = ap.parse_args()
    if args.bbox:
        fc = extract(args.zoom, tuple(args.bbox), args.tol)
    else:
        fc = extract_all(args.zoom, args.scan_zoom, args.tol, args.download)
    kinds = [f["properties"]["kind"] for f in fc["features"]]
    args.output.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"陆地海岸线 {kinds.count('coast')} 个，岛礁群 {kinds.count('reef')} 个 -> {args.output}")


if __name__ == "__main__":
    main()
