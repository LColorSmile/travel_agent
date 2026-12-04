"""Temporary, bounded live smoke check; emits no upstream payloads or credentials."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile

import main
from planning_core import Expense


def summarize(label, result):
    metrics=result["metrics"]
    print(json.dumps({"scenario":label,
        "code_hash":hashlib.sha256(b"".join(open(name,"rb").read() for name in (
            "main.py","trip_multiday.py","planning_task.py","trip_selection.py",
            "planning_core.py","trip_needs.py"))).hexdigest(),
        "days":[{"day_id":day["day_id"],"date":day.get("travel_date"),
                 "status":day.get("completion_status"),
                 "pois":[{"id":stop.get("poi_id"),"name":stop.get("name")}
                         for stop in day.get("stops",[])],
                 "traffic_seconds":day.get("statistics",{}).get("final_traffic_seconds")}
                for day in result["days"]],
        "search_history":metrics["search_history"],"map_calls":metrics["map_calls"],
        "model_calls":metrics["model_calls"],"route_checks":metrics["route_checks"],
        "elapsed_ms":metrics["elapsed_ms"],"budget":result["budget"],
        "final":{"requested_days":metrics["diagnostics"]["final"].get("requested_days"),
                 "requested_stops":metrics["diagnostics"]["final"].get("requested_stops"),
                 "scheduled_stops":metrics["diagnostics"]["final"].get("scheduled_stops"),
                 "completion_status":metrics["diagnostics"]["final"].get("completion_status"),
                 "quality":{key:value.get("total") for key,value in metrics["diagnostics"]["final"].get("quality",{}).items()}},
        "failures":metrics["diagnostics"]["final"]["unmet"],
        "termination":metrics["diagnostics"]["termination"]},ensure_ascii=True),flush=True)


async def probe(labels):
    with tempfile.TemporaryDirectory() as temp:
        main.SESSIONS_FILE=os.path.join(temp,"isolated_sessions.json")
        initial=None
        for label in labels:
            if label=="qz2":
                request=main.ChatRequest(message="去泉州旅游两天，每天安排两个景点，09:00到18:00",
                                         destination="泉州",days=2)
            elif label=="qz3history":
                request=main.ChatRequest(message="去泉州旅游三天，偏好历史文化，每天安排两个景点，09:00到18:00",
                                         destination="泉州",days=3,interest_tags=["历史文化"])
            elif label=="qz2required":
                request=main.ChatRequest(message="去泉州旅游两天，必去泉州大开元寺，每天安排两个景点，09:00到18:00",
                                         destination="泉州",days=2)
            elif label=="qz2budget":
                expenses=[Expense(category="住宿",label="测试住宿输入（非真实报价）",unit_price=400,
                                  certainty="已知",source="用户",unit="每晚每房"),
                          Expense(category="餐饮",label="测试餐费预留",unit_price=300,
                                  certainty="估算",source="用户"),
                          Expense(category="交通",label="测试交通预留",unit_price=150,
                                  certainty="估算",source="用户"),
                          Expense(category="其他",label="测试应急预留",unit_price=100,
                                  certainty="已知",source="用户")]
                request=main.ChatRequest(message="去泉州旅游两天，每天安排两个景点，09:00到18:00",
                                         destination="泉州",days=2,budget_yuan=1200,expenses=expenses)
            elif label=="xm2":
                request=main.ChatRequest(message="去厦门旅游两天，偏好自然风光，每天安排两个景点，09:00到18:00",
                                         destination="厦门",days=2,interest_tags=["自然风光"])
            elif label=="adjust":
                if initial is None:
                    print(json.dumps({"scenario":"adjust","error":"qz2 first required"}),flush=True)
                    continue
                request=main.ChatRequest(message="调整第2天的旅游路线",session_id=initial["session_id"])
            else:
                continue
            try:
                answer=await main.chat(request)
                summarize(label,answer)
                if label=="qz2":
                    initial=answer
                if label=="adjust" and initial:
                    print(json.dumps({"scenario":"adjust_consistency",
                        "retained_day_1":bool(initial["days"] and answer["days"] and
                           initial["days"][0]["scheduled_poi_ids"] ==
                           answer["days"][0]["scheduled_poi_ids"]),
                        "replaces_prior":answer["replaces_plan_id"]==initial["plan_id"]}),flush=True)
            except Exception as exc:
                print(json.dumps({"scenario":label,"error_type":type(exc).__name__,
                                  "http_status":getattr(exc,"status_code",None)}),flush=True)


if __name__=="__main__":
    asyncio.run(probe(sys.argv[1:]))

