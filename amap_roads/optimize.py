"""路网后处理优化工具集（P2-9）。

面向「已导出的 link/node 拓扑」（任意来源：amap-roads 导出的 WGS-84 路网，或其它
GIS 路网），提供四类独立于采集流程的后处理：

1. `dedup_duplicate_links` —— 自动去重：合并同一「无序端点对」上的冗余 link（如
   dir=0 双向的正反重复记录），仅保留一条；合法单向双线（dir=1/-1）默认不动。
2. `remove_pseudo_nodes` —— 去伪节点：合并 degree=2 中间节点处两条共线 link，
   把「一段直路被采样/切分切成多段」的伪节点消掉，产出更精简的路网。
3. `prune_dangling` —— 悬挂短枝修剪：迭代删除 degree=1 且长度 < min_length_m 的
   悬挂短枝（采样噪声 / 边界截断碎线），迭代直至无短悬挂枝。
4. `validate_topology` —— 拓扑一致性校验：输出悬挂端点、孤立分量、自环、重复 link、
   孤立/缺失 node 等诊断报告，供质检用。

注意：本模块只依赖几何 + from_node/to_node 端点拓扑，不依赖 amap-roads 内部字段
（fwd_count / dir 等），因此可对任意「link_id / from_node / to_node / geometry」结构的
GIS 路网使用（shapefile / GeoJSON 读入均可）。
"""
from __future__ import annotations

import logging
import math
from collections import Counter
from typing import Dict, List, Tuple

import geopandas as gpd
import numpy as np
import shapely
from shapely.geometry import LineString

from . import coords
from .dedup import merge_max, merge_min, num_or_none, pick_primary_label

log = logging.getLogger("amap_roads")

# 逗号分隔集合字段：合并时取并集而非主标签
_CSV_COLS = {"road_names", "source_ids"}


def node_degree(link_gdf: gpd.GeoDataFrame) -> Dict[int, int]:
    """统计每个 node 的度（其作为 from_node / to_node 出现的 link 条数；自环贡献 2）。"""
    deg: Counter = Counter()
    for f, t in zip(link_gdf["from_node"], link_gdf["to_node"]):
        deg[int(f)] += 1
        deg[int(t)] += 1
    return dict(deg)


def _rebuild_nodes(link_gdf: gpd.GeoDataFrame) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """从 link 几何端点（round 7 位）重建节点，返回 (link_with_from_to, node_gdf)。

    空几何（< 2 坐标）无端点会被剔除，避免坐标错位。空表返回空结果。
    """
    if len(link_gdf) == 0:
        empty_node = gpd.GeoDataFrame({"node_id": []}, geometry=[], crs=link_gdf.crs)
        return link_gdf.copy(), empty_node

    geom_arr = np.asarray(link_gdf.geometry)
    counts = shapely.get_num_coordinates(geom_arr)
    keep = counts >= 2
    if not keep.all():
        link_gdf = link_gdf.loc[keep].reset_index(drop=True)
        geom_arr = np.asarray(link_gdf.geometry)
        counts = shapely.get_num_coordinates(geom_arr)
    if len(link_gdf) == 0:
        empty_node = gpd.GeoDataFrame({"node_id": []}, geometry=[], crs=link_gdf.crs)
        return link_gdf, empty_node

    all_coords = shapely.get_coordinates(geom_arr)
    n_lines = len(counts)
    ends = np.cumsum(counts)
    starts = ends - counts
    all_pts = np.vstack([all_coords[starts], all_coords[ends - 1]])
    all_keys = np.round(all_pts, 7)

    unique_keys, first_idx, inverse = np.unique(all_keys, axis=0, return_index=True, return_inverse=True)
    order = np.argsort(first_idx)
    rank = np.empty(len(unique_keys), dtype=np.int64)
    rank[order] = np.arange(len(unique_keys))
    node_id = rank[inverse] + 1

    link = link_gdf.copy()
    link["from_node"] = node_id[:n_lines].tolist()
    link["to_node"] = node_id[n_lines:].tolist()
    node_geoms = shapely.points(unique_keys[order])
    node = gpd.GeoDataFrame({"node_id": np.arange(1, len(unique_keys) + 1)},
                            geometry=node_geoms, crs=link_gdf.crs)
    return link, node


