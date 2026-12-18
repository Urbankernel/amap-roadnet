"""采样收益监控（P1）。

在采集过程中记录「每请求新增原始长度」与「累计去重长度」的收益曲线，用于观察
采样是否接近收敛（新增去重长度随请求数下降 → 边际收益递减，可据此判断何时停采、
辅助调参）。

成本控制：原始长度直接从坐标串累加（O(顶点数)，无几何合并开销）；去重长度只在
每 `interval` 次请求做一次增量 unary_union（把已合并的累加器与新区间折线并集），
避免逐请求全量并集导致的 O(N²) 开销。interval=0 时仅累计原始长度、不做去重快照。
"""
from __future__ import annotations

import json
import math
import os
from typing import List, Optional

from shapely.geometry import LineString
from shapely.ops import unary_union

from .parse import RawStep

_M_PER_DEG = 111_000.0  # 纬度方向 1 度约 111 km，监控用近似换算


def polyline_length_m(pts: List) -> float:
    """折线原始长度（米，经纬度近似，仅用于收益监控的量级参考）。"""
    if len(pts) < 2:
        return 0.0
    s = 0.0
    for a, b in zip(pts, pts[1:]):
        s += math.hypot(b[0] - a[0], b[1] - a[1])
    return s * _M_PER_DEG


class CoverageMonitor:
    """累计原始长度 + 每 interval 次请求的去重长度快照。"""

    def __init__(self, interval: int = 0):
        self.interval = max(0, int(interval or 0))
        self.snapshots: List[dict] = []
        self._cum_raw_m = 0.0
        self._acc = None          # 增量去重累加器（LineString / MultiLineString）
        self._pending: List[LineString] = []  # 自上次快照以来的新折线
        self._since = 0
        self._last_unique = 0.0
        self._n_requests = 0

    @property
    def cum_raw_m(self) -> float:
        return self._cum_raw_m

    @property
    def n_requests(self) -> int:
        return self._n_requests

    def record(self, steps: List[RawStep]) -> float:
        """记录一次请求返回的步骤，返回本次请求的原始折线长度（米，近似）。"""
        raw = 0.0
        for st in steps:
            raw += polyline_length_m(st.polyline)
            if self.interval > 0:
                line = LineString(st.polyline)
                if line.is_valid and not line.is_empty:
                    self._pending.append(line)
        self._cum_raw_m += raw
        self._n_requests += 1
        if self.interval > 0:
            self._since += 1
            if self._since >= self.interval:
                self._snapshot()
        return raw

    def _snapshot(self) -> None:
        if self._acc is None:
            merged = unary_union(self._pending) if self._pending else None
        elif self._pending:
            merged = unary_union([self._acc] + self._pending)
        else:
            merged = self._acc
        self._acc = merged
        self._pending = []
        unique = merged.length * _M_PER_DEG if merged is not None else 0.0
        marginal = unique - self._last_unique
        self.snapshots.append({
            "request": self._n_requests,
            "cum_raw_m": round(self._cum_raw_m, 2),
            "unique_m": round(unique, 2),
            "marginal_m": round(marginal, 2),
        })
        self._last_unique = unique
        self._since = 0

    def finalize(self) -> List[dict]:
        """收尾：把不足一个 interval 的剩余区间也补一次快照，返回全部快照。"""
        if self.interval > 0 and self._since > 0:
            self._snapshot()
        return self.snapshots


def write_gain_report(snapshots: List[dict], cum_raw_m: float, n_requests: int,
                      output_path: str = "outputs/roads") -> str:
    """把收益快照写为 JSON（coverage_gain.json），返回产物路径。

    无快照（monitor_interval=0）时仍写一份仅含累计原始长度的汇总，便于观察总采集量。
    """
    os.makedirs(output_path, exist_ok=True)
    report = {
        "n_requests": n_requests,
        "cum_raw_m": round(cum_raw_m, 2),
        "snapshots": snapshots,
    }
    p = os.path.join(output_path, "coverage_gain.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return p
