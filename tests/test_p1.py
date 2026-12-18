"""P1（覆盖率与配额效率）三个完善点的测试。

覆盖：
1. 多阶段网格采样：spacing 列表解析为 spacing_stages；estimate 多阶段求和。
2. 分散执行顺序：interleave_ods 分区交错（元素不变、顺序轮转、配额中途中断覆盖面更均匀）。
3. 采样收益监控：CoverageMonitor 原始长度累计 + 去重长度快照单调不降。
4. 增量 dedup：dedup_incremental 与全量重跑几何完全一致、属性（路名/来源/方向计数）一致。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shapely.geometry import LineString
from shapely.ops import unary_union

from amap_roads import dedup, estimate, monitor, routing  # noqa: E402
from amap_roads.config import Config, config_from_dict  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _mk_step(polyline, road_name="", source_id="s"):
    return RawStep(polyline=polyline, road_name=road_name, step_distance=0.0,
                   source_id=source_id, path_index=0, step_index=0)


# ---------- 完善点3：多阶段网格采样 ----------

def test_config_spacing_list_becomes_stages():
    cfg = config_from_dict({"sampling": {"spacing": [0.018, 0.009, 0.0045]}})
    assert cfg.spacing_stages == [0.018, 0.009, 0.0045]
    assert cfg.spacing_deg == 0.005  # 未显式给 scalar 时保持默认


def test_config_spacing_scalar_keeps_single():
    cfg = config_from_dict({"sampling": {"spacing": 0.003}})
    assert cfg.spacing_stages == []
    assert cfg.spacing_deg == 0.003


def test_estimate_multi_stage_sums():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.1, 22.1)
    cfg.spacing_stages = [0.05, 0.025]
    cfg.max_waypoints = 10
    est = estimate.estimate_requests(cfg)
    assert len(est.stages) == 2
    # 各阶段基础请求之和 = 总基础请求
    assert est.base_requests == sum(s.base_requests for s in est.stages)
    # 总请求 = 基础 + 缺口
    assert est.total_requests == est.base_requests + est.gap_requests


# ---------- 完善点4：分散执行顺序 ----------

def test_interleave_ods_preserves_and_spreads():
    ods = [{"od_id": i, "origin": (i, 0), "destination": (i, 1), "waypoints": []}
           for i in range(1, 11)]
    out = routing.interleave_ods(ods, 3)
    # 元素不变
    assert sorted(o["od_id"] for o in out) == list(range(1, 11))
    # 顺序确实被重排（非原顺序）
    assert [o["od_id"] for o in out] != [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    # 前 n_zones 条来自序列头/中/尾（覆盖更均匀），而非前 3 条连续
    first3 = {o["od_id"] for o in out[:3]}
    assert 1 in first3  # 序列头
    assert 9 in first3 or 10 in first3 or 8 in first3  # 序列尾


def test_interleave_ods_noop():
    ods = [{"od_id": i, "origin": (i, 0), "destination": (i, 1), "waypoints": []} for i in range(1, 6)]
    assert routing.interleave_ods(ods, 0) == ods
    assert routing.interleave_ods(ods, 1) == ods
    assert routing.interleave_ods([], 3) == []


# ---------- 完善点4：采样收益监控 ----------

def test_monitor_raw_length_accumulates():
    m = monitor.CoverageMonitor(interval=0)
    s1 = _mk_step([(114.0, 22.0), (114.01, 22.0)])
    s2 = _mk_step([(114.0, 22.0), (114.01, 22.0), (114.02, 22.0)])
    m.record([s1])
    m.record([s2])
    # 原始长度 = (0.01 + 0.01 + 0.01) * 111000
    assert abs(m.cum_raw_m - 0.03 * 111000.0) < 1e-6
    assert m.n_requests == 2
    assert m.snapshots == []  # interval=0 不产出去重快照


def test_monitor_unique_snapshots_monotonic():
    m = monitor.CoverageMonitor(interval=2)
    # 4 次请求，前两次覆盖同一段（重叠），后两次扩展新段
    m.record([_mk_step([(114.0, 22.0), (114.01, 22.0)])])
    m.record([_mk_step([(114.0, 22.0), (114.01, 22.0)])])          # 与上次重叠，去重长度不变
    m.record([_mk_step([(114.01, 22.0), (114.02, 22.0)])])          # 扩展
    m.record([_mk_step([(114.02, 22.0), (114.03, 22.0)])])          # 扩展
    snaps = m.finalize()
    assert len(snaps) == 2
    uniques = [s["unique_m"] for s in snaps]
    assert uniques == sorted(uniques)            # 单调不降
    assert uniques[-1] > uniques[0]              # 有新增长度
    # 第二次快照的 marginal 应 > 0（有新几何）
    assert snaps[1]["marginal_m"] > 0


# ---------- 完善点5：增量 dedup ----------

def test_incremental_equals_full_dedup():
    """补采增量去重与全量重跑：几何逐段一致、属性逐段一致。"""
    base = [
        _mk_step([(114.00, 22.00), (114.01, 22.00), (114.02, 22.00)], "路A", "s1"),
        _mk_step([(114.01, 22.00), (114.02, 22.00), (114.03, 22.00)], "路A", "s2"),
    ]
    new = [
        _mk_step([(114.03, 22.00), (114.04, 22.00)], "路A", "s3"),          # 延展悬挂端
        _mk_step([(114.00, 22.00), (114.005, 22.00)], "路A", "s4"),          # 另一端延展
    ]

    full_gdf = dedup.dedup_to_segments(base + new, None)

    prev_gdf, prev_merged = dedup.dedup_to_segments(base, None, return_merged=True)
    incr_gdf, _ = dedup.dedup_incremental(prev_gdf, prev_merged, new, None)

    # 几何一致（逐段 equals，顺序可能不同 → 用并集整体比对）
    full_union = unary_union(list(full_gdf.geometry))
    incr_union = unary_union(list(incr_gdf.geometry))
    assert full_union.equals(incr_union)
    assert len(full_gdf) == len(incr_gdf)

    # 属性一致：对每个 segment 用「几何等价」匹配后逐字段比较
    key = lambda gdf: sorted(
        (g.wkb_hex, r["road_name"], r["road_names"], r["source_ids"],
         int(r["fwd_count"]), int(r["bwd_count"]))
        for g, r in zip(gdf.geometry, gdf.to_dict("records"))
    )
    assert key(full_gdf) == key(incr_gdf)


def test_incremental_preserves_direction_and_names():
    """T 字路口增量补采后，方向证据与路名仍与全量一致。"""
    a = _mk_step([(0, 0), (10, 0)], "路A", "a")
    b = _mk_step([(5, 0), (5, 10)], "路B", "b")
    new = _mk_step([(10, 0), (20, 0)], "路C", "c")  # 延展 A 的东端
    full = dedup.dedup_to_segments([a, b, new], None)
    prev_gdf, prev_merged = dedup.dedup_to_segments([a, b], None, return_merged=True)
    incr, _ = dedup.dedup_incremental(prev_gdf, prev_merged, [new], None)

    assert len(full) == len(incr)
    assert set(full["road_name"]) == set(incr["road_name"])
    assert int(full["fwd_count"].sum()) == int(incr["fwd_count"].sum())
    assert int(full["bwd_count"].sum()) == int(incr["bwd_count"].sum())


def test_incremental_reversed_orientation_transfer():
    """旧 segment 几何方向与新 segment 相反时，fwd/bwd 应交换迁移。"""
    # 旧段方向 A->B，一条反向经过步骤 → bwd=1
    base = [_mk_step([(0, 0), (10, 0)], "路A", "a"),
            _mk_step([(10, 0), (0, 0)], "路A", "a_rev")]  # 反向经过同一段
    prev_gdf, prev_merged = dedup.dedup_to_segments(base, None, return_merged=True)
    # 新步骤从西端延展，合并后新 segment 方向仍应保持 A->B
    new = [_mk_step([(10, 0), (15, 0)], "路A", "ext")]
    incr, _ = dedup.dedup_incremental(prev_gdf, prev_merged, new, None)
    full = dedup.dedup_to_segments(base + new, None)
    # 总量一致即可验证方向迁移无偏
    assert int(incr["fwd_count"].sum()) == int(full["fwd_count"].sum())
    assert int(incr["bwd_count"].sum()) == int(full["bwd_count"].sum())


def test_transfer_counts_orientation():
    """_transfer_counts：同向原样迁移，反向交换 fwd/bwd。"""
    from amap_roads.dedup import _transfer_counts
    old = LineString([(0, 0), (10, 0)])   # 方向向东
    seg_same = LineString([(0, 0), (5, 0)])   # 同向
    seg_rev = LineString([(5, 0), (0, 0)])    # 反向
    assert _transfer_counts(old, seg_same, 3, 1) == (3, 1)
    assert _transfer_counts(old, seg_rev, 3, 1) == (1, 3)
