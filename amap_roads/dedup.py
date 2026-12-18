"""几何去重与交点切分（M3）。

把原始步骤折线：裁剪到范围 → 几何并集（共线重叠合并、交点处切分）→ 提取 segment，
并对每个 segment 汇总路名、来源编号与「正向/反向经过次数」方向证据。

增量模式（补采）：`dedup_incremental` 只对新步骤做几何合并、与上一轮的已合并几何
（`prev_merged`）并集切分，属性按「继承旧 segment + 合并新步骤」两路回填，避免补采后
全量重跑 unary_union。几何上等价于全量（裁剪满足 clip∩(A∪B)=(clip∩A)∪(clip∩B)，
并集满足 unary_union(A∪B)=unary_union(unary_union(A), B)）；属性上 fwd/bwd 计数、
路名/来源集合的语义与全量一致（方向用投影顺序做朝向校正）。

注意：先保存原始步骤再做几何并集；length_m 为经纬度近似值，精确长度在 topo 阶段用投影重算。
"""
from __future__ import annotations

import hashlib
import logging
import math
import time
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple

import geopandas as gpd
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from .parse import RawStep

log = logging.getLogger("amap_roads")

_EMPTY_COLS = ["segment_id", "geometry", "length_m",
               "road_name", "road_names", "source_ids",
               "action", "road_type", "tmc_status",
               "dur_min", "dur_max", "toll_min", "toll_max",
               "tdist_min", "tdist_max", "toll_road", "orient", "instruct",
               "fwd_count", "bwd_count"]

_GRID = 1e-8  # 数值精度网格（度），约毫米量级：规范化正反重复输入与浮点噪声


def _snap_to_grid(line: LineString) -> LineString:
    """把 LineString 坐标量化到 1e-8 度网格，并移除相邻重复点。

    作用：在做 unary_union 前统一输入精度，避免「正反顺序不同的重复输入」与浮点运算噪声
    造成的极近重复线无法正确合并（统一到 1e-8 度数值精度网格）。
    退化（量化后 < 2 点）返回空 LineString，由上游过滤。
    """
    if line.is_empty:
        return line
    out = []
    for c in line.coords:
        gx, gy = round(c[0], 8), round(c[1], 8)
        p = (gx, gy) if len(c) == 2 else (gx, gy, c[2])
        if not out or (p[0], p[1]) != (out[-1][0], out[-1][1]):
            out.append(p)
    if len(out) < 2:
        return LineString([])
    return LineString(out)


def _as_lines(inter) -> List[LineString]:
    """把线/多边形 intersection 结果规范化为 LineString 列表（展开 multi-part）。

    线被凹/多部分边界裁剪时会切出多个不相连片段，intersection 返回 MultiLineString；
    这里统一展开为单段列表，供 _snap_to_grid 逐段量化。点/几何集合等无长度结果返回 []。
    """
    if inter is None or inter.is_empty:
        return []
    if inter.geom_type == "LineString":
        return [inter]
    if inter.geom_type == "MultiLineString":
        return [g for g in inter.geoms if isinstance(g, LineString)]
    return []


def pick_primary_label(labels) -> str:
    """从标签集合/计数中选主标签：频次最高优先；并列取更短、再取字典序更小者；空值忽略。

    - 接受 dict/Counter（标签→频次）或可迭代的标签（频次均视为 1）。
    - 全部为空时返回 ""。

    用于路名与离散属性（action/road_type/tmc_status）的「冲突不再留空」汇总：
    路名冲突时保留最有把握的主名（而非直接置空），road_names 仍保留全集。
    """
    if hasattr(labels, "items"):
        counts = {k: v for k, v in labels.items() if k}
    else:
        counts = {}
        for n in labels or []:
            if n:
                counts[n] = counts.get(n, 0) + 1
    if not counts:
        return ""
    # 频次降序、长度升序、字典序升序
    return sorted(counts.items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]


