"""缺口补采（M5）。

识别拓扑中的悬挂端点（度数 = 1 的非边界孤立端），沿断口方向构造补采 OD，
让规划路线「穿过」缺口，回到主流程补采。

补采策略：
- 缺口居中（gap_center=True）：OD 起终点分别位于缺口两侧（已有路方向回延 + 缺口方向外延），
  让缺口位于规划行程中间，高德更倾向给出「穿过缺口」的完整路线。
- 分级外延（extend_levels）：先用较小外延（如 120m）补短缺口，重建拓扑后再用较大外延
  （如 250m）补更长缺口，逐级逼近。
- 路口缺口（build_junction_gap_ods）：同名直行道路在路口处断开（两个悬挂端点隔着路口、
  缺口方向共线），构造「穿过路口」的补采 OD（优先同名直行的相邻端点对）。
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Dict, List

import geopandas as gpd

from . import coords


def _center_lng(link_gdf: gpd.GeoDataFrame) -> float:
    """取路网几何总边界的中心经度，用于选 UTM 带（局部米级度量）。"""
    minx, _, maxx, _ = link_gdf.total_bounds
    return (minx + maxx) / 2.0


def find_dangling_ends(link_gdf: gpd.GeoDataFrame, node_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """返回度数 = 1 的悬挂端点节点。"""
    deg: Counter = Counter()
    for _, row in link_gdf.iterrows():
        deg[int(row["from_node"])] += 1
        deg[int(row["to_node"])] += 1
    dangling_ids = [nid for nid, d in deg.items() if d == 1]
    return node_gdf[node_gdf["node_id"].isin(dangling_ids)].copy()


def build_gap_ods(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    extend_m: float = 200.0,
    gap_center: bool = True,
    max_pairs: int = 8,
) -> List[Dict]:
    """为悬挂端点生成补采 OD（最多 max_pairs 条）。

    - extend_m：缺口两侧各外延的距离（米）。gap_center=True 时，OD 起终点分别在
      已有路方向（回延 extend_m）与缺口方向（外延 extend_m），让缺口位于行程中间；
      gap_center=False 时，起终点为「外延点 → 原端点」（缺口在终点，兼容旧行为）。
    """
    dangling = find_dangling_ends(link_gdf, node_gdf)
    if len(dangling) == 0:
        return []

    node_map = {int(row["node_id"]): (row.geometry.x, row.geometry.y)
                for _, row in node_gdf.iterrows()}

    # 端点 → 连接 link（简化：每个端点取第一条连接 link）
    conn_map: Dict[int, gpd.GeoSeries] = {}
    for _, row in link_gdf.iterrows():
        for nid in (int(row["from_node"]), int(row["to_node"])):
            if nid not in conn_map:
                conn_map[nid] = row

    # 平面投影：外延距离（米）在 UTM 平面内精确计算，替代 1°≈111 km 的纬度近似
    fwd, inv = coords.make_utm_transformer(_center_lng(link_gdf))

    ods: List[Dict] = []
    for nid in dangling["node_id"].tolist()[:max_pairs]:
        nid = int(nid)
        if nid not in conn_map or nid not in node_map:
            continue
        row = conn_map[nid]
        line = row.geometry
        pt = node_map[nid]

        # 找与端点相连的相邻点，确定「缺口方向」（端点 - 邻居）
        if int(row["from_node"]) == nid and len(line.coords) >= 2:
            neighbor = line.coords[1]
        elif len(line.coords) >= 2:
            neighbor = line.coords[-2]
        else:
            continue

        # 平面内计算缺口方向单位向量（端点相对邻居）
        ptx, pty = fwd.transform(pt[0], pt[1])
        nx, ny = fwd.transform(neighbor[0], neighbor[1])
        dx = ptx - nx
        dy = pty - ny
        d = math.hypot(dx, dy) or 1e-9
        ux, uy = dx / d, dy / d  # 缺口方向单位向量（平面，米）

        if gap_center:
            # 缺口居中：起点在已有路（端点回延），终点在缺口外（端点外延）
            origin = inv.transform(ptx - ux * extend_m, pty - uy * extend_m)
            destination = inv.transform(ptx + ux * extend_m, pty + uy * extend_m)
        else:
            origin = inv.transform(ptx + ux * extend_m, pty + uy * extend_m)
            destination = pt

        ods.append({"origin": origin, "destination": destination, "waypoints": []})
    return ods


def build_junction_gap_ods(
    link_gdf: gpd.GeoDataFrame,
    node_gdf: gpd.GeoDataFrame,
    max_dist_m: float = 150.0,
    angle_threshold: float = 40.0,
    extend_m: float = 120.0,
    max_pairs: int = 8,
) -> List[Dict]:
    """为「路口缺口」生成补采 OD：同名直行道路在路口处断开的悬挂端点对。

    识别条件（三者同时满足）：
    1. 两个端点都是度数 = 1 的悬挂端点，且彼此距离 < max_dist_m（隔着一个路口）；
    2. 两者的「缺口方向」（沿各自 link 离开路网的切线方向）共线——夹角接近 180°，
       即同一条直路在路口处被截断（而非两条相交/平行路）；
    3. 两者 road_name 相同且非空（「优先同名直行」，避免把不相干的路误连）。

    OD 构造（缺口居中）：起点在端点 A 已有路内（沿 -u_A 回延 extend_m），终点在端点 B
    已有路内（沿 -u_B 回延 extend_m），让规划路线从 A 的路穿过路口到达 B 的路，把断口接上。
    """
    dangling = find_dangling_ends(link_gdf, node_gdf)
    if len(dangling) < 2:
        return []

    node_map = {int(row["node_id"]): (row.geometry.x, row.geometry.y)
                for _, row in node_gdf.iterrows()}

    # 端点 -> 连接 link（度=1，只有一条）
    conn_map: Dict[int, gpd.GeoSeries] = {}
    for _, row in link_gdf.iterrows():
        for nid in (int(row["from_node"]), int(row["to_node"])):
            if nid not in conn_map:
                conn_map[nid] = row

    # 平面投影：距离 / 夹角 / 外延均在 UTM 平面内以米精确计算
    fwd, inv = coords.make_utm_transformer(_center_lng(link_gdf))

    # 每个悬挂端点的：节点号、平面坐标（米）、缺口方向（单位向量，指向离开路网方向）、路名
    info = []
    for _, r in dangling.iterrows():
        nid = int(r["node_id"])
        if nid not in conn_map or nid not in node_map:
            continue
        row = conn_map[nid]
        line = row.geometry
        pt = node_map[nid]
        if int(row["from_node"]) == nid and len(line.coords) >= 2:
            neighbor = line.coords[1]
        elif len(line.coords) >= 2:
            neighbor = line.coords[-2]
        else:
            continue
        ptx, pty = fwd.transform(pt[0], pt[1])
        nx, ny = fwd.transform(neighbor[0], neighbor[1])
        dx = ptx - nx
        dy = pty - ny
        d = math.hypot(dx, dy) or 1e-9
        info.append({
            "nid": nid,
            "pt": (ptx, pty),          # 平面坐标（米）
            "u": (dx / d, dy / d),     # 缺口方向单位向量（平面）
            "name": str(row.get("road_name") or "").strip(),
        })

    cos_th = math.cos(math.radians(angle_threshold))

    ods: List[Dict] = []
    used = set()
    for i in range(len(info)):
        if len(ods) >= max_pairs:
            break
        a = info[i]
        if a["nid"] in used or not a["name"]:
            continue
        for j in range(i + 1, len(info)):
            if len(ods) >= max_pairs:
                break
            b = info[j]
            if b["nid"] in used or not b["name"]:
                continue
            # 同名直行
            if a["name"] != b["name"]:
                continue
            # 距离 < max_dist_m（隔着路口），平面内直接以米度量
            dx_ab = b["pt"][0] - a["pt"][0]
            dy_ab = b["pt"][1] - a["pt"][1]
            dab = math.hypot(dx_ab, dy_ab)
            if dab > max_dist_m:
                continue
            # 缺口方向共线：u_a 与 u_b 夹角接近 180°（dot <= -cos_th）
            dot = a["u"][0] * b["u"][0] + a["u"][1] * b["u"][1]
            if dot > -cos_th:
                continue
            # b 应位于 a 的缺口方向一侧（a->b 与 u_a 同向）
            if dab > 0 and (a["u"][0] * dx_ab + a["u"][1] * dy_ab) / dab < cos_th:
                continue

            used.add(a["nid"])
            used.add(b["nid"])
            # 缺口居中：OD 起终点分别在两端已有路内，路线穿过路口
            origin = inv.transform(a["pt"][0] - a["u"][0] * extend_m, a["pt"][1] - a["u"][1] * extend_m)
            destination = inv.transform(b["pt"][0] - b["u"][0] * extend_m, b["pt"][1] - b["u"][1] * extend_m)
            ods.append({"origin": origin, "destination": destination, "waypoints": []})
            break
    return ods

