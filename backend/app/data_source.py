"""数据源：科室队列快照 + 患者检查申请。

两种模式
--------
远程模式（默认）：从模拟叫号系统 / 医院排队服务拉取实时快照。
    接口：GET {API_BASE_URL}/queue/snapshot
    失败时自动降级为"上一次成功的快照"，并标记 stale，不阻断推荐。

本地模式：使用下方写死的数据，用于离线调试。

规划基准时刻
------------
Web 推荐和取号在每次请求读取本机当前时间，作为预计行程的起点。
SNAPSHOT_TIME 保留给命令行内置算例和可复现的验证。

接口约定
--------
GET {API_BASE_URL}/queue/snapshot
{
  "snapshot_time": "2026-10-31T23:50:12",
  "departments": [
    {"department": "检验科", "queue_length": 18, "wait_minutes": 40.0}
  ]
}

只要响应能映射成 (department, queue_length, wait_minutes) 三元组，其余字段都可以忽略。
"""

from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError

from .models import DepartmentState

# ===========================================================================
# 配置
# ===========================================================================
USE_REMOTE_API = True                     # True 时从端口拉取，False 时用本地写死数据
API_BASE_URL = "http://127.0.0.1:9000"    # 模拟叫号系统地址
API_TIMEOUT = 2.0                         # 秒
CACHE_TTL = 2.0                           # 秒。避免每个请求都打一次医院接口

# 固定算例独立于 Web 服务时钟。
SNAPSHOT_TIME = datetime(2026, 10, 31, 9, 5)


def planning_now() -> datetime:
    return datetime.now()

# 本地兜底数据（远程可用时不会用到）：执行科室队列现状
DEPARTMENT_SNAPSHOT: Dict[str, dict] = {
    "检验科": {"queue_length": 18, "wait_minutes": 40, "serving_no": 20, "service_minutes": 2, "next_ticket": 39},
    "心电科": {"queue_length": 6, "wait_minutes": 15, "serving_no": 5, "service_minutes": 3, "next_ticket": 12},
    "脑电图室": {"queue_length": 3, "wait_minutes": 12, "serving_no": 8, "service_minutes": 5, "next_ticket": 12},
    "超声科": {"queue_length": 12, "wait_minutes": 40, "serving_no": 30, "service_minutes": 4, "next_ticket": 43},
    "放射科": {"queue_length": 9, "wait_minutes": 25, "serving_no": 10, "service_minutes": 3, "next_ticket": 20},
    "呼吸科": {"queue_length": 4, "wait_minutes": 12, "serving_no": 3, "service_minutes": 4, "next_ticket": 8},
    "内镜中心": {"queue_length": 2, "wait_minutes": 15, "serving_no": 6, "service_minutes": 8, "next_ticket": 9},
    "眼科": {"queue_length": 5, "wait_minutes": 18, "serving_no": 12, "service_minutes": 3, "next_ticket": 18},
}

# 患者申请：一次问诊后同时开立的多项检查
PATIENT_REQUEST: dict = {
    "patient_id": "P20261031001",
    "exam_codes": ["EX01", "EX30", "EX20", "EX16", "EX24"],
    "is_fasting": True,
    "completed": {},
}

# ===========================================================================
# 运行时状态
# ===========================================================================
_cache: Dict[str, Any] = {"states": None, "at": 0.0}
# 本地模式下按科室累计已发出的号，保证连续取号不会重号
_local_issued: Dict[str, int] = {}
_status: Dict[str, Any] = {
    "ok": True,
    "source": "remote",
    "error": "",
    "fetched_at": None,
    "age_seconds": None,
}


def configure(enabled: Optional[bool] = None, base_url: Optional[str] = None,
              timeout: Optional[float] = None, cache_ttl: Optional[float] = None) -> None:
    """在启动时切换数据源。"""
    global USE_REMOTE_API, API_BASE_URL, API_TIMEOUT, CACHE_TTL
    if enabled is not None:
        USE_REMOTE_API = bool(enabled)
    if base_url:
        API_BASE_URL = base_url.rstrip("/")
    if timeout is not None:
        API_TIMEOUT = float(timeout)
    if cache_ttl is not None:
        CACHE_TTL = max(0.0, float(cache_ttl))
    _cache["states"] = None
    _cache["at"] = 0.0
    _local_issued.clear()


