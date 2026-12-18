"""P0 三项（数值精度网格化 / 计算分块 / 边界 polygon + 另存被剔除道路）回归测试。

覆盖：
1. 数值精度网格化（dedup._snap_to_grid）：1e-8 度量化、相邻重复点去除、退化返回空；
2. 计算分块（dedup._build_blocks / dedup_to_segments chunk_m）：块无缝隙覆盖、分块与全量几何等价；
3. DedupEngine 受影响块增量重算：add(base)+compute 后 add(new)+compute 与一次性 add(base+new)+compute 等价；
4. 边界 polygon 判接触（boundary._clean_boundary_isolates_impl）：polygon 边界比 bbox 更准确，
   且返回被剔除的 link/node 供另存。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import geopandas as gpd
from shapely.geometry import LineString, Point, Polygon

from amap_roads import boundary, dedup  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _mk(polyline, name="", sid="s"):
    return RawStep(polyline=polyline, road_name=name, step_distance=0.0,
                   source_id=sid, path_index=0, step_index=0)


# ---------- 1. 数值精度网格化 ----------

def test_snap_to_grid_quantizes_to_1e8():
    line = LineString([(114.051121123456, 22.531521123456), (114.051121987654, 22.531521987654)])
    out = dedup._snap_to_grid(line)
    assert list(out.coords) == [(114.05112112, 22.53152112), (114.05112199, 22.53152199)]


def test_snap_to_grid_removes_adjacent_duplicates():
    line = LineString([(114.0, 22.0), (114.000000001, 22.000000001), (114.01, 22.01)])
    out = dedup._snap_to_grid(line)
    # 前两点量化后重合，应去除其一
    assert len(out.coords) == 2
    assert out.coords[0] == (114.0, 22.0)
    assert out.coords[1] == (114.01, 22.01)


def test_snap_to_grid_degenerate_returns_empty():
    line = LineString([(114.0, 22.0), (114.0000000001, 22.0000000001)])
    assert dedup._snap_to_grid(line).is_empty


# ---------- 2. 计算分块 ----------

def test_build_blocks_cover_bbox_without_gaps():
    clip = Polygon([(114.0, 22.0), (114.1, 22.0), (114.1, 22.1), (114.0, 22.1)])
    blocks = dedup._build_blocks(clip.bounds, 5000.0)
    from shapely.ops import unary_union
    union = unary_union(blocks)
    # 块并集应精确覆盖 bbox（无缝隙）
    assert union.bounds == clip.bounds, f"块并集 {union.bounds} 应覆盖 bbox {clip.bounds}"


def test_chunked_dedup_geometrically_equivalent():
    """分块与全量去重的 segment 总长一致（块边界仅引入切分点，不丢失几何）。"""
    clip = Polygon([(114.0, 22.0), (114.1, 22.0), (114.1, 22.1), (114.0, 22.1)])
    rng = np.random.default_rng(42)
    steps = []
    for k in range(60):
        x0, y0 = rng.uniform(114.0, 114.1), rng.uniform(22.0, 22.1)
        ang = rng.uniform(0, 3.14159)
        L = rng.uniform(0.02, 0.08)
        steps.append(_mk([(x0, y0), (x0 + L * np.cos(ang), y0 + L * np.sin(ang))],
                         name=f"路{k % 4}", sid=f"s{k % 7}"))

    full = dedup.dedup_to_segments(steps, clip)
    chunked = dedup.dedup_to_segments(steps, clip, chunk_m=5000.0)
    assert abs(float(full["length_m"].sum()) - float(chunked["length_m"].sum())) < 1.0, \
        f"分块总长 {chunked['length_m'].sum()} 应≈全量 {full['length_m'].sum()}"


# ---------- 3. DedupEngine 受影响块增量重算 ----------

def test_dedup_engine_incremental_equals_full():
    clip = Polygon([(114.0, 22.0), (114.1, 22.0), (114.1, 22.1), (114.0, 22.1)])
    rng = np.random.default_rng(7)
    def gen(n, off=0):
        steps = []
        for k in range(n):
            x0, y0 = rng.uniform(114.0, 114.1), rng.uniform(22.0, 22.1)
            ang = rng.uniform(0, 3.14159)
            L = rng.uniform(0.02, 0.06)
            steps.append(_mk([(x0, y0), (x0 + L * np.cos(ang), y0 + L * np.sin(ang))],
                             name=f"路{off + k % 4}", sid=f"s{off + k % 7}"))
        return steps

    base = gen(40, 0)
    new = gen(20, 100)

    engine = dedup.DedupEngine(clip, 5000.0)
    engine.add(base)
    g1 = engine.compute()
    engine.add(new)
    g2 = engine.compute()

    engine2 = dedup.DedupEngine(clip, 5000.0)
    engine2.add(base + new)
    g3 = engine2.compute()

    assert abs(float(g2["length_m"].sum()) - float(g3["length_m"].sum())) < 1.0, \
        "增量重算结果应与一次性全量一致"
    assert len(g2) == len(g3)


# ---------- 4. 边界 polygon 判接触 + 另存被剔除道路 ----------

def _mk_boundary_polygon_net():
    """L 形 polygon（缺右上角）+ 主分量 + 触 bbox 边界但游离 polygon 之外的噪声分量。

    polygon 缺角区域 (114.08,22.08)-(114.2,22.2) 在 bbox 内、polygon 外；
    噪声分量端点 (114.2,22.15) 落在 bbox 右边界上，但距 polygon 边界 > 200m。
    """
    polygon = Polygon([(114.0, 22.0), (114.2, 22.0), (114.2, 22.08),
                       (114.08, 22.08), (114.08, 22.2), (114.0, 22.2)])
    bbox = (114.0, 22.0, 114.2, 22.2)
    link = gpd.GeoDataFrame(
        {
            "link_id": [1, 2, 3],
            "from_node": [1, 2, 101],
            "to_node": [2, 3, 102],
            "geometry": [
                LineString([(114.05, 22.05), (114.06, 22.05)]),
                LineString([(114.06, 22.05), (114.07, 22.05)]),
                LineString([(114.2, 22.15), (114.18, 22.15)]),  # 触 bbox 右边界、游离 polygon 外
            ],
        },
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {
            "node_id": [1, 2, 3, 101, 102],
            "geometry": [Point(114.05, 22.05), Point(114.06, 22.05), Point(114.07, 22.05),
                         Point(114.2, 22.15), Point(114.18, 22.15)],
        },
        crs="EPSG:4326",
    )
    return polygon, bbox, link, node


def test_clean_boundary_isolates_polygon_more_accurate_than_bbox():
    polygon, bbox, link, node = _mk_boundary_polygon_net()

    # bbox 判：噪声分量端点触 bbox 右边界，被误保留（错）
    lk_bbox, _, removed_bbox, _ = boundary.clean_boundary_isolates(link, node, bbox, buffer_m=200.0)
    assert removed_bbox == 0, f"bbox 判应误保留噪声（removed=0），实际 {removed_bbox}"

    # polygon 判：噪声分量距 polygon 边界 > 200m，被正确剔除
    lk_poly, nd_poly, removed_poly, _ = boundary.clean_boundary_isolates(
        link, node, polygon, buffer_m=200.0)
    assert removed_poly == 1, f"polygon 判应剔除噪声（removed=1），实际 {removed_poly}"
    assert len(lk_poly) == 2


def test_clean_boundary_isolates_impl_returns_removed():
    polygon, bbox, link, node = _mk_boundary_polygon_net()
    kept_link, kept_node, removed_link, removed_node, rl, rc = \
        boundary._clean_boundary_isolates_impl(link, node, polygon, buffer_m=200.0)
    assert rl == 1 and rc == 1
    assert len(removed_link) == 1, "被剔除 link 应单独返回"
    assert len(removed_node) == 2, "被剔除分量的两个节点应单独返回"
    assert list(removed_link["link_id"]) == [3]
    assert set(removed_node["node_id"]) == {101, 102}
    # 主分量保留且 ID 重映射连续
    assert list(kept_link["link_id"]) == [1, 2]
    assert list(kept_node["node_id"]) == [1, 2, 3]
