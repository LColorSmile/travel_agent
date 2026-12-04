"""All places and directed travel times here are synthetic, never live map data."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from batch2_fixture import PLACES, RAW, BY_ID, route
from main import ChatRequest, chat
from planning_core import rank_places
from planning_task import PlanningTask, start_task, stop_task
from planning_output import render_reply, selected_routes
from preference_tags import dominant_theme, normalize_interests, same_site, tag_evidence
from trip_needs import (normalize_needs, base_search_strategy, needs_more_candidates,
                        resolve_fixed_order, matches_named_landmark)
from trip_selection import plan_quality, select_day
from travel_tools import (_verified_pois, start_poi_verification,
                          stop_poi_verification, DayStop, _plan_day_route)


class DemandAndScoreTests(unittest.TestCase):
    def test_ordered_names_are_searched_then_bound_to_verified_ids(self):
        message="泉州一日游，先去古城遗址，再去城市博物馆，安排两站。"
        needs=normalize_needs(message,"泉州")
        self.assertEqual(needs.required_names,("古城遗址","城市博物馆"))
        self.assertEqual([row[0] for row in base_search_strategy(needs)[:2]],
                         ["古城遗址","城市博物馆"])
        bound=resolve_fixed_order(needs,message,PLACES)
        self.assertEqual(bound.fixed_ids,("poi-old","poi-museum"))

    def test_venue_with_landmark_in_shop_name_is_not_requested_landmark(self):
        shop=SimpleNamespace(name="泉州文创(西街总店)")
        landmark=SimpleNamespace(name="泉州西街")
        self.assertFalse(matches_named_landmark(shop,"西街","泉州"))
        self.assertTrue(matches_named_landmark(landmark,"西街","泉州"))

    def test_same_needs_same_neutral_search(self):
        a=normalize_needs("泉州一日游，两站步行","泉州")
        b=normalize_needs("泉州一日游，两站步行","泉州")
        self.assertEqual(a,b)
        self.assertEqual(base_search_strategy(a),base_search_strategy(b))
        self.assertEqual([keyword for keyword,_ in base_search_strategy(a)[:2]],["景点","公园"])
        self.assertTrue(all(kind=="风景名胜" for _,kind in base_search_strategy(a)))

    def test_interests_exclusions_and_transport_are_separate(self):
        needs=normalize_needs("喜欢自然风光、历史文化，不喜欢亲子，少走路，预算100元",
                              "泉州",interests=["自然风光","历史文化"],
                              excludes=["亲子"],budget_yuan=100)
        self.assertEqual(set(needs.interests),{"自然风光","历史文化"})
        self.assertEqual(needs.excludes,("亲子",))
        self.assertNotIn("少走路",needs.interests)
        self.assertNotIn("预算",needs.interests)
        self.assertEqual(needs.budget_yuan,100)
        self.assertEqual(normalize_interests("",["减少步行"]), ((),(),()))

    def test_nature_history_evidence_and_unknown_preference(self):
        nature={p.poi_id:p for p in rank_places(PLACES,["自然风光"])}
        history={p.poi_id:p for p in rank_places(PLACES,["历史文化"])}
        self.assertEqual(nature["poi-far"].metrics["preference"],1.)
        self.assertEqual(history["poi-museum"].metrics["preference"],1.)
        self.assertIn("高德类别",nature["poi-far"].tag_evidence["自然风光"])
        self.assertNotIn("preference",rank_places([BY_ID["poi-unrated"]],["小众摄影"])[0].metrics)

    def test_high_rating_missing_metadata_is_not_automatically_first(self):
        scored=rank_places(PLACES,["自然风光"])
        self.assertEqual(scored[0].poi_id,"poi-far")
        unknown=next(s for s in scored if s.poi_id=="poi-unrated")
        self.assertIsNone(unknown.metrics.get("preference"))
        self.assertLess(unknown.confidence,.5)
        self.assertLess(unknown.total,unknown.raw_total)
        no_penalty=rank_places([BY_ID["poi-unrated"]],["自然风光"],confidence_lambda=0)[0]
        self.assertGreater(no_penalty.total,unknown.total)

    def test_parent_child_requires_provenance_not_only_closeness(self):
        self.assertTrue(same_site(BY_ID["poi-old"],BY_ID["poi-child"]))
        self.assertFalse(same_site(BY_ID["poi-old"],BY_ID["poi-river"]))
        self.assertNotEqual(dominant_theme(BY_ID["poi-old"]),
                            dominant_theme(BY_ID["poi-river"]))

    def test_neutral_diversity_and_single_theme(self):
        a=normalize_needs("泉州一日游","泉州")
        b=normalize_needs("泉州自然风光一日游","泉州")
        self.assertTrue(needs_more_candidates(a,[BY_ID["poi-old"]],1))
        self.assertEqual(b.interests,("自然风光",))
        self.assertEqual([q[0] for q in base_search_strategy(b)],["自然风景","公园"])


class CombinationTests(unittest.TestCase):
    def setUp(self):
        self.needs=normalize_needs("泉州09:00至13:00两站步行行程","泉州",
                                   required_ids=["poi-old"])
        self.task=PlanningTask(1,max_map_calls=20)
        self.task.needs=self.needs
        self.task.ticket_available=None
        token=start_task(self.task)
        place_token=start_poi_verification()
        self.addCleanup(stop_task,token)
        self.addCleanup(stop_poi_verification,place_token)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        def simulated(*args,**kwargs):
            self.task.reserve("map")
            return route(*args,**kwargs)
        self.fake=patch("travel_tools._plan_route",side_effect=simulated)
        self.mock_route=self.fake.start()
        self.addCleanup(self.fake.stop)

    def test_python_chooses_better_than_model_initial_two_stops(self):
        initial=_plan_day_route("泉州",[
            DayStop(name=BY_ID[key].name,poi_id=key,stay_minutes=90,
                    required=(key=="poi-old")) for key in ("poi-old","poi-far")],
            end_time="13:00",max_extra_calls=0)
        self.assertEqual(len(initial.stops),1)
        decision=select_day(self.needs,PLACES,self.task,message="古城遗址必去")
        self.assertEqual(decision.reason,"完成")
        self.assertEqual(len(self.task.selected[1]["stops"]),2)
        self.assertIn("poi-old",self.task.selected[1]["scheduled_poi_ids"])
        self.assertEqual(self.task.selected[1]["completion_status"],"完成")
        self.assertLessEqual(self.task.route_checks,6)

    def test_next_candidate_after_unusable_first(self):
        def fail_one(*args,**kwargs):
            self.task.reserve("map")
            if {args[0],args[1]}=={"古城遗址","滨江公园"}:
                raise ValueError("模拟该路段无法使用")
            return route(*args,**kwargs)
        self.fake.stop()
        self.fake=patch("travel_tools._plan_route",side_effect=fail_one)
        self.mock_route=self.fake.start()
        found=select_day(self.needs,PLACES,self.task,message="古城遗址必去")
        self.assertIsNotNone(found.chosen)
        self.assertGreaterEqual(len(found.tried),2)
        self.assertEqual(len(found.chosen["stops"]),2)
        self.assertNotIn("poi-river",found.chosen["scheduled_poi_ids"])

    def test_required_and_fixed_order_survive(self):
        self.needs=normalize_needs("泉州09:00至18:00三站行程","泉州",
                                   fixed_ids=["poi-old","poi-museum"],desired_stops=3)
        self.task.needs=self.needs
        result=select_day(self.needs,PLACES,self.task)
        self.assertTrue(result.chosen)
        ids=result.chosen["scheduled_poi_ids"]
        self.assertLess(ids.index("poi-old"),ids.index("poi-museum"))
        self.assertTrue({"poi-old","poi-museum"}<=set(ids))

    def test_price_missing_is_not_zero_and_known_cost_filters(self):
        self.needs=normalize_needs("泉州两站09:00至13:00","泉州",
                                   required_ids=["poi-old"],budget_yuan=30)
        self.task.needs=self.needs
        self.task.ticket_available=30
        self.task.ticket_prices={"poi-far":60}
        result=select_day(self.needs,PLACES,self.task,
                          {"poi-far":60},30)
        self.assertTrue(result.chosen)
        self.assertNotIn("poi-far",result.chosen["scheduled_poi_ids"])
        self.assertIn("古城遗址",result.chosen["quality"]["unknown_prices"])

    def test_partial_when_two_stops_cannot_fit(self):
        self.needs=normalize_needs("泉州09:00至10:40两站行程","泉州",
                                   required_ids=["poi-old"])
        self.task.needs=self.needs
        result=select_day(self.needs,PLACES,self.task)
        self.assertTrue(result.chosen)
        self.assertEqual(result.chosen["completion_status"],"部分完成")
        self.assertIn("1/2",result.reason)
        reply=render_reply(PLACES,[],selected_routes([],self.task),"泉州两站",1,self.task)
        self.assertIn("部分完成",reply)

    def test_fewer_quality_stops_can_beat_more_bad_stops(self):
        two={"stops":[{"poi_id":"poi-old","stay_minutes":90},
                       {"poi_id":"poi-museum","stay_minutes":90}],
             "routes":[{"duration_seconds":600}]}
        three={"stops":[{"poi_id":"poi-far","stay_minutes":90},
                         {"poi_id":"poi-river","stay_minutes":90},
                         {"poi_id":"poi-unrated","stay_minutes":90}],
               "routes":[{"duration_seconds":9000},{"duration_seconds":9000}]}
        self.assertGreater(plan_quality(two,self.needs,BY_ID)["total"],
                           plan_quality(three,self.needs,BY_ID)["total"])

    def test_explicit_child_remains_selectable(self):
        self.needs=normalize_needs("泉州09:00至14:00两站行程","泉州",
                                   required_ids=["poi-child"])
        self.task.needs=self.needs
        result=select_day(self.needs,PLACES,self.task)
        self.assertTrue(result.chosen)
        self.assertIn("poi-child",result.chosen["scheduled_poi_ids"])

    def test_map_cap_preserves_partial_valid_result(self):
        self.task.max_map_calls=1
        def unavailable(*args,**kwargs):
            self.task.reserve("map")
            raise ValueError("模拟有向路线不可用")
        self.fake.stop()
        self.fake=patch("travel_tools._plan_route",side_effect=unavailable)
        self.fake.start()
        result=select_day(self.needs,PLACES,self.task)
        self.assertTrue(result.chosen)
        self.assertEqual(result.chosen["completion_status"],"部分完成")
        self.assertEqual(self.task.map_calls,1)


class MainFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_standard_trip_uses_backend_without_model_selection(self):
        def respond(url,*args,**kwargs):
            keyword=kwargs["params"]["keywords"]
            chosen=(RAW[:5] if keyword=="景点" else RAW[1:5])
            return SimpleNamespace(status_code=200,json=lambda:{"status":"1","pois":chosen})
        with tempfile.TemporaryDirectory() as folder:
            with patch("main.SESSIONS_FILE",os.path.join(folder,"sessions.json")), \
                 patch("travel_tools.AMAP_KEY","synthetic-test-key"), \
                 patch("travel_tools.requests.get",side_effect=respond) as http, \
                 patch("travel_tools._plan_route",side_effect=route), \
                 patch("main.Runner.run",side_effect=AssertionError("后端已有完整方案，模型不应决定是否规划")):
                result=await chat(ChatRequest(
                    message="目的地：泉州；请规划09:00至13:00两站步行行程。",
                    destination="泉州",days=1,must_visit_poi_ids=[]))
        self.assertEqual(result["metrics"]["model_calls"],0)
        self.assertEqual(result["days"][0]["completion_status"],"完成")
        self.assertEqual(len(result["days"][0]["stops"]),2)
        self.assertGreater(result["metrics"]["map_calls"],0)
        self.assertEqual(http.call_count,result["metrics"]["map_calls"])
        self.assertEqual(len(result["routes"]),1)

