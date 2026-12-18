"""P1 下 4 点（硬预算 / 分散 OD / cost min-max / navi 朝向·指令）回归测试。

覆盖：
1. P1-4 运行时硬预算：config 解析 run.budget；串行请求循环达预算即停、budget=0 不限；
2. P1-5 分散 OD：build_dispersed_od 端点使用均匀（优先较少做端点的点）、estimate 计入；
3. P1-6 cost 收费/耗时：parse 抽取 duration/tolls/toll_distance/toll_road；
   dedup 聚合 min/max（不累加）；topo 合并 min/max 与主标签；
4. P1-7 navi 朝向/指令：parse 抽取 orientation/instruction；dedup/topo 聚合主标签。
"""
import os
import sys
from collections import Counter
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd  # noqa: E402
from shapely.geometry import LineString  # noqa: E402

from amap_roads import cli, dedup, estimate, fetch, parse, routing, store, topo  # noqa: E402
from amap_roads.config import Config, config_from_dict  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _mk(polyline, name="", sid="s", **kw):
    return RawStep(polyline=polyline, road_name=name, step_distance=0.0,
                   source_id=sid, path_index=0, step_index=0, **kw)


# ---------- P1-6 / P1-7：parse 抽取 cost / orientation / instruction ----------

def test_parse_extracts_cost_and_orient_fields():
    data = {"status": "1", "route": {"paths": [{"steps": [
        {"polyline": "114.0,22.0;114.01,22.0", "road_name": "路A", "step_distance": "100",
         "cost": {"duration": "120", "tolls": "5", "toll_distance": "3000",
                  "toll_road": "机场高速", "traffic_lights": "3"},
         "orientation": "东", "instruction": "沿机场高速向东行驶3公里"},
    ]}]}}
    steps = parse.parse_response(data, "fp")
    assert len(steps) == 1
    s = steps[0]
    assert s.duration == 120.0
    assert s.tolls == 5.0
    assert s.toll_distance == 3000.0
    assert s.toll_road == "机场高速"
    assert s.orientation == "东"
    assert s.instruction == "沿机场高速向东行驶3公里"


def test_parse_cost_missing_is_none():
    data = {"status": "1", "route": {"paths": [{"steps": [
        {"polyline": "114.0,22.0;114.01,22.0", "road_name": "路A"},
    ]}]}}
    s = parse.parse_response(data, "fp")[0]
    assert s.duration is None
    assert s.tolls is None
    assert s.toll_distance is None
    assert s.toll_road == ""
    assert s.orientation == ""
    assert s.instruction == ""


# ---------- P1-6 / P1-7：dedup 聚合 min/max 与主标签 ----------

def test_dedup_cost_minmax_aggregation():
    a = _mk([(0, 0), (10, 0)], "路A", "a:0:0", duration=10.0, tolls=2.0, toll_distance=500.0,
            toll_road="高速A", orientation="东", instruction="沿A向东")
    b = _mk([(0, 0), (10, 0)], "路A", "b:0:0", duration=30.0, tolls=4.0, toll_distance=900.0,
            toll_road="高速A", orientation="东", instruction="沿A向东")
    gdf = dedup.dedup_to_segments([a, b], None)
    assert len(gdf) == 1
    r = gdf.iloc[0]
    assert r["dur_min"] == 10.0 and r["dur_max"] == 30.0
    assert r["toll_min"] == 2.0 and r["toll_max"] == 4.0
    assert r["tdist_min"] == 500.0 and r["tdist_max"] == 900.0
    assert r["toll_road"] == "高速A"
    assert r["orient"] == "东"
    assert r["instruct"] == "沿A向东"


def test_dedup_cost_minmax_skips_missing():
    a = _mk([(0, 0), (10, 0)], "路A", "a:0:0", duration=10.0)  # 无 tolls/toll_distance
    b = _mk([(0, 0), (10, 0)], "路A", "b:0:0", duration=30.0)
    gdf = dedup.dedup_to_segments([a, b], None)
    r = gdf.iloc[0]
    assert r["dur_min"] == 10.0 and r["dur_max"] == 30.0
    # 全缺失 → None（未知）
    assert r["toll_min"] is None and r["toll_max"] is None
    assert r["tdist_min"] is None and r["tdist_max"] is None
    assert r["toll_road"] == ""