# ===========================================================================
# 远程获取
# ===========================================================================
def fetch_snapshot_from_api(
    base_url: Optional[str] = None,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """从排队服务拉取快照，返回原始 JSON。"""
    url = f"{(base_url or API_BASE_URL).rstrip('/')}/queue/snapshot"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout or API_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def queue_dashboard_request(action: str, body: Optional[Dict[str, Any]] = None) -> tuple[int, Dict[str, Any]]:
    """通过当前数据源读取看板，或转发模拟器的固定操作。"""
    if not USE_REMOTE_API:
        return 503, {"error": "本地静态队列模式下未连接模拟叫号服务"}
    try:
        if action == "snapshot":
            data = fetch_snapshot_from_api()
            if isinstance(data, dict) and isinstance(data.get("departments"), list):
                return 200, data
            raise ValueError("队列快照格式无效")
        if action not in ("event", "reset"):
            raise ValueError(f"未知模拟队列操作：{action}")
        request = urllib.request.Request(
            f"{API_BASE_URL}/queue/{action}", method="POST",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            data=json.dumps(body or {}).encode("utf-8"),
        )
        with urllib.request.urlopen(request, timeout=API_TIMEOUT) as response:
            data = json.load(response)
            if not isinstance(data, dict):
                raise ValueError("模拟叫号响应格式无效")
            if data.get("ok"):
                _cache["at"] = 0.0
            return response.status, data
    except HTTPError as exc:
        with exc:
            try:
                data = json.load(exc)
            except (ValueError, OSError):
                data = {"error": "模拟叫号服务暂不可用"}
        return exc.code, data
    except (OSError, ValueError):
        return 502, {"error": "无法连接模拟叫号服务"}


def _to_states(raw: Dict[str, Any], now: datetime) -> Dict[str, DepartmentState]:
    states: Dict[str, DepartmentState] = {}
    for item in raw.get("departments", []):
        name = item.get("department")
        if not name:
            continue
        serving = item.get("serving_no")
        service = item.get("service_minutes")
        states[name] = DepartmentState(
            department=name,
            queue_length=int(item.get("queue_length", 0)),
            wait_minutes=float(item.get("wait_minutes", 0.0)),
            updated_at=now,
            serving_no=None if serving is None else int(serving),
            service_minutes=None if service is None else float(service),
            next_ticket=None if item.get("next_ticket") is None else int(item["next_ticket"]),
        )
    return states


def _local_states(now: datetime) -> Dict[str, DepartmentState]:
    return {
        dept: DepartmentState(
            department=dept,
            queue_length=int(item.get("queue_length", 0)),
            wait_minutes=float(item.get("wait_minutes", 0.0)),
            updated_at=now,
            serving_no=item.get("serving_no"),
            service_minutes=item.get("service_minutes"),
            next_ticket=item.get("next_ticket"),
        )
        for dept, item in DEPARTMENT_SNAPSHOT.items()
    }


# ===========================================================================
# 统一入口
# ===========================================================================
def get_snapshot(now: Optional[datetime] = None) -> Dict[str, DepartmentState]:
    """取得科室队列快照。

    远程模式下带 2 秒缓存；拉取失败时退回到上一次成功的结果并标记 stale，
    只有在从未成功过的情况下才使用本地写死数据。
    """
    if now is None:
        now = planning_now()
    if not USE_REMOTE_API:
        _status.update(ok=True, source="local", error="", age_seconds=0.0)
        return _local_states(now)

    now_ts = time.time()
    if _cache["states"] is not None and now_ts - _cache["at"] < CACHE_TTL:
        _status["age_seconds"] = round(now_ts - _cache["at"], 1)
        return _cache["states"]

    try:
        raw = fetch_snapshot_from_api()
        states = _to_states(raw, now)
        if not states:
            raise ValueError("接口返回的科室列表为空")
        _cache.update(states=states, at=now_ts)
        _status.update(
            ok=True, source="remote", error="",
            fetched_at=datetime.now().strftime("%H:%M:%S"), age_seconds=0.0,
        )
        return states
    except Exception as exc:
        if _cache["states"] is not None:
            _status.update(
                ok=False, source="cache", error=str(exc),
                age_seconds=round(now_ts - _cache["at"], 1),
            )
            return _cache["states"]

        _status.update(ok=False, source="local", error=str(exc), age_seconds=None)
        return _local_states(now)


def reset_local_issued() -> None:
    """演示重置时清空本地取号计数。"""
    _local_issued.clear()


def last_status() -> Dict[str, Any]:
    """最近一次取数的健康状态，供前端显示"数据新鲜度"。"""
    return dict(_status)


def probe(base_url: Optional[str] = None, timeout: float = 1.5) -> bool:
    """启动时探测数据源是否可达。"""
    try:
        fetch_snapshot_from_api(base_url, timeout)
        return True
    except Exception:
        return False


def take_ticket(department: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """向叫号系统取一个新号（相当于在取号机上点一下）。

    远程模式调 POST {API_BASE_URL}/queue/take；失败或本地模式时，
    按当前快照推一个保守号，保证前端流程不断。
    """
    if USE_REMOTE_API:
        url = f"{API_BASE_URL.rstrip('/')}/queue/take"
        request = urllib.request.Request(
            url,
            data=json.dumps({"department": department}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=API_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                _cache["at"] = 0.0
            data.setdefault("source", "remote")
            return data
        except Exception as exc:
            fallback_error = str(exc)
    else:
        fallback_error = "本地模式"

    st = get_snapshot(now).get(department)
    if st is None:
        return {"ok": False, "error": f"取号失败：{fallback_error}"}
    issued = _local_issued.get(department, 0)
    base = st.next_ticket if st.next_ticket is not None else int(st.queue_length) + 1
    ticket = int(base) + issued
    _local_issued[department] = issued + 1
    per = float(st.service_minutes or 0.0)
    return {
        "ok": True,
        "department": department,
        "ticket": ticket,
        "serving_no": st.serving_no,
        "ahead": int(st.queue_length) + issued,
        "wait_minutes": float(st.wait_minutes) + issued * per,
        "source": "fallback",
        "error": fallback_error,
    }


def get_patient_request() -> dict:
    """取得患者检查申请。真实场景由医嘱系统按 patient_id 查询。"""
    return dict(PATIENT_REQUEST)


def build_request(
    exam_codes: List[str],
    *,
    patient_id: str = "UNKNOWN",
    is_fasting: bool = True,
    completed: Optional[Dict[str, float]] = None,
) -> dict:
    return {
        "patient_id": patient_id,
        "exam_codes": list(exam_codes),
        "is_fasting": is_fasting,
        "completed": dict(completed or {}),
    }
