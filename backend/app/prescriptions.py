"""就诊与医嘱存储（演示用内存态）。

流程对应真实医院的分层：

    患者挂号（选科室）→ 该科室医生看到患者 → 医生开单 → 患者端拿到清单排路线

科室隔离在**服务端**完成：医生端只能通过 `list_patients(dept_code=...)` 拿到
本科室患者，开单时也会校验患者是否属于该科室。前端拿不到其他科室的数据，
不是靠界面隐藏。

进程重启后恢复成预置患者（分布在四个科室，呼吸科故意留空以体现隔离）。
"""

from __future__ import annotations

import uuid
from collections import Counter
from copy import copy
from datetime import date, datetime, timedelta
from functools import wraps
from threading import Lock
from typing import Dict, List, Optional

from . import data_source
from . import rules
from . import service
from .estimator import QueueEstimator
from .models import Patient, Prescription

_PATIENTS: Dict[str, Patient] = {}
_PRESCRIPTIONS: Dict[str, Prescription] = {}
_SEQ: Dict[str, int] = {}          # 各科室就诊号流水
_IMAGING_SEQ: Dict[tuple[str, str, str], int] = {}
_BOOKING_LOCK = Lock()


def _booking_write(action):
    """本地演示的开单、取号和重置串行，避免重复发号或按已替换的医嘱发号。"""
    @wraps(action)
    def run(*args, **kwargs):
        with _BOOKING_LOCK:
            return action(*args, **kwargs)
    return run

# 预置患者：两个临床科室各两位（儿童内科 / 儿童外科）
_SEEDS = [
    ("P001", "张小雨", 6, "女", "peds_med", "发热、咳嗽 3 天"),
    ("P002", "李一诺", 3, "男", "peds_med", "反复喘息 1 周"),
    ("P003", "王梓涵", 8, "男", "peds_surg", "右下腹痛 1 天"),
    ("P004", "赵欣怡", 5, "女", "peds_surg", "跌倒后左肘肿痛 2 小时"),
]


def _next_visit_no(dept_code: str) -> str:
    n = _SEQ.get(dept_code, 0) + 1
    _SEQ[dept_code] = n
    prefix = (rules.dept_of_code(dept_code) or {}).get("prefix", "A")
    return f"{prefix}{n:03d}"


def _seed() -> None:
    _PATIENTS.clear()
    _PRESCRIPTIONS.clear()
    _SEQ.clear()
    _IMAGING_SEQ.clear()
    for pid, name, age, gender, dept_code, chief in _SEEDS:
        cfg = rules.dept_of_code(dept_code)
        _PATIENTS[pid] = Patient(
            patient_id=pid,
            name=name,
            age=age,
            gender=gender,
            department=cfg["name"] if cfg else "",
            dept_code=dept_code,
            visit_no=_next_visit_no(dept_code),
            chief_complaint=chief,
            created_at=datetime.now(),
        )


_seed()


def _to_dict(p: Patient) -> dict:
    rx = _PRESCRIPTIONS.get(p.prescription_id) if p.prescription_id else None
    return {
        "patient_id": p.patient_id,
        "name": p.name,
        "age": p.age,
        "gender": p.gender,
        "department": p.department,
        "dept_code": p.dept_code,
        "visit_no": p.visit_no,
        "chief_complaint": p.chief_complaint,
        "status": p.status,
        "prescription": rx.to_dict() if rx else None,
        "tickets": dict(p.tickets),
        "fixed_prefix": list(p.fixed_prefix),
        "imaging_bookings": dict(p.imaging_bookings),
    }


def register(name: str, age: int, gender: str, dept_code: str,
             chief: str = "") -> dict:
    """患者挂号：选定科室后进入该科室的待诊队列，只有该科室医生能看到。"""
    cfg = rules.dept_of_code(dept_code)
    if cfg is None:
        raise ValueError(f"未知科室：{dept_code!r}（请选择儿童内科或儿童外科）")

    name = (name or "").strip()
    if not name:
        raise ValueError("请填写姓名")

    pid = "P" + uuid.uuid4().hex[:6].upper()
    patient = Patient(
        patient_id=pid,
        name=name,
        age=max(0, min(120, int(age or 0))),
        gender=(gender or "未填").strip(),
        department=cfg["name"],
        dept_code=cfg["code"],
        visit_no=_next_visit_no(cfg["code"]),
        chief_complaint=(chief or "").strip() or "未填写",
        created_at=datetime.now(),
    )
    _PATIENTS[pid] = patient
    return _to_dict(patient)


