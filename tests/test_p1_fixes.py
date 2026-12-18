"""P1 四项完善（分块采集 / tmcs-navi 消费 / 方向归一化 / 路名主名）的回归测试。

覆盖：
1. P1-1 分块采集：sampling.chunk_cells 切块；cli._run_chunked 用 mock 逐块结果验证 merge_nets 接线；
2. P1-2 tmcs/navi/cost 消费：parse 抽取 action/road_type/tmc_status；dedup 聚合到 segment；
3. P1-3 方向证据归一化：同请求（同指纹）多候选路径重叠段 fwd/bwd 只计一次；
4. P1-4 路名主名：pick_primary_label 频次优先、并列取更短/字典序；冲突不再留空。
"""
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import geopandas as gpd  # noqa: E402
from shapely.geometry import LineString, Point  # noqa: E402

from amap_roads import cli, dedup, merge, parse, sampling  # noqa: E402
from amap_roads.config import Config  # noqa: E402
from amap_roads.parse import RawStep  # noqa: E402


def _mk_step(polyline, road_name="", source_id="s", action="", road_type="", tmc_status=""):
    return RawStep(polyline=polyline, road_name=road_name, step_distance=0.0,
                   source_id=source_id, path_index=0, step_index=0,
                   action=action, road_type=road_type, tmc_status=tmc_status)


# ---------- P1-4：路名主名选择 ----------

def test_pick_primary_label_majority():
    assert dedup.pick_primary_label({"深南大道": 3, "深南大道辅路": 1}) == "深南大道"


def test_pick_primary_label_tie_shorter_then_lexicographic():
    # 频次并列：更短优先
    assert dedup.pick_primary_label({"深南大道": 1, "深南大道辅路": 1}) == "深南大道"
    # 频次并列且等长：字典序更小者
    assert dedup.pick_primary_label({"深南大道": 1, "深南西路": 1}) == "深南大道"


def test_pick_primary_label_ignores_empty():
    assert dedup.pick_primary_label({"": 5, "路A": 1}) == "路A"
    assert dedup.pick_primary_label(["", ""]) == ""


def test_dedup_road_name_no_longer_empty_on_conflict():
    a = _mk_step([(0, 0), (10, 0)], "路A", "a")
    c = _mk_step([(5, 0), (15, 0)], "路C", "c")
    gdf = dedup.dedup_to_segments([a, c], None)
    # 重叠段路名冲突：主名取并列中字典序更小者，不再留空
    overlap = gdf[gdf["road_names"] == "路A,路C"]
    assert len(overlap) == 1
    assert overlap.iloc[0]["road_name"] in ("路A", "路C")
    assert "" not in set(gdf["road_name"])


# ---------- P1-3：方向证据归一化 ----------

def test_direction_normalized_by_fingerprint():
    # 同一请求（指纹 fp）的两条候选路径重叠同一段，方向只计一次
    p1 = _mk_step([(0, 0), (10, 0)], "路A", "fp:0:0")
    p2 = _mk_step([(0, 0), (10, 0)], "路A", "fp:1:0")
    gdf = dedup.dedup_to_segments([p1, p2], None)
    assert int(gdf["fwd_count"].sum()) == 1, "同请求多路径重叠段应只计一次正向证据"
    assert int(gdf["bwd_count"].sum()) == 0

    # 不同请求（不同指纹）各自计一次
    q = _mk_step([(0, 0), (10, 0)], "路A", "fp2:0:0")
    gdf2 = dedup.dedup_to_segments([p1, q], None)
    assert int(gdf2["fwd_count"].sum()) == 2


def test_direction_normalization_incremental_matches_full():
    base = [
        _mk_step([(0, 0), (10, 0)], "路A", "fp:0:0"),
        _mk_step([(0, 0), (10, 0)], "路A", "fp:1:0"),  # 同请求另一路径
    ]
    new = [_mk_step([(10, 0), (15, 0)], "路A", "fp2:0:0")]
    full = dedup.dedup_to_segments(base + new, None)
    prev, merged = dedup.dedup_to_segments(base, None, return_merged=True)
    incr, _ = dedup.dedup_incremental(prev, merged, new, None)
    assert int(full["fwd_count"].sum()) == int(incr["fwd_count"].sum())
    assert int(full["bwd_count"].sum()) == int(incr["bwd_count"].sum())


# ---------- P1-2：tmcs / navi / cost 消费 ----------

def test_parse_extracts_navi_tmcs():
    data = {"status": "1", "route": {"paths": [{"steps": [
        {"polyline": "114.0,22.0;114.01,22.0", "road_name": "路A", "step_distance": "100",
         "navi": {"action": "左转", "assistant_action": "进入主路"},
         "tmcs": [{"tmc_status": "拥堵", "tmc_distance": "60"},
                  {"tmc_status": "畅通", "tmc_distance": "40"}]},
    ]}]}}
    steps = parse.parse_response(data, "fp")
    assert len(steps) == 1
    s = steps[0]
    assert s.action == "左转"
    assert s.road_type == "主路"
    assert s.tmc_status == "拥堵"  # 按 tmc_distance 加权取主导


