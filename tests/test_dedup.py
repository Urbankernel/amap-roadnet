"""dedup 属性回填 STRtree 空间索引回归测试。

用 STRtree 候选替换原 O(N×M) 双重循环后，属性回填结果必须与朴素参考实现完全一致。
本文件验证：
1. 随机数据下 STRtree 版与 O(N×M) 参考实现逐段字段完全一致（多 N / 多 seed）；
2. 方向证据与路名归属语义正确（T 字路口）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collections import Counter

import numpy as np
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

from amap_roads import dedup  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _pick(name_counts):
    return dedup.pick_primary_label(name_counts)


def _naive_backfill(lines, seg_geoms):
    """O(N×M) 参考实现（与生产实现语义一致：方向证据按请求指纹归一化 + 主标签频次优先）。"""
    records = []
    for seg in seg_geoms:
        if not isinstance(seg, LineString):
            continue
        road_names = Counter()
        source_ids = set()
        fwd_fps = set()
        bwd_fps = set()
        p_start = Point(seg.coords[0])
        p_end = Point(seg.coords[-1])
        for line, step in lines:
            inter = seg.intersection(line)
            if inter.is_empty or inter.length < 1e-9:
                continue
            if step.road_name:
                road_names[step.road_name] += 1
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
        records.append((
            _pick(road_names),
            ",".join(sorted(road_names)),
            ",".join(sorted(source_ids)),
            len(fwd_fps),
            len(bwd_fps),
        ))
    return records


def _mk_step(polyline, road_name="", source_id="s"):
    return RawStep(polyline=polyline, road_name=road_name, step_distance=0.0,
                   source_id=source_id, path_index=0, step_index=0)


def _lines_and_segs(raw_steps):
    lines = []
    for step in raw_steps:
        line = LineString(step.polyline)
        if not line.is_valid or line.is_empty:
            continue
        lines.append((line, step))
    merged = unary_union([g for g, _ in lines])
    if merged.geom_type == "LineString":
        seg_geoms = [merged]
    elif merged.geom_type == "MultiLineString":
        seg_geoms = list(merged.geoms)
    else:
        seg_geoms = []
    return lines, seg_geoms


def _fields(gdf):
    return list(zip(
        gdf["road_name"], gdf["road_names"], gdf["source_ids"],
        gdf["fwd_count"], gdf["bwd_count"],
    ))


def test_strtree_matches_naive_random():
    for n in [10, 40, 120]:
        for seed in [0, 7, 42]:
            rng = np.random.default_rng(seed)
            coords = rng.uniform(0.0, 1.0, size=(n, 2, 2))
            raw = [
                _mk_step(
                    [(float(c[0, 0]), float(c[0, 1])), (float(c[1, 0]), float(c[1, 1]))],
                    road_name=f"路{k % 3}" if k % 2 else "",
                    source_id=f"s{k % 5}",
                )
                for k, c in enumerate(coords)
            ]
            lines, seg_geoms = _lines_and_segs(raw)
            ref = _naive_backfill(lines, seg_geoms)
            got = _fields(dedup.dedup_to_segments(raw, None))
            assert len(got) == len(ref), f"n={n} seed={seed} 段数不一致"
            for idx, (g, r) in enumerate(zip(got, ref)):
                assert g == r, f"n={n} seed={seed} segment#{idx} 不一致: {g} vs {r}"


def test_t_junction_direction_and_names():
    a = _mk_step([(0, 0), (10, 0)], "路A", "a")   # 水平向东
    b = _mk_step([(5, 0), (5, 10)], "路B", "b")   # 竖直向北
    c = _mk_step([(5, 0), (15, 0)], "路C", "c")   # 水平向东，与 A 在 (5,0)-(10,0) 重叠
    gdf = dedup.dedup_to_segments([a, b, c], None)

    names = set(gdf["road_name"])
    assert {"路A", "路B", "路C"} <= names, f"三条路名都应出现，实际 {names}"
    # A 与 C 的重叠段路名冲突：不再留空，主名取并列中更小字典序者（"路A"），road_names 保留全集
    overlap = gdf[gdf["road_names"] == "路A,路C"]
    assert len(overlap) == 1, f"应恰有一段同时属于路A与路C，实际 {len(overlap)}"
    assert overlap.iloc[0]["road_name"] == "路A"
    # 三条线都是自西向东/自南向北，切分后的子段方向与父线一致 → 全部正向，无反向
    assert int(gdf["bwd_count"].sum()) == 0
    # A 贡献 2 段、C 贡献 2 段（其中 1 段与 A 重叠）、B 贡献 1 段 → fwd 合计 5（各来源指纹互异）
    assert int(gdf["fwd_count"].sum()) == 5
