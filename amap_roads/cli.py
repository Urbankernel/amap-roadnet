"""命令行入口与主流程编排。

基于当前功能分为两个子命令（便于后续扩展）：
- `amap_roads collect`：通过高德 v5 驾车规划接口采集路网（默认子命令，可省略）。
- `amap_roads optimize`：对已导出的路网做优化调整（去伪节点 / 悬挂短枝修剪 / 拓扑校验）。

两个子命令的可配置参数均在 YAML 配置文件中设置，运行命令时均默认读取
`config/config.yaml`（可用 `-c` 指定其它文件）；命令行参数可覆盖配置文件
（CLI 优先级高于 YAML）。

collect 的范围输入三种（study_area.type）：
- admin：行政区（城市名 --city 或编码 --adcode，调高德行政区划 API 取边界）
- bbox：经纬度矩形 --bbox
- file：本地面要素文件 --scope-file

流程：解析范围 → 采样（多边形内掩码）→ 蛇形 OD → 请求/解析（预算 + 缓存 + 检查点 + 多 key 轮换）
     → 去重切分 → 拓扑构建 → 缺口补采（可选）→ 导出。
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import sys
from dataclasses import dataclass
from typing import List, Optional

import geopandas as gpd
from shapely.geometry import box

from . import boundary, clean, coords, dedup, estimate, export, fetch, gapfill, merge, monitor, optimize, parse, routing, sampling, scope, store, topo
from .config import Config, config_from_dict, load_yaml

log = logging.getLogger("amap_roads")

# 默认配置文件路径（相对运行目录）；复制 config/example.yaml 为 config/config.yaml 修改后使用
DEFAULT_CONFIG = "config/config.yaml"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="amap_roads",
        description="高德地图道路矢量路网获取工具（仅限科研/教育用途）",
    )
    p.add_argument("command", nargs="?", default="collect",
                   choices=["collect", "optimize"],
                   help="子命令（默认 collect=采集路网）：optimize=路网优化（去伪节点 / 悬挂短枝修剪 / 拓扑校验）")
    p.add_argument("-c", "--config", default=None,
                   help=f"YAML 配置文件路径（默认 {DEFAULT_CONFIG}，可复制 config/example.yaml 修改），命令行参数可覆盖其字段")
    # 范围输入
    p.add_argument("--bbox", nargs=4, type=float,
                   metavar=("MINLNG", "MINLAT", "MAXLNG", "MAXLAT"),
                   help="经纬度矩形范围（GCJ-02）")
    p.add_argument("--city", default=None, help="行政区城市名称（如「深圳市」，与 --adcode 二选一）")
    p.add_argument("--adcode", default=None, help="行政区编码（如 440300，与 --city 二选一）")
    p.add_argument("--scope-file", default=None, help="本地面要素文件路径（GeoJSON / Shapefile / GPKG）")
    # 采集控制
    p.add_argument("--cache-dir", default=None, help="响应缓存与检查点目录")
    p.add_argument("--output", default=None, help="成果写出路径")
    p.add_argument("--spacing", type=float, default=None, help="格网间距（度），约 555m")
    p.add_argument("--spacing-stages", type=float, nargs="+", default=None,
                   metavar="SPACING",
                   help="多阶段格网间距（度），先粗后细，如 --spacing-stages 0.018 0.009 0.0045")
    p.add_argument("--interleave-zones", type=int, default=None,
                   help="分散执行：OD 分区交错数量（>1 时轮转调度，配额不足时覆盖面更均匀）")
    p.add_argument("--monitor-interval", type=int, default=None,
                   help="采样收益监控：每 N 次请求记录一次去重长度快照（0=关闭）")
    p.add_argument("--max-waypoints", type=int, default=None, help="单次请求途经点上限")
    p.add_argument("--od-mode", default=None, choices=["snake", "random", "dispersed"],
                   help="OD 构造模式：snake（蛇形途经点，默认）/ random（随机 OD）/ dispersed（分散 OD，优先较少做端点的点）")
    p.add_argument("--random-od-num", type=int, default=None,
                   help="od_mode=random / dispersed 时的 OD 数量")
    p.add_argument("--random-seed", type=int, default=None,
                   help="随机 OD 种子（0=不固定）")
    p.add_argument("--strategy", default=None, help="高德 v5 规划策略")
    p.add_argument("--show-fields", default=None, help="v5 show_fields")
    p.add_argument("--plain-crs", default=None, help="平面投影坐标系（默认按中心经度选 6° 带 UTM）")
    p.add_argument("--snap-buffer-m", type=float, default=None, help="端点吸附距离（米），>0 启用联通性修复")
    p.add_argument("--merge-double-links", action="store_true", default=None,
                   help="合并连接相同两节点的重复/双向 link（默认开，可显式开启）")
    p.add_argument("--no-clean-geometry", action="store_true",
                   help="关闭导出前几何清洗（剔除退化/零长 link + 清理孤立 node）")
    p.add_argument("--min-link-length-m", type=float, default=None,
                   help="几何清洗时剔除长度小于该值（米）的退化 link")
    p.add_argument("--boundary-buffer-m", type=float, default=None, help="范围外扩（米）")
    p.add_argument("--clean-boundary-isolates", action="store_true", default=None,
                   help="清理不接触研究范围边界、游离主网之外的孤立分量")
    p.add_argument("--connectivity-queries", type=int, default=None, help="基础采样后最多安排的补采查询数")
    p.add_argument("--fmt", default=None, choices=["geojson", "shp", "both"])
    p.add_argument("--timeout", type=float, default=None)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="执行采集（覆盖配置中的 execute: false）")
    mode.add_argument("--preview", action="store_true", help="只预览计划（覆盖配置中的 execute: true）")
    p.add_argument("--ask-key", action="store_true", help="运行时交互输入 key")
    p.add_argument("--multi-core", action="store_true", help="预留：多核并行（请求仍串行限频）")
    p.add_argument("--core-num", type=int, default=None)
    p.add_argument("--chunk-num", type=int, default=None,
                   help="分块采集：每边分块数（1=不分块；2=2×2=4 块，逐块采集后自动合并）")
    p.add_argument("--chunk-overlap-m", type=float, default=None,
                   help="分块重叠外扩（米，默认自动取最细格网间距）")
    p.add_argument("--compute-chunk-m", type=float, default=None,
                   help="去重切分的计算分块边长（米，0=不分块全量 unary_union；大范围建议 5000）")
    p.add_argument("--fetch-workers", type=int, default=None,
                   help="并发抓取线程数（>1 并发，配合多 key 分摊；默认串行）")
    p.add_argument("--fetch-qps", type=float, default=None,
                   help="并发抓取全局限频（次/秒，保守默认 2.0，规避高德限频）")
    p.add_argument("--retry-times", type=int, default=None,
                   help="网络/HTTP 类错误重试次数（每个 key 总尝试次数，含首次，默认 3）")
    p.add_argument("--retry-backoff", type=float, default=None,
                   help="重试退避基座（秒），指数退避 base*2^i，默认 1.0")
    p.add_argument("--budget", type=int, default=None,
                   help="运行时硬预算：本次最多实际发出的请求数（0=不限，命中缓存不计）")
    p.add_argument("--estimate", action="store_true",
                   help="估算模式：按范围与间距估算请求量、配额与 key 需求（不发请求）")
    p.add_argument("--key-quota", type=int, default=None,
                   help="单个 key 月配额（默认 150000 个人认证；企业认证 3000000）")
    p.add_argument("--n-keys", type=int, default=None,
                   help="已有 key 数量（提供后输出可覆盖性；否则输出所需 key 数）")
    p.add_argument("--verbose", action="store_true")

    # ---- 路网优化（子命令 optimize 专用；参数默认从 config/config.yaml 的 optimize 段读取，命令行可覆盖）----
    p.add_argument("--links", default=None, help="link 路网文件（GeoJSON/Shapefile），覆盖配置 optimize.links")
    p.add_argument("--nodes", default=None, help="node 文件（GeoJSON/Shapefile，可选），覆盖配置 optimize.nodes")
    p.add_argument("--min-branch-m", type=float, default=None,
                   help="悬挂短枝修剪阈值（米，0=不修剪），覆盖配置 optimize.min_branch_m")
    p.add_argument("--angle-threshold", type=float, default=None,
                   help="去伪节点共线夹角阈值（度），覆盖配置 optimize.angle_threshold")
    p.add_argument("--remove-pseudo", action="store_true", default=None,
                   help="去伪节点（合并 degree=2 中间节点处共线 link），覆盖配置 optimize.remove_pseudo")
    p.add_argument("--dedup", action="store_true", default=None,
                   help="自动去重：合并同一端点对、dir=双向(0)的冗余 link，覆盖配置 optimize.dedup_duplicates")
    p.add_argument("--merge-bidirectional", action="store_true", default=None,
                   help="去重时把 dir=1/-1 单向双线压成单线，覆盖配置 optimize.merge_bidirectional")
    return p


def _apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    """用命令行显式提供的参数覆盖配置（None 表示未提供，不覆盖）。"""
    overrides = {
        "bbox": tuple(args.bbox) if args.bbox else None,
        "city": args.city,
        "adcode": args.adcode,
        "scope_file": args.scope_file,
        "cache_dir": args.cache_dir,
        "output": args.output,
        "spacing_deg": args.spacing,
        "spacing_stages": args.spacing_stages,
        "interleave_zones": args.interleave_zones,
        "monitor_interval": args.monitor_interval,
        "max_waypoints": args.max_waypoints,
        "od_mode": args.od_mode,
        "random_od_num": args.random_od_num,
        "random_seed": args.random_seed,
        "strategy": args.strategy,
        "show_fields": args.show_fields,
        "plain_crs": args.plain_crs,
        "snap_buffer_m": args.snap_buffer_m,
        "min_link_length_m": args.min_link_length_m,
        "boundary_buffer_m": args.boundary_buffer_m,
        "connectivity_queries": args.connectivity_queries,
        "fmt": args.fmt,
        "timeout": args.timeout,
        "core_num": args.core_num,
        "chunk_num": args.chunk_num,
        "chunk_overlap_m": args.chunk_overlap_m,
        "compute_chunk_m": args.compute_chunk_m,
        "fetch_workers": args.fetch_workers,
        "fetch_qps": args.fetch_qps,
        "retry_times": args.retry_times,
        "retry_backoff": args.retry_backoff,
        "budget": args.budget,
    }
    for key, val in overrides.items():
        if val is not None:
            setattr(cfg, key, val)
    # 运行模式：CLI 可显式开启或关闭
    if args.execute:
        cfg.execute = True
    if args.preview:
        cfg.execute = False
    # 其余开关：CLI 只能「开启」，不覆盖 YAML 已开启的值
    if args.ask_key:
        cfg.ask_key = True
    if args.multi_core:
        cfg.multi_core = True
    if args.merge_double_links:
        cfg.merge_double_links = True
    if args.no_clean_geometry:
        cfg.clean_geometry = False
    if args.clean_boundary_isolates:
        cfg.clean_boundary_isolates = True
    # 范围类型：命令行指定 city/adcode/file/bbox 时，自动推断 scope_type
    if args.city or args.adcode:
        cfg.scope_type = "admin"
    elif args.scope_file:
        cfg.scope_type = "file"
    elif args.bbox:
        cfg.scope_type = "bbox"
    return cfg


def read_key_file(path: str) -> List[str]:
    """读取 key 文件，每行一个 key，忽略空行与 # 注释。"""
    keys: List[str] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            keys.append(line)
    return keys


