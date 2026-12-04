"""单日行程的真实路段、时间窗口与失败状态测试（不访问外部服务）。"""
import json
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from travel_tools import (DayStop, RouteInfo, _plan_day_route, _search_poi,
                          _verified_pois, start_poi_verification, stop_poi_verification,
                          set_budget_context, reset_budget_context,
                          set_must_visit_context, reset_must_visit_context)
from main import _extract_routes, _route_verification_note
from planning_core import VerifiedPlace


COORDS = {"A": ("118.0000,24.0000", "A"),
          "B": ("118.0100,24.0000", "B"),
          "C": ("118.0200,24.0000", "C")}
MINUTES = {("A", "C"): 75, ("C", "B"): 75,
           ("A", "B"): 20, ("B", "C"): 20}


def fake_route(origin, destination, city, mode, locations=None):
    if locations is None or locations[origin] != COORDS[origin]:
        raise AssertionError("必须使用本轮查询的 POI 坐标")
    if (origin, destination) not in MINUTES:
        raise ValueError("未查到真实路线")
    return RouteInfo(mode="步行", origin=origin, destination=destination,
                     distance="1 公里", duration=f"{MINUTES[origin, destination]} 分钟",
                     steps="走过去", duration_seconds=MINUTES[origin, destination] * 60,
                     distance_meters=1000, polyline="118.0,24.0;118.01,24.0")


def stop(name, **kwargs):
    return DayStop(name=name, poi_id="id-" + name, **kwargs)


