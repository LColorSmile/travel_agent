"""Offline regressions for the independent review. No API keys or real sessions."""
import os
from contextlib import ExitStack
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
import main
from batch2_fixture import PLACES, BY_ID, route
from travel_tools import _verified_pois
from trip_needs import normalize_needs, resolve_fixed_order, needs_more_candidates
from trip_selection import plan_quality
from place_quality import site_profile


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        folder=stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(main,"SESSIONS_FILE",os.path.join(folder,"sessions.json")))
        self.points=PLACES
        def search(*args, **kwargs):
            _verified_pois.get().update({("泉州",p.poi_id):p for p in self.points})
            return []
        self.search=stack.enter_context(patch.object(main,"_search_poi",side_effect=search))
        stack.enter_context(patch.object(main,"lookup_poi_id",return_value=None))
        self.route=stack.enter_context(patch("travel_tools._plan_route",side_effect=route))
        self.model=stack.enter_context(patch.object(main.Runner,"run",return_value=SimpleNamespace(
            new_items=[],raw_responses=[],final_output="无依据的方案")))
        self.sid=""

    async def send(self,message,**params):
        result=await main.chat(main.ChatRequest(message=message,session_id=self.sid,**params))
        self.sid=result["session_id"]
        self.assertLessEqual(result["metrics"]["map_calls"],30)
        self.assertLessEqual(result["metrics"]["route_checks"],6)
        return result

    async def initial(self,extra="",**params):
        r=await self.send("去泉州旅游两天，每天两站，09:00到18:00"+extra,**params)
        self.assertEqual(r["metrics"]["trip_quality"]["completion_ratio"],1.)
        return r

    async def test_missing_street_cannot_be_filled_by_other_places(self):
        self.points=PLACES+[BY_ID["poi-old"].model_copy(update={"name":"泉州大开元寺","poi_id":"temple"})]
        for phrase in ("先开元寺，再西街","先去开元寺，再去西街","先开元寺再去西街","先到开元寺，然后去西街"):
            with self.subTest(phrase=phrase):
                r=await self.send("泉州一日游，"+phrase+"，安排两站")
                self.assertEqual(r["days"],[])
                self.assertFalse(r["routes"])
                self.assertIn("西街",r["reply"])
                self.assertEqual(r["metrics"]["trip_quality"]["completion_ratio"],0)
                self.assertIn("未完成",r["reply"])
        self.route.assert_not_called()

    async def test_reversed_order_even_if_slower(self):
        r=await self.send("泉州一日游，先城市博物馆，再古城遗址，安排两站")
        self.assertEqual(r["days"][0]["scheduled_poi_ids"],["poi-museum","poi-old"])
        self.assertEqual(r["routes"][0]["origin"],"城市博物馆")

    async def test_order_day_two(self):
        r=await self.send("泉州两日游，每天两站，第2天先古城遗址，再城市博物馆")
        self.assertEqual(r["days"][-1]["day_id"],2)
        self.assertEqual(r["days"][-1]["scheduled_poi_ids"],["poi-old","poi-museum"])
        self.assertEqual(len(r["days"]),2)

    async def test_incomplete_order_needs_clarification(self):
        for msg in ("泉州一日游，先开元寺，再","先开元寺，再西街"):
            with self.assertRaises(HTTPException) as exc:
                await self.send(msg)
            self.assertEqual(exc.exception.status_code,422)
        self.search.assert_not_called()

    async def test_empty_results_revalidate_before_reuse(self):
        old=await self.initial()
        self.points=[]
        r=await self.send("调整第2天，10:00到11:00")
        self.assertEqual([d["day_id"] for d in r["days"]],[1])
        self.assertEqual(r["days"][0]["source_plan_id"],old["plan_id"])
        self.assertEqual(r["routes"],old["days"][0]["routes"])
        self.assertEqual(r["metrics"]["trip_quality"]["completion_ratio"],.5)
        self.assertIn("第 2 天：未完成",r["reply"])

    async def test_exception_before_search_cannot_reactivate_old_day(self):
        await self.initial()
        with patch.object(main,"run_base_search",side_effect=TimeoutError()):
            r=await self.send("调整第2天，10:00到11:00")
        self.assertEqual([d["day_id"] for d in r["days"]],[1])
        self.assertIn(r["days"][0]["stops"][0]["name"],r["reply"])

    async def test_short_hours_only_change_requested_day(self):
        before=await self.initial()
        r=await self.send("调整第2天，10:00到12:00")
        self.assertEqual(r["days"][0]["source_plan_id"],before["plan_id"])
        second=r["days"][1]
        self.assertNotIn("source_plan_id",second)
        self.assertEqual(second["completion_status"],"部分完成")
        self.assertTrue(all("10:00"<=s["arrival"]<s["departure"]<="12:00" for s in second["stops"]))

    async def test_mode_persists_across_turns_and_all_days_reset(self):
        before=await self.initial("，自驾")
        r=await self.send("调整第2天的路线，改成步行")
        self.assertEqual([d["mode"] for d in r["days"]],["driving","walking"])
        self.assertEqual(r["days"][0]["source_plan_id"],before["plan_id"])
        self.assertTrue(any(c.args[3]=="walking" for c in self.route.call_args_list))
        r=await self.send("调整第1天，预算500元")
        self.assertEqual([d["mode"] for d in r["days"]],["driving","walking"])
        r=await self.send("全程改为公交")
        self.assertEqual([d["mode"] for d in r["days"]],["transit","transit"])

    async def test_latest_date_and_explicit_precedence(self):
        await self.initial("，2027年1月1日出发")
        r=await self.send("调整行程，改成2027年2月1日出发")
        self.assertEqual([d["travel_date"] for d in r["days"]],["2027-02-01","2027-02-02"])
        r=await self.send("改成2027年3月1日出发，改成步行",start_date="2027-04-01",transport_mode="driving")
        self.assertEqual(r["days"][0]["travel_date"],"2027-04-01")
        self.assertTrue(all(d["mode"]=="driving" for d in r["days"]))

    async def test_duration_and_counts(self):
        await self.initial()
        r=await self.send("行程改成三天，每天一站")
        self.assertEqual(len(r["days"]),3)
        self.assertEqual(r["metrics"]["diagnostics"]["final"]["requested_stops"],3)
        r=await self.send("调整第2天，改成两站")
        self.assertEqual(r["metrics"]["diagnostics"]["final"]["requested_stops"],4)
        r=await self.send("调整为一天")
        self.assertEqual(len(r["days"]),1)

    async def test_historical_dict_types_and_expenses(self):
        await self.initial(budget_yuan=500,
            expenses=[dict(category="餐饮",label="午餐",unit_price=80,certainty="已知",source="用户")],
            day_must_visit_poi_ids={2:["poi-museum"]})
        r=await self.send("调整第2天，改成步行")
        self.assertEqual(r["budget"]["known_total"],80)
        self.assertIn("poi-museum",r["days"][1]["scheduled_poi_ids"])

    async def test_date_validation_does_not_save_invalid_message(self):
        await self.initial()
        count=len(main._db_load()[self.sid]["messages"])
        for msg in ("调整第3天的路线","改成2027年2月29日出发"):
            with self.assertRaises(HTTPException):
                await self.send(msg)
        self.assertEqual(len(main._db_load()[self.sid]["messages"]),count)

    async def test_budget_change_without_search(self):
        await self.initial(budget_yuan=600,ticket_prices_yuan={p.poi_id:100 for p in PLACES})
        self.points=[]
        r=await self.send("调整预算为100元")
        self.assertFalse(r["days"])
        self.assertFalse(r["routes"])
        self.assertEqual(r["budget"]["known_total"],0)

    async def test_standalone_model_route_cannot_fill_missing_order(self):
        fake=dict(origin="错误起点",destination="错误终点",mode="步行",distance="1公里",duration="5分钟")
        self.model.return_value=SimpleNamespace(new_items=[SimpleNamespace(output=fake)],raw_responses=[])
        r=await self.send("泉州一日游，先开元寺，再西街")
        self.assertEqual(r["routes"],[])
        self.assertNotIn("错误起点",r["reply"])

    async def test_no_results_with_real_candidates_before_time_change(self):
        await self.initial()
        r=await self.send("调整第2天，10:00到11:00")
        self.assertEqual([d["day_id"] for d in r["days"]],[1])
        self.assertIn("第 2 天：未完成",r["reply"])

    async def test_different_city_never_inherits_old_places(self):
        await self.initial()
        self.points=[]
        r=await self.send("修改目的地：厦门")
        self.assertFalse(r["days"])
        self.assertFalse(r["routes"])

    async def test_old_v1_snapshot_preserves_day_count(self):
        await self.initial()
        db=main._db_load()
        row=db[self.sid]["messages"][-1]
        row.pop("is_plan")
        for field in ("resolved_targets","resolved_interests","daily_changes"):
            row["planning_input"].pop(field)
        main._db_save(db)
        r=await self.send("调整第2天，改成公交")
        self.assertEqual([d["mode"] for d in r["days"]],["walking","transit"])

    async def test_unrelated_chat_does_not_overwrite_trip(self):
        old=await self.initial()
        await self.send("你好")
        r=await self.send("改成自驾")
        self.assertEqual(r["replaces_plan_id"],old["plan_id"])
        self.assertEqual([d["mode"] for d in r["days"]],["driving","driving"])

    async def test_unknown_ticket_is_not_a_time_failure_cause(self):
        self.points=[BY_ID["poi-old"],BY_ID["poi-far"]]
        r=await self.send("泉州一日游，09:00到13:00，安排两站，预算1200元")
        attempts=[item for item in r["metrics"]["diagnostics"]["combinations"]
                  if item.get("time_removed")]
        self.assertTrue(attempts)
        self.assertTrue(all(row["code"]=="TIME_WINDOW_EXCEEDED" and
                            not row["budget_removed"] for row in attempts))
        self.assertIn("超出当天时间窗",r["reply"])
        self.assertNotIn("门票超过",r["reply"])

    def test_separate_price_and_time_removals(self):
        from travel_tools import (DayStop,_plan_day_route,set_budget_context,
                                  reset_budget_context,start_poi_verification,stop_poi_verification)
        self.addCleanup(stop_poi_verification,start_poi_verification())
        self.addCleanup(reset_budget_context,set_budget_context(20,1,{"poi-old":10,"poi-museum":150}))
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        stops=[DayStop(name=BY_ID[k].name,poi_id=k,required=k=="poi-old")
               for k in ("poi-old","poi-museum","poi-far")]
        for count in (2,3):
            with self.subTest(count=count):
                day=_plan_day_route("泉州",stops[:count],end_time="13:00")
                self.assertEqual(day.budget_removed,["城市博物馆"])
                self.assertEqual(day.time_removed,["海湾森林公园"] if count==3 else [])
                self.assertEqual(day.removed,day.budget_removed+day.time_removed)
                self.assertEqual("时间不够" in "".join(day.notices),count==3)
                self.assertEqual([s.poi_id for s in day.stops],["poi-old"])

    async def test_preference_updates(self):
        await self.initial("，历史文化")
        await self.send("改成自然风光")
        self.assertEqual(main._db_load()[self.sid]["messages"][-1]["planning_input"]["interest_tags"],["自然风光"])
        await self.send("调整为无偏好")
        self.assertEqual(main._db_load()[self.sid]["messages"][-1]["planning_input"]["interest_tags"],[])


