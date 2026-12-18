"""P2 两项完善（网络层 mock 测试 / estimate 边界测试 / UTM 跨带）的回归测试。

覆盖：
1. fetch 网络层：build_params / fmt_point / is_key_error / err_hint / request_once
   （缓存命中、成功落缓存、业务错误不落缓存、HTTP 错误抛异常、limiter 调用）、RateLimiter；
2. estimate 边界：多阶段间距、random OD、加密对照改用实际最细间距；
3. UTM 带号统一与跨带检测：coords.utm_zone / spans_multiple_utm_zones / topo._pick_utm_epsg。
"""
import os
import sys
from unittest import mock

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from amap_roads import coords, estimate, fetch, store, topo  # noqa: E402
from amap_roads.config import Config  # noqa: E402


# ---------- fetch：参数构造与错误判定 ----------

def test_fmt_point():
    assert fetch.fmt_point((114.0, 22.0)) == "114.000000,22.000000"
    assert fetch.fmt_point((114.123456789, 22.5)) == "114.123457,22.500000"


def test_build_params_basic():
    p = fetch.build_params("K", (114.0, 22.0), (114.5, 22.5))
    assert p["key"] == "K"
    assert p["origin"] == "114.000000,22.000000"
    assert p["destination"] == "114.500000,22.500000"
    assert p["strategy"] == "32"
    assert "waypoints" not in p


def test_build_params_with_waypoints():
    p = fetch.build_params("K", (114.0, 22.0), (114.5, 22.5),
                           [(114.1, 22.1), (114.2, 22.2)])
    assert p["waypoints"] == "114.100000,22.100000;114.200000,22.200000"


def test_is_key_error():
    assert fetch.is_key_error({"status": "1"}) is False
    assert fetch.is_key_error({"status": "0", "infocode": "10001"}) is True   # key 无效
    assert fetch.is_key_error({"status": "0", "infocode": "10019"}) is True   # 日配额超限
    assert fetch.is_key_error({"status": "0", "infocode": "30001"}) is False  # 参数错误非 key 类
    assert fetch.is_key_error("not-a-dict") is True


def test_err_hint():
    assert fetch.err_hint({"infocode": "10001", "info": "INVALID_USER_KEY"}) == \
        "infocode=10001 info=INVALID_USER_KEY"
    assert fetch.err_hint("x") == "无响应体"


# ---------- fetch：request_once ----------

def _fake_resp(json_body, raise_for_status=None):
    resp = mock.MagicMock()
    resp.json.return_value = json_body
    resp.raise_for_status.side_effect = raise_for_status
    return resp


def test_request_once_cache_hit(tmp_path):
    cache = str(tmp_path / "cache")
    with mock.patch.object(store, "load_response", return_value={"status": "1"}), \
            mock.patch("requests.get") as mg:
        fp, data, cached = fetch.request_once(
            "k", (114.0, 22.0), (114.001, 22.0), [], cache)
    assert cached is True
    assert data["status"] == "1"
    mg.assert_not_called()  # 命中缓存不发请求


def test_request_once_success_saves_cache(tmp_path):
    cache = str(tmp_path / "cache")
    with mock.patch.object(store, "load_response", return_value=None), \
            mock.patch("requests.get", return_value=_fake_resp({"status": "1", "route": {}})) as mg:
        fp, data, cached = fetch.request_once(
            "k", (114.0, 22.0), (114.001, 22.0), [], cache)
    assert cached is False
    assert data["status"] == "1"
    mg.assert_called_once()
    # 成功响应应落缓存
    assert os.path.exists(os.path.join(cache, "responses", fp + ".json"))


def test_request_once_business_error_not_cached(tmp_path):
    cache = str(tmp_path / "cache")
    body = {"status": "0", "infocode": "30001", "info": "参数错误"}
    with mock.patch.object(store, "load_response", return_value=None), \
            mock.patch("requests.get", return_value=_fake_resp(body)):
        fp, data, cached = fetch.request_once(
            "k", (114.0, 22.0), (114.001, 22.0), [], cache)
    assert cached is False
    assert data["status"] == "0"
    # 业务失败不落缓存，便于调用方切换 key 重试
    assert not os.path.exists(os.path.join(cache, "responses", fp + ".json"))


def test_request_once_http_error_raises():
    resp = _fake_resp({}, raise_for_status=requests.HTTPError("500"))
    with mock.patch.object(store, "load_response", return_value=None), \
            mock.patch("requests.get", return_value=resp):
        with pytest.raises(requests.HTTPError):
            fetch.request_once("k", (114.0, 22.0), (114.001, 22.0), [], "cache")


def test_request_once_limiter_waits(tmp_path):
    cache = str(tmp_path / "cache")
    limiter = mock.MagicMock()
    with mock.patch.object(store, "load_response", return_value=None), \
            mock.patch("requests.get", return_value=_fake_resp({"status": "1", "route": {}})):
        fetch.request_once("k", (114.0, 22.0), (114.001, 22.0), [], cache, limiter=limiter)
    limiter.wait.assert_called_once()


def test_rate_limiter_min_interval():
    assert fetch.RateLimiter(2.0).min_interval == pytest.approx(0.5)
    assert fetch.RateLimiter(0).min_interval == 0.0
    assert fetch.RateLimiter(-1).min_interval == 0.0


# ---------- estimate：多阶段 / random OD / 加密对照基准 ----------

def test_estimate_random_od():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.05, 22.05)
    cfg.od_mode = "random"
    cfg.random_od_num = 7
    est = estimate.estimate_requests(cfg)
    assert est.base_requests == 7
    assert est.total_requests == 7  # 默认 connectivity_queries=0


def test_estimate_multi_stage():
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.05, 22.05)
    cfg.spacing_stages = [0.02, 0.01]
    cfg.connectivity_queries = 3
    est = estimate.estimate_requests(cfg)
    assert len(est.stages) == 2
    assert est.base_requests == est.stages[0].base_requests + est.stages[1].base_requests
    assert est.gap_requests == 3
    assert est.total_requests == est.base_requests + 3


def test_estimate_refinement_uses_finest_spacing():
    # spacing_deg（默认大间距）被 spacing_stages 覆盖时，加密对照应基于最细间距 0.01 减半 = 0.005，
    # 而非默认 spacing_deg=0.05 减半 = 0.025。
    cfg = Config()
    cfg.bbox = (114.0, 22.0, 114.05, 22.05)
    cfg.spacing_deg = 0.05
    cfg.spacing_stages = [0.02, 0.01]
    est = estimate.estimate_requests(cfg)
    report = estimate.format_report(est, cfg, key_quota=150000)
    assert "0.005" in report
    assert "0.025" not in report


# ---------- UTM 带号统一与跨带检测 ----------

def test_utm_zone():
    assert coords.utm_zone(114.0) == 50
    assert coords.utm_zone(120.0) == 51
    assert coords.utm_zone(0.0) == 31


def test_utm_zone_clamp():
    assert coords.utm_zone(180.0) == 60   # 61 -> clamp 60
    assert coords.utm_zone(-180.0) == 1


def test_utm_epsg_for_lng_northern():
    assert coords.utm_epsg_for_lng(114.0) == 32650


def test_pick_utm_epsg_matches_coords():
    assert topo._pick_utm_epsg(114.0) == coords.utm_epsg_for_lng(114.0)
    assert topo._pick_utm_epsg(121.0) == 32651


def test_spans_multiple_utm_zones():
    assert coords.spans_multiple_utm_zones(119.0, 121.0) is True   # 跨 50/51 带
    assert coords.spans_multiple_utm_zones(114.0, 119.0) is False  # 同一 50 带
