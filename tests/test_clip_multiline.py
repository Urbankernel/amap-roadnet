"""边界裁剪产生 MultiLineString 的回归测试。

背景：clip 为凹/多部分边界多边形（行政区边界）时，一条步骤线会被切成多个不相连
片段，`line.intersection(polygon)` 返回 MultiLineString；`_snap_to_grid` 只认 LineString，
对 multi-part 访问 `.coords` 会抛 NotImplementedError。

覆盖：
1. dedup._as_lines：LineString / MultiLineString / Point / 空几何 的规范化；
2. dedup._clip_steps：凹多边形把单条线切成多段、MultiPolygon 展开、相切点安全跳过，
   且展开后每段都携带同一个原始 step。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shapely.geometry import LineString, MultiLineString, MultiPolygon, Point, Polygon

from amap_roads import dedup  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _mk(polyline, name="", sid="s"):
    return RawStep(polyline=polyline, road_name=name, step_distance=0.0,
                   source_id=sid, path_index=0, step_index=0)


# ---------- 1. _as_lines 规范化 ----------

def test_as_lines_linestring():
    line = LineString([(0, 0), (1, 1)])
    assert dedup._as_lines(line) == [line]


def test_as_lines_multilinestring():
    ml = MultiLineString([LineString([(0, 0), (1, 0)]), LineString([(2, 0), (3, 0)])])
    out = dedup._as_lines(ml)
    assert len(out) == 2
    assert all(isinstance(g, LineString) for g in out)


def test_as_lines_point_and_empty_return_empty():
    assert dedup._as_lines(Point(0, 0)) == []
    assert dedup._as_lines(LineString([])) == []
    assert dedup._as_lines(None) == []


# ---------- 2. _clip_steps 多段裁剪 ----------

def test_clip_steps_concave_polygon_splits_into_multiple():
    # 开口朝上的"U"形凹多边形：竖臂 x∈[0,2] 与 x∈[8,10] 升到 y=10，中间凹槽只到 y=2
    concave = Polygon([
        (0, 0), (10, 0), (10, 10), (8, 10), (8, 2), (2, 2), (2, 10), (0, 10), (0, 0),
    ])
    # 水平线 y=5 穿过左臂 [0,2] 与右臂 [8,10]，被中间凹槽隔断 → 两段
    step = _mk([(-2, 5), (12, 5)], name="测试路", sid="fp:0:0")
    lines = dedup._clip_steps([step], concave)
    assert len(lines) == 2, f"凹多边形应把一条线切成 2 段，实际 {len(lines)}"
    # 每段都携带同一个 step（source_id/路名等属性不变）
    assert all(s is step for _, s in lines)
    total_len = sum(g.length for g, _ in lines)
    assert abs(total_len - 4.0) < 1e-9, f"两段总长度应为 4.0 度，实际 {total_len}"


def test_clip_steps_multipolygon_expands():
    mp = MultiPolygon([
        Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]),
        Polygon([(2, 0), (3, 0), (3, 1), (2, 1)]),
    ])
    step = _mk([(-1, 0.5), (4, 0.5)])
    lines = dedup._clip_steps([step], mp)
    assert len(lines) == 2, f"MultiPolygon 应切成 2 段，实际 {len(lines)}"


def test_clip_steps_tangent_point_skipped():
    # 线只经过多边形顶点 (2,2) 且其余部分在外 → intersection 为 Point，应被安全跳过
    poly = Polygon([(0, 0), (2, 0), (2, 2), (0, 2)])
    step = _mk([(2, 2), (3, 3)])
    lines = dedup._clip_steps([step], poly)
    assert lines == [], "只与边界相切（无长度）的线应被跳过"


def test_clip_steps_no_polygon_unchanged():
    # 无 clip 时行为不变：单段保留
    step = _mk([(0, 0), (1, 1)])
    lines = dedup._clip_steps([step], None)
    assert len(lines) == 1
    assert lines[0][1] is step
