"""HTTP 请求与预算控制（M1）。

调用高德 v5 路线规划2.0 驾车接口。命中缓存则不发请求、不计预算。
支持多 key 轮换：业务失败（key 无效/配额超限）时不落缓存，便于调用方切换 key 重试。
支持并发抓取：线程安全的 RateLimiter 控制总 QPS，规避高德限频/封禁风险（保守默认）。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from . import store

V5_URL = "https://restapi.amap.com/v5/direction/driving"

# key 相关错误码：命中这些应切换下一个 key 重试（而非终止）。
# 10001 key 不存在/无效；10002 key 类型不匹配；10003 IP 非法；
# 10004 权限不足；10019 日配额超限；10020 无此接口权限；10044 QPS 超限。
KEY_ERROR_CODES = {"10001", "10002", "10003", "10004", "10019", "10020", "10044"}


class RateLimiter:
    """线程安全的全局限频器（最小请求间隔）。

    并发抓取时，多个 worker 共享同一个 limiter，确保真实请求的总速率不超过 qps。
    缓存命中不发请求，不经过 limiter（由 request_once 保证）。
    """

    def __init__(self, qps: float):
        self.min_interval = (1.0 / qps) if qps and qps > 0 else 0.0
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        """阻塞直到距上次请求间隔 >= min_interval（qps<=0 时不限）。"""
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            wait = self._last + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._last = now


def fmt_point(pt: Tuple[float, float]) -> str:
    """坐标格式化为「经度,纬度」，保留 6 位小数。"""
    return f"{pt[0]:.6f},{pt[1]:.6f}"


def build_params(
    key: str,
    origin: Tuple[float, float],
    destination: Tuple[float, float],
    waypoints: Optional[List[Tuple[float, float]]] = None,
    strategy: str = "32",
    show_fields: str = "polyline,cost,navi,tmcs",
) -> Dict[str, str]:
    """构造 v5 驾车规划请求参数。"""
    p: Dict[str, str] = {
        "key": key,
        "origin": fmt_point(origin),
        "destination": fmt_point(destination),
        "strategy": strategy,
        "show_fields": show_fields,
    }
    if waypoints:
        p["waypoints"] = ";".join(fmt_point(w) for w in waypoints)
    return p


def is_key_error(data: Any) -> bool:
    """判断响应是否因 key 无效/配额超限而失败（用于多 key 轮换）。"""
    if not isinstance(data, dict):
        return True
    if str(data.get("status")) == "1":
        return False
    return str(data.get("infocode")) in KEY_ERROR_CODES


def err_hint(data: Any) -> str:
    """提取业务错误提示，便于日志定位。"""
    if not isinstance(data, dict):
        return "无响应体"
    return f"infocode={data.get('infocode')} info={data.get('info')}"


def request_once(
    key: str,
    origin: Tuple[float, float],
    destination: Tuple[float, float],
    waypoints: Optional[List[Tuple[float, float]]],
    cache_dir: str,
    strategy: str = "32",
    show_fields: str = "polyline,cost,navi,tmcs",
    timeout: float = 10.0,
    limiter: Optional[RateLimiter] = None,
) -> Tuple[str, Any, bool]:
    """执行一次请求，返回 (指纹, 响应JSON, 是否命中缓存)。

    - 命中缓存：不发请求，`from_cache=True`。
    - 业务失败（status != '1'，如 key 无效/配额超限）：不落缓存，`from_cache=False`，
      由调用方根据 `is_key_error()` 切换 key 重试。
    - 网络/HTTP 异常：直接抛出，由调用方捕获。
    - limiter：可选并发限频器；仅在「真正要发请求」前 wait（缓存命中不受限）。
    """
    params = build_params(key, origin, destination, waypoints, strategy, show_fields)
    fp_params = {k: v for k, v in params.items() if k != "key"}
    fp = store.fingerprint(fp_params)

    cached = store.load_response(cache_dir, fp)
    if cached is not None:
        return fp, cached, True

    if limiter is not None:
        limiter.wait()

    resp = requests.get(V5_URL, params=params, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("status")) == "1":
        store.save_response(cache_dir, fp, data)
    return fp, data, False


def request_once_with_retry(
    key: str,
    origin: Tuple[float, float],
    destination: Tuple[float, float],
    waypoints: Optional[List[Tuple[float, float]]],
    cache_dir: str,
    strategy: str = "32",
    show_fields: str = "polyline,cost,navi,tmcs",
    timeout: float = 10.0,
    limiter: Optional[RateLimiter] = None,
    retries: int = 3,
    backoff_base: float = 1.0,
) -> Tuple[str, Any, bool]:
    """带指数退避重试的请求封装（仅针对网络/HTTP 类瞬时错误）。

    - `retries`：同一 key 的总尝试次数（含首次），>=1。
    - `backoff_base`：退避基座（秒），第 i 次失败后 `sleep(backoff_base * 2**i)`。
    - key 类错误（配额超限 / key 无效等）不抛异常、由 `request_once` 以业务错误码返回，
      仍由调用方 `is_key_error` 判定后切换 key，本函数不做处理。
    - 全部尝试仍失败时抛出最后一次异常，交由调用方切换 key 或记录失败 OD。
    """
    last_exc: Optional[Exception] = None
    n = max(1, int(retries or 0))
    for i in range(n):
        try:
            return request_once(
                key, origin, destination, waypoints, cache_dir,
                strategy, show_fields, timeout, limiter,
            )
        except Exception as e:  # 网络 / HTTP 类瞬时错误：退避重试
            last_exc = e
            if i < n - 1:
                time.sleep(backoff_base * (2 ** i))
    raise last_exc  # type: ignore[misc]
