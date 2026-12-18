"""蛇形路径组织与 OD 拆分（M2）。

把格网点按「横向逐行往返 + 纵向逐列往返」两种序列、各正反向，共 4 个方向串联，
再按途经点上限拆成一条条 OD（origin + 途经点 + destination）。

相比全量两两 OD（N×(N-1)），蛇形组织请求数约为 `4 × ceil((N-1)/(max_waypoints+1))`。

支持 `mask`：布尔掩码与格网点等长，标记「多边形内」的点；蛇形遍历时跳过界外点，
但仍按原格网行列顺序组织，保持道路覆盖的连续性。
"""
from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Tuple

Point2D = Tuple[float, float]


def _snake_rows(points: List[Point2D], nx: int, ny: int, mask: Optional[List[bool]] = None) -> List[Point2D]:
    """横向逐行往返：奇数行从左到右、偶数行从右到左。"""
    seq: List[Point2D] = []
    for i in range(ny):
        row = points[i * nx:(i + 1) * nx]
        if mask is not None:
            row_mask = mask[i * nx:(i + 1) * nx]
            row = [p for p, m in zip(row, row_mask) if m]
        if i % 2 == 1:
            row = list(reversed(row))
        seq.extend(row)
    return seq


def _snake_cols(points: List[Point2D], nx: int, ny: int, mask: Optional[List[bool]] = None) -> List[Point2D]:
    """纵向逐列往返：奇数列从上到下、偶数列从下到上。"""
    seq: List[Point2D] = []
    for j in range(nx):
        col = [points[i * nx + j] for i in range(ny)]
        if mask is not None:
            col = [p for p, m in zip(col, (mask[i * nx + j] for i in range(ny))) if m]
        if j % 2 == 1:
            col = list(reversed(col))
        seq.extend(col)
    return seq


def build_snake_sequences(points: List[Point2D], nx: int, ny: int,
                          mask: Optional[List[bool]] = None) -> List[List[Point2D]]:
    """返回 4 个方向序列：行正、行反、列正、列反。"""
    rows = _snake_rows(points, nx, ny, mask)
    cols = _snake_cols(points, nx, ny, mask)
    return [rows, list(reversed(rows)), cols, list(reversed(cols))]


def _split_seq_to_od(seq: List[Point2D], max_waypoints: int) -> List[Dict]:
    """把一个点序列切成若干 OD，每个 OD 最多带 max_waypoints 个途经点。"""
    n = len(seq)
    if n < 2:
        return []
    ods: List[Dict] = []
    step = max_waypoints + 1
    for start in range(0, n - 1, step):
        end = min(start + step, n - 1)
        ods.append({
            "origin": seq[start],
            "destination": seq[end],
            "waypoints": seq[start + 1:end],
        })
    return ods


def build_snake_od(points: List[Point2D], nx: int, ny: int, max_waypoints: int = 10,
                   mask: Optional[List[bool]] = None) -> List[Dict]:
    """生成完整 OD 表（含 od_id）。"""
    ods: List[Dict] = []
    od_id = 1
    for seq in build_snake_sequences(points, nx, ny, mask):
        for od in _split_seq_to_od(seq, max_waypoints):
            od["od_id"] = od_id
            od_id += 1
            ods.append(od)
    return ods


def build_random_od(points: List[Point2D], n_od: int, max_waypoints: int = 10,
                    mask: Optional[List[bool]] = None, seed: int = 0) -> List[Dict]:
    """随机 OD：在范围内随机抽取 origin / destination（可带若干途经点），共 n_od 条。

    与蛇形互补的采样模式（od_num 数量驱动覆盖）：
    适合特殊区域 / 大范围兜底，或当蛇形序列在复杂地形下覆盖不均时作为补充。
    每条 OD 从候选点中不重复抽样 origin + waypoints(0~max_waypoints 个) + destination。

    - mask：与 points 等长的「多边形内」布尔掩码，随机只在界内点中抽。
    - seed：随机种子（0 表示不固定）。
    """
    cand = [p for p, m in zip(points, mask) if m] if mask is not None else list(points)
    if len(cand) < 2 or n_od <= 0:
        return []
    rng = random.Random(seed if seed else None)
    ods: List[Dict] = []
    for od_id in range(1, n_od + 1):
        n_wp = rng.randint(0, max_waypoints)
        k = min(len(cand), n_wp + 2)
        picked = rng.sample(cand, k)
        ods.append({
            "od_id": od_id,
            "origin": picked[0],
            "destination": picked[-1],
            "waypoints": picked[1:-1],
        })
    return ods


def build_dispersed_od(points: List[Point2D], n_od: int, max_waypoints: int = 10,
                       mask: Optional[List[bool]] = None, seed: int = 0) -> List[Dict]:
    """分散 OD：优先使用「较少做过端点」的采样点，比纯随机覆盖更均匀。

    维护每个候选点的端点使用次数，每条 OD 的 origin / destination（及途经点）从当前
    使用次数最少的点中抽取，
    并列时随机打散，使有限请求尽量铺满整个范围、避免热点区域重复采样。

    - mask：与 points 等长的「多边形内」布尔掩码。
    - seed：随机种子（0 表示不固定），仅用于「使用次数并列」时的随机打散。
    - n_od：随机/分散 OD 数量（与 build_random_od 的 od_num 语义一致）。
    """
    cand = [p for p, m in zip(points, mask) if m] if mask is not None else list(points)
    n = len(cand)
    if n < 2 or n_od <= 0:
        return []
    rng = random.Random(seed if seed else None)
    usage = [0] * n  # 各候选点作为端点（origin/destination）的使用次数
    ods: List[Dict] = []
    for od_id in range(1, n_od + 1):
        n_wp = rng.randint(0, max_waypoints)
        k = min(n, n_wp + 2)
        # 使用次数升序 + 随机抖动，取前 k 个（最少用者优先，并列随机）
        order = sorted(range(n), key=lambda i: (usage[i], rng.random()))
        picked_idx = order[:k]
        picked = [cand[i] for i in picked_idx]
        ods.append({
            "od_id": od_id,
            "origin": picked[0],
            "destination": picked[-1],
            "waypoints": picked[1:-1],
        })
        # 仅 origin/destination 记为端点使用（途经点不算端点）
        usage[picked_idx[0]] += 1
        usage[picked_idx[-1]] += 1
    return ods


def interleave_ods(ods: List[Dict], n_zones: int) -> List[Dict]:
    """分区交错调度：把 OD 表均分为 n_zones 个连续分区，再按「zone0[0], zone1[0], ...」轮转重排。

    蛇形序列本身按空间顺序排列，顺序执行时配额耗尽只会采到范围的一角。交错后，
    各分区（对应范围不同区域）的请求被均匀铺开，配额不足时也能覆盖整个范围、只是精度下降。

    - n_zones <= 1 或 ods 为空：原样返回（顺序执行）。
    - 返回新的 OD 列表，元素内容与 od_id 不变（检查点仍按新顺序续跑）。
    """
    n = len(ods)
    if n_zones <= 1 or n == 0:
        return ods
    chunk = max(1, math.ceil(n / n_zones))
    zones = [ods[i * chunk:(i + 1) * chunk] for i in range(n_zones)]
    out: List[Dict] = []
    for k in range(chunk):
        for z in zones:
            if k < len(z):
                out.append(z[k])
    return out
