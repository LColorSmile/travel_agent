"""Revision and call-budget regression tests; no paid external requests."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from main import ChatRequest, chat, map_image
from planning_core import VerifiedPlace
from planning_output import render_reply, selected_routes
from planning_task import (PlanningTask, CallLimitReached, start_task, stop_task,
                           publish_task)
from travel_tools import (_map_get_json, _verified_pois, _poi_photo_results, _plan_day_route, DayStop,
                          start_poi_verification, stop_poi_verification)


def place(name):
    return VerifiedPlace(poi_id="id-" + name, name=name, city="泉州市",
                         location="118.0,24.0", category="景点", type="风景名胜")


def day(name, seconds=600, status="可行", removed=None):
    route = dict(origin=name, destination="终点", mode="步行", duration="10 分钟",
                 distance="600 米", duration_seconds=seconds, distance_meters=600,
                 steps="", polyline="118.0,24.0;118.01,24.01")
    return dict(status=status, stops=[dict(name=name, poi_id="id-" + name,
                 arrival="09:00", departure="10:00", stay_minutes=60)] if status == "可行" else [],
                routes=[route] if status == "可行" else [], removed=removed or [],
                notices=["路段查询失败"] if status != "可行" else [],
                total_minutes=70, score_details=[],
                statistics=dict(original_traffic_seconds=seconds, final_traffic_seconds=seconds,
                                combination_adjusted=bool(removed)))


class VersionTests(unittest.TestCase):
    def test_three_same_day_candidates_show_one_day_and_best(self):
        task = PlanningTask(1,start_date="2026-12-05")
        for seconds in (900, 500, 700):
            task.register(day("A", seconds), 1, ["id-A"], "walking", ("09:00", "18:00"))
        self.assertEqual(len(task.revisions), 3)
        self.assertEqual(task.selected[1]["statistics"]["final_traffic_seconds"], 500)
        text = render_reply([place("A")], [], selected_routes([], task), "泉州一日游", 1, task)
        self.assertEqual(text.count("### 第 1 天"), 1)
        self.assertEqual(text.count("2026-12-05"),1)
        self.assertNotIn("第 2 天", text)
        self.assertEqual(len(selected_routes([], task)), 1)

    def test_two_days_and_repeated_revision(self):
        task = PlanningTask(2)
        task.register(day("A"), 1, ["id-A"])
        task.register(day("B"), 2, ["id-B"])
        task.register(day("A", 300), 1, ["id-A"])
        text = render_reply([place("A"), place("B")], [], selected_routes([], task), "泉州两天", 2, task)
        self.assertEqual(len(task.selected), 2)
        self.assertEqual(text.count("### 第"), 2)
        self.assertNotIn("第 3 天", text)

    def test_failure_after_feasible_does_not_overwrite(self):
        task = PlanningTask(1)
        task.register(day("A"), 1, ["id-A"])
        task.register(day("B", status="待确认"), 1, [])
        self.assertEqual(task.selected[1]["stops"][0]["name"], "A")
        self.assertEqual(selected_routes([], task)[0]["origin"], "A")

    def test_shorter_candidate_cannot_erase_feasible_two_stop_day(self):
        task=PlanningTask(1)
        both=day("A")
        both["stops"].append(dict(name="B",poi_id="id-B",arrival="10:20",
                                  departure="11:20",stay_minutes=60,required=True))
        task.register(both,1,["id-A","id-B"])
        task.register(day("A",seconds=60),1,["id-A"])
        self.assertEqual(len(task.selected[1]["stops"]),2)
        self.assertIn("id-B",task.selected[1]["scheduled_poi_ids"])

    def test_old_route_and_budget_stops_absent_from_new_revision(self):
        task = PlanningTask(1)
        task.register(day("A"), 1, ["id-A"])
        task.register(day("B", seconds=300), 1, ["id-B"])
        text = render_reply([place("A"), place("B")], [], selected_routes([], task), "调整路线", 1, task)
        self.assertIn("B（POI ID：id-B）", text)
        self.assertIn("已查询候选地点", text)
        self.assertEqual([route["origin"] for route in selected_routes([], task)], ["B"])
        self.assertEqual([stop["poi_id"] for stop in task.selected[1]["stops"]], ["id-B"])

    def test_combination_adjustment_is_not_order_gain(self):
        task = PlanningTask(1)
        outcome = task.register(day("B", seconds=300, removed=["A"]), 1, ["id-B"])
        self.assertTrue(outcome["statistics"]["combination_adjusted"])
        self.assertEqual(outcome["statistics"]["final_traffic_seconds"], 300)

    def test_without_verified_places_invented_text_never_returns(self):
        for prompt in ("泉州哪里好玩", "请安排一趟旅程", "随便告诉我一个地点"):
            text = render_reply([], [], [], prompt)
            self.assertNotIn("虚构景点甲", text)
        from main import _grounded_reply
        self.assertNotIn("虚构景点甲", _grounded_reply("建议前往虚构景点甲", [], [], [], "泉州哪里好玩"))

    def test_unknown_poi_cannot_become_selected_recommendation(self):
        task = PlanningTask(1)
        text = render_reply([place("A")], [], selected_routes([], task), "推荐虚构景点", 1, task)
        self.assertNotIn("虚构景点", text)
        self.assertNotIn("id-unknown", text)

    def test_greeting_and_information_request(self):
        self.assertIn("你好", render_reply([], [], [], "你好"))
        self.assertIn("目的地", render_reply([], [], [], "你能做什么"))
        self.assertIn("目的地", render_reply([], [], [], "我还没决定去哪里"))
        weather = SimpleNamespace(output=dict(city="泉州", date="2026-12-01",
                                               weather_info="晴", temperature="20"))
        self.assertIn("泉州", render_reply([], [weather], [], "泉州天气"))

    def test_failure_shows_unfinished_day(self):
        task = PlanningTask(2)
        task.register(day("A"), 1, ["id-A"])
        task.register(day("B", status="待确认"), 2, [])
        text = render_reply([place("A")], [], selected_routes([], task), "两日游", 2, task)
        self.assertIn("第 2 天：未完成", text)
        self.assertIn("路段查询失败", text)

    def test_planning_without_verified_tool_result_marks_requested_dates_unfinished(self):
        task=PlanningTask(2,start_date="2026-12-05",planning_requested=True)
        text=render_reply([],[],[],"泉州两日旅游",2,task)
        self.assertIn("第 1 天（2026-12-05）：未完成",text)
        self.assertIn("第 2 天（2026-12-06）：未完成",text)
        self.assertNotIn("虚构景点",text)

    def test_global_limit_includes_retries_search_and_routes(self):
        response = SimpleNamespace(status_code=200, json=lambda: {"status": "1"})
        with patch.dict(os.environ, {"PLANNING_MAX_MAP_CALLS": "2"}):
            task = PlanningTask(1)
        token = start_task(task)
        try:
            with patch("travel_tools.requests.get", return_value=response) as http:
                _map_get_json("https://example.com/search", {}, 2)
                _map_get_json("https://example.com/direction", {}, 2)
                with self.assertRaises(CallLimitReached):
                    _map_get_json("https://example.com/direction", {}, 2)
                self.assertEqual(http.call_count, 2)
                self.assertEqual(task.map_calls, 2)
        finally:
            stop_task(token)

    def test_model_limit_and_display_requests_share_task(self):
        task = PlanningTask(1, max_model_calls=1, max_map_calls=1)
        task.reserve("model")
        task.reserve("map")
        with self.assertRaises(CallLimitReached):
            task.reserve("model")
        publish_task(task)
        with patch("main.AMAP_KEY", "masked-test-key"), patch("main.requests.get") as http:
            response = map_image(plan_id=task.plan_id)
            self.assertEqual(response.status_code, 429)
            http.assert_not_called()

    def test_base_and_optimizer_share_global_map_cap(self):
        from tests.test_route_planning import fake_route, COORDS
        task=PlanningTask(1,max_map_calls=2)
        task_token=start_task(task)
        poi_token=start_poi_verification()
        _verified_pois.get().update({("泉州","id-"+name):VerifiedPlace(
            poi_id="id-"+name,name=name,city="泉州市",location=coord[0],
            category="景点",type="风景名胜") for name,coord in COORDS.items()})
        try:
            response=SimpleNamespace(status_code=200,json=lambda:{"status":"1"})
            def counted(left,right,city,mode,locations=None):
                _map_get_json("https://example.com/direction",{},2)
                return fake_route(left,right,city,mode,locations)
            with patch("travel_tools.requests.get",return_value=response) as http:
                with patch("travel_tools._plan_route",side_effect=counted):
                    result=_plan_day_route("泉州",[DayStop(name=n,poi_id="id-"+n,stay_minutes=30)
                                                  for n in ("A","C","B")])
                self.assertEqual(result.status,"可行")
                self.assertEqual([s.name for s in result.stops],["A","C","B"])
                self.assertEqual(task.map_calls,2)
                self.assertEqual(http.call_count,2)
        finally:
            stop_poi_verification(poi_token)
            stop_task(task_token)

    def test_optional_removal_replan_is_capped_too(self):
        from tests.test_route_planning import fake_route, COORDS
        task=PlanningTask(1,max_map_calls=2)
        task_token=start_task(task)
        poi_token=start_poi_verification()
        _verified_pois.get().update({("泉州","id-"+name):VerifiedPlace(
            poi_id="id-"+name,name=name,city="泉州市",location=coord[0],
            category="景点",type="风景名胜") for name,coord in COORDS.items()})
        try:
            response=SimpleNamespace(status_code=200,json=lambda:{"status":"1"})
            def counted(left,right,city,mode,locations=None):
                _map_get_json("https://example.com/direction",{},2)
                return fake_route(left,right,city,mode,locations)
            with patch("travel_tools.requests.get",return_value=response) as http:
                with patch("travel_tools._plan_route",side_effect=counted):
                    result=_plan_day_route("泉州",[
                        DayStop(name="A",poi_id="id-A",stay_minutes=30,required=True),
                        DayStop(name="C",poi_id="id-C",stay_minutes=30),
                        DayStop(name="B",poi_id="id-B",stay_minutes=30,required=True)],
                        end_time="11:00",max_extra_calls=0)
                self.assertNotEqual(result.status,"可行")
                self.assertEqual(result.routes,[])
                self.assertEqual(task.map_calls,2)
                self.assertEqual(http.call_count,2)
        finally:
            stop_poi_verification(poi_token)
            stop_task(task_token)


class ChatVersionTests(unittest.IsolatedAsyncioTestCase):
    async def test_final_response_binds_days_routes_budget_and_metrics(self):
        first = day("A", 900)
        second = day("B", 300)
        first["day_id"] = second["day_id"] = 1
        async def fake_runner(*args, **kwargs):
            _verified_pois.get().update({
                ("泉州", "id-A"): place("A").model_copy(update={"rating":3.0}),
                ("泉州", "id-B"): place("B").model_copy(update={"rating":4.9})})
            return SimpleNamespace(new_items=[SimpleNamespace(output=first),SimpleNamespace(output=second)],
                                   final_output="虚构景点甲", raw_responses=[1])
        with tempfile.TemporaryDirectory() as folder:
            with patch("main.SESSIONS_FILE",os.path.join(folder,"sessions.json")), \
                 patch("main.Runner.run",side_effect=fake_runner), \
                 patch("main.run_base_search",return_value=[]), \
                 patch("main.select_day",return_value=SimpleNamespace(reason="测试模型结果",chosen=None)):
                result = await chat(ChatRequest(message="泉州一日游", destination="泉州",
                                                budget_yuan=100, ticket_prices_yuan={"id-A":90,"id-B":20}))
        self.assertEqual(len(result["days"]), 1)
        self.assertEqual(result["routes"][0]["origin"], "B")
        self.assertEqual(result["metrics"]["traffic_after_seconds"], 300)
        self.assertNotIn("虚构景点甲", result["reply"])
        self.assertIn("A", result["reply"])  # A remains only a verified, unscheduled candidate.

    async def test_followup_failure_keeps_prior_verified_plan(self):
        old = day("A")
        old["day_id"] = 1
        calls = 0
        async def fake_runner(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                _verified_pois.get()[("泉州", "id-A")] = place("A")
                _poi_photo_results.get()["id-A"] = dict(poi_id="id-A",name="A",photos=[])
                return SimpleNamespace(new_items=[SimpleNamespace(output=old)],
                                       final_output="", raw_responses=[1])
            return SimpleNamespace(new_items=[SimpleNamespace(output=dict(
                    status="待确认", day_id=1, stops=[], routes=[], notices=["查询失败"]))],
                                   final_output="虚构景点甲", raw_responses=[1])
        with tempfile.TemporaryDirectory() as folder:
            with patch("main.SESSIONS_FILE",os.path.join(folder,"sessions.json")), \
                 patch("main.Runner.run",side_effect=fake_runner), \
                 patch("main.run_base_search",return_value=[]), \
                 patch("main.select_day",return_value=SimpleNamespace(reason="测试模型结果",chosen=None)):
                first = await chat(ChatRequest(message="泉州一日游",destination="泉州"))
                second = await chat(ChatRequest(message="调整路线",destination="泉州",
                                                session_id=first["session_id"]))
        self.assertEqual(second["replaces_plan_id"],first["plan_id"])
        self.assertEqual(second["days"][0]["stops"][0]["name"],"A")
        self.assertEqual(second["routes"][0]["origin"],"A")
        self.assertEqual(second["places"][0]["poi_id"],"id-A")
        self.assertNotIn("虚构景点甲",second["reply"])

