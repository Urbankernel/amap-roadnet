"""缺口补采（gapfill.build_gap_ods）回归测试。

验证「缺口居中」与「分级外延」语义：
1. gap_center=True 时，OD 起终点分别在缺口两侧（端点回延 + 端点外延），缺口位于行程中间；
2. gap_center=False 时兼容旧行为（外延点 → 原端点）；
3. 无悬挂端点时返回空列表。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd
from shapely.geometry import LineString, Point

from amap_roads.gapfill import build_gap_ods, find_dangling_ends  # noqa: E402


def _mk_net():
    """两条东西向 link 首尾相接：node1(114.0) → node2(114.01) → node3(114.02)。

    悬挂端点为 node1（西端）与 node3（东端）；node2 度数为 2。
    """
    link = gpd.GeoDataFrame(
        {
            "from_node": [1, 2],
            "to_node": [2, 3],
            "geometry": [
                LineString([(114.0, 22.0), (114.01, 22.0)]),
                LineString([(114.01, 22.0), (114.02, 22.0)]),
            ],
        },
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {
            "node_id": [1, 2, 3],
            "geometry": [Point(114.0, 22.0), Point(114.01, 22.0), Point(114.02, 22.0)],
        },
        crs="EPSG:4326",
    )
    return link, node


def test_find_dangling_ends():
    link, node = _mk_net()
    dangling = find_dangling_ends(link, node)
    assert list(dangling["node_id"]) == [1, 3], f"悬挂端点应为 node1/node3，实际 {list(dangling['node_id'])}"


def test_gap_center_places_endpoint_in_middle():
    link, node = _mk_net()
    ods = build_gap_ods(link, node, extend_m=200.0, gap_center=True)
    assert len(ods) == 2

    # node1（西端，缺口方向向西）：origin 在已有路（东侧），destination 在缺口外（西侧）
    o1, d1 = ods[0]["origin"], ods[0]["destination"]
    assert o1[0] > 114.0 > d1[0], f"node1 缺口应居中：{o1[0]} > 114.0 > {d1[0]}"

    # node3（东端，缺口方向向东）：origin 在已有路（西侧），destination 在缺口外（东侧）
    o2, d2 = ods[1]["origin"], ods[1]["destination"]
    assert o2[0] < 114.02 < d2[0], f"node3 缺口应居中：{o2[0]} < 114.02 < {d2[0]}"


def test_gap_center_false_compat():
    link, node = _mk_net()
    ods = build_gap_ods(link, node, extend_m=200.0, gap_center=False)
    assert len(ods) == 2
    # 旧行为：外延点 → 原端点。以 node3（东端）为例：外延点更靠东，终点为端点本身
    o2, d2 = ods[1]["origin"], ods[1]["destination"]
    assert o2[0] > 114.02, f"外延点应在缺口方向（东），实际 {o2[0]}"
    assert abs(d2[0] - 114.02) < 1e-12 and abs(d2[1] - 22.0) < 1e-12


def test_no_dangling_returns_empty():
    # 一条闭合环路（无悬挂端点）
    link = gpd.GeoDataFrame(
        {"from_node": [1, 2], "to_node": [2, 1],
         "geometry": [LineString([(114.0, 22.0), (114.01, 22.0)]), LineString([(114.01, 22.0), (114.0, 22.0)])]},
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {"node_id": [1, 2], "geometry": [Point(114.0, 22.0), Point(114.01, 22.0)]},
        crs="EPSG:4326",
    )
    assert build_gap_ods(link, node, extend_m=200.0) == []
