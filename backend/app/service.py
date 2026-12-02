"""推荐服务：把「患者申请 + 队列快照 + 规则库」组装成一次求解。

这是未来 FastAPI 接口 `POST /recommend` 的实现体，接口层只需做参数校验与鉴权。
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from . import rules as rules_mod
from .cp_sat import CpSatExamScheduler
from .estimator import QueueEstimator
from .models import DepartmentState, Exam, Plan, TicketReminder, TimeWindow
from .solver import ExamScheduler


class RequestError(ValueError):
    """请求本身不合法（项目不存在、科室缺快照等）。"""


def _shift_windows(windows: Sequence[TimeWindow], now_minute: float) -> List[TimeWindow]:
    """把「距 00:00 的绝对分钟」换算成「距快照时刻的相对分钟」。"""
    return [
        replace(w, open_minute=w.open_minute - now_minute, close_minute=w.close_minute - now_minute)
        for w in windows
    ]


def _dedup(seq: Sequence[str]) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for item in seq:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def split_ticket_block(
    exams: Sequence[Exam],
    dependencies: Sequence,
    tickets: Dict[str, int],
    completed: Dict[str, float],
) -> Tuple[List[str], List[str]]:
    """算出「已挂号块」：已取号的项目，加上必须一起做的前置。

    口径（与产品定义一致）：

    * 号在手里 → 属于已挂号块，块内顺序由求解器重新优化，整块排在未挂号项目之前。
    * 它在待检列表里的前置没挂号（例：挂了生化全套的号，但血常规还没挂）→
      **把前置拉进块里一起排在前面**，否则这个号根本用不上（生化要复用这次采血）。
      拉进来的前置在界面上标成「前置，随挂号项一起做」。

    注意：这里只处理"单子内还没做的前置"；已完成的前置（completed）不受影响。

    返回 (块内编码列表, 被顺带拉进块的前置编码列表)。
    """
    in_plan = {e.code for e in exams}
    prereq: Dict[str, List[str]] = {}
    for dep in dependencies:
        if dep.after in in_plan and dep.before in in_plan:
            prereq.setdefault(dep.after, []).append(dep.before)

    block = {c for c in tickets if c in in_plan}
    pulled: set[str] = set()
    changed = True
    while changed:
        changed = False
        for code in list(block):
            for pre in prereq.get(code, []):
                if pre not in block and pre not in completed:
                    block.add(pre)
                    pulled.add(pre)
                    changed = True
    return [e.code for e in exams if e.code in block], [e.code for e in exams if e.code in pulled]


def _prepare(
    exam_codes: Sequence[str],
    *,
    now: datetime,
    states: Dict[str, DepartmentState],
    completed: Optional[Dict[str, float]] = None,
    fasting: bool = True,
    drain_rate: float = rules_mod.DEFAULT_DRAIN_RATE,
    start_offset: float = 0.0,
    tickets: Optional[Dict[str, int]] = None,
    preparation: Optional[Dict[str, bool]] = None,
    confirmed: Sequence[str] = (),
    patient_fasting_status: Optional[str] = None,
) -> Tuple[CpSatExamScheduler, Dict[str, List[str]]]:
    """校验输入，保留每个受阻项目的原因，供剩余医嘱独立求解。"""
    rules_mod.assert_valid()
    catalog = rules_mod.build_catalog()

    codes = _dedup(exam_codes)
    unknown = [c for c in codes if c not in catalog]
    if unknown:
        raise RequestError(f"以下检查编码不在规则库中：{', '.join(unknown)}")

    exams: List[Exam] = [catalog[c] for c in codes]

    # 取号：只保留属于本次检查的号
    clean_tickets: Dict[str, int] = {}
    for code, value in (tickets or {}).items():
        if code not in codes or value in (None, ""):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise RequestError(f"「{catalog[code].name}」的取号不是整数：{value!r}")
        if number <= 0:
            raise RequestError(f"「{catalog[code].name}」的取号必须大于 0")
        clean_tickets[code] = number

    # 过号不再直接判"不可行"：真实医院的处理是让你去分诊台重取，
    # 代价是多等一会儿。具体由 solver 的 missed 分支按现场排队重算，
    # 提示信息由 _build_notes 统一给出。

    readiness, confirmed = rules_mod.normalize_checks(preparation, tuple(confirmed))
    blockers = rules_mod.exam_blockers(codes, readiness, confirmed, catalog,
                                       now=now + timedelta(minutes=start_offset), fasting=fasting,
                                       patient_fasting_status=patient_fasting_status)

    missing_dept = sorted({e.department for e in exams if e.department not in states})
    if missing_dept:
        raise RequestError(f"队列快照缺少科室：{', '.join(missing_dept)}")

    estimator = QueueEstimator(states.values(), drain_rate=drain_rate,
                               buffer=rules_mod.ESTIMATE_BUFFER)
    now_minute = now.hour * 60 + now.minute + (now.second + now.microsecond / 1_000_000) / 60
    windows = _shift_windows(rules_mod.active_windows(), now_minute)

    dependencies = rules_mod.dependencies_for(codes, completed or {}, confirmed)
    for dep in dependencies:
        if dep.before not in codes and dep.before not in (completed or {}):
            reason = f"「{catalog[dep.after].name}」缺少前置检查「{catalog[dep.before].name}」，请联系医生核对医嘱或前置结果。"
            if reason not in blockers.setdefault(dep.after, []):
                blockers[dep.after].append(reason)
    scheduler = _make_scheduler(exams, dependencies, windows, estimator, start_offset,
                                completed or {}, clean_tickets)
    return scheduler, blockers


def _make_scheduler(exams, dependencies, windows, estimator, start_time, completed, tickets, fixed_prefix=()):
    codes = {exam.code for exam in exams}
    tickets = {code: number for code, number in tickets.items() if code in codes}
    block, pulled = split_ticket_block(exams, dependencies, tickets, completed)
    scheduler = CpSatExamScheduler(
        exams, dependencies, windows, estimator, start_time=start_time,
        completed=completed, tickets=tickets, travel_minutes=rules_mod.TRAVEL_MINUTES,
        ticket_block=block, fixed_prefix=fixed_prefix,
    )
    scheduler.pulled_prereqs = pulled
    scheduler.ticket_codes = [exam.code for exam in exams if exam.code in tickets]
    return scheduler


def build_reminders(
    plan: Plan,
    states: Dict[str, DepartmentState],
    tickets: Dict[str, int],
) -> List[TicketReminder]:
    """在等待窗口里寻找可以顺路取号的空档。

    判据（源自「取号与检查解耦」的设计讨论）：

        本步占用时间（排队 + 检查） + 往返耗时 ≤ 目标科室当前排队 × 保守系数

    左边是「取完号回来、再把当前这项做完」需要的时间，右边是「取到号后到被叫到」
    的等待。左边不超过右边，就说明取完号回来号还没被叫过，不会过号。
    """
    if not plan.feasible or not plan.steps:
        return []

    travel = rules_mod.TRAVEL_MINUTES
    round_trip = travel * 2.0
    pending = [s for s in plan.steps if s.needs_ticket]
    if not pending:
        return []

    out: List[TicketReminder] = []
    used_dept: set = set()

    for step in plan.steps:
        if step.wait_minutes < rules_mod.REMIND_MIN_WAIT:
            continue
        busy = step.wait_minutes + step.exam.service_minutes
        for cand in pending:
            code = cand.exam.code
            dept = cand.exam.department
            if code in tickets or dept in used_dept:
                continue
            if dept == step.exam.department:
                continue                     # 同科室做完顺手取，不必提醒
            st = states.get(dept)
            if st is None or st.wait_minutes <= 0:
                continue
            b_wait = st.wait_minutes * rules_mod.REMIND_BUFFER
            if busy + round_trip > b_wait:
                continue                     # 取完号回来会过号，不提醒

            out.append(TicketReminder(
                at=step.arrive_at,
                during_exam=step.exam.name,
                exam_code=code,
                exam_name=cand.exam.name,
                department=dept,
                travel_minutes=travel,
                expect_call_at=step.arrive_at + travel + b_wait,
                reason=(
                    f"等{step.exam.name}的 {step.wait_minutes:.0f} 分钟里，"
                    f"可顺路去{dept}取号（往返 {round_trip:.0f} 分钟）；"
                    f"{dept}当前排队约 {st.wait_minutes:.0f} 分钟，回来仍赶得上"
                ),
            ))
            used_dept.add(dept)
            break                            # 一步只提醒一项，避免刷屏
    return out


def _call_offset(scheduler: ExamScheduler, code: str) -> Optional[float]:
    """该项目的号预计还要多久被叫到（相对快照，分钟）。"""
    exam = next((e for e in scheduler.exams if e.code == code), None)
    ticket = scheduler.tickets.get(code)
    if exam is None or ticket is None:
        return None
    return scheduler.estimator.call_offset(exam.department, ticket)


def _solve_with_block(
    scheduler: ExamScheduler,
    block: Sequence[str],
    reference_order: Optional[Sequence[str]],
    time_limit: float,
):
    """按指定的「已挂号块」求解一次。"""
    scheduler.set_ticket_block(block)
    return scheduler.solve(reference_order=reference_order, time_limit=time_limit)


def solve_with_best_block(
    scheduler: ExamScheduler,
    reference_order: Optional[Sequence[str]] = None,
    time_limit: float = rules_mod.SOLVER_TIME_LIMIT,
    *,
    ticket_codes: Optional[Sequence[str]] = None,
    closure=None,
):
    """按「已挂号块优先」求解，块排不下时逐项降级。

    为什么不能整块丢掉：只要块整体不可行就退回全局，会把**所有**已挂号项打散，
    用户看到的现象就是"我挂了 7、9 号，路线还是从第 1 项开始"。真实原因往往只是
    其中某一项的号叫得太晚，排在最前会占掉另一项的时间窗。

    降级以**挂号项**为单位（而不是块内任意一项）：退掉一项后，只为它服务的前置
    也一并退出块，避免出现"前置孤零零排在最前、挂号项却被挤到后面"。

    降级顺序：
      1. 先试「只退一项」，取「保留项最多、总时长最短」的方案；
      2. 一项都救不回来，退掉叫号最晚的那项再来一轮；
      3. 全退完仍不可行，才回到单一序列（dropped=True）。

    返回 (plan, 因排不下而退出的挂号编码列表, 是否整块放弃)。
    """
    codes = list(
        ticket_codes
        if ticket_codes is not None
        else getattr(scheduler, "ticket_codes", None) or list(scheduler.ticket_block)
    )
    block_of = (lambda cs: list(closure(cs))) if closure else (lambda cs: list(cs))

    plan = _solve_with_block(scheduler, block_of(codes), reference_order, time_limit)
    current = list(codes)
    demoted: List[str] = []
    dropped = False

    if not plan.feasible and plan.status == "INFEASIBLE" and current:
        deadline = time.perf_counter() + 3.0
        while current and plan.status == "INFEASIBLE" and time.perf_counter() < deadline:
            best = None
            for cand in current:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    break
                trial = [c for c in current if c != cand]
                trial_plan = _solve_with_block(
                    scheduler, block_of(trial), reference_order, min(time_limit, 1.5, remaining)
                )
                if not trial_plan.feasible:
                    continue
                key = (len(trial), -trial_plan.total_minutes)
                if best is None or key > best[0]:
                    best = (key, cand, trial, trial_plan)
            if best is not None:
                _, cand, trial, trial_plan = best
                plan = trial_plan
                current = trial
                demoted.append(cand)
                break
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            # 单项都救不回来：先把叫号最晚的退掉，再试下一轮
            latest = max(current, key=lambda c: _call_offset(scheduler, c) or 0.0)
            current = [c for c in current if c != latest]
            demoted.append(latest)
            plan = _solve_with_block(
                scheduler, block_of(current), reference_order, min(time_limit, 2.0, remaining)
            )

    if plan.status == "INFEASIBLE" and current:
        scheduler.set_ticket_block(set())
        plan = scheduler.solve(reference_order=reference_order, time_limit=time_limit)
        dropped = plan.feasible
    elif plan.feasible:
        scheduler.set_ticket_block(block_of(current))
        dropped = bool(codes and not current)
        # 试算过程中动过块，按最终块重算分段（只取前缀，不重解）
        split = 0
        for step in plan.steps:
            if step.exam.code in scheduler.ticket_block:
                split += 1
            else:
                break
        plan.block_split = split

    return plan, demoted, dropped


def recommend(
    exam_codes: Sequence[str],
    *,
    now: datetime,
    states: Dict[str, DepartmentState],
    completed: Optional[Dict[str, float]] = None,
    fasting: bool = True,
    reference_order: Optional[Sequence[str]] = None,
    fixed_prefix: Sequence[str] = (),
    drain_rate: float = rules_mod.DEFAULT_DRAIN_RATE,
    start_offset: float = 0.0,
    time_limit: float = rules_mod.SOLVER_TIME_LIMIT,
    tickets: Optional[Dict[str, int]] = None,
    preparation: Optional[Dict[str, bool]] = None,
    confirmed: Sequence[str] = (),
    patient_fasting_status: Optional[str] = None,
) -> Plan:
    """给出最优检查顺序。

    参数
    ----
    exam_codes       : 患者待完成的检查编码列表（顺序即医嘱开立顺序）
    now              : 快照时刻
    states           : 科室队列快照
    completed        : 已完成项目 code -> 完成时刻（距快照的分钟数，过去为负）
    fasting          : 患者当前是否空腹
    reference_order  : 上一次推荐顺序，用于抑制推荐抖动
    fixed_prefix     : 患者已主动取号的项目，按点击顺序占据路线开头
    drain_rate       : 队列消退速率，1.0 默认，0.0 为保守情景
    start_offset     : 距快照已过去的分钟数（重规划时使用）
    tickets          : 患者已取的号 code -> 号码。填了的项按叫号时刻固定开始时间；
                       没填的项按"到达即排队"估算。
    """
    full, blockers = _prepare(
        exam_codes, now=now, states=states, completed=completed, fasting=fasting,
        drain_rate=drain_rate, start_offset=start_offset, tickets=tickets,
        preparation=preparation, confirmed=confirmed, patient_fasting_status=patient_fasting_status,
    )
    if not full.exams:
        return Plan(status="EMPTY")

    by_code = {exam.code: exam for exam in full.exams}
    prefix = [code for code in _dedup(fixed_prefix) if code in by_code]
    positions = {code: i for i, code in enumerate(prefix)}
    for dep in full.dependencies:
        if (dep.after in positions and dep.before in by_code
                and positions.get(dep.before, len(prefix)) >= positions[dep.after]):
            blockers.setdefault(dep.after, []).append(
                f"「{by_code[dep.after].name}」必须排在前置检查「{by_code[dep.before].name}」之后"
            )

    # 只有在本轮完整组合已经证实无解时才推迟一个有时间窗的项目，保留其余可做项目。
    while True:
        pending = _pending_in_dependency_order(full, blockers)
        # 以前已发号的自选项也可能因窗口关闭、准备撤回而暂缓。
        # 保留其在就诊记录中的顺序，当前只固定能做的项目。
        active_prefix = [code for code in prefix if code not in blockers]
        eligible = [exam for exam in full.exams if exam.code not in blockers]
        if not eligible:
            plan = Plan(status="EMPTY")
            break
        scheduler = full if not pending and not prefix else _make_scheduler(
            eligible, full.dependencies, full.windows, full.estimator, full.start_time,
            full.completed, full.tickets, active_prefix,
        )
        plan = _solve_ready(scheduler, now, states, reference_order, time_limit, custom_order=bool(prefix))
        if plan.feasible:
            break
        if plan.status == "INFEASIBLE":
            windows = _projected_window_conflicts(scheduler, now, time_limit)
            if windows:
                # 一次只推迟一项，移除后重新核实其余项目是否仍然超窗。
                code, reason = next(iter(windows.items()))
                blockers[code] = [reason]
                continue
        # 没有已验证的时间安排，仍按医嘱先后规则给出所有项目的参考顺序。
        for exam in eligible:
            blockers[exam.code] = list(plan.conflicts)
        pending = _pending_in_dependency_order(full, blockers)
        break

    if pending:
        if prefix:
            preferred = sorted(pending, key=lambda item: positions.get(item["code"], len(prefix)))
            rank = {item["code"]: i for i, item in enumerate(preferred)}
            if all(rank[d.before] < rank[d.after] for d in full.dependencies if d.before in rank and d.after in rank):
                pending = preferred
        plan.subset_status = plan.status
        window_messages = []
        other_messages = []
        for reasons in blockers.values():
            for message in reasons:
                (window_messages if "时间窗" in message else other_messages).append(message)
        plan.conflicts = list(dict.fromkeys(window_messages + other_messages))
        if window_messages:
            plan.status = "INFEASIBLE"
        elif plan.status in {"OPTIMAL", "FEASIBLE", "EMPTY"}:
            plan.status = "PREPARATION_REQUIRED"
        plan.feasible = False
        plan.deferred = pending
        paused = [by_code[code].name for code in prefix if code in blockers]
        if paused:
            plan.notes.append("已暂缓自选项目「" + "、".join(paused) + "」，条件满足后将恢复原先的自选顺序")
    return plan


def _pending_in_dependency_order(scheduler, blockers):
    """后置项目随受阻前置一起推迟，参考顺序保持原医嘱中的先后约束。"""
    by_code = {exam.code: exam for exam in scheduler.exams}
    ordered = rules_mod.blocked_in_dependency_order(by_code, scheduler.dependencies, blockers, by_code)
    return [{"code": code, "name": by_code[code].name, "department": by_code[code].department,
             "reasons": blockers[code]} for code in ordered]


def _solve_ready(scheduler, now, states, reference_order, time_limit, *, custom_order=False):
    # 块 = 挂号项 + 它们需要的、单子里还没做的前置；降级时以「挂号项」为单位重算块
    dependencies = scheduler.dependencies

    def closure(codes: Sequence[str]) -> List[str]:
        return split_ticket_block(
            scheduler.exams, dependencies, {c: 1 for c in codes}, scheduler.completed
        )[0]

    if custom_order:
        scheduler.set_ticket_block(scheduler.fixed_prefix)
        plan = scheduler.solve(reference_order=reference_order, time_limit=time_limit)
        demoted_unfit, block_dropped = [], False
    else:
        plan, demoted_unfit, block_dropped = solve_with_best_block(
            scheduler, reference_order, time_limit,
            ticket_codes=getattr(scheduler, "ticket_codes", None), closure=closure,
        )

    if plan.status == "UNKNOWN":
        verified = scheduler.verify_reference_route()
        if verified is None and scheduler.ticket_block and not custom_order:
            scheduler.set_ticket_block([])
            verified = scheduler.verify_reference_route()
            if verified is not None:
                verified.notes.append("求解时限内已核实一条可执行路线，部分已取号项目安排在其他检查之后")
        if verified is not None:
            plan = verified
    if not plan.feasible:
        plan.conflicts.extend(_format_ticket_conflicts(scheduler, now))
    else:
        # 路线前 N 步就是已挂号块，前端据此分段展示
        split = 0
        for step in plan.steps:
            if step.exam.code in scheduler.ticket_block:
                split += 1
            else:
                break
        plan.block_split = split

        if scheduler.tickets:
            total = len(plan.steps)
            block_tickets = sum(1 for c in scheduler.ticket_block if c in scheduler.tickets)
            block_pre = len(scheduler.ticket_block) - block_tickets
            if scheduler.fixed_prefix:
                plan.notes.append(f"已按您取号的先后固定前 {len(scheduler.fixed_prefix)} 项，其余检查由 CP-SAT 重新推荐")
            elif block_dropped:
                plan.notes.append(
                    "已根据现有号码和检查前置条件重新排好路线，部分已取号项目安排在后面。请留意过号提醒。"
                )
            elif split and split < total:
                extra = f"（另带 {block_pre} 项前置）" if block_pre else ""
                plan.notes.append(
                    f"已取号的 {block_tickets} 项{extra}排在最前（按当前叫号重新排列），"
                    f"其余 {total - split} 项在其后单独优化"
                )
            elif split and split == total:
                plan.notes.append("全部项目都已取号，已按现有号码重新安排检查顺序")
            plan.notes.append(
                "路线已计入各科室的预计叫号时间，请留意现场叫号。"
            )
            catalog = rules_mod.build_catalog()
            pulled = [c for c in getattr(scheduler, "pulled_prereqs", [])
                      if c in scheduler.ticket_block]
            if pulled and not block_dropped:
                names = "、".join(f"「{catalog[c].name}」" for c in pulled if c in catalog)
                plan.notes.append(
                    f"{names} 是已取号项目的前置检查，已安排在前面，请先为前置检查取号。"
                )
            if demoted_unfit and not block_dropped:
                step_by_code = {s.exam.code: s for s in plan.steps}
                for c in demoted_unfit:
                    exam = catalog.get(c)
                    step = step_by_code.get(c)
                    if exam is None or step is None:
                        continue
                    call = _call_offset(scheduler, c) or 0
                    head = (
                        f"「{exam.name}」（{scheduler.tickets.get(c)} 号，"
                        f"预计出发后 {max(0, call):.0f} 分钟叫到）"
                    )
                    if step.missed:
                        plan.notes.append(
                            f"{head}按当前路线可能过号，请到科室确认是否需要重新取号。"
                        )
                    else:
                        tail = "，其余已取号项目仍在最前" if split else ""
                        plan.notes.append(
                            f"{head}已安排在出发后约 {step.start_at:.0f} 分钟开始检查{tail}。"
                        )

    plan.notes.extend(_build_notes(plan, scheduler.exams, scheduler.estimator, scheduler.windows))
    step_by_code = {step.exam.code: step for step in plan.steps}
    for dependency in dependencies:
        before, after = step_by_code.get(dependency.before), step_by_code.get(dependency.after)
        gap = dependency.recommended_gap_minutes
        if before and after and gap and after.start_at - before.finish_at < gap:
            plan.notes.append(f"{before.exam.name}结束到{after.exam.name}开始的建议间隔为 {gap} 分钟，请由开单医生核对")

    plan.reminders = build_reminders(plan, states, scheduler.tickets)
    if plan.reminders:
        plan.notes.append(
            "部分项目还没取号，方案在等待空档里给出了取号建议；"
            "按建议取号可避免做完再跑一趟"
        )
    plan.notes.extend(scheduler.estimator.consistency_warnings())
    return plan


def _clock(now: datetime, offset: float) -> str:
    return (now + timedelta(minutes=float(offset))).strftime("%H:%M")


def _projected_window_conflicts(
    scheduler: CpSatExamScheduler, now: datetime, time_limit: float,
) -> Dict[str, str]:
    names = {exam.code: exam.name for exam in scheduler.exams}
    windows = [window for window in scheduler.windows if window.exam in names]
    if not windows:
        return {}
    # 完整组合同日无解时仅放宽关窗，找出试排时超窗的项目。
    relaxed = scheduler.solve(time_limit=min(time_limit, 0.5), enforce_window_closing=False)
    starts = {step.exam.code: step.start_at for step in relaxed.steps}
    result = {}
    for window in windows:
        if starts and starts[window.exam] - window.close_minute <= 1e-9:
            continue
        span = f"{_clock(now, window.open_minute)}–{_clock(now, window.close_minute)}"
        reason = ("按当前条件试排时，预计开始时间超过当天开放时间窗" if starts
                  else "与本单其余项目无法同时满足当天时间窗")
        result[window.exam] = f"「{names[window.exam]}」{reason}（{span}），请核对可预约时段。"
    return result


def _format_ticket_conflicts(scheduler: ExamScheduler, now: datetime) -> List[str]:
    """把取号冲突翻译成人话：哪两个号撞了、大概几点、后果是什么。"""
    out: List[str] = []
    for item in scheduler.ticket_conflicts():
        a = item["a"]
        b = item["b"]
        out.append(
            f"「{a['name']}」（{a['ticket']} 号，约 {_clock(now, a['call'])} 叫到）"
            f"与「{b['name']}」（{b['ticket']} 号，约 {_clock(now, b['call'])} 叫到）"
            f"时间重叠：两处都要求本人在场，必有一个会过号作废，建议重取其中一个的号"
        )
    return out


def compare_baselines(
    exam_codes: Sequence[str],
    *,
    medical_order: Optional[Sequence[str]] = None,
    plan: Optional[Plan] = None,
    fixed_prefix: Sequence[str] = (),
    **kwargs,
) -> Dict[str, Optional[Plan]]:
    """与基线算法对比（方案 §6、§8.3：同一组任务、同一套约束、同一队列）。"""
    if fixed_prefix:
        return {"本方案": plan if plan is not None else recommend(exam_codes, fixed_prefix=fixed_prefix, **kwargs)}
    scheduler, blockers = _prepare(exam_codes, **kwargs)
    if blockers:
        return {"本方案": plan if plan is not None else recommend(exam_codes, **kwargs)}
    result: Dict[str, Optional[Plan]] = {"本方案": plan if plan is not None else scheduler.solve()}
    if medical_order:
        result["按医嘱顺序"] = scheduler.medical_order(_dedup(medical_order))
    result["最短等待优先"] = scheduler.greedy_shortest_wait()
    return result


def explain_steps(plan: Plan, states: Dict[str, DepartmentState]) -> List[str]:
    """为方案中的每一步生成一句可解释的理由（方案 §5.5）。"""
    if not plan.steps:
        return []

    catalog = rules_mod.build_catalog()
    deps = rules_mod.build_dependencies()
    chosen = set(plan.order())
    out: List[str] = []

    for step in plan.steps:
        code = step.exam.code
        parts: List[str] = []

        if step.missed:
            parts.append(f"{step.ticket} 号已过号，改按现场重新取号排队")
        elif step.shared_with:
            partner = catalog[step.shared_with].name if step.shared_with in catalog else step.shared_with
            parts.append(f"与{partner}一次到场，顺带完成，不重复排队")

        dependents = [d.after for d in deps if d.before == code and d.after in chosen]
        if dependents:
            names = "、".join(catalog[c].name for c in dependents)
            parts.append(f"按先后规则，本项安排在{names}之前")

        initial = states[step.exam.department].wait_minutes
        if step.wait_minutes <= 0.5:
            parts.append("到达即可开始，不额外占用等待")
        elif step.wait_minutes < initial - 1:
            parts.append(
                f"此刻预计等待 {step.wait_minutes:.0f} 分钟，较初始 {initial:.0f} 分钟已明显下降"
            )
        elif step.wait_minutes <= 15:
            parts.append(f"预计等待仅 {step.wait_minutes:.0f} 分钟，穿插代价低")
        else:
            parts.append(f"此刻到达仍需等待 {step.wait_minutes:.0f} 分钟，属当前可接受水平")

        if step.forced_idle > 0.5:
            parts.append(f"需等待前置结果约 {step.forced_idle:.0f} 分钟")

        out.append("；".join(parts))

    return out


def _build_notes(
    plan: Plan,
    exams: Sequence[Exam],
    estimator: QueueEstimator,
    windows: Sequence[TimeWindow],
) -> List[str]:
    """生成面向使用者的人话提示（方案 §5.5 解释与异常处理）。"""
    notes: List[str] = []
    if not plan.feasible or not plan.steps:
        return notes

    if plan.total_idle > 0.5:
        notes.append(
            f"各项检查之间预计有 {plan.total_idle:.0f} 分钟空档，已计入总耗时。"
        )

    missed = [s for s in plan.steps if s.missed]
    if missed:
        names = "、".join(s.exam.name for s in missed)
        notes.append(
            f"{names} 的号与已有检查撞车、已经过号，方案改按现场重新取号安排；"
            f"总时长里已包含重新排队的等待"
        )

    shared = [s for s in plan.steps if s.shared_with]
    if shared:
        names = "、".join(s.exam.name for s in shared)
        notes.append(f"{names} 与同科室项目一次到场顺带完成，不重复排队")

    # 初始等待最长的科室若被排在较后位置，说明在利用队列自然消退
    long_wait = sorted(
        ((e.department, estimator.wait_now(e.department)) for e in exams),
        key=lambda x: x[1],
        reverse=True,
    )
    if long_wait and long_wait[0][1] >= 40:
        dept, w0 = long_wait[0]
        first = next((s for s in plan.steps if s.exam.department == dept), None)
        if first is not None and first.arrive_at >= 20:
            notes.append(
                f"{dept}当前排队约 {w0:.0f} 分钟，方案将其安排在 +{first.arrive_at:.0f} 分钟，"
                f"届时预计等待降至 {first.wait_minutes:.0f} 分钟"
            )

    # 时间窗余量：余量过小时提示人工复核
    shifted = {w.exam: w for w in windows}
    for step in plan.steps:
        win = shifted.get(step.exam.code)
        if win is None:
            continue
        slack = win.close_minute - step.start_at
        if 0 <= slack <= 20:
            notes.append(
                f"{step.exam.name}受时间窗约束，预计开始时间距关闭仅剩 {slack:.0f} 分钟，"
                f"建议优先安排以留出缓冲"
            )

    return notes


def recommend_from_defaults(
    *,
    now: Optional[datetime] = None,
    reference_order: Optional[Sequence[str]] = None,
    drain_rate: float = rules_mod.DEFAULT_DRAIN_RATE,
    start_offset: float = 0.0,
) -> Plan:
    """用内置数据跑一次推荐，供 main.py 与单元测试调用。"""
    from . import data_source

    request = data_source.get_patient_request()
    snapshot_time = data_source.SNAPSHOT_TIME if now is None else now
    states = data_source.get_snapshot(snapshot_time)

    return recommend(
        request["exam_codes"],
        now=snapshot_time,
        states=states,
        completed=request.get("completed") or {},
        fasting=bool(request.get("is_fasting", True)),
        reference_order=reference_order,
        drain_rate=drain_rate,
        start_offset=start_offset,
    )
