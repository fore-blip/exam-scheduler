"""主推荐服务的 CP-SAT 模型，在新版计时模型中加入原 Demo 约束。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor

from test_mjh.optimizer import add_queue_wait, add_route_circuit

from .models import Plan, PlanStep
from .solver import HONOR_SLACK, TIE_WINDOW, ExamScheduler


def _seconds(minutes):
    return round(minutes * 60)


@dataclass
class _Timing:
    ready: object
    arrival: object
    start: object
    finish: object
    travel: object
    same_department: object
    shared: object
    missed: object
    call: int | None


class CpSatExamScheduler(ExamScheduler):
    """使用与原模拟器相同的输入和 Plan，按整数秒建模。"""

    def __init__(self, *args, fixed_prefix=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fixed_prefix = tuple(fixed_prefix)
        self._fixed_idx = tuple(self._index[code] for code in self.fixed_prefix)
        if self.fixed_prefix:
            self.set_ticket_block(self.fixed_prefix)

    def solve(self, *, reference_order=None, time_limit=5.0, enforce_window_closing=True, fixed_order=False):
        from ortools.sat.python import cp_model

        started = time.perf_counter()
        deadline = started + max(0.0, time_limit)
        size = len(self.exams)
        if not size:
            return Plan(status="EMPTY")
        if self._missing:
            return Plan(feasible=False, status="INFEASIBLE", conflicts=list(dict.fromkeys(self._missing)))

        model = cp_model.CpModel()
        launch = _seconds(self.start_time)
        origin = min(0, launch)
        travel_time = _seconds(self.travel_minutes)
        durations = [max(1, _seconds(exam.service_minutes)) for exam in self.exams]
        waits = [ceil(self.estimator.wait_now(exam.department) * 60 - 1e-9) for exam in self.exams]
        calls = [self.estimator.call_offset(exam.department, self.tickets[exam.code])
                 if exam.code in self.tickets else None for exam in self.exams]
        calls = [_seconds(call) if call is not None else None for call in calls]
        drain = Fraction(str(self.estimator.drain_rate)).limit_denominator(10_000)
        buffer = Fraction(str(self.estimator.buffer)).limit_denominator(10_000)
        external = [max((_seconds(self.completed[code] + lag) for code, lag in self._external[i]),
                        default=origin) for i in range(size)]
        lags = sum(max((_seconds(lag) for _, lag in edges), default=0) for edges in self._prereq.values())
        openings = {i: ceil(start * 60 - 1e-9) for i, (start, _) in self._windows.items()}
        closings = {i: floor(end * 60 + 1e-9) for i, (_, end) in self._windows.items()}
        horizon = max(0, launch, *external, *(call or 0 for call in calls), *openings.values())
        horizon += sum(durations) + lags + size * (travel_time + ceil(max(waits) * buffer))

        timings = []
        for i, call in enumerate(calls):
            timings.append(_Timing(
                ready=model.new_int_var(launch, horizon, f"ready_{i}"),
                arrival=model.new_int_var(launch, horizon, f"arrival_{i}"),
                start=model.new_int_var(launch, horizon, f"start_{i}"),
                finish=model.new_int_var(launch + durations[i], horizon, f"finish_{i}"),
                travel=model.new_int_var(0, travel_time, f"travel_{i}"),
                same_department=model.new_bool_var(f"same_department_{i}"),
                shared=model.new_bool_var(f"shared_{i}"),
                missed=model.new_bool_var(f"missed_{i}"),
                call=call,
            ))

        prefix = {i + 1 for i in self._block_idx}
        reference = list(dict.fromkeys(self._index[code] for code in (reference_order or ()) if code in self._index))
        if fixed_order:
            if len(reference) != size or {i + 1 for i in reference[:len(prefix)]} != prefix:
                raise ValueError("待验证顺序必须覆盖全部项目并满足已取号前缀")
            if tuple(reference[:len(self._fixed_idx)]) != self._fixed_idx:
                raise ValueError("待验证路线必须保持患者已选顺序")
            # 顺序固定时，直接连接相邻步骤。其余时间、前置、窗口及叫号约束与自由求解完全一致。
            tour = [0, *(i + 1 for i in reference), 0]
            arcs = {edge: model.new_constant(1) for edge in zip(tour, tour[1:])}
        else:
            arcs = add_route_circuit(model, size, prefix)
            previous = 0
            for i in self._fixed_idx:
                node = i + 1
                model.add(arcs[previous, node] == 1)
                previous = node
        self._connect(model, arcs, timings, launch, travel_time)
        intervals = []
        late_windows = []
        for i, timing in enumerate(timings):
            release = [timing.ready, external[i], openings.get(i, origin)]
            release.extend(timings[before].finish + _seconds(lag) for before, lag in self._prereq[i])
            model.add_max_equality(timing.arrival, release)
            if i in closings:
                if enforce_window_closing:
                    model.add(timing.start <= closings[i])
                else:
                    late = model.new_bool_var(f"past_closing_{i}")
                    model.add(timing.start > closings[i]).only_enforce_if(late)
                    model.add(timing.start <= closings[i]).only_enforce_if(late.Not())
                    late_windows.append(late)
            queue_arrival = timing.arrival
            if launch < 0:
                queue_arrival = model.new_int_var(0, horizon, f"queue_arrival_{i}")
                model.add_max_equality(queue_arrival, [0, timing.arrival])
            queue_wait = add_queue_wait(model, queue_arrival, waits[i], horizon - origin, f"main_{i}",
                                        drain=drain, buffer=buffer)
            self._schedule_start(model, timing, queue_wait, i)
            intervals.append(model.new_interval_var(timing.start, durations[i], timing.finish, f"exam_{i}"))
        model.add_no_overlap(intervals)

        end = model.new_int_var(launch + sum(durations), horizon, "end")
        model.add_max_equality(end, [timing.finish for timing in timings])
        model.add(end >= launch + sum(durations) + sum(timing.travel for timing in timings))
        # 诊断整单超窗时，先压低超窗项数，再缩短路线；仅供选择应另约的项目。
        model.minimize(end + (horizon - origin + 1) * sum(late_windows))

        if not reference:
            self._order_equivalent_exams(model, timings)
        elif not fixed_order:
            self._hint_route(model, arcs, reference)

        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1 if fixed_order else 4

        def run():
            solver.parameters.max_time_in_seconds = max(0.0, deadline - time.perf_counter())
            return solver.solve(model)

        status = run()
        if status == cp_model.MODEL_INVALID:
            raise RuntimeError(f"CP-SAT 模型参数无效：{model.validate()}")
        nodes = solver.num_branches
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            message = ("当前检查条件下找不到可执行顺序，请核对前置检查和已取号码"
                       if status == cp_model.INFEASIBLE else "求解时限内尚未找到可行路线，请稍后重试")
            return Plan(feasible=False, status=solver.status_name(status), conflicts=[message],
                        nodes=nodes, elapsed_ms=(time.perf_counter() - started) * 1000)

        plan = self._read_plan(solver, timings, status)
        if fixed_order:
            plan.status = "FEASIBLE"
        elif status == cp_model.OPTIMAL and enforce_window_closing:
            fastest = solver.value(end)
            missed = sum(timing.missed for timing in timings)
            miss_count = sum(step.missed for step in plan.steps)

            if miss_count and time.perf_counter() < deadline:
                model.add(end <= fastest + _seconds(HONOR_SLACK))
                model.add(missed <= miss_count)
                model.minimize((horizon - origin + 1) * missed + end)
                second_status = run()
                nodes += solver.num_branches
                if second_status in (cp_model.OPTIMAL, cp_model.FEASIBLE) and solver.value(missed) < miss_count:
                    plan = self._read_plan(solver, timings, second_status)
                    plan.notes.append("已在允许的耗时差内优先保留取到的号，减少过号后重新排队")

            if not plan.notes and len(reference) > 1 and time.perf_counter() < deadline:
                deviation = []
                for offset, before in enumerate(reference):
                    for after in reference[offset + 1:]:
                        reverse = model.new_bool_var(f"reverse_{before}_{after}")
                        model.add(timings[before].start > timings[after].start).only_enforce_if(reverse)
                        model.add(timings[before].start < timings[after].start).only_enforce_if(reverse.Not())
                        deviation.append(reverse)
                model.add(end <= fastest + _seconds(TIE_WINDOW))
                model.add(missed <= miss_count)
                model.minimize((horizon - origin + 1) * sum(deviation) + end)
                stable_status = run()
                nodes += solver.num_branches
                if stable_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    stable_plan = self._read_plan(solver, timings, stable_status)
                    if stable_plan.order() != plan.order():
                        plan = stable_plan
                        plan.notes.append("在预计完成时间接近时优先沿用上一次推荐顺序")

        if plan.status == "FEASIBLE":
            plan.notes.append("已找到可行路线，求解时限内尚未证明最优")
        plan.nodes = nodes
        plan.elapsed_ms = (time.perf_counter() - started) * 1000
        return plan

    def verify_reference_route(self):
        """优化超时时，构造候选顺序并用原 CP-SAT 约束快速验证一个可用解。"""
        # 有限时间窗和它的前置共同继承最早期限，避免长队列或远期票挤掉它。
        deadlines = {i: self._windows.get(i, (0, float("inf")))[1] for i in self._prereq}
        for _ in self.exams:
            changed = False
            for after, edges in self._prereq.items():
                for before, _lag in edges:
                    if deadlines[before] > deadlines[after]:
                        deadlines[before] = deadlines[after]
                        changed = True
            if not changed:
                break
        for prioritize_windows in (True, False):
            finish = {}
            now = self.start_time
            while len(finish) < len(self.exams):
                remaining = set(self._prereq).difference(finish)
                choices = self._block_idx & remaining or remaining
                if len(finish) < len(self._fixed_idx):
                    choices = {self._fixed_idx[len(finish)]}
                candidates = [item for i in choices if (item := self._candidate(i, now, finish)) is not None]
                if not candidates:
                    break
                candidate = min(candidates, key=lambda c: (
                    deadlines[c.idx] if prioritize_windows else 0, c.finish, c.idx,
                ))
                now = candidate.finish
                finish[candidate.idx] = now
            if len(finish) == len(self.exams):
                order = [self.exams[i].code for i in finish]
                verified = self.solve(reference_order=order, time_limit=0.5, fixed_order=True)
                if verified.feasible:
                    return verified
        return None

    def _connect(self, model, arcs, timings, launch, travel_time):
        for (first, second), follows in arcs.items():
            if not second:
                continue
            current = timings[second - 1]
            if not first:
                model.add(current.ready == launch).only_enforce_if(follows)
                model.add(current.travel == 0).only_enforce_if(follows)
                model.add(current.same_department == 0).only_enforce_if(follows)
                continue
            same = self.exams[first - 1].department == self.exams[second - 1].department
            travel = 0 if same else travel_time
            model.add(current.ready == timings[first - 1].finish + travel).only_enforce_if(follows)
            model.add(current.travel == travel).only_enforce_if(follows)
            model.add(current.same_department == int(same)).only_enforce_if(follows)

    @staticmethod
    def _schedule_start(model, timing, queue_wait, idx):
        if timing.call is None:
            model.add(timing.missed == 0)
            model.add(timing.shared == timing.same_department)
            model.add(timing.start == timing.arrival).only_enforce_if(timing.shared)
            model.add(timing.start == timing.arrival + queue_wait).only_enforce_if(timing.shared.Not())
            return

        already_called = model.new_bool_var(f"called_by_previous_finish_{idx}")
        model.add(timing.ready >= timing.call).only_enforce_if(already_called)
        model.add(timing.ready < timing.call).only_enforce_if(already_called.Not())
        model.add_min_equality(timing.shared, [timing.same_department, already_called])

        late = model.new_bool_var(f"late_{idx}")
        if timing.call < 0:
            model.add(late == 1)
        else:
            model.add(timing.arrival > timing.call).only_enforce_if(late)
            model.add(timing.arrival <= timing.call).only_enforce_if(late.Not())
        model.add_min_equality(timing.missed, [late, timing.shared.Not()])

        model.add(timing.start == timing.arrival).only_enforce_if(timing.shared)
        model.add(timing.start == timing.arrival + queue_wait).only_enforce_if(timing.missed)
        model.add(timing.start == timing.call).only_enforce_if([timing.missed.Not(), timing.shared.Not()])

    def _order_equivalent_exams(self, model, timings):
        prerequisites = {before for edges in self._prereq.values() for before, _ in edges}
        previous = {}
        for i, (exam, timing) in enumerate(zip(self.exams, timings)):
            if (i in self._fixed_idx or exam.code in self.tickets or self._prereq[i]
                    or self._external[i] or i in prerequisites):
                continue
            key = (exam.department, exam.service_minutes, self._windows.get(i), i in self._block_idx)
            if key in previous:
                model.add(timing.start > previous[key])
            previous[key] = timing.start

    def _hint_route(self, model, arcs, reference):
        if len(reference) != len(self.exams):
            return
        tour = [0, *(i + 1 for i in reference), 0]
        route = set(zip(tour, tour[1:]))
        if route <= arcs.keys():
            for edge, arc in arcs.items():
                model.add_hint(arc, int(edge in route))

    def _read_plan(self, solver, timings, status):
        value = solver.value
        sequence = sorted(range(len(timings)), key=lambda i: value(timings[i].start))
        steps = []
        for i in sequence:
            exam = self.exams[i]
            timing = timings[i]
            ready, arrival, start, finish, travel = map(value, (timing.ready, timing.arrival, timing.start,
                                                                timing.finish, timing.travel))
            ticket = self.tickets.get(exam.code)
            missed = solver.boolean_value(timing.missed)
            shared = solver.boolean_value(timing.shared)
            steps.append(PlanStep(
                exam=exam, arrive_at=arrival / 60, wait_minutes=(start - arrival) / 60,
                start_at=start / 60, finish_at=finish / 60, forced_idle=(arrival - ready) / 60,
                ticket=ticket, call_at=None if timing.call is None else timing.call / 60,
                missed=missed, shared_with=steps[-1].exam.code if shared else None,
                wait_source="ticket" if timing.call is not None and not missed else "estimate",
                travel_minutes=travel / 60, needs_ticket=ticket is None and not shared,
            ))
        return Plan(steps=steps, status=solver.status_name(status))
