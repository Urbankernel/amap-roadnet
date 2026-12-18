"""P2（拓扑健壮性与工程收尾）四个完善点的测试。

覆盖：
1. dir 三态：无方向证据 → None（未知），与「双向 0」区分；
2. 双向/环路 link 去重合并：同 (from,to) 无序对 + 几何重叠 → 合并；分叉不合并；反向合并为 dir=0；
3. 几何清洗 / ID 重映射：剔除退化 link + 孤立 node + 连续 ID；
4. dedup 结果缓存：指纹顺序无关、含 clip；缓存落盘/读回；
5. 随机 OD 构造：数量、途经点上限、seed 可复现。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd
from shapely.geometry import LineString, Point, box

from amap_roads import clean, dedup, merge, routing, store  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402
from amap_roads.topo import _judge_dir, build_topo  # noqa: E402


def _mk_step(polyline, road_name="", source_id="s"):
    return RawStep(polyline=polyline, road_name=road_name, step_distance=0.0,
                   source_id=source_id, path_index=0, step_index=0)


def _mk_seg(geoms, fwd=1, bwd=0):
    n = len(geoms)
    fwd_l = fwd if isinstance(fwd, (list, tuple)) else [fwd] * n
    bwd_l = bwd if isinstance(bwd, (list, tuple)) else [bwd] * n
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


# ---------- P2-6a：dir 三态 ----------

def test_judge_dir_states():
    assert _judge_dir(2, 1) == 0        # 正反都有 → 双向
    assert _judge_dir(2, 0) == 1        # 仅正向 → 正向
    assert _judge_dir(0, 2) == -1       # 仅反向 → 反向
    assert _judge_dir(0, 0) is None     # 无证据 → 未知（区别于双向 0）


def test_topo_dir_none_when_no_evidence():
    seg = _mk_seg([LineString([(114.0, 22.0), (114.01, 22.0)])], fwd=0, bwd=0)
    link, _ = build_topo(seg)
    assert gpd.pd.isna(link["dir"].iloc[0]), "无方向证据的 link，dir 应为未知（NA）而非 0（双向）"


# ---------- P2-6b：双向/环路 link 去重合并 ----------

def test_merge_double_links_reverse_to_bidirectional():
    # 同一条路被正、反两次采样 → 两条 link 共享 (from,to) 无序对且几何重叠
    geoms = [
        LineString([(114.0, 22.0), (114.01, 22.0)]),  # A -> B
        LineString([(114.01, 22.0), (114.0, 22.0)]),  # B -> A（反向）
    ]
    seg = _mk_seg(geoms, fwd=[1, 0], bwd=[0, 1])
    link, _ = build_topo(seg, merge_double_links=True)
    assert len(link) == 1, f"重复双向 link 应合并为 1 条，实际 {len(link)}"
    assert link["dir"].iloc[0] == 0, "正反证据合并后应为双向 dir=0"


def test_merge_double_links_keeps_branches():
    # 同一对节点间存在两条不同路径（分叉），不应合并
    geoms = [
        LineString([(114.0, 22.0), (114.01, 22.0)]),
        LineString([(114.0, 22.0), (114.005, 22.005), (114.01, 22.0)]),
    ]
    seg = _mk_seg(geoms)
    link, _ = build_topo(seg, merge_double_links=True)
    assert len(link) == 2, f"分叉路线不应合并，实际 {len(link)}"


def test_no_merge_double_links_keeps_duplicates():
    geoms = [
        LineString([(114.0, 22.0), (114.01, 22.0)]),
        LineString([(114.01, 22.0), (114.0, 22.0)]),
    ]
    seg = _mk_seg(geoms, fwd=[1, 0], bwd=[0, 1])
    link, _ = build_topo(seg, merge_double_links=False)
    assert len(link) == 2


# ---------- P2-7：几何清洗 / ID 重映射 ----------

def test_clean_removes_degenerate_and_orphan():
    # 退化零长 link 只连接 node3/node4，剔除后 node3/node4 成为孤立 node 一并清除
    link = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 3],
        "to_node": [2, 4],
        "dir": [1, 1],
        "length": [100.0, 0.3],
        "road_name": ["A", "B"],
        "road_names": ["A", "B"],
        "source_ids": ["s1", "s2"],
        "geometry": [
            LineString([(114.0, 22.0), (114.001, 22.0)]),
            LineString([(114.002, 22.0), (114.002, 22.0)]),  # 退化零长
        ],
    }, crs="EPSG:4326")
    node = gpd.GeoDataFrame({
        "node_id": [1, 2, 3, 4, 99],
        "geometry": [Point(114.0, 22.0), Point(114.001, 22.0), Point(114.002, 22.0),
                     Point(114.003, 22.0), Point(115.0, 23.0)],
    }, crs="EPSG:4326")

    lk, nd, removed = clean.clean_link_geo(link, node, min_length_m=1.0)
    assert removed == 1
    assert list(lk["link_id"]) == [1]
    assert list(nd["node_id"]) == [1, 2], "退化 link 剔除后 node3/node4/node99 应一并清除"
    assert list(lk["from_node"]) == [1]
    assert list(lk["to_node"]) == [2]


def test_clean_remaps_ids_after_removal():
    # 退化 link（300→400）只连接 node300/node400，剔除后两者孤立；剩余 link 100→200 重映射为 1→2
    link = gpd.GeoDataFrame({
        "link_id": [10, 20],
        "from_node": [100, 300],
        "to_node": [200, 400],
        "dir": [1, 1],
        "length": [100.0, 0.2],
        "road_name": ["A", "B"],
        "road_names": ["A", "B"],
        "source_ids": ["s1", "s2"],
        "geometry": [
            LineString([(114.0, 22.0), (114.001, 22.0)]),
            LineString([(114.002, 22.0), (114.002, 22.0)]),
        ],
    }, crs="EPSG:4326")
    node = gpd.GeoDataFrame({
        "node_id": [100, 200, 300, 400],
        "geometry": [Point(114.0, 22.0), Point(114.001, 22.0), Point(114.002, 22.0), Point(114.003, 22.0)],
    }, crs="EPSG:4326")

    lk, nd, _ = clean.clean_link_geo(link, node, min_length_m=1.0)
    assert list(lk["link_id"]) == [1]
    assert list(nd["node_id"]) == [1, 2]
    assert list(lk["from_node"]) == [1]
    assert list(lk["to_node"]) == [2]


def test_merge_nets_remaps_ids():
    link = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 2],
        "to_node": [2, 3],
        "dir": [1, 1],
        "length": [100.0, 50.0],
        "road_name": ["A", "B"],
        "road_names": ["A", "B"],
        "source_ids": ["s1", "s2"],
        "geometry": [LineString([(114.0, 22.0), (114.001, 22.0)]),
                     LineString([(114.001, 22.0), (114.002, 22.0)])],
    }, crs="EPSG:4326")
    node = gpd.GeoDataFrame({
        "node_id": [1, 2, 3],
        "geometry": [Point(114.0, 22.0), Point(114.001, 22.0), Point(114.002, 22.0)],
    }, crs="EPSG:4326")

    mlk, mnd = merge.merge_nets([(link, node), (link.copy(), node.copy())])
    assert list(mlk["link_id"]) == [1, 2], "几何去重后应剩 2 条 link"
    assert list(mnd["node_id"]) == [1, 2, 3], "node 连续编号、无孤立"
    assert list(mlk["from_node"]) == [1, 2]
    assert list(mlk["to_node"]) == [2, 3]


# ---------- P2-8：dedup 结果缓存 ----------

def test_dedup_fingerprint_order_insensitive():
    s1 = _mk_step([(0, 0), (10, 0)], "A", "s1")
    s2 = _mk_step([(10, 0), (20, 0)], "B", "s2")
    assert dedup.dedup_fingerprint([s1, s2], None) == dedup.dedup_fingerprint([s2, s1], None)


def test_dedup_fingerprint_includes_clip():
    s1 = _mk_step([(0, 0), (10, 0)], "A", "s1")
    s2 = _mk_step([(10, 0), (20, 0)], "B", "s2")
    a = dedup.dedup_fingerprint([s1, s2], box(0, 0, 10, 10))
    b = dedup.dedup_fingerprint([s1, s2], box(0, 0, 20, 20))
    c = dedup.dedup_fingerprint([s1, s2], None)
    assert a != b
    assert a != c


def test_dedup_cache_roundtrip(tmp_path):
    s1 = _mk_step([(0, 0), (10, 0)], "A", "s1")
    s2 = _mk_step([(10, 0), (20, 0)], "B", "s2")
    gdf, merged = dedup.dedup_to_segments([s1, s2], None, return_merged=True)
    store.save_dedup_cache(str(tmp_path), "fp", gdf, merged)
    gdf2, merged2 = store.load_dedup_cache(str(tmp_path), "fp")
    assert gdf2 is not None
    assert len(gdf2) == len(gdf)
    assert merged2.equals(merged)
    assert store.load_dedup_cache(str(tmp_path), "missing") is None


# ---------- P2-9：随机 OD 构造 ----------

def test_random_od_count_and_waypoints():
    points = [(float(i), float(j)) for i in range(10) for j in range(10)]
    ods = routing.build_random_od(points, 25, max_waypoints=10, seed=42)
    assert len(ods) == 25
    for od in ods:
        assert len(od["waypoints"]) <= 10
        assert od["origin"] != od["destination"]


def test_random_od_seed_reproducible():
    points = [(float(i), float(j)) for i in range(10) for j in range(10)]
    a = routing.build_random_od(points, 20, max_waypoints=10, seed=7)
    b = routing.build_random_od(points, 20, max_waypoints=10, seed=7)
    assert a == b


def test_random_od_respects_mask():
    points = [(float(i), float(j)) for i in range(10) for j in range(10)]
    mask = [i < 50 for i in range(100)]  # 仅前 50 个点（i<5）界内
    ods = routing.build_random_od(points, 30, max_waypoints=5, mask=mask, seed=1)
    allowed = set(points[:50])
    for od in ods:
        assert od["origin"] in allowed
        assert od["destination"] in allowed
        for wp in od["waypoints"]:
            assert wp in allowed
