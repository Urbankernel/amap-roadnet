"""成果导出（M6）。

输出标准 link/node 拓扑。内部几何为 GCJ-02，导出时统一转 WGS-84（EPSG:4326）。

- GeoJSON：全字段。
- Shapefile：基础字段（字段名 ≤ 10 字符），长文本字段（road_names/source_ids）另存同名 JSON。
"""
from __future__ import annotations

import json
import os
from typing import List

import geopandas as gpd
from shapely.geometry import LineString
from shapely.ops import transform

from .coords import gcj02_to_wgs84


def _num_or_sentinel(v, sentinel: float = -1.0) -> float:
    """把可能为 None/NaN 的数值转为 float；缺失/非法/NaN 返回哨兵（默认 -1.0）。"""
    if v is None:
        return sentinel
    try:
        f = float(v)
    except (TypeError, ValueError):
        return sentinel
    if f != f:  # NaN
        return sentinel
    return f


def _to_wgs84_geom(geom):
    """任意几何（Point/LineString/Polygon/Multi*）坐标 GCJ-02 → WGS-84。"""
    if geom.is_empty:
        return geom
    return transform(lambda x, y, z=None: (*gcj02_to_wgs84(x, y),) if z is not None else gcj02_to_wgs84(x, y), geom)


def write_net(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    fmt: str = "geojson",
    output_path: str = "outputs/roads",
) -> List[str]:
    """写出路网，返回产物文件路径列表。"""
    link = link_gdf.copy()
    node = node_gdf.copy()
    link["geometry"] = link.geometry.apply(_to_wgs84_geom)
    node["geometry"] = node.geometry.apply(_to_wgs84_geom)
    link = link.set_crs("EPSG:4326", allow_override=True)
    node = node.set_crs("EPSG:4326", allow_override=True)

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []

    if fmt in ("geojson", "both"):
        lp = os.path.join(output_path, "links.geojson")
        np_ = os.path.join(output_path, "nodes.geojson")
        link.to_file(lp, driver="GeoJSON")
        node.to_file(np_, driver="GeoJSON")
        written += [lp, np_]

    if fmt in ("shp", "both"):
        base_cols = ["link_id", "from_node", "to_node", "dir", "length", "road_name",
                     "action", "road_type", "tmc_status",
                     "dur_min", "dur_max", "toll_min", "toll_max",
                     "tdist_min", "tdist_max", "toll_road", "orient", "instruct",
                     "geometry"]
        link_shp = link[[c for c in base_cols if c in link.columns]].copy()
        # Shapefile 的整数字段无法表达 null：dir 的「未知」态（None/pd.NA/NaN）用哨兵 -99 表示（0/1/-1 已占用）
        if "dir" in link_shp.columns:
            def _dir_to_int(v):
                if v is None:
                    return -99
                try:
                    if bool(gpd.pd.isna(v)):
                        return -99
                except (TypeError, ValueError):
                    pass
                return int(v)
            link_shp["dir"] = link_shp["dir"].apply(_dir_to_int).astype("int64")
        # 数值 min/max 字段：Shapefile 无法表达 NaN，用 -1.0 表示「未知」（真实值均 >= 0）
        for col in ("dur_min", "dur_max", "toll_min", "toll_max", "tdist_min", "tdist_max"):
            if col in link_shp.columns:
                link_shp[col] = link_shp[col].apply(_num_or_sentinel).astype("float64")
        lp = os.path.join(output_path, "links.shp")
        np_ = os.path.join(output_path, "nodes.shp")
        link_shp.to_file(lp, encoding="utf-8")
        node.to_file(np_, encoding="utf-8")

        # 长文本字段另存 JSON
        meta_cols = [c for c in ("link_id", "road_names", "source_ids") if c in link.columns]
        meta = link[meta_cols].to_dict("records")
        meta_path = os.path.join(output_path, "links_meta.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        written += [lp, np_, meta_path]

    return written


def write_removed_isolates(
    removed_link_gdf: gpd.GeoDataFrame,
    removed_node_gdf: gpd.GeoDataFrame,
    fmt: str = "geojson",
    output_path: str = "outputs/roads",
) -> List[str]:
    """导出被边界孤立分量清理剔除的道路（供复核），坐标 GCJ-02 → WGS-84（EPSG:4326）。

    输出 `removed_isolates_links.*` / `removed_isolates_nodes.*`。保留被剔除道路便于用户
    复核清理是否误删。
    """
    if removed_link_gdf is None or len(removed_link_gdf) == 0:
        return []

    link = removed_link_gdf.copy()
    node = removed_node_gdf.copy() if removed_node_gdf is not None else \
        gpd.GeoDataFrame(columns=["node_id", "geometry"], crs="EPSG:4326")
    link["geometry"] = link.geometry.apply(_to_wgs84_geom)
    node["geometry"] = node.geometry.apply(_to_wgs84_geom)
    link = link.set_crs("EPSG:4326", allow_override=True)
    node = node.set_crs("EPSG:4326", allow_override=True)

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []
    if fmt in ("geojson", "both"):
        lp = os.path.join(output_path, "removed_isolates_links.geojson")
        np_ = os.path.join(output_path, "removed_isolates_nodes.geojson")
        link.to_file(lp, driver="GeoJSON")
        node.to_file(np_, driver="GeoJSON")
        written += [lp, np_]
    if fmt in ("shp", "both"):
        lp = os.path.join(output_path, "removed_isolates_links.shp")
        np_ = os.path.join(output_path, "removed_isolates_nodes.shp")
        link.to_file(lp, encoding="utf-8")
        node.to_file(np_, encoding="utf-8")
        written += [lp, np_]
    return written


def write_segments(
    segment_gdf: gpd.GeoDataFrame,
    fmt: str = "geojson",
    output_path: str = "outputs/roads",
) -> List[str]:
    """导出拓扑前的中间层：汇总、去重、交点切分后的道路线段（segment）。

    输出 `segments.geojson` / `segments.shp`。注意这是「道路线要素层」而非拓扑路网：
    无共享节点、长度为经纬度近似值、方向为原始证据计数（fwd/bwd）、未做端点吸附；
    坐标 GCJ-02 → WGS-84（EPSG:4326）。
    """
    seg = segment_gdf.copy()
    seg["geometry"] = seg.geometry.apply(_to_wgs84_geom)
    seg = seg.set_crs("EPSG:4326", allow_override=True)

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []
    if fmt in ("geojson", "both"):
        p = os.path.join(output_path, "segments.geojson")
        seg.to_file(p, driver="GeoJSON")
        written.append(p)
    if fmt in ("shp", "both"):
        p = os.path.join(output_path, "segments.shp")
        seg.to_file(p, encoding="utf-8")
        written.append(p)
    return written


def write_scope(
    polygon,
    info: dict,
    fmt: str = "geojson",
    output_path: str = "outputs/roads",
) -> List[str]:
    """导出行政区范围面要素（admin 模式），坐标 GCJ-02 → WGS-84（EPSG:4326）。

    输出 `scope.geojson` / `scope.shp`，属性含 name/adcode/citycode/level/center。
    """
    geom = _to_wgs84_geom(polygon)
    props = {
        "name": str(info.get("name") or ""),
        "adcode": str(info.get("adcode") or ""),
        "citycode": str(info.get("citycode") or ""),
        "level": str(info.get("level") or ""),
        "center": str(info.get("center") or ""),
    }
    gdf = gpd.GeoDataFrame([props], geometry=[geom], crs="EPSG:4326")

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []

    if fmt in ("geojson", "both"):
        p = os.path.join(output_path, "scope.geojson")
        gdf.to_file(p, driver="GeoJSON")
        written.append(p)

    if fmt in ("shp", "both"):
        p = os.path.join(output_path, "scope.shp")
        gdf.to_file(p, encoding="utf-8")
        written.append(p)

    return written


def write_grid(cells, mask, fmt: str = "geojson", output_path: str = "outputs/roads") -> List[str]:
    """导出采样格网（Polygon），属性 row/col/in_scope，坐标 GCJ-02 → WGS-84（EPSG:4326）。

    输出 `grid.geojson` / `grid.shp`。`cells` 为 (Polygon, row, col) 列表（行优先），
    `mask` 为与格网点等长的「多边形内」布尔掩码（可空，空则全部视为范围内）。
    """
    records: List[dict] = []
    geoms = []
    for idx, (poly, row, col) in enumerate(cells):
        in_scope = bool(mask[idx]) if mask is not None else True
        records.append({"row": row, "col": col, "in_scope": int(in_scope)})
        geoms.append(_to_wgs84_geom(poly))
    gdf = gpd.GeoDataFrame(records, geometry=geoms, crs="EPSG:4326")

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []
    if fmt in ("geojson", "both"):
        p = os.path.join(output_path, "grid.geojson")
        gdf.to_file(p, driver="GeoJSON")
        written.append(p)
    if fmt in ("shp", "both"):
        p = os.path.join(output_path, "grid.shp")
        gdf.to_file(p, encoding="utf-8")
        written.append(p)
    return written


def write_snake(sequences, fmt: str = "geojson", output_path: str = "outputs/roads") -> List[str]:
    """导出蛇形途经点（4 条序列折线），属性 sequence/n_points，坐标 GCJ-02 → WGS-84。

    输出 `snake.geojson` / `snake.shp`。`sequences` 为 4 条点序列
    （行正 / 行反 / 列正 / 列反，来自 routing.build_snake_sequences）。
    """
    names = ["row_fwd", "row_rev", "col_fwd", "col_rev"]
    records: List[dict] = []
    geoms = []
    for name, seq in zip(names, sequences):
        if len(seq) < 2:
            continue
        records.append({"sequence": name, "n_points": len(seq)})
        geoms.append(_to_wgs84_geom(LineString(seq)))
    if not records:
        return []
    gdf = gpd.GeoDataFrame(records, geometry=geoms, crs="EPSG:4326")

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []
    if fmt in ("geojson", "both"):
        p = os.path.join(output_path, "snake.geojson")
        gdf.to_file(p, driver="GeoJSON")
        written.append(p)
    if fmt in ("shp", "both"):
        p = os.path.join(output_path, "snake.shp")
        gdf.to_file(p, encoding="utf-8")
        written.append(p)
    return written


def write_optimized_net(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    fmt: str = "geojson",
    output_path: str = "outputs/roads/optimize",
) -> List[str]:
    """写出 optimize 子命令优化后的路网，返回产物文件路径列表。

    与 `write_net` 的差异：输入路网已是 WGS-84（collect 导出后经 optimize 处理），
    故**不做 GCJ-02 → WGS-84 坐标转换**；输出文件名为 `links_optimized.*` /
    `nodes_optimized.*`，遵循 `fmt`（geojson | shp | both）。
    Shapefile 中 dir 的「未知」态（None/pd.NA/NaN）用哨兵 -99 表示（与 `write_net` 一致）。
    """
    link = link_gdf.copy()
    node = node_gdf.copy()

    os.makedirs(output_path, exist_ok=True)
    written: List[str] = []

    if fmt in ("geojson", "both"):
        lp = os.path.join(output_path, "links_optimized.geojson")
        link.to_file(lp, driver="GeoJSON")
        written.append(lp)
        if len(node):
            np_ = os.path.join(output_path, "nodes_optimized.geojson")
            node.to_file(np_, driver="GeoJSON")
            written.append(np_)

    if fmt in ("shp", "both"):
        link_shp = link.copy()
        # Shapefile 整数字段无法表达 null：dir 的「未知」态（None/pd.NA/NaN）用哨兵 -99（0/1/-1 已占用）
        if "dir" in link_shp.columns:
            def _dir_to_int(v):
                if v is None:
                    return -99
                try:
                    if bool(gpd.pd.isna(v)):
                        return -99
                except (TypeError, ValueError):
                    pass
                return int(v)
            link_shp["dir"] = link_shp["dir"].apply(_dir_to_int).astype("int64")
        lp = os.path.join(output_path, "links_optimized.shp")
        link_shp.to_file(lp, encoding="utf-8")
        written.append(lp)
        if len(node):
            np_ = os.path.join(output_path, "nodes_optimized.shp")
            node.to_file(np_, encoding="utf-8")
            written.append(np_)

    return written
