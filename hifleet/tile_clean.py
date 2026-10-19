"""去掉 HiFleet 中文底图上南海诸岛的红色岛礁虚线圈（已由 coastline.py 改画成蓝色轮廓）。

虚线是直接画进瓦片图片里的，只能改像素：找出虚线段和它的抗锯齿边，
用周围最近的未遮盖像素填回去（海上填海色，贴着岛的填陆地色）。

只擦南海诸岛范围（regions.REGIONS）内、四周是海的小红块。城市符号、红色地名
四周是陆地或注记白边，大陆沿岸和外国的红色标注不在范围内，都保留。
原始瓦片缓存不改，coastline.py 提取轮廓还要用里面的虚线；擦好的瓦片另存一份。
"""
from __future__ import annotations

import io
import math

import numpy as np
from PIL import Image
from scipy import ndimage as ndi
from skimage import measure

try:
    from .regions import REGIONS
except ImportError:
    from regions import REGIONS

SEA = (170, 198, 238)
EIGHT = np.ones((3, 3), bool)
MAX_DASH_PX = 40  # 一段虚线约 12 像素；超过这个大小的红色块是文字笔画
_POLYS = [np.array(p) for p in REGIONS.values()]


def near(img: np.ndarray, color: tuple[int, int, int], tol: int) -> np.ndarray:
    return np.all(np.abs(img.astype(np.int16) - color) <= tol, axis=-1)


def tile_lonlat(z: int, x: float, y: float) -> tuple[float, float]:
    """瓦片坐标（可带小数）转经纬度。"""
    n = 2 ** z
    return x / n * 360 - 180, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


def tile_in_regions(z: int, x: int, y: int) -> bool:
    """瓦片是否和南海诸岛范围相交：瓦片上的采样点落在范围里，或范围的顶点落在瓦片里。"""
    west, north = tile_lonlat(z, x, y)
    east, south = tile_lonlat(z, x + 1, y + 1)
    samples = [tile_lonlat(z, x + a / 4, y + b / 4) for a in range(5) for b in range(5)]
    for p in _POLYS:
        if p[:, 0].max() < west or p[:, 0].min() > east or p[:, 1].max() < south or p[:, 1].min() > north:
            continue
        if measure.points_in_poly(samples, p).any():
            return True
        if ((p[:, 0] >= west) & (p[:, 0] <= east) & (p[:, 1] >= south) & (p[:, 1] <= north)).any():
            return True
    return False


def dash_mask(img: np.ndarray, z: int, x: int, y: int) -> np.ndarray:
    """返回要擦掉的像素：虚线段本身加上一圈抗锯齿边。"""
    r, g, b = (img[..., c].astype(np.int16) for c in range(3))
    red = (r - g > 70) & (r - b > 50)
    if not red.any():
        return red
    lab, n = ndi.label(red, EIGHT)
    size = np.bincount(lab.ravel(), minlength=n + 1)
    # 看每个红色块周围一圈（2~4 像素外）是不是海：虚线在海上，城市圆点四周是陆地或注记白边。
    ring = ndi.binary_dilation(red, EIGHT, iterations=4) & ~ndi.binary_dilation(red, EIGHT, iterations=1)
    owner = ndi.grey_dilation(lab, size=(9, 9))[ring]
    seafrac = np.bincount(owner, weights=near(img, SEA, 12)[ring], minlength=n + 1) / \
        np.maximum(np.bincount(owner, minlength=n + 1), 1)
    keep = (size <= MAX_DASH_PX) & (seafrac > 0.4)
    keep[0] = False
    # 只擦落在南海诸岛范围里的红块。
    ids = np.nonzero(keep)[0]
    if len(ids):
        cy, cx = np.array(ndi.center_of_mass(red, lab, ids)).reshape(-1, 2).T
        nn = 2 ** z
        lon = (x + cx / 256) / nn * 360 - 180
        lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y + cy / 256) / nn))))
        pts = np.column_stack([lon, lat])
        inside = np.zeros(len(ids), bool)
        for p in _POLYS:
            inside |= measure.points_in_poly(pts, p)
        keep[ids[~inside]] = False
    core = keep[lab]
    if not core.any():
        return core
    # 抗锯齿边：红色和底色混合后红通道偏高。海色 r-g = -28、r-b = -68，混入红色后这两项都会升高。
    redness = (r - g) + (r - b)
    halo = ndi.binary_dilation(core, EIGHT, iterations=2) & ~near(img, SEA, 2) & (redness > -90)
    return core | ndi.binary_dilation(core, EIGHT) | halo


def remove_dashes(png: bytes, z: int, x: int, y: int) -> bytes:
    """输入原始 PNG 瓦片，返回去掉红色虚线后的 PNG。不在南海诸岛范围或没有虚线时原样返回。"""
    if not tile_in_regions(z, x, y):
        return png
    img = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"))
    mask = dash_mask(img, z, x, y)
    if not mask.any():
        return png
    # 每个被擦掉的像素取离它最近的未擦像素的颜色。
    iy, ix = ndi.distance_transform_edt(mask, return_distances=False, return_indices=True)
    buf = io.BytesIO()
    Image.fromarray(img[iy, ix]).save(buf, format="PNG", optimize=True)
    return buf.getvalue()
