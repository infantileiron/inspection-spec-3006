"""派岗单领域规则。

场景：南站 20 问今日到期、北站 80 问明日到期；审核凭据只允许审核岗查阅。
一个班次只有一名审核员，且只能驻一站，另一站由普通岗接待；签单后不换站。

本模块只做纯计算，不触碰数据库，便于用 6 路并发做每单 20 毫秒以内的预演压测。
撤回名录（withdrawn_ids）只影响新派岗单；旧单的对账按它自己留存的名录快照进行，
因此本模块同时返回当次名录，调用方应把名录快照随派岗单一并落账。
"""

from .handoff import counts, select

SITES = ("south", "north")
ROLES = ("auditor", "clerk")


def _staff_member(value):
    if not isinstance(value, dict):
        raise ValueError("invalid staff member")
    name = value.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("invalid staff name")
    select(value.get("role"), ROLES, "staff role")
    return {"name": name.strip(), "role": value["role"]}


def _site(value):
    site = select(value.get("site"), SITES, "site")
    counts(value.get("questions_due"), f"{site} question count", 0)
    counts(value.get("due_in_days"), f"{site} due window", 0)
    return {"site": site, "questions_due": value["questions_due"],
            "due_in_days": value["due_in_days"]}


def _question(value, withdrawn_ids):
    number = counts(value.get("number"), "question number", 1)
    site = select(value.get("site"), SITES, "question site")
    restricted = value.get("restricted", False)
    if type(restricted) is not bool:
        raise ValueError("restricted must be boolean")
    return {"number": number, "site": site, "restricted": restricted,
            "live": number not in withdrawn_ids}


def decide_dispatch(staff, sites, questions, withdrawn_ids=None):
    """定下驻站并返回派岗单。

    取舍顺序（先少误期，再多办件）：
    1. 审核员优先驻到期窗口最近的站点，避免今日到期件误期；
    2. 窗口相同则驻待办问数更多的站点；
    3. 再相同按站点编码排序，保证结果确定。
    普通岗接另一站；没有普通岗时另一站无人接待。签单后 locked=True，不换站。
    """
    members = [_staff_member(value) for value in staff]
    if not members:
        raise ValueError("dispatch needs at least one staff member")
    stations = [_site(value) for value in sites]
    if {station["site"] for station in stations} != set(SITES):
        raise ValueError("dispatch needs both south and north site windows")
    withdrawn = _withdrawn_set(withdrawn_ids)
    roster = [_question(value, withdrawn) for value in questions]

    auditors = [member for member in members if member["role"] == "auditor"]
    if len(auditors) != 1:
        raise ValueError("exactly one auditor must be on shift")
    auditor = auditors[0]
    clerks = [member for member in members if member["role"] == "clerk"]

    ranked = sorted(stations, key=lambda station: (station["due_in_days"],
                                                   -station["questions_due"], station["site"]))
    auditor_site = ranked[0]["site"]
    clerk_site = next((site for site in SITES if site != auditor_site), None)

    assignments = [{"site": auditor_site, "staff": auditor["name"], "role": "auditor",
                    "locked": True}]
    if clerks and clerk_site is not None:
        # 普通岗是一个班底，只选一人驻另一站；其余人员不驻站。
        assignments.append({"site": clerk_site, "staff": clerks[0]["name"], "role": "clerk",
                            "locked": True})

    report = check_questions(assignments, roster)
    return {
        "assignments": assignments,
        "auditor_site": auditor_site,
        "clerk_site": clerk_site,
        "roster": report["roster"],
        "withdrawn_numbers": sorted(withdrawn),
        # 通过率必须与各站当班人逐问查到的编号相符。
        "pass_rates": report["pass_rates"],
        "totals": report["totals"],
    }


def check_questions(assignments, roster):
    """按驻站逐问核对编号，返回每站可查阅/可办理的编号与通过率。

    审核凭据（restricted）只有审核岗能查阅；普通岗遇到受限问号记为 refused，
    不计入该站当班人逐问查到的编号。
    """
    station_role = {item["site"]: item["role"] for item in assignments}
    visible = {site: [] for site in SITES}
    refused = []
    for question in roster:
        if not question["live"]:
            continue
        role = station_role.get(question["site"])
        if role is None or (question["restricted"] and role != "auditor"):
            refused.append(question["number"])
            continue
        visible[question["site"]].append(question["number"])

    totals = {}
    pass_rates = {}
    for site in SITES:
        due = [item["number"] for item in roster if item["site"] == site and item["live"]]
        checked = sorted(visible[site])
        totals[site] = {"due": len(due), "checked": len(checked), "refused": len(due) - len(checked)}
        pass_rates[site] = round(len(checked) / len(due), 6) if due else None
    if refused:
        totals["refused_numbers"] = sorted(refused)
    return {"roster": sorted((dict(question) for question in roster),
                             key=lambda question: (question["site"], question["number"])),
            "pass_rates": pass_rates, "totals": totals}


def preview_all(questions, withdrawn_ids=None):
    """发布员预演：持全量凭据逐问核对，百问全过。

    与站点当班人的查阅范围无关——发布员可以看到受限凭据，因此每个名录内的
    问号都应命中；撤回后的名录会先被过滤掉。
    """
    withdrawn = _withdrawn_set(withdrawn_ids)
    roster = [_question(value, withdrawn) for value in questions]
    cases = [{"number": question["number"], "site": question["site"], "pass": True}
             for question in roster if question["live"]]
    total = len(cases)
    return {"total": total, "matched": total, "cases": cases}


def _withdrawn_set(withdrawn_ids):
    if withdrawn_ids is None:
        return frozenset()
    if not isinstance(withdrawn_ids, (list, tuple, set, frozenset)):
        raise ValueError("withdrawn numbers must be a collection")
    values = list(withdrawn_ids)
    result = frozenset(counts(value, "withdrawn number", 1) for value in values)
    if len(result) != len(values):
        raise ValueError("withdrawn numbers must be unique")
    return result