def test_assistant_action_mapping():
    assert parse.assistant_action_to_road_type("进入匝道") == "匝道"
    assert parse.assistant_action_to_road_type("进入隧道") == "隧道"
    assert parse.assistant_action_to_road_type("沿辅路行驶") == "辅路"
    assert parse.assistant_action_to_road_type("到达目的地") == ""
    assert parse.assistant_action_to_road_type("") == ""


def test_dedup_aggregates_categorical_attributes():
    a = _mk_step([(0, 0), (10, 0)], "路A", "a", action="直行", road_type="主路", tmc_status="畅通")
    b = _mk_step([(0, 0), (10, 0)], "路A", "b", action="直行", road_type="主路", tmc_status="畅通")
    c = _mk_step([(5, 0), (15, 0)], "路C", "c", action="左转", road_type="匝道", tmc_status="拥堵")
    gdf = dedup.dedup_to_segments([a, b, c], None)
    # 纯 A 段：直行/主路/畅通
    only_a = gdf[(gdf.geometry.apply(lambda g: g.bounds[2]) <= 5.0)]
    assert set(only_a["action"]) == {"直行"}
    assert set(only_a["road_type"]) == {"主路"}
    assert set(only_a["tmc_status"]) == {"畅通"}


# ---------- P1-1：分块采集 ----------

def test_chunk_cells_grid():
    cells = sampling.chunk_cells((0.0, 0.0, 1.0, 1.0), 2, 0.0)
    assert len(cells) == 4
    assert cells[0] == (0.0, 0.0, 0.5, 0.5)
    # 右下角块
    assert cells[3] == (0.5, 0.5, 1.0, 1.0)


def test_chunk_cells_overlap():
    cells = sampling.chunk_cells((0.0, 0.0, 1.0, 1.0), 2, 0.1)
    # 右上块外扩后左下角为 (0.5-0.1, 0.5-0.1)
    assert cells[0][2] == pytest.approx(0.6)  # x1 外扩
    assert cells[0][0] == pytest.approx(-0.1)


def test_merge_nets_preserves_new_columns():
    def _net():
        link = gpd.GeoDataFrame({
            "link_id": [1], "from_node": [1], "to_node": [2], "dir": [1],
            "length": [100.0], "road_name": ["路A"], "road_names": ["路A"],
            "source_ids": ["s1"], "action": ["直行"], "road_type": ["主路"],
            "tmc_status": ["畅通"],
            "geometry": [LineString([(114.0, 22.0), (114.001, 22.0)])],
        }, crs="EPSG:4326")
        node = gpd.GeoDataFrame({
            "node_id": [1, 2],
            "geometry": [Point(114.0, 22.0), Point(114.001, 22.0)],
        }, crs="EPSG:4326")
        return link, node

    mlk, _ = merge.merge_nets([_net(), _net()])
    assert len(mlk) == 1  # 完全重叠，几何去重为 1
    assert mlk.iloc[0]["action"] == "直行"
    assert mlk.iloc[0]["road_type"] == "主路"
    assert mlk.iloc[0]["tmc_status"] == "畅通"


def test_run_chunked_wires_merge(tmp_path):
    cfg = Config()
    cfg.chunk_num = 2
    cfg.execute = True
    cfg.bbox = (114.0, 22.0, 114.02, 22.02)
    from shapely.geometry import box
    cfg.polygon = box(*cfg.bbox)
    cfg.output = str(tmp_path / "out")
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.clean_boundary_isolates = False
    cfg.clean_geometry = True
    cfg.min_link_length_m = 0.0

    # 两块返回同一条重叠道路（坐标一致），验证 merge_nets 去重接边
    def _fake_scope(chunk_cfg, keys, slot_prefix="", do_boundary_clean=True):
        link = gpd.GeoDataFrame({
            "link_id": [1], "from_node": [1], "to_node": [2], "dir": [1],
            "length": [100.0], "road_name": ["路A"], "road_names": ["路A"],
            "source_ids": ["s1"], "action": ["直行"], "road_type": ["主路"],
            "tmc_status": ["畅通"],
            "geometry": [LineString([(114.0, 22.0), (114.001, 22.0)])],
        }, crs="EPSG:4326")
        node = gpd.GeoDataFrame({
            "node_id": [1, 2],
            "geometry": [Point(114.0, 22.0), Point(114.001, 22.0)],
        }, crs="EPSG:4326")
        return cli._ScopeResult(link, node, None, None)

    with mock.patch.object(cli, "_run_scope", side_effect=_fake_scope):
        rc = cli.run(cfg, ["k"])

    assert rc == 0
    out_link = os.path.join(cfg.output, "links.geojson")
    assert os.path.exists(out_link)
    # 两块同一条路 → 合并后仅 1 条 link、2 个 node
    merged = gpd.read_file(out_link)
    assert len(merged) == 1
