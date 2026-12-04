"""Whole-trip budget and allocation regressions with synthetic POIs only."""
import unittest
from unittest.mock import patch
import asyncio
import os
import tempfile
from dataclasses import replace

from batch2_fixture import BY_ID, PLACES, route
from planning_core import Expense, evaluate_budget, group_trip_places
from planning_task import PlanningTask, start_task, stop_task
from travel_tools import RouteInfo, _verified_pois, start_poi_verification, stop_poi_verification
from trip_multiday import allocate_days, day_targets, day_requirements
from trip_selection import SelectionResult
from trip_needs import normalize_needs, needs_more_candidates


class BudgetFourthBatch(unittest.TestCase):
    def test_estimated_reserve_and_units(self):
        rows=[Expense(category="住宿",label="房间",unit="每晚每房",unit_price=200,
                      certainty="已知",source="用户"),
              Expense(category="餐饮",label="饭",unit="每日",unit_price=150,
                      certainty="估算",source="用户"),
              Expense(category="交通",label="车",unit="每次",occurrences=3,unit_price=50,
                      certainty="估算",source="用户")]
        result=evaluate_budget(1200,2,2,2,rows,rooms=1)
        self.assertEqual((result.known_total,result.estimated_total,result.estimated_remaining),
                         (400,450,350))
        self.assertEqual(evaluate_budget(700,2,2,2,rows).status,"估算超预算")

    def test_no_lodging_single_day_and_included_cost(self):
        rows=[Expense(category="住宿",label="不留宿"),
              Expense(category="其他",label="总体",unit_price=100,certainty="已知",
                      source="用户",expense_id="all"),
              Expense(category="交通",label="已包含",unit_price=30,certainty="已知",
                      source="用户",expense_id="leg",included_in="all")]
        result=evaluate_budget(200,1,1,0,rows)
        self.assertEqual(result.known_total,100)
        self.assertNotIn("不留宿",result.unknown)
        self.assertIn("不留宿",result.not_applicable)

    def test_nonfinite_expense_rejected(self):
        with self.assertRaises(ValueError):
            Expense(category="餐饮",label="饭",unit_price=float("nan"))

    def test_goal_count_semantics(self):
        self.assertEqual(day_targets("三天总共安排六个景点",3),[2,2,2])
        self.assertEqual(day_targets("三天总共安排两个景点",3),[1,1,0])
        self.assertEqual(day_targets("三天每天安排三个景点",3),[3,3,3])
        self.assertEqual(day_targets("三天每天两站，第二天安排三个景点",3,
                                     overrides={2:3}),[2,3,2])

    def test_required_date(self):
        needs=normalize_needs("泉州三天旅游，第2天必去古城遗址", "泉州")
        by_day=day_requirements(needs,"泉州三天旅游，第2天必去古城遗址",3)
        self.assertIn("古城遗址",by_day[2][0])
        self.assertNotIn("古城遗址",by_day[1][0])

    def test_trip_coverage_counts_all_days_not_only_one(self):
        need=normalize_needs("泉州三天旅游，历史文化偏好，每天两站", "泉州")
        self.assertTrue(needs_more_candidates(replace(need,trip_stops=6),PLACES,2))


