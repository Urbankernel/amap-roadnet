"""P0 修复项（失败重试 / 米↔度投影换算 / 失败 OD 续跑补采）的回归测试。

覆盖：
1. fetch.request_once_with_retry：网络错误指数退避重试、重试耗尽后抛异常；
2. cli._run_request_loop：失败 OD 索引写入 failed_ods、断点续跑时优先补采失败 OD；
3. gapfill 补采外延：走 UTM 平面投影后，经度方向（高纬度）外延距离不再受 1°≈111km 近似拖累；
4. coords.project_geom：UTM 投影往返一致、保留 z。
"""
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd  # noqa: E402
from shapely.geometry import LineString, Point  # noqa: E402

from amap_roads import cli, coords, fetch, store  # noqa: E402
from amap_roads.config import Config  # noqa: E402


def _ok_data():
    return {"status": "1", "route": {"paths": [{"steps": [
        {"polyline": "114.0,22.0;114.0005,22.0", "road_name": "A", "step_distance": "50"}
    ]}]}}


def _mk_ods(n=3):
    return [
        {"origin": (114.0 + i * 0.001, 22.0),
         "destination": (114.0 + i * 0.001 + 0.0005, 22.0),
         "waypoints": []}
        for i in range(n)
    ]


# ---------- 失败重试（fetch.request_once_with_retry） ----------

def test_retry_recovers_after_transient_errors():
    calls = {"n": 0}

    def fake_request_once(*a, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("network down")
        return "fp", _ok_data(), False

    with mock.patch.object(fetch, "request_once", side_effect=fake_request_once):
        fp, data, cached = fetch.request_once_with_retry(
            "k", (114.0, 22.0), (114.001, 22.0), [], "cache",
            retries=3, backoff_base=0.0,
        )
    assert calls["n"] == 3, f"前两次失败后应重试成功，实际调用 {calls['n']} 次"
    assert data["status"] == "1" and not cached


def test_retry_exhausts_and_raises():
    calls = {"n": 0}

    def fake_request_once(*a, **kw):
        calls["n"] += 1
        raise RuntimeError("boom")

    with mock.patch.object(fetch, "request_once", side_effect=fake_request_once):
        with pytest.raises(RuntimeError):
            fetch.request_once_with_retry(
                "k", (114.0, 22.0), (114.001, 22.0), [], "cache",
                retries=2, backoff_base=0.0,
            )
    assert calls["n"] == 2, f"应恰好重试 retries=2 次，实际 {calls['n']} 次"


# ---------- 失败 OD 记录 + 续跑补采 ----------

def test_failed_ods_recorded_and_resumed(tmp_path):
    cfg = Config()
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.retry_times = 1
    cfg.retry_backoff = 0.0
    ods = _mk_ods(3)

    def fake_fail_idx1(key, origin, destination, waypoints, cache_dir,
                       strategy, show_fields, timeout, retries, backoff_base):
        if abs(origin[0] - 114.001) < 1e-9:  # idx=1 失败
            raise RuntimeError("network down")
        return f"fp_{origin[0]}", _ok_data(), False

    with mock.patch.object(fetch, "request_once_with_retry", side_effect=fake_fail_idx1):
        steps = cli._run_request_loop(cfg, ["k1"], ods, slot="main")

    assert len(steps) == 2, f"idx1 失败应跳过，仅 idx0/idx2 产出步骤，实际 {len(steps)}"
    ck = store.load_checkpoint(cfg.cache_dir, "main")
    assert ck["failed_ods"] == [1], f"failed_ods 应记录 idx=1，实际 {ck.get('failed_ods')}"
    assert ck["od_index"] == 3

    # 续跑：od_index 已到末尾但 failed_ods 非空 → 只补采 idx=1，不清空重跑
    def fake_all_ok(key, origin, destination, waypoints, cache_dir,
                    strategy, show_fields, timeout, retries, backoff_base):
        return f"fp_{origin[0]}", _ok_data(), False

    with mock.patch.object(fetch, "request_once_with_retry", side_effect=fake_all_ok):
        steps2 = cli._run_request_loop(cfg, ["k1"], ods, slot="main")

    assert len(steps2) == 1, f"续跑应只补采失败的 idx1（1 个步骤），实际 {len(steps2)}"
    ck2 = store.load_checkpoint(cfg.cache_dir, "main")
    assert ck2["failed_ods"] == [], "补采成功后 failed_ods 应清空"


# ---------- 米↔度投影换算（gapfill 补采外延精度） ----------

def test_gapfill_projection_eastwest_accuracy():
    from pyproj import Geod

    from amap_roads.gapfill import build_gap_ods

    # 45°N 东西向 link，悬挂端点在两端；测西端向西外延 200m 的经度精度。
    # 旧实现按 1°≈111km 近似，经度方向在 45°N 误差约 29%（~58m）；投影版应贴近椭球参考值。
    link = gpd.GeoDataFrame(
        {"from_node": [1], "to_node": [2],
         "geometry": [LineString([(114.0, 45.0), (114.01, 45.0)])]},
        crs="EPSG:4326",
    )
    node = gpd.GeoDataFrame(
        {"node_id": [1, 2], "geometry": [Point(114.0, 45.0), Point(114.01, 45.0)]},
        crs="EPSG:4326",
    )
    ods = build_gap_ods(link, node, extend_m=200.0, gap_center=False, max_pairs=1)
    o = ods[0]["origin"]  # gap_center=False：外延点 → 原端点，origin 为向西外延点

    g = Geod(ellps="WGS84")
    lon_ref, lat_ref, _ = g.fwd(114.0, 45.0, 270, 200)  # 向西 200m 的参考点
    assert abs(o[0] - lon_ref) < 0.0001, f"经度外延应贴近投影/椭球参考 {lon_ref}，实际 {o[0]}"
    assert abs(o[1] - lat_ref) < 0.0001


# ---------- 投影工具（coords） ----------

def test_project_geom_roundtrip_and_z():
    g = LineString([(114.0, 22.0), (114.01, 22.0)])
    fwd, inv = coords.make_utm_transformer(114.0)
    proj = coords.project_geom(g, fwd)
    back = coords.project_geom(proj, inv)
    # 往返后坐标应接近原值（UTM 投影 + 反投影无损）
    assert abs(back.coords[0][0] - 114.0) < 1e-9
    assert abs(back.coords[1][1] - 22.0) < 1e-9

    g3 = LineString([(114.0, 22.0, 1.0), (114.01, 22.0, 2.0)])
    proj3 = coords.project_geom(g3, fwd)
    assert proj3.has_z, "投影应保留 z 坐标"
    assert proj3.coords[0][2] == pytest.approx(1.0)
