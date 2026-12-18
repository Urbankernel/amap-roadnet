"""边界处理（P0-2b）。

围绕「研究范围边界」的路网连通性处理（boundary-buffer + 孤立分量清理）：

1. 连通分量识别（connected_components）：基于 link 的 from_node/to_node 并查集，把路网划分成
   互不连通的连通分量，用于判断整体连通性与孤立片段。
2. 孤立边界分量清理（clean_boundary_isolates）：采样/去重后，路网往往混入少量「游离于主网之外」
   的碎片分量——有的是边界截断产生的有效路网（接触研究范围边界），有的则是采样噪声/界外多余折线。
   - 主分量（link 数最多）始终保留；
   - 接触研究范围边界的非主分量保留（属于边界截断、有效路网，可后续补采接回主网）；
   - 其余「既不接触边界、又游离主网之外」的小分量视为噪声，剔除。
   清理后同步剔除孤立 node 并重映射 link_id / node_id 为连续编号。
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import List, Tuple

import geopandas as gpd
from shapely.geometry import box

from . import coords

log = logging.getLogger("amap_roads")


def connected_components(link_gdf: gpd.GeoDataFrame) -> List[int]:
    """基于 from_node/to_node 并查集，返回每个 link 所属连通分量 id（0 起，按首次出现顺序）。

    只依赖 link 的端点拓扑（不依赖 node_gdf），空表返回空列表。
    """
    n = len(link_gdf)
    if n == 0:
        return []

    parent: dict = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for _, row in link_gdf.iterrows():
        a = int(row["from_node"])
        b = int(row["to_node"])
        parent.setdefault(a, a)
        parent.setdefault(b, b)
        union(a, b)

    root_by_node = {nid: find(nid) for nid in parent}
    comp_map: dict = {}
    out: List[int] = []
    for _, row in link_gdf.iterrows():
        root = root_by_node[int(row["from_node"])]
        if root not in comp_map:
            comp_map[root] = len(comp_map)
        out.append(comp_map[root])
    return out


def _resolve_boundary_geom(boundary_geom):
    """把 bbox tuple / shapely 几何统一为 shapely 几何（None 原样返回）。"""
    if boundary_geom is None:
        return None
    if isinstance(boundary_geom, (tuple, list)) and len(boundary_geom) == 4:
        min_lng, min_lat, max_lng, max_lat = boundary_geom
        return box(min_lng, min_lat, max_lng, max_lat)
    return boundary_geom


def _clean_boundary_isolates_impl(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    boundary_geom,
    buffer_m: float = 200.0,
):
    """边界孤立分量清理的完整实现。

    返回 (kept_link, kept_node, removed_link, removed_node, removed_links, removed_components)：
    被剔除的 link/node 单独返回，便于「另存被剔除道路」供复核。
    """
    if len(link_gdf) == 0:
        empty_link = link_gdf.iloc[0:0].copy()
        empty_node = node_gdf.iloc[0:0].copy()
        return empty_link, empty_node, empty_link, empty_node, 0, 0

    comps = connected_components(link_gdf)
    counts = Counter(comps)
    main_comp = counts.most_common(1)[0][0]

    # 每个分量是否接触研究范围边界（平面投影后以米精确判定，替代 1°≈111 km 近似）
    comp_touches: dict = {c: False for c in counts}
    geom = _resolve_boundary_geom(boundary_geom)
    if geom is not None:
        minx, miny, maxx, maxy = geom.bounds
        fwd, _ = coords.make_utm_transformer((minx + maxx) / 2.0)
        boundary_line = coords.project_geom(geom.boundary, fwd)
        node_geom = {int(r["node_id"]): coords.project_geom(r.geometry, fwd)
                     for _, r in node_gdf.iterrows()}
        # 每分量涉及的节点
        comp_nodes: dict = {c: set() for c in counts}
        for i, row in link_gdf.iterrows():
            c = comps[i]
            comp_nodes[c].add(int(row["from_node"]))
            comp_nodes[c].add(int(row["to_node"]))
        for c, nids in comp_nodes.items():
            for nid in nids:
                g = node_geom.get(nid)
                if g is None:
                    continue
                if boundary_line.distance(g) <= buffer_m:  # 米
                    comp_touches[c] = True
                    break

    keep_comps = {main_comp} | {c for c, t in comp_touches.items() if t}
    removed_components = len(counts) - len(keep_comps)

    link = link_gdf.copy()
    keep_mask = [c in keep_comps for c in comps]
    removed_links = len(link) - sum(keep_mask)

    kept_link = link[keep_mask].copy()
    removed_link = link[[not k for k in keep_mask]].copy()

    # 孤立 node 清理：只保留被剩余 link 引用的 node；其余作为被剔除 node
    referenced = set()
    for _, row in kept_link.iterrows():
        referenced.add(int(row["from_node"]))
        referenced.add(int(row["to_node"]))
    node = node_gdf[node_gdf["node_id"].isin(referenced)].copy()
    removed_node = node_gdf[~node_gdf["node_id"].isin(referenced)].copy()

    # 重映射：node_id 从 1 连续
    old_to_new = {int(o): i + 1 for i, o in enumerate(node["node_id"].tolist())}
    node = node.copy()
    node["node_id"] = [old_to_new[int(o)] for o in node["node_id"]]
    kept_link["from_node"] = kept_link["from_node"].map(lambda n: old_to_new[int(n)])
    kept_link["to_node"] = kept_link["to_node"].map(lambda n: old_to_new[int(n)])

    # link_id 从 1 连续
    kept_link = kept_link.reset_index(drop=True)
    if "link_id" in kept_link.columns:
        kept_link["link_id"] = kept_link.index + 1
    node = node.reset_index(drop=True)
    node["node_id"] = node.index + 1

    if removed_links:
        log.info("边界孤立分量清理：剔除 %d 条 link（%d 个游离分量），剩余 link %d / node %d",
                 removed_links, removed_components, len(kept_link), len(node))
    return kept_link, node, removed_link, removed_node, removed_links, removed_components


def clean_boundary_isolates(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    boundary_geom=None,
    buffer_m: float = 200.0,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, int, int]:
    """清理「不接触研究范围边界、且游离主网之外」的孤立连通分量。

    参数：
    - boundary_geom：研究范围边界。可传 bbox tuple `(min_lng, min_lat, max_lng, max_lat)`
      （向后兼容），或 shapely Polygon（行政区多边形时用其边界判接触，比外接矩形 bbox 更准确）。
      None 时不判定边界接触，仅保留主分量、剔除其余分量。
    - buffer_m：边界接触判定缓冲（米）。分量内任一节点到边界距离 <= buffer_m 视为「接触边界」。

    返回：(link_gdf, node_gdf, removed_links, removed_components)，均已重映射为连续 ID。
    需另存被剔除道路时，用 `_clean_boundary_isolates_impl` 获取 removed link/node。
    """
    kept_link, kept_node, _, _, removed_links, removed_components = _clean_boundary_isolates_impl(
        link_gdf, node_gdf, boundary_geom, buffer_m)
    return kept_link, kept_node, removed_links, removed_components
