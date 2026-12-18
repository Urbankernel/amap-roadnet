"""拓扑端点吸附（_snap_links）回归测试。

网格哈希邻域查询替代了朴素 O(n²) 双重循环。本文件验证：
1. 与 O(n²) 参考实现语义等价（多 snap / 多 N / 多 seed 组合）；
2. 基本吸附行为：距离 < snap 的端点合并、距离 > snap 的端点保持独立。
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd
import numpy as np
from shapely.geometry import LineString

from amap_roads.topo import _snap_links  # noqa: E402

PLAIN_CRS = "EPSG:32650"  # UTM 50N（东经 114 附近）


def _make_segments(n, seed=0):
    """生成 n 条合成线段，并注入近邻端点对模拟路口假断点。"""
    rng = np.random.default_rng(seed)
    coords = rng.uniform([114.0, 22.5], [114.1, 22.6], size=(n, 2, 2))
    k = max(1, n // 8)
    d = 5.0 / 111000.0
    coords[:k, 1, 0] = coords[:k, 0, 0] + rng.uniform(-d, d, k)
    coords[:k, 1, 1] = coords[:k, 0, 1] + rng.uniform(-d, d, k)
    geoms = [LineString([tuple(c[0]), tuple(c[1])]) for c in coords]
    return gpd.GeoDataFrame(
        {"fwd_count": 1, "bwd_count": 0}, geometry=geoms, crs="EPSG:4326", index=range(n),
    )


def _reference_snap(seg, seg_proj, snap):
    """O(n²) 参考实现，用于等价性回归（语义与原始实现一致）。"""
    pts = []
    for line in seg_proj.geometry:
        pts.append(line.coords[0])
        pts.append(line.coords[-1])
    n = len(pts)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) < snap:
                union(i, j)

    rep = {}
    for i in range(n):
        rep.setdefault(find(i), pts[i])
    snapped = [rep[find(i)] for i in range(n)]

    new_lines = []
    k = 0
    for line in seg_proj.geometry:
        s, e = snapped[k], snapped[k + 1]
        k += 2
        new_lines.append(LineString([s] + list(line.coords[1:-1]) + [e]))

    out = seg_proj.copy()
    out["geometry"] = new_lines
    return out.to_crs(seg.crs)


def test_snap_equivalence():
    for snap in [2.0, 5.0, 10.0, 25.0, 50.0]:
        for n in [50, 200, 800]:
            for seed in [0, 7, 42]:
                gdf = _make_segments(n, seed=seed)
                proj = gdf.to_crs(PLAIN_CRS)
                a = _snap_links(gdf, proj, snap)
                b = _reference_snap(gdf, proj, snap)
                same = all(g1.equals_exact(g2, 1e-9) for g1, g2 in zip(a.geometry, b.geometry))
                assert same, f"snap={snap} n={n} seed={seed} 不一致"


def test_snap_merges_close_endpoints():
    d5 = 5.0 / 111000.0
    d50 = 50.0 / 111000.0
    l1 = LineString([(114.0, 22.0), (114.0, 22.0 + d50)])
    l2 = LineString([(114.0 + d5, 22.0), (114.0 + d5, 22.0 + d50)])
    gdf = gpd.GeoDataFrame(
        {"fwd_count": 1, "bwd_count": 0}, geometry=[l1, l2], crs="EPSG:4326", index=range(2),
    )
    proj = gdf.to_crs(PLAIN_CRS)
    out = _snap_links(gdf, proj, 10.0)
    g0, g1 = out.geometry.iloc[0], out.geometry.iloc[1]
    # 两条平行线水平相距 5m < 10m，起终点均被吸附合并
    assert g0.coords[0] == g1.coords[0]
    assert g0.coords[-1] == g1.coords[-1]


def test_snap_keeps_far_endpoints():
    d5 = 5.0 / 111000.0
    d50 = 50.0 / 111000.0
    d100 = 100.0 / 111000.0
    l1 = LineString([(114.0, 22.0), (114.0, 22.0 + d50)])
    l2 = LineString([(114.0 + d5, 22.0), (114.0 + d100, 22.0 + d50)])
    gdf = gpd.GeoDataFrame(
        {"fwd_count": 1, "bwd_count": 0}, geometry=[l1, l2], crs="EPSG:4326", index=range(2),
    )
    proj = gdf.to_crs(PLAIN_CRS)
    out = _snap_links(gdf, proj, 10.0)
    g0, g1 = out.geometry.iloc[0], out.geometry.iloc[1]
    # 起点相距 5m 仍合并；终点相距 100m > 10m 保持独立
    assert g0.coords[0] == g1.coords[0]
    assert g0.coords[-1] != g1.coords[-1]
