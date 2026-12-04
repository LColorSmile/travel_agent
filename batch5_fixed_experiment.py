"""Reproducible synthetic V1.0 comparisons; never contacts external services."""
import contextlib
import io
import json
import os
import runpy
from unittest.mock import patch

from batch2_fixture import BY_ID, PLACES, route
from planning_task import PlanningTask, CallLimitReached, start_task, stop_task
from travel_tools import _verified_pois, start_poi_verification, stop_poi_verification
from trip_needs import normalize_needs
from trip_selection import select_day


def single(label, candidates, required, target=2, budget=None, prices=None):
    task=PlanningTask(1,max_map_calls=30)
    needs=normalize_needs("泉州一日游", "泉州",required_ids=required,
                          desired_stops=target,budget_yuan=budget)
    task.needs=needs
    task.ticket_prices=prices or {}
    task.ticket_available=budget
    task.ticket_known_available=budget
    token=start_task(task)
    verify=start_poi_verification()
    try:
        _verified_pois.get().update({("泉州",p.poi_id):p for p in PLACES})
        with patch("travel_tools._plan_route",side_effect=route):
            outcome=select_day(needs,[BY_ID[key] for key in candidates],task,prices or {},budget)
        chosen=outcome.chosen or {}
        return {"scenario":label,"stops":chosen.get("scheduled_poi_ids",[]),
                "traffic_seconds":chosen.get("statistics",{}).get("final_traffic_seconds"),
                "longest_minutes":chosen.get("quality",{}).get("max_segment_minutes"),
                "quality":chosen.get("quality",{}).get("total"),
                "route_checks":task.route_checks,"map_calls":task.map_calls,
                "model_calls":task.model_calls,"warnings":chosen.get("quality",{}).get("experience_warnings",[]),
                "failure":outcome.reason if not chosen else None}
    finally:
        stop_poi_verification(verify)
        stop_task(token)


def run():
    with contextlib.redirect_stdout(io.StringIO()) as sink:
        runpy.run_path("batch4_fixed_experiment.py",run_name="__main__")
    cases=json.loads(sink.getvalue())
    with patch.dict(os.environ,{"PLANNING_MAX_COMBINATION_CHECKS":"8"}):
        with contextlib.redirect_stdout(io.StringIO()) as expanded:
            runpy.run_path("batch4_fixed_experiment.py",run_name="__main__")
    higher=json.loads(expanded.getvalue())
    comparisons=[{"scenario":row["scenario"],"cap6_stops":row["completed_stops"],
                  "cap6_checks":row["route_checks"],"cap8_stops":other["completed_stops"],
                  "cap8_checks":other["route_checks"],"map":row["map_calls"],
                  "model":row["model_calls"],"duplicates":row["repeated"]}
                 for row,other in zip(cases,higher)]
    extra=[single("near_alternative",["poi-old","poi-far","poi-museum"],["poi-old"]),
           single("no_near_alternative",["poi-old","poi-far"],["poi-old"]),
           single("normal_one_stop",["poi-old"],[],1),
           single("known_ticket_budget",["poi-old","poi-far","poi-museum"],
                  ["poi-old"],2,150,{"poi-old":100,"poi-far":100,"poi-museum":25})]
    task=PlanningTask(1,max_map_calls=2)
    token=start_task(task)
    try:
        accepted=0
        for _ in range(4):
            try:
                task.reserve("map")
                accepted+=1
            except CallLimitReached:
                pass
        extra.append({"scenario":"map_limit","accepted":accepted,"map_calls":task.map_calls,
                      "map_limit":task.max_map_calls})
    finally:
        stop_task(token)
    return {"comparisons":comparisons,"cases":cases,"extra":extra,
            "caveat":"All routes and prices are synthetic; map HTTP calls are mocked."}


if __name__=="__main__":
    print(json.dumps(run(),ensure_ascii=True))

