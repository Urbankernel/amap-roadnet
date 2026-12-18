# 贡献指南

感谢你对本项目的关注，欢迎参与贡献。

## 如何贡献

1. Fork 本仓库并 clone 到本地。
2. 基于 `main` 创建特性分支。
3. 开发并自测：运行 `python -m pytest tests/ -q`，全部通过后再提交。
4. 提交 Pull Request，说明改动点与验证结果。

## 代码规范

- 要求 Python ≥ 3.9，遵循 [PEP 8](https://peps.python.org/pep-0008/)。
- 模块统一以 `from __future__ import annotations` 开头，为函数与数据结构补充类型标注（参考 `config.py`、`topo.py` 的写法）。
- 命名：模块与文件用 `snake_case`，类用 `CamelCase`，函数与变量用 `snake_case`。
- 关键计算逻辑（拓扑构建、去重切分、坐标转换、空间索引等）须配套回归测试，保证优化前后结果等价。

## 提交规范

遵循 [Conventional Commits](https://www.conventionalcommits.org/) 约定，commit message 形如：

- `feat:` 新增功能
- `fix:` 修复缺陷
- `docs:` 文档变更
- `test:` 新增或修改测试
- `refactor:` 重构（不改变外部行为）
- `chore:` 构建、依赖等杂项

一个 commit 只做一件事，保持提交历史清晰可回溯。

## 测试

- 测试框架：[pytest](https://docs.pytest.org/)。
- 运行全部测试：`python -m pytest tests/ -q`
- 现有用例（16 个文件，按主题分组）：
  - 主流程与拓扑：`test_smoke.py`（冒烟）、`test_topology.py`（端点吸附等价）、`test_topo_degenerate.py`（空/零长退化几何）、`test_dedup.py`（去重属性回填 STRtree 等价）、`test_clip_multiline.py`（凹边界裁剪 MultiLineString）、`test_merge.py`（路段合并）、`test_p2.py`（dir 三态 / 重复 link 合并 / 清洗 / dedup 缓存 / 随机 OD）；
  - 补采与覆盖率：`test_gapfill.py`（缺口补采）、`test_p1.py`（多阶段采样 / 交错 / 监控 / 增量去重）、`test_p0_2.py`（路口缺口 / 边界孤立分量 / 并发限频）；
  - 分块与精度：`test_p0_chunking.py`（精度网格化 / 计算分块 / 边界 polygon）；
  - 回归修复：`test_p0_fixes.py`、`test_p1_fixes.py`、`test_p1_advanced.py`、`test_p2_fixes.py`、`test_p2_advanced.py`。

## 合规提醒

所有贡献须遵守 README「合规声明」：仅限科研/教育用途，控制请求频率，不提交 key 等个人凭证到仓库。
