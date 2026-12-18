"""拓扑构建与方向判定（M4）。

把 segment 线层构建为标准 link/node 拓扑：

- 节点：线段端点按坐标（round 7 位）去重建号。
- 端点吸附（联通性修复，可选）：snap_buffer_m > 0 时，把投影距离小于该值的端点合并，
  消除路径折线轻微错位造成的「假断点」。
- 长度：投影到平面坐标（默认按中心经度选 6° 带 UTM）重算，米。
- 方向：根据 dedup 阶段累积的 fwd_count / bwd_count 判定 dir（0 双向 / 1 正向 / -1 反向）。
- 路段合并（拓扑优化，可选）：merge_links=True 时，把「度 = 2 的中间节点」处两条
  同向共线的相邻段合并成一条更长 link，解决「1 segment = 1 link」的路网偏碎问题。

说明：本模块为自实现的拓扑核心逻辑，保证开箱即用。
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict
from typing import List, Optional, Set, Tuple

import geopandas as gpd
import numpy as np
import shapely
from shapely.geometry import LineString
from shapely.ops import unary_union

from .coords import spans_multiple_utm_zones, utm_epsg_for_lng
from .dedup import merge_max, merge_min, pick_primary_label

log = logging.getLogger("amap_roads")

# link 输出字段（顺序即列顺序）
LINK_COLS = ["link_id", "from_node", "to_node", "dir", "length",
             "road_name", "road_names", "source_ids",
             "action", "road_type", "tmc_status",
             "dur_min", "dur_max", "toll_min", "toll_max",
             "tdist_min", "tdist_max", "toll_road", "orient", "instruct",
             "geometry"]
NODE_COLS = ["node_id", "geometry"]


def _pick_utm_epsg(lng: float) -> int:
    """按经度选 6° 带 UTM EPSG 码（北半球），复用 coords.utm_epsg_for_lng 统一实现。"""
    return utm_epsg_for_lng(lng)


def _default_plain_crs(gdf: gpd.GeoDataFrame) -> str:
    min_lng, _, max_lng, _ = gdf.total_bounds
    if spans_multiple_utm_zones(min_lng, max_lng):
        log.warning(
            "研究范围跨 UTM 带（经度 %.4f°~%.4f°），按中心经度选带投影；"
            "跨带边缘的长度/距离存在轻微尺度误差（中国场景通常 < 0.2%%）",
            min_lng, max_lng,
        )
    return f"EPSG:{utm_epsg_for_lng((min_lng + max_lng) / 2.0)}"


def _snap_links(seg: gpd.GeoDataFrame, seg_proj: gpd.GeoDataFrame,
                snap_buffer_m: float) -> gpd.GeoDataFrame:
    """端点吸附：把投影距离 < snap_buffer_m 的端点归并到组内代表坐标。

    用 shapely.get_coordinates 一次性批量提取全部顶点坐标（避免逐 geometry 反复访问
    .coords 的 Python/C 开销），网格哈希邻域查询 + 并查集归并，最后批量重建线段。
    """
    geom_arr = np.asarray(seg_proj.geometry)
    counts = shapely.get_num_coordinates(geom_arr)  # (n_lines,) 每线顶点数
    # 过滤空几何（0 坐标）：无端点，且会让 get_coordinates 与 get_num_coordinates 错位导致越界
    keep = counts >= 2
    if not keep.all():
        seg = seg.loc[keep].reset_index(drop=True)
        seg_proj = seg_proj.loc[keep].reset_index(drop=True)
        geom_arr = np.asarray(seg_proj.geometry)
        counts = shapely.get_num_coordinates(geom_arr)

    all_coords = shapely.get_coordinates(geom_arr)  # (M, 2) 全部顶点
    n_lines = len(counts)
    n = 2 * n_lines

    ends = np.cumsum(counts)
    starts = ends - counts

    # 端点数组：pts[2i]=第 i 条线首点，pts[2i+1]=尾点
    pts = np.empty((n, 2))
    pts[0::2] = all_coords[starts]
    pts[1::2] = all_coords[ends - 1]

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 均匀网格哈希邻域查询：cell 边长 = snap_buffer_m。
    # 距离 < snap 的端点对，其 cell 下标差必在 [-1,1] 内，故只需在 3×3 邻域内做精确距离判定，
    # 将 O(n²) 全组合降为近似 O(n)。语义与原双重循环完全等价（并查集连通分量不变）。
    inv = 1.0 / snap_buffer_m
    cells = defaultdict(list)
    for i in range(n):
        cells[(math.floor(pts[i, 0] * inv), math.floor(pts[i, 1] * inv))].append(i)

    for (cx, cy), idxs in cells.items():
        # 同 cell 内两两
        for a in range(len(idxs)):
            i = idxs[a]
            xi, yi = pts[i, 0], pts[i, 1]
            for b in range(a + 1, len(idxs)):
                j = idxs[b]
                if math.hypot(xi - pts[j, 0], yi - pts[j, 1]) < snap_buffer_m:
                    union(i, j)
        # 四个「后续方向」邻域 cell（右/下/右下/左下），保证每对相邻 cell 恰好配对一次、不重复
        for dx, dy in ((0, 1), (1, -1), (1, 0), (1, 1)):
            others = cells.get((cx + dx, cy + dy))
            if not others:
                continue
            for i in idxs:
                xi, yi = pts[i, 0], pts[i, 1]
                for j in others:
                    if math.hypot(xi - pts[j, 0], yi - pts[j, 1]) < snap_buffer_m:
                        union(i, j)

    # 组代表坐标 + 吸附后端点
    rep = {}
    for i in range(n):
        rep.setdefault(find(i), pts[i])
    snapped = np.empty((n, 2))
    for i in range(n):
        snapped[i] = rep[find(i)]
    start_new = snapped[0::2]
    end_new = snapped[1::2]

    # 批量重建：新顶点 = [吸附后首点] + 原中间顶点 + [吸附后尾点]
    new_geoms = []
    for i in range(n_lines):
        s, e = int(starts[i]), int(ends[i])
        mid = all_coords[s + 1:e - 1]
        if mid.shape[0]:
            new_pts = np.vstack([start_new[i], mid, end_new[i]])
        else:
            new_pts = np.vstack([start_new[i], end_new[i]])
        new_geoms.append(LineString(new_pts))

    out = seg_proj.copy()
    out["geometry"] = new_geoms
    return out.to_crs(seg.crs)


def _judge_dir(fwd: int, bwd: int) -> Optional[int]:
    """方向判定（三态 + 未知）：正反证据齐全 → 0（双向）；仅正向 → 1；仅反向 → -1；无证据 → None（未知）。

    与旧实现的区别：旧代码把「无证据（fwd=bwd=0）」也判为 0（双向），但无证据 ≠ 双向，
    只能说明方向未知，应单独标记为 None，避免把未观测到的方向误报成「可双向通行」。
    """
    if fwd > 0 and bwd > 0:
        return 0
    if fwd > 0:
        return 1
    if bwd > 0:
        return -1
    return None


def _dir_is_unknown(v) -> bool:
    """判断 dir 值是否为「未知」（pd.NA / None / NaN）。"""
    if v is None:
        return True
    try:
        return bool(gpd.pd.isna(v))
    except (TypeError, ValueError):
        return False


def _pick_name(names: Set[str]) -> str:
    """路名汇总：频次最高优先、并列取更短/字典序更小者（冲突不再留空）。"""
    return pick_primary_label(names)


def _assign_nodes(seg: gpd.GeoDataFrame) -> Tuple[gpd.GeoDataFrame, np.ndarray, np.ndarray]:
    """基于 seg.geometry 的端点坐标（round 7 位）建节点，返回 (seg, node_ids, node_geoms)。

    空几何（0 坐标）无端点，会被剔除：否则 get_num_coordinates 对空几何返回 0，而
    get_coordinates 会跳过它，二者坐标数错位导致端点索引越界。空 seg 直接返回空结果。
    """
    if len(seg) == 0:
        return seg, np.array([], dtype=np.int64), shapely.points(np.empty((0, 2)))

    geom_arr = np.asarray(seg.geometry)
    counts = shapely.get_num_coordinates(geom_arr)
    keep = counts >= 2
    if not keep.all():
        seg = seg.loc[keep].reset_index(drop=True)
        geom_arr = np.asarray(seg.geometry)
        counts = counts[keep]
        if len(seg) == 0:
            return seg, np.array([], dtype=np.int64), shapely.points(np.empty((0, 2)))

    all_coords = shapely.get_coordinates(geom_arr)
    n_lines = len(counts)
    ends = np.cumsum(counts)
    starts = ends - counts
    all_pts = np.vstack([all_coords[starts], all_coords[ends - 1]])  # (2n, 2)
    all_keys = np.round(all_pts, 7)

    unique_keys, first_idx, inverse = np.unique(all_keys, axis=0, return_index=True, return_inverse=True)
    order = np.argsort(first_idx)  # 按首次出现顺序
    rank = np.empty(len(unique_keys), dtype=np.int64)
    rank[order] = np.arange(len(unique_keys))
    node_id = rank[inverse] + 1  # node_id 从 1 开始

    seg = seg.copy()
    seg["from_node"] = node_id[:n_lines].tolist()
    seg["to_node"] = node_id[n_lines:].tolist()
    node_geoms = shapely.points(unique_keys[order])
    node_ids = np.arange(1, len(unique_keys) + 1)
    return seg, node_ids, node_geoms


def _apply_dir(seg: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """按 fwd_count / bwd_count 归一化 dir 列（0/1/-1，证据不足为 None）。

    用可空 Int64（pd.NA 表示「未知」）：GeoJSON 序列化为整数 + null，Shapefile 由导出层
    把 NA 转成哨兵 -99。相比 object dtype，避免 GeoJSON 把整数写成字符串；相比 float64，
    避免把 1 写成 1.0。
    """
    seg = seg.copy()
    seg["dir"] = gpd.pd.Series(
        [_judge_dir(int(f or 0), int(b or 0))
         for f, b in zip(seg.get("fwd_count", [0] * len(seg)),
                         seg.get("bwd_count", [0] * len(seg)))],
        dtype="Int64",
    )
    return seg


def _dir_away(geom, is_from: bool) -> Optional[Tuple[float, float]]:
    """返回线段在指定端点处「离开该端点」的切线方向（投影坐标下用于夹角判定）。"""
    coords = geom.coords
    if len(coords) < 2:
        return None
    if is_from:
        return (coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
    return (coords[-2][0] - coords[-1][0], coords[-2][1] - coords[-1][1])


def _concat_coords(ci: List[Tuple], cj: List[Tuple],
                   i_at_from: bool, j_at_from: bool) -> List[Tuple]:
    """把两条共享端点（node）的线段坐标拼接成一条，保留 node 一次（避免几何捷径）。

    4 种端点组合分别处理，拼接结果恒为「i 的远端 → node → j 的远端」。
    """
    if not i_at_from and j_at_from:      # i: ->node, j: node->
        return ci[:-1] + cj
    if i_at_from and not j_at_from:      # i: node->, j: ->node
        return cj[:-1] + ci
    if i_at_from and j_at_from:          # i: node->, j: node->
        return ci[::-1] + cj[1:]
    # 都是 to：i: ->node, j: ->node
    return ci[:-1] + cj[::-1]


def _union_csv(a, b) -> Set[str]:
    """合并两个逗号分隔字符串字段为去重集合（忽略空串）。"""
    out: Set[str] = set()
    for v in (a, b):
        if v:
            for x in str(v).split(","):
                x = x.strip()
                if x:
                    out.add(x)
    return out


def _fold(fn, seg: gpd.GeoDataFrame, idxs, col: str):
    """对 idxs 行的指定列逐次用 fn（merge_min/merge_max）折叠，忽略 None/NaN。"""
    acc = None
    for i in idxs:
        acc = fn(acc, seg[col].iloc[i])
    return acc


def _can_merge(seg: gpd.GeoDataFrame, seg_proj: gpd.GeoDataFrame,
               i: int, j: int, i_at_from: bool, j_at_from: bool,
               cos_th: float, accu_l_threshold: Optional[float]) -> bool:
    """判断 link i 与 link j 在共享节点处是否可合并。"""
    # 方向兼容：任一方方向未知(pd.NA/None)视为兼容；否则 dir 相同或至少一方为双向(0)
    di = seg["dir"].iloc[i]
    dj = seg["dir"].iloc[j]
    if not _dir_is_unknown(di) and not _dir_is_unknown(dj):
        di, dj = int(di), int(dj)
        if di != 0 and dj != 0 and di != dj:
            return False
    # 累计长度上限
    if accu_l_threshold is not None:
        if float(seg["length"].iloc[i]) + float(seg["length"].iloc[j]) > accu_l_threshold:
            return False
    # 夹角：两条 link 在节点处「离开方向」夹角应接近 180°（即同一直路贯穿）
    ui = _dir_away(seg_proj.geometry.iloc[i], i_at_from)
    uj = _dir_away(seg_proj.geometry.iloc[j], j_at_from)
    if ui is None or uj is None:
        return False
    dot = ui[0] * uj[0] + ui[1] * uj[1]
    norm = math.hypot(*ui) * math.hypot(*uj)
    if norm == 0:
        return False
    return dot / norm <= -cos_th  # 夹角 >= 180° - angle_threshold


def _merge_pair(seg: gpd.GeoDataFrame, seg_proj: gpd.GeoDataFrame,
                i: int, j: int, i_at_from: bool, j_at_from: bool):
    """合并 link i、j，返回 (row_dict, proj_geometry)。"""
    ci = list(seg.geometry.iloc[i].coords)
    cj = list(seg.geometry.iloc[j].coords)
    coords = _concat_coords(ci, cj, i_at_from, j_at_from)

    pci = list(seg_proj.geometry.iloc[i].coords)
    pcj = list(seg_proj.geometry.iloc[j].coords)
    pcoords = _concat_coords(pci, pcj, i_at_from, j_at_from)

    rn = _union_csv(seg["road_names"].iloc[i], seg["road_names"].iloc[j])
    src = _union_csv(seg["source_ids"].iloc[i], seg["source_ids"].iloc[j])
    fwd = int(seg["fwd_count"].iloc[i] or 0) + int(seg["fwd_count"].iloc[j] or 0)
    bwd = int(seg["bwd_count"].iloc[i] or 0) + int(seg["bwd_count"].iloc[j] or 0)
    length = float(seg["length"].iloc[i]) + float(seg["length"].iloc[j])

    action = pick_primary_label([str(seg["action"].iloc[i] or ""), str(seg["action"].iloc[j] or "")])
    road_type = pick_primary_label([str(seg["road_type"].iloc[i] or ""), str(seg["road_type"].iloc[j] or "")])
    tmc_status = pick_primary_label([str(seg["tmc_status"].iloc[i] or ""), str(seg["tmc_status"].iloc[j] or "")])
    dur_min = merge_min(seg["dur_min"].iloc[i], seg["dur_min"].iloc[j])
    dur_max = merge_max(seg["dur_max"].iloc[i], seg["dur_max"].iloc[j])
    toll_min = merge_min(seg["toll_min"].iloc[i], seg["toll_min"].iloc[j])
    toll_max = merge_max(seg["toll_max"].iloc[i], seg["toll_max"].iloc[j])
    tdist_min = merge_min(seg["tdist_min"].iloc[i], seg["tdist_min"].iloc[j])
    tdist_max = merge_max(seg["tdist_max"].iloc[i], seg["tdist_max"].iloc[j])
    toll_road = pick_primary_label([str(seg["toll_road"].iloc[i] or ""), str(seg["toll_road"].iloc[j] or "")])
    orient = pick_primary_label([str(seg["orient"].iloc[i] or ""), str(seg["orient"].iloc[j] or "")])
    instruct = pick_primary_label([str(seg["instruct"].iloc[i] or ""), str(seg["instruct"].iloc[j] or "")])

    row = {
        "geometry": LineString(coords),
        "length": length,
        "road_name": _pick_name(rn),
        "road_names": ",".join(sorted(rn)),
        "source_ids": ",".join(sorted(src)),
        "action": action,
        "road_type": road_type,
        "tmc_status": tmc_status,
        "dur_min": dur_min,
        "dur_max": dur_max,
        "toll_min": toll_min,
        "toll_max": toll_max,
        "tdist_min": tdist_min,
        "tdist_max": tdist_max,
        "toll_road": toll_road,
        "orient": orient,
        "instruct": instruct,
        "fwd_count": fwd,
        "bwd_count": bwd,
    }
    return row, LineString(pcoords)


def _merge_collinear_links(seg: gpd.GeoDataFrame, seg_proj: gpd.GeoDataFrame,
                           angle_threshold: float,
                           accu_l_threshold: Optional[float]) -> gpd.GeoDataFrame:
    """合并同向共线的相邻 link（度=2 中间节点处的直线延伸段）。

    迭代执行直至收敛（处理 A-B-C 链式合并）。返回合并后的 seg（4326 坐标）；
    from_node / to_node / dir 被移除，由调用方重新 assign_nodes + apply_dir。
    """
    seg = seg.reset_index(drop=True)
    seg_proj = seg_proj.reset_index(drop=True)
    if len(seg) < 2 or angle_threshold is None or angle_threshold <= 0:
        return seg

    cos_th = math.cos(math.radians(angle_threshold))

    while True:
        seg = seg.reset_index(drop=True)
        seg_proj = seg_proj.reset_index(drop=True)
        n = len(seg)
        if n < 2:
            break

        # 合并后 from_node/to_node/dir 已失效，每轮迭代重算
        seg, _, _ = _assign_nodes(seg)
        seg = _apply_dir(seg)

        # 邻接表：node -> 相连 link 的行号
        adj = defaultdict(list)
        for i in range(n):
            adj[int(seg["from_node"].iloc[i])].append(i)
            adj[int(seg["to_node"].iloc[i])].append(i)

        # 候选合并对（度=2 节点 + 角度/长度/方向 判定）
        candidates = []
        for node_id, idxs in adj.items():
            if len(idxs) != 2:
                continue
            i, j = idxs[0], idxs[1]
            i_at_from = int(seg["from_node"].iloc[i]) == node_id
            j_at_from = int(seg["from_node"].iloc[j]) == node_id
            if _can_merge(seg, seg_proj, i, j, i_at_from, j_at_from, cos_th, accu_l_threshold):
                candidates.append((i, j, i_at_from, j_at_from))

        if not candidates:
            break

        # 贪心去重：每个 link 一轮最多参与一次合并
        used = set()
        merged_pairs = []
        for (i, j, i_at_from, j_at_from) in candidates:
            if i in used or j in used:
                continue
            used.add(i)
            used.add(j)
            merged_pairs.append((i, j, i_at_from, j_at_from))

        # 执行合并
        merged_rows = []
        merged_proj_rows = []
        merged_indices = set()
        for (i, j, i_at_from, j_at_from) in merged_pairs:
            row, gproj = _merge_pair(seg, seg_proj, i, j, i_at_from, j_at_from)
            merged_rows.append(row)
            merged_proj_rows.append(gproj)
            merged_indices.add(i)
            merged_indices.add(j)

        keep = [k for k in range(n) if k not in merged_indices]
        seg = gpd.pd.concat(
            [seg.iloc[keep], gpd.GeoDataFrame(merged_rows, crs=seg.crs)], ignore_index=True
        )
        seg_proj = gpd.pd.concat(
            [seg_proj.iloc[keep], gpd.GeoDataFrame({"geometry": merged_proj_rows}, crs=seg_proj.crs)],
            ignore_index=True,
        )

    # 合并结束后 from_node/to_node/dir 已失效，交由调用方重算
    for col in ("from_node", "to_node", "dir"):
        if col in seg.columns:
            seg = seg.drop(columns=[col])
    return seg


def _merge_duplicate_links(seg: gpd.GeoDataFrame, seg_proj: gpd.GeoDataFrame):
    """合并连接相同两个节点的重复/双向 link（ignore_dir）。

    当多条 link 共享同一对 (from_node, to_node)（无序）且几何落在同一条线上（并集仍为单条
    LineString，即重叠而非分叉）时，视为同一条路被多次采样产生的重复/双向 link，合并成一条：
    fwd/bwd 计数相加（dir 由 _apply_dir 重新判定，反向经过会自动归并为双向 0）、路名/来源取并集、
    长度取投影并集长度。

    返回 (seg, seg_proj)，from_node/to_node/dir 已失效，由调用方重新 assign_nodes + apply_dir。
    环路（from==to）的自环单独成组，不在本函数合并（交由几何清洗处理退化环）。
    """
    if len(seg) < 2:
        return seg, seg_proj

    seg = seg.reset_index(drop=True)
    seg_proj = seg_proj.reset_index(drop=True)

    # 无序 (from, to) 分组
    groups: dict = {}
    for i in range(len(seg)):
        a = int(seg["from_node"].iloc[i])
        b = int(seg["to_node"].iloc[i])
        key = (min(a, b), max(a, b))
        groups.setdefault(key, []).append(i)

    merged_indices: set = set()
    new_rows = []
    new_proj_rows = []
    for key, idxs in groups.items():
        if len(idxs) < 2:
            continue
        geoms = [seg.geometry.iloc[i] for i in idxs]
        merged = unary_union(geoms)
        if merged.geom_type != "LineString" or merged.is_empty:
            # 并集出现分叉（同对节点间存在不同路线）或退化为空几何（零长线被 union 成空），不合并
            continue
        proj_merged = unary_union([seg_proj.geometry.iloc[i] for i in idxs])
        if proj_merged.geom_type != "LineString" or proj_merged.is_empty:
            continue

        fwd = sum(int(seg["fwd_count"].iloc[i] or 0) for i in idxs)
        bwd = sum(int(seg["bwd_count"].iloc[i] or 0) for i in idxs)
        rn: Set[str] = set()
        src: Set[str] = set()
        for i in idxs:
            rn |= _union_csv(seg["road_names"].iloc[i], "")
            src |= _union_csv(seg["source_ids"].iloc[i], "")

        action = pick_primary_label([str(seg["action"].iloc[i] or "") for i in idxs])
        road_type = pick_primary_label([str(seg["road_type"].iloc[i] or "") for i in idxs])
        tmc_status = pick_primary_label([str(seg["tmc_status"].iloc[i] or "") for i in idxs])
        dur_min = _fold(merge_min, seg, idxs, "dur_min")
        dur_max = _fold(merge_max, seg, idxs, "dur_max")
        toll_min = _fold(merge_min, seg, idxs, "toll_min")
        toll_max = _fold(merge_max, seg, idxs, "toll_max")
        tdist_min = _fold(merge_min, seg, idxs, "tdist_min")
        tdist_max = _fold(merge_max, seg, idxs, "tdist_max")
        toll_road = pick_primary_label([str(seg["toll_road"].iloc[i] or "") for i in idxs])
        orient = pick_primary_label([str(seg["orient"].iloc[i] or "") for i in idxs])
        instruct = pick_primary_label([str(seg["instruct"].iloc[i] or "") for i in idxs])

        new_rows.append({
            "geometry": merged,
            "length": float(proj_merged.length),
            "road_name": _pick_name(rn),
            "road_names": ",".join(sorted(rn)),
            "source_ids": ",".join(sorted(src)),
            "action": action,
            "road_type": road_type,
            "tmc_status": tmc_status,
            "dur_min": dur_min,
            "dur_max": dur_max,
            "toll_min": toll_min,
            "toll_max": toll_max,
            "tdist_min": tdist_min,
            "tdist_max": tdist_max,
            "toll_road": toll_road,
            "orient": orient,
            "instruct": instruct,
            "fwd_count": fwd,
            "bwd_count": bwd,
        })
        new_proj_rows.append(proj_merged)
        merged_indices.update(idxs)

    if not merged_indices:
        return seg, seg_proj

    keep = [k for k in range(len(seg)) if k not in merged_indices]
    seg = gpd.pd.concat(
        [seg.iloc[keep], gpd.GeoDataFrame(new_rows, crs=seg.crs)], ignore_index=True
    )
    seg_proj = gpd.pd.concat(
        [seg_proj.iloc[keep], gpd.GeoDataFrame({"geometry": new_proj_rows}, crs=seg_proj.crs)],
        ignore_index=True,
    )
    # from_node/to_node/dir 已失效，交由调用方重算
    for col in ("from_node", "to_node", "dir"):
        if col in seg.columns:
            seg = seg.drop(columns=[col])
    return seg, seg_proj


def build_topo(
    segment_gdf: gpd.GeoDataFrame,
    plain_crs: Optional[str] = None,
    snap_buffer_m: float = 0.0,
    merge_links: bool = False,
    merge_angle_threshold: float = 40.0,
    merge_accu_length: Optional[float] = None,
    merge_double_links: bool = False,
) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """segment → (link_gdf, node_gdf)。

    - merge_links：是否启用同向共线路段合并（拓扑优化，解决 link==segment 偏碎问题）。
    - merge_angle_threshold：合并夹角阈值（度），相邻段偏离共线小于该值视为同路。
    - merge_accu_length：合并累计长度上限（米），None 表示不限制。
    - merge_double_links：是否合并连接相同两个节点的重复/双向 link。
    """
    seg = segment_gdf.copy()
    # 入口过滤：剔除空几何 / 非 LineString 几何（退化几何无端点，无法建节点；零长线会在
    # 后续 unary_union 中被转成 LINESTRING EMPTY，导致端点索引越界）。
    geom = seg.geometry
    seg = seg[~geom.is_empty & (geom.geom_type == "LineString")]
    seg = seg.reset_index(drop=True)
    if len(seg) == 0:
        return (gpd.GeoDataFrame(columns=LINK_COLS, crs=segment_gdf.crs),
                gpd.GeoDataFrame(columns=NODE_COLS, crs=segment_gdf.crs))

    if plain_crs is None:
        plain_crs = _default_plain_crs(seg)

    seg_proj = seg.to_crs(plain_crs)

    # 零长段过滤（投影后按米精确判定长度）
    nonzero = seg_proj.geometry.length >= 1e-9
    if not nonzero.all():
        seg = seg.loc[nonzero].reset_index(drop=True)
        seg_proj = seg_proj.loc[nonzero].reset_index(drop=True)
        if len(seg) == 0:
            return (gpd.GeoDataFrame(columns=LINK_COLS, crs=segment_gdf.crs),
                    gpd.GeoDataFrame(columns=NODE_COLS, crs=segment_gdf.crs))

    # 联通性修复（可选）
    if snap_buffer_m and snap_buffer_m > 0:
        seg = _snap_links(seg, seg_proj, snap_buffer_m)
        seg_proj = seg.to_crs(plain_crs)

    # 长度（投影，米）
    seg["length"] = seg_proj.geometry.length

    # 补全属性列（缺失补空）
    for col in ("road_name", "road_names", "source_ids", "action", "road_type", "tmc_status",
                "toll_road", "orient", "instruct"):
        if col not in seg.columns:
            seg[col] = ""
    for col in ("fwd_count", "bwd_count"):
        if col not in seg.columns:
            seg[col] = 0
    for col in ("dur_min", "dur_max", "toll_min", "toll_max", "tdist_min", "tdist_max"):
        if col not in seg.columns:
            seg[col] = None

    # 建节点 + 方向判定
    seg, node_ids, node_geoms = _assign_nodes(seg)
    seg = _apply_dir(seg)

    # 重复/双向 link 合并（可选）
    if merge_double_links and len(seg) >= 2:
        merged, merged_proj = _merge_duplicate_links(seg, seg_proj)
        if len(merged) < len(seg):
            seg, seg_proj = merged, merged_proj
            seg, node_ids, node_geoms = _assign_nodes(seg)
            seg = _apply_dir(seg)

    # 路段合并（拓扑优化，可选）
    if merge_links and merge_angle_threshold and merge_angle_threshold > 0 and len(seg) >= 2:
        merged = _merge_collinear_links(seg, seg_proj, merge_angle_threshold, merge_accu_length)
        if len(merged) < len(seg):
            seg = merged
            seg, node_ids, node_geoms = _assign_nodes(seg)
            seg = _apply_dir(seg)

    seg = seg.reset_index(drop=True)
    seg["link_id"] = seg.index + 1

    link_gdf = seg[LINK_COLS].copy()
    node_gdf = gpd.GeoDataFrame({"node_id": node_ids}, geometry=node_geoms, crs=seg.crs)[NODE_COLS].copy()
    return link_gdf, node_gdf