def test_num_helpers():
    assert dedup.num_or_none("30.5") == 30.5
    assert dedup.num_or_none(None) is None
    assert dedup.num_or_none("") is None
    assert dedup.num_or_none(float("nan")) is None
    assert dedup.num_minmax([]) == (None, None)
    assert dedup.num_minmax([10.0, None, 30.0]) == (10.0, 30.0)
    assert dedup.merge_min(5.0, None) == 5.0
    assert dedup.merge_min(None, None) is None
    assert dedup.merge_max(5.0, 30.0) == 30.0


def test_dedup_incremental_minmax_matches_full():
    base = [_mk([(0, 0), (10, 0)], "路A", "fp:0:0", duration=10.0, tolls=2.0,
                toll_road="高速A", orientation="东")]
    new = [_mk([(0, 0), (10, 0)], "路A", "fp2:0:0", duration=40.0, tolls=6.0,
               toll_road="高速A", orientation="东")]
    full = dedup.dedup_to_segments(base + new, None)
    prev, merged = dedup.dedup_to_segments(base, None, return_merged=True)
    incr, _ = dedup.dedup_incremental(prev, merged, new, None)
    assert incr.iloc[0]["dur_min"] == full.iloc[0]["dur_min"] == 10.0
    assert incr.iloc[0]["dur_max"] == full.iloc[0]["dur_max"] == 40.0
    assert incr.iloc[0]["toll_min"] == full.iloc[0]["toll_min"] == 2.0
    assert incr.iloc[0]["toll_max"] == full.iloc[0]["toll_max"] == 6.0


# ---------- P1-6 / P1-7：topo 列保留与合并 ----------

def _seg(**kw):
    base = {
        "geometry": [LineString([(114.0, 22.0), (114.0005, 22.0)])],
        "road_name": ["路A"], "road_names": ["路A"], "source_ids": ["s1"],
        "action": ["直行"], "road_type": ["主路"], "tmc_status": ["畅通"],
        "dur_min": [5.0], "dur_max": [15.0],
        "toll_min": [0.0], "toll_max": [2.0],
        "tdist_min": [0.0], "tdist_max": [0.0],
        "toll_road": [""], "orient": ["东"], "instruct": ["沿A向东"],
        "fwd_count": [1], "bwd_count": [0],
    }
    base.update(kw)
    return gpd.GeoDataFrame(base, crs="EPSG:4326")


def test_topo_preserves_new_columns():
    seg = _seg()
    link, node = topo.build_topo(seg, merge_links=False, merge_double_links=False)
    assert len(link) == 1
    for col in ("dur_min", "dur_max", "toll_min", "toll_max",
                "tdist_min", "tdist_max", "toll_road", "orient", "instruct"):
        assert col in link.columns
    assert link.iloc[0]["dur_min"] == 5.0
    assert link.iloc[0]["orient"] == "东"
    assert link.iloc[0]["instruct"] == "沿A向东"


def test_topo_merge_combines_minmax():
    # 两条共线相邻段，合并后 min 取更小、max 取更大
    seg = gpd.GeoDataFrame({
        "geometry": [LineString([(114.0, 22.0), (114.0005, 22.0)]),
                     LineString([(114.0005, 22.0), (114.001, 22.0)])],
        "road_name": ["路A", "路A"], "road_names": ["路A", "路A"],
        "source_ids": ["s1", "s2"],
        "action": ["直行", "直行"], "road_type": ["主路", "主路"], "tmc_status": ["畅通", "畅通"],
        "dur_min": [5.0, 20.0], "dur_max": [15.0, 30.0],
        "toll_min": [0.0, 1.0], "toll_max": [2.0, 3.0],
        "tdist_min": [0.0, 0.0], "tdist_max": [0.0, 0.0],
        "toll_road": ["", ""], "orient": ["东", "东"], "instruct": ["沿A向东", "沿A向东"],
        "fwd_count": [1, 1], "bwd_count": [0, 0],
    }, crs="EPSG:4326")
    link, node = topo.build_topo(seg, merge_links=True, merge_angle_threshold=40.0,
                                 merge_double_links=False)
    assert len(link) == 1, "两条共线相邻段应合并为 1 条 link"
    assert link.iloc[0]["dur_min"] == 5.0
    assert link.iloc[0]["dur_max"] == 30.0
    assert link.iloc[0]["toll_min"] == 0.0
    assert link.iloc[0]["toll_max"] == 3.0


