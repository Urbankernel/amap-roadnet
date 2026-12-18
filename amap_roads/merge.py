"""多分区路网合并（M6）。

合并多个 (link, node) 拓扑：节点按坐标全局去重并重新编号，link 的 from_node/to_node
重映射到新节点编号，link 按几何去重、重新编号 link_id。

已接入主流程：`cli.run` 在 `chunk_num > 1` 时把研究范围切成 chunk_num×chunk_num 块，
逐块采集后调用本函数合并，再做一次全局边界清理 / 几何清洗。
"""
from __future__ import annotations

from typing import List, Tuple

import geopandas as gpd
import pandas as pd

from . import clean


def merge_nets(net_list: List[Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]]) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """合并多组 (link_gdf, node_gdf)。net_list 为空时返回空结构。"""
    if not net_list:
        empty_link = gpd.GeoDataFrame(columns=["link_id", "from_node", "to_node", "dir",
                                               "length", "road_name", "road_names",
                                               "source_ids", "action", "road_type",
                                               "tmc_status",
                                               "dur_min", "dur_max", "toll_min", "toll_max",
                                               "tdist_min", "tdist_max", "toll_road", "orient", "instruct",
                                               "geometry"], crs="EPSG:4326")
        empty_node = gpd.GeoDataFrame(columns=["node_id", "geometry"], crs="EPSG:4326")
        return empty_link, empty_node

    crs = net_list[0][0].crs

    coord_to_newid = {}
    node_rows = []
    next_node = 1
    old_id_maps = []

    for link_gdf, node_gdf in net_list:
        node_id_to_coord = {}
        for _, row in node_gdf.iterrows():
            coord = (round(row.geometry.x, 7), round(row.geometry.y, 7))
            node_id_to_coord[int(row["node_id"])] = coord
            if coord not in coord_to_newid:
                coord_to_newid[coord] = next_node
                node_rows.append({"node_id": next_node, "geometry": row.geometry})
                next_node += 1
        old_id_maps.append((link_gdf, node_id_to_coord))

    merged_links = []
    for link_gdf, idmap in old_id_maps:
        lk = link_gdf.copy()
        lk["from_node"] = lk["from_node"].map(lambda nid: coord_to_newid[idmap[int(nid)]])
        lk["to_node"] = lk["to_node"].map(lambda nid: coord_to_newid[idmap[int(nid)]])
        merged_links.append(lk)

    link = pd.concat(merged_links, ignore_index=True)

    # 按几何去重
    link["_geomkey"] = link.geometry.apply(lambda g: g.wkb_hex)
    link = link.drop_duplicates(subset=["_geomkey"]).drop(columns=["_geomkey"])

    link = link.reset_index(drop=True)
    link["link_id"] = link.index + 1

    node = gpd.GeoDataFrame(node_rows, crs=crs)

    # 合并后清理孤立 node 并重映射连续 ID
    link, node, _ = clean.clean_link_geo(link, node, min_length_m=0.0)
    return link, node
