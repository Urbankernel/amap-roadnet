# amap-roadnet

高德地图道路矢量路网获取工具：给定一个空间范围（行政区 / 经纬度矩形 / 本地面要素，三种输入），借助**高德 v5 驾车路径规划接口**，通过格网采样构造 OD（蛇形途经点 / 随机 / 分散三种模式），让规划路线"穿过"区域内各条道路，再对返回的路线折线（polyline）进行汇总、去重、切分与拓扑构建，输出一份带 link/node 拓扑、基础属性与通行方向的道路矢量路网（GeoJSON / Shapefile）。

> 本工具仅限科学研究与教育用途，不得用于商业或任何非法用途。

## 特性

- **三种范围输入**：行政区（城市名/adcode）、经纬度矩形（bbox）、本地面要素文件（GeoJSON/Shapefile/GPKG）
- **格网采样 + 三种 OD 构造模式**：`snake` 蛇形途经点（默认，最省调用量）、`random` 随机、`dispersed` 分散（覆盖更均匀、避免热点重复）
- **多阶段网格采样**：先粗后细逐级加密，配额有限时优先保证覆盖面
- **分区交错调度 + 收益监控**：OD 分片轮转执行，配额耗尽也能铺满全局；逐请求记录新增收益，判断是否接近采全
- **缺口补采**：识别路口同名断口与悬挂端点，沿缺口方向定向补采（缺口居中 + 分级外延）
- **几何去重 + 拓扑构建**：几何并集去重、交点切分、端点吸附、方向判定，输出标准 link/node 拓扑
- **增量去重 + 结果缓存**：缺口补采只重算受影响块，改后处理参数重跑时跳过重复计算
- **几何清洗 + ID 重映射**：剔除退化/零长 link、清理孤立 node，编号连续
- **运行时硬预算**：对实际请求数设硬上限，防配额意外打爆
- **多 key 轮换 + 抓取并发限频**：key 失效自动切换，线程池并发 + 全局限频规避 QPS 封禁
- **失败重试 + 断点续跑**：指数退避重试，指纹缓存 + 检查点支撑断点续跑、不重复请求
- **分块采集 + 计算分块**：大范围切块采集与去重，降低内存/耗时峰值
- **道路属性聚合**：转向动作、道路类型、拥堵状态、收费耗时（min/max）、朝向指令解析到 link 字段
- **过程可视化产物**：导出采样格网、蛇形途经点、范围面、拓扑前线段层
- **路网优化工具集（`optimize` 子命令）**：自动去重、去伪节点、悬挂短枝修剪、拓扑校验

## 原理说明

本工具默认通过「格网采样 → 蛇形序列 → OD 拆分 → 正反串联」用尽量少的接口请求覆盖目标区域道路，另有随机 / 分散两种 OD 构造模式。图文详解见 **[docs/how-it-works.md](docs/how-it-works.md)**。

## 安装

```bash
git clone https://github.com/Urbankernel/amap-roadnet.git
cd amap-roadnet
pip install .                          # 安装依赖并注册 amap_roads 命令行命令
```

安装后即可在任意目录直接使用 `amap_roads` 命令（等价于 `python -m amap_roads`）。

要求 Python ≥ 3.9。

依赖：`shapely`（几何对象）、`geopandas`（读写 shp/geojson）、`requests`（HTTP）、`pandas`、`pyproj`（投影）、`pyyaml`（配置文件）。


## 准备工作

