"""退化几何（空几何 / 零长线）的拓扑健壮性回归测试。

覆盖 P0 空几何越界崩溃（IndexError: index N out of bounds for size N）的 5 层修复：
- 第 4 层 dedup._extract_segments 过滤空/零长
- 第 1 层 build_topo 入口统一过滤
- 第 3 层 _assign_nodes 兜底
- 第 2 层 _merge_duplicate_links 拦截空 union 结果
- 第 5 层 _snap_links 防御
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd  # noqa: E402
from shapely.geometry import LineString, MultiLineString  # noqa: E402

from amap_roads import dedup, topo  # noqa: E402


def _gdf(geoms, crs="EPSG:4326"):
    return gpd.GeoDataFrame({"geometry": geoms}, crs=crs)


def test_build_topo_skips_trailing_empty_geometry():
    """末尾空几何：修复前 _assign_nodes 越界崩溃。"""
    seg = _gdf([LineString([(0, 0), (1, 1)]),
                LineString([(1, 1), (2, 2)]),
                LineString([])])
    link, node = topo.build_topo(seg, merge_links=False, merge_double_links=False)
    assert len(link) == 2
    assert len(node) == 3


def test_build_topo_skips_zero_length_geometry():
    """零长线（首尾同点）在入口被过滤，不进入合并阶段。"""
    seg = _gdf([LineString([(0, 0), (1, 1)]),
                LineString([(2, 2), (2, 2)])])
    link, node = topo.build_topo(seg, merge_links=False, merge_double_links=False)
    assert len(link) == 1


def test_build_topo_all_degenerate_returns_empty():
    """全部退化（空 + 零长）→ 返回空 link/node，不崩溃。"""
    seg = _gdf([LineString([]), LineString([(2, 2), (2, 2)])])
    link, node = topo.build_topo(seg)
    assert len(link) == 0
    assert len(node) == 0


def test_assign_nodes_skips_empty():
    """_assign_nodes 剔除空几何，正常建节点。"""
    seg = _gdf([LineString([(0, 0), (1, 1)]),
                LineString([]),
                LineString([(2, 2), (3, 3)])])
    out, node_ids, node_geoms = topo._assign_nodes(seg)
    assert len(out) == 2
    assert "from_node" in out.columns and "to_node" in out.columns
    assert len(node_ids) == 4  # 4 个端点（2 条有效线）


def test_assign_nodes_empty_input():
    """空 seg 直接返回空结果。"""
    seg = _gdf([])
    out, node_ids, node_geoms = topo._assign_nodes(seg)
    assert len(out) == 0
    assert len(node_ids) == 0


def test_merge_duplicate_links_drops_empty_union():
    """两条零长线共享同一节点对：unary_union 产出 LINESTRING EMPTY，应被跳过不合并。"""
    seg = _gdf([LineString([(0, 0), (0, 0)]), LineString([(0, 0), (0, 0)])])
    seg["from_node"] = [1, 1]
    seg["to_node"] = [1, 1]
    mseg, mproj = topo._merge_duplicate_links(seg, seg.copy())
    # 空 union 被拦截，两条零长线保持原样（未被合并成空几何）
    assert len(mseg) == 2


def test_extract_segments_filters_empty_and_zero_length():
    """dedup 源头过滤空几何与零长线。"""
    # LineString 空 / 零长 均被过滤
    assert dedup._extract_segments(LineString([])) == []
    assert dedup._extract_segments(LineString([(0, 0), (0, 0)])) == []
    # MultiLineString：零长成员被过滤，只保留有效线
    zero = LineString([(0, 0), (0, 0)])
    good = LineString([(0, 0), (1, 1)])
    out = dedup._extract_segments(MultiLineString([zero, good]))
    assert len(out) == 1
    assert out[0].equals(good)


def test_snap_links_skips_empty():
    """_snap_links 开启吸附时遇到空几何不越界。"""
    seg = _gdf([LineString([(0, 0), (10, 10)]), LineString([])])
    seg_proj = seg.copy()
    out = topo._snap_links(seg, seg_proj, snap_buffer_m=0.1)
    assert len(out) == 1