def _concat_coords(ci, cj, i_at_from: bool, j_at_from: bool):
    """把两条共享端点（node）的线段坐标拼接成一条，保留 node 一次。"""
    if not i_at_from and j_at_from:      # i: ->node, j: node->
        return ci[:-1] + cj
    if i_at_from and not j_at_from:      # i: node->, j: ->node
        return cj[:-1] + ci
    if i_at_from and j_at_from:          # i: node->, j: node->
        return ci[::-1] + cj[1:]
    return ci[:-1] + cj[::-1]            # i: ->node, j: ->node


def _union_csv(a, b) -> set:
    out = set()
    for v in (a, b):
        if v:
            for x in str(v).split(","):
                x = x.strip()
                if x:
                    out.add(x)
    return out


def _is_blank(v) -> bool:
    """判断值是否为空（None / NaN / pd.NA）。"""
    if v is None:
        return True
    try:
        return bool(gpd.pd.isna(v))
    except (TypeError, ValueError):
        return False


def _merge_dir(va, vb):
    """合并 dir（0 双向 / 1 正向 / -1 反向 / 未知）：一致取同、不一致取 0、一方未知取已知。"""
    # -99 为 Shapefile 导出的「未知」哨兵
    a_unk = _is_blank(va) or (not _is_blank(va) and float(va) == -99.0)
    b_unk = _is_blank(vb) or (not _is_blank(vb) and float(vb) == -99.0)
    if a_unk and b_unk:
        return None
    if a_unk:
        return int(vb)
    if b_unk:
        return int(va)
    a, b = int(va), int(vb)
    return a if a == b else 0


def _merge_attr(va, vb, col: str):
    """合并两条 link 在指定列上的值（空值安全，按列语义）。"""
    # CSV 集合列：并集
    if col in _CSV_COLS:
        return ",".join(sorted(_union_csv(va, vb)))
    # 方向：三态合并
    if col == "dir":
        return _merge_dir(va, vb)
    # 数值列按列名语义
    if col.endswith("_min"):
        return merge_min(va, vb)
    if col.endswith("_max"):
        return merge_max(va, vb)
    if col.endswith("_count"):
        a = num_or_none(va) or 0.0
        b = num_or_none(vb) or 0.0
        return a + b
    # 字符串 → 主标签；数值 → 取首个非空；全空 → ""
    a_blank, b_blank = _is_blank(va), _is_blank(vb)
    if a_blank and b_blank:
        return ""
    if a_blank:
        return vb
    if b_blank:
        return va
    if isinstance(va, str) and isinstance(vb, str):
        return pick_primary_label([va, vb])
    return va


def _merge_pair(link_gdf, link_proj, i, j, i_at_from, j_at_from):
    """合并 link i、j（共享一个 degree=2 节点），返回合并后的行 dict。"""
    ci = list(link_gdf.geometry.iloc[i].coords)
    cj = list(link_gdf.geometry.iloc[j].coords)
    coords = _concat_coords(ci, cj, i_at_from, j_at_from)
    merged_geom = LineString(coords)

    # 投影长度（米）重算，避免经纬度近似
    pci = list(link_proj.geometry.iloc[i].coords)
    pcj = list(link_proj.geometry.iloc[j].coords)
    pcoords = _concat_coords(pci, pcj, i_at_from, j_at_from)
    length = LineString(pcoords).length

    row = {"geometry": merged_geom, "length": length}
    for col in link_gdf.columns:
        if col in ("geometry", "from_node", "to_node", "link_id", "length"):
            continue
        row[col] = _merge_attr(link_gdf[col].iloc[i], link_gdf[col].iloc[j], col)
    return row


