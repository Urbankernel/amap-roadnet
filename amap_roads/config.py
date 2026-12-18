"""运行配置数据类与配置文件加载。

支持两种运行方式（与 amap-poi-fetcher 一致）：
1. 读取 YAML 配置文件运行（默认 `config/config.yaml`，可用 `-c` 指定其它文件）；
2. 命令行参数直接传入，并可覆盖配置文件（CLI 优先级高于 YAML）。

`collect` 与 `optimize` 两个子命令的可配置参数均在 YAML 配置文件中设置：
- `collect`：范围（study_area）、采样（sampling）、接口（api）、拓扑（topology）、
  边界（boundary）、补采（gapfill）、运行方式（run）、输出（outputs）等段；
- `optimize`：输入路网与优化参数（optimize 段）。

Key 不落盘不写日志，获取优先级：
`--ask-key` 交互输入 > 环境变量 `AMAP_KEY` > 外部文件 `keys.txt`（由 `keys.file`
指定，位于配置文件同目录）> YAML 的 `keys.key` 单值。支持多 key 轮换。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Config:
    # 范围输入（admin / bbox / file 三选一）
    scope_type: str = "bbox"            # bbox | admin | file
    city: str = ""                      # admin：城市名称（如「深圳市」）
    adcode: str = ""                    # admin：行政区编码（如 440300）
    scope_file: str = ""                # file：面要素文件路径（GeoJSON / Shapefile / GPKG）
    scope_coord: str = "gcj02"          # file 输入坐标系：gcj02（已是火星坐标，不转换）| wgs84（转 GCJ-02）
    bbox: Optional[Tuple[float, float, float, float]] = None  # bbox：(min_lng, min_lat, max_lng, max_lat)，GCJ-02
    polygon: Optional[object] = None    # 解析后的范围多边形（运行时填充，shapely 几何）
    admin_info: Optional[Dict] = None   # admin：行政区查询返回的元信息（name/adcode/level 等），运行时填充

    # key：优先 ask-key / 环境变量 / keys.txt 文件 / keys.key
    key: str = ""                          # 单 key（向后兼容）
    key_file: str = ""                     # 外部 key 文件名（相对配置文件目录），每行一个 key
    keys: List[str] = field(default_factory=list)  # 运行时加载的 key 列表（多 key 轮换）

    # 采集控制
    cache_dir: str = ".amap-cache/default"
    output: str = "outputs/roads"
    budget: int = 0                       # 运行时硬预算：本次最多实际发出的请求数（0=不限）。防止配额意外打爆

    # 采样与 OD
    spacing_deg: float = 0.005            # 格网间距（度），约 555m（纬度方向）
    spacing_stages: List[float] = field(default_factory=list)  # 多阶段间距（度），先粗后细，如 [0.018, 0.009, 0.0045]
    max_waypoints: int = 10               # 单次请求途经点上限
    interleave_zones: int = 0             # 分散执行：OD 分区交错数量（0=顺序执行；>0 按 zone 轮转，配额耗尽时覆盖面更均匀）
    od_mode: str = "snake"                # OD 构造模式：snake（蛇形途经点，默认）| random（随机 OD，od_num 驱动覆盖）
    random_od_num: int = 0                # od_mode=random 时的随机 OD 数量（0 时回退到蛇形）
    random_seed: int = 0                  # 随机 OD 种子（0=不固定，每次不同）

    # 接口参数（高德 v5 路线规划2.0）
    strategy: str = "32"
    show_fields: str = "polyline,cost,navi,tmcs"
    timeout: float = 10.0

    # 拓扑
    plain_crs: Optional[str] = None       # 平面投影，默认按中心经度自动选 6° 带 UTM
    snap_buffer_m: float = 0.0            # 端点吸附距离（米），>0 时启用联通性修复
    merge_links: bool = True              # 同向共线路段合并（拓扑优化，解决 link==segment 偏碎）
    merge_angle_threshold: float = 40.0   # 合并夹角阈值（度），偏离共线小于该值视为同路
    merge_accu_length: Optional[float] = None  # 合并累计长度上限（米），None 不限制
    merge_double_links: bool = True       # 合并连接相同两节点的重复/双向 link

    # 几何清洗（导出前）
    clean_geometry: bool = True           # 是否清洗几何（剔除无效/退化/零长 link + 清理孤立 node + 重映射 ID）
    min_link_length_m: float = 1.0        # 清洗时剔除长度小于该值（米）的退化 link

    # 边界处理
    boundary_buffer_m: float = 0.0        # 范围外扩（米）
    clean_boundary_isolates: bool = False  # 是否清理孤立边界分量（预留）

    # 补采
    connectivity_queries: int = 0         # 每轮补采最多安排的补采查询数
    gap_extend_m: float = 200.0           # 单级缺口外延距离（米）
    gap_extend_levels: List[float] = field(default_factory=lambda: [120.0, 250.0])  # 分级外延（米），依次补采
    gap_center: bool = True               # 缺口居中：OD 起终点在缺口两侧，让缺口位于行程中间
    incremental_dedup: bool = True        # 补采增量去重：只对新增段做几何合并 + 继承旧属性，避免全量重跑
    junction_gap: bool = False            # 路口缺口补采：同名直行道路在路口断开的悬挂端点对
    junction_max_dist_m: float = 150.0    # 路口缺口：两个悬挂端点间的最大距离（米）
    junction_angle_threshold: float = 40.0  # 路口缺口：缺口方向共线夹角阈值（度）
    junction_extend_m: float = 120.0      # 路口缺口：OD 两端沿已有路回延距离（米）

    # 采样收益监控
    monitor_interval: int = 0             # 每 N 次请求记录一次去重长度快照（0=关闭，仅累计原始长度）

    # dedup 结果缓存
    dedup_cache: bool = True              # 按（步骤指纹 + 裁剪范围）缓存去重结果，改后处理参数重跑时秒过

    # 计算分块（去重/拓扑阶段）
    compute_chunk_m: float = 0.0          # 去重切分的计算分块边长（米）；0=不分块（全量 unary_union）。大范围建议 5000

    # 运行方式
    execute: bool = False                 # False 时只预览计划
    ask_key: bool = False
    multi_core: bool = False              # 预留：多核并行逆向（请求仍串行限频）
    core_num: int = 1
    chunk_num: int = 1                    # 分块采集：每边分块数（1=不分块；2=2×2=4 块，逐块采集后 merge_nets 合并）
    chunk_overlap_m: float = 0.0          # 分块重叠外扩（米）；0=自动取最细格网间距，保证边界道路被相邻块重复采到
    fetch_workers: int = 1                # 并发抓取线程数（1=串行；>1 用线程池并发，配合多 key 分摊）
    fetch_qps: float = 2.0                # 并发抓取时全局限频（次/秒），保守默认，规避高德限频/封禁
    retry_times: int = 3                  # 网络/HTTP 类错误重试次数（每个 key 总尝试次数，含首次）
    retry_backoff: float = 1.0            # 重试退避基座（秒），指数退避 base*2^i

    # 输出
    fmt: str = "geojson"                  # geojson | shp | both

    # 路网优化（optimize 子命令）
    optimize_links: str = ""              # 输入 link 路网文件（GeoJSON / Shapefile），必填
    optimize_nodes: str = ""              # 输入 node 文件（可选，空则从 link 几何重建端点拓扑）
    min_branch_m: float = 0.0             # 悬挂短枝修剪阈值（米），0=不修剪
    angle_threshold: float = 40.0         # 去伪节点共线夹角阈值（度）
    remove_pseudo: bool = False           # 是否去伪节点（合并 degree=2 中间节点处共线 link）
    dedup_duplicates: bool = False        # 自动去重：合并同一端点对、dir=双向(0)的冗余 link
    merge_bidirectional: bool = False     # 去重时是否把 dir=1/-1 单向双线也压成单线


def load_yaml(path: str) -> Dict[str, Any]:
    """读取 YAML 配置文件，返回字典（缺失/空文件返回空 dict）。"""
    import yaml

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data or {}


def config_from_dict(data: Dict[str, Any]) -> Config:
    """把 YAML 配置字典转换为 Config（未提供的字段保持默认值）。"""
    cfg = Config()
    if not data:
        return cfg

    keys = data.get("keys") or {}
    cfg.key = str(keys.get("key") or "")
    cfg.key_file = str(keys.get("file") or "")

    study = data.get("study_area") or {}
    if study.get("type"):
        cfg.scope_type = str(study["type"])
    if study.get("city"):
        cfg.city = str(study["city"])
    if study.get("adcode"):
        cfg.adcode = str(study["adcode"])
    if study.get("bbox"):
        cfg.bbox = tuple(float(x) for x in study["bbox"])
    if study.get("file"):
        cfg.scope_file = str(study["file"])
    if study.get("coord"):
        cfg.scope_coord = str(study["coord"]).lower()

    sampling = data.get("sampling") or {}
    if sampling.get("spacing") is not None:
        sp = sampling["spacing"]
        if isinstance(sp, (list, tuple)):           # 列表 → 多阶段（先粗后细）
            cfg.spacing_stages = [float(x) for x in sp]
        else:
            cfg.spacing_deg = float(sp)
    if sampling.get("spacing_stages") is not None:
        cfg.spacing_stages = [float(x) for x in sampling["spacing_stages"]]
    if sampling.get("max_waypoints") is not None:
        cfg.max_waypoints = int(sampling["max_waypoints"])
    if sampling.get("interleave_zones") is not None:
        cfg.interleave_zones = int(sampling["interleave_zones"])
    if sampling.get("od_mode") is not None:
        cfg.od_mode = str(sampling["od_mode"]).lower()
    if sampling.get("random_od_num") is not None:
        cfg.random_od_num = int(sampling["random_od_num"])
    if sampling.get("random_seed") is not None:
        cfg.random_seed = int(sampling["random_seed"])

    api = data.get("api") or {}
    if api.get("strategy") is not None:
        cfg.strategy = str(api["strategy"])
    if api.get("show_fields") is not None:
        cfg.show_fields = str(api["show_fields"])
    if api.get("timeout") is not None:
        cfg.timeout = float(api["timeout"])

    topology = data.get("topology") or {}
    if topology.get("plain_crs"):
        cfg.plain_crs = str(topology["plain_crs"])
    if topology.get("snap_buffer_m") is not None:
        cfg.snap_buffer_m = float(topology["snap_buffer_m"])
    if topology.get("merge_links") is not None:
        cfg.merge_links = bool(topology["merge_links"])
    if topology.get("merge_angle_threshold") is not None:
        cfg.merge_angle_threshold = float(topology["merge_angle_threshold"])
    if topology.get("merge_accu_length") is not None:
        cfg.merge_accu_length = float(topology["merge_accu_length"])
    if topology.get("merge_double_links") is not None:
        cfg.merge_double_links = bool(topology["merge_double_links"])
    if topology.get("clean_geometry") is not None:
        cfg.clean_geometry = bool(topology["clean_geometry"])
    if topology.get("min_link_length_m") is not None:
        cfg.min_link_length_m = float(topology["min_link_length_m"])

    boundary = data.get("boundary") or {}
    if boundary.get("buffer_m") is not None:
        cfg.boundary_buffer_m = float(boundary["buffer_m"])
    if boundary.get("clean_isolates") is not None:
        cfg.clean_boundary_isolates = bool(boundary["clean_isolates"])

    gapfill = data.get("gapfill") or {}
    if gapfill.get("connectivity_queries") is not None:
        cfg.connectivity_queries = int(gapfill["connectivity_queries"])
    if gapfill.get("extend_m") is not None:
        cfg.gap_extend_m = float(gapfill["extend_m"])
    if gapfill.get("extend_levels") is not None:
        cfg.gap_extend_levels = [float(x) for x in gapfill["extend_levels"]]
    if gapfill.get("gap_center") is not None:
        cfg.gap_center = bool(gapfill["gap_center"])
    if gapfill.get("incremental_dedup") is not None:
        cfg.incremental_dedup = bool(gapfill["incremental_dedup"])
    if gapfill.get("junction_gap") is not None:
        cfg.junction_gap = bool(gapfill["junction_gap"])
    if gapfill.get("junction_max_dist_m") is not None:
        cfg.junction_max_dist_m = float(gapfill["junction_max_dist_m"])
    if gapfill.get("junction_angle_threshold") is not None:
        cfg.junction_angle_threshold = float(gapfill["junction_angle_threshold"])
    if gapfill.get("junction_extend_m") is not None:
        cfg.junction_extend_m = float(gapfill["junction_extend_m"])

    run = data.get("run") or {}
    if run.get("execute") is not None:
        cfg.execute = bool(run["execute"])
    if run.get("budget") is not None:
        cfg.budget = int(run["budget"])
    if run.get("multi_core") is not None:
        cfg.multi_core = bool(run["multi_core"])
    if run.get("core_num") is not None:
        cfg.core_num = int(run["core_num"])
    if run.get("chunk_num") is not None:
        cfg.chunk_num = int(run["chunk_num"])
    if run.get("chunk_overlap_m") is not None:
        cfg.chunk_overlap_m = float(run["chunk_overlap_m"])
    if run.get("fetch_workers") is not None:
        cfg.fetch_workers = int(run["fetch_workers"])
    if run.get("fetch_qps") is not None:
        cfg.fetch_qps = float(run["fetch_qps"])
    if run.get("retry_times") is not None:
        cfg.retry_times = int(run["retry_times"])
    if run.get("retry_backoff") is not None:
        cfg.retry_backoff = float(run["retry_backoff"])
    if run.get("monitor_interval") is not None:
        cfg.monitor_interval = int(run["monitor_interval"])
    if run.get("dedup_cache") is not None:
        cfg.dedup_cache = bool(run["dedup_cache"])
    if run.get("compute_chunk_m") is not None:
        cfg.compute_chunk_m = float(run["compute_chunk_m"])

    outputs = data.get("outputs") or {}
    if outputs.get("dir"):
        cfg.output = str(outputs["dir"])
    if outputs.get("fmt") is not None:
        cfg.fmt = str(outputs["fmt"])
    if outputs.get("cache_dir"):
        cfg.cache_dir = str(outputs["cache_dir"])

    optimize = data.get("optimize") or {}
    if optimize.get("links"):
        cfg.optimize_links = str(optimize["links"])
    if optimize.get("nodes"):
        cfg.optimize_nodes = str(optimize["nodes"])
    if optimize.get("min_branch_m") is not None:
        cfg.min_branch_m = float(optimize["min_branch_m"])
    if optimize.get("angle_threshold") is not None:
        cfg.angle_threshold = float(optimize["angle_threshold"])
    if optimize.get("remove_pseudo") is not None:
        cfg.remove_pseudo = bool(optimize["remove_pseudo"])
    if optimize.get("dedup_duplicates") is not None:
        cfg.dedup_duplicates = bool(optimize["dedup_duplicates"])
    if optimize.get("merge_bidirectional") is not None:
        cfg.merge_bidirectional = bool(optimize["merge_bidirectional"])

    return cfg
