"""Bounded final live probes. Emits summarized evidence only; never API keys/raw payloads."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile

import main
from planning_core import Expense

FILES=("main.py","trip_multiday.py","trip_selection.py","planning_task.py",
       "planning_output.py","planning_core.py","travel_tools.py","trip_needs.py",
       "trip_revision.py","AgentFirst.py","preference_tags.py","place_quality.py","static/js/app.js")
FINGERPRINT=hashlib.sha256(b"".join(open(f,"rb").read() for f in FILES)).hexdigest()
CONFIG={key:os.getenv(key,default) for key,default in {
    "PLANNING_MAX_MAP_CALLS":"30","PLANNING_MAX_MODEL_CALLS":"12",
    "PLANNING_MAX_SEARCH_CALLS":"5","PLANNING_ROUTE_RESERVE":"8",
    "PLANNING_MAX_COMBINATION_CHECKS":"6",
    "PLANNING_MAX_COMBINATION_CANDIDATES":"10",
    "PLANNING_MAX_LOCAL_COMBINATIONS":"900"}.items()}


def request(label, initial=None):
    if label=="neutral_one":
        return main.ChatRequest(message="泉州单日09:00—13:00，无偏好，安排两个旅游景点",
                                destination="泉州",days=1,desired_stops=2,
                                start_time="09:00",end_time="13:00")
    if label=="nature_one":
        return main.ChatRequest(message="泉州单日09:00—18:00，偏好自然风光，安排两个景点",
                                destination="泉州",days=1,interest_tags=["自然风光"],desired_stops=2)
    if label=="neutral_two":
        return main.ChatRequest(message="去泉州旅游两天，每天安排两个景点，09:00—18:00",
                                destination="泉州",days=2)
    if label=="history_three":
        return main.ChatRequest(message="去泉州旅游三天，偏好历史文化，每天安排两个景点，09:00—18:00",
                                destination="泉州",days=3,interest_tags=["历史文化"])
    if label=="required_two":
        return main.ChatRequest(message="去泉州旅游两天，必去泉州大开元寺，每天安排两个景点，09:00—18:00",
                                destination="泉州",days=2)
    if label=="budget_two":
        expenses=[Expense(category="住宿",label="测试住宿输入（非真实报价）",
                    unit_price=400,certainty="已知",source="用户",unit="每晚每房"),
                  Expense(category="餐饮",label="测试餐饮预留",unit_price=300,
                    certainty="估算",source="用户"),
                  Expense(category="交通",label="测试交通预留",unit_price=150,
                    certainty="估算",source="用户"),
                  Expense(category="其他",label="测试应急预留",unit_price=100,
                    certainty="已知",source="用户")]
        return main.ChatRequest(message="去泉州旅游两天，每天安排两个景点，09:00—18:00",
                                destination="泉州",days=2,budget_yuan=1200,expenses=expenses)
    if label=="xiamen_two":
        return main.ChatRequest(message="去厦门旅游两天，偏好自然风光，每天安排两个景点，09:00—18:00",
                                destination="厦门",days=2,interest_tags=["自然风光"])
    if label=="adjust_day_two" and initial:
        return main.ChatRequest(message="调整第2天路线，保留第1天",session_id=initial["session_id"])
    if label=="short_landmark":
        return main.ChatRequest(message="泉州一日游，先开元寺，再西街，安排两站")
    if label=="fixed_landmark":
        return main.ChatRequest(message="泉州一日游，先去泉州大开元寺，再去西街，09:00—18:00",
                                destination="泉州",days=1,desired_stops=2)
    raise ValueError("unknown scenario or missing previous session")


def summary(label, req, response):
    metrics=response.get("metrics",{})
    final=metrics.get("diagnostics",{}).get("final",{})
    days=[]
    for day in response.get("days",[]):
        routes=day.get("routes",[])
        days.append({"day_id":day.get("day_id"),"status":day.get("completion_status"),
            "travel_date":day.get("travel_date"),
            "stops":[{"poi_id":p.get("poi_id"),"name":p.get("name")}
                     for p in day.get("stops",[])],
            "traffic_seconds":day.get("statistics",{}).get("final_traffic_seconds"),
            "max_segment_seconds":max((r.get("duration_seconds") or 0 for r in routes),default=0),
            "mode":day.get("mode"),"warnings":day.get("quality",{}).get("experience_warnings",[]),
            "quality":day.get("quality",{}).get("total")})
    ids=[s["poi_id"] for d in days for s in d["stops"]]
    budget=response.get("budget") or {}
    return {"scenario":label,"source_sha256":FINGERPRINT,"request":req.message,
        "constraints":{"days":req.days,"destination":req.destination,"budget_yuan":req.budget_yuan,
                       "desired_stops":req.desired_stops,"interest_tags":req.interest_tags},
        "target_days":final.get("requested_days"),"target_stops":final.get("requested_stops"),
        "completed_stops":final.get("scheduled_stops"),"completion":final.get("completion_status"),
        "days":days,"duplicate_poi_ids":len(ids)-len(set(ids)),
        "search_history":metrics.get("search_history"),"map_calls":metrics.get("map_calls"),
        "model_calls":metrics.get("model_calls"),"route_checks":metrics.get("route_checks"),
        "combination_reused":metrics.get("combination_reused"),
        "elapsed_ms":metrics.get("elapsed_ms"),"phase_ms":metrics.get("phase_ms"),
        "budget":{"status":budget.get("status"),"known_total":budget.get("known_total"),
                  "estimated_total":budget.get("estimated_total"),"unknown":budget.get("unknown"),
                  "expected_total":budget.get("expected_total")},
        "unmet":final.get("unmet"),"failures":metrics.get("diagnostics",{}).get("termination"),
        "replaces_prior":response.get("replaces_plan_id")}


async def run(labels=None):
    labels=labels or ("neutral_one","nature_one","neutral_two","history_three","required_two",
                      "budget_two","xiamen_two","adjust_day_two","fixed_landmark")
    print(json.dumps({"source_sha256":FINGERPRINT,"config":CONFIG,
                      "file_count":len(FILES),"live_key_configured":bool(main.AMAP_KEY)},ensure_ascii=True),flush=True)
    with tempfile.TemporaryDirectory() as folder:
        main.SESSIONS_FILE=os.path.join(folder,"isolated_sessions.json")
        first=None
        for label in labels:
            req=request(label,first)
            try:
                response=await main.chat(req)
                if label=="neutral_two":
                    first=response
                print(json.dumps(summary(label,req,response),ensure_ascii=True),flush=True)
            except Exception as exc:
                print(json.dumps({"scenario":label,"source_sha256":FINGERPRINT,
                                  "error_type":type(exc).__name__,
                                  "http_status":getattr(exc,"status_code",None)},ensure_ascii=True),flush=True)


if __name__=="__main__":
    asyncio.run(run(sys.argv[1:]))