def remove_pseudo_nodes(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    angle_threshold: float = 40.0,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, int]:
    """去伪节点：合并 degree=2 中间节点处两条共线 link（夹角偏离共线 < angle_threshold）。

    返回 (link_gdf, node_gdf, removed_nodes)。link_id/node_id 重映射为连续编号；
    length 用投影长度重算。迭代直至收敛（处理 A-B-C 链式合并）。
    """
    link = link_gdf.copy()
    node = node_gdf.copy()
    if len(link) < 2 or not angle_threshold or angle_threshold <= 0:
        return link, node, 0

    crs = link.crs if link.crs is not None else "EPSG:4326"
    center_lng = (link.total_bounds[0] + link.total_bounds[2]) / 2.0
    epsg = coords.utm_epsg_for_lng(center_lng)
    cos_th = math.cos(math.radians(angle_threshold))

    removed = 0
    while True:
        # 每轮从几何端点重建节点，保证 from_node/to_node 与当前几何一致（合并后的新行无端点拓扑）
        link, node = _rebuild_nodes(link)
        link = link.reset_index(drop=True)
        n = len(link)
        if n < 2:
            break
        link_proj = link.to_crs(f"EPSG:{epsg}")

        deg = node_degree(link)

        # 邻接表：node -> 相连 link 行号
        adj: Dict[int, List[int]] = {}
        for i in range(n):
            adj.setdefault(int(link["from_node"].iloc[i]), []).append(i)
            adj.setdefault(int(link["to_node"].iloc[i]), []).append(i)

        candidates = []
        for node_id, idxs in adj.items():
            if len(idxs) != 2 or deg.get(node_id, 0) != 2:
                continue
            i, j = idxs[0], idxs[1]
            i_at_from = int(link["from_node"].iloc[i]) == node_id
            j_at_from = int(link["from_node"].iloc[j]) == node_id
            # 共线判定：两条 link 在节点处「离开方向」夹角接近 180°
            def _dir_away(k, at_from):
                c = link_proj.geometry.iloc[k].coords
                if len(c) < 2:
                    return None
                if at_from:
                    return (c[1][0] - c[0][0], c[1][1] - c[0][1])
                return (c[-2][0] - c[-1][0], c[-2][1] - c[-1][1])

            ui = _dir_away(i, i_at_from)
            uj = _dir_away(j, j_at_from)
            if ui is None or uj is None:
                continue
            dot = ui[0] * uj[0] + ui[1] * uj[1]
            norm = math.hypot(*ui) * math.hypot(*uj)
            if norm == 0:
                continue
            if dot / norm <= -cos_th:  # 夹角 >= 180° - angle_threshold
                candidates.append((i, j, i_at_from, j_at_from))

        if not candidates:
            break

        # 贪心去重：每个 link 一轮最多参与一次合并
        used = set()
        merged_rows = []
        merged_indices = set()
        for (i, j, i_at_from, j_at_from) in candidates:
            if i in used or j in used:
                continue
            used.add(i)
            used.add(j)
            merged_rows.append(_merge_pair(link, link_proj, i, j, i_at_from, j_at_from))
            merged_indices.add(i)
            merged_indices.add(j)

        keep = [k for k in range(n) if k not in merged_indices]
        removed += len(merged_indices) - len(merged_rows)  # 每对合并少 1 条 link 与 1 个节点
        link = gpd.pd.concat(
            [link.iloc[keep], gpd.GeoDataFrame(merged_rows, crs=link.crs)], ignore_index=True
        )

    # 重建节点 + 连续 ID
    link, node = _rebuild_nodes(link)
    link = link.reset_index(drop=True)
    if "link_id" in link.columns:
        link["link_id"] = link.index + 1
    node = node.reset_index(drop=True)
    node["node_id"] = node.index + 1
    return link, node, removed


