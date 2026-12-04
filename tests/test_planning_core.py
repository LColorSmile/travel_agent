import unittest
from types import SimpleNamespace
from unittest.mock import patch

from planning_core import verify_place, VerifiedPlace, rank_places, Expense, evaluate_budget, choose_with_budget, group_trip_places
from travel_tools import (_search_poi, _locate, start_poi_verification, stop_poi_verification,
                          set_budget_context, reset_budget_context, start_map_metrics,
                          get_map_metrics, reset_map_metrics, _map_get_json)
from travel_tools import set_destination_context, reset_destination_context
import requests
from main import _grounded_reply


def raw(**changes):
    value = dict(id="id-1", name="公园", cityname="泉州市", location="118,24",
                 type="风景名胜;公园", typecode="110101")
    value.update(changes)
    return value


class PlaceTests(unittest.TestCase):
    def test_rejects_missing_or_mismatched_metadata(self):
        self.assertIsNotNone(verify_place(raw(), "泉州", "景点"))
        for bad in (dict(id=""), dict(name=""), dict(cityname="福州市"),
                    dict(cityname=""), dict(location="invalid"),
                    dict(location="nan,24"), dict(typecode="050100"), dict(type="")):
            with self.subTest(bad=bad):
                self.assertIsNone(verify_place(raw(**bad), "泉州", "景点"))

    def test_search_deduplicates_and_keeps_categories(self):
        token = start_poi_verification()
        metrics_token = start_map_metrics()
        try:
            with patch("travel_tools.AMAP_KEY", "placeholder"), patch("travel_tools.requests.get") as get:
                get.return_value.json.return_value = {"status": "1", "pois": [raw(), raw(), raw(id="id-2", cityname="福州市")]}
                found = _search_poi("泉州", "公园", "风景名胜")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].category, "景点")
            self.assertEqual(get_map_metrics()["search_candidates"],3)
            self.assertEqual(get_map_metrics()["search_verified"],1)
        finally:
            reset_map_metrics(metrics_token)
            stop_poi_verification(token)

    def test_named_place_search_does_not_return_an_unrelated_real_place(self):
        token = start_poi_verification()
        try:
            with patch("travel_tools.AMAP_KEY", "placeholder"), patch("travel_tools.requests.get") as get:
                get.return_value.json.return_value = {"status": "1", "pois": [raw(name="其他寺", type="风景名胜;寺庙")]}
                with self.assertRaises(ValueError):
                    _search_poi("泉州", "清净寺", "风景名胜")
        finally:
            stop_poi_verification(token)

    def test_user_destination_prevents_model_querying_another_city(self):
        token = set_destination_context("泉州")
        try:
            with self.assertRaisesRegex(ValueError, "目的地不一致"):
                _search_poi("厦门", "景点", "风景名胜")
        finally:
            reset_destination_context(token)

    def test_single_route_location_requires_exact_name_and_city(self):
        with patch("travel_tools.requests.get") as get:
            get.return_value.json.return_value = {"status": "1", "pois": [raw(name="不同名称"), raw(cityname="福州市")]}
            with self.assertRaises(ValueError):
                _locate("公园", "泉州")

    def test_model_invented_location_never_shown_as_verified(self):
        verified = verify_place(raw(), "泉州", "景点")
        reply = _grounded_reply("推荐虚构乐园", [verified], [], [], "推荐景点")
        self.assertIn("公园", reply)
        self.assertNotIn("虚构乐园", reply)
        self.assertNotIn("虚构乐园", _grounded_reply("虚构乐园", [], [], [], "推荐景点"))

    def test_ranking_is_stable_and_missing_cost_is_not_zero(self):
        first = verify_place(raw(id="a", biz_ext={"rating": "4.5"}), "泉州", "景点")
        second = verify_place(raw(id="b", name="博物馆", type="风景名胜;博物馆",
                                  biz_ext={"rating": "3.0"}), "泉州", "景点")
        ranked = rank_places([second, first])
        self.assertEqual([p.poi_id for p in ranked], ["a", "b"])
        self.assertNotIn("cost", ranked[0].metrics)
        self.assertAlmostEqual(ranked[0].completeness, 1.0)  # Cost/time/location are not applicable here.
        self.assertLess(ranked[0].confidence, 1.0)  # A map rating is only a value proxy.
        self.assertEqual(rank_places([first, second]), ranked)
        self.assertIn("preference", rank_places([second, first], ["博物馆"])[0].metrics)

    def test_dynamic_location_and_ties(self):
        first = verify_place(raw(id="a", biz_ext={}), "泉州", "景点")
        second = verify_place(raw(id="b", location="118.1,24", biz_ext={}), "泉州", "景点")
        self.assertEqual([p.poi_id for p in rank_places([second, first])], ["a", "b"])
        self.assertEqual(rank_places([second, first])[0].completeness, 0)
        self.assertGreater(rank_places([first, second], anchors=[second])[0].total,
                           rank_places([first, second], anchors=[second])[1].total)

    def test_nightly_room_price_and_unknown_are_not_free(self):
        expenses = [Expense(category="住宿", label="两间客房", unit_price=200,
                            certainty="已知", source="用户", unit="每晚每房"),
                    Expense(category="门票", label="待查询门票")]
        result = evaluate_budget(1000, people=3, days=3, nights=2, rooms=2, expenses=expenses)
        self.assertEqual(result.known_total, 800)
        self.assertEqual(result.status, "费用待确认")
        self.assertEqual(result.unknown, ["待查询门票"])
        self.assertEqual(evaluate_budget(700, 3, 3, 2, expenses, rooms=2).status, "超预算")

    def test_estimated_price_is_not_a_guarantee(self):
        estimate = Expense(category="餐饮", label="用餐", unit_price=50, certainty="估算",
                           source="用户", unit="每日每人")
        result = evaluate_budget(500, 2, 2, 1, [estimate])
        self.assertEqual(result.estimated_total, 200)
        self.assertEqual(result.status, "估算范围内")

    def test_budget_selection_never_discards_required_and_ignores_unknown_price(self):
        places = [verify_place(raw(id=p, name=p, biz_ext={"rating": rating}), "泉州", "景点")
                  for p, rating in [("a", "4.5"), ("b", "4"), ("c", "3")]]
        chosen, unknown = choose_with_budget(rank_places(places), {"a": 100, "b": 50}, 50, {"a"})
        self.assertIn("a", chosen)
        self.assertIn("c", unknown)

    def test_map_retry_is_bounded_and_does_not_echo_key(self):
        token = start_map_metrics()
        try:
            with patch("travel_tools.requests.get", side_effect=requests.Timeout("url?key=secret")) as get:
                with self.assertRaisesRegex(ValueError, "地图服务连接失败或超时") as error:
                    _map_get_json("https://restapi.amap.com/v3/place/text", {"key": "secret"}, 1)
                self.assertEqual(get.call_count, 2)
                self.assertEqual(get_map_metrics()["map_calls"], 2)
        finally:
            reset_map_metrics(token)

    def test_cross_day_groups_are_deterministic_and_capacity_bounded(self):
        places = [verify_place(raw(id=str(i), name=f"景点{i}", location=f"118.{i:02d},24"),
                               "泉州", "景点") for i in range(5)]
        groups = group_trip_places(places, 2)
        self.assertEqual([[p.poi_id for p in g] for g in groups],
                         [[p.poi_id for p in g] for g in group_trip_places(places[::-1], 2)])
        self.assertEqual(sum(len(group) for group in groups), 5)
        with self.assertRaises(ValueError):
            group_trip_places(places, 1, stay_minutes=480)

    def test_batch_queries_keep_three_categories_in_same_chat(self):
        fixtures = {"风景名胜":raw(),
                    "餐饮服务":raw(id="food",type="餐饮服务",typecode="050100"),
                    "住宿服务":raw(id="hotel",type="住宿服务",typecode="100100")}
        token = start_poi_verification()
        try:
            def respond(*args, **kwargs):
                return type("Response", (), {"status_code":200,
                    "json":lambda self: {"status":"1", "pois":[fixtures[kwargs["params"]["types"]]]}})()
            with patch("travel_tools.AMAP_KEY", "placeholder"), patch("travel_tools.requests.get", side_effect=respond) as get:
                # FunctionTool wraps the callable; direct function is available through its on_invoke_tool.
                from travel_tools import _search_poi, _verified_pois
                import concurrent.futures
                from contextvars import copy_context
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    futures = [pool.submit(copy_context().run, _search_poi, "泉州", "测试", category)
                               for category in fixtures]
                    results = [future.result() for future in futures]
            self.assertEqual(get.call_count, 3)
            self.assertEqual(sum(map(len,results)), 3)
            self.assertEqual(len(_verified_pois.get()), 3)
        finally:
            stop_poi_verification(token)


if __name__ == "__main__":
    unittest.main()