def num_or_none(v):
    """把可能为 None/NaN/字符串 的值安全转为 float；缺失/非法/NaN 返回 None。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f):
        return None
    return f


def num_minmax(values):
    """忽略 None/NaN 后返回 (min, max)；全缺失返回 (None, None)。"""
    xs = [f for f in (num_or_none(v) for v in values) if f is not None]
    if not xs:
        return None, None
    return min(xs), max(xs)


def merge_min(a, b):
    """合并两个数值（忽略 None/NaN），用于拓扑合并时的 min 字段。"""
    a, b = num_or_none(a), num_or_none(b)
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def merge_max(a, b):
    """合并两个数值（忽略 None/NaN），用于拓扑合并时的 max 字段。"""
    a, b = num_or_none(a), num_or_none(b)
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _empty_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(columns=_EMPTY_COLS, crs="EPSG:4326")


def dedup_fingerprint(raw_steps: List[RawStep], clip_polygon: Optional[Polygon]) -> str:
    """生成去重结果的稳定指纹（对步骤顺序不敏感，含裁剪范围）。

    去重切分是集合操作（unary_union 与步骤顺序无关），故指纹对每个步骤独立 hash 后
    排序再聚合；坐标 round 到 6 位保证跨运行稳定。clip 参与指纹，保证裁剪范围变化时
    缓存失效。
    """
    h = hashlib.md5()
    step_hashes = []
    for st in raw_steps:
        sh = hashlib.md5()
        for (x, y) in st.polyline:
            sh.update(f"{x:.6f},{y:.6f};".encode("utf-8"))
        sh.update((st.road_name or "").encode("utf-8"))
        sh.update((st.source_id or "").encode("utf-8"))
        step_hashes.append(sh.hexdigest())
    for s in sorted(step_hashes):
        h.update(s.encode("utf-8"))
    if clip_polygon is not None:
        h.update(clip_polygon.wkb_hex.encode("utf-8"))
    return h.hexdigest()


def _clip_steps(raw_steps: List[RawStep], clip_polygon: Optional[Polygon]) -> List[Tuple[LineString, RawStep]]:
    """原始步骤 → (裁剪后 LineString, step)，跳过空/非法/量化后退化几何。

    裁剪后对线做 1e-8 度精度网格化，规范化正反重复输入与浮点噪声（见 _snap_to_grid）。
    """
    lines: List[Tuple[LineString, RawStep]] = []
    for step in raw_steps:
        line = LineString(step.polyline)
        if not line.is_valid or line.is_empty:
            continue
        if clip_polygon is not None:
            clipped = line.intersection(clip_polygon)
        else:
            clipped = line
        for piece in _as_lines(clipped):
            snapped = _snap_to_grid(piece)
            if not snapped.is_empty and snapped.length >= 1e-9:
                lines.append((snapped, step))
    return lines


def _extract_segments(merged) -> List[LineString]:
    """把 unary_union 结果拆成非空、非零长的 LineString 列表。

    空几何（LINESTRING EMPTY）与零长线（length ≈ 0）无端点，无法建节点，且零长线会在
    后续 unary_union 中被转成空几何、进而导致端点索引越界，故在源头一并剔除。
    """
    if merged is None:
        return []
    if merged.geom_type == "LineString":
        return [merged] if (not merged.is_empty and merged.length >= 1e-9) else []
    if merged.geom_type == "MultiLineString":
        return [g for g in merged.geoms
                if isinstance(g, LineString) and not g.is_empty and g.length >= 1e-9]
    return []


def _backfill(lines: List[Tuple[LineString, RawStep]], seg_geoms: List[LineString]) -> List[dict]:
    """逐 segment 用 STRtree 空间索引回填属性与方向证据（等价于 O(N×M) 双重循环）。

    方向证据按「请求指纹」归一化：同一请求（strategy=32 返回的多候选路径）在重叠段上
    只计一次正向/反向证据，避免 fwd/bwd 被候选路径数量虚增。
    """
    line_geoms = [g for g, _ in lines]
    tree = STRtree(line_geoms)
    records: List[dict] = []
    for i, seg in enumerate(seg_geoms):
        road_names: Counter = Counter()
        source_ids: Set[str] = set()
        actions: Counter = Counter()
        road_types: Counter = Counter()
        tmc_statuses: Counter = Counter()
        durations: List[float] = []
        tolls: List[float] = []
        toll_dists: List[float] = []
        toll_roads: Counter = Counter()
        orientations: Counter = Counter()
        instructions: Counter = Counter()
        fwd_fps: Set[str] = set()
        bwd_fps: Set[str] = set()
        p_start = Point(seg.coords[0])
        p_end = Point(seg.coords[-1])
        for j in tree.query(seg):
            line, step = lines[j]
            inter = seg.intersection(line)
            if inter.is_empty or inter.length < 1e-9:
                continue
            if step.road_name:
                road_names[step.road_name] += 1
            if step.action:
                actions[step.action] += 1
            if step.road_type:
                road_types[step.road_type] += 1
            if step.tmc_status:
                tmc_statuses[step.tmc_status] += 1
            if step.duration is not None:
                durations.append(step.duration)
            if step.tolls is not None:
                tolls.append(step.tolls)
            if step.toll_distance is not None:
                toll_dists.append(step.toll_distance)
            if step.toll_road:
                toll_roads[step.toll_road] += 1
            if step.orientation:
                orientations[step.orientation] += 1
            if step.instruction:
                instructions[step.instruction] += 1
            source_ids.add(step.source_id)
            try:
                s_pos = line.project(p_start)
                e_pos = line.project(p_end)
            except Exception:
                continue
            if abs(e_pos - s_pos) < 1e-9:
                continue
            fp = step.source_id.split(":")[0]
            if e_pos > s_pos:
                fwd_fps.add(fp)
            else:
                bwd_fps.add(fp)

        dur_min, dur_max = num_minmax(durations)
        toll_min, toll_max = num_minmax(tolls)
        tdist_min, tdist_max = num_minmax(toll_dists)
        records.append({
            "segment_id": i + 1,
            "geometry": seg,
            "length_m": seg.length * 111000.0,  # 经纬度近似，精确值见 topo 的 length
            "road_name": pick_primary_label(road_names),
            "road_names": ",".join(sorted(road_names)),
            "source_ids": ",".join(sorted(source_ids)),
            "action": pick_primary_label(actions),
            "road_type": pick_primary_label(road_types),
            "tmc_status": pick_primary_label(tmc_statuses),
            "dur_min": dur_min,
            "dur_max": dur_max,
            "toll_min": toll_min,
            "toll_max": toll_max,
            "tdist_min": tdist_min,
            "tdist_max": tdist_max,
            "toll_road": pick_primary_label(toll_roads),
            "orient": pick_primary_label(orientations),
            "instruct": pick_primary_label(instructions),
            "fwd_count": len(fwd_fps),
            "bwd_count": len(bwd_fps),
        })
    return records


def _transfer_counts(old_line: LineString, seg: LineString, fwd: int, bwd: int) -> Tuple[int, int]:
    """把旧 segment 的 fwd/bwd 计数迁移到新 segment，按朝向校正。

    旧 segment 的 fwd/bwd 是相对其自身几何方向累积的；新 segment（合并/切分后）几何方向
    可能与旧 segment 相反，用「新 segment 两端点在旧线上的投影顺序」判断是否反向：
    投影递增 → 同向，计数原样；递减 → 反向，交换 fwd/bwd。
    """
    try:
        s = old_line.project(Point(seg.coords[0]))
        e = old_line.project(Point(seg.coords[-1]))
    except Exception:
        return fwd, bwd
    if e >= s:
        return fwd, bwd
    return bwd, fwd


def _backfill_incremental(prev_gdf: gpd.GeoDataFrame,
                          new_lines: List[Tuple[LineString, RawStep]],
                          seg_geoms: List[LineString]) -> List[dict]:
    """增量回填：继承旧 segment 属性（路名/来源/方向计数/离散属性）+ 合并新步骤证据。

    旧 segment 的 fwd/bwd 已是「按请求指纹归一化」后的计数，直接累加；新步骤方向证据
    同样按指纹归一化（补采 OD 与基础 OD 的请求指纹天然不同，跨轮不会碰撞）。
    旧主标签（road_name/action/road_type/tmc_status）额外计一票，保持其在增量合并中的优先地位。
    """
    prev_geoms = list(prev_gdf.geometry)
    prev_tree = STRtree(prev_geoms)
    new_geoms = [g for g, _ in new_lines]
    new_tree = STRtree(new_geoms)

    records: List[dict] = []
    for i, seg in enumerate(seg_geoms):
        road_names: Counter = Counter()
        source_ids: Set[str] = set()
        actions: Counter = Counter()
        road_types: Counter = Counter()
        tmc_statuses: Counter = Counter()
        durations: List[float] = []
        tolls: List[float] = []
        toll_dists: List[float] = []
        toll_roads: Counter = Counter()
        orientations: Counter = Counter()
        instructions: Counter = Counter()
        fwd = bwd = 0
        new_fwd_fps: Set[str] = set()
        new_bwd_fps: Set[str] = set()
        p_start = Point(seg.coords[0])
        p_end = Point(seg.coords[-1])

        # 1) 继承旧 segment 属性（STRtree 找重叠旧段）
        for j in prev_tree.query(seg):
            old = prev_gdf.iloc[j]
            inter = seg.intersection(old.geometry)
            if inter.is_empty or inter.length < 1e-9:
                continue
            for n in str(old.get("road_names") or "").split(","):
                if n.strip():
                    road_names[n.strip()] += 1
            for col, cnt in (("road_name", road_names), ("action", actions),
                             ("road_type", road_types), ("tmc_status", tmc_statuses)):
                v = str(old.get(col) or "").strip()
                if v:
                    cnt[v] += 1
            # 旧 segment 的 min/max 各自作为「范围端点」并入待聚合列表，
            # 与新步骤值一起再取 min/max，语义等价于全量重跑
            for col, lst in (("dur_min", durations), ("dur_max", durations),
                             ("toll_min", tolls), ("toll_max", tolls),
                             ("tdist_min", toll_dists), ("tdist_max", toll_dists)):
                v = num_or_none(old.get(col))
                if v is not None:
                    lst.append(v)
            for col, cnt in (("toll_road", toll_roads), ("orient", orientations),
                             ("instruct", instructions)):
                v = str(old.get(col) or "").strip()
                if v:
                    cnt[v] += 1
            for s in str(old.get("source_ids") or "").split(","):
                if s.strip():
                    source_ids.add(s.strip())
            of, ob = _transfer_counts(old.geometry, seg,
                                      int(old.get("fwd_count") or 0),
                                      int(old.get("bwd_count") or 0))
            fwd += of
            bwd += ob

        # 2) 合并新步骤证据（与全量回填同语义）
        for j in new_tree.query(seg):
            line, step = new_lines[j]
            inter = seg.intersection(line)
            if inter.is_empty or inter.length < 1e-9:
                continue
            if step.road_name:
                road_names[step.road_name] += 1
            if step.action:
                actions[step.action] += 1
            if step.road_type:
                road_types[step.road_type] += 1
            if step.tmc_status:
                tmc_statuses[step.tmc_status] += 1
            if step.duration is not None:
                durations.append(step.duration)
            if step.tolls is not None:
                tolls.append(step.tolls)
            if step.toll_distance is not None:
                toll_dists.append(step.toll_distance)
            if step.toll_road:
                toll_roads[step.toll_road] += 1
            if step.orientation:
                orientations[step.orientation] += 1
            if step.instruction:
                instructions[step.instruction] += 1
            source_ids.add(step.source_id)
            try:
                s_pos = line.project(p_start)
                e_pos = line.project(p_end)
            except Exception:
                continue
            if abs(e_pos - s_pos) < 1e-9:
                continue
            fp = step.source_id.split(":")[0]
            if e_pos > s_pos:
                new_fwd_fps.add(fp)
            else:
                new_bwd_fps.add(fp)

        dur_min, dur_max = num_minmax(durations)
        toll_min, toll_max = num_minmax(tolls)
        tdist_min, tdist_max = num_minmax(toll_dists)
        records.append({
            "segment_id": i + 1,
            "geometry": seg,
            "length_m": seg.length * 111000.0,
            "road_name": pick_primary_label(road_names),
            "road_names": ",".join(sorted(road_names)),
            "source_ids": ",".join(sorted(source_ids)),
            "action": pick_primary_label(actions),
            "road_type": pick_primary_label(road_types),
            "tmc_status": pick_primary_label(tmc_statuses),
            "dur_min": dur_min,
            "dur_max": dur_max,
            "toll_min": toll_min,
            "toll_max": toll_max,
            "tdist_min": tdist_min,
            "tdist_max": tdist_max,
            "toll_road": pick_primary_label(toll_roads),
            "orient": pick_primary_label(orientations),
            "instruct": pick_primary_label(instructions),
            "fwd_count": fwd + len(new_fwd_fps),
            "bwd_count": bwd + len(new_bwd_fps),
        })
    return records


def _build_blocks(bounds, chunk_m):
    """按 chunk_m 米把范围 bbox 切成经纬度规则网格块（不重叠、无缝隙）。

    块为经纬度空间的笛卡尔矩形，相邻块共享边坐标精确一致（硬切后相邻块端点精确重合，
    进 topo 后 round(7) 自然重连）。经度方向用中心纬度 cos 修正，使块宽近似 chunk_m 米。
    块大小仅用于控制单块 unary_union/属性回填的规模，无需精确到米，故不引入投影弯曲误差。
    """
    minx, miny, maxx, maxy = bounds
    center_lat = (miny + maxy) / 2.0
    deg_per_m_lat = 1.0 / 111000.0
    deg_per_m_lng = deg_per_m_lat / math.cos(math.radians(center_lat))
    dx = chunk_m * deg_per_m_lng
    dy = chunk_m * deg_per_m_lat
    nx = max(1, int(math.ceil((maxx - minx) / dx))) if maxx > minx else 1
    ny = max(1, int(math.ceil((maxy - miny) / dy))) if maxy > miny else 1
    blocks = []
    for i in range(ny):
        for j in range(nx):
            x0 = minx + j * dx
            y0 = miny + i * dy
            x1 = min(x0 + dx, maxx)
            y1 = min(y0 + dy, maxy)
            blocks.append(Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]))
    return blocks


def _assign_lines_to_blocks(lines, blocks):
    """把每条 (line, step) 按块硬切，分配到覆盖它的块；返回 {block_idx: [(line, step)]}。

    用 STRtree 空间索引按线的 bbox 找候选块（每条线通常只覆盖 1~4 块），再逐一 intersection，
    避免 O(N×M) 全量遍历。切分后的子段再次量化到 1e-8 度网格并过滤退化。
    """
    assigned: Dict[int, List[Tuple[LineString, RawStep]]] = {}
    tree = STRtree(blocks)
    for line, step in lines:
        for bid in tree.query(line):
            inter = line.intersection(blocks[bid])
            for p in _as_lines(inter):
                snapped = _snap_to_grid(p)
                if not snapped.is_empty and snapped.length >= 1e-9:
                    assigned.setdefault(bid, []).append((snapped, step))
    return assigned


class DedupEngine:
    """分块去重引擎：保留每块原始裁剪线，支持全量与「受影响块」增量重算。

    - 分块控制单次 unary_union 与属性回填的规模，大范围不再内存/耗时爆炸；
    - 保留原始裁剪线（而非上一轮 unary_union 结果），增量只重算新步骤经过的块，
      避免「反复加工已舍入并集 → 极近重复线、累计长度反而变小」的坑。

    用法：:

        engine = DedupEngine(clip, chunk_m)
        engine.add(base_steps); gdf = engine.compute()
        engine.add(new_steps);  gdf = engine.compute()   # 只重算受影响块
    """

    def __init__(self, clip_polygon: Optional[Polygon], chunk_m: float = 5000.0):
        self.clip = clip_polygon
        self.chunk_m = float(chunk_m)
        if self.chunk_m > 0 and clip_polygon is not None:
            self.blocks = _build_blocks(clip_polygon.bounds, self.chunk_m)
        else:
            self.blocks = None
        self.block_lines: Dict[int, List[Tuple[LineString, RawStep]]] = {}
        self.block_result: Dict[int, List[dict]] = {}
        self._dirty: Set[int] = set()

    def add(self, raw_steps: List[RawStep]) -> List[int]:
        """新增原始步骤：裁剪 + 网格化 + 分配到块，标记受影响块。返回受影响块编号。"""
        lines = _clip_steps(raw_steps, self.clip)
        if not lines:
            return []
        if self.blocks is None:
            self.block_lines.setdefault(0, []).extend(lines)
            self._dirty.add(0)
        else:
            assigned = _assign_lines_to_blocks(lines, self.blocks)
            for bid, blines in assigned.items():
                self.block_lines.setdefault(bid, []).extend(blines)
                self._dirty.add(bid)
        return sorted(self._dirty)

    def compute(self) -> gpd.GeoDataFrame:
        """对受影响块重算 unary_union + 回填，其余块复用缓存；汇总返回 segment 表。"""
        for bid in list(self._dirty):
            lines = self.block_lines.get(bid, [])
            if not lines:
                self.block_result.pop(bid, None)
                continue
            merged = unary_union([g for g, _ in lines])
            seg_geoms = _extract_segments(merged)
            self.block_result[bid] = _backfill(lines, seg_geoms)
        self._dirty.clear()

        all_records: List[dict] = []
        for bid in sorted(self.block_result):
            all_records.extend(self.block_result[bid])
        if not all_records:
            return _empty_gdf()
        for i, r in enumerate(all_records):
            r["segment_id"] = i + 1
        return gpd.GeoDataFrame(all_records, crs="EPSG:4326")


def dedup_to_segments(
    raw_steps: List[RawStep],
    clip_polygon: Optional[Polygon] = None,
    return_merged: bool = False,
    chunk_m: float = 0.0,
):
    """裁剪、合并、切分，产出 segment GeoDataFrame（含方向证据列）。

    - return_merged=False：仅返回 segment_gdf（向后兼容）。
    - return_merged=True：返回 (segment_gdf, merged_geom)，供增量去重复用已合并几何。
    - chunk_m>0：按 chunk_m 米计算分块做 unary_union + 属性回填（大范围控内存/耗时）；
      此时返回的 merged_geom 为 None（分块无单一并集几何，增量请改用 DedupEngine）。
    """
    if chunk_m and chunk_m > 0:
        engine = DedupEngine(clip_polygon, chunk_m)
        engine.add(raw_steps)
        gdf = engine.compute()
        return (gdf, None) if return_merged else gdf

    lines = _clip_steps(raw_steps, clip_polygon)
    if not lines:
        gdf = _empty_gdf()
        return (gdf, None) if return_merged else gdf

    t0 = time.perf_counter()
    merged = unary_union([g for g, _ in lines])
    seg_geoms = _extract_segments(merged)
    log.info("去重切分 [unary_union] 输入折线 %d -> 切分后 %d 段，耗时 %.3fs",
             len(lines), len(seg_geoms), time.perf_counter() - t0)

    t0 = time.perf_counter()
    records = _backfill(lines, seg_geoms)
    log.info("去重切分 [属性回填] %d 段 x %d 线（STRtree 候选），耗时 %.3fs",
             len(records), len(lines), time.perf_counter() - t0)

    gdf = gpd.GeoDataFrame(records, crs="EPSG:4326")
    return (gdf, merged) if return_merged else gdf


def dedup_incremental(
    prev_gdf: gpd.GeoDataFrame,
    prev_merged,
    new_steps: List[RawStep],
    clip_polygon: Optional[Polygon] = None,
):
    """补采增量去重：只对新步骤做几何合并 + 与上一轮已合并几何并集切分。

    - prev_gdf / prev_merged：上一轮 dedup 的 segment 表与已合并几何（unary_union 结果）。
    - new_steps：本轮新增原始步骤（如缺口补采返回的步骤）。
    - 返回 (新 segment_gdf, 新 merged_geom)，新 merged_geom 可继续传入下一轮。

    几何上与全量重跑等价；属性按「继承旧 + 合并新」回填。prev_merged 为 None 时退化为
    全量 dedup（等价于把 new_steps 当作全部输入）。
    """
    new_lines = _clip_steps(new_steps, clip_polygon)
    if not new_lines:
        return prev_gdf.copy(), prev_merged
    if prev_merged is None:
        return dedup_to_segments(new_steps, clip_polygon, return_merged=True)

    t0 = time.perf_counter()
    combined = unary_union([prev_merged] + [g for g, _ in new_lines])
    seg_geoms = _extract_segments(combined)
    log.info("增量去重 [unary_union] 已有几何 + 新增折线 %d -> 切分后 %d 段，耗时 %.3fs",
             len(new_lines), len(seg_geoms), time.perf_counter() - t0)

    t0 = time.perf_counter()
    records = _backfill_incremental(prev_gdf, new_lines, seg_geoms)
    log.info("增量去重 [属性回填] %d 段（继承 %d 旧段 + %d 新线），耗时 %.3fs",
             len(records), len(prev_gdf), len(new_lines), time.perf_counter() - t0)

    return gpd.GeoDataFrame(records, crs="EPSG:4326"), combined