def _load_keys(cfg: Config, config_dir: str) -> List[str]:
    """加载高德 key 列表（多 key 轮换）。

    优先级：--ask-key > 环境变量 AMAP_KEY（逗号分隔多个）> keys.txt 文件 > keys.key 单值。
    """
    # 1. 交互输入
    if cfg.ask_key:
        import getpass
        raw = getpass.getpass("请输入高德 Web 服务 Key（多个用逗号分隔）: ")
        keys = [k.strip() for k in raw.split(",") if k.strip()]
        if keys:
            return keys

    # 2. 环境变量（支持逗号分隔多个）
    env = os.environ.get("AMAP_KEY", "")
    if env:
        keys = [k.strip() for k in env.split(",") if k.strip()]
        if keys:
            return keys

    # 3. keys.txt 文件（位于配置文件同目录）
    if cfg.key_file:
        key_path = cfg.key_file if os.path.isabs(cfg.key_file) else os.path.join(config_dir, cfg.key_file)
        if os.path.exists(key_path):
            keys = read_key_file(key_path)
            if keys:
                return keys
        log.warning("key 文件不存在或为空：%s", key_path)

    # 4. 单 key（向后兼容）
    if cfg.key:
        return [cfg.key]

    return []


def _run_request_loop(cfg: Config, keys: List[str], ods: List[dict], start_used: int = 0,
                      slot: str = "main", mon: Optional[monitor.CoverageMonitor] = None) -> List[parse.RawStep]:
    """执行请求并解析，返回全部原始步骤；多 key 轮换，更新检查点。

    - `slot`：检查点分段名。主采样与缺口补采各自独立，避免 od_index 互相覆盖。
    - `mon`：可选采样收益监控器，逐请求记录新增原始长度（去重快照按 mon.interval 触发）。
    - 断点续跑：上次未跑完（od_index < 总数）时，先补采上次失败的 OD，再从 od_index 顺序继续。
    - 已完整跑完（od_index >= 总数）时重置为 0 重跑：响应缓存命中，零配额成本，
      以便修改 snap_buffer_m / connectivity_queries 等后处理参数后重新生成路网。
    - 网络/HTTP 类瞬时错误按 cfg.retry_times 指数退避重试；key 类错误切换 key。
    """
    # 并发抓取：>1 worker 时走线程池 + 全局限频（多 key 分摊，规避高德 QPS 限频）
    if cfg.fetch_workers > 1:
        return _run_request_loop_parallel(cfg, keys, ods, start_used, slot, mon)

    checkpoint = store.load_checkpoint(cfg.cache_dir, slot)
    start_idx = int(checkpoint.get("od_index", 0))
    prev_failed = [int(x) for x in checkpoint.get("failed_ods", []) if 0 <= int(x) < len(ods)]
    if start_idx >= len(ods) and not prev_failed:
        # 完整跑完（无失败）重跑场景：重置为 0 顺序重跑，缓存命中零成本，
        # 以便修改 snap_buffer_m / connectivity_queries 等后处理参数后重新生成路网。
        start_idx = 0
        prev_failed = []

    # 待处理顺序：先补采上次失败的 OD，再顺序处理 start_idx 起的新 OD（两者索引不重叠）
    todo = prev_failed + [i for i in range(start_idx, len(ods)) if i not in set(prev_failed)]

    used = start_used  # 本次运行真实发出的请求数（响应缓存命中不计）
    all_steps: List[parse.RawStep] = []
    failed = 0
    new_failed: List[int] = []
    nkeys = len(keys)
    cursor = 0  # key 轮换游标

    for idx in todo:
        # 运行时硬预算：实际发出的请求数已达上限即停止（命中缓存不计入，故在发请求前判断）
        if cfg.budget > 0 and used >= cfg.budget:
            log.info("已达运行时硬预算 %d 次请求，停止采集（已处理 %d/%d 个 OD）",
                     cfg.budget, idx, len(ods))
            break
        od = ods[idx]

        succeeded = False
        cached = False
        data = None
        fp = None

        # 逐个 key 尝试（key 无效/配额超限时切换下一个）；网络错误内部已做退避重试
        for attempt in range(nkeys):
            key = keys[(cursor + attempt) % nkeys]
            try:
                fp, data, cached = fetch.request_once_with_retry(
                    key, od["origin"], od["destination"], od["waypoints"],
                    cfg.cache_dir, cfg.strategy, cfg.show_fields, cfg.timeout,
                    retries=cfg.retry_times, backoff_base=cfg.retry_backoff,
                )
            except Exception as e:  # 网络/HTTP 异常：换下一个 key 重试
                log.warning("请求失败 od=%d（key#%d）: %s", idx, (cursor + attempt) % nkeys, e)
                continue
            if cached:
                cursor = (cursor + attempt) % nkeys
                succeeded = True
                break
            if fetch.is_key_error(data):
                log.warning("key#%d 无效或配额超限（%s），切换下一个 key",
                            (cursor + attempt) % nkeys, fetch.err_hint(data))
                continue
            # 业务成功，或非 key 类错误（如参数错误）：接受该响应并推进游标
            cursor = (cursor + attempt + 1) % nkeys
            succeeded = True
            break

        if not succeeded:
            failed += 1
            new_failed.append(idx)
            continue

        if not cached:
            used += 1
        steps = parse.parse_response(data, fp)
        all_steps.extend(steps)
        if mon is not None:
            raw_m = mon.record(steps)
            log.info("收益监控：od=%d 新增原始长度=%.0f m，累计原始=%.0f m，去重快照数=%d",
                     idx + 1, raw_m, mon.cum_raw_m, len(mon.snapshots))
        # od_index 仅在顺序部分推进；补采失败重试部分（idx < start_idx）不倒退 od_index
        next_idx = max(start_idx, idx + 1)
        store.save_checkpoint(cfg.cache_dir, {"used": used, "od_index": next_idx,
                                              "failed": failed, "failed_ods": new_failed}, slot)
        log.info("od=%d/%d %s 累计请求=%d 步骤累计=%d",
                 idx + 1, len(ods), "命中缓存" if cached else "已请求", used, len(all_steps))
    return all_steps


