"""格网采样与范围过滤（M2）。

把目标范围剖成规则格网，取格网中心为采样点；行政区采集时仅保留多边形内的点。
格网点以「行优先」顺序存储：第 i 行第 j 列对应 points[i * nx + j]。
"""
from __future__ import annotations

import math
from typing import List, Tuple

from shapely.geometry import Point, Polygon, shape

Point2D = Tuple[float, float]

_EPS = 1e-9  # 浮点容差：避免整除边界因精度多出一个网格


def grid_nxny(bbox: Tuple[float, float, float, float], spacing_deg: float) -> Tuple[int, int]:
    """由 bbox 与格网间距计算 (nx, ny)。"""
    min_lng, min_lat, max_lng, max_lat = bbox
    nx = max(1, int(math.ceil((max_lng - min_lng) / spacing_deg - _EPS)))
    ny = max(1, int(math.ceil((max_lat - min_lat) / spacing_deg - _EPS)))
    return nx, ny


def sample_grid(bbox: Tuple[float, float, float, float], spacing_deg: float) -> List[Point2D]:
    """生成格网中心采样点（行优先）。"""
    min_lng, min_lat, max_lng, max_lat = bbox
    nx, ny = grid_nxny(bbox, spacing_deg)
    total = nx * ny
    # 防御性上限：正常场景点数在数千~数万。若远超此值，几乎可断定是
    # 范围坐标系单位错误（把米当度）或 spacing 填错，直接报错而非静默耗尽内存。
    if total > 10_000_000:
        raise RuntimeError(
            f"采样点数过多（nx={nx} × ny={ny} = {total}），"
            f"请检查范围是否为经纬度（度）而非投影坐标（米），或增大 spacing。"
        )
    points: List[Point2D] = []
    for i in range(ny):
        for j in range(nx):
            x = min_lng + (j + 0.5) * (max_lng - min_lng) / nx
            y = min_lat + (i + 0.5) * (max_lat - min_lat) / ny
            points.append((x, y))
    return points


def grid_cells(bbox: Tuple[float, float, float, float], spacing_deg: float) -> List[Tuple[Polygon, int, int]]:
    """生成格网多边形（行优先），返回 (Polygon, row, col)，与 sample_grid 对齐。"""
    min_lng, min_lat, max_lng, max_lat = bbox
    nx, ny = grid_nxny(bbox, spacing_deg)
    dx = (max_lng - min_lng) / nx
    dy = (max_lat - min_lat) / ny
    cells: List[Tuple[Polygon, int, int]] = []
    for i in range(ny):
        for j in range(nx):
            x0 = min_lng + j * dx
            y0 = min_lat + i * dy
            x1 = x0 + dx
            y1 = y0 + dy
            cells.append((Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]), i, j))
    return cells


def chunk_cells(bbox: Tuple[float, float, float, float], chunk_num: int,
                overlap_deg: float = 0.0) -> List[Tuple[float, float, float, float]]:
    """把 bbox 切成 `chunk_num × chunk_num` 的格网，返回每块 (min_lng, min_lat, max_lng, max_lat)（行优先）。

    每块可选外扩 `overlap_deg`（度），用于块间重叠——保证块边界处的道路被相邻块重复采到，
    合并（merge_nets）时能正确去重、接边。
    """
    min_lng, min_lat, max_lng, max_lat = bbox
    n = max(1, int(chunk_num))
    cells: List[Tuple[float, float, float, float]] = []
    for i in range(n):
        for j in range(n):
            x0 = min_lng + (max_lng - min_lng) * j / n
            x1 = min_lng + (max_lng - min_lng) * (j + 1) / n
            y0 = min_lat + (max_lat - min_lat) * i / n
            y1 = min_lat + (max_lat - min_lat) * (i + 1) / n
            cells.append((x0 - overlap_deg, y0 - overlap_deg, x1 + overlap_deg, y1 + overlap_deg))
    return cells


def filter_by_polygon(points: List[Point2D], polygon) -> List[Point2D]:
    """仅保留多边形内的点（含孔洞排除，shapely contains 自动处理）。"""
    poly = shape(polygon) if isinstance(polygon, dict) else polygon
    return [pt for pt in points if poly.contains(Point(pt[0], pt[1]))]


def point_mask(points: List[Point2D], polygon) -> List[bool]:
    """返回每个点是否在多边形内的布尔掩码（与 points 等长，保持格网结构）。"""
    poly = shape(polygon) if isinstance(polygon, dict) else polygon
    return [poly.contains(Point(pt[0], pt[1])) for pt in points]
