"""配额估算（M6 辅助）。

根据研究范围与格网间距，估算采集所需的请求量、月配额与 key 数量，辅助规划
「更大范围 / 更精细网格」的采集规模。请求量计算与主流程完全一致：
基础蛇形采样 `4 × ceil((N-1)/(max_waypoints+1))`，加缺口补采（≤ connectivity_queries）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional

from . import routing, sampling
from .config import Config

# 高德基础 LBS 服务月配额（个人认证），估算默认值；企业认证 300 万、技术服务许可 900 万
DEFAULT_KEY_QUOTA = 150_000

# 纬度方向 1 度约 111 km，用于把格网间距（度）换算为米
_M_PER_DEG = 111_000.0


@dataclass
class Estimate:
    nx: int
    ny: int
    n_points: int
    base_requests: int      # 基础蛇形采样请求数
    gap_requests: int       # 缺口补采请求数（上限 = connectivity_queries）
    total_requests: int
    spacing_deg: float = 0.0
    stages: List["Estimate"] = field(default_factory=list)  # 多阶段时逐阶段明细


def _base_requests(cfg: Config, points, nx: int, ny: int, mask) -> int:
    """按 od_mode 计算基础请求数（与主流程 OD 构造一致）。"""
    if cfg.od_mode in ("random", "dispersed") and cfg.random_od_num > 0:
        return cfg.random_od_num
    base = len(routing.build_snake_od(points, nx, ny, cfg.max_waypoints, mask))
    if cfg.interleave_zones > 1:
        base = len(routing.interleave_ods(routing.build_snake_od(points, nx, ny, cfg.max_waypoints, mask), cfg.interleave_zones))
    return base


def _estimate_for_spacing(cfg: Config, spacing_deg: float) -> "Estimate":
    """按指定格网间距估算（与主流程采样/OD 逻辑一致，多边形内掩码过滤）。"""
    nx, ny = sampling.grid_nxny(cfg.bbox, spacing_deg)
    points = sampling.sample_grid(cfg.bbox, spacing_deg)
    mask = None
    if cfg.polygon is not None:
        mask = sampling.point_mask(points, cfg.polygon)
    base = _base_requests(cfg, points, nx, ny, mask)
    n_in = sum(mask) if mask else len(points)
    gap = cfg.connectivity_queries if cfg.connectivity_queries > 0 else 0
    return Estimate(nx=nx, ny=ny, n_points=n_in, spacing_deg=spacing_deg,
                    base_requests=base, gap_requests=gap, total_requests=base + gap)


def _spacings(cfg: Config) -> List[float]:
    """返回实际执行的格网间距序列（多阶段优先，否则单间距）。"""
    return cfg.spacing_stages if cfg.spacing_stages else [cfg.spacing_deg]


def estimate_requests(cfg: Config) -> "Estimate":
    """按当前配置（范围 + 间距，支持多阶段）估算请求量。"""
    spacings = _spacings(cfg)
    if len(spacings) == 1:
        return _estimate_for_spacing(cfg, spacings[0])

    ests = [_estimate_for_spacing(cfg, s) for s in spacings]
    base = sum(e.base_requests for e in ests)
    gap = cfg.connectivity_queries if cfg.connectivity_queries > 0 else 0
    n_points = sum(e.n_points for e in ests)
    # nx/ny 用最细（最后一档）网格，便于直观显示规模上限
    return Estimate(nx=ests[-1].nx, ny=ests[-1].ny, n_points=n_points,
                    spacing_deg=spacings[-1], base_requests=base, gap_requests=gap,
                    total_requests=base + gap, stages=ests)


def required_keys(total_requests: int, key_quota: int) -> int:
    """按总请求量与单 key 月配额计算所需 key 数。"""
    if total_requests <= 0 or key_quota <= 0:
        return 0
    return max(1, math.ceil(total_requests / key_quota))


def format_report(est: Estimate, cfg: Config, key_quota: int, n_keys: Optional[int] = None) -> str:
    """把估算结果格式化为可读报告。"""
    lines: List[str] = []
    lines.append("=" * 62)
    lines.append("高德路网采集 · 配额估算")
    lines.append("=" * 62)
    lines.append(f"研究范围 bbox : {cfg.bbox}（GCJ-02）")
    if est.stages:
        spacings = ", ".join(f"{s.spacing_deg} 度（约 {s.spacing_deg * _M_PER_DEG:.0f} m）" for s in est.stages)
        lines.append(f"多阶段间距    : {spacings}（先粗后细）")
    else:
        lines.append(f"格网间距      : {est.spacing_deg} 度（约 {est.spacing_deg * _M_PER_DEG:.0f} m，纬度方向）")
    lines.append(f"单次途经点    : {cfg.max_waypoints} 个")

    if est.stages:
        lines.append("-" * 62)
        lines.append("分阶段明细：")
        for k, s in enumerate(est.stages, 1):
            lines.append(f"  阶段{k} [{s.spacing_deg} 度]：格网 {s.nx}x{s.ny}，"
                         f"采样点 {s.n_points}，基础请求 {s.base_requests:,}")
        lines.append(f"  合计：采样点 {est.n_points}，基础请求 {est.base_requests:,}")
    else:
        lines.append(f"格网规模      : {est.nx} x {est.ny} = {est.n_points} 个采样点")

    lines.append("-" * 62)
    if cfg.od_mode in ("random", "dispersed"):
        label = "随机 OD" if cfg.od_mode == "random" else "分散 OD"
        lines.append(f"基础采样（{label}）: {est.base_requests:,} 次（random_od_num 驱动覆盖）")
    else:
        lines.append(f"基础蛇形采样  : {est.base_requests:,} 次（4 方向 x ceil((N-1)/{cfg.max_waypoints + 1})）")
    lines.append(f"缺口补采      : {est.gap_requests:,} 次（上限 = gapfill.connectivity_queries）")
    lines.append(f"预计总请求量  : {est.total_requests:,} 次")
    lines.append("-" * 62)
    lines.append(f"单个 key 月配额: {key_quota:,} 次")

    if n_keys is not None:
        avail = n_keys * key_quota
        lines.append(f"已有 key 数   : {n_keys} 个")
        lines.append(f"可用总配额    : {avail:,} 次")
        if avail >= est.total_requests:
            ratio = est.total_requests / avail * 100
            lines.append(f"预计消耗      : {est.total_requests:,} 次（占可用 {ratio:.2f}%）")
            lines.append(f"结论          : 可覆盖，剩余余量 {avail - est.total_requests:,} 次")
        else:
            short = est.total_requests - avail
            lines.append(f"结论          : 配额不足，缺口 {short:,} 次")
            lines.append(f"             : 需补充约 {required_keys(short, key_quota)} 个 key（或走企业认证扩容）")
    else:
        need = required_keys(est.total_requests, key_quota)
        lines.append(f"所需 key 数   : {need} 个")

    # 网格加密对照：以「实际执行的最细间距」为基准减半 -> 采样点约 x4，请求量约 x4
    # （多阶段配置下，加密对照应基于 spacing_stages 的最细一档，而非默认 cfg.spacing_deg）
    finest = _spacings(cfg)[-1]
    half = finest / 2
    hest = _estimate_for_spacing(cfg, half)
    lines.append("-" * 62)
    lines.append(f"网格加密对照（最细间距减半为 {half} 度）：")
    lines.append(f"  采样点约 {hest.n_points} 个，基础请求约 {hest.base_requests:,} 次，总请求约 {hest.total_requests:,} 次")
    lines.append("=" * 62)
    return "\n".join(lines)
