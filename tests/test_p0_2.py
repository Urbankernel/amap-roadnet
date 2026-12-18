"""P0-2 剩余子项（路口缺口补采 + 边界孤立分量清理）与抓取并发的测试。

覆盖：
1. 路口缺口补采（gapfill.build_junction_gap_ods）：同名直行断口识别、不同名/不共线/超距不补；
2. 边界孤立分量清理（boundary.connected_components / clean_boundary_isolates）：
   连通分量划分、游离噪声分量剔除、主分量与边界分量保留、ID 重映射；
3. 抓取并发限频（fetch.RateLimiter）：qps 阈值换算、qps<=0 不限。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd
from shapely.geometry import LineString, Point

from amap_roads import boundary, fetch  # noqa: E402
from amap_roads.config import config_from_dict  # noqa: E402
from amap_roads.gapfill import build_junction_gap_ods  # noqa: E402


# ---------- 路口缺口补采 ----------

def _mk_junction(west_name="人民路", east_name="人民路", east_start_lng=114.006):
    """两条同名东西向 link，中间隔着路口：西段 node1→node2，东段 node3→node4。

    悬挂端点为 node1/node2/node3/node4；路口缺口为 node2（西段东端）与 node3（东段西端）。
    """
    link = gpd.GeoDataFrame(
        {
            "from_node": [1, 3],
            "to_node": [2, 4],
            "road_name": [west_name, east_name],
            "geometry": [
                LineString([(114.0, 22.0), (114.005, 22.0)]),
                LineString([(east_start_lng, 22.0), (east_start_lng + 0.005, 22.0)]),
            ],
        },
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {
            "node_id": [1, 2, 3, 4],
            "geometry": [Point(114.0, 22.0), Point(114.005, 22.0),
                         Point(east_start_lng, 22.0), Point(east_start_lng + 0.005, 22.0)],
        },
        crs="EPSG:4326",
    )
    return link, node


def test_junction_gap_same_name_collinear():
    link, node = _mk_junction()
    ods = build_junction_gap_ods(link, node, max_dist_m=150.0, angle_threshold=40.0, extend_m=120.0)
    assert len(ods) == 1, f"同名直行断口应生成 1 条 OD，实际 {len(ods)}"
    o, d = ods[0]["origin"], ods[0]["destination"]
    # origin 在 node2 已有路内（向西回延），destination 在 node3 已有路内（向东回延）
    assert o[0] < 114.005, f"origin 应回延到西段路内，实际 {o[0]}"
    assert d[0] > 114.006, f"destination 应回延到东段路内，实际 {d[0]}"


def test_junction_gap_requires_same_name():
    link, node = _mk_junction(west_name="人民路", east_name="解放路")
    assert build_junction_gap_ods(link, node, max_dist_m=150.0) == []


def test_junction_gap_requires_collinear():
    # 东段改为南北向：node3(114.006,22) → node4(114.006,22.005)，缺口方向向南，与西段向东不共线
    link = gpd.GeoDataFrame(
        {
            "from_node": [1, 3],
            "to_node": [2, 4],
            "road_name": ["人民路", "人民路"],
            "geometry": [
                LineString([(114.0, 22.0), (114.005, 22.0)]),
                LineString([(114.006, 22.0), (114.006, 22.005)]),
            ],
        },
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {
            "node_id": [1, 2, 3, 4],
            "geometry": [Point(114.0, 22.0), Point(114.005, 22.0),
                         Point(114.006, 22.0), Point(114.006, 22.005)],
        },
        crs="EPSG:4326",
    )
    assert build_junction_gap_ods(link, node, max_dist_m=150.0) == []


def test_junction_gap_respects_max_dist():
    # node2 与 node3 相距 0.005 度（约 555m），超过 max_dist_m=150
    link, node = _mk_junction(east_start_lng=114.010)
    assert build_junction_gap_ods(link, node, max_dist_m=150.0) == []


def test_junction_gap_no_dangling():
    # 闭合环路无悬挂端点
    link = gpd.GeoDataFrame(
        {"from_node": [1, 2], "to_node": [2, 1], "road_name": ["环路", "环路"],
         "geometry": [LineString([(114.0, 22.0), (114.01, 22.0)]),
                      LineString([(114.01, 22.0), (114.0, 22.0)])]},
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {"node_id": [1, 2], "geometry": [Point(114.0, 22.0), Point(114.01, 22.0)]},
        crs="EPSG:4326",
    )
    assert build_junction_gap_ods(link, node) == []


# ---------- 边界孤立分量清理 ----------

def _mk_boundary_net():
    """主分量（4 条链）+ 游离噪声分量（1 条，内部）+ 边界分量（1 条，触边）。

    bbox = (114.0, 22.0, 114.2, 22.2)。
    """
    link = gpd.GeoDataFrame(
        {
            "link_id": [1, 2, 3, 4, 5, 6],
            "from_node": [1, 2, 3, 4, 101, 201],
            "to_node": [2, 3, 4, 5, 102, 202],
            "geometry": [
                LineString([(114.05, 22.1), (114.06, 22.1)]),
                LineString([(114.06, 22.1), (114.07, 22.1)]),
                LineString([(114.07, 22.1), (114.08, 22.1)]),
                LineString([(114.08, 22.1), (114.09, 22.1)]),
                LineString([(114.15, 22.15), (114.16, 22.15)]),  # 噪声，内部
                LineString([(114.18, 22.1), (114.20, 22.1)]),    # 触右边界
            ],
        },
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {
            "node_id": [1, 2, 3, 4, 5, 101, 102, 201, 202],
            "geometry": [
                Point(114.05, 22.1), Point(114.06, 22.1), Point(114.07, 22.1),
                Point(114.08, 22.1), Point(114.09, 22.1),
                Point(114.15, 22.15), Point(114.16, 22.15),
                Point(114.18, 22.1), Point(114.20, 22.1),
            ],
        },
        crs="EPSG:4326",
    )
    return link, node


def test_connected_components():
    link, _ = _mk_boundary_net()
    comps = boundary.connected_components(link)
    # 主分量（4 条）+ 噪声（1）+ 边界（1）= 3 个分量
    assert len(set(comps)) == 3, f"应识别出 3 个连通分量，实际 {len(set(comps))}"
    assert comps[0] == comps[1] == comps[2] == comps[3], "前 4 条 link 应同属主分量"


def test_clean_boundary_isolates_keeps_main_and_boundary():
    link, node = _mk_boundary_net()
    bbox = (114.0, 22.0, 114.2, 22.2)
    lk, nd, removed_links, removed_comps = boundary.clean_boundary_isolates(
        link, node, bbox, buffer_m=200.0,
    )
    assert removed_links == 1, f"应剔除 1 条噪声 link，实际 {removed_links}"
    assert removed_comps == 1, f"应剔除 1 个游离分量，实际 {removed_comps}"
    assert len(lk) == 5, f"剩余 5 条 link（主 4 + 边界 1），实际 {len(lk)}"
    # 噪声分量 node101/node102 应被剔除，剩余 7 个节点
    assert len(nd) == 7, f"剩余 7 个节点，实际 {len(nd)}"
    assert 101 not in list(nd["node_id"]) and 102 not in list(nd["node_id"])
    # ID 重映射连续
    assert list(lk["link_id"]) == [1, 2, 3, 4, 5]
    assert list(nd["node_id"]) == [1, 2, 3, 4, 5, 6, 7]


def test_clean_boundary_isolates_no_bbox_drops_all_non_main():
    # 无 bbox 时不判定边界接触，仅保留主分量，剔除其余所有分量
    link, node = _mk_boundary_net()
    lk, nd, removed_links, removed_comps = boundary.clean_boundary_isolates(
        link, node, None, buffer_m=200.0,
    )
    assert removed_links == 2, f"无 bbox 时应剔除噪声+边界两个分量，实际 {removed_links}"
    assert removed_comps == 2
    assert len(lk) == 4


def test_clean_boundary_isolates_empty():
    link = gpd.GeoDataFrame(columns=["link_id", "from_node", "to_node", "geometry"], crs="EPSG:4326")
    node = gpd.GeoDataFrame(columns=["node_id", "geometry"], crs="EPSG:4326")
    lk, nd, rl, rc = boundary.clean_boundary_isolates(link, node, None)
    assert len(lk) == 0 and rl == 0 and rc == 0


# ---------- 抓取并发限频 ----------

def test_rate_limiter_interval():
    assert fetch.RateLimiter(2.0).min_interval == 0.5
    assert fetch.RateLimiter(10.0).min_interval == 0.1
    assert fetch.RateLimiter(0).min_interval == 0.0  # 不限频
    assert fetch.RateLimiter(-1).min_interval == 0.0


def test_rate_limiter_wait_no_limit():
    # qps<=0 时 wait 应立即返回（不阻塞）
    import time
    lim = fetch.RateLimiter(0)
    t0 = time.monotonic()
    lim.wait()
    assert time.monotonic() - t0 < 0.1


# ---------- 配置解析 ----------

def test_config_parse_new_fields():
    cfg = config_from_dict({
        "gapfill": {"junction_gap": True, "junction_max_dist_m": 200.0,
                    "junction_angle_threshold": 30.0, "junction_extend_m": 150.0},
        "run": {"fetch_workers": 4, "fetch_qps": 3.0},
    })
    assert cfg.junction_gap is True
    assert cfg.junction_max_dist_m == 200.0
    assert cfg.junction_angle_threshold == 30.0
    assert cfg.junction_extend_m == 150.0
    assert cfg.fetch_workers == 4
    assert cfg.fetch_qps == 3.0
    # 默认值
    cfg2 = config_from_dict({})
    assert cfg2.junction_gap is False
    assert cfg2.fetch_workers == 1
    assert cfg2.fetch_qps == 2.0