def get_patient(patient_id: str) -> Optional[dict]:
    p = _PATIENTS.get(patient_id)
    return _to_dict(p) if p else None


def planning_snapshot(patient_id: str):
    """一次读取本次就诊的号码、顺序和医嘱，求解时释放写锁。"""
    with _BOOKING_LOCK:
        patient = get_patient(patient_id)
        return patient, copy(get_by_patient(patient_id)) if patient else None


def list_patients(dept_code: Optional[str] = None) -> List[dict]:
    """科室维度的患者列表。

    dept_code 为空时返回全部（仅供调试/统计），医生端一律传具体科室。
    """
    out: List[dict] = []
    for p in _PATIENTS.values():
        if dept_code and p.dept_code != dept_code:
            continue
        out.append(_to_dict(p))
    # 已开单的排后面，未处理的按挂号顺序在前
    out.sort(key=lambda x: (x["status"] == "issued", x["visit_no"]))
    return out


def waiting_count(dept_code: str) -> int:
    """该科室尚未开单的人数，用于患者端展示「前方还有几位」。"""
    return sum(1 for p in _PATIENTS.values()
               if p.dept_code == dept_code and p.status == "waiting")


def _reserve_imaging(patient, items, appointments, catalog):
    """校验整张医嘱后再替换预约。未挂号的项目可改约，已挂号的保留原时段。"""
    codes = [code for code in items if code in rules.IMAGING_CODES]
    if appointments is None:
        appointments = {}
    if not isinstance(appointments, dict) or appointments.keys() - set(codes):
        raise ValueError("预约项目与影像检查单不一致")
    existing = patient.imaging_bookings
    if any(code in patient.tickets and code not in codes for code in existing):
        raise ValueError("已挂号的影像检查不能撤销")
    now = data_source.planning_now() if codes else None
    result = {}
    for code in codes:
        name = catalog[code].name
        original = existing.get(code, {}).get("slot_start")
        value = appointments.get(code, original)
        if code in patient.tickets:
            if value != original:
                raise ValueError(f"「{name}」已挂号，不能更改预约时间")
            result[code] = existing[code]
            continue
        try:
            start = datetime.fromisoformat(value)
            if start.tzinfo is not None or start.isoformat(timespec="minutes") != value:
                raise ValueError()
            end = start + timedelta(hours=rules.IMAGING_SLOT_HOURS)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"请输入「{name}」的预约开始时间") from exc
        if start.minute or start.hour not in rules.IMAGING_SLOT_STARTS:
            raise ValueError(f"「{name}」请选择有效的预约档位")
        if now >= end:
            raise ValueError(f"「{name}」的预约时段已结束，请重新预约")
        result[code] = {"modality": rules.IMAGING_MODALITIES[code],
                        "slot_start": value, "slot_end": end.isoformat(timespec="minutes")}
    return result


