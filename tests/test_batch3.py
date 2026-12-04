"""Third batch regression cases: all POIs and travel times are synthetic."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from batch2_fixture import BY_ID, PLACES, RAW, route
from place_quality import site_profile
from planning_core import VerifiedPlace
from planning_task import PlanningTask, start_task, stop_task
from trip_needs import (choose_landmark, matches_named_landmark, needs_more_candidates,
                        normalize_needs, run_base_search)
from trip_selection import plan_quality, select_day
from travel_tools import (_search_poi, _verified_pois, start_poi_verification,
                          stop_poi_verification)


class SearchAndIdentityTests(unittest.TestCase):
    def test_one_additional_stop_is_two_with_a_required_landmark(self):
        message="泉州一日游，必须去泉州大开元寺，再安排一个景点，09:00至18:00。"
        self.assertEqual(normalize_needs(message,"泉州").desired_stops,2)
        self.assertEqual(normalize_needs(message,"泉州",desired_stops=1).desired_stops,1)

    def test_square_only_pool_needs_more_types_even_with_enough_places(self):
        need=normalize_needs("泉州两站一日游", "泉州")
        squares=[BY_ID["poi-old"].model_copy(update={"poi_id":f"s{i}",
                 "name":f"人民广场{i}","type":"风景名胜;公园广场;人民广场"}) for i in range(5)]
        self.assertTrue(needs_more_candidates(need,squares,3))
        self.assertFalse(needs_more_candidates(need,[*squares,BY_ID["poi-old"],BY_ID["poi-river"]],3))

    def test_targeted_search_follows_low_diversity_without_extra_call_when_sufficient(self):
        from trip_needs import run_targeted_search
        need=normalize_needs("泉州两站一日游", "泉州")
        task=PlanningTask(1,max_search_calls=3,max_map_calls=8,route_reserve=3)
        calls=[]
        def search(city,word,category,**kwargs):
            calls.append(word)
            task.claim_query((city,word,category,10,1))
        with patch("trip_needs.needs_more_candidates",return_value=True):
            run_targeted_search(need,search,lambda:[],task)
        self.assertEqual(calls,["博物馆"])
        task.search_calls=task.max_search_calls
        run_targeted_search(need,search,lambda:[],task)
        self.assertEqual(len(calls),1)
        self.assertIn("SEARCH_LIMIT_REACHED",[r["code"] for r in task.diagnostics["termination"]])

    def test_paged_duplicate_does_not_become_another_candidate(self):
        from travel_tools import _map_get_json
        task=PlanningTask(1,max_search_calls=2,max_map_calls=5,route_reserve=1)
        token=start_task(task)
        point=start_poi_verification()
        self.addCleanup(stop_task,token)
        self.addCleanup(stop_poi_verification,point)
        def response(url,params,timeout):
            task.reserve("map")
            return {"status":"1","count":"2","pois":[RAW[0]]}
        with patch("travel_tools.AMAP_KEY","offline-key"),patch("travel_tools._map_get_json",side_effect=response):
            self.assertEqual(len(_search_poi("泉州","遗址","风景名胜",limit=1,page=1)),1)
            self.assertEqual(_search_poi("泉州","遗址","风景名胜",limit=1,page=2),[])
            self.assertEqual(task.diagnostics["search"][-1]["duplicate_count"],1)
            self.assertEqual(task.diagnostics["search"][-1]["valid_travel_stops"],1)
            self.assertEqual(task.diagnostics["search"][-1]["site_types"],{"history":1})
            self.assertEqual(task.map_calls,2)
            with self.assertRaises(ValueError):
                _search_poi("泉州","新词","风景名胜",limit=1,page=1)
            self.assertEqual(task.map_calls,2)

    def test_named_landmark_on_second_page_is_confirmed_without_substitute(self):
        need=normalize_needs("泉州一日游，先去开元寺，再去西街。","泉州")
        task=PlanningTask(1,max_search_calls=3,max_map_calls=8,route_reserve=2)
        found=[BY_ID["poi-old"].model_copy(update={"name":"泉州大开元寺"})]
        target=BY_ID["poi-old"].model_copy(update={"name":"泉州西街","poi_id":"verified-street"})
        def search(city,keyword,category,**kwargs):
            page=kwargs.get("page",1)
            task.claim_query((city,keyword,category,10,page))
            task.record("search",{"keywords":keyword,"page":page,"raw_count":10})
            if keyword=="西街" and page==2:
                found.append(target)
        run_base_search(need,search,lambda *args:None,lambda:found,task)
        self.assertIn("verified-street",[p.poi_id for p in found])
        self.assertIn(2,[row["page"] for row in task.search_history])

    def test_landmark_alias_district_and_shop_guard(self):
        p=BY_ID["poi-old"].model_copy(update={"name":"泉州大开元寺", "aliases":("开元寺",),
                                        "district":"鲤城区"})
        q=BY_ID["poi-river"].model_copy(update={"name":"开元寺", "district":"丰泽区"})
        shop=SimpleNamespace(name="泉州文创（西街总店）",category="餐厅",aliases=())
        self.assertFalse(matches_named_landmark(shop,"西街","泉州"))
        self.assertTrue(matches_named_landmark(p,"开元寺","泉州"))
        self.assertEqual(choose_landmark([p,q],"开元寺","泉州")[1],"AMBIGUOUS_LANDMARK")
        self.assertEqual(choose_landmark([p,q],"开元寺","泉州","去鲤城区开元寺")[0],p)
        self.assertEqual(choose_landmark([p,q.model_copy(update={"name":"永春开元寺","aliases":()})],
                                         "开元寺","泉州")[0],p)

    def test_facility_cannot_stand_in_for_landmark(self):
        facility=BY_ID["poi-old"].model_copy(update={"name":"泉州西街售票处",
                    "type":"风景名胜;景区设施;售票处"})
        self.assertEqual(site_profile(facility)["kind"],"facility")
        self.assertIsNone(choose_landmark([facility],"西街","泉州")[0])


class ExperienceAndSelectionTests(unittest.TestCase):
    def test_independent_city_holdout_is_not_a_name_whitelist(self):
        need=normalize_needs("福州两站一日游","福州")
        common=dict(city="福州市",location="119.3,26.1",category="景点",rating=4.5,
                    typecode="110000")
        square=VerifiedPlace(poi_id="hold-square",name="东湖广场",
                             type="风景名胜;公园广场;人民广场",**common)
        museum=VerifiedPlace(poi_id="hold-museum",name="城市博物馆",
                             type="风景名胜;博物馆",**common)
        for p in (square,museum):
            self.assertEqual(p.category,"景点")
        day=lambda p:{"stops":[{"poi_id":p.poi_id,"stay_minutes":90}],"routes":[]}
        self.assertLess(plan_quality(day(square),need,{square.poi_id:square})["total"],
                        plan_quality(day(museum),need,{museum.poi_id:museum})["total"])

    def test_complete_two_stops_outweigh_higher_single_stop_quality(self):
        task=PlanningTask(1)
        task.needs=normalize_needs("泉州两站一日游","泉州")
        one={"scheduled_poi_ids":["a"],"attraction_count":1,
             "stops":[{"poi_id":"a"}],"quality":{"total":.9}}
        two={"scheduled_poi_ids":["a","b"],"attraction_count":2,
             "stops":[{"poi_id":"a"},{"poi_id":"b"}],"quality":{"total":.55}}
        self.assertTrue(task._prefer(two,one))
        self.assertFalse(task._prefer(one,two))

    def test_two_squares_lower_than_complementary_museum(self):
        need=normalize_needs("泉州两站一日游","泉州")
        square=BY_ID["poi-old"].model_copy(update={"name":"广场甲", "type":"风景名胜;公园广场;人民广场", "rating":4.5})
        square2=BY_ID["poi-river"].model_copy(update={"name":"广场乙", "type":"风景名胜;公园广场;人民广场", "rating":4.5})
        museum=BY_ID["poi-museum"].model_copy(update={"type":"风景名胜;博物馆", "rating":4.5})
        def sample(second):
            return plan_quality({"stops":[{"poi_id":square.poi_id,"stay_minutes":90},
                                           {"poi_id":second.poi_id,"stay_minutes":90}],
                                 "routes":[{"duration_seconds":600}]},need,
                                {square.poi_id:square,second.poi_id:second})
        self.assertLess(sample(square2)["total"],sample(museum)["total"])
        self.assertIn("square",sample(square2)["site_types"])
        self.assertIn("legacy_total",sample(square2))

    def test_long_walk_warns_but_explicit_hike_remains_feasible(self):
        place_a,place_b=BY_ID["poi-old"],BY_ID["poi-museum"]
        day={"stops":[{"poi_id":place_a.poi_id,"stay_minutes":90},
                      {"poi_id":place_b.poi_id,"stay_minutes":90}],
             "routes":[{"duration_seconds":45*60}]}
        usual=plan_quality(day,normalize_needs("泉州轻松两站一日游","泉州"),BY_ID)
        hike=plan_quality(day,normalize_needs("泉州徒步两站一日游","泉州"),BY_ID)
        self.assertTrue(usual["experience_warnings"])
        self.assertFalse(hike["experience_warnings"])
        self.assertLess(usual["total"],hike["total"])

    def test_facility_not_default_stop_but_requested_child_retained(self):
        need=normalize_needs("泉州两站09:00至13:00","泉州",required_ids=["poi-old"])
        task=PlanningTask(1,max_map_calls=18)
        task.needs=need
        token=start_task(task)
        point=start_poi_verification()
        self.addCleanup(stop_task,token)
        self.addCleanup(stop_poi_verification,point)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        with patch("travel_tools._plan_route",side_effect=route):
            found=select_day(need,PLACES,task)
        self.assertNotIn("poi-child",found.chosen["scheduled_poi_ids"])
        self.assertIn("NOT_INDEPENDENT_STOP",task.diagnostics["rejected"].get("poi-child",[]))
        self.assertTrue(task.diagnostics["combinations"])

    def test_landmark_with_parent_can_still_be_real_tourism_stop(self):
        temple=BY_ID["poi-old"].model_copy(update={"name":"泉州大开元寺", "type":"风景名胜;名胜古迹;寺庙",
                                             "parent_poi_id":"parent-city"})
        self.assertEqual(site_profile(temple)["kind"],"history")
        self.assertTrue(matches_named_landmark(temple,"开元寺","泉州"))

    def test_failed_combinations_have_distinct_recorded_codes(self):
        need=normalize_needs("泉州09:00至10:40两站行程","泉州",required_ids=["poi-old"])
        task=PlanningTask(1,max_map_calls=10)
        task.needs=need
        token=start_task(task)
        point=start_poi_verification()
        self.addCleanup(stop_task,token)
        self.addCleanup(stop_poi_verification,point)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        with patch("travel_tools._plan_route",side_effect=route):
            selection=select_day(need,PLACES,task)
        self.assertEqual(selection.chosen["completion_status"],"部分完成")
        self.assertIn("TIME_WINDOW_EXCEEDED",[event.get("code") for event in task.diagnostics["termination"]])
        self.assertLessEqual(task.route_checks,6)

    def test_impossible_easy_window_is_reported_before_wasting_routes(self):
        need=normalize_needs("泉州轻松一日游，09:00至13:00安排两站","泉州")
        task=PlanningTask(1,max_map_calls=10)
        task.needs=need
        token=start_task(task)
        point=start_poi_verification()
        self.addCleanup(stop_task,token)
        self.addCleanup(stop_poi_verification,point)
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        with patch("travel_tools._plan_route",side_effect=AssertionError("no segment should be requested")):
            result=select_day(need,PLACES,task)
        self.assertEqual(result.chosen["completion_status"],"部分完成")
        self.assertEqual(task.route_checks,1)
        self.assertEqual(task.diagnostics["termination"][0]["code"],"TIME_WINDOW_EXCEEDED")


if __name__=="__main__":
    unittest.main()