class WholeTripFourthBatch(unittest.TestCase):
    def setUp(self):
        self.tok=start_poi_verification()
        self.task=PlanningTask(2,max_map_calls=18)
        self.task.needs=normalize_needs("泉州两天旅游，每天两站", "泉州")
        self.task_token=start_task(self.task)
        self.addCleanup(stop_task,self.task_token)
        self.addCleanup(stop_poi_verification,self.tok)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})

    def test_two_days_share_budget_and_never_repeat(self):
        prices={"poi-old":100,"poi-museum":100,"poi-river":100,"poi-far":100}
        with patch("travel_tools._plan_route",side_effect=route):
            allocate_days(self.task.needs,"泉州两天旅游，每天两站",2,PLACES,self.task,
                          prices,250)
        ids=[s["poi_id"] for day in self.task.selected.values() for s in day["stops"]]
        self.assertEqual(len(ids),len(set(ids)))
        self.assertLessEqual(sum(prices.get(key,0) for key in ids),250)
        self.assertLessEqual(self.task.route_checks,6)

    def test_failed_day_preserves_other(self):
        needs=normalize_needs("泉州两天旅游", "泉州",required_ids=["poi-old"])
        self.task.needs=needs
        with patch("travel_tools._plan_route",side_effect=route):
            allocate_days(needs,"泉州两天旅游",2,[BY_ID["poi-old"],BY_ID["poi-museum"]],
                          self.task,{},None)
        self.assertIn(1,self.task.selected)
        self.assertEqual(len({s["poi_id"] for day in self.task.selected.values()
                              for s in day["stops"]}),sum(len(day["stops"])
                              for day in self.task.selected.values()))

    def test_explicit_repeat_kept_and_ticket_charged_twice(self):
        needs=normalize_needs("泉州两天旅游", "泉州")
        self.task.needs=needs
        self.task.repeat_ids={"poi-old"}
        required={1:((),("poi-old",)),2:((),("poi-old",))}
        with patch("travel_tools._plan_route",side_effect=route):
            allocate_days(needs,"泉州两天旅游",2,[BY_ID["poi-old"],BY_ID["poi-museum"]],
                          self.task,{"poi-old":100},200,[1,1],required)
        self.assertEqual([day["stops"][0]["poi_id"] for day in self.task.selected.values()],
                         ["poi-old","poi-old"],str((self.task.failures,self.task.diagnostics["combinations"])))

    def test_geographic_grouping_not_longitude_interleaving(self):
        places=[BY_ID["poi-old"],BY_ID["poi-museum"],BY_ID["poi-far"],BY_ID["poi-river"]]
        groups=group_trip_places(places,2)
        self.assertEqual(len({p.poi_id for g in groups for p in g}),4)
        self.assertEqual([[p.poi_id for p in g] for g in groups],
                         [[p.poi_id for p in g] for g in group_trip_places(places[::-1],2)])

    def test_three_day_sparse_cluster_is_balanced_before_route_calls(self):
        places=[BY_ID["poi-museum"].model_copy(update={"poi_id":f"synthetic-{i}",
                "name":f"测试景点{i}","location":f"{118+x:.4f},24.0000"})
                for i,x in enumerate((0,.01,.015,.02,.5,1.0))]
        task=PlanningTask(3,max_map_calls=20)
        needs=normalize_needs("泉州三天旅游", "泉州")
        with patch("trip_multiday.select_day",return_value=SelectionResult(None,0,[],"模拟尚未核验")):
            allocate_days(needs,"泉州三天旅游",3,places,task,{},None,[2,2,2])
        groups=next(event["groups"] for event in task.diagnostics["multiday"]
                    if event.get("stage")=="groups")
        self.assertEqual([len(groups[day]) for day in (1,2,3)],[2,2,2])
        self.assertEqual(task.map_calls,0)

    def test_independent_three_day_budget_and_asymmetric_routes(self):
        places=[BY_ID["poi-museum"].model_copy(update={"poi_id":f"test-{i}",
                "name":f"地点{i}","location":f"{118+(i//2)*.10+i%2*.004:.4f},24.0000"})
                for i in range(6)]
        _verified_pois.get().update({("泉州",p.poi_id):p for p in places})
        needs=normalize_needs("泉州三天旅游，每天两站", "泉州")
        task=PlanningTask(3,max_map_calls=20)
        task.needs=needs
        token=start_task(task)
        self.addCleanup(stop_task,token)
        prices={p.poi_id:50 for p in places[:-1]}
        required={1:((),()),2:((),("test-5",)),3:((),())}
        def directed(left,right,city,mode,locations=None):
            a=int(left[-1]); b=int(right[-1])
            minutes=(7 if a//2==b//2 else 65)+ (3 if a>b else 0)
            return RouteInfo(mode="步行",origin=left,destination=right,
                distance=f"{minutes*80} 米",duration=f"{minutes} 分钟",steps="合成路线",
                duration_seconds=minutes*60,distance_meters=minutes*80,
                polyline=f"{locations[left][0]};{locations[right][0]}")
        with patch("travel_tools._plan_route",side_effect=directed):
            allocate_days(needs,"泉州三天旅游，每天两站",3,places,task,prices,200,
                          [2,2,2],required)
        selected=[s["poi_id"] for day in task.selected.values() for s in day["stops"]]
        self.assertEqual(len(selected),len(set(selected)))
        self.assertLessEqual(sum(prices.get(key,0) for key in selected),200)
        self.assertIn("test-5",[s["poi_id"] for s in task.selected.get(2,{}).get("stops",[])])
        self.assertLessEqual(task.route_checks,6)


class ChatFourthBatch(unittest.TestCase):
    def test_two_days_go_through_python_without_model(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("ordinary multi-day must not need model")):
                answer=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点，09:00到18:00",days=2,
                    start_date="2026-12-05")))
            self.assertEqual(len(answer["days"]),2)
            self.assertEqual([d["travel_date"] for d in answer["days"]],
                             ["2026-12-05","2026-12-06"])
            self.assertEqual(answer["metrics"]["model_calls"],0)
            self.assertEqual(answer["metrics"]["diagnostics"]["final"]["requested_stops"],4)

    def test_three_days_and_adjustment_preserve_untouched_day(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("no model for ordinary trip")):
                first=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游三天，每天安排两个景点，09:00到18:00")))
                self.assertEqual(first["metrics"]["diagnostics"]["final"]["requested_days"],3)
                self.assertTrue(first["days"])
                later=asyncio.run(main.chat(main.ChatRequest(
                    message="请调整第2天的路线",session_id=first["session_id"])))
                self.assertEqual(later["replaces_plan_id"],first["plan_id"])
                self.assertEqual(later["days"][0]["scheduled_poi_ids"],first["days"][0]["scheduled_poi_ids"])
                self.assertEqual(later["days"][0]["source_plan_id"],first["plan_id"])

    def test_budget_reservation_limits_known_ticket_selection(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            prices={p.poi_id:150 for p in PLACES}
            rows=[Expense(category="住宿",label="酒店测试输入",unit="每晚每房",
                          unit_price=400,source="用户",certainty="已知"),
                  Expense(category="餐饮",label="餐食测试预估",unit_price=300,
                          source="用户",certainty="估算"),
                  Expense(category="交通",label="交通测试预估",unit_price=150,
                          source="用户",certainty="估算"),
                  Expense(category="其他",label="应急预留测试",unit_price=100,
                          source="用户",certainty="已知")]
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("no model for ordinary trip")):
                answer=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点",budget_yuan=1200,
                    days=2,expenses=rows,ticket_prices_yuan=prices)))
            ids={stop["poi_id"] for day in answer["days"] for stop in day["stops"]}
            self.assertLessEqual(sum(prices[key] for key in ids),250)
            self.assertEqual(answer["metrics"]["diagnostics"]["budget"][0]
                             ["ticket_available_expected"],250)
            self.assertEqual(answer["budget"]["known_total"],500+150*len(ids))

    def test_adjusted_day_recomputes_whole_trip_cost(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            base=[Expense(category="住宿",label="测试住宿",unit_price=400,
                          certainty="已知",source="用户"),
                  Expense(category="其他",label="测试预留",unit_price=100,
                          certainty="已知",source="用户")]
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("ordinary multi-day")):
                first=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点",days=2,
                    budget_yuan=1200,expenses=base)))
                later=asyncio.run(main.chat(main.ChatRequest(
                    message="调整第2天的旅游路线",session_id=first["session_id"],
                    expenses=[base[0],base[1].model_copy(update={"unit_price":150})])))
            self.assertEqual(later["budget"]["known_total"]-first["budget"]["known_total"],50)
            self.assertEqual(first["days"][0]["scheduled_poi_ids"],
                             later["days"][0]["scheduled_poi_ids"])

    def test_aggregate_ticket_and_poi_price_not_double_counted(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("ordinary multi-day")):
                answer=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点",days=2,budget_yuan=1000,
                    ticket_prices_yuan={p.poi_id:100 for p in PLACES},
                    expenses=[Expense(category="门票",label="总门票已包含",
                                      unit_price=200,certainty="已知",source="用户")])))
            self.assertEqual(answer["budget"]["known_total"],200)
            self.assertIn("未再次累计",answer["reply"])

    def test_new_hard_transport_constraint_rejects_retained_day(self):
        import main
        with tempfile.TemporaryDirectory() as temp:
            def search(*args,**kwargs):
                _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
                return []
            with patch.object(main,"SESSIONS_FILE",os.path.join(temp,"sessions.json")), \
                 patch.object(main,"_search_poi",side_effect=search), \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch.object(main.Runner,"run",side_effect=AssertionError("ordinary multi-day")):
                first=asyncio.run(main.chat(main.ChatRequest(
                    message="去泉州旅游两天，每天安排两个景点",days=2)))
                second=asyncio.run(main.chat(main.ChatRequest(
                    message="调整第2天的行程，所有日期都改为驾车",session_id=first["session_id"],
                    transport_mode="driving")))
            self.assertTrue(any(event.get("stage")=="RETAINED_CONSTRAINT_CONFLICT"
                                and event.get("day_id")==1
                                for event in second["metrics"]["diagnostics"]["multiday"]))
            self.assertFalse(any(day.get("source_plan_id")==first["plan_id"]
                                 and day.get("mode")=="walking" for day in second["days"]))


if __name__ == "__main__":
    unittest.main()

