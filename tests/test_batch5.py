"""V1.0 safety and bounded planner performance regressions (no API keys)."""
import asyncio
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from fastapi import HTTPException

from batch2_fixture import BY_ID, PLACES, route
from planning_task import (PlanningTask, CallLimitReached, publish_task,
                           reserve_display_map, start_task, stop_task)
from travel_tools import _verified_pois, _poi_photo_results, start_poi_verification, stop_poi_verification
from trip_needs import normalize_needs
from trip_selection import select_day
from trip_selection import plan_quality


class FifthBatchCombinations(unittest.TestCase):
    def setUp(self):
        self.task=PlanningTask(1,max_map_calls=20)
        self.poi_token=start_poi_verification()
        self.task_token=start_task(self.task)
        self.addCleanup(stop_task,self.task_token)
        self.addCleanup(stop_poi_verification,self.poi_token)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})

    def test_repeating_identical_verified_order_spends_no_new_check(self):
        needs=normalize_needs("泉州单日一站", "泉州",desired_stops=1)
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=route):
            select_day(needs,[BY_ID["poi-old"]],self.task)
            before=self.task.route_checks
            select_day(needs,[BY_ID["poi-old"]],self.task)
        self.assertEqual(self.task.route_checks,before)
        self.assertGreater(self.task.combination_reused,0)

    def test_time_window_change_cannot_reuse_combination(self):
        needs=normalize_needs("泉州单日一站", "泉州",desired_stops=1)
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=route):
            select_day(needs,[BY_ID["poi-old"]],self.task)
            before=self.task.route_checks
            select_day(replace(needs,start_time="10:00"),[BY_ID["poi-old"]],self.task)
        self.assertGreater(self.task.route_checks,before)

    def test_required_pair_cannot_fit_dwell_prunes_without_map(self):
        needs=normalize_needs("泉州两站09:00至11:30", "泉州",
                              required_ids=["poi-old","poi-museum"])
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=AssertionError("no route should run")):
            result=select_day(needs,[BY_ID["poi-old"],BY_ID["poi-museum"]],self.task)
        self.assertIsNone(result.chosen)
        self.assertEqual(self.task.route_checks,0)
        self.assertTrue(any(item.get("code")=="TIME_WINDOW_EXCEEDED"
                            for item in self.task.diagnostics["combinations"]))

    def test_nearby_required_companion_beats_extreme_transfer(self):
        needs=normalize_needs("泉州两站行程，必去古城遗址", "泉州",
                              required_ids=["poi-old"],desired_stops=2)
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=route):
            select_day(needs,[BY_ID["poi-old"],BY_ID["poi-far"],
                              BY_ID["poi-museum"]],self.task)
        chosen=self.task.selected[1]
        self.assertIn("poi-old",chosen["scheduled_poi_ids"])
        self.assertIn("poi-museum",chosen["scheduled_poi_ids"])
        self.assertLess(chosen["statistics"]["final_traffic_seconds"],9540)

    def test_extreme_walking_with_no_alternative_reports_severe_burden(self):
        needs=normalize_needs("泉州两站行程，必去古城遗址", "泉州",
                              required_ids=["poi-old"],desired_stops=2)
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=route):
            select_day(needs,[BY_ID["poi-old"],BY_ID["poi-far"]],self.task)
        chosen=self.task.selected[1]
        self.assertIn("poi-old",chosen["scheduled_poi_ids"])
        self.assertGreaterEqual(chosen["quality"]["max_segment_minutes"],90)
        self.assertTrue(any("严重交通负担" in note for note in
                            chosen["quality"]["experience_warnings"]))
        hike=replace(needs,wants_hike=True)
        self.assertFalse(any("严重交通负担" in note for note in
                             plan_quality(chosen,hike,{p.poi_id:p for p in PLACES})
                             ["experience_warnings"]))

    def test_model_route_with_wrong_segment_order_is_rejected(self):
        needs=normalize_needs("泉州两站行程", "泉州",desired_stops=2)
        self.task.needs=needs
        fake={"status":"可行","stops":[{"name":"古城遗址","poi_id":"poi-old",
             "arrival":"09:00","departure":"10:30"},{"name":"城市博物馆",
             "poi_id":"poi-museum","arrival":"11:00","departure":"12:30"}],
             "routes":[{"origin":"城市博物馆","destination":"古城遗址",
                        "duration_seconds":300}]}
        registered=self.task.register(fake,1,["poi-old","poi-museum"])
        self.assertEqual(registered["status"],"约束未满足")
        self.assertFalse(self.task.selected)

    def test_equally_complete_required_trip_prefers_much_shorter_verified_walk(self):
        needs=normalize_needs("泉州两站，必去古城旧址", "泉州",
                              required_ids=["poi-old"],desired_stops=2)
        self.task.needs=needs
        def entry(other,minutes,quality):
            return {"day_id":1,"scheduled_poi_ids":["poi-old",other],
                    "stops":[{"poi_id":"poi-old","required":True},{"poi_id":other}],
                    "mode":"walking","attraction_count":2,
                    "quality":{"total":quality,"max_segment_minutes":minutes}}
        short=entry("poi-museum",90,0.516)
        long=entry("poi-far",159,0.534)
        self.assertFalse(self.task._prefer(long,short))
        self.assertTrue(self.task._prefer(short,long))
        self.assertTrue(self.task._prefer(entry("poi-far",159,.70),short))