@_booking_write
def issue(patient_id: str, items: List[str], doctor: str = "门诊医生",
          dept_code: Optional[str] = None, *, states=None, confirmed=None, group=None,
          appointments=None) -> Prescription:
    """医生开单。

    dept_code 非空时做归属校验：只有患者所挂科室的医生才能开单。
    这是隔离的硬约束，不是界面层的隐藏。
    """
    patient = _PATIENTS.get(patient_id)
    if patient is None:
        raise KeyError(f"未知患者：{patient_id}")
    if dept_code and patient.dept_code != dept_code:
        raise PermissionError(
            f"该患者挂的是「{patient.department}」，不属于本科室，无法开单"
        )
    cleaned = list(dict.fromkeys(str(i) for i in items if i))
    if not cleaned:
        raise ValueError("检查项目不能为空")
    catalog = rules.build_catalog()
    unknown = [code for code in cleaned if code not in catalog]
    if unknown:
        raise ValueError("未知检查项目：" + "、".join(unknown))
    if dept_code:
        cfg = rules.dept_of_code(dept_code)
        if cfg is None:
            raise ValueError(f"未知临床科室：{dept_code!r}")
        allowed = set(cfg["exams"])
        outside = [
            f"「{catalog[code].name}」" for code in cleaned
            if rules.LEGACY_TO_PEDIATRIC.get(code, code) not in allowed
        ]
        if outside:
            raise ValueError("、".join(dict.fromkeys(outside)) + f"不在「{cfg['name']}」可开检查范围内")
    states, confirmed = rules.normalize_checks(states, confirmed)
    if group is not None:
        if group not in ("routine", "imaging") or any(rules.exam_group(code) != group for code in cleaned):
            raise ValueError("请分别开具常规检查和影像检查")
        previous = get_by_patient(patient_id)
        checks = rules.exam_checks()
        related_codes = set(cleaned)
        if previous:
            related_codes.update(code for code in previous.items if rules.exam_group(code) == group)
        condition_ids = {row["condition_id"] for row in checks["required_conditions"] if row["exam_id"] in related_codes}
        if any(catalog[code].requires_fasting for code in related_codes):
            condition_ids.add("S01")
        rule_ids = {row["rule_id"] for row in checks["prerequisite_checks"] if row["after_exam_id"] in related_codes}
        rule_ids.update(dep.rule_id for dep in rules.build_dependencies() if dep.after in related_codes)
        states = {code: value for code, value in states.items() if code in condition_ids}
        confirmed = [code for code in confirmed if code in rule_ids]
        if previous:
            cleaned.extend(code for code in previous.items if rules.exam_group(code) != group)
            states = {**{code: value for code, value in previous.states.items() if code not in condition_ids}, **states}
            confirmed.extend(code for code in previous.confirmed_prerequisites if code not in rule_ids)
    selected = set(cleaned)
    dependencies = rules.dependencies_for(cleaned, confirmed=confirmed)
    missing = [
        f"「{catalog[dep.after].name}」缺少前置检查「{catalog[dep.before].name}」"
        for dep in dependencies
        if dep.before not in selected
    ]
    if missing:
        raise ValueError("；".join(dict.fromkeys(missing)) + "，请补齐后再开单")

    if group == "routine":
        if appointments:
            raise ValueError("常规检查单不能更改影像预约")
    elif any(code in rules.IMAGING_CODES for code in cleaned):
        patient.imaging_bookings = _reserve_imaging(patient, cleaned, appointments, catalog)

    rx = Prescription(
        prescription_id="RX" + uuid.uuid4().hex[:8],
        patient_id=patient_id,
        patient_name=patient.name,
        department=patient.department,
        doctor=doctor,
        items=cleaned,
        status="issued",
        created_at=datetime.now(),
        states=states,
        confirmed_prerequisites=confirmed,
    )
    _PRESCRIPTIONS[rx.prescription_id] = rx
    patient.status = "issued"
    patient.prescription_id = rx.prescription_id
    retained = []
    changes = []
    for code in patient.fixed_prefix:
        if code not in selected:
            continue
        required = [catalog[d.before].name for d in dependencies
                    if d.after == code and d.before in selected and d.before not in retained]
        if required:
            changes.append(f"新医嘱要求先做「{'、'.join(required)}」，已解除「{catalog[code].name}」的固定顺序，保留原票号")
        else:
            retained.append(code)
    patient.fixed_prefix = retained
    rx.note = "。".join(changes)
    return rx


@_booking_write
def set_patient_fasting(patient_id: str, prescription_id: str, confirmed: Optional[bool]) -> Prescription:
    """只更新当前医嘱的患者空腹声明，换单后必须重新确认。"""
    if patient_id not in _PATIENTS:
        raise KeyError(f"未知患者：{patient_id}")
    rx = get_by_patient(patient_id)
    if rx is None or rx.prescription_id != prescription_id:
        raise ValueError("医嘱已变更，请刷新当前医嘱后再确认空腹状态")
    if confirmed is not None and type(confirmed) is not bool:
        raise ValueError("请提交有效的空腹确认结果")
    catalog = rules.build_catalog()
    if not any(catalog[code].requires_fasting for code in rx.items):
        raise ValueError("本单没有需要确认空腹的检查项目")
    if confirmed is True and rx.states.get("S01") is False:
        raise ValueError("医生已记录当前未满足空腹条件，请联系开单医生核实")
    rx.patient_fasting = confirmed
    return rx