1. **高德 Web 服务 key**：到 [高德开放平台](https://lbs.amap.com/) 创建「Web 服务」类型应用取 key。个人认证基础 LBS 服务月配额 15 万次、QPS 3；v3/v5 接口共享同一配额池。推荐把 key 写入 `config/keys.txt`（复制 `config/example.keys.txt` 改名，每行一个，支持多 key 轮换）。
2. **目标范围**：三种方式任选——行政区（城市名或 adcode，需 key 调行政区划接口取边界）、经纬度矩形 bbox、本地面要素文件（GeoJSON/Shapefile/GPKG）。
3. **（可选）平面投影**：默认按中心经度自动选 6° 带 UTM（北半球，面向国内场景），也可用 `--plain-crs` 显式指定；范围跨 UTM 带时按中心带投影并给出告警（跨带边缘长度有轻微尺度误差，通常 < 0.2%）。

## 配置

复制 `config/example.yaml` 为 `config/config.yaml` 后修改（程序默认读取 `config/config.yaml`，也可用 `-c` 指定其它文件）。支持两种运行方式：**读配置文件**或**命令行传参**，命令行参数优先级高于配置文件。

Key 获取：复制 `config/example.keys.txt` 为 `config/keys.txt`，每行填一个 key（多 key 轮换）。未提供 key 文件时回退环境变量 `AMAP_KEY` 或 `--ask-key`。

关键字段（YAML）：

| 字段 | 说明 | 默认 |
|---|---|---|
| `keys.file` | 外部 key 文件名（位于配置文件同目录，每行一个 key，多 key 轮换） | keys.txt |
| `keys.key` | 单 key（与 `keys.file` 二选一） | "" |
| `study_area.type` | 范围输入类型：`admin` / `bbox` / `file` | bbox |
| `study_area.city` / `.adcode` | 行政区（type=admin）：城市名 / 行政区编码，二选一 | "" |
| `study_area.bbox` | 经纬度矩形（type=bbox，GCJ-02，经度在前） | 必填 |
| `study_area.file` | 面要素文件路径（type=file，GeoJSON/Shapefile/GPKG） | "" |
| `sampling.spacing` | 格网间距（度），约 555m；也可填列表作多阶段（先粗后细） | 0.005 |
| `sampling.spacing_stages` | 多阶段间距（度），如 `[0.018, 0.009, 0.0045]`（2km→1km→500m），配置后覆盖 `spacing` | [] |
| `sampling.max_waypoints` | 单次请求途经点上限 | 10 |
| `sampling.interleave_zones` | 分散执行：OD 分区交错数量（>1 轮转调度，配额不足时覆盖面更均匀） | 0 |
| `sampling.od_mode` | OD 构造模式：`snake`（蛇形途经点）/ `random`（随机 OD）/ `dispersed`（分散 OD，优先较少做端点的点） | snake |
| `sampling.random_od_num` | od_mode=random / dispersed 时的 OD 数量（0 回退蛇形） | 0 |
| `sampling.random_seed` | 随机 OD 种子（0=不固定） | 0 |
| `api.strategy` | v5 规划策略（`32` 多条候选；`0/1/2` 单条；`33~45` 其他策略） | 32 |
| `api.show_fields` | v5 返回字段（`polyline` 必传） | polyline,cost,navi,tmcs |
| `topology.plain_crs` | 平面投影（空则自动 6° 带 UTM） | "" |
| `topology.snap_buffer_m` | 端点吸附距离（米），>0 启用联通性修复 | 0.0 |
| `topology.merge_links` | 同向共线路段合并（拓扑优化，解决 link==segment 偏碎） | true |
| `topology.merge_angle_threshold` | 合并夹角阈值（度），相邻段偏离共线小于该值视为同路 | 40.0 |
| `topology.merge_accu_length` | 合并累计长度上限（米），null 不限制 | null |
| `topology.merge_double_links` | 合并连接相同两节点的重复/双向 link | true |
| `topology.clean_geometry` | 导出前几何清洗（剔除退化/零长 link + 清理孤立 node + 重映射 ID） | true |
| `topology.min_link_length_m` | 清洗时剔除长度小于该值（米）的退化 link | 1.0 |
| `boundary.buffer_m` | 范围外扩（米），同时用于裁剪范围外扩 + 边界接触判定缓冲 | 0.0 |
| `boundary.clean_isolates` | 清理孤立边界分量：剔除不接触范围边界、游离主网之外的碎片分量；行政区场景用 polygon 边界判接触，被剔除道路另存 removed_isolates_* | false |
| `gapfill.connectivity_queries` | 每轮补采查询数 | 0 |
| `gapfill.extend_m` | 单级缺口外延距离（米） | 200.0 |
| `gapfill.extend_levels` | 分级外延距离（米），依次补采：先短缺口后长缺口 | [120.0, 250.0] |
| `gapfill.gap_center` | 缺口居中：OD 起终点在缺口两侧，让缺口位于行程中间 | true |
| `gapfill.incremental_dedup` | 补采增量去重：只对新增段合并 + 继承旧属性，避免全量重跑 | true |
| `gapfill.junction_gap` | 路口缺口补采：同名直行道路在路口断开的悬挂端点对 | false |
| `gapfill.junction_max_dist_m` | 路口缺口：两个悬挂端点间最大距离（米） | 150.0 |
| `gapfill.junction_angle_threshold` | 路口缺口：缺口方向共线夹角阈值（度） | 40.0 |
| `gapfill.junction_extend_m` | 路口缺口：OD 两端沿已有路回延距离（米） | 120.0 |
| `run.execute` | true 执行 / false 预览（默认只预览、不发请求） | false |
| `run.budget` | 运行时硬预算：本次最多实际发出的请求数（0=不限，命中缓存不计） | 0 |
| `run.chunk_num` | 分块采集：每边分块数（1=不分块；2=2×2=4 块，逐块采集后自动合并） | 1 |
| `run.chunk_overlap_m` | 分块重叠外扩（米）；0=自动取最细格网间距 | 0.0 |
| `run.monitor_interval` | 采样收益监控：每 N 次请求记录一次去重长度快照（0=关闭） | 0 |
| `run.dedup_cache` | 按（步骤指纹+裁剪范围）缓存去重结果，改后处理参数重跑秒过 | true |
| `run.compute_chunk_m` | 去重切分的计算分块边长（米）；0=不分块全量 unary_union，大范围（全市级）建议 5000 | 0.0 |
| `run.fetch_workers` | 并发抓取线程数（>1 线程池并发，配合多 key 分摊；1 串行） | 1 |
| `run.fetch_qps` | 并发抓取全局限频（次/秒），保守默认，规避高德限频/封禁 | 2.0 |
| `run.retry_times` | 网络/HTTP 类错误重试次数（每个 key 总尝试次数，含首次；key 类错误直接换 key 不退避） | 3 |
| `run.retry_backoff` | 重试退避基座（秒），指数退避 `base*2^i` | 1.0 |
| `outputs.dir` / `outputs.fmt` / `outputs.cache_dir` | 输出目录 / 格式（geojson\|shp\|both）/ 缓存目录 | outputs/roads / geojson / .amap-cache/default |
| `optimize.links` | optimize 子命令：输入 link 路网文件（GeoJSON/Shapefile），必填 | "" |
| `optimize.nodes` | optimize 子命令：输入 node 文件（可选，空则从 link 几何重建端点拓扑） | "" |
| `optimize.dedup_duplicates` | optimize 子命令：自动去重（合并同一端点对、dir=双向的冗余 link） | false |
| `optimize.merge_bidirectional` | optimize 子命令：去重时把 dir=1/-1 单向双线压成单线 | false |
| `optimize.remove_pseudo` | optimize 子命令：去伪节点（合并 degree=2 中间节点处共线 link） | false |
| `optimize.angle_threshold` | optimize 子命令：去伪节点共线夹角阈值（度） | 40.0 |
| `optimize.min_branch_m` | optimize 子命令：悬挂短枝修剪阈值（米），0=不修剪 | 0.0 |

## 用法

安装后直接使用 `amap_roads` 命令（等价于 `python -m amap_roads`；Windows 中文输出建议加 `-X utf8`）。基于当前功能分为两个子命令，便于后续扩展：

- `amap_roads collect`：通过高德接口采集路网（**默认子命令，可省略**——`amap_roads` 等价于 `amap_roads collect`）。
- `amap_roads optimize`：对已导出的路网做优化调整（自动去重 / 去伪节点 / 悬挂短枝修剪 / 拓扑校验）。

两个子命令的可配置参数均在 `config/config.yaml` 中设置，运行命令时均默认读取该文件（可用 `-c` 指定其它文件）；命令行参数可覆盖配置（CLI 优先级高于 YAML）。

### collect：采集路网

三种运行方式：

```bash
# 方式一：读配置文件运行（默认 config/config.yaml，推荐）
amap_roads collect
amap_roads          # 省略 collect 等价

# 方式二：读配置 + 命令行覆盖（覆盖 bbox，并预览）
amap_roads collect --bbox 113.0 22.0 113.2 22.2 --preview

# 方式三：纯命令行传参
amap_roads collect --bbox 114.050 22.530 114.062 22.540 --execute --ask-key

# 行政区范围（城市名或 adcode，需配置 key）
amap_roads collect --city 深圳市 --preview
amap_roads collect --adcode 440300 --execute

# 本地面要素文件范围
amap_roads collect --scope-file data/scope.geojson --execute

# 指定其它配置文件
amap_roads -c config/my.yaml

# 估算配额（不发请求）：按范围 + 间距估算请求量与 key 需求
amap_roads collect --estimate
amap_roads collect --estimate --n-keys 5 --key-quota 3000000

# 多阶段网格采样（先粗后细）+ 分散执行 + 收益监控
amap_roads collect --spacing-stages 0.018 0.009 0.0045 --interleave-zones 4 --monitor-interval 20 --execute

# 随机 OD 模式（od_num 驱动覆盖，供特殊区域兜底）
amap_roads collect --od-mode random --random-od-num 2000 --random-seed 42 --execute

# 抓取并发（多 key 分摊 + 全局限频，规避高德 QPS 限频；建议多 key 时使用）
amap_roads collect --fetch-workers 4 --fetch-qps 2.0 --execute
```

- `--preview`：只预览计划（覆盖配置中的 `execute: true`）；`--execute`：执行采集（覆盖 `execute: false`）。
- 命令行覆盖配置示例：`--bbox`、`--spacing`、`--fmt`、`--cache-dir`、`--strategy`、`--show-fields` 等均可覆盖对应 YAML 字段。
- 断点续跑：中断/失败/key 耗尽后，指定相同 `--cache-dir` 重新执行，命中指纹的请求直接复用缓存、不重复调用。

### optimize：路网优化

面向已导出的 WGS-84 路网，不发高德请求。参数在 `config/config.yaml` 的 `optimize` 段设置（`links` 必填），也可用命令行参数覆盖。

优化按「自动去重 → 修剪悬挂短枝 → 去伪节点」顺序执行：

- **自动去重**（`dedup_duplicates: true`）：合并同一对端点上的冗余 link。典型场景是「同一路段的正反两条记录、`dir` 均为双向(0)」，删去重复、保留一条；`dir=1/-1` 的合法单向双线默认不动（`merge_bidirectional: true` 才会压成单线）。
- **修剪悬挂短枝**（`min_branch_m > 0`）：迭代删除 degree=1 且长度小于阈值的悬挂枝。
- **去伪节点**（`remove_pseudo: true`）：合并 degree=2 中间节点处共线 link，简化被切碎的直路。

```bash
# 读配置 optimize 段运行（links / nodes / dedup_duplicates / remove_pseudo / min_branch_m 等已在 config/config.yaml 中配置）
amap_roads optimize

# 命令行覆盖示例：自动去重 + 去伪节点 + 修剪 20m 内悬挂短枝 + 拓扑校验
amap_roads optimize --links outputs/roads/links.geojson --nodes outputs/roads/nodes.geojson \
  --dedup --remove-pseudo --min-branch-m 20
```

优化结果输出到 `<outputs.dir>/optimize/` 目录（用 `--output` 可覆盖），文件名为 `links_optimized` / `nodes_optimized`，**输出格式遵循 `outputs.fmt`**（`geojson` / `shp` / `both`；`both` 时同时产出 GeoJSON 与 Shapefile）。


## 输出

每次运行写出标准 link/node 拓扑（GeoJSON / Shapefile）。长文本/数组另存同名 JSON。

线层（link）字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `link_id` | int | 路段唯一编码，>0 |
| `from_node` / `to_node` | int | 拓扑起终点节点编号，>0 |
| `dir` | int/null | 通行方向：`0` 双向 / `1` 正向 / `-1` 反向 / `null` 未知（证据不足）；Shapefile 中 `null` 以 `-99` 表示 |
| `length` | float | 路段长度，米 |
| `road_name` / `road_names` | str | 路名（`road_name` 为频次最高的主名，冲突不再留空；`road_names` 为全集） |
| `action` | str | 转向动作（`navi.action`，如 直行/左转/右转/靠左/进入环岛） |
| `road_type` | str | 道路类型（由 `navi.assistant_action` 归一化：主路/辅路/匝道/隧道/轮渡/岔路/转向专用道） |
| `tmc_status` | str | 拥堵状态（`tmcs.tmc_status` 按距离加权：畅通/缓行/拥堵/严重拥堵/未知） |
| `dur_min` / `dur_max` | float | 该路段覆盖步骤的耗时（`cost.duration`，秒）最小/最大值；Shapefile 中未知以 `-1.0` 表示 |
| `toll_min` / `toll_max` | float | 该路段覆盖步骤的收费（`cost.tolls`，元）最小/最大值；Shapefile 中未知以 `-1.0` 表示 |
| `tdist_min` / `tdist_max` | float | 该路段覆盖步骤的收费里程（`cost.toll_distance`，米）最小/最大值；Shapefile 中未知以 `-1.0` 表示 |
| `toll_road` | str | 收费路段名（`cost.toll_road`，频次最高的主名） |
| `orient` | str | 朝向（`orientation`，东/南/西/北/东北/西北/东南/西南，频次最高主名） |
| `instruct` | str | 完整导航指令文本（`instruction`，代表文本，如「沿唐山路向东行驶143米左转」） |
| `geometry` | geometry | 仅 LineString |

点层（node）字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `node_id` | int | 节点唯一编码，>0 |
| `geometry` | geometry | 节点坐标 |

面层（scope，所有范围类型均默认输出）：研究范围面要素，坐标同样转 WGS-84（EPSG:4326），文件为 `scope.geojson` / `scope.shp`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | str | 范围名称（admin 为行政区名、bbox 为 "bbox"、file 为文件名） |
| `adcode` | str | 行政区编码（admin 时有效，如 440300） |
| `citycode` | str | 城市编码（admin 时有效，如 0755） |
| `level` | str | 级别（admin 时有效：province/city/district） |
| `center` | str | 行政区中心点坐标（admin 时有效） |
| `geometry` | geometry | Polygon / MultiPolygon |

格网层（grid，默认输出）：采样格网多边形，文件为 `grid.geojson` / `grid.shp`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `row` / `col` | int | 格网行列号 |
| `in_scope` | int | 是否在范围内（1 参与采集 / 0 界外剔除） |
| `geometry` | geometry | Polygon |

蛇形途经点层（snake，默认输出）：4 条蛇形序列折线，文件为 `snake.geojson` / `snake.shp`。

| 字段 | 类型 | 说明 |
|---|---|---|
| `sequence` | str | 序列名：row_fwd / row_rev / col_fwd / col_rev |
| `n_points` | int | 该序列包含的采样点数 |
| `geometry` | geometry | LineString |

线段层（segments，默认输出）：拓扑构建前的中间层——汇总、去重、交点切分后的道路线段，文件为 `segments.geojson` / `segments.shp`。注意它是「道路线要素层」而非拓扑路网：无共享节点、长度为经纬度近似值、方向为原始证据计数、未做端点吸附；适合数据质量检查、调试与可视化，不能替代 `links`/`nodes` 做网络分析。

| 字段 | 类型 | 说明 |
|---|---|---|
| `segment_id` | int | 线段唯一编码，>0 |
| `length_m` | float | 经纬度近似长度（米），精确值见 link 层 `length` |
| `road_name` | str | 路名（频次最高的主名，冲突不再留空） |
| `road_names` | str | 逗号分隔的全部路名 |
| `source_ids` | str | 逗号分隔的来源步骤编号 |
| `action` / `road_type` / `tmc_status` | str | 转向动作 / 道路类型 / 拥堵状态（聚合到该线段的主标签） |
| `dur_min` / `dur_max` | float | 耗时（秒）最小/最大值（`cost.duration` 的 min/max，不累加） |
| `toll_min` / `toll_max` | float | 收费（元）最小/最大值（`cost.tolls` 的 min/max，不累加） |
| `tdist_min` / `tdist_max` | float | 收费里程（米）最小/最大值（`cost.toll_distance` 的 min/max，不累加） |
| `toll_road` / `orient` / `instruct` | str | 收费路段名 / 朝向 / 导航指令文本（聚合到该线段的主标签/代表文本） |
| `fwd_count` / `bwd_count` | int | 正向 / 反向经过的请求数（方向证据，已按请求指纹归一化） |
| `geometry` | geometry | LineString |

采样收益层（coverage_gain，配置 `run.monitor_interval > 0` 时输出）：采样收益监控快照，文件为 `coverage_gain.json`。用于观察「新增去重长度随请求数递减」的边际收益曲线、判断是否接近采全。

| 字段 | 类型 | 说明 |
|---|---|---|
| `n_requests` | int | 累计请求数（含缓存命中） |
| `cum_raw_m` | float | 累计原始折线长度（米，近似，未去重） |
| `snapshots[].request` | int | 快照对应的累计请求数 |
| `snapshots[].cum_raw_m` | float | 该时刻累计原始长度 |
| `snapshots[].unique_m` | float | 该时刻累计去重长度（米，近似） |
| `snapshots[].marginal_m` | float | 距上一快照的新增去重长度（边际收益） |

## 目录结构

```bash
amap-roadnet/
├── amap_roads/
│   ├── __init__.py
│   ├── __main__.py        # CLI 入口（python -m amap_roads）
│   ├── cli.py             # 参数解析 + 主流程编排
│   ├── config.py          # 运行配置（Config dataclass）
│   ├── coords.py          # GCJ-02 ↔ WGS-84 坐标转换
│   ├── scope.py           # 范围解析（admin/bbox/file）
│   ├── sampling.py        # 格网采样、多边形过滤
│   ├── routing.py         # 蛇形序列、OD 拆分
│   ├── fetch.py           # HTTP 请求、Key 注入、预算、并发限频
│   ├── parse.py           # 响应解析
│   ├── dedup.py           # 几何去重切分
│   ├── topo.py            # 拓扑构建 + 方向判定 + 重复/双向 link 合并
│   ├── gapfill.py         # 缺口补采（悬挂端点 + 路口缺口）
│   ├── monitor.py         # 采样收益监控（原始长度 + 去重长度快照）
│   ├── boundary.py        # 连通分量识别 + 边界孤立分量清理
│   ├── clean.py           # 几何清洗 + ID 重映射
│   ├── merge.py           # 路网合并
│   ├── optimize.py        # 路网优化工具集（自动去重 / 去伪节点 / 悬挂短枝修剪 / 拓扑校验）
│   ├── export.py          # 输出
│   ├── estimate.py        # 配额估算（--estimate）
│   └── store.py           # 缓存/检查点
├── config/
│   ├── example.yaml       # 配置示例（复制为 config.yaml 修改）
│   └── example.keys.txt   # key 文件示例（复制为 keys.txt 填入 key）
├── docs/
│   ├── how-it-works.md    # 图文原理说明（格网采样 / 蛇形 / OD 拆分 / 正反）
│   └── images/            # 原理图（SVG）
├── tests/
│   ├── test_smoke.py      # 主流程冒烟测试
│   ├── test_topology.py   # 拓扑端点吸附等价性回归
│   ├── test_topo_degenerate.py # 退化几何（空/零长线）拓扑健壮性回归
│   ├── test_dedup.py      # 去重切分等价性回归
│   ├── test_clip_multiline.py # 凹/多边界裁剪 MultiLineString 回归
│   ├── test_merge.py      # 路段合并（拓扑优化）
│   ├── test_gapfill.py    # 缺口补采（分级外延 + 缺口居中）
│   ├── test_p1.py         # P1 覆盖率与配额效率（多阶段采样 / 交错 / 监控 / 增量去重）
│   ├── test_p2.py         # P2 拓扑健壮性（dir 三态 / 重复 link 合并 / 清洗 / dedup 缓存 / 随机 OD）
│   ├── test_p0_2.py       # P0-2 路口缺口补采 / 边界孤立分量清理 / 抓取并发限频
│   ├── test_p0_chunking.py # P0 三项（精度网格化 / 计算分块 / 边界 polygon + 另存被剔除道路）
│   ├── test_p0_fixes.py   # P0 修复回归（失败重试 / 投影换算 / 失败 OD 续跑补采）
│   ├── test_p1_fixes.py   # P1 修复回归（分块采集 / tmcs-navi / 方向归一化 / 路名主名）
│   ├── test_p1_advanced.py # P1 下 4 点回归（硬预算 / 分散 OD / cost min-max / 朝向·指令）
│   ├── test_p2_fixes.py   # P2 修复回归（网络层 / estimate 边界 / UTM 跨带）
│   └── test_p2_advanced.py # P2 路网优化工具集回归（自动去重 / 去伪节点 / 悬挂短枝修剪 / 拓扑校验）
├── .github/
│   └── workflows/
│       └── ci.yml         # GitHub Actions CI（Python 3.9~3.13 矩阵 + pytest）
├── pyproject.toml         # 打包配置（pip install . 注册 amap_roads 命令）
├── requirements.txt
├── .gitignore
├── README.md
├── CONTRIBUTING.md
└── LICENSE
```

> 拓扑层（`topo.py`）为自实现核心逻辑，保证开箱即用。

## 配额估算

请求数 ≈ `4 × ceil((N-1)/(max_waypoints+1))`（N 为采样点数），加缺口补采请求。可用内置估算命令提前规划采集规模：

```bash
amap_roads --estimate                  # 输出所需 key 数（按个人认证 15 万/月）
amap_roads --estimate --n-keys 3       # 已有 3 个 key，输出可覆盖性与余量
amap_roads --estimate --key-quota 150000   # 按个人认证 300 万/月
```

- `--key-quota`：单个 key 月配额（默认 `150000` 个人认证）。
- `--n-keys`：已有 key 数量；提供后输出可覆盖性与剩余余量，否则输出所需 key 数。
- 估算报告含「网格加密对照」：以实际执行的最细间距减半时采样点约 ×4、请求量约 ×4，便于权衡精度与配额成本（多阶段配置下以 `spacing_stages` 最细档为基准，而非默认 `spacing`）。
- 多个 key 的月配额叠加使用（轮换分摊）；一般情况下获取城市路网远低于个人认证 15 万/月，需控制的是 QPS（个人 3 次/秒），应串行调用 + 限频；如需并发，用 `fetch_workers` + `fetch_qps` 保守限频（总 QPS ≤ key 数 × 单 key QPS）。

## 已知限制

- **不采全**：未被规划路线经过的道路不会出现；缺失多在匝道、立交、掉头等细微处。
- **接口折线可能不连续**（"留白"）：即使网页导航可连通，返回坐标也未必连续，无法补齐。
- **二维交点切分不能证明高架与地面可转向**。
- **dir 是"观测值"而非"法定值"**：只采到单方向不能证明法定单行。
- **不推断**车道数、法定单行、道路等级、法定限速等 v5 响应中不可靠的属性。
- **`action` / `road_type` / `tmc_status` 是"观测值"**：`action`（转向动作）、`road_type`（道路类型）来自导航指令归一化，受具体算路路径影响；`tmc_status`（拥堵状态）是采集时刻的瞬时快照、随时间变化，均非道路固有属性。
- **`dur_*` / `toll_*` / `tdist_*` 是"观测值快照"**：耗时/收费/收费里程来自 `cost`（采集时刻的算路估算，受当时路况/计费影响），且为「原始步骤属性」而非「子段累加」——存 min/max 避免重叠子段重复计数；跨时段对比时应以各自采集时刻为准。
- **`orient` / `instruct` 是"观测值"**：朝向与导航指令文本随具体算路路径而定，同一路段不同规划可能给出不同朝向/措辞，非道路固有属性。
- **拓扑合并导致 link 数减少**：合并后处理（联通性修复、路段合并），最终 link 数低于 segment 数，属预期。
- **路网优化工具集只做结构层处理**：`optimize` 的去伪节点/修剪悬挂枝基于几何 + 端点拓扑，不改变几何坐标、不引入新道路；修剪悬挂短枝可能误删真实的极短边（如掉头/匝道），建议设保守阈值。
- **自动去重只删「双向冗余」**：`dedup_duplicates` 仅合并同一端点对、方向语义可折叠的重复 link；`dir=1/-1` 的合法单向双线默认保留，避免误删一个行驶方向。


## 贡献指南

欢迎参与。开发规范、提交规范与测试说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 合规声明

- 本工具仅限科学研究与教育用途，不得用于商业或任何非法用途。
- 遵守[高德开放平台服务条款](https://lbs.amap.com/)；多 key 轮换仅用于自身合法持有 key 间的负载均衡与故障切换，不得用于规避配额限制；串行调用、遵守配额与频率。
- key 属个人凭证，通过 `config/keys.txt`、环境变量或运行时输入提供，**不要提交到 git**（`.gitignore` 已排除 `config/keys.txt`、`config/config.yaml`、缓存与成果）。
- 成果涉及测绘/地图发布的，依《测绘法》《地图管理条例》履行必要程序。

## License

本项目采用 [MIT License](LICENSE)，允许自由使用、复制、修改与分发，但须保留版权声明与许可声明。详见仓库根目录 `LICENSE` 文件。
