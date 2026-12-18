"""路网几何清洗与 ID 重映射（P2）。

导出前对 link/node 拓扑做一次健壮性清理：

1. 剔除无效 / 空 / 非 LineString 的 link；
2. 剔除长度小于 `min_length_m` 的退化 link（含自环 from==to 的零长/超短环）；
3. 同步清理不再被任何 link 引用的孤立 node；
4. link_id / node_id 重新映射为从 1 连续编号，避免合并/剔除后出现空洞或超大整数。

注意：清洗不改变几何坐标（内部 GCJ-02），仅在导出前的结构层做。
"""
from __future__ import annotations

import logging
from typing import Tuple

import geopandas as gpd
from shapely.geometry import LineString

log = logging.getLogger("amap_roads")


def clean_link_geo(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    min_length_m: float = 1.0,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, int]:
    """清洗 link/node，返回 (link_gdf, node_gdf, removed_link_count)。

    - 剔除：几何为空/无效/非 LineString，或长度 < min_length_m 的退化段。
    - 重映射：link_id、node_id 均从 1 连续；孤立 node（无 link 引用）被剔除。
    """
    if len(link_gdf) == 0:
        empty_node = gpd.GeoDataFrame(columns=["node_id", "geometry"], crs=node_gdf.crs)
        return link_gdf.copy(), empty_node, 0

    link = link_gdf.copy()

    # 补 length 列（若缺失，用几何长度近似；topo 输出已有投影长度，无需重算）
    if "length" not in link.columns:
        link["length"] = [g.length for g in link.geometry]

    keep_mask = []
    for g in link.geometry:
        ok = (
            g is not None
            and not g.is_empty
            and isinstance(g, LineString)
            and g.is_valid
            and g.length >= 0
        )
        keep_mask.append(bool(ok))

    link = link[keep_mask].copy()
    if min_length_m and min_length_m > 0 and "length" in link.columns:
        link = link[link["length"] >= min_length_m].copy()

    removed = len(link_gdf) - len(link)

    # 孤立 node 清理：只保留被 link 引用的 node
    if "from_node" in link.columns and "to_node" in link.columns:
        referenced = set()
        for _, row in link.iterrows():
            referenced.add(int(row["from_node"]))
            referenced.add(int(row["to_node"]))
        node = node_gdf[node_gdf["node_id"].isin(referenced)].copy()
    else:
        node = node_gdf.copy()

    # 重映射：node_id 从 1 连续
    old_to_new = {int(old): i + 1 for i, old in enumerate(node["node_id"].tolist())}
    node = node.copy()
    node["node_id"] = [old_to_new[int(o)] for o in node["node_id"]]
    if "from_node" in link.columns and "to_node" in link.columns:
        link["from_node"] = link["from_node"].map(lambda n: old_to_new[int(n)])
        link["to_node"] = link["to_node"].map(lambda n: old_to_new[int(n)])

    # link_id 从 1 连续
    link = link.reset_index(drop=True)
    if "link_id" in link.columns:
        link["link_id"] = link.index + 1

    node = node.reset_index(drop=True)
    if "node_id" in node.columns:
        node["node_id"] = node.index + 1

    if removed:
        log.info("几何清洗：剔除 %d 条退化 link，剩余 link %d / node %d",
                 removed, len(link), len(node))
    return link, node, removed