def items_of(patient_id: str) -> List[str]:
    """医嘱里的全部检查项目（保持开单顺序）。"""
    rx = get_by_patient(patient_id)
    return list(rx.items) if rx else []


def remaining_items(patient_id: str) -> List[str]:
    """还没取号的检查项目。"""
    p = _PATIENTS.get(patient_id)
    if p is None:
        return []
    rx = _PRESCRIPTIONS.get(p.prescription_id) if p.prescription_id else None
    if rx is None:
        return []
    return [c for c in rx.items if c not in p.tickets]


def missing_prerequisites(patient_id: str, items: List[str]) -> List[List[str]]:
    """返回取号所需但缺失、尚未取号或在本次选择中顺序错误的前置检查。

    返回 [[缺前置的项目编码, 前置编码, ...], ...]，空列表表示合法。
    这是「强制先挂前置」的服务端闸门：即使前端被绕过，这里也会拦下来。
    """
    p = _PATIENTS.get(patient_id)
    if p is None:
        raise KeyError(f"未知患者：{patient_id}")
    rx = get_by_patient(patient_id)
    if rx is None:
        return []
    plan = set(rx.items)
    chosen = {code: position for position, code in enumerate(dict.fromkeys(map(str, items)))}
    taken = set(p.tickets)
    missing: Dict[str, set] = {}
    for dep in rules.dependencies_for(rx.items, confirmed=rx.confirmed_prerequisites):
        if dep.after not in chosen:
            continue
        before_taken = dep.before in taken
        before_chosen = dep.before in chosen and chosen[dep.before] < chosen[dep.after]
        if dep.before not in plan or (not before_taken and not before_chosen):
            missing.setdefault(dep.after, set()).add(dep.before)
    return [[after, *sorted(pre)] for after, pre in missing.items()]


def _next_ticket_numbers(rx, catalog, queues, batch, taken):
    numbers = {}
    issued_per_department = Counter()
    for code in rx.items if batch is None else batch:
        if code in taken or code in rules.IMAGING_CODES:
            continue
        dept = catalog[code].department
        queue = queues.get(dept)
        if queue and queue.next_ticket is not None and queue.serving_no is not None:
            numbers[code] = queue.next_ticket + issued_per_department[dept]
            if batch is not None:
                issued_per_department[dept] += 1
    return numbers


def ticket_blockers(rx, catalog, queues, *, now, batch=None, taken=None) -> Dict[str, List[str]]:
    """列表按各项单独取号估算，提交时则计入同一批次的前序占号。"""
    if rx is None:
        return {}
    estimator = QueueEstimator(queues.values())
    if taken is None:
        taken = _PATIENTS[rx.patient_id].tickets
    numbers = _next_ticket_numbers(rx, catalog, queues, batch, taken)
    offsets = {code: estimator.call_offset(catalog[code].department, number) for code, number in numbers.items()}
    blockers = rules.exam_blockers(rx.items, rx.states, rx.confirmed_prerequisites, catalog, now=now,
                                 patient_fasting_status=rx.fasting_status)
    # 影像项目不走科室普通队列，按预约的检查类型 + 时段单独校验。
    for code in rx.items:
        if code not in rules.IMAGING_CODES or code in taken:
            continue
        booking = _PATIENTS[rx.patient_id].imaging_bookings.get(code)
        if not booking or now >= datetime.fromisoformat(booking["slot_end"]):
            reason = "预约时段已结束" if booking else "尚未预约"
            blockers.setdefault(code, []).append(f"「{catalog[code].name}」{reason}，请联系医生重新预约")
    deps = rules.dependencies_for(rx.items, confirmed=rx.confirmed_prerequisites)
    for dep in deps:
        if dep.before not in rx.items:
            reason = f"「{catalog[dep.after].name}」缺少前置检查「{catalog[dep.before].name}」，请联系医生补开医嘱"
            if reason not in blockers.setdefault(dep.after, []):
                blockers[dep.after].append(reason)
    rules.blocked_in_dependency_order(rx.items, deps, blockers, catalog)

    # 新号预计超窗只影响本次取号，不能据此推断其后置检查一定无法执行。
    projected = rules.window_blockers(offsets, catalog, now=now, call_offsets=offsets)
    for code, reasons in blockers.items():
        projected[code] = list(dict.fromkeys([*projected.get(code, ()), *reasons]))
    return projected


