"""路段合并（_merge_collinear_links / build_topo merge_links）回归测试。

验证「度=2 中间节点处同向共线相邻段合并」的语义：
1. 一条直路被切碎成多段 → 合并成一条 link（链式 A-B-C）；
2. 直角拐弯（夹角 > 阈值）不合并；
3. 方向冲突（dir=1 与 dir=-1）不合并；
4. 累计长度上限（accu_length）限制合并；
5. 不合并时 link 数 == segment 数（向后兼容）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd
from shapely.geometry import LineString

from amap_roads.topo import build_topo  # noqa: E402


def _mk_seg(geoms, fwd=1, bwd=0):
    """构造 segment GeoDataFrame（fwd/bwd 可统一或逐段指定）。"""
    n = len(geoms)
    if isinstance(fwd, (list, tuple)):
        fwd_l, bwd_l = fwd, bwd
    else:
        fwd_l, bwd_l = [fwd] * n, [bwd] * n
    return gpd.GeoDataFrame(
        {
            "fwd_count": fwd_l,
            "bwd_count": bwd_l,
            "road_name": "路A",
            "road_names": "路A",
            "source_ids": "s",
            "geometry": geoms,
        },
        crs="EPSG:4326",
    )


def test_collinear_chain_merges_into_one():
    # 一条东西向直路被切分成 3 段（首尾相接、同向共线）
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),
        LineString([(114.01, 22.00), (114.02, 22.00)]),
        LineString([(114.02, 22.00), (114.03, 22.00)]),
    ]
    seg = _mk_seg(geoms)
    link, node = build_topo(seg, merge_links=True, merge_angle_threshold=40.0)
    assert len(link) == 1, f"3 段共线应合并为 1 条，实际 {len(link)}"
    assert len(node) == 2, f"合并后应只剩 2 个端点节点，实际 {len(node)}"
    assert set(link["dir"]) == {1}


def test_no_merge_keeps_segments():
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),
        LineString([(114.01, 22.00), (114.02, 22.00)]),
        LineString([(114.02, 22.00), (114.03, 22.00)]),
    ]
    seg = _mk_seg(geoms)
    link, node = build_topo(seg, merge_links=False)
    assert len(link) == 3
    assert len(node) == 4


def test_right_angle_does_not_merge():
    # 直角拐弯（90° > 40° 阈值）不应合并
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),  # 向东
        LineString([(114.01, 22.00), (114.01, 22.01)]),  # 向北
    ]
    seg = _mk_seg(geoms)
    link, node = build_topo(seg, merge_links=True, merge_angle_threshold=40.0)
    assert len(link) == 2, f"直角拐弯不应合并，实际 {len(link)}"


def test_conflicting_direction_does_not_merge():
    # 共线但方向证据冲突（一条正向、一条反向）不应合并
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),
        LineString([(114.01, 22.00), (114.02, 22.00)]),
    ]
    seg = _mk_seg(geoms, fwd=[1, 0], bwd=[0, 1])
    link, node = build_topo(seg, merge_links=True, merge_angle_threshold=40.0)
    assert len(link) == 2, f"方向冲突不应合并，实际 {len(link)}"


def test_accu_length_limit():
    # 累计长度超过 accu_length 时限制合并
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),
        LineString([(114.01, 22.00), (114.02, 22.00)]),
    ]
    seg = _mk_seg(geoms)
    # 单段约 1km（经度 0.01° ≈ 1km），两段合计约 2km，设置 1.5km 上限 → 不合并
    link, node = build_topo(seg, merge_links=True, merge_angle_threshold=40.0, merge_accu_length=1500.0)
    assert len(link) == 2, f"累计长度超限不应合并，实际 {len(link)}"
    # 上限放宽到 3km → 合并
    link2, _ = build_topo(seg, merge_links=True, merge_angle_threshold=40.0, merge_accu_length=3000.0)
    assert len(link2) == 1


def test_merge_preserves_total_length():
    geoms = [
        LineString([(114.00, 22.00), (114.01, 22.00)]),
        LineString([(114.01, 22.00), (114.02, 22.00)]),
        LineString([(114.02, 22.00), (114.03, 22.00)]),
    ]
    seg = _mk_seg(geoms)
    no_merge, _ = build_topo(seg, merge_links=False)
    merged, _ = build_topo(seg, merge_links=True, merge_angle_threshold=40.0)
    total_before = float(no_merge["length"].sum())
    total_after = float(merged["length"].sum())
    assert abs(total_before - total_after) < 1.0, f"合并不应改变总里程：{total_before} vs {total_after}"
