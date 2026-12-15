"""Bounded, deterministic insertion from every verified candidate in a day."""
from dataclasses import dataclass
from itertools import combinations
import math
import os
import time

from planning_core import VerifiedPlace, rank_places
from preference_tags import dominant_theme, same_site, tag_evidence
from trip_needs import TripNeeds, matches_named_landmark, choose_landmark
from place_quality import site_profile


def _config_int(name: str, default: int, high: int = 24) -> int:
    try:
        return max(1,min(high,int(os.getenv(name,str(default)))))
    except ValueError:
        return default


def approx_minutes(left: VerifiedPlace, right: VerifiedPlace, mode: str) -> float:
    """Only for ordering candidates; the map is the final source of traffic time."""
    a,b=(float(n) for n in left.location.split(","))
    c,d=(float(n) for n in right.location.split(","))
    km=math.hypot((a-c)*111*math.cos(math.radians((b+d)/2)),(b-d)*111)
    return km*{"walking":12,"driving":3,"transit":5}[mode]


def plan_quality(day: dict, needs: TripNeeds,
                 by_id: dict[str,VerifiedPlace],
                 known_ticket_prices: dict[str,float] | None = None) -> dict:
    """Score only actual scheduled IDs, never candidate guesses or missing prices."""
    stops=day.get("stops",[])
    ids=[stop.get("poi_id") for stop in stops]
    if not stops or any(poi_id not in by_id for poi_id in ids):
        return {"total":0.,"reasons":["行程地点未全部核验"]}
    selected=[by_id[key] for key in ids]
    scores={row.poi_id:row for row in rank_places(selected,list(needs.interests)+
               list(needs.unknown_interests),stay_minutes={p.poi_id:needs.stay_minutes
               for p in selected},known_prices=None)}
    tags=[score.metrics["preference"] for score in scores.values()
          if "preference" in score.metrics]
    ratings=[p.rating/5 for p in selected if p.rating is not None]
    routes=day.get("routes",[])
    traffic_seconds=sum(r.get("duration_seconds",0) for r in routes)
    segments=[r.get("duration_seconds",0)/60 for r in routes]
    traffic=(1/(1+traffic_seconds/(45*60*max(1,len(stops)-1)))) if len(stops)>1 \
            and len(routes)==len(stops)-1 else None
    themes=[dominant_theme(p) for p in selected]
    diversity=(len(set(theme for theme in themes if theme)) / len(selected)) if (
        len(selected)>1 and not (len(needs.interests)==1 and not needs.unknown_interests)) else None
    weights={"preference":.35,"value":.25,"traffic":.25,"diversity":.15} if (
        needs.interests or needs.unknown_interests) else {
        "value":.55,"traffic":.30,"diversity":.15}
    metrics={"value":sum(ratings)/len(ratings) if ratings else None,
             "traffic":traffic,"diversity":diversity,
             "preference":sum(tags)/len(tags) if tags else None}
    effective=sum(weight for key,weight in weights.items() if metrics.get(key) is not None)
    base=sum(weight*metrics[key] for key,weight in weights.items()
             if metrics.get(key) is not None)/effective if effective else 0.
    requested=max(needs.desired_stops,len(needs.required_ids),len(needs.fixed_ids))
    coverage=min(1,len(stops)/max(1,requested))
    # One stop has no evaluated traffic advantage. Completion and real dwell matter.
    completion_factor=(.5+.5*coverage)
    window=(int(needs.end_time[:2])*60+int(needs.end_time[3:])-
            int(needs.start_time[:2])*60-int(needs.start_time[3:]))
    dwell=sum(s.get("stay_minutes",0) for s in stops)
    dwell_factor=.85+.15*min(1,dwell/max(1,window*.6))
    total=round(base*completion_factor*dwell_factor,6)
    profiles=[site_profile(p) for p in selected]
    suitability=sum(p["suitability"] for p in profiles)/len(profiles)
    kinds=[p["kind"] for p in profiles]
    # A map rating is not a tourism rating. Keep its original weight and expose
    # the separate, deliberately mild suitability/experience adjustment.
    experience_factor=.80+.20*suitability
    if not needs.interests and len(selected)>1 and len(set(kinds))==1 and kinds[0] in ("square","unclassified"):
        experience_factor*=.88
    if not needs.interests:
        if len(kinds)>1 and all(k in ("park","local_green") for k in kinds):
            experience_factor*=.85
        if "local_green" in kinds:
            experience_factor*=.85
    max_segment=max(segments,default=0)
    window=(int(needs.end_time[:2])*60+int(needs.end_time[3:])-
            int(needs.start_time[:2])*60-int(needs.start_time[3:]))
    traffic_share=sum(segments)/max(1,window)
    def threshold(name,default):
        return _config_int(name,default,240)
    limit=threshold("PLANNING_WALK_SEGMENT_"+needs.intensity.upper()+"_MINUTES",
                    {"easy":20,"normal":35,"busy":50}[needs.intensity])
    try:
        share_limit=float(os.getenv("PLANNING_DAILY_TRAFFIC_SHARE",".30"))
    except ValueError:
        share_limit=.30
    share_limit=max(.01,min(1.,share_limit)) if math.isfinite(share_limit) else .30
    warnings=[]
    if "local_green" in kinds and not needs.interests:
        warnings.append("本日包含社区休憩点，作为备选安排，旅游代表性待确认")
    if needs.mode=="walking" and not needs.wants_hike and max_segment>=90:
        warnings.append(f"严重交通负担：最长步行路段约 {max_segment:.0f} 分钟；建议换更近的可选景点，或先征求同意再更改交通方式")
    if needs.mode=="walking" and not needs.wants_hike and max_segment>limit:
        warnings.append(f"最长步行路段约 {max_segment:.0f} 分钟，高于本次{needs.intensity}强度的 {limit} 分钟建议值")
    if not needs.wants_hike and traffic_share>share_limit:
        warnings.append(f"地点间交通约占时间窗口 {traffic_share:.0%}，高于 {share_limit:.0%} 建议比例")
    burden_factor=1. if needs.wants_hike else (1.-.06*bool(max_segment>limit and needs.mode=="walking")
                   -.06*bool(traffic_share>share_limit))
    legacy_total=total
    total=round(total*experience_factor*burden_factor,6)
    known_ticket_prices=known_ticket_prices or {}
    unknown_prices=[p.name for p in selected if needs.budget_yuan is not None
                    and p.poi_id not in known_ticket_prices]
    return {"total":total,"legacy_total":legacy_total,"base":round(base,6),"completion":round(coverage,6),
            "metrics":{k:(round(v,6) if v is not None else None) for k,v in metrics.items()},
            "unknown_prices":unknown_prices,"traffic_seconds":traffic_seconds,
             "site_types":kinds,"suitability":round(suitability,4),
             "experience_factor":round(experience_factor,4),"burden_factor":round(burden_factor,4),
             "max_segment_minutes":round(max_segment,2),"traffic_share":round(traffic_share,4),
             "experience_warnings":warnings,
            "dwell_minutes":dwell,
            "reasons":["交通效率使用已核验有向路线；单景点不计交通加分",
                       "未报价门票须另行核对；本评分不将未知费用当作零"]}


