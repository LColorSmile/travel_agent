"""Reproducible synthetic whole-trip experiment; never uses an API key."""
import json
from unittest.mock import patch

from batch2_fixture import BY_ID, PLACES, route
from planning_core import Expense, evaluate_budget
from planning_task import PlanningTask, start_task, stop_task
from travel_tools import RouteInfo, _verified_pois, start_poi_verification, stop_poi_verification
from trip_multiday import allocate_days
from trip_needs import normalize_needs


def run(label, message, days, places, route_fn, prices, ticket_available,
        required_by_day=None):
    poi_token=start_poi_verification()
    task=PlanningTask(days,max_map_calls=30,max_search_calls=5)
    task.needs=normalize_needs(message,"泉州")
    task.ticket_available=ticket_available
    task.ticket_known_available=ticket_available
    task.ticket_prices=prices
    task_token=start_task(task)
    try:
        _verified_pois.get().update({("泉州",p.poi_id):p for p in places})
        with patch("travel_tools._plan_route",side_effect=route_fn):
            allocate_days(task.needs,message,days,places,task,prices,ticket_available,
                          [2]*days,required_by_day)
        stops=[s["poi_id"] for day in task.selected.values() for s in day["stops"]]
        return {"scenario":label,"target":days*2,"completed_stops":len(stops),
                "daily":{str(day):{"pois":row["scheduled_poi_ids"],
                       "status":row.get("completion_status"),
                       "traffic_seconds":row.get("statistics",{}).get("final_traffic_seconds"),
                       "quality":row.get("quality",{}).get("total")}
                         for day,row in sorted(task.selected.items())},
                "repeated":len(stops)-len(set(stops)),
                "ticket_known":sum(prices.get(key,0) for key in stops),
                "unknown_ticket_ids":[key for key in stops if key not in prices],
                "route_checks":task.route_checks,"map_calls":task.map_calls,
                "model_calls":task.model_calls,"failures":task.failures,
                "diagnostic_codes":[event.get("code") for event in task.diagnostics["termination"]]}
    finally:
        stop_task(task_token)
        stop_poi_verification(poi_token)


def directed(left,right,city,mode,locations=None):
    a=int(left[-1]); b=int(right[-1])
    minutes=(7 if a//2==b//2 else 65)+(3 if a>b else 0)
    return RouteInfo(mode="步行",origin=left,destination=right,
        distance=f"{minutes*80} 米",duration=f"{minutes} 分钟",steps="合成路线",
        duration_seconds=minutes*60,distance_meters=minutes*80,
        polyline=f"{locations[left][0]};{locations[right][0]}")


def main():
    prices={"poi-old":100,"poi-museum":100,"poi-river":100,"poi-far":100}
    first=run("two_regions_two_days","泉州两天旅游，每天两站",2,PLACES,route,prices,250)
    points=[BY_ID["poi-museum"].model_copy(update={"poi_id":f"test-{i}",
            "name":f"地点{i}","location":f"{118+(i//2)*.10+i%2*.004:.4f},24.0000"})
            for i in range(6)]
    second=run("three_days_required_unknown_ticket","泉州三天旅游，每天两站",3,
               points,directed,{p.poi_id:50 for p in points[:-1]},200,
               {1:((),()),2:((),("test-5",)),3:((),())})
    budget=evaluate_budget(1100,1,3,2,[
        Expense(category="住宿",label="合成住宿",unit_price=400,
                source="用户",certainty="已知"),
        Expense(category="其他",label="合成预留",unit_price=100,
                source="用户",certainty="已知"),
        Expense(category="餐饮",label="合成餐饮",unit_price=300,
                source="用户",certainty="估算"),
        Expense(category="交通",label="合成交通",unit_price=100,
                source="用户",certainty="估算")])
    second["budget_before_tickets"]=budget.model_dump()
    third=run("short_window","泉州两天旅游，09:00到11:30，每天两站",2,
              PLACES,route,{},None)
    print(json.dumps([first,second,third],ensure_ascii=True))


if __name__=="__main__":
    main()

