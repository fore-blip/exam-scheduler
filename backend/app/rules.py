"""检查项目目录与耦合规则库。

新版检查目录来自 backend/config/medical_rules.sqlite3。
下方原 Demo 目录保留，用于已有医嘱和旧编码请求。

三个编辑区：
    1. EXAM_CATALOG  检查项目（科室、占用时长、是否需空腹）
    2. RULES         耦合规则（前置依赖 / 时间窗 / 互斥）
    3. 默认参数

规则类型（type 字段）
--------------------
"before"  前置依赖：before 完成后，至少间隔 lag_minutes 分钟，after 才能开始。
          语义是"必须拿到 before 的检查结果（或报告）才能做 after"。
          lag_minutes = 0 表示"人做完即可"，>0 表示还需等报告出具。

"window"  时间窗：该检查只能在 [start, end] 之间开始（当日时刻，24 小时制）。

"mutex"   互斥：两项检查不能同时开立。命中时不会自动删医嘱，而是报冲突交临床确认
          （方案 §2.2「检查项目相斥」）。

关于 service_minutes 与 lag_minutes 的区别
------------------------------------------
service_minutes 是"患者本人被占用"的时长（排队叫号、摆位、实际检查）；
lag_minutes 是"患者已经离开，但结果还没出来"的时长。
混用这两者会显著高估或低估总耗时，这是本模型最容易配错的地方。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from graphlib import TopologicalSorter
from typing import Dict, List, Optional

from test_mjh.candidates import catalog_payload, load_config_precedence

from .models import Dependency, Exam, TimeWindow

# ---------------------------------------------------------------------------
# 编辑区 1：检查项目
#   service_minutes  患者被占用的时长（分钟）
#   requires_fasting 是否要求空腹；患者未空腹时该检查不可执行
# ---------------------------------------------------------------------------
EXAM_CATALOG: Dict[str, dict] = {
    "CBC": {
        "name": "血常规",
        "department": "检验科",
        "service_minutes": 5,
        "requires_fasting": False,
        "note": "采血窗口，含一次穿刺",
    },
    "CRP": {
        "name": "C反应蛋白",
        "department": "检验科",
        "service_minutes": 5,
        "requires_fasting": False,
        "note": "可与血常规共用同一份血样",
    },
    "MP_AB": {
        "name": "支原体抗体",
        "department": "检验科",
        "service_minutes": 5,
        "requires_fasting": False,
        "note": "可与血常规共用同一份血样",
    },
    "BIO": {
        "name": "生化全套",
        "department": "检验科",
        "service_minutes": 10,
        "requires_fasting": True,
        "note": "需空腹采血",
    },
    "URINE": {
        "name": "尿常规",
        "department": "检验科",
        "service_minutes": 5,
        "requires_fasting": False,
        "note": "检验科窗口取杯",
    },
    "ECG": {
        "name": "心电图",
        "department": "心电科",
        "service_minutes": 15,
        "requires_fasting": False,
        "note": "需安静平卧，婴幼儿可能需安抚",
    },
    "ECHO": {
        "name": "心脏彩超",
        "department": "超声科",
        "service_minutes": 25,
        "requires_fasting": False,
        "note": "检查时长差异大，本值为均值",
    },
    "US_ABD": {
        "name": "腹部B超",
        "department": "超声科",
        "service_minutes": 20,
        "requires_fasting": True,
        "note": "需空腹，婴幼儿需镇静时另计",
    },
    "CXR": {
        "name": "胸部X线",
        "department": "放射科",
        "service_minutes": 10,
        "requires_fasting": False,
        "note": "含摆位与防护",
    },
    "PFT": {
        "name": "肺功能",
        "department": "呼吸科",
        "service_minutes": 20,
        "requires_fasting": False,
        "note": "需配合吹气，通常 5 岁以上可做",
    },
}

# 旧检查名称可能覆盖多个新版项目，只在有明确对应关系时迁移约束。
EQUIVALENT_CODES = {"CBC": "EX01", "ECG": "EX30", "ECHO": "EX20", "US_ABD": "EX16", "PFT": "EX34"}
RULES_WITH_NEW_CODES = {"R001", "R005", "R006"}
IMAGING_MODALITIES = {
    "CXR": "X 光", "EX24": "X 光", "EX25": "CT", "EX26": "CT",
    "EX27": "核磁共振", "EX28": "核磁共振", "EX29": "核磁共振",
    "EX41": "X 光", "EX42": "X 光", "EX43": "X 光",
}
IMAGING_CODES = frozenset(IMAGING_MODALITIES)
IMAGING_SLOT_HOURS = 2
IMAGING_SLOT_STARTS = range(10, 16, IMAGING_SLOT_HOURS)


def exam_group(code: str) -> str:
    return "imaging" if code in IMAGING_CODES else "routine"

# ---------------------------------------------------------------------------
# 编辑区 2：耦合规则
#   下面 6 条为**示例假设**，用于演示规则引擎的能力，不代表真实临床要求。
#   真实规则须由医院业务与临床人员审核后替换（方案 §2.2 末尾的免责说明）。
# ---------------------------------------------------------------------------
RULES: List[dict] = [
    {
        "id": "R001",
        "type": "before",
        "before": "ECG",
        "after": "ECHO",
        "lag_minutes": 10,
        "reason": "心脏彩超需结合心电图报告判读，出报告约 10 分钟",
    },
    {
        "id": "R002",
        "type": "before",
        "before": "CBC",
        "after": "BIO",
        "lag_minutes": 0,
        "reason": "生化与血常规共用一次采血，须先完成采血",
    },
    {
        "id": "R003",
        "type": "before",
        "before": "CBC",
        "after": "MP_AB",
        "lag_minutes": 0,
        "reason": "支原体抗体复用同一份血样",
    },
    {
        "id": "R004",
        "type": "before",
        "before": "CBC",
        "after": "CRP",
        "lag_minutes": 0,
        "reason": "CRP 复用同一份血样",
    },
    {
        "id": "R005",
        "type": "window",
        "exam": "US_ABD",
        "start": "08:00",
        "end": "11:30",
        "reason": "超声科上午空腹检查时段",
    },
    {
        "id": "R006",
        "type": "window",
        "exam": "PFT",
        "start": "08:00",
        "end": "11:00",
        "reason": "肺功能室上午开放",
    },
    # 互斥示例：命中时不会自动删医嘱，只报冲突交临床确认。
    # {
    #     "id": "R007",
    #     "type": "mutex",
    #     "exams": ["CXR", "CT_CHEST"],
    #     "reason": "胸部影像二选一，需临床确认",
    # },
]

# ---------------------------------------------------------------------------
# 编辑区 3：默认参数
# ---------------------------------------------------------------------------
DEFAULT_DRAIN_RATE = 1.0   # 队列消退速率：1.0 完全消退，0.0 完全不消退（保守）
SOLVER_TIME_LIMIT = 5.0    # 单次求解时间上限（秒）
ENFORCE_OPENING_HOURS = False  # 本轮演示全天可排检查，科室开放时段保留在规则配置中。

# --- 取号与检查解耦后的参数 ---
TRAVEL_MINUTES = 4.0       # 换科室 / 去取号的单程耗时（演示用固定值，后续可按科室距离细化）
ESTIMATE_BUFFER = 1.15     # 估算等待的安全系数：展示值比理论值长约 15%，降低过号概率
REMIND_BUFFER = 1.25       # 判断「来不来得及取号」时用更保守的系数
REMIND_MIN_WAIT = 8.0      # 等待不足这个分钟数就不值得跑一趟取号

# ----------------------------------------------------------------------
# 挂号 / 医生端科室（临床科室）
#
# 患者挂号与医生端入口只保留两个临床科室；每个临床科室维护一份
# 「可开检查目录」（exams 为检查编码列表），按执行科室分组排列。
# 检验科、放射科等执行科室只负责做检查和叫号，不挂号、也不出现在医生端入口。
# ----------------------------------------------------------------------
CLINICAL_DEPARTMENTS = [
    {
        "code": "peds_med", "name": "儿童内科", "prefix": "儿内",
        "desc": "儿童呼吸、消化、神经、内分泌及新生儿等内科疾病",
        "doctor": "儿童内科医生",
        "exams": [
            # 检验科
            "EX01", "EX02", "EX03", "EX04", "EX05", "EX06", "EX07", "EX08", "EX09",
            "EX10", "EX11", "EX12", "EX13", "EX14",
            "EX44", "EX45", "EX46", "EX47", "EX48", "EX49", "EX50", "EX51", "EX52",
            "EX53", "EX54", "EX56", "EX57", "EX58", "EX59", "EX60", "EX61",
            # 心电科
            "EX30", "EX31",
            # 脑电图室
            "EX32", "EX33",
            # 超声科
            "EX15", "EX16", "EX17", "EX18", "EX19", "EX20", "EX21", "EX22", "EX62",
            # 放射科
            "EX24", "EX41",
            # 呼吸科
            "EX34", "EX35", "EX36",
            # 内镜中心
            "EX39", "EX40",
            # 眼科
            "EX38",
        ],
    },
    {
        "code": "peds_surg", "name": "儿童外科", "prefix": "儿外",
        "desc": "儿童普外、骨科、泌尿及新生儿外科等外科疾病",
        "doctor": "儿童外科医生",
        "exams": [
            # 检验科
            "EX01", "EX02", "EX03", "EX04", "EX05", "EX10", "EX11", "EX12",
            "EX49", "EX50", "EX54", "EX55", "EX56", "EX57",
            # 心电科
            "EX30",
            # 超声科
            "EX15", "EX16", "EX17", "EX18", "EX21", "EX22", "EX23", "EX62", "EX63",
            # 放射科
            "EX24", "EX41", "EX42", "EX43",
            # 内镜中心
            "EX39", "EX40",
        ],
    },
]

# 兼容旧引用：DEPARTMENTS 即挂号 / 医生端科室
DEPARTMENTS = CLINICAL_DEPARTMENTS
DEPT_BY_CODE = {d["code"]: d for d in CLINICAL_DEPARTMENTS}
DEPT_BY_NAME = {d["name"]: d for d in CLINICAL_DEPARTMENTS}

# 执行科室：实际做检查、发号的科室，名称与队列快照的 key 一致
EXECUTION_DEPARTMENTS = [
    {"code": "lab", "name": "检验科", "prefix": "J"},
    {"code": "ecg", "name": "心电科", "prefix": "X"},
    {"code": "eeg", "name": "脑电图室", "prefix": "N"},
    {"code": "us", "name": "超声科", "prefix": "C"},
    {"code": "rad", "name": "放射科", "prefix": "F"},
    {"code": "resp", "name": "呼吸科", "prefix": "H"},
    {"code": "endo", "name": "内镜中心", "prefix": "G"},
    {"code": "eye", "name": "眼科", "prefix": "Y"},
]
EXEC_DEPT_BY_NAME = {d["name"]: d for d in EXECUTION_DEPARTMENTS}

# 旧版检查编码到新目录编码的对应关系（仅用于临床科室开单目录校验）
LEGACY_TO_PEDIATRIC = {
    "CBC": "EX01", "CRP": "EX02", "MP_AB": "EX44", "BIO": "EX03", "URINE": "EX12",
    "ECG": "EX30", "ECHO": "EX20", "US_ABD": "EX16", "CXR": "EX24", "PFT": "EX34",
}


def dept_of_code(code: str):
    """按 code 取临床科室配置，未知返回 None。"""
    return DEPT_BY_CODE.get(str(code or "").strip())


def dept_of_name(name: str):
    """按中文名取临床科室配置，未知返回 None。"""
    return DEPT_BY_NAME.get(str(name or "").strip())


def clinical_exam_codes(dept_code: str) -> List[str]:
    """某临床科室可开的检查编码（按执行科室分组排列）。"""
    cfg = dept_of_code(dept_code)
    return list(cfg["exams"]) if cfg else []


# ---------------------------------------------------------------------------
# 以下为构建与校验逻辑，通常无需修改
# ---------------------------------------------------------------------------
def _parse_hhmm(text: str) -> int:
    """'08:30' -> 510（距当日 00:00 的分钟数）。"""
    parts = str(text).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"时间格式应为 HH:MM，收到：{text!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间取值非法：{text!r}")
    return hour * 60 + minute


def build_catalog(*, include_legacy: bool = True) -> Dict[str, Exam]:
    data = catalog_payload()
    fasting = {row["exam_id"] for row in data["required_conditions"] if row["condition_id"] == "S01"}
    fasting.add(EQUIVALENT_CODES["US_ABD"])
    exams = {
        row["exam_id"]: Exam(row["exam_id"], row["name"], row["department"], row["service_minutes"],
                            requires_fasting=row["exam_id"] in fasting)
        for row in data["exams"]
    }
    if include_legacy:
        exams.update((code, Exam(code=code, **spec)) for code, spec in EXAM_CATALOG.items())
    return exams


def exam_checks() -> dict:
    data = catalog_payload()
    return {
        "conditions": data["conditions"],
        "required_conditions": data["required_conditions"],
        "prerequisite_checks": [row for row in data["prerequisites"] if row["before_exam_id"] is None],
    }


def normalize_checks(states=None, confirmed=None):
    data = catalog_payload()
    condition_ids = {condition["condition_id"] for condition in data["conditions"]}
    rule_ids = {rule["rule_id"] for rule in data["prerequisites"]}
    states = {} if states is None else states
    confirmed = [] if confirmed is None else confirmed
    if not isinstance(states, dict) or any(code not in condition_ids or (value is not None and type(value) is not bool)
                                           for code, value in states.items()):
        raise ValueError("检查准备条件需要填写有效的状态编码及确认结果")
    if not isinstance(confirmed, (list, tuple)) or any(not isinstance(code, str) or code not in rule_ids
                                                      for code in confirmed):
        raise ValueError("前置确认需要填写有效的规则编码")
    return {code: value for code, value in states.items() if value is not None}, list(dict.fromkeys(confirmed))


def _readiness_issues(codes, states, confirmed, catalog):
    data = exam_checks()
    condition_names = {row["condition_id"]: row["name"] for row in data["conditions"]}
    selected = set(codes)
    required = [(row["exam_id"], row["condition_id"]) for row in data["required_conditions"]]
    if states.get("S01") is False:
        # 旧目录中的空腹标记只有在明确非空腹时才触发。
        required.extend((code, "S01") for code in codes if catalog[code].requires_fasting)
    for code, condition in dict.fromkeys(required):
        if code in selected and states.get(condition) is not True:
            status = "待确认" if condition not in states else "当前未满足"
            yield code, f"「{catalog[code].name}」的准备条件「{condition_names[condition]}」{status}"
    for row in data["prerequisite_checks"]:
        code = row["after_exam_id"]
        if code in selected and row["rule_id"] not in confirmed:
            yield code, f"「{catalog[code].name}」尚未确认前置记录「{row['before_node']}」（{row['timing']}）"


def readiness_conflicts(codes, states, confirmed, catalog):
    return [reason for _, reason in _readiness_issues(codes, states, confirmed, catalog)]


def window_blockers(codes, catalog, *, now: datetime, call_offsets=None) -> Dict[str, List[str]]:
    selected = set(codes)
    issues: Dict[str, List[str]] = {}
    minute = now.hour * 60 + now.minute + (now.second + now.microsecond / 1_000_000) / 60
    for window in active_windows():
        if window.exam not in selected:
            continue
        offset = max(0, (call_offsets or {}).get(window.exam, 0))
        if minute + offset <= window.close_minute:
            continue
        span = "–".join(f"{t // 60:02d}:{t % 60:02d}" for t in (window.open_minute, window.close_minute))
        reason = "已超过当天开放时间窗" if minute > window.close_minute else "现在取号，预计叫到时已超过当天开放时间窗"
        issues.setdefault(window.exam, []).append(f"「{catalog[window.exam].name}」{reason}（{span}），请联系科室另约时段")
    return issues


def exam_blockers(codes, states, confirmed, catalog, *, now: datetime, fasting=True,
                  patient_fasting_status: Optional[str] = None) -> Dict[str, List[str]]:
    """按项目列出已过时间窗、准备和互斥问题。"""
    selected = set(codes)
    issues = window_blockers(codes, catalog, now=now)
    readiness = {**states, "S01": False} if not fasting else states
    if patient_fasting_status is not None:
        # 空腹项目需要医生与患者双重确认：医生先记录空腹条件已满足，患者再本人申报。
        doctor_state = readiness.get("S01")
        if doctor_state is False:
            reason = "医生已记录当前未满足空腹条件，请联系开单医生核实"
        elif doctor_state is not True:
            reason = "开单医生尚未确认空腹条件，请联系开单医生核实"
        elif patient_fasting_status == "confirmed":
            reason = None
        elif patient_fasting_status == "not_fasting":
            reason = "您已选择未空腹，满足空腹要求后请在患者端重新确认"
        else:
            reason = "请先在患者端确认您已按医嘱空腹"
        if reason:
            for code in codes:
                if catalog[code].requires_fasting:
                    issues.setdefault(code, []).append(f"「{catalog[code].name}」{reason}")
        # S01 已统一处理（含兼容目录），其余准备条件继续取医生的记录。
        readiness = {**readiness, "S01": True}
    for code, reason in _readiness_issues(codes, readiness, confirmed, catalog):
        issues.setdefault(code, []).append(f"{reason}，请联系开单医生核实并更新医嘱")
    for a, b, reason in mutex_pairs():
        if a in selected and b in selected:
            message = f"「{catalog[a].name}」与「{catalog[b].name}」互斥（{reason}），请联系开单医生复核医嘱"
            for code in (a, b):
                issues.setdefault(code, []).append(message)
    return issues


def blocked_in_dependency_order(codes, dependencies, blockers, catalog):
    """把已有阻断传给同单的后置检查，按前置优先的次序返回全部受影响项目。"""
    ordered = sorted(codes, key=lambda code: not any("时间窗" in msg for msg in blockers.get(code, ())))
    parents = {code: [] for code in ordered}
    for dep in dependencies:
        if dep.before in parents and dep.after in parents:
            parents[dep.after].append(dep.before)
    deferred = []
    for code in TopologicalSorter(parents).static_order():
        for before in dict.fromkeys(parents[code]):
            if before in blockers:
                reason = f"需先安排「{catalog[before].name}」。{blockers[before][0]}"
                if reason not in blockers.setdefault(code, []):
                    blockers[code].append(reason)
        if code in blockers:
            deferred.append(code)
    return deferred


def build_dependencies() -> List[Dependency]:
    deps: List[Dependency] = []
    for rule in RULES:
        if rule.get("type") != "before":
            continue
        dependency = Dependency(
            rule_id=rule.get("id", ""),
            before=rule["before"],
            after=rule["after"],
            lag_minutes=float(rule.get("lag_minutes", 0)),
            reason=rule.get("reason", ""),
        )
        deps.append(dependency)
        if dependency.rule_id in RULES_WITH_NEW_CODES:
            deps.append(replace(dependency, rule_id=f"{dependency.rule_id}-EX",
                                before=EQUIVALENT_CODES[dependency.before], after=EQUIVALENT_CODES[dependency.after]))
    data = catalog_payload()
    direct = [row for row in data["prerequisites"] if row["before_exam_id"] and not row["rule_id"].startswith("EP-")]
    records = data["exam_precedence"]
    config = load_config_precedence({exam["exam_id"] for exam in data["exams"]},
                                    {row["rule_id"] for row in [*data["prerequisites"], *records]})
    deps.extend(Dependency(row["rule_id"], row["before_exam_id"], row["after_exam_id"], reason=row["timing"])
                for row in direct)
    deps.extend(Dependency(
        row["rule_id"], row["before_exam_id"], row["after_exam_id"], reason=row.get("note", ""),
        requires_prior_result=bool(row.get("requires_prior_result")),
        recommended_gap_minutes=row.get("recommended_gap_minutes"),
    ) for row in [*records, *config])
    return deps


def dependencies_for(codes, completed=(), confirmed=()) -> List[Dependency]:
    """解析同单先后规则，并兼容待检或已完成的旧、新前置编码。"""
    selected = set(codes)
    previous = set(completed)
    confirmed = set(confirmed)
    equivalents = {**EQUIVALENT_CODES, **{new: old for old, new in EQUIVALENT_CODES.items()}}
    active = []
    for dependency in build_dependencies():
        if dependency.after not in selected:
            continue
        before = dependency.before
        equivalent = equivalents.get(before)
        if before not in selected and equivalent in selected:
            before = equivalent
        if before not in selected and not dependency.requires_prior_result:
            continue
        if before not in selected and dependency.rule_id in confirmed:
            continue
        if before not in selected and before not in previous and equivalent in previous:
            before = equivalent
        active.append(replace(dependency, before=before))
    return active


def build_windows() -> List[TimeWindow]:
    windows: List[TimeWindow] = []
    for rule in RULES:
        if rule.get("type") != "window":
            continue
        window = TimeWindow(
            rule_id=rule.get("id", ""),
            exam=rule["exam"],
            open_minute=_parse_hhmm(rule["start"]),
            close_minute=_parse_hhmm(rule["end"]),
            reason=rule.get("reason", ""),
        )
        windows.append(window)
        if window.rule_id in RULES_WITH_NEW_CODES:
            windows.append(replace(window, rule_id=f"{window.rule_id}-EX", exam=EQUIVALENT_CODES[window.exam]))
    return windows


def active_windows() -> List[TimeWindow]:
    """给推荐、取号校验与检查目录提供同一组生效的科室开放时段。"""
    return build_windows() if ENFORCE_OPENING_HOURS else []


def mutex_pairs() -> List[tuple[str, str, str]]:
    pairs: List[tuple[str, str, str]] = []
    for rule in RULES:
        if rule.get("type") != "mutex":
            continue
        exams = rule.get("exams", [])
        for i in range(len(exams)):
            for j in range(i + 1, len(exams)):
                pairs.append((exams[i], exams[j], rule.get("reason", "")))
    return pairs


def find_cycle(edges: Dict[str, List[str]]) -> Optional[List[str]]:
    """在依赖图中找环，返回环上的节点序列；无环返回 None。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: Dict[str, int] = {node: WHITE for node in edges}
    stack: List[str] = []

    def dfs(node: str) -> Optional[List[str]]:
        color[node] = GRAY
        stack.append(node)
        for nxt in edges.get(node, []):
            if color.get(nxt, WHITE) == GRAY:
                return stack[stack.index(nxt):] + [nxt]
            if color.get(nxt, WHITE) == WHITE:
                found = dfs(nxt)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return None

    for node in list(edges):
        if color[node] == WHITE:
            found = dfs(node)
            if found:
                return found
    return None