def dedup_duplicate_links(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    merge_bidirectional: bool = False,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, int]:
    """自动去重：合并同一「无序端点对」上的冗余 link。

    同一对端点 (min(from,to), max(from,to)) 上出现多条 link 时，按方向语义判定：
    - 组内同时含 dir=1 与 dir=-1（合法单向双线，双向道路拆成两条单向）且
      merge_bidirectional=False → 跳过整组，不误删；
    - 其余情况（dir 均为双向 0 / 未知、同向重复、0 与 1/-1 混合等）→ 判定为冗余，
      保留几何最完整（坐标点数最多）的一条，其余删除，属性用 _merge_attr/_merge_dir 折叠。

    返回 (link_gdf, node_gdf, removed_count)。末尾重建节点并连续重编号 link_id/node_id。
    仅依赖几何 + from_node/to_node 端点拓扑，dir 缺失时视为全部「未知」。
    """
    link = link_gdf.copy()
    node = node_gdf.copy()
    if len(link) == 0:
        return link, node, 0
    if "from_node" not in link.columns or "to_node" not in link.columns:
        link, node = _rebuild_nodes(link)
        if len(link) == 0:
            return link, node, 0

    def _norm_dir(v):
        """dir 归一化：None/NaN/-99（Shapefile 未知哨兵）→ None，否则 int。"""
        if _is_blank(v):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f == -99.0:
            return None
        return int(f)

    n = len(link)
    has_dir = "dir" in link.columns
    groups: Dict[Tuple[int, int], List[int]] = {}
    for i in range(n):
        f = int(link["from_node"].iloc[i])
        t = int(link["to_node"].iloc[i])
        groups.setdefault((min(f, t), max(f, t)), []).append(i)

    def _score(i):
        g = link.geometry.iloc[i]
        if g is None or g.is_empty:
            return (0, 0.0)
        return (len(g.coords), g.length)

    merged_rows: List[dict] = []
    drop = set()
    removed = 0
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        dirs = [_norm_dir(link["dir"].iloc[i]) if has_dir else None for i in idxs]
        if (1 in dirs) and (-1 in dirs) and not merge_bidirectional:
            continue  # 合法单向双线，不动
        keep = max(idxs, key=_score)
        row = {"geometry": link.geometry.iloc[keep]}
        for col in link.columns:
            if col in ("geometry", "from_node", "to_node", "link_id"):
                continue
            val = link[col].iloc[keep]
            for i in idxs:
                if i != keep:
                    val = _merge_attr(val, link[col].iloc[i], col)
            row[col] = val
        merged_rows.append(row)
        drop.update(idxs)
        removed += len(idxs) - 1

    if not drop:
        return link, node, 0

    link = link.iloc[[i for i in range(n) if i not in drop]].reset_index(drop=True)
    if merged_rows:
        link = gpd.pd.concat(
            [link, gpd.GeoDataFrame(merged_rows, crs=link.crs)], ignore_index=True
        )

    link, node = _rebuild_nodes(link)
    link = link.reset_index(drop=True)
    if "link_id" in link.columns:
        link["link_id"] = link.index + 1
    node = node.reset_index(drop=True)
    node["node_id"] = node.index + 1
    return link, node, removed