def _validate_fixed_booking(patient, rx, pending, prefix, catalog, queues, now):
    routine_items = [code for code in rx.items if code not in rules.IMAGING_CODES]
    pending_routine = [code for code in pending if code not in rules.IMAGING_CODES]
    prefix_routine = [code for code in prefix if code not in rules.IMAGING_CODES]
    if not pending_routine and not prefix_routine:
        return
    predicted = {**patient.tickets, **_next_ticket_numbers(rx, catalog, queues, pending_routine, patient.tickets)}
    options = dict(now=now, states=queues, preparation=rx.states, confirmed=rx.confirmed_prerequisites,
                   patient_fasting_status=rx.fasting_status)
    plan = service.recommend(routine_items, tickets=predicted, fixed_prefix=prefix_routine, **options)
    unavailable = {row["code"]: row["reasons"] for row in plan.deferred}
    rejected = [message for code in pending_routine for message in unavailable.get(code, ())]
    if rejected:
        rejected = list(dict.fromkeys(rejected))
        rejected.sort(key=lambda message: "时间窗" not in message)
        raise ValueError("；".join(rejected) + " 请调整取号顺序后重试。")
    active_prefix = [code for code in prefix_routine if code not in unavailable]
    if plan.order()[:len(active_prefix)] != active_prefix or not set(pending_routine).issubset(plan.order()):
        raise ValueError("暂时无法核实这组项目的执行顺序，请调整取号顺序后重试")
    # 非自选项目可以因自身的准备条件或时间窗另约。只有本次选择新挤出
    # 了原可安排的项目时才拦截，以免无关项目阻塞整张医嘱。
    window_conflicts = [row for row in plan.deferred if any("时间窗" in msg for msg in row["reasons"])]
    if window_conflicts:
        previous_prefix = [code for code in patient.fixed_prefix if code not in rules.IMAGING_CODES]
        previous = service.recommend(routine_items, tickets=patient.tickets, fixed_prefix=previous_prefix, **options)
        newly_blocked = [row["reasons"][0] for row in window_conflicts if row["code"] in previous.order()]
        if newly_blocked:
            raise ValueError("；".join(newly_blocked) + " 请调整取号顺序，先安排有时间窗的项目。")