def validate() -> List[str]:
    """规则库自检，返回问题清单（空列表表示通过）。"""
    problems: List[str] = []

    catalog = build_catalog()
    codes = set(catalog)
    seen_ids: set[str] = set()

    for code, exam in catalog.items():
        if not exam.name or exam.department not in EXEC_DEPT_BY_NAME:
            problems.append(f"检查项目 {code} 的名称或科室无效")
        if not exam.service_minutes or exam.service_minutes <= 0:
            problems.append(f"检查项目 {code} 的 service_minutes 必须为正")

    for cfg in CLINICAL_DEPARTMENTS:
        for code in cfg["exams"]:
            if code not in catalog:
                problems.append(f"临床科室「{cfg['name']}」引用了未定义的检查项目：{code}")

    edges: Dict[str, List[str]] = {code: [] for code in codes}

    for rule in RULES:
        rid = rule.get("id", "<无ID>")
        if rid in seen_ids:
            problems.append(f"规则 ID 重复：{rid}")
        seen_ids.add(rid)

        rtype = rule.get("type")
        if rtype == "before":
            before, after = rule.get("before"), rule.get("after")
            if before not in codes:
                problems.append(f"规则 {rid} 引用了未定义的检查项目：{before}")
            if after not in codes:
                problems.append(f"规则 {rid} 引用了未定义的检查项目：{after}")
            if before == after:
                problems.append(f"规则 {rid} 的前置项目与后置项目相同：{before}")
            if float(rule.get("lag_minutes", 0)) < 0:
                problems.append(f"规则 {rid} 的 lag_minutes 不能为负")
        elif rtype == "window":
            exam = rule.get("exam")
            if exam not in codes:
                problems.append(f"规则 {rid} 引用了未定义的检查项目：{exam}")
            try:
                open_min = _parse_hhmm(rule["start"])
                close_min = _parse_hhmm(rule["end"])
                if open_min >= close_min:
                    problems.append(f"规则 {rid} 的时间窗起点不早于终点")
            except (KeyError, ValueError) as exc:
                problems.append(f"规则 {rid} 时间窗解析失败：{exc}")

        elif rtype == "mutex":
            for exam in rule.get("exams", []):
                if exam not in codes:
                    problems.append(f"规则 {rid} 引用了未定义的检查项目：{exam}")

        else:
            problems.append(f"规则 {rid} 的 type 无法识别：{rtype!r}")

    for dependency in build_dependencies():
        if dependency.before in codes and dependency.after in codes:
            edges[dependency.before].append(dependency.after)
    cycle = find_cycle(edges)
    if cycle:
        problems.append("前置依赖存在环，无法排定顺序：" + " → ".join(cycle))

    return problems


def assert_valid() -> None:
    problems = validate()
    if problems:
        raise ValueError("规则库校验未通过：\n  - " + "\n  - ".join(problems))