class QualityTests(unittest.TestCase):
    def test_balanced_days_preserve_required_place_and_ticket_limit(self):
        from batch4_fixed_experiment import run,directed
        points=[BY_ID["poi-museum"].model_copy(update={"poi_id":f"test-{i}",
                "name":f"地点{i}","location":f"{118+(i//2)*.10+i%2*.004:.4f},24.0000"})
                for i in range(6)]
        for allowance,expected in ((200,5),(250,6)):
            with self.subTest(allowance=allowance):
                result=run("ticket_limit","泉州三天旅游，每天两站",3,points,directed,
                           {p.poi_id:50 for p in points[:-1]},allowance,
                           {1:((),()),2:((),("test-5",)),3:((),())})
                self.assertEqual(result["completed_stops"],expected)
                self.assertEqual(result["ticket_known"],allowance)
                self.assertEqual(result["unknown_ticket_ids"],["test-5"])
                self.assertIn("test-5",result["daily"]["2"]["pois"])
                self.assertEqual(result["repeated"],0)
                self.assertLessEqual(result["route_checks"],6)
                if allowance==200:
                    self.assertIn("门票超过","".join(result["failures"].values()))

    def test_multiday_walking_needs_nearby_companions(self):
        from dataclasses import replace
        needs=replace(normalize_needs("泉州三天旅游，每天两站，历史文化","泉州"),
                      trip_stops=6,desired_stops=2)
        def points(step):
            return [BY_ID["poi-museum"].model_copy(update={"poi_id":f"m{i}",
                    "name":f"历史博物馆{i}","location":f"{118+i*step:.4f},24.0000"})
                    for i in range(8)]
        self.assertTrue(needs_more_candidates(needs,points(.1),3))
        self.assertFalse(needs_more_candidates(needs,points(.004),3))
        self.assertFalse(needs_more_candidates(replace(needs,wants_hike=True),points(.1),3))

    def test_local_green_coverage_and_quality(self):
        need=normalize_needs("泉州三日游","泉州")
        local=BY_ID["poi-river"].model_copy(update={"name":"滨江绿地小公园"})
        self.assertEqual(site_profile(local)["kind"],"local_green")
        self.assertTrue(needs_more_candidates(need,[local]*8,3))
        def quality(p):
            return plan_quality(dict(stops=[dict(poi_id=p.poi_id,stay_minutes=90)]),
                                need,{p.poi_id:p})
        self.assertLess(quality(local)["total"],quality(BY_ID["poi-river"])["total"])
        self.assertTrue(quality(local)["experience_warnings"])

    def test_explicit_required_list(self):
        for msg in ("必去： 开元寺、清源山","必须去开元寺、清源山"):
            self.assertEqual(normalize_needs(msg,"泉州").required_names,("开元寺","清源山"))

    def test_partial_binding_never_becomes_a_shorter_order(self):
        msg="泉州一日游，先古城遗址，再西街，再城市博物馆"
        n=resolve_fixed_order(normalize_needs(msg,"泉州"),msg,PLACES)
        self.assertEqual(n.fixed_ids,())
        self.assertEqual(len(n.required_names),3)