class DayRouteTests(unittest.TestCase):
    def setUp(self):
        token = start_poi_verification()
        self.addCleanup(stop_poi_verification, token)
        _verified_pois.get().update({("泉州", "id-" + name): VerifiedPlace(
            poi_id="id-" + name, name=name, city="泉州市", location=value[0],
            category="景点", type="景点") for name, value in COORDS.items()})
        self.locator = patch("travel_tools._locate", side_effect=AssertionError("单日校验不能重新按名称搜索首条结果"))
        self.routes = patch("travel_tools._plan_route", side_effect=fake_route)
        self.locator.start()
        self.routes.start()
        self.addCleanup(self.locator.stop)
        self.addCleanup(self.routes.stop)

    def test_reorders_when_original_exceeds_window(self):
        stops = [stop(name, stay_minutes=30) for name in ("A", "C", "B")]
        result = _plan_day_route("泉州", stops, end_time="11:40")
        self.assertEqual(result.status, "可行")
        self.assertEqual([stop.name for stop in result.stops], ["A", "B", "C"])
        self.assertEqual(result.total_minutes, 150)
        self.assertEqual(result.stops[-1].departure, "11:30")
        self.assertEqual(len(result.routes), 2)

    def test_reorders_even_when_original_fits(self):
        result = _plan_day_route("泉州", [stop(name, stay_minutes=30) for name in ("A", "C", "B")])
        self.assertEqual(result.status, "可行")
        self.assertEqual([place.name for place in result.stops], ["A", "B", "C"])
        self.assertEqual(result.total_minutes, 150)
        self.assertIn("节省 110 分钟", " ".join(result.notices))
        self.assertEqual(result.statistics["original_traffic_seconds"], 150*60)
        self.assertEqual(result.statistics["final_traffic_seconds"], 40*60)

    def test_call_limit_preserves_original_feasible_order(self):
        result = _plan_day_route("泉州", [stop(name, stay_minutes=30) for name in ("A", "C", "B")],
                                 max_extra_calls=0)
        self.assertEqual([p.name for p in result.stops], ["A", "C", "B"])
        self.assertEqual(result.statistics["direction_calls"], 2)
        self.assertEqual(result.statistics["original_minutes"], result.statistics["final_minutes"])

    def test_budget_cannot_remove_required(self):
        token = set_budget_context(10, 1, {"id-A": 100, "id-B": 20})
        try:
            result = _plan_day_route("泉州", [stop("A", required=True), stop("B")])
        finally:
            reset_budget_context(token)
        self.assertEqual(result.status, "超预算")
        self.assertNotIn("A", result.removed)

    def test_user_required_id_overrides_model_optional_flag(self):
        token = set_must_visit_context(["id-A"], "A 一定要去")
        try:
            result = _plan_day_route("泉州", [stop("A", stay_minutes=90), stop("B", stay_minutes=90)],
                                     start_time="09:00",end_time="10:00")
        finally:
            reset_must_visit_context(token)
        self.assertEqual(result.status,"无法排下")
        self.assertNotIn("A",result.removed)

    def test_four_stops_exceed_old_two_candidate_limit(self):
        _verified_pois.get()[("泉州", "id-D")] = VerifiedPlace(
            poi_id="id-D", name="D", city="泉州市", location="118.03,24",
            category="景点", type="景点")
        coords = dict(COORDS, D=("118.03,24", "D"))
        cheap = {("A", "D"), ("D", "C"), ("C", "B")}
        def directed(left, right, city, mode, locations):
            self.assertEqual(locations[left], coords[left])
            minutes = 1 if (left, right) in cheap else 60
            return RouteInfo(mode="步行", origin=left, destination=right,
                             distance="1 公里", duration=f"{minutes} 分钟",
                             steps="模拟路段", duration_seconds=minutes*60, distance_meters=1000)
        original = [stop(name, stay_minutes=15) for name in "ABCD"]
        with patch("travel_tools._plan_route", side_effect=directed):
            optimized = _plan_day_route("泉州", original)
            # Recreate the two nearest geometric candidates from the previous implementation.
            old_two = [[original[0], original[1], original[3], original[2]],
                       [original[0], original[2], original[1], original[3]]]
            with patch("travel_tools._candidate_orders", return_value=old_two):
                previous = _plan_day_route("泉州", original)
        self.assertEqual([p.name for p in optimized.stops], list("ADCB"))
        self.assertEqual(optimized.statistics["final_traffic_seconds"], 3*60)
        self.assertEqual(previous.statistics["final_traffic_seconds"], 121*60)

    def test_fixed_order_stays_fixed_even_when_feasible_but_longer(self):
        result = _plan_day_route("泉州", [stop(name, stay_minutes=30) for name in ("A", "C", "B")],
                                 fixed_order=True)
        self.assertEqual([place.name for place in result.stops], ["A", "C", "B"])
        self.assertEqual(result.total_minutes, 260)

    def test_candidate_failure_does_not_invalidate_feasible_original(self):
        def failing_alternative(origin, destination, city, mode, locations=None):
            if (origin, destination) == ("A", "B"):
                raise ValueError("候选路线暂不可用")
            return fake_route(origin, destination, city, mode, locations)
        with patch("travel_tools._plan_route", side_effect=failing_alternative):
            result = _plan_day_route("泉州", [stop(name, stay_minutes=30) for name in ("A", "C", "B")])
        self.assertEqual(result.status, "可行")
        self.assertEqual([place.name for place in result.stops], ["A", "C", "B"])
        self.assertIn("候选顺序", " ".join(result.notices))

    def test_removes_optional_when_reordering_is_insufficient(self):
        stops = [stop("A", stay_minutes=30, required=True),
                 stop("C", stay_minutes=30),
                 stop("B", stay_minutes=30, required=True)]
        result = _plan_day_route("泉州", stops, end_time="11:00")
        self.assertEqual(result.status, "可行")
        self.assertEqual(result.removed, ["C"])
        self.assertEqual([stop.name for stop in result.stops], ["A", "B"])
        self.assertIsNone(result.statistics["original_traffic_seconds"])
        self.assertEqual(result.statistics["combination_adjusted"], 1)

    def test_mixed_restaurant_stop_has_no_attraction_score_but_can_be_scheduled(self):
        _verified_pois.get()[("泉州", "id-B")] = _verified_pois.get()[("泉州", "id-B")].model_copy(
            update={"category": "餐厅"})
        result = _plan_day_route("泉州", [
            stop("A", stay_minutes=30, required=True),
            stop("C", stay_minutes=30),
            stop("B", stay_minutes=30, required=True)],
            end_time="11:00", max_extra_calls=0)
        self.assertEqual(result.status, "可行")
        self.assertEqual(result.removed, ["C"])
        self.assertEqual([s.name for s in result.stops], ["A", "B"])
        self.assertTrue(all(score.poi_id != "id-B" for score in result.score_details))

    def test_never_removes_required_or_reorders_locked(self):
        stops = [stop(name, stay_minutes=30, required=True) for name in ("A", "C", "B")]
        result = _plan_day_route("泉州", stops, end_time="11:00", fixed_order=True)
        self.assertEqual(result.status, "无法排下")
        self.assertEqual(result.removed, [])
        self.assertEqual(result.routes, [])

    def test_route_failure_is_not_presented_as_verified(self):
        result = _plan_day_route("泉州", [stop("B"), stop("A")])
        self.assertEqual(result.status, "待确认")
        self.assertEqual(result.routes, [])

    def test_no_empty_day_claimed_feasible(self):
        result = _plan_day_route("泉州", [stop("A", stay_minutes=90)],
                                 start_time="09:00", end_time="09:30")
        self.assertEqual(result.status, "无法排下")
        self.assertEqual(result.stops, [])

    def test_map_collects_verified_segments_only(self):
        valid = _plan_day_route("泉州", [stop("A"), stop("B")])
        results = [SimpleNamespace(output=json.dumps(valid.model_dump(), ensure_ascii=False)),
                   SimpleNamespace(output=json.dumps({"status": "待确认", "routes": [valid.routes[0].model_dump()]}, ensure_ascii=False))]
        self.assertEqual(len(_extract_routes(results)), 1)

    def test_unchecked_or_failed_day_is_labeled(self):
        reply = "## 第1天\nA → B"
        self.assertIn("尚未完成", _route_verification_note([], reply))
        invalid = SimpleNamespace(output=json.dumps({"status": "待确认", "routes": [],
                                                     "notices": ["路线查询失败"]}, ensure_ascii=False))
        self.assertIn("路线查询失败", _route_verification_note([invalid], reply))

    def test_rejects_model_invented_poi_or_wrong_name(self):
        invented = _plan_day_route("泉州", [DayStop(name="A", poi_id="invented")])
        wrong_name = _plan_day_route("泉州", [DayStop(name="别的景点", poi_id="id-A")])
        self.assertEqual(invented.status, "待确认")
        self.assertEqual(wrong_name.status, "待确认")
        self.assertEqual(invented.routes, [])

    def test_only_places_with_api_id_and_coordinates_are_registered(self):
        _verified_pois.get().clear()
        data = {"status": "1", "pois": [
            {"id": "id-A", "name": "A", "cityname": "泉州市", "location": COORDS["A"][0], "type": "景点"},
            {"id": "id-X", "name": "X", "cityname": "泉州市", "location": "", "type": "景点"},
        ]}
        with patch("travel_tools.AMAP_KEY", "test-key"), patch("travel_tools.requests.get") as request:
            request.return_value.json.return_value = data
            found = _search_poi("泉州", "景点", "风景名胜")
        self.assertEqual([p.poi_id for p in found], ["id-A"])
        self.assertEqual(_verified_pois.get()[("泉州", "id-A")].location, COORDS["A"][0])
        self.assertEqual(_plan_day_route("泉州", [stop("A")]).status, "可行")

    def test_verified_places_do_not_leak_to_next_chat(self):
        token = start_poi_verification()
        try:
            self.assertEqual(_plan_day_route("泉州", [stop("A")]).status, "待确认")
        finally:
            stop_poi_verification(token)

    def test_poi_result_is_visible_across_async_tool_threads(self):
        _verified_pois.get().clear()
        data = {"status": "1", "pois": [
            {"id": "id-A", "name": "A", "cityname": "泉州市", "location": COORDS["A"][0], "type": "景点"},
        ]}
        async def tool_sequence():
            with patch("travel_tools.AMAP_KEY", "test-key"), patch("travel_tools.requests.get") as request:
                request.return_value.json.return_value = data
                found = await asyncio.to_thread(_search_poi, "泉州", "景点", "风景名胜")
            planned = await asyncio.to_thread(_plan_day_route, "泉州", [stop("A")])
            return found, planned
        found, planned = asyncio.run(tool_sequence())
        self.assertEqual(found[0].poi_id, "id-A")
        self.assertEqual(planned.status, "可行")


if __name__ == "__main__":
    unittest.main()