class FifthBatchStability(unittest.TestCase):
    def test_broken_private_sessions_are_not_overwritten(self):
        import main
        with tempfile.TemporaryDirectory() as folder:
            name=os.path.join(folder,"sessions.json")
            original=b"{broken-json-private-history"
            with open(name,"wb") as file:
                file.write(original)
            with patch.object(main,"SESSIONS_FILE",name):
                with self.assertRaises(HTTPException) as problem:
                    asyncio.run(main.chat(main.ChatRequest(message="你好")))
            self.assertEqual(problem.exception.status_code,503)
            with open(name,"rb") as file:
                self.assertEqual(file.read(),original)

    def test_concurrent_static_map_reservations_stay_under_total(self):
        from concurrent.futures import ThreadPoolExecutor
        task=PlanningTask(1,max_map_calls=2)
        publish_task(task)
        def reserve():
            try:
                reserve_display_map(task.plan_id)
                return True
            except CallLimitReached:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            accepted=list(pool.map(lambda _:reserve(),range(16)))
        self.assertEqual(sum(accepted),2)


class FifthBatchFollowups(unittest.TestCase):
    def _followup(self, message, **updates):
        import main
        with tempfile.TemporaryDirectory() as folder:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(folder,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("ordinary multi-day")):
                original=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点，09:00到18:00",
                    budget_yuan=1200,days=2,
                    ticket_prices_yuan={p.poi_id:100 for p in PLACES})))
                changed=asyncio.run(main.chat(main.ChatRequest(
                    message=message,session_id=original["session_id"],**updates)))
        return original,changed

    def test_new_text_budget_overrides_inherited_value_and_invalidates_old_days(self):
        before,after=self._followup("调整第2天，预算为100元")
        self.assertEqual(after["budget"]["total_budget"],100)
        self.assertFalse(any(day.get("source_plan_id")==before["plan_id"]
                             for day in after["days"]))

    def test_new_daily_target_cannot_keep_old_two_stop_plan(self):
        before,after=self._followup("调整第2天，每天安排一个景点")
        self.assertTrue(all(len(day.get("stops",[]))<=1 for day in after["days"]))
        self.assertEqual(after["metrics"]["diagnostics"]["final"]["requested_stops"],2)

    def test_new_short_time_window_cannot_keep_old_route(self):
        before,after=self._followup("调整第2天，10:00到12:00")
        self.assertFalse(any(day.get("source_plan_id")==before["plan_id"]
                             for day in after["days"]))
        self.assertTrue(all(day.get("completion_status")!="完成" for day in after["days"]))

    def test_homonym_photo_cannot_become_selected_place_card(self):
        import main
        with tempfile.TemporaryDirectory() as folder:
            def search(*args,**kwargs):
                _verified_pois.get()[("泉州","poi-old")]=BY_ID["poi-old"]
                _poi_photo_results.get()["poi-old"]={"poi_id":"poi-old","name":"古城遗址","photos":[]}
                _poi_photo_results.get()["unverified-name"]={"poi_id":"unverified-name",
                                  "name":"古城遗址","photos":[]}
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(folder,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch.object(main,"lookup_poi_id",return_value=BY_ID["poi-old"]), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("simple plan")):
                result=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游一日，安排一个景点",destination="泉州",
                    desired_stops=1,must_visit_poi_ids=["poi-old"])))
            self.assertEqual([p["poi_id"] for p in result["places"]],["poi-old"])


if __name__=="__main__":
    unittest.main()

