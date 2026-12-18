"""冒烟测试：覆盖坐标转换、指纹、采样、蛇形 OD、解析、去重、拓扑等纯逻辑模块。

运行：cd amap-roads && python -m pytest tests/ -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from amap_roads import coords, estimate, routing, sampling, scope, store  # noqa: E402
from amap_roads.config import Config  # noqa: E402
from amap_roads.dedup import dedup_to_segments  # noqa: E402
from amap_roads.parse import RawStep, parse_response  # noqa: E402
from amap_roads.topo import build_topo  # noqa: E402


def test_coords_roundtrip():
    lng, lat = 114.05, 22.53
    glng, glat = coords.wgs84_to_gcj02(lng, lat)
    wlng, wlat = coords.gcj02_to_wgs84(glng, glat)
    assert abs(wlng - lng) < 1e-7
    assert abs(wlat - lat) < 1e-7


def test_coords_offset_present():
    lng, lat = 114.05, 22.53
    glng, glat = coords.wgs84_to_gcj02(lng, lat)
    assert (glng, glat) != (lng, lat)


def test_fingerprint_stable():
    a = store.fingerprint({"a": 1, "b": 2})
    b = store.fingerprint({"b": 2, "a": 1})
    assert a == b
    assert store.fingerprint({"a": 1, "b": 3}) != a


def test_sample_grid():
    bbox = (114.0, 22.0, 114.1, 22.1)
    pts = sampling.sample_grid(bbox, 0.05)
    nx, ny = sampling.grid_nxny(bbox, 0.05)
    assert (nx, ny) == (2, 2)
    assert len(pts) == 4


def test_snake_od():
    bbox = (114.0, 22.0, 114.1, 22.1)
    pts = sampling.sample_grid(bbox, 0.05)
    nx, ny = sampling.grid_nxny(bbox, 0.05)
    ods = routing.build_snake_od(pts, nx, ny, 10)
    assert len(ods) > 0
    for od in ods:
        assert len(od["waypoints"]) <= 10


def test_parse():
    data = {
        "status": "1",
        "route": {"paths": [{"steps": [
            {"polyline": "114.05,22.53;114.06,22.53;114.07,22.53",
             "road_name": "深南大道", "step_distance": "100"}
        ]}]},
    }
    steps = parse_response(data, "fp")
    assert len(steps) == 1
    assert steps[0].road_name == "深南大道"
    assert len(steps[0].polyline) == 3


def test_parse_bad_status():
    assert parse_response({"status": "0"}, "fp") == []


def test_dedup_and_topo():
    s1 = RawStep([(114.00, 22.00), (114.01, 22.00), (114.02, 22.00)], "A", 100, "fp:0:0", 0, 0)
    s2 = RawStep([(114.01, 22.00), (114.02, 22.00), (114.03, 22.00)], "A", 100, "fp:0:1", 0, 1)
    seg = dedup_to_segments([s1, s2], None)
    assert len(seg) == 3  # 在 114.01、114.02 处切分
    link, node = build_topo(seg)
    assert len(link) == 3
    assert len(node) == 4
    assert set(link["dir"]) == {1}  # 均为正向单方向


def test_estimate():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.1, 22.1)
    cfg.spacing_deg = 0.05
    cfg.max_waypoints = 10
    est = estimate.estimate_requests(cfg)
    pts = sampling.sample_grid(cfg.bbox, cfg.spacing_deg)
    nx, ny = sampling.grid_nxny(cfg.bbox, cfg.spacing_deg)
    assert est.n_points == 4
    assert est.base_requests == len(routing.build_snake_od(pts, nx, ny, cfg.max_waypoints))
    assert est.total_requests == est.base_requests + est.gap_requests


def test_required_keys():
    assert estimate.required_keys(1, 150000) == 1
    assert estimate.required_keys(150000, 150000) == 1
    assert estimate.required_keys(150001, 150000) == 2
    assert estimate.required_keys(0, 150000) == 0


def test_scope_bbox():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.1, 22.1)
    poly, bbox = scope.resolve_scope(cfg)
    assert poly.geom_type == "Polygon"
    assert bbox == (114.0, 22.0, 114.1, 22.1)


def test_scope_polyline_to_polygon():
    poly = scope._polyline_to_polygon("114.0,22.0;114.1,22.0;114.1,22.1;114.0,22.1")
    assert poly.geom_type == "Polygon"
    assert abs(poly.area - 0.01) < 1e-9
    mp = scope._polyline_to_polygon(
        "114.0,22.0;114.1,22.0;114.1,22.1;114.0,22.1|114.2,22.0;114.3,22.0;114.3,22.1;114.2,22.1"
    )
    assert mp.geom_type == "MultiPolygon"


def test_scope_file_and_mask(tmp_path):
    import json
    geojson = {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [
            [[114.0, 22.0], [114.1, 22.0], [114.1, 22.1], [114.0, 22.1], [114.0, 22.0]]]}}]}
    f = tmp_path / "scope.geojson"
    f.write_text(json.dumps(geojson), encoding="utf-8")
    cfg = Config()
    cfg.scope_type = "file"
    cfg.scope_file = str(f)
    poly, bbox = scope.resolve_scope(cfg)
    assert poly.geom_type == "Polygon"
    pts = sampling.sample_grid(bbox, 0.05)
    mask = sampling.point_mask(pts, poly)
    assert sum(mask) == 4
    nx, ny = sampling.grid_nxny(bbox, 0.05)
    assert len(routing.build_snake_od(pts, nx, ny, 10, mask)) == 4
