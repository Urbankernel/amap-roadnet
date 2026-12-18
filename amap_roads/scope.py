"""研究范围解析（admin / bbox / file 三种输入）。

与 amap-poi-fetcher 的 scope 模块对齐：
- admin：行政区名称或 adcode → 高德行政区划 API 取边界 polyline
- bbox：经纬度矩形
- file：本地面要素文件（GeoJSON / Shapefile / GPKG）
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Tuple

from shapely.geometry import MultiPolygon, Polygon, box
from shapely.ops import transform as shp_transform
from shapely.ops import unary_union

from . import coords
from .config import Config

log = logging.getLogger("amap_roads")

DISTRICT_URL = "https://restapi.amap.com/v3/config/district"


def _polyline_to_polygon(polyline: str) -> Any:
    """高德 polyline（多个闭合环以 `|` 分隔）→ shapely 多边形。"""
    rings = []
    for part in polyline.split("|"):
        coords = []
        for token in part.split(";"):
            token = token.strip()
            if not token:
                continue
            try:
                lng_s, lat_s = token.split(",")
                coords.append((float(lng_s), float(lat_s)))
            except ValueError:
                continue
        if len(coords) >= 3:
            rings.append(coords)
    if not rings:
        raise RuntimeError("行政区 polyline 解析失败（无有效坐标环）")
    polys = [Polygon(r) for r in rings]
    if len(polys) == 1:
        return polys[0]
    return MultiPolygon(polys)


def admin_polygon(city: str = "", adcode: str = "", key: str = "") -> Tuple[Any, Dict]:
    """调用高德行政区划 API 获取行政区边界，返回 (多边形, 行政区信息)。

    `keywords` 支持行政区名称、citycode、adcode；`extensions=all` 返回边界坐标，
    街道级不返回 polyline。
    """
    import requests

    keyword = adcode or city
    if not keyword:
        raise ValueError("行政区查询需提供城市名称或 adcode")
    if not key:
        raise ValueError("行政区查询需要 key（请配置 keys.txt / 环境变量 AMAP_KEY / --ask-key）")

    params = {"key": key, "keywords": keyword, "subdistrict": "0", "extensions": "all"}
    resp = requests.get(DISTRICT_URL, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("status")) != "1":
        raise RuntimeError(f"行政区查询失败：infocode={data.get('infocode')} info={data.get('info')}")
    districts = data.get("districts") or []
    if not districts:
        raise RuntimeError(f"行政区查询无结果：{keyword}")
    d = districts[0]
    polyline = d.get("polyline") or ""
    if not polyline:
        raise RuntimeError(f"未返回边界坐标（街道级不支持）：{d.get('name')}")
    return _polyline_to_polygon(polyline), d


def _wgs84_to_gcj02_geom(poly: Any) -> Any:
    """把 WGS84（或 CGCS2000≈WGS84）经纬度几何整体偏移为 GCJ-02，供高德接口使用。"""
    def _f(x: float, y: float, z=None):
        lng, lat = coords.wgs84_to_gcj02(x, y)
        return (lng, lat) if z is None else (lng, lat, z)

    return shp_transform(_f, poly)


def load_polygon_file(path: str, coord: str = "gcj02") -> Any:
    """读取本地面要素文件（GeoJSON / Shapefile / GPKG），返回多边形（多面合并）。

    坐标处理两步：
    1. 若文件是投影坐标系（如 CGCS2000 高斯-克吕格，单位为米），先重投影到 WGS84 地理坐标
       （EPSG:4326），避免采样阶段把「米」当「度」用、导致格网爆炸。
    2. 若 coord="wgs84"，再把 WGS84 经纬度转为 GCJ-02（高德内部坐标系）；coord="gcj02"
       则视为已是 GCJ-02，不再转换。
    """
    import geopandas as gpd

    gdf = gpd.read_file(path)
    if gdf.crs is not None:
        try:
            if gdf.crs.to_epsg() != 4326:
                gdf = gdf.to_crs("EPSG:4326")
        except Exception:
            pass  # CRS 无法识别时按原样使用（视为已是经纬度）
    geoms = [g for g in gdf.geometry if g is not None and not g.is_empty]
    if not geoms:
        raise RuntimeError(f"面要素文件中无有效几何：{path}")
    poly = unary_union(geoms)
    if (coord or "gcj02").lower() == "wgs84":
        poly = _wgs84_to_gcj02_geom(poly)
        log.info("范围文件按 wgs84 处理，已整体转为 GCJ-02")
    return poly


def resolve_scope(cfg: Config, key: str = "") -> Tuple[Any, Tuple[float, float, float, float]]:
    """按配置解析研究范围，返回 (多边形, bbox 四元组)。"""
    st = (cfg.scope_type or "bbox").lower()

    if st == "admin":
        poly, info = admin_polygon(cfg.city, cfg.adcode, key)
        cfg.admin_info = info  # 保存行政区元信息，供导出面要素使用
        return poly, poly.bounds

    if st == "file":
        if not cfg.scope_file:
            raise ValueError("study_area.type=file 时需提供 study_area.file（面要素文件路径）")
        poly = load_polygon_file(cfg.scope_file, cfg.scope_coord)
        return poly, poly.bounds

    # bbox（默认）
    if cfg.bbox is None:
        raise ValueError("未提供研究范围：请在 study_area 指定 type（admin/bbox/file）及对应字段")
    bbox = tuple(cfg.bbox)
    return box(*bbox), bbox
