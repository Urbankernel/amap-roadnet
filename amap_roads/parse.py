"""响应解析（M3）。

把高德 v5 驾车规划响应解析为原始步骤（RawStep）：
`route.paths[].steps[]`，坐标串 `polyline`（分号分隔），路名 `road_name`、
距离 `step_distance`。`polyline`/`cost`/`navi`/`tmcs` 等字段需请求时带 `show_fields` 才返回。

除几何与路名外，还抽取多类「零额外配额」属性（数据已在响应里，只是此前未消费）：
- `action`：导航转向动作（`navi.action`，如 直行/左转/右转/靠左/进入环岛）；
- `road_type`：由 `navi.assistant_action` 归一化的道路类型（主路/辅路/匝道/隧道/轮渡/岔路/转向专用道）；
- `tmc_status`：该步骤主导拥堵状态（`tmcs[].tmc_status`，按 `tmc_distance` 加权，畅通/缓行/拥堵/严重拥堵/未知）；
- `duration` / `tolls` / `toll_distance` / `toll_road`：来自 `cost` 的耗时/收费/收费里程/收费路段（原始步骤属性，
  后续按 min/max 聚合，不做累加，避免子段重叠重复计数）；
- `orientation`（朝向，如 东/南/西/北/东北/…）与 `instruction`（完整导航指令文本）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

Point2D = Tuple[float, float]


def _to_float_or_none(v: Any) -> Optional[float]:
    """把字符串/数值安全转为 float；缺失或非法返回 None。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass
class RawStep:
    polyline: List[Point2D]        # 有序坐标串 [(lng, lat), ...]，GCJ-02
    road_name: str                 # 路名（可能为空）
    step_distance: float           # 步骤距离（米），可能为 0
    source_id: str                 # 来源编号：请求指纹:路径序号:步骤序号
    path_index: int
    step_index: int
    action: str = ""               # navi.action：转向动作（直行/左转/右转/...）
    road_type: str = ""            # 由 navi.assistant_action 归一化的道路类型（主路/辅路/匝道/...）
    tmc_status: str = ""           # 该步骤主导拥堵状态（按 tmc_distance 加权）
    duration: Optional[float] = None       # cost.duration：耗时（秒）
    tolls: Optional[float] = None          # cost.tolls：收费（元）
    toll_distance: Optional[float] = None  # cost.toll_distance：收费里程（米）
    toll_road: str = ""            # cost.toll_road：收费路段名
    orientation: str = ""          # 朝向（东/南/西/北/东北/西北/东南/西南）
    instruction: str = ""          # 完整导航指令文本（如「沿唐山路向东行驶143米左转」）


# navi.assistant_action → 归一化道路类型。未列出的动作（含 到达途经地/到达目的地 等端点动作）归为空。
ASSISTANT_ACTION_ROAD_TYPE: Dict[str, str] = {
    "进入主路": "主路",
    "沿主路行驶": "主路",
    "沿当前道路行驶": "主路",
    "进入辅路": "辅路",
    "沿辅路行驶": "辅路",
    "进入匝道": "匝道",
    "进入隧道": "隧道",
    "进入轮渡": "轮渡",
    "驶离轮渡": "轮渡",
    "进入左岔路": "岔路",
    "进入右岔路": "岔路",
    "进入中间岔道": "岔路",
    "进入左侧道路": "岔路",
    "进入右侧道路": "岔路",
    "进入左转专用道": "转向专用道",
    "进入右转专用道": "转向专用道",
}


def assistant_action_to_road_type(assistant_action: str) -> str:
    """把 `navi.assistant_action` 归一化为道路类型；未知动作返回空串。"""
    return ASSISTANT_ACTION_ROAD_TYPE.get(assistant_action or "", "")


def dominant_tmc_status(tmcs: List[Dict[str, Any]]) -> str:
    """从 `tmcs` 列表取主导拥堵状态（按 `tmc_distance` 累计长度加权）。

    空列表 / 无有效距离时返回空串。
    """
    totals: Dict[str, float] = {}
    for t in tmcs or []:
        status = (t.get("tmc_status") or "").strip()
        if not status:
            continue
        try:
            dist = float(t.get("tmc_distance") or 0)
        except (TypeError, ValueError):
            dist = 0.0
        totals[status] = totals.get(status, 0.0) + dist
    if not totals:
        return ""
    return max(totals, key=totals.get)


def parse_response(data: Dict[str, Any], source_id_prefix: str) -> List[RawStep]:
    """解析一次请求的响应，返回全部有效原始步骤。业务失败（status != '1'）返回空。"""
    steps: List[RawStep] = []
    if not isinstance(data, dict) or str(data.get("status")) != "1":
        return steps

    route = data.get("route") or {}
    for pi, path in enumerate(route.get("paths") or []):
        for si, step in enumerate(path.get("steps") or []):
            poly_str = step.get("polyline") or ""
            if not poly_str:
                continue
            coords: List[Point2D] = []
            for token in poly_str.split(";"):
                try:
                    lng_s, lat_s = token.split(",")
                    coords.append((float(lng_s), float(lat_s)))
                except ValueError:
                    continue
            if len(coords) < 2:
                continue

            road_name = step.get("road_name") or ""
            try:
                step_distance = float(step.get("step_distance") or 0)
            except (TypeError, ValueError):
                step_distance = 0.0

            navi = step.get("navi") or {}
            action = str(navi.get("action") or "")
            road_type = assistant_action_to_road_type(str(navi.get("assistant_action") or ""))
            tmc_status = dominant_tmc_status(step.get("tmcs") or [])

            cost = step.get("cost") or {}
            duration = _to_float_or_none(cost.get("duration"))
            tolls = _to_float_or_none(cost.get("tolls"))
            toll_distance = _to_float_or_none(cost.get("toll_distance"))
            toll_road = str(cost.get("toll_road") or "")
            orientation = str(step.get("orientation") or "")
            instruction = str(step.get("instruction") or "")

            steps.append(RawStep(
                polyline=coords,
                road_name=str(road_name),
                step_distance=step_distance,
                source_id=f"{source_id_prefix}:{pi}:{si}",
                path_index=pi,
                step_index=si,
                action=action,
                road_type=road_type,
                tmc_status=tmc_status,
                duration=duration,
                tolls=tolls,
                toll_distance=toll_distance,
                toll_road=toll_road,
                orientation=orientation,
                instruction=instruction,
            ))
    return steps
