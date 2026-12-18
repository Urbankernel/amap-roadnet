"""缓存与检查点（M1）。

- 请求指纹：由请求参数（不含 key）生成的稳定 ID，用于响应去重与断点复用。
- 响应缓存：每次成功响应落盘，命中指纹直接复用，不重复请求。
- 检查点：记录已用预算、已处理 OD 下标等，中断后可续跑。
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Optional


def fingerprint(params: Dict[str, Any]) -> str:
    """由请求参数字典生成稳定指纹（键排序，与传入顺序无关，不含 key）。"""
    s = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _response_path(cache_dir: str, fp: str) -> str:
    return os.path.join(cache_dir, "responses", fp + ".json")


def save_response(cache_dir: str, fp: str, data: Any) -> None:
    p = _response_path(cache_dir, fp)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)


def load_response(cache_dir: str, fp: str) -> Optional[Any]:
    p = _response_path(cache_dir, fp)
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def _checkpoint_path(cache_dir: str, slot: str) -> str:
    # 主采样沿用 checkpoint.json 保持向后兼容；其它阶段（如缺口补采）用独立文件，
    # 避免不同阶段的 od_index 互相覆盖，导致重跑后处理时步骤缺失。
    name = "checkpoint.json" if slot == "main" else f"checkpoint_{slot}.json"
    return os.path.join(cache_dir, name)


def save_checkpoint(cache_dir: str, state: Dict[str, Any], slot: str = "main") -> None:
    p = _checkpoint_path(cache_dir, slot)
    os.makedirs(cache_dir, exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def load_checkpoint(cache_dir: str, slot: str = "main") -> Dict[str, Any]:
    p = _checkpoint_path(cache_dir, slot)
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _dedup_cache_path(cache_dir: str, fp: str) -> str:
    return os.path.join(cache_dir, "dedup", fp + ".pkl")


def save_dedup_cache(cache_dir: str, fp: str, segment_gdf, merged) -> None:
    """把去重结果（segment GeoDataFrame + 已合并几何）落盘，供后处理参数变更重跑时复用。"""
    import pickle

    p = _dedup_cache_path(cache_dir, fp)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump({"segment_gdf": segment_gdf, "merged": merged}, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, p)


def load_dedup_cache(cache_dir: str, fp: str):
    """读取去重结果缓存，未命中返回 None。"""
    import pickle

    p = _dedup_cache_path(cache_dir, fp)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "rb") as f:
            data = pickle.load(f)
        return data["segment_gdf"], data["merged"]
    except Exception:
        return None