@_booking_write
def take_tickets(patient_id: str, items: List[str], *, mode: str = "recommended",
                 prescription_id: Optional[str] = None, group=None,
                 appointments=None) -> Dict[str, object]:
    """按给定顺序为若干检查项目取号——每个项目一个号。

    常规号由叫号系统按科室发放，影像号按检查类型和预约时段发放。
    `items` 的顺序决定同一队列中的发号顺序。
    """
    p = _PATIENTS.get(patient_id)
    if p is None:
        raise KeyError(f"未知患者：{patient_id}")
    if mode not in ("recommended", "custom"):
        raise ValueError("请选择按推荐顺序或自选顺序取号")
    if prescription_id is not None and prescription_id != p.prescription_id:
        raise ValueError("医嘱已更新，请刷新检查清单后重新选择取号项目")

    catalog = rules.build_catalog()
    if appointments is not None:
        raise ValueError("影像预约时间由医生开单时确定，患者不能修改")
    allowed = set(remaining_items(patient_id))
    pending = [code for code in dict.fromkeys(map(str, items)) if code in allowed]
    groups = {rules.exam_group(code) for code in pending}
    if len(groups) > 1 or (group is not None and (group not in ("routine", "imaging") or groups - {group})):
        raise ValueError("请分别为常规检查和影像检查取号")
    if not pending:
        return {"tickets": dict(p.tickets), "issued": [], "fixed_prefix": list(p.fixed_prefix)}
    rx = get_by_patient(patient_id)
    now = data_source.planning_now()
    queues = data_source.get_snapshot(now)
    blocked = ticket_blockers(rx, catalog, queues, now=now, batch=pending)
    messages = [message for code, reasons in blocked.items() if code in pending for message in reasons]
    problems = missing_prerequisites(patient_id, pending)
    if problems:
        plan = set(rx.items)
        for code, *required in problems:
            exam = catalog[code].name
            absent = [f"「{catalog[c].name}」" for c in required if c not in plan]
            waiting = [f"「{catalog[c].name}」" for c in required if c in plan]
            if absent:
                messages.append(f"「{exam}」缺少前置检查{'、'.join(absent)}，请联系医生补开医嘱")
            if waiting:
                messages.append(f"「{exam}」需先为前置检查{'、'.join(waiting)}取号")
    if messages:
        raise ValueError("；".join(dict.fromkeys(messages)))

    routine_pending = [code for code in pending if code not in rules.IMAGING_CODES]
    prefix = [*p.fixed_prefix, *routine_pending] if mode == "custom" else list(p.fixed_prefix)
    if prefix and routine_pending:
        _validate_fixed_booking(p, rx, pending, prefix, catalog, queues, now)

    issued: List[dict] = []
    for code in pending:
        exam = catalog[code]
        if code in rules.IMAGING_CODES:
            booking = p.imaging_bookings.get(code)
            if not booking:
                raise ValueError(f"「{exam.name}」尚未预约，请联系医生重新预约")
            key = (booking["modality"], booking["slot_start"], booking["slot_end"])
            number = _IMAGING_SEQ.get(key, 0) + 1
            _IMAGING_SEQ[key] = number
            p.tickets[code] = number
            issued.append({"code": code, "name": exam.name, "department": exam.department,
                           "ticket": number, "appointment_queue": booking})
            continue
        res = data_source.take_ticket(exam.department, now=now)
        if not res.get("ok"):
            error = res.get("error") or f"{exam.name}取号失败"
            if issued:
                issued_text = "、".join(f"「{row['name']}」{row['ticket']}号" for row in issued)
                error = f"{error}。已取到{issued_text}，请刷新后继续为剩余项目取号"
            raise ValueError(error)
        ticket = int(res["ticket"])
        p.tickets[code] = ticket
        if mode == "custom":
            p.fixed_prefix.append(code)
        issued.append({
            "code": code,
            "name": exam.name,
            "department": exam.department,
            "ticket": ticket,
            "serving_no": res.get("serving_no"),
            "ahead": res.get("ahead"),
            "wait_minutes": res.get("wait_minutes"),
        })

    return {"tickets": dict(p.tickets), "issued": issued, "fixed_prefix": list(p.fixed_prefix)}


def get_by_patient(patient_id: str) -> Optional[Prescription]:
    patient = _PATIENTS.get(patient_id)
    if patient and patient.prescription_id:
        return _PRESCRIPTIONS.get(patient.prescription_id)
    return None


def get(prescription_id: str) -> Optional[Prescription]:
    return _PRESCRIPTIONS.get(prescription_id)


def imaging_queue_snapshot(now: datetime, *, day: date | None = None) -> List[dict]:
    catalog = rules.build_catalog()
    with _BOOKING_LOCK:
        bookings_by_queue = {}
        for patient in _PATIENTS.values():
            for code, booking in patient.imaging_bookings.items():
                if day is not None and booking["slot_start"][:10] != day.isoformat():
                    continue
                key = (booking["modality"], booking["slot_start"], booking["slot_end"])
                bookings_by_queue.setdefault(key, []).append({
                    "patient_name": patient.name, "visit_no": patient.visit_no,
                    "patient_id": patient.patient_id,
                    "exam_name": catalog[code].name, "ticket": patient.tickets.get(code),
                })
    snapshot = []
    for (modality, start_text, end_text), bookings in sorted(bookings_by_queue.items()):
        start = datetime.fromisoformat(start_text)
        end = datetime.fromisoformat(end_text)
        snapshot.append({
            "modality": modality,
            "slot_start": start_text,
            "slot_end": end_text,
            "issued_count": sum(row["ticket"] is not None for row in bookings),
            "reserved_count": len(bookings),
            "patient_count": len({booking["patient_id"] for booking in bookings}),
            "bookings": sorted(bookings, key=lambda booking: (booking["ticket"] is None, booking["ticket"])),
            "status": "closed" if now >= end else "active" if now >= start else "upcoming",
        })
    return snapshot


@_booking_write
def reset() -> None:
    """演示重置：清空挂号与医嘱，恢复预置患者。"""
    _seed()
