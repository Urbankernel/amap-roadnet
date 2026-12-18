"""GCJ-02 与 WGS-84 坐标互转。

高德接口输入与返回折线均为 GCJ-02（火星坐标）；本工具内部几何以 GCJ-02 数值存储，
导出成果时统一转为 WGS-84（EPSG:4326）。

算法为公开的 GCJ-02 偏移算法（Krasovsky 1940 椭球），误差在厘米级，满足一般矢量路网用途。
"""
from __future__ import annotations

import math
from typing import Tuple

import pyproj
from shapely import transform as _shapely_transform

_A = 6378245.0                 # 长半轴
_EE = 0.00669342162296594323   # 偏心率平方
_PI = math.pi


def _out_of_china(lng: float, lat: float) -> bool:
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def _delta(lng: float, lat: float) -> Tuple[float, float]:
    """返回 (dlng, dlat)。"""
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrtmagic) * _PI)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return dlng, dlat


def wgs84_to_gcj02(lng: float, lat: float) -> Tuple[float, float]:
    if _out_of_china(lng, lat):
        return lng, lat
    dlng, dlat = _delta(lng, lat)
    return lng + dlng, lat + dlat


def gcj02_to_wgs84(lng: float, lat: float) -> Tuple[float, float]:
    if _out_of_china(lng, lat):
        return lng, lat
    # 迭代近似：先按 gcj 坐标估算偏移，再代回收敛
    wlng, wlat = lng, lat
    for _ in range(2):
        dlng, dlat = _delta(wlng, wlat)
        wlng = lng - dlng
        wlat = lat - dlat
    return wlng, wlat


def utm_zone(lng: float) -> int:
    """按经度计算 UTM 6° 带号（clamp 到合法范围 1-60）。

    仅面向中国（东经 73°~135°）等北半球场景，不处理南半球（南半球应取 32700 + zone）。
    """
    zone = int((lng + 180.0) / 6.0) + 1
    return max(1, min(60, zone))


def utm_epsg_for_lng(lng: float) -> int:
    """按经度选 6° 带 UTM EPSG 码（北半球），与 topo.py 的 `_pick_utm_epsg` 一致。"""
    return 32600 + utm_zone(lng)


def spans_multiple_utm_zones(min_lng: float, max_lng: float) -> bool:
    """判断经度范围是否跨越多个 UTM 带（用于投影跨带提示）。"""
    return utm_zone(min_lng) != utm_zone(max_lng)


def make_utm_transformer(lng: float):
    """返回 `(fwd, inv)` 投影变换器：EPSG:4326 ↔ 6° 带 UTM（北半球）。

    - `fwd`：`(lng, lat)` → `(east, north)`，单位米；
    - `inv`：`(east, north)` → `(lng, lat)`。

    用于把「米」的几何度量（补采外延、边界缓冲判定等）放到平面坐标精确计算，
    替代原先按纬度方向 1°≈111 km 的近似换算（后者在高纬度经度方向误差可达 ~30%）。

    注意：内部几何以 GCJ-02 数值存储，此处按 WGS-84 直接投影——GCJ-02 与 WGS-84 的
    偏移在小范围内近似刚体平移，对米级相对距离/方向的误差可忽略，与 topo.py 约定一致。
    """
    epsg = utm_epsg_for_lng(lng)
    fwd = pyproj.Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    inv = pyproj.Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    return fwd, inv


def project_geom(geom, transformer):
    """用 `pyproj.Transformer` 把 shapely 几何（点/线/面及 Multi*）整体投影，保留 z 坐标（若有）。"""
    def _f2(x, y):
        return transformer.transform(x, y)

    def _f3(x, y, z):
        ex, ey = transformer.transform(x, y)
        return ex, ey, z

    if getattr(geom, "has_z", False):
        return _shapely_transform(geom, _f3, include_z=True, interleaved=False)
    return _shapely_transform(geom, _f2, interleaved=False)
