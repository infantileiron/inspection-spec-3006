import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase

from app.domain.dispatch import SITES, check_questions, decide_dispatch, preview_all

# 南站 20 问今日到期，北站 80 问明日到期。
SITE_WINDOWS = [
    {"site": "south", "questions_due": 20, "due_in_days": 0},
    {"site": "north", "questions_due": 80, "due_in_days": 1},
]
# 凭据限审核岗查阅：北站一问的凭据受限，普通岗接待时不可逐问查阅。
RESTRICTED_QUESTION = 57
# 签发时撤回仅供北站一问的凭据（与受限问是不同的一问）。
WITHDRAWN_QUESTION = 42


def make_questions():
    questions = []
    for number in range(1, 101):
        site = "south" if number <= 20 else "north"
        questions.append({"number": number, "site": site,
                          "restricted": number == RESTRICTED_QUESTION})
    return questions


def make_staff():
    # 6 名文控：一名审核员，其余为普通岗。
    return [{"name": f"clerk-{index}", "role": "clerk"} for index in range(1, 6)] + \
           [{"name": "auditor-1", "role": "auditor"}]


class DispatchTests(TestCase):
    def setUp(self):
        self.staff = make_staff()
        self.questions = make_questions()

    def test_auditor_stationed_at_earliest_due_site_to_avoid_delay(self):
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        self.assertEqual(order["auditor_site"], "south")
        self.assertEqual(order["clerk_site"], "north")
        roles = {item["site"]: item for item in order["assignments"]}
        self.assertEqual(roles["south"]["role"], "auditor")
        self.assertEqual(roles["north"]["role"], "clerk")
        # 签后不换站：派岗单条目一律锁定。
        self.assertTrue(all(item["locked"] for item in order["assignments"]))

    def test_same_window_prefers_site_with_more_pending_questions(self):
        windows = [
            {"site": "south", "questions_due": 20, "due_in_days": 0},
            {"site": "north", "questions_due": 80, "due_in_days": 0},
        ]
        order = decide_dispatch(self.staff, windows, self.questions)
        self.assertEqual(order["auditor_site"], "north")
        self.assertEqual(order["clerk_site"], "south")

    def test_exactly_one_auditor_and_one_station_each_per_shift(self):
        with self.assertRaisesRegex(ValueError, "exactly one auditor"):
            decide_dispatch([*self.staff, {"name": "auditor-2", "role": "auditor"}],
                            SITE_WINDOWS, self.questions)
        with self.assertRaisesRegex(ValueError, "exactly one auditor"):
            decide_dispatch([member for member in self.staff if member["role"] == "clerk"],
                            SITE_WINDOWS, self.questions)
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        stationed = [item["site"] for item in order["assignments"]]
        self.assertEqual(len(stationed), len(set(stationed)))
        self.assertEqual(set(stationed), set(SITES))

    def test_restricted_credential_only_visible_to_auditor(self):
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        roles = {item["site"]: item["role"] for item in order["assignments"]}
        self.assertEqual(roles["south"], "auditor")
        self.assertEqual(roles["north"], "clerk")
        # 北站的受限问号由普通岗接待时不可查阅，其余编号逐问可查。
        north = order["totals"]["north"]
        self.assertEqual(north["due"], 80)
        self.assertEqual(north["checked"], 79)
        self.assertEqual(north["refused"], 1)
        self.assertEqual(order["totals"]["refused_numbers"], [RESTRICTED_QUESTION])
        # 南站审核员可逐问查到全部 20 个编号。
        self.assertEqual(order["totals"]["south"]["checked"], 20)

    def test_pass_rates_match_question_numbers_checked_per_station(self):
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        self.assertEqual(order["pass_rates"]["south"], 1.0)
        self.assertEqual(order["pass_rates"]["north"], round(79 / 80, 6))
        # 手工逐问核对一遍，通过率必须与当班人查到的编号集合一致。
        manual = check_questions(order["assignments"], order["roster"])
        self.assertEqual(manual["pass_rates"], order["pass_rates"])
        north_numbers = [row["number"] for row in order["roster"] if row["site"] == "north"]
        expected_checked = [number for number in north_numbers if number != RESTRICTED_QUESTION]
        self.assertEqual(len(expected_checked), order["totals"]["north"]["checked"])

    def test_withdraw_only_one_north_question_on_issue(self):
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions,
                                withdrawn_ids=[WITHDRAWN_QUESTION])
        self.assertEqual(order["withdrawn_numbers"], [WITHDRAWN_QUESTION])
        # 新单按撤回后的名录：北站剩 79 问；撤回问不是受限问，普通岗对剩余名录仍只
        # 被受限凭据拦下一问。
        self.assertEqual(order["totals"]["north"]["due"], 79)
        self.assertEqual(order["totals"]["north"]["checked"], 78)
        self.assertEqual(order["totals"]["north"]["refused"], 1)
        self.assertNotIn(WITHDRAWN_QUESTION,
                         [row["number"] for row in order["roster"] if row["live"]])
        # 南站名录不受影响。
        self.assertEqual(order["totals"]["south"]["due"], 20)

    def test_duplicate_withdrawal_rejected(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            decide_dispatch(self.staff, SITE_WINDOWS, self.questions,
                            withdrawn_ids=[WITHDRAWN_QUESTION, WITHDRAWN_QUESTION])

    def test_old_order_reconciles_against_its_own_roster_snapshot(self):
        # 签发前的旧单：百问全在名录上，审核员驻南站。
        old_order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        old_roster = old_order["roster"]
        self.assertEqual(len(old_roster), 100)
        # 签发时撤回北站一问，新单按撤回后的名录（撤回项标记 live=False，仍留痕）。
        new_order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions,
                                    withdrawn_ids=[WITHDRAWN_QUESTION])
        self.assertEqual(sum(row["live"] for row in new_order["roster"]), 99)
        # 旧单留存的编号快照仍能按当时编号完整对账，不受撤回影响。
        old_numbers = sorted(row["number"] for row in old_roster)
        self.assertEqual(old_numbers, list(range(1, 101)))
        self.assertIn(WITHDRAWN_QUESTION, old_numbers)
        self.assertNotIn(WITHDRAWN_QUESTION,
                         [row["number"] for row in new_order["roster"] if row["live"]])

    def test_publisher_preview_passes_all_hundred_questions(self):
        # 发布员预演持全量凭据，不受站点普通岗查阅范围限制：百问全过。
        report = preview_all(self.questions)
        self.assertEqual(report["total"], 100)
        self.assertEqual(report["matched"], 100)
        self.assertTrue(all(case["pass"] for case in report["cases"]))

    def test_six_workers_concurrent_preview_under_20ms_each(self):
        workers = 6
        gate = Barrier(workers)
        timings = []

        def preview(index):
            gate.wait(timeout=5)
            start = time.perf_counter()
            order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions,
                                    withdrawn_ids=[WITHDRAWN_QUESTION] if index == 0 else None)
            timings.append(time.perf_counter() - start)
            return order["auditor_site"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            stations = list(pool.map(preview, range(workers)))
        self.assertEqual(len(timings), workers)
        self.assertTrue(all(duration <= 0.020 for duration in timings),
                        f"slow dispatch: {timings}")
        self.assertEqual(set(stations), {"south"})

    def test_preview_roster_splits_twenty_and_eighty_before_withdrawal(self):
        order = decide_dispatch(self.staff, SITE_WINDOWS, self.questions)
        live = [row for row in order["roster"] if row["live"]]
        self.assertEqual(len(live), 100)
        self.assertEqual(sum(row["site"] == "south" for row in live), 20)
        self.assertEqual(sum(row["site"] == "north" for row in live), 80)