def prune_dangling(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    min_length_m: float = 30.0,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, int]:
    """修剪悬挂短枝：迭代删除 degree=1 且长度 < min_length_m 的悬挂 link。

    返回 (link_gdf, node_gdf, removed_links)。修剪后可能暴露新的短悬挂枝，故迭代至收敛。
    仅按「悬挂 + 短」两个条件，不误删长悬挂路（可能是有效边界路，交边界清理处理）。
    """
    link = link_gdf.copy()
    node = node_gdf.copy()
    if len(link) == 0:
        return link, node, 0
    if "from_node" not in link.columns or "to_node" not in link.columns:
        link, node = _rebuild_nodes(link)

    # length 缺失时用投影长度补
    if "length" not in link.columns:
        crs = link.crs if link.crs is not None else "EPSG:4326"
        center_lng = (link.total_bounds[0] + link.total_bounds[2]) / 2.0
        epsg = coords.utm_epsg_for_lng(center_lng)
        link["length"] = link.to_crs(f"EPSG:{epsg}").geometry.length

    removed = 0
    while True:
        deg = node_degree(link)
        keep_mask = []
        for i in range(len(link)):
            f = int(link["from_node"].iloc[i])
            t = int(link["to_node"].iloc[i])
            length = float(link["length"].iloc[i])
            # 悬挂：任一端点 degree == 1；且长度 < 阈值
            is_dangling = (deg.get(f, 0) == 1) or (deg.get(t, 0) == 1)
            if is_dangling and length < min_length_m:
                keep_mask.append(False)
            else:
                keep_mask.append(True)
        dropped = len(link) - sum(keep_mask)
        if dropped == 0:
            break
        removed += dropped
        link = link[keep_mask].reset_index(drop=True)
        if len(link) == 0:
            break

    link, node = _rebuild_nodes(link)
    link = link.reset_index(drop=True)
    if "link_id" in link.columns:
        link["link_id"] = link.index + 1
    node = node.reset_index(drop=True)
    node["node_id"] = node.index + 1
    return link, node, removed


def validate_topology(link_gdf: gpd.GeoDataFrame, node_gdf: gpd.GeoDataFrame) -> Dict:
    """拓扑一致性校验，返回诊断报告 dict。

    关键字段：
    - n_links / n_nodes：link / node 数
    - dangling_nodes：度=1 的节点数（悬挂端点，多为断头/缺口）
    - isolated_components：连通分量数（>1 说明路网断裂/孤立）
    - self_loops：自环（from_node == to_node）link 数
    - duplicate_pairs：共享同一对端点的重复 link 组数
    - invalid_geoms：空/非 LineString 几何数
    - orphan_nodes：无任何 link 引用的 node 数
    - missing_nodes：link 引用但 node 表缺失的 node 数
    - degree_histogram：{度: 节点数}
    """
    report = {
        "n_links": int(len(link_gdf)),
        "n_nodes": int(len(node_gdf)),
        "dangling_nodes": 0,
        "isolated_components": 0,
        "self_loops": 0,
        "duplicate_pairs": 0,
        "invalid_geoms": 0,
        "orphan_nodes": 0,
        "missing_nodes": 0,
        "degree_histogram": {},
    }

    if len(link_gdf) == 0:
        return report

    has_topo = "from_node" in link_gdf.columns and "to_node" in link_gdf.columns

    # 几何有效性
    invalid = link_gdf.geometry.is_empty | (link_gdf.geometry.geom_type != "LineString")
    report["invalid_geoms"] = int(invalid.sum())

    if has_topo:
        deg = node_degree(link_gdf)
        report["dangling_nodes"] = sum(1 for d in deg.values() if d == 1)
        report["degree_histogram"] = {int(d): int(c) for d, c in Counter(deg.values()).items()}

        # 自环
        report["self_loops"] = int(
            (link_gdf["from_node"].astype("int64") == link_gdf["to_node"].astype("int64")).sum()
        )

        # 重复 link（同无序端点对）
        from .boundary import connected_components
        pairs = Counter()
        for f, t in zip(link_gdf["from_node"], link_gdf["to_node"]):
            f, t = int(f), int(t)
            pairs[(min(f, t), max(f, t))] += 1
        report["duplicate_pairs"] = sum(1 for v in pairs.values() if v > 1)

        # 连通分量
        comps = connected_components(link_gdf)
        report["isolated_components"] = len(set(comps)) if comps else 0

        # 引用节点集合
        referenced = set(int(x) for x in link_gdf["from_node"]) | set(int(x) for x in link_gdf["to_node"])
        if len(node_gdf):
            node_ids = set(int(x) for x in node_gdf["node_id"])
            report["orphan_nodes"] = len(node_ids - referenced)
            report["missing_nodes"] = len(referenced - node_ids)
        else:
            report["orphan_nodes"] = None
            report["missing_nodes"] = None

    return report