# ---------- P1-5：分散 OD ----------

def test_build_dispersed_od_even_coverage():
    points = [(114.0 + i * 0.01, 22.0 + j * 0.01) for i in range(4) for j in range(4)]  # 16 点
    ods = routing.build_dispersed_od(points, 8, max_waypoints=0, seed=1)
    assert len(ods) == 8
    endpoint_usage = Counter()
    for od in ods:
        assert len(od["waypoints"]) == 0
        endpoint_usage[od["origin"]] += 1
        endpoint_usage[od["destination"]] += 1
    # 16 个端点名额、16 个候选点 → 分散模式每个点恰好做一次端点，覆盖最均匀
    assert len(endpoint_usage) == 16
    assert max(endpoint_usage.values()) == 1


def test_build_dispersed_od_respects_mask_and_seed():
    points = [(114.0 + i * 0.01, 22.0 + j * 0.01) for i in range(4) for j in range(4)]
    mask = [i < 8 for i in range(16)]  # 只用前 8 个点
    ods = routing.build_dispersed_od(points, 4, max_waypoints=0, mask=mask, seed=7)
    # 所有端点都应落在 mask 内（前 8 个点）
    allowed = set(points[:8])
    for od in ods:
        assert od["origin"] in allowed
        assert od["destination"] in allowed
    # 同 seed 结果可复现
    ods2 = routing.build_dispersed_od(points, 4, max_waypoints=0, mask=mask, seed=7)
    assert ods == ods2


def test_estimate_dispersed_od():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.05, 22.05)
    cfg.od_mode = "dispersed"
    cfg.random_od_num = 5
    est = estimate.estimate_requests(cfg)
    assert est.base_requests == 5
    assert est.total_requests == 5
    # 报告标签应随 od_mode 变化，不再误标为「蛇形采样」
    report = estimate.format_report(est, cfg, key_quota=150000)
    assert "分散 OD" in report
    assert "蛇形采样" not in report


# ---------- P1-4：运行时硬预算 ----------

def test_config_parses_budget():
    assert config_from_dict({"run": {"budget": 123}}).budget == 123
    assert config_from_dict({}).budget == 0


def _mk_cfg(tmp_path, budget):
    cfg = Config()
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.strategy = "32"
    cfg.show_fields = "polyline,cost,navi,tmcs"
    cfg.timeout = 10.0
    cfg.retry_times = 1
    cfg.retry_backoff = 1.0
    cfg.fetch_workers = 1
    cfg.budget = budget
    return cfg


def test_budget_stops_serial_loop(tmp_path):
    cfg = _mk_cfg(tmp_path, budget=2)
    ods = [{"origin": (114.0, 22.0), "destination": (114.1, 22.1), "waypoints": []}
           for _ in range(5)]
    calls = []

    def fake_req(*args, **kwargs):
        calls.append(1)
        return ("fp", {"status": "1", "route": {"paths": []}}, False)

    with mock.patch.object(store, "load_checkpoint", return_value={"od_index": 0, "failed_ods": []}), \
            mock.patch.object(store, "save_checkpoint"), \
            mock.patch.object(fetch, "request_once_with_retry", side_effect=fake_req), \
            mock.patch.object(parse, "parse_response", return_value=[]):
        cli._run_request_loop(cfg, ["k"], ods)

    assert len(calls) == 2, f"预算 2 应只发 2 次请求，实际 {len(calls)}"


def test_budget_unlimited_processes_all(tmp_path):
    cfg = _mk_cfg(tmp_path, budget=0)
    ods = [{"origin": (114.0, 22.0), "destination": (114.1, 22.1), "waypoints": []}
           for _ in range(5)]
    calls = []

    def fake_req(*args, **kwargs):
        calls.append(1)
        return ("fp", {"status": "1", "route": {"paths": []}}, False)

    with mock.patch.object(store, "load_checkpoint", return_value={"od_index": 0, "failed_ods": []}), \
            mock.patch.object(store, "save_checkpoint"), \
            mock.patch.object(fetch, "request_once_with_retry", side_effect=fake_req), \
            mock.patch.object(parse, "parse_response", return_value=[]):
        cli._run_request_loop(cfg, ["k"], ods)

    assert len(calls) == 5, "budget=0 应不限量，处理全部 5 个 OD"