@dataclass
class SelectionResult:
    chosen: dict | None
    attempts: int
    tried: list[tuple[str,...]]
    reason: str


def select_day(needs: TripNeeds, candidates: list[VerifiedPlace], task,
               known_ticket_prices: dict[str,float] | None = None,
               available_for_tickets: float | None = None,
               message: str = "", day_id: int = 1) -> SelectionResult:
    """Greedy insertion with bounded real route checks and fallback candidates."""
    from travel_tools import DayStop, _plan_day_route, user_requires_place
    known_ticket_prices=known_ticket_prices or {}
    by_id={p.poi_id:p for p in candidates if p.city.removesuffix("市")==needs.destination.removesuffix("市")}
    required=set(needs.required_ids)|set(needs.fixed_ids)
    for place in by_id.values():
        if not needs.required_names and user_requires_place(place,required,message):
            required.add(place.poi_id)
    missing=required-by_id.keys()
    if missing:
        for key in sorted(missing):
            task.record("rejected",{"poi_id":key,"code":"POI_IDENTITY_UNCONFIRMED"})
        return SelectionResult(None,0,[],"必去 POI ID 未通过当前地点查询与城市核验，不能擅自替换")
    for name in needs.required_names:
        if not any(matches_named_landmark(by_id[key],name,needs.destination) for key in required):
            chosen,code=choose_landmark(list(by_id.values()),name,needs.destination,message)
            task.record("landmarks",{"requested":name,"code":code,
                        "poi_id":chosen.poi_id if chosen else None})
            if chosen is None:
                reason=(f"地标“{name}”存在多个同名地点，请补充区县或 POI ID"
                        if code=="AMBIGUOUS_LANDMARK" else
                        f"指定地标“{name}”未通过地点身份验证，请补充地址或 POI ID")
                return SelectionResult(None,0,[],reason)
            required.add(chosen.poi_id)
    if len(required)>6:
        return SelectionResult(None,0,[],"必去地点超过每天最多 6 站")
    if any((tag_evidence(by_id[key],tag).match or 0)>=.6
           for key in required for tag in needs.excludes):
        return SelectionResult(None,0,[],"必去地点与明确排除的兴趣类别冲突，请确认约束优先级")
    expected=tuple(dict.fromkeys([*needs.fixed_ids,*sorted(required-set(needs.fixed_ids))]))
    if required and available_for_tickets is not None:
        required_price=sum(known_ticket_prices[key]*needs.people
                           for key in required if key in known_ticket_prices)
        if required_price>available_for_tickets:
            code=("KNOWN_BUDGET_EXCEEDED" if task.ticket_known_available is not None and
                  required_price>task.ticket_known_available else "EXPECTED_BUDGET_EXCEEDED")
            task.record("termination",{"code":code,"stage":"required","day_id":day_id})
            return SelectionResult(None,0,[],"必去地点的已知票价超过"+(
                "已知可用预算" if code=="KNOWN_BUDGET_EXCEEDED" else "扣除估算预留后的预计额度")+"，不能擅自移除")
    score_started=time.monotonic()
    scores={s.poi_id:s for s in rank_places(by_id.values(),list(needs.interests)+
                      list(needs.unknown_interests),exclude_tags=list(needs.excludes),
                      stay_minutes={key:needs.stay_minutes for key in by_id},
                      known_prices=known_ticket_prices if needs.budget_yuan is not None else None)}
    task.phase_ms["scoring"] = task.phase_ms.get("scoring",0.) + (time.monotonic()-score_started)*1000
    for key,place in by_id.items():
        if key not in scores and key not in required:
            task.record("rejected",{"poi_id":key,"code":"EXCLUDED_BY_USER"})
    pool={key:p for key,p in by_id.items() if key in required or (
          key in scores and site_profile(p)["independent"])}
    for key in by_id.keys()-pool.keys():
        if key in scores:
            task.record("rejected",{"poi_id":key,"code":"NOT_INDEPENDENT_STOP"})
    # A verified child is not a separate default stop when the parent is available.
    pool={key:p for key,p in pool.items() if key in required or not any(
          same_site(parent,p) for parent in pool.values())}
    for key in by_id.keys()-pool.keys():
        if key in scores:
            task.record("rejected",{"poi_id":key,"code":"DUPLICATE_SITE"})
    if not pool:
        task.record("termination",{"code":"INSUFFICIENT_CANDIDATES","stage":"selection"})
        return SelectionResult(None,0,[],"没有符合当前城市与排除条件的已验证景点")
    target=min(6,max(needs.desired_stops,len(required)))
    window=(int(needs.end_time[:2])*60+int(needs.end_time[3:])-
            int(needs.start_time[:2])*60-int(needs.start_time[3:]))
    # Each real leg adds at least the existing ten-minute transfer buffer.
    # Do not spend route calls trying a mathematically impossible stop count.
    feasible_count=max(0,(window+10)//(needs.stay_minutes+10))
    search_target=min(target,feasible_count)
    if search_target<target:
        task.record("termination",{"code":"TIME_WINDOW_EXCEEDED","stage":"minimum_dwell",
                "window_minutes":window,"requested_stops":target,
                "minimum_minutes":needs.stay_minutes*target+10*(target-1)})
    order=list(expected)
    task.record("combinations",{"stage":"initial","target":target,"required_ids":sorted(required),
                                "candidate_count":len(pool)})
    def priority(key):
        score=scores.get(key)
        profile=site_profile(pool[key])
        return (score.total if score else 0)+(.22*(profile["suitability"]-.5)
                if not needs.interests else .06*(profile["suitability"]-.5))
    if not order:
        # Initial anchor looks ahead for a nearby complementary attraction.
        def seed_key(place):
            companions=[p for p in pool.values() if p.poi_id!=place.poi_id and
                        not same_site(place,p) and not same_site(p,place)]
            short=sorted(companions,key=lambda p:(approx_minutes(place,p,needs.mode),p.poi_id))
            pair=max((priority(p.poi_id)-approx_minutes(place,p,needs.mode)/180
                      for p in short[:4] if p.poi_id in scores),default=0)
            return (-priority(place.poi_id)-.4*pair,
                    place.poi_id)
        order=[min(pool.values(),key=seed_key).poi_id]
    # Explicit "先 ... 再 ..." is resolved by the caller as fixed POI IDs.
    max_checks=max(0,min(_config_int("PLANNING_MAX_COMBINATION_CHECKS",6),
                task.day_route_ceiling or 10**9)-task.route_checks)
    max_candidates=_config_int("PLANNING_MAX_COMBINATION_CANDIDATES",10)
    local_limit=_config_int("PLANNING_MAX_LOCAL_COMBINATIONS",900,3000)
    attempts=0
    tried=[]
    if max_checks==0:
        counts={code:sum(row.get("code")==code for row in task.diagnostics["combinations"])
                for code in ("TIME_WINDOW_EXCEEDED","ROUTE_UNAVAILABLE","KNOWN_BUDGET_EXCEEDED","VERIFIED")}
        summary="、".join(f"{code} {value} 次" for code,value in counts.items() if value)
        return SelectionResult(task.selected.get(day_id),0,[],
                               "本次组合验证次数已用尽，保留已核验方案；已记录："+(summary or "无可核验组合"))
    def evaluate(ids, optimize=False):
        nonlocal attempts
        if attempts>=max_checks or task.map_calls>=min(task.max_map_calls,task.day_map_ceiling or 10**9):
            return None
        signature=(day_id,tuple(ids),needs.destination,needs.mode,needs.start_time,
                   needs.end_time,needs.stay_minutes,tuple(needs.fixed_ids),
                   tuple(sorted(required)),tuple(needs.interests),tuple(needs.excludes),
                   needs.intensity,needs.wants_hike,available_for_tickets,optimize)
        if signature in task.combination_results:
            task.combination_reused+=1
            task.record("combinations",{"ids":list(ids),"day_id":day_id,
                                        "code":"COMBINATION_REUSED"})
            if task.combination_results[signature] and tuple(
                    task.selected.get(day_id,{}).get("scheduled_poi_ids",[]))==tuple(ids):
                return task.selected[day_id]
            return None
        minimum=len(ids)*needs.stay_minutes+10*(len(ids)-1)
        if minimum>window:
            task.record("combinations",{"ids":list(ids),"day_id":day_id,
                   "code":"TIME_WINDOW_EXCEEDED","minimum_minutes":minimum})
            task.combination_results[signature]=False
            return None
        cost=sum(known_ticket_prices[key]*needs.people for key in ids
                 if key in known_ticket_prices)
        if available_for_tickets is not None and cost>available_for_tickets:
            code=("KNOWN_BUDGET_EXCEEDED" if task.ticket_known_available is not None and
                  cost>task.ticket_known_available else "EXPECTED_BUDGET_EXCEEDED")
            task.record("combinations",{"ids":list(ids),"code":code,"day_id":day_id})
            task.combination_results[signature]=False
            return None
        attempts+=1
        task.route_checks+=1
        tried.append(tuple(ids))
        stops=[DayStop(name=pool[key].name,poi_id=key,required=key in required,
                       stay_minutes=needs.stay_minutes) for key in ids]
        route_started=time.monotonic()
        result=_plan_day_route(needs.destination,stops,needs.start_time,needs.end_time,
                               needs.mode,bool(needs.fixed_ids),max_extra_calls=(3 if optimize else 0),
                               preferences=list(needs.interests))
        task.phase_ms["route_validation"]=task.phase_ms.get("route_validation",0.)+(
            time.monotonic()-route_started)*1000
        if result.status!="可行" or {s.poi_id for s in result.stops}!={key for key in ids}:
            notes=" ".join(result.notices)
            code=("MAP_LIMIT_REACHED" if "地图调用已达" in notes or "规划地图 API 调用已达" in notes else
                  "ROUTE_UNAVAILABLE" if result.status=="待确认" else
                  "TIME_WINDOW_EXCEEDED" if result.time_removed or result.status=="无法排下" else
                  "KNOWN_BUDGET_EXCEEDED" if result.budget_removed or result.status=="超预算" else
                  "TIME_WINDOW_EXCEEDED" if result.status=="可行" else "ROUTE_UNAVAILABLE")
            task.record("combinations",{"ids":list(ids),"day_id":day_id,"status":result.status,"code":code,
                                        "time_removed":result.time_removed,
                                        "budget_removed":result.budget_removed,
                                        "notices":result.notices[-1:]})
            if code!="MAP_LIMIT_REACHED":
                task.combination_results[signature]=False
            return None
        entry=result.model_dump()
        entry["quality"]=plan_quality(entry,needs,pool,known_ticket_prices)
        task.record("combinations",{"ids":list(ids),"day_id":day_id,"status":"可行","code":"VERIFIED",
                   "traffic_seconds":entry["quality"]["traffic_seconds"],
                   "quality":entry["quality"]["total"]})
        registered=task.register(entry,day_id,[s.poi_id for s in result.stops],
                                  needs.mode,(needs.start_time,needs.end_time,bool(needs.fixed_ids),10))
        task.combination_results[signature]=registered.get("status")=="可行"
        return registered if registered.get("status")=="可行" else None
    # For multi-day pairs, validate a complete pair before spending a check on
    # its single-stop fallback. Saved checks are shared with incomplete days.
    direct_pair=(task.requested_days>1 and search_target==2 and len(order)==1
                 and len(pool)>1 and (max_checks>=2 or day_id in task.selected)
                 and (available_for_tickets is None or
                      known_ticket_prices.get(order[0],0)*needs.people<=available_for_tickets))
    best=None if direct_pair else evaluate(order)
    if not direct_pair and best is None and required:
        return SelectionResult(None,attempts,tried,"必去地点受时间、预算或地图路线约束，无法形成可核验方案")
    if not direct_pair and best is None:
        # The first anchor can fail; try another verified place while capacity remains.
        for alternate in sorted(pool.values(),key=lambda p:(-priority(p.poi_id),p.poi_id))[:max_candidates]:
            if alternate.poi_id in order:
                continue
            order=[alternate.poi_id]
            best=evaluate(order)
            if best:
                break
    if not direct_pair and best is None:
        return SelectionResult(None,attempts,tried,"候选景点没有通过本次时间及地图路线核验")
    while len(order)<search_target and attempts<max_checks:
        score_started=time.monotonic()
        contextual_scores={s.poi_id:s for s in rank_places(
            pool.values(),list(needs.interests)+list(needs.unknown_interests),
            anchors=[pool[key] for key in order],exclude_tags=list(needs.excludes),
            stay_minutes={key:needs.stay_minutes for key in pool},
            known_prices=known_ticket_prices if needs.budget_yuan is not None else None)}
        task.phase_ms["scoring"]=task.phase_ms.get("scoring",0.)+(
            time.monotonic()-score_started)*1000
        options=[]
        for place in pool.values():
            if task.local_combinations>=local_limit:
                task.record("termination",{"code":"LOCAL_COMBINATION_LIMIT_REACHED",
                                           "day_id":day_id})
                break
            if place.poi_id in order:
                continue
            if any(same_site(place,pool[id_]) or same_site(pool[id_],place) for id_ in order):
                continue
            if available_for_tickets is not None:
                cost=sum(known_ticket_prices[k]*needs.people for k in [*order,place.poi_id]
                         if k in known_ticket_prices)
                if cost>available_for_tickets:
                    code=("KNOWN_BUDGET_EXCEEDED" if task.ticket_known_available is not None and
                          cost>task.ticket_known_available else "EXPECTED_BUDGET_EXCEEDED")
                    task.record("rejected",{"poi_id":place.poi_id,"code":code})
                    task.record("combinations",{"day_id":day_id,"ids":[*order,place.poi_id],
                                "stage":"ticket_check","code":code})
                    continue
            positions=[len(order)] if needs.fixed_ids else range(len(order)+1)
            for pos in positions:
                if task.local_combinations>=local_limit:
                    break
                task.local_combinations+=1
                proposed=order[:pos]+[place.poi_id]+order[pos:]
                if any(proposed.index(a)>=proposed.index(b)
                       for a,b in zip(needs.fixed_ids,needs.fixed_ids[1:])
                       if a in proposed and b in proposed):
                    continue
                approximate=sum(approx_minutes(pool[a],pool[b],needs.mode)
                                for a,b in zip(proposed,proposed[1:]))
                score=contextual_scores.get(place.poi_id)
                profile=site_profile(place)
                candidate_priority=(score.total if score else 0)+(
                    .22 if not needs.interests else .06)*(profile["suitability"]-.5)
                theme=dominant_theme(place)
                repeated=sum(dominant_theme(pool[key])==theme for key in order) if theme else 0
                penalty=(.05*repeated if not needs.interests else 0)
                if not needs.interests and profile["kind"] in ("local_green","park") and any(
                        site_profile(pool[k])["kind"] in ("local_green","park") for k in order):
                    penalty+=.14
                options.append((-candidate_priority+approximate/200+penalty,
                                approximate,tuple(proposed)))
        if not options:
            break
        found=None
        # Try distinct added places before spending the whole quota on both
        # orientations of the same unsuitable pair.
        ordered_options=sorted(options)
        if len(order)==1:
            distinct=[]
            repeated=[]
            used=set()
            for option in ordered_options:
                new_id=next(key for key in option[2] if key not in order)
                (repeated if new_id in used else distinct).append(option)
                used.add(new_id)
            ordered_options=distinct+repeated
        reserve_single=int(direct_pair and day_id not in task.selected)
        for _,_,proposed in ordered_options[:max_candidates]:
            if attempts>=max_checks-reserve_single:
                break
            # A two-stop order has only one reverse direction. Compare it
            # inside the same route check, subject to the existing map cap.
            compare_pair=(direct_pair and not needs.fixed_ids and
                          min(task.max_map_calls,task.day_map_ceiling or 10**9)-task.map_calls>=2)
            value=evaluate(list(proposed),optimize=compare_pair)
            if value and (found is None or value["quality"]["total"]>found["quality"]["total"]):
                found=value
                if direct_pair and not value["quality"].get("experience_warnings"):
                    break
        if not found:
            break
        best=found
        order=[stop["poi_id"] for stop in found["stops"]]
    if direct_pair and best is None and day_id not in task.selected:
        best=evaluate(order)
    future_unplanned=(task.requested_days>1 and any(
        later not in task.selected for later in range(day_id+1,task.requested_days+1)))
    if not direct_pair and len(order)>=2 and attempts<max_checks and not future_unplanned and not needs.fixed_ids and (
            min(task.max_map_calls,task.day_map_ceiling or 10**9)-task.map_calls)>=3:
        evaluate(order,optimize=True)
    chosen=task.selected.get(day_id)
    count=len(chosen.get("stops",[])) if chosen else 0
    if count<target:
        task.record("termination",{"code":"TIME_WINDOW_EXCEEDED" if search_target<target else
                     "COMBINATION_LIMIT_REACHED" if attempts>=max_checks else
                     "MAP_LIMIT_REACHED" if task.map_calls>=task.max_map_calls else
                     "INSUFFICIENT_FEASIBLE_COMBINATIONS","stage":"selection"})
    reason=("完成" if count>=target else
            (f"仅完成 {count}/{target} 站：每站 {needs.stay_minutes} 分钟，"
             f"目标至少需要 {needs.stay_minutes*target+10*(target-1)} 分钟，"
             f"当前时间窗只有 {window} 分钟" if search_target<target else
             f"仅完成 {count}/{target} 站：已尝试的候选受路线/时间/已知预算约束，"
             "或组合与地图调用额度已用尽；逐次原因见 diagnostics.combinations"))
    if count<target and search_target>=target:
        errors={row.get("code") for row in task.diagnostics["combinations"]
                if row.get("day_id")==day_id}
        if "ROUTE_UNAVAILABLE" in errors:
            reason=f"仅完成 {count}/{target} 站，部分路段未能从地图服务核验，请稍后重试或更换地点。"
        elif "TIME_WINDOW_EXCEEDED" in errors:
            reason=f"仅完成 {count}/{target} 站，已核验路程、停留和换乘时间超出当天时间窗。"
        elif errors & {"KNOWN_BUDGET_EXCEEDED","EXPECTED_BUDGET_EXCEEDED"}:
            reason=f"仅完成 {count}/{target} 站，部分候选的已知门票超过可用余额。"
    return SelectionResult(chosen,attempts,tried,reason)