def _run_request_loop_parallel(cfg: Config, keys: List[str], ods: List[dict], start_used: int = 0,
                               slot: str = "main", mon: Optional[monitor.CoverageMonitor] = None) -> List[parse.RawStep]:
    """并发执行请求并解析（ThreadPoolExecutor + 全局限频），返回全部原始步骤。

    与串行版的差异：
    - 用 `cfg.fetch_workers` 个线程并发发请求，共享 `fetch.RateLimiter(cfg.fetch_qps)` 控制总 QPS；
    - 每个 OD 按 `idx % nkeys` 分配起始 key，仍做多 key 轮换容错；
    - 网络错误内部按 cfg.retry_times 指数退避重试；key 类错误切换 key；
    - 网络请求并发、解析/监控/检查点按原顺序串行组装（保持步骤顺序稳定）；
    - 同串行版：断点续跑时先补采上次失败的 OD，失败 OD 写入 failed_ods 供下次重试。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    checkpoint = store.load_checkpoint(cfg.cache_dir, slot)
    start_idx = int(checkpoint.get("od_index", 0))
    prev_failed = [int(x) for x in checkpoint.get("failed_ods", []) if 0 <= int(x) < len(ods)]
    if start_idx >= len(ods) and not prev_failed:
        start_idx = 0
        prev_failed = []
    nkeys = len(keys)
    limiter = fetch.RateLimiter(cfg.fetch_qps)

    def task(idx, od):
        for attempt in range(nkeys):
            key = keys[(idx + attempt) % nkeys]
            try:
                fp, data, cached = fetch.request_once_with_retry(
                    key, od["origin"], od["destination"], od["waypoints"],
                    cfg.cache_dir, cfg.strategy, cfg.show_fields, cfg.timeout, limiter,
                    retries=cfg.retry_times, backoff_base=cfg.retry_backoff,
                )
            except Exception as e:
                log.warning("请求失败 od=%d（key#%d）: %s", idx, (idx + attempt) % nkeys, e)
                continue
            if cached:
                return idx, data, fp, True
            if fetch.is_key_error(data):
                log.warning("key#%d 无效或配额超限（%s），切换下一个 key",
                            (idx + attempt) % nkeys, fetch.err_hint(data))
                continue
            return idx, data, fp, False
        return idx, None, None, None

    todo = prev_failed + [i for i in range(start_idx, len(ods)) if i not in set(prev_failed)]
    if not todo:
        return []
    # 运行时硬预算：并发模式一次性提交全部任务，无法中途叫停，故按预算截断待处理 OD
    #（保守上限：最坏情况每条都是真实请求，绝不超预算；命中缓存的 OD 被截掉是接受的代价）
    if cfg.budget > 0 and len(todo) > cfg.budget:
        log.info("运行时硬预算 %d 次请求：本次并发仅提交前 %d/%d 个 OD",
                 cfg.budget, cfg.budget, len(todo))
        todo = todo[:cfg.budget]

    results = {}
    with ThreadPoolExecutor(max_workers=max(1, cfg.fetch_workers)) as ex:
        futs = {ex.submit(task, idx, ods[idx]): idx for idx in todo}
        for fut in as_completed(futs):
            idx = futs[fut]
            try:
                results[idx] = fut.result()
            except Exception as e:  # 防御：线程内未捕获的异常不拖垮整体
                log.warning("并发任务异常 od=%d: %s", idx, e)
                results[idx] = (idx, None, None, None)

    used = start_used
    failed = 0
    new_failed: List[int] = []
    all_steps: List[parse.RawStep] = []
    for idx in sorted(results):
        _, data, fp, cached = results[idx]
        if data is None:
            failed += 1
            new_failed.append(idx)
            continue
        if not cached:
            used += 1
        steps = parse.parse_response(data, fp)
        all_steps.extend(steps)
        if mon is not None:
            raw_m = mon.record(steps)
            log.info("收益监控：od=%d 新增原始长度=%.0f m，累计原始=%.0f m，去重快照数=%d",
                     idx + 1, raw_m, mon.cum_raw_m, len(mon.snapshots))
        next_idx = max(start_idx, idx + 1)
        store.save_checkpoint(cfg.cache_dir, {"used": used, "od_index": next_idx,
                                              "failed": failed, "failed_ods": new_failed}, slot)
        log.info("od=%d/%d %s 累计请求=%d 步骤累计=%d",
                 idx + 1, len(ods), "命中缓存" if cached else "已请求", used, len(all_steps))
    return all_steps


def _scope_info(cfg: Config) -> dict:
    """构造范围面要素的属性信息（admin 用行政区元信息，bbox/file 用简化标识）。"""
    if cfg.admin_info:
        return cfg.admin_info
    if cfg.scope_type == "file":
        return {"name": os.path.basename(cfg.scope_file), "adcode": "", "citycode": "", "level": "", "center": ""}
    return {"name": "bbox", "adcode": "", "citycode": "", "level": "", "center": ""}


@dataclass
class _ScopeResult:
    """单范围采集结果（内部 GCJ-02 几何，尚未做 WGS-84 导出转换）。"""
    link_gdf: Optional[object]
    node_gdf: Optional[object]
    segment_gdf: Optional[object]
    mon: object
    last_cells: Optional[list] = None
    last_sequences: Optional[list] = None
    last_mask: Optional[list] = None
    removed_link_gdf: Optional[object] = None
    removed_node_gdf: Optional[object] = None


def _run_scope(cfg: Config, keys: List[str], slot_prefix: str = "",
               do_boundary_clean: bool = True) -> _ScopeResult:
    """对当前 `cfg.bbox` / `cfg.polygon` 执行 采样→请求→去重→拓扑→补采→边界→清洗，返回结果（不含导出）。

    - `slot_prefix`：检查点分段名前缀。分块采集时每块独立，避免 od_index 互相覆盖。
    - `do_boundary_clean`：是否执行边界孤立分量清理。分块采集时关闭，改在合并后统一用全局 bbox 清理。
    """
    spacings: List[float] = list(cfg.spacing_stages) if cfg.spacing_stages else [cfg.spacing_deg]

    # 1. 逐阶段采样 + 蛇形 OD + 请求（先粗后细）
    all_steps: List[parse.RawStep] = []
    mon = monitor.CoverageMonitor(cfg.monitor_interval)
    last_cells = last_sequences = last_mask = None
    for si, sp in enumerate(spacings):
        nx, ny = sampling.grid_nxny(cfg.bbox, sp)
        points = sampling.sample_grid(cfg.bbox, sp)
        mask = sampling.point_mask(points, cfg.polygon) if cfg.polygon is not None else None
        n_in = sum(mask) if mask else len(points)
        log.info("阶段 %d/%d：格网间距 %.5f 度（约 %.0f m），格网 %dx%d，采样点 %d 个（多边形内 %d）",
                 si + 1, len(spacings), sp, sp * 111000.0, nx, ny, len(points), n_in)

        if cfg.od_mode == "random" and cfg.random_od_num > 0:
            ods = routing.build_random_od(points, cfg.random_od_num, cfg.max_waypoints, mask, cfg.random_seed)
            log.info("阶段 %d：随机 OD（%d 条，seed=%s）", si + 1, len(ods), cfg.random_seed or "随机")
        elif cfg.od_mode == "dispersed" and cfg.random_od_num > 0:
            ods = routing.build_dispersed_od(points, cfg.random_od_num, cfg.max_waypoints, mask, cfg.random_seed)
            log.info("阶段 %d：分散 OD（%d 条，seed=%s）", si + 1, len(ods), cfg.random_seed or "随机")
        else:
            ods = routing.build_snake_od(points, nx, ny, cfg.max_waypoints, mask)
            if cfg.interleave_zones > 1:
                ods = routing.interleave_ods(ods, cfg.interleave_zones)
                log.info("阶段 %d：分区交错调度（%d 区），OD 共 %d 条", si + 1, cfg.interleave_zones, len(ods))

        if not cfg.execute:
            log.info("[预览] 阶段 %d 预计 OD 请求数：%d", si + 1, len(ods))
            continue

        stage_steps = _run_request_loop(
            cfg, keys, ods, start_used=0,
            slot=(slot_prefix + "main") if len(spacings) == 1 else f"{slot_prefix}stage_{si}",
            mon=mon,
        )
        all_steps.extend(stage_steps)

        # 记下最后一阶段的格网/蛇形/掩码（供默认导出）
        last_cells = sampling.grid_cells(cfg.bbox, sp)
        last_sequences = routing.build_snake_sequences(points, nx, ny, mask)
        last_mask = mask

    if not cfg.execute:
        return _ScopeResult(None, None, None, mon, last_cells, last_sequences, last_mask)

    if not all_steps:
        log.warning("未获取到任何有效步骤")
        return _ScopeResult(None, None, None, mon, last_cells, last_sequences, last_mask)

    # 2. 去重切分（裁剪范围用多边形）
    clip = cfg.polygon if cfg.polygon is not None else box(*cfg.bbox)
    if cfg.boundary_buffer_m > 0:
        # 范围外扩（米）在平面投影内精确 buffer，替代按纬度方向 1°≈111 km 的近似
        min_lng, _, max_lng, _ = cfg.bbox
        fwd, inv = coords.make_utm_transformer((min_lng + max_lng) / 2.0)
        clip = coords.project_geom(coords.project_geom(clip, fwd).buffer(cfg.boundary_buffer_m), inv)

    # dedup 结果缓存：按（步骤指纹 + 裁剪范围）复用，改 snap_buffer_m / connectivity_queries 等
    # 后处理参数重跑时跳过 unary_union + 属性回填，秒过。
    # 计算分块（compute_chunk_m>0）时走 DedupEngine（保留原始裁剪线、增量只重算受影响块），
    # 不落 dedup 缓存（分块无单一 merged 几何）。
    use_chunked = cfg.compute_chunk_m > 0
    engine = None
    if use_chunked:
        engine = dedup.DedupEngine(clip, cfg.compute_chunk_m)
        engine.add(all_steps)
        segment_gdf = engine.compute()
        merged = None
        log.info("去重切分（计算分块 %.0f m）后 segment 数：%d", cfg.compute_chunk_m, len(segment_gdf))
    else:
        dedup_fp = dedup.dedup_fingerprint(all_steps, clip) if cfg.dedup_cache else None
        cached = store.load_dedup_cache(cfg.cache_dir, dedup_fp) if dedup_fp else None
        if cached is not None:
            segment_gdf, merged = cached
            log.info("去重切分命中缓存（%s），segment 数：%d", dedup_fp[:12], len(segment_gdf))
        else:
            segment_gdf, merged = dedup.dedup_to_segments(all_steps, clip, return_merged=True)
            log.info("去重切分后 segment 数：%d", len(segment_gdf))
            if dedup_fp:
                store.save_dedup_cache(cfg.cache_dir, dedup_fp, segment_gdf, merged)

    # 3. 拓扑构建
    link_gdf, node_gdf = topo.build_topo(
        segment_gdf, cfg.plain_crs, cfg.snap_buffer_m,
        cfg.merge_links, cfg.merge_angle_threshold, cfg.merge_accu_length,
        cfg.merge_double_links,
    )
    log.info("拓扑构建：link %d，node %d", len(link_gdf), len(node_gdf))

    # 4. 缺口补采（可选）：路口缺口 + 分级外延；增量去重（不全量重跑）
    if cfg.connectivity_queries > 0:
        # 4a. 路口缺口补采（同名直行道路在路口处断开）
        if cfg.junction_gap:
            junction_ods = gapfill.build_junction_gap_ods(
                link_gdf, node_gdf,
                max_dist_m=cfg.junction_max_dist_m,
                angle_threshold=cfg.junction_angle_threshold,
                extend_m=cfg.junction_extend_m,
                max_pairs=cfg.connectivity_queries,
            )
            if junction_ods:
                log.info("补采(路口缺口)：发现 %d 个同名直行断口", len(junction_ods))
                j_steps = _run_request_loop(cfg, keys, junction_ods, start_used=0,
                                            slot=slot_prefix + "junction", mon=mon)
                if j_steps:
                    all_steps.extend(j_steps)
                    if use_chunked:
                        engine.add(j_steps)
                        segment_gdf = engine.compute()
                    elif cfg.incremental_dedup:
                        segment_gdf, merged = dedup.dedup_incremental(segment_gdf, merged, j_steps, clip)
                    else:
                        segment_gdf = dedup.dedup_to_segments(all_steps, clip)
                    link_gdf, node_gdf = topo.build_topo(
                        segment_gdf, cfg.plain_crs, cfg.snap_buffer_m,
                        cfg.merge_links, cfg.merge_angle_threshold, cfg.merge_accu_length,
                        cfg.merge_double_links,
                    )
                    log.info("补采(路口缺口)后：link %d，node %d", len(link_gdf), len(node_gdf))

        # 4b. 分级外延补采悬挂端点（先短缺口后长缺口）
        levels = cfg.gap_extend_levels if cfg.gap_extend_levels else [cfg.gap_extend_m]
        for li, level in enumerate(levels):
            gap_ods = gapfill.build_gap_ods(
                link_gdf, node_gdf, extend_m=level,
                gap_center=cfg.gap_center, max_pairs=cfg.connectivity_queries,
            )
            if not gap_ods:
                log.info("补采(extend=%.0fm)：无悬挂端点，停止", level)
                break
            gap_steps = _run_request_loop(cfg, keys, gap_ods, start_used=0,
                                          slot=f"{slot_prefix}gap_{li}", mon=mon)
            if not gap_steps:
                break
            all_steps.extend(gap_steps)
            if use_chunked:
                engine.add(gap_steps)
                segment_gdf = engine.compute()
            elif cfg.incremental_dedup:
                segment_gdf, merged = dedup.dedup_incremental(segment_gdf, merged, gap_steps, clip)
            else:
                segment_gdf = dedup.dedup_to_segments(all_steps, clip)
            link_gdf, node_gdf = topo.build_topo(
                segment_gdf, cfg.plain_crs, cfg.snap_buffer_m,
                cfg.merge_links, cfg.merge_angle_threshold, cfg.merge_accu_length,
                cfg.merge_double_links,
            )
            log.info("补采(extend=%.0fm)后：link %d，node %d", level, len(link_gdf), len(node_gdf))

    # 5. 边界孤立分量清理（可选）
    removed_link_gdf = removed_node_gdf = None
    if cfg.clean_boundary_isolates and do_boundary_clean:
        # 判接触用 polygon 边界（行政区场景）而非外接矩形 bbox；另存被剔除道路供复核
        boundary_geom = cfg.polygon if cfg.polygon is not None else cfg.bbox
        link_gdf, node_gdf, removed_link_gdf, removed_node_gdf, b_removed, b_comps = \
            boundary._clean_boundary_isolates_impl(
                link_gdf, node_gdf, boundary_geom, cfg.boundary_buffer_m,
            )
        log.info("边界孤立分量清理：剔除 %d 条 link（%d 个分量），剩余 link %d / node %d",
                 b_removed, b_comps, len(link_gdf), len(node_gdf))

    # 6. 几何清洗（导出前，可选）
    if cfg.clean_geometry:
        link_gdf, node_gdf, removed = clean.clean_link_geo(
            link_gdf, node_gdf, cfg.min_link_length_m,
        )
        log.info("几何清洗：剔除 %d 条退化 link，剩余 link %d / node %d",
                 removed, len(link_gdf), len(node_gdf))

    return _ScopeResult(link_gdf, node_gdf, segment_gdf, mon,
                        last_cells, last_sequences, last_mask,
                        removed_link_gdf, removed_node_gdf)


def _run_chunked(cfg: Config, keys: List[str]) -> int:
    """分块采集：把研究范围切成 chunk_num×chunk_num 块，逐块采集后 merge_nets 合并。"""
    n = max(1, int(cfg.chunk_num))
    if not cfg.execute:
        log.info("[预览] 分块采集：每边 %d 块，共 %d 块（预览不发请求）", n, n * n)
        return 0

    # 块间重叠外扩（米）：默认取最细格网间距，保证块边界道路被相邻块重复采到、合并时可接边去重
    min_sp = min(cfg.spacing_stages) if cfg.spacing_stages else cfg.spacing_deg
    overlap_m = cfg.chunk_overlap_m if cfg.chunk_overlap_m > 0 else (min_sp * 111000.0)
    overlap_deg = overlap_m / 111000.0

    full_bbox = cfg.bbox
    full_polygon = cfg.polygon
    cells = sampling.chunk_cells(full_bbox, n, overlap_deg)

    nets: List = []
    for idx, (x0, y0, x1, y1) in enumerate(cells):
        # 块 bbox 外扩后裁到全局 bbox（边界块不外扩到研究范围之外）
        min_lng, min_lat, max_lng, max_lat = full_bbox
        chunk_bbox = (max(x0, min_lng), max(y0, min_lat), min(x1, max_lng), min(y1, max_lat))
        # 采样用块 bbox；掩码/裁剪仍用全局多边形，保证各块裁剪边界一致、合并时可精确去重
        chunk_cfg = dataclasses.replace(cfg, bbox=chunk_bbox, polygon=full_polygon)
        log.info("分块 %d/%d：bbox=%s", idx + 1, len(cells), chunk_bbox)
        r = _run_scope(chunk_cfg, keys, slot_prefix=f"c{idx}_", do_boundary_clean=False)
        if r.link_gdf is None or len(r.link_gdf) == 0:
            log.warning("分块 %d 未获取到路网，跳过", idx + 1)
            continue
        nets.append((r.link_gdf, r.node_gdf))

    if not nets:
        log.warning("所有分块均未获取到路网")
        return 1

    link_gdf, node_gdf = merge.merge_nets(nets)
    log.info("分块合并：link %d，node %d", len(link_gdf), len(node_gdf))

    # 合并后统一用全局边界做边界清理 + 几何清洗（分块阶段已各自清洗过，此处对齐全局语义）
    removed_link_gdf = removed_node_gdf = None
    if cfg.clean_boundary_isolates:
        boundary_geom = full_polygon if full_polygon is not None else full_bbox
        link_gdf, node_gdf, removed_link_gdf, removed_node_gdf, b_removed, b_comps = \
            boundary._clean_boundary_isolates_impl(
                link_gdf, node_gdf, boundary_geom, cfg.boundary_buffer_m,
            )
        log.info("边界孤立分量清理：剔除 %d 条 link（%d 个分量），剩余 link %d / node %d",
                 b_removed, b_comps, len(link_gdf), len(node_gdf))
    if cfg.clean_geometry:
        link_gdf, node_gdf, removed = clean.clean_link_geo(
            link_gdf, node_gdf, cfg.min_link_length_m,
        )
        log.info("几何清洗：剔除 %d 条退化 link，剩余 link %d / node %d",
                 removed, len(link_gdf), len(node_gdf))

    # 分块模式下只导出合并后的路网 + 全局范围面（逐块中间层/格网/蛇形/收益报告不导出）
    written = export.write_net(link_gdf, node_gdf, cfg.fmt, cfg.output)
    total_len = float(link_gdf["length"].sum()) if len(link_gdf) else 0.0
    log.info("路网导出完成（分块合并）：%s", written)

    if removed_link_gdf is not None and len(removed_link_gdf) > 0:
        removed_written = export.write_removed_isolates(
            removed_link_gdf, removed_node_gdf, cfg.fmt, cfg.output)
        log.info("被剔除边界孤立分量导出：%s", removed_written)

    scope_written = export.write_scope(full_polygon, _scope_info(cfg), cfg.fmt, cfg.output)
    log.info("范围面要素导出：%s", scope_written)

    log.info("结果（分块合并）：link %d，node %d，总里程 %.3f m", len(link_gdf), len(node_gdf), total_len)
    return 0


def run(cfg: Config, keys: List[str]) -> int:
    # 分块采集：切块 → 逐块采集 → 合并
    if cfg.chunk_num > 1:
        return _run_chunked(cfg, keys)

    r = _run_scope(cfg, keys, "", do_boundary_clean=True)
    if not cfg.execute:
        return 0
    if r.link_gdf is None:
        log.warning("未获取到有效路网")
        return 1

    link_gdf, node_gdf, segment_gdf = r.link_gdf, r.node_gdf, r.segment_gdf

    # 导出中间层（最终参与拓扑的 segment）
    seg_written = export.write_segments(segment_gdf, cfg.fmt, cfg.output)
    log.info("中间层 segment 导出：%s", seg_written)

    # 导出路网
    written = export.write_net(link_gdf, node_gdf, cfg.fmt, cfg.output)
    total_len = float(link_gdf["length"].sum()) if len(link_gdf) else 0.0
    log.info("路网导出完成：%s", written)

    # 导出被边界孤立分量清理剔除的道路（供复核，避免误删无据可查）
    if r.removed_link_gdf is not None and len(r.removed_link_gdf) > 0:
        removed_written = export.write_removed_isolates(
            r.removed_link_gdf, r.removed_node_gdf, cfg.fmt, cfg.output)
        log.info("被剔除边界孤立分量导出：%s", removed_written)

    # 默认导出采样格网 + 蛇形途经点（取最后一阶段）
    if r.last_cells is not None and r.last_sequences is not None:
        grid_written = export.write_grid(r.last_cells, r.last_mask, cfg.fmt, cfg.output)
        snake_written = export.write_snake(r.last_sequences, cfg.fmt, cfg.output)
        log.info("采样格网导出：%s", grid_written)
        log.info("蛇形途经点导出：%s", snake_written)

    # 默认导出范围面要素（admin / bbox / file 三种范围均输出）
    scope_written = export.write_scope(cfg.polygon, _scope_info(cfg), cfg.fmt, cfg.output)
    log.info("范围面要素导出：%s", scope_written)

    # 采样收益监控：收尾 + 写报告（覆盖主采样与补采全程）
    r.mon.finalize()
    gain_written = monitor.write_gain_report(
        r.mon.snapshots, r.mon.cum_raw_m, r.mon.n_requests, cfg.output,
    )
    log.info("采样收益报告：%s（累计原始长度 %.0f m，去重快照 %d 个）",
             gain_written, r.mon.cum_raw_m, len(r.mon.snapshots))

    log.info("结果：link %d，node %d，总里程 %.3f m", len(link_gdf), len(node_gdf), total_len)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    # 配置优先级：CLI 显式参数 > YAML 配置文件 > 默认值
    # collect 与 optimize 两个子命令均默认读取 config/config.yaml
    cfg = Config()
    config_path = args.config or DEFAULT_CONFIG
    config_dir = os.path.dirname(os.path.abspath(config_path))

    if os.path.exists(config_path):
        cfg = config_from_dict(load_yaml(config_path))
    elif args.config:
        print(f"错误：配置文件不存在：{config_path}", file=sys.stderr)
        return 2
    else:
        log.warning("未找到默认配置 %s，使用内置默认参数（可复制 config/example.yaml 为 config/config.yaml 后修改）",
                    config_path)

    # 路网优化子命令：不走采集流程，直接分发（参数从配置 optimize 段读取，CLI 可覆盖）
    if args.command == "optimize":
        return _run_optimize(cfg, args)

    # collect 采集：命令行参数覆盖配置
    cfg = _apply_cli_overrides(cfg, args)

    # 加载 key（不强制；admin 范围需要 key 才能解析边界）
    keys = _load_keys(cfg, config_dir)
    key = keys[0] if keys else ""

    # 解析研究范围 → 多边形 + bbox
    try:
        polygon, bbox = scope.resolve_scope(cfg, key)
    except Exception as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    cfg.bbox = bbox
    cfg.polygon = polygon

    # 估算模式：不发请求，输出配额估算
    if args.estimate:
        key_quota = args.key_quota if args.key_quota is not None else estimate.DEFAULT_KEY_QUOTA
        est = estimate.estimate_requests(cfg)
        print(estimate.format_report(est, cfg, key_quota, args.n_keys))
        return 0

    # 执行采集前检查 key
    if cfg.execute and not keys:
        print("错误：缺少 key。请用 --ask-key、设置环境变量 AMAP_KEY、"
              "在 config/keys.txt 填入 key，或在配置文件 keys.key 中填写",
              file=sys.stderr)
        return 2

    return run(cfg, keys)


def _print_report(rep: dict, tag: str) -> None:
    """打印拓扑校验报告（None 值显示为 -）。"""
    def fmt(v):
        return "-" if v is None else str(v)
    print(f"[拓扑校验] {tag}")
    print(f"  link 数        : {fmt(rep.get('n_links'))}")
    print(f"  node 数        : {fmt(rep.get('n_nodes'))}")
    print(f"  悬挂端点(度=1) : {fmt(rep.get('dangling_nodes'))}")
    print(f"  孤立分量数     : {fmt(rep.get('isolated_components'))}")
    print(f"  自环 link      : {fmt(rep.get('self_loops'))}")
    print(f"  重复 link 对   : {fmt(rep.get('duplicate_pairs'))}")
    print(f"  无效几何       : {fmt(rep.get('invalid_geoms'))}")
    print(f"  孤立 node      : {fmt(rep.get('orphan_nodes'))}")
    print(f"  缺失 node      : {fmt(rep.get('missing_nodes'))}")
    hist = rep.get("degree_histogram") or {}
    print(f"  节点度分布     : {dict(sorted(hist.items()))}")


def _run_optimize(cfg: Config, args) -> int:
    """路网优化子命令：参数从配置 optimize 段读取，命令行参数可覆盖（CLI 优先）。"""
    # 输入文件：CLI 显式指定 > 配置 optimize.links / optimize.nodes
    links_path = args.links or cfg.optimize_links
    nodes_path = args.nodes or cfg.optimize_nodes
    if not links_path:
        print("错误：需在配置文件 optimize.links 或命令行 --links 指定 link 路网文件（GeoJSON/Shapefile）",
              file=sys.stderr)
        return 2
    if not os.path.exists(links_path):
        print(f"错误：link 文件不存在：{links_path}", file=sys.stderr)
        return 2
    links = gpd.read_file(links_path)

    if nodes_path and os.path.exists(nodes_path):
        nodes = gpd.read_file(nodes_path)
    else:
        nodes = gpd.GeoDataFrame(columns=["node_id", "geometry"], crs=links.crs)

    # 优化参数：CLI 显式指定 > 配置 optimize.*（None 表示未提供，不覆盖配置）
    min_branch_m = args.min_branch_m if args.min_branch_m is not None else cfg.min_branch_m
    angle_threshold = args.angle_threshold if args.angle_threshold is not None else cfg.angle_threshold
    remove_pseudo = args.remove_pseudo if args.remove_pseudo else cfg.remove_pseudo
    dedup = args.dedup if args.dedup else cfg.dedup_duplicates
    merge_bidirectional = args.merge_bidirectional if args.merge_bidirectional else cfg.merge_bidirectional

    _print_report(optimize.validate_topology(links, nodes), "优化前")

    # 顺序：自动去重 → 修剪短悬挂枝 → 去伪节点。
    # 去重放最前：重复 link 会抬高中间节点度数（degree 2→3），先去掉才能解锁后续伪节点合并。
    if dedup:
        links, nodes, removed = optimize.dedup_duplicate_links(links, nodes, merge_bidirectional)
        print(f"自动去重：删除 {removed} 条冗余 link（同一端点对 + 双向语义）")

    if min_branch_m > 0:
        links, nodes, removed = optimize.prune_dangling(links, nodes, min_branch_m)
        print(f"修剪悬挂短枝：删除 {removed} 条短悬挂 link（< {min_branch_m:.0f} m）")

    if remove_pseudo:
        links, nodes, removed = optimize.remove_pseudo_nodes(links, nodes, angle_threshold)
        print(f"去伪节点：合并 {removed} 处 degree=2 中间节点")

    _print_report(optimize.validate_topology(links, nodes), "优化后")

    # 输出目录：--output 优先（直接使用），否则 <outputs.dir>/optimize
    if args.output:
        out = args.output
    else:
        out = os.path.join(cfg.output, "optimize")
    written = export.write_optimized_net(links, nodes, cfg.fmt, out)
    print(f"优化后路网已写出：{out}")
    for p in written:
        print(f"  - {os.path.basename(p)}")
    return 0
