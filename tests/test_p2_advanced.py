"""P2 路网优化工具集（optimize）回归测试。

覆盖：dedup_duplicate_links（自动去重）、remove_pseudo_nodes（去伪节点）、
prune_dangling（悬挂短枝修剪）、validate_topology（拓扑校验报告）、
node_degree 及属性合并语义。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd  # noqa: E402
from shapely.geometry import LineString, Point  # noqa: E402

from amap_roads import optimize  # noqa: E402


def _links():
    return gpd.GeoDataFrame({
        "link_id": [1, 2, 3],
        "from_node": [1, 2, 3],
        "to_node": [2, 3, 4],
        "road_name": ["A路", "A路", "A路"],
        "length": [100.0, 100.0, 100.0],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.002, 22.5)]),
        LineString([(114.002, 22.5), (114.003, 22.5)]),
    ], crs="EPSG:4326")


def _nodes():
    return gpd.GeoDataFrame({"node_id": [1, 2, 3, 4]},
                            geometry=[Point(114.0, 22.5), Point(114.001, 22.5),
                                      Point(114.002, 22.5), Point(114.003, 22.5)],
                            crs="EPSG:4326")


def test_remove_pseudo_nodes_merges_collinear():
    link, node, removed = optimize.remove_pseudo_nodes(_links(), _nodes(), angle_threshold=40.0)
    assert len(link) == 1, "三条共线相连的 link 应合并为 1 条"
    assert len(node) == 2
    assert removed == 2  # 合并掉 2 个 degree=2 中间节点
    # 合并后 link_id 连续、from_node/to_node 有效
    assert list(link["link_id"]) == [1]
    assert list(link["from_node"]) == [1]
    assert list(link["to_node"]) == [2]


def test_remove_pseudo_nodes_merges_attributes():
    # 含 dir（可空 Int64）/ 数值 min-max / count 列的合并，验证不因数值列崩溃且语义正确
    links = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 2],
        "to_node": [2, 3],
        "dir": gpd.pd.Series([1, 1], dtype="Int64"),
        "road_name": ["A路", "A路"],
        "dur_min": [5.0, 10.0],
        "dur_max": [15.0, 20.0],
        "fwd_count": [2, 3],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.002, 22.5)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [1, 2, 3]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5), Point(114.002, 22.5)],
                             crs="EPSG:4326")
    link, node, removed = optimize.remove_pseudo_nodes(links, nodes, angle_threshold=40.0)
    assert len(link) == 1
    r = link.iloc[0]
    assert r["dir"] == 1
    assert r["road_name"] == "A路"
    assert r["dur_min"] == 5.0      # _min 取更小
    assert r["dur_max"] == 20.0     # _max 取更大
    assert r["fwd_count"] == 5.0    # _count 相加


def test_merge_dir_semantics():
    assert optimize._merge_dir(1, 1) == 1
    assert optimize._merge_dir(1, -1) == 0       # 方向不一致 → 双向
    assert optimize._merge_dir(1, None) == 1     # 一方未知 → 已知
    assert optimize._merge_dir(None, None) is None
    assert optimize._merge_dir(-99, -99) is None  # SHP 未知哨兵


def test_remove_pseudo_nodes_keeps_junction():
    # 中间节点接第三条路（degree=3），不应被当成伪节点合并
    links = gpd.GeoDataFrame({
        "link_id": [1, 2, 3],
        "from_node": [1, 2, 2],
        "to_node": [2, 3, 4],
        "road_name": ["A路", "A路", "B路"],
        "length": [100.0, 100.0, 100.0],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.002, 22.5)]),
        LineString([(114.001, 22.5), (114.001, 22.501)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [1, 2, 3, 4]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5),
                                       Point(114.002, 22.5), Point(114.001, 22.501)],
                             crs="EPSG:4326")
    link, node, removed = optimize.remove_pseudo_nodes(links, nodes, angle_threshold=40.0)
    assert len(link) == 3, "degree=3 的交叉口不应被合并"


def test_prune_dangling_removes_short_branch():
    links = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 2],
        "to_node": [2, 3],
        "length": [100.0, 5.0],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.00105, 22.50005)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [1, 2, 3]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5),
                                       Point(114.00105, 22.50005)],
                             crs="EPSG:4326")
    link, node, removed = optimize.prune_dangling(links, nodes, min_length_m=20.0)
    assert len(link) == 1, "5m 悬挂短枝应被删除"
    assert removed == 1
    assert len(node) == 2


def test_prune_dangling_keeps_long_branch():
    links = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 2],
        "to_node": [2, 3],
        "length": [100.0, 500.0],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.006, 22.5)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [1, 2, 3]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5), Point(114.006, 22.5)],
                             crs="EPSG:4326")
    link, node, removed = optimize.prune_dangling(links, nodes, min_length_m=20.0)
    assert len(link) == 2, "500m 长悬挂路（可能有效边界路）不应被误删"
    assert removed == 0


def test_validate_topology_report():
    links = _links()
    nodes = _nodes()
    rep = optimize.validate_topology(links, nodes)
    assert rep["n_links"] == 3
    assert rep["n_nodes"] == 4
    assert rep["dangling_nodes"] == 2  # 两端各一个 degree=1
    assert rep["isolated_components"] == 1
    assert rep["self_loops"] == 0
    assert rep["duplicate_pairs"] == 0
    assert rep["invalid_geoms"] == 0
    assert rep["orphan_nodes"] == 0
    assert rep["missing_nodes"] == 0


def test_node_degree():
    links = _links()
    deg = optimize.node_degree(links)
    assert deg == {1: 1, 2: 2, 3: 2, 4: 1}


def _dup_links(dirs):
    """构造同一无序端点对 {1,2} 上的一组重复 link（几何方向交替反向）。"""
    n = len(dirs)
    base = [(114.0, 22.5), (114.001, 22.5)]
    geoms = [LineString(base) if i % 2 == 0 else LineString(base[::-1]) for i in range(n)]
    return gpd.GeoDataFrame({
        "link_id": list(range(1, n + 1)),
        "from_node": [1 if i % 2 == 0 else 2 for i in range(n)],
        "to_node": [2 if i % 2 == 0 else 1 for i in range(n)],
        "dir": list(dirs),
        "road_name": ["天宝路"] * n,
        "length": [37.5] * n,
    }, geometry=geoms, crs="EPSG:4326")


def _dup_nodes():
    return gpd.GeoDataFrame({"node_id": [1, 2]},
                            geometry=[Point(114.0, 22.5), Point(114.001, 22.5)],
                            crs="EPSG:4326")


def test_dedup_duplicate_links_bidirectional():
    link, node, removed = optimize.dedup_duplicate_links(_dup_links([0, 0]), _dup_nodes())
    assert len(link) == 1, "dir=0 的正反重复应合并为 1 条"
    assert removed == 1
    assert int(link.iloc[0]["dir"]) == 0


def test_dedup_duplicate_links_keeps_oneway_pair():
    link, node, removed = optimize.dedup_duplicate_links(_dup_links([1, -1]), _dup_nodes())
    assert len(link) == 2, "dir=1/-1 合法单向双线不应被删"
    assert removed == 0


def test_dedup_duplicate_links_merge_bidirectional():
    link, node, removed = optimize.dedup_duplicate_links(
        _dup_links([1, -1]), _dup_nodes(), merge_bidirectional=True)
    assert len(link) == 1
    assert int(link.iloc[0]["dir"]) == 0, "单向双线压成单线后应变为 dir=0"


def test_dedup_duplicate_links_unknown_dir():
    link, node, removed = optimize.dedup_duplicate_links(_dup_links([0, -99]), _dup_nodes())
    assert len(link) == 1
    assert int(link.iloc[0]["dir"]) == 0, "dir=0 与未知(-99) 合并后应取 0"


def test_dedup_duplicate_links_three_dups():
    link, node, removed = optimize.dedup_duplicate_links(_dup_links([0, 0, 0]), _dup_nodes())
    assert len(link) == 1
    assert removed == 2


def test_dedup_duplicate_links_noop():
    links = gpd.GeoDataFrame({
        "link_id": [1, 2],
        "from_node": [1, 2],
        "to_node": [2, 3],
        "dir": [0, 0],
    }, geometry=[
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.001, 22.5), (114.002, 22.5)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [1, 2, 3]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5), Point(114.002, 22.5)],
                             crs="EPSG:4326")
    link, node, removed = optimize.dedup_duplicate_links(links, nodes)
    assert len(link) == 2
    assert removed == 0


def test_dedup_unlocks_pseudo_merge():
    # 复现 371↔2407 场景：382(371→2407) 与 2947(2407→371) 是 dir=0 反向重复，
    # 与两侧共线 link 4294(3187→371)、4834(2407→2172) 组成一条直路链。
    links = gpd.GeoDataFrame({
        "link_id": [382, 2947, 4294, 4834],
        "from_node": [371, 2407, 3187, 2407],
        "to_node": [2407, 371, 371, 2172],
        "dir": [0, 0, 0, 0],
        "road_name": ["天宝路"] * 4,
    }, geometry=[
        LineString([(114.001, 22.5), (114.002, 22.5)]),
        LineString([(114.002, 22.5), (114.001, 22.5)]),
        LineString([(114.0, 22.5), (114.001, 22.5)]),
        LineString([(114.002, 22.5), (114.003, 22.5)]),
    ], crs="EPSG:4326")
    nodes = gpd.GeoDataFrame({"node_id": [3187, 371, 2407, 2172]},
                             geometry=[Point(114.0, 22.5), Point(114.001, 22.5),
                                       Point(114.002, 22.5), Point(114.003, 22.5)],
                             crs="EPSG:4326")

    # 去重前：371、2407 度都是 3（382+2947 双线），remove_pseudo_nodes 无法合并
    link_before, _, _ = optimize.remove_pseudo_nodes(links, nodes, angle_threshold=40.0)
    assert len(link_before) == 4, "去重前应无法合并（中间节点 degree=3）"

    # 去重：删除 2947
    link_dedup, node_dedup, removed = optimize.dedup_duplicate_links(links, nodes)
    assert removed == 1
    assert len(link_dedup) == 3

    # 去重后：371、2407 度降为 2，可被 remove_pseudo_nodes 合并为 1 条
    link_opt, node_opt, removed_pseudo = optimize.remove_pseudo_nodes(
        link_dedup, node_dedup, angle_threshold=40.0)
    assert len(link_opt) == 1, "去重解锁后，共线直路链应合并为 1 条"
    assert removed_pseudo == 2
