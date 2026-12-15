"""Whole-trip allocation around the existing verified single-day planner."""
from dataclasses import replace
from datetime import date, timedelta
import re

from planning_core import group_trip_places, rank_places
from place_quality import site_profile
from preference_tags import same_site, tag_evidence
from trip_needs import matches_named_landmark, order_verified
from trip_selection import select_day, approx_minutes, _config_int
from planning_task import route_matches_stops

_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
        "六": 6, "七": 7, "八": 8, "九": 9}


def _number(value: str) -> int:
    return _NUM.get(value, int(value) if value.isdecimal() else 0)


def day_targets(message: str, days: int, default: int = 2,
                overrides: dict[int, int] | None = None) -> list[int]:
    """Interpret whole-trip count separately from per-day and dated requests."""
    total = re.search(r"(?:总共|总计|整趟|全程)\s*(?:安排|游览|去)?\s*([一二两三四五六七八九\d]+)\s*(?:个景点|处景点|站|个地方)", message)
    daily = re.search(r"(?:每天|每日)\s*(?:安排|游览|去)?\s*([一二两三四五六\d]+)\s*(?:个景点|处景点|站|个地方)", message)
    if total:
        count = _number(total.group(1))
        targets = [count // days + (day < count % days) for day in range(days)]
    else:
        count = _number(daily.group(1)) if daily else default
        targets = [count] * days
    for match in re.finditer(r"第\s*([一二两三四五六七八九\d]+)\s*天[^。；;\n]{0,25}?"
                             r"(?:安排|游览|去)\s*([一二两三四五六\d]+)\s*(?:个景点|处景点|站)", message):
        day = _number(match.group(1))
        if 1 <= day <= days:
            targets[day-1] = _number(match.group(2))
    for day, count in (overrides or {}).items():
        if not 1 <= day <= days or not 0 <= count <= 6:
            raise ValueError("指定日期的目标景点数无效")
        targets[day-1] = count
    if any(not 0 <= count <= 6 for count in targets):
        raise ValueError("每日景点数需在 0 至 6 之间")
    return targets


def day_requirements(needs, message: str, days: int,
                     overrides: dict[int, list[str]] | None = None) -> dict[int, tuple[str, ...]]:
    """Assign named and ID requirements to a real day; undated requests start on day 1."""
    assigned = {day: [] for day in range(1, days+1)}
    for name in needs.required_names:
        day = 1
        for match in re.finditer(r"第\s*([一二两三四五六七八九\d]+)\s*天(?:(?!第\s*[一二两三四五六七八九\d]+\s*天)[^。；;\n]){0,64}", message):
            if name in match.group(0):
                day = _number(match.group(1))
                break
        if not 1 <= day <= days:
            raise ValueError("必去景点指定的日期超出旅游天数")
        assigned[day].append(name)
    ids = {day: [] for day in assigned}
    for day, values in (overrides or {}).items():
        if not 1 <= day <= days:
            raise ValueError("必去景点的指定日期无效")
        ids[day].extend(values)
    specified = set().union(*map(set,ids.values())) if ids else set()
    order_days={day for day,names in assigned.items() if set(names)&set(needs.ordered_names)}
    if len(order_days)>1:
        raise ValueError("同一组顺序地点请安排在同一天")
    order_day=next(iter(order_days),1)
    ids[1].extend(key for key in needs.required_ids if key not in specified and key not in needs.fixed_ids)
    ids[order_day].extend(key for key in needs.fixed_ids if key not in specified)
    return {day: (tuple(dict.fromkeys(assigned[day])),tuple(dict.fromkeys(ids[day])))
            for day in assigned}


def revalidate_retained(task, per_day, prices, ticket_available, snapshots=None):
    """Reject prior revisions that conflict with new hard constraints."""
    # A previous verified version is only reusable when it still satisfies
    # every current hard constraint. Model prose and old quality cannot waive it.
    retained={p.poi_id:p for p in getattr(task,"retained_places",[])}
    committed=0.0
    rows=task.selected if snapshots is None else snapshots
    for day in sorted(rows):
        entry=rows[day]
        day_need=per_day[day]
        ids=entry.get("scheduled_poi_ids",[])
        places=[retained.get(key) for key in ids]
        fixed=day_need.fixed_ids
        expected_date=(date.fromisoformat(task.start_date)+timedelta(days=day-1)).isoformat() if task.start_date else None
        cost=sum(prices.get(key,0)*day_need.people for key in ids)
        reason=("地点缺少上一已核验版本的身份记录" if not ids or any(p is None for p in places) else
                "旧方案的地点与路线身份不一致" if ids!=[s.get("poi_id") for s in entry.get("stops",[])] else
                "目的地已改变" if any(p.city.removesuffix("市")!=day_need.destination.removesuffix("市") for p in places) else
                "指定日期不安排景点" if day_need.desired_stops==0 else
                "旧方案不符合指定地点顺序" if not order_verified(day_need,places,list(retained.values())) else
                "旧方案停留时长与当前要求不符" if entry.get("constraints") and any(
                    stop.get("stay_minutes")!=day_need.stay_minutes for stop in entry.get("stops",[])) else
                "旧路线的路段与景点访问顺序不一致" if not route_matches_stops(entry) else
                "用户调整了该日景点数量，旧路线需重新组合" if task.previous_targets and
                    task.previous_targets.get(day)!=day_need.desired_stops else
                "调整后的交通方式或日历日期与旧路线不符" if entry.get("mode")!=day_need.mode or
                    entry.get("travel_date")!=expected_date else
                "调整后的时间窗口或固定顺序与旧路线不符" if (
                    (bool(entry.get("constraints")) and tuple(entry["constraints"])!=
                     (day_need.start_time,day_need.end_time,bool(fixed or day_need.ordered_names),10)) or
                    (not entry.get("constraints") and (fixed or
                     getattr(task,"retained_time_changed",False))) or
                    any(stop.get("arrival","")<day_need.start_time or
                        stop.get("departure","")>day_need.end_time for stop in entry.get("stops",[]))) else
                "调整后必去景点或日期要求与旧路线冲突" if
                    not set(day_need.required_ids).issubset(ids) or not set(fixed).issubset(ids) or
                    any(not any(matches_named_landmark(p,name,day_need.destination) for p in places)
                        for name in day_need.required_names) else
                "调整后访问顺序与旧路线冲突" if any(ids.index(a)>=ids.index(b)
                    for a,b in zip(fixed,fixed[1:])) else
                "调整后排除条件与旧路线冲突" if any((tag_evidence(p,tag).match or 0)>=.6
                    for p in places for tag in day_need.excludes) else
                "调整后整趟门票余额不足" if ticket_available is not None and
                    committed+cost>ticket_available else None)
        if reason:
            task.selected.pop(day,None)
            task.failures[day]=reason
            task.record("multiday",{"day_id":day,"stage":"RETAINED_CONSTRAINT_CONFLICT",
                                    "reason":reason})
        else:
            if snapshots is not None:
                task.selected[day]=entry
                task.revisions.append(entry)
            committed+=cost
            from trip_selection import plan_quality
            # A retained route is valid independently of its old recommendation
            # scores; new preferences or user prices require fresh score details.
            entry["score_details"]=[score.model_dump() for score in rank_places(
                places,list(day_need.interests)+list(day_need.unknown_interests),
                known_prices=prices,stay_minutes={p.poi_id:day_need.stay_minutes for p in places},
                exclude_tags=list(day_need.excludes))]
            entry["quality"]=plan_quality(entry,day_need,retained,prices)


def build_daily_needs(needs,requirements,targets,daily_changes=None):
    from trip_revision import daily_override
    days=len(targets)
    fixed_day = next((day for day, (_, ids) in requirements.items()
                      if set(needs.fixed_ids) & set(ids)), 1)
    if any(set(needs.fixed_ids) & set(ids) and day != fixed_day
           for day, (_, ids) in requirements.items()):
        raise ValueError("固定顺序的地点分属不同指定日期，请先确认同一天的访问顺序")
    per_day = {}
    for day in range(1, days+1):
        names, required_ids = requirements[day]
        fixed = needs.fixed_ids if day == fixed_day else ()
        per_day[day] = replace(needs, required_names=names, required_ids=required_ids,
                               fixed_ids=fixed, desired_stops=targets[day-1],
                               ordered_names=needs.ordered_names if set(names)&set(needs.ordered_names) else ())
        per_day[day]=daily_override(per_day[day],(daily_changes or {}).get(day,{}))
    return per_day



def allocate_days(needs, message, days, candidates, task, prices, ticket_available,
                  targets=None, required_by_day=None, only_days: set[int] | None = None, daily_changes=None):
    """Run verified routes under a single whole-trip map/combination/ticket budget."""
    targets = targets or day_targets(message, days, needs.desired_stops)
    requirements = required_by_day or day_requirements(needs, message, days)
    by_id = {p.poi_id:p for p in candidates if p.category == "景点"}
    per_day=build_daily_needs(needs,requirements,targets,daily_changes)
    task.day_needs = per_day
    revalidate_retained(task,per_day,prices,ticket_available)
    if not by_id:
        for day in per_day:
            if day not in task.selected:
                task.failures.setdefault(day,"本轮未查到可核验的景点，请稍后重试")
        return
    task.record("multiday", {"targets":targets,"groups":{},"days":days})
    ranked = rank_places(by_id.values(),list(needs.interests)+list(needs.unknown_interests),
                         exclude_tags=list(needs.excludes))
    if not needs.interests:
        ranked.sort(key=lambda row: (site_profile(by_id[row.poi_id])["kind"]=="local_green",
                    -row.total-.22*site_profile(by_id[row.poi_id])["suitability"],row.poi_id))
    # Keep enough options for substitutions and all explicitly requested IDs.
    chosen = []
    for score in ranked:
        if len(chosen)>=days*4:
            break
        place=by_id.get(score.poi_id)
        if place and site_profile(place)["independent"] and not any(
                same_site(place,old) or same_site(old,place) for old in chosen):
            chosen.append(place)
    chosen += [by_id[key] for day in per_day.values() for key in (*day.required_ids,*day.fixed_ids)
               if key in by_id and by_id[key] not in chosen]
    try:
        groups = group_trip_places(chosen,days,needs.stay_minutes,
            (int(needs.end_time[:2])*60+int(needs.end_time[3:])-
             int(needs.start_time[:2])*60-int(needs.start_time[3:])))
    except ValueError:
        # Only the top candidates were provisional; too many are not a hard requirement.
        window=(int(needs.end_time[:2])*60+int(needs.end_time[3:])-
                int(needs.start_time[:2])*60-int(needs.start_time[3:]))
        capacity=min(6,max(1,window//needs.stay_minutes))
        groups=group_trip_places(chosen[:days*capacity],days,needs.stay_minutes,window)
    buckets={day:[p.poi_id for p in groups[day-1]] if day<=len(groups) else []
             for day in per_day}
    for day, day_need in per_day.items():
        for key in (*day_need.required_ids,*day_need.fixed_ids):
            if key in by_id:
                for other in buckets:
                    if other != day and key not in task.repeat_ids and key in buckets[other]:
                        buckets[other].remove(key)
                if key not in buckets[day]:
                    buckets[day].insert(0,key)
        for name in day_need.required_names:
            for key,p in by_id.items():
                if matches_named_landmark(p,name,needs.destination):
                    for other in buckets:
                        if other != day and key not in task.repeat_ids and key in buckets[other]:
                            buckets[other].remove(key)
                    if key not in buckets[day]:
                        buckets[day].insert(0,key)
    # Keep required dates intact while exchanging optional points when the
    # tentative clusters would create an avoidable long transfer.
    locked={key for day_need in per_day.values()
            for key in (*day_need.required_ids,*day_need.fixed_ids)}
    locked.update(key for day_need in per_day.values() for name in day_need.required_names
                  for key,p in by_id.items() if matches_named_landmark(p,name,needs.destination))
    def burden(ids):
        if len(ids)<2:
            return 0
        return sum(min(approx_minutes(by_id[key],by_id[other],needs.mode)
                       for other in ids if other!=key) for key in ids)/2
    # Farthest-first grouping sometimes anchors a whole day on a remote outlier.
    # Release surplus isolated POIs back to the fallback pool, never mandatory ones.
    deferred=set()
    if all(n.mode=="walking" and not n.wants_hike for n in per_day.values()):
        available={k for group in buckets.values() for k in group}
        spare=max(0,len(available)-sum(targets))
        if spare:
            isolated=sorted(((min((approx_minutes(by_id[k],by_id[q],"walking")
                                   for q in available if q!=k),default=0),k)
                             for k in available if k not in locked),reverse=True)
            for minutes,key in isolated[:spare]:
                if minutes<=50:
                    break
                for group in buckets.values():
                    if key in group:
                        group.remove(key)
                deferred.add(key)
                task.record("multiday",{"stage":"ISOLATED_ALTERNATIVE","poi_id":key})
    # Geographic clusters can be uneven; transfer optional members from a
    # surplus day before any route call, preserving every explicit assignment.
    for day in buckets:
        while len(buckets[day])<targets[day-1]:
            options=[]
            for other in buckets:
                if other==day or len(buckets[other])<=targets[other-1]:
                    continue
                for key in buckets[other]:
                    if key in locked or key in task.repeat_ids or any(
                            same_site(by_id[key],by_id[old]) or same_site(by_id[old],by_id[key])
                            for old in buckets[day]):
                        continue
                    delta=(burden([*buckets[day],key])-burden(buckets[day])+
                           burden([v for v in buckets[other] if v!=key])-burden(buckets[other]))
                    options.append((delta,key,other))
            if not options:
                break
            _,key,other=min(options)
            buckets[other].remove(key)
            buckets[day].append(key)
            task.record("multiday",{"stage":"BALANCED_GROUP","poi_id":key,
                                    "from_day":other,"day_id":day})
    for day, day_need in per_day.items():
        if not any(key in buckets[day] for key in (*day_need.required_ids,*day_need.fixed_ids)):
            continue
        best=None
        for other_day in buckets:
            if other_day==day:
                continue
            for left in buckets[day]:
                if left in locked or left in task.repeat_ids:
                    continue
                for right in buckets[other_day]:
                    if right in locked or right in task.repeat_ids:
                        continue
                    old=burden(buckets[day])+burden(buckets[other_day])
                    new_day=[right if key==left else key for key in buckets[day]]
                    new_other=[left if key==right else key for key in buckets[other_day]]
                    gain=old-burden(new_day)-burden(new_other)
                    if best is None or gain>best[0]:
                        best=(gain,other_day,left,right)
        if best and best[0]>5:
            _,other,left,right=best
            buckets[day]=[right if key==left else key for key in buckets[day]]
            buckets[other]=[left if key==right else key for key in buckets[other]]
            task.record("multiday",{"stage":"PROVISIONAL_CLUSTER_SWAP","day_id":day,
                                    "other_day":other,"approx_minutes_saved":round(best[0],1)})
    task.record("multiday",{"stage":"groups","groups":buckets})
    route_limit=_config_int("PLANNING_MAX_COMBINATION_CHECKS",6)
    for day, day_need in per_day.items():
        if only_days is not None and day not in only_days and day in task.selected:
            task.record("multiday",{"day_id":day,"stage":"RETAINED_VERIFIED_DAY"})
            continue
        if targets[day-1] == 0:
            task.failures[day]="整趟目标站数未分配到该日；本日未生成旅游景点路线"
            continue
        remaining_days=sum(other>=day and (only_days is None or other in only_days or
                             other not in task.selected) for other in per_day)
        selected_list=[s.get("poi_id") for other, row in task.selected.items()
                       if other!=day for s in row.get("stops",[])]
        selected_ids=set(selected_list)-task.repeat_ids
        ticket_spent=sum(prices[key]*needs.people for key in selected_list if key in prices)
        day_available=None if ticket_available is None else ticket_available-ticket_spent
        task.day_route_ceiling=task.route_checks+max(1,(route_limit-task.route_checks)//remaining_days)
        task.day_map_ceiling=task.map_calls+max(1,(task.max_map_calls-task.map_calls)//remaining_days)
        daily=[by_id[key] for key in buckets[day] if key in by_id and key not in selected_ids]
        daily += [by_id[key] for key in by_id if key not in selected_ids and
                  key not in deferred and key not in locked and key not in buckets[day] and
                  not any(key in buckets[future] for future in range(day+1,days+1))]
        # Let a weak cluster borrow an optional spare, while protecting each
        # later day's target and all locked places. No new request budget.
        if not day_need.interests and not any(site_profile(p)["kind"] in
                ("history","nature","district") for p in daily):
            for other in range(day+1,days+1):
                free=[k for k in buckets[other] if k not in selected_ids]
                if len(free)<=targets[other-1]:
                    continue
                alternatives=[by_id[k] for k in free if k not in locked and
                              site_profile(by_id[k])["kind"] in ("history","nature","district")]
                if alternatives:
                    daily.append(min(alternatives,key=lambda p:min(
                        (approx_minutes(p,q,day_need.mode) for q in daily),default=0)))
        mandatory=[key for key in (*day_need.required_ids,*day_need.fixed_ids) if key in by_id]
        if mandatory:
            # A far provisional companion is not a reason to ignore a nearby
            # independent POI in another tentative group. It remains subject
            # to budget, hard requirements and the real directed route check.
            nearby=sorted((p for key,p in by_id.items() if key not in selected_ids and
                key not in {v.poi_id for v in daily} and key not in locked and key not in deferred and
                site_profile(p)["independent"] and not any(
                    same_site(p,by_id[anchor]) or same_site(by_id[anchor],p)
                    for anchor in mandatory)),
                key=lambda p:(min(approx_minutes(p,by_id[anchor],needs.mode)
                                  for anchor in mandatory),p.poi_id))[:4]
            if nearby:
                daily.extend(nearby)
                task.record("multiday",{"day_id":day,"stage":"NEARBY_ALTERNATIVES",
                                         "poi_ids":[p.poi_id for p in nearby]})
        if deferred and sum(site_profile(p)["independent"] for p in daily)<targets[day-1]:
            daily.extend(by_id[k] for k in sorted(deferred-selected_ids))
        try:
            decision=select_day(day_need,daily,task,prices,day_available,message,day_id=day)
            if not decision.chosen or decision.chosen.get("completion_status")!="完成":
                task.failures[day]=decision.reason
        except ValueError as exc:
            task.failures[day]=str(exc)[:120]
        finally:
            task.day_map_ceiling=None
            task.day_route_ceiling=None
        task.record("multiday",{"day_id":day,"chosen_ids":task.selected.get(day,{}).get(
            "scheduled_poi_ids",[]),"map_calls":task.map_calls,"route_checks":task.route_checks,
            "remaining_ticket_estimate":day_available,"failure":task.failures.get(day)})
    # Use only genuinely unused checks, after every requested day has had a
    # basic opportunity. One bounded redistribution pass preserves prior days.
    for day, day_need in per_day.items():
        if task.route_checks>=route_limit or task.map_calls>=task.max_map_calls:
            break
        if targets[day-1]==0:
            continue
        if only_days is not None and day not in only_days and day in task.selected:
            continue
        if task.selected.get(day,{}).get("completion_status")=="完成":
            continue
        taken=[stop.get("poi_id") for other,row in task.selected.items() if other!=day
               for stop in row.get("stops",[])]
        unavailable=(set(taken) | (locked-set(buckets[day])))-task.repeat_ids
        candidates_for_day=[p for p in candidates if p.poi_id not in unavailable]
        spent=sum(prices.get(key,0)*needs.people for key in taken)
        task.day_route_ceiling=route_limit
        task.day_map_ceiling=task.max_map_calls
        before=task.route_checks
        try:
            decision=select_day(day_need,candidates_for_day,task,prices,
                None if ticket_available is None else ticket_available-spent,
                message,day_id=day)
            if task.selected.get(day,{}).get("completion_status")!="完成":
                task.failures[day]=decision.reason
            else:
                task.failures.pop(day,None)
        except ValueError as exc:
            task.failures[day]=str(exc)[:120]
        finally:
            task.day_map_ceiling=None
            task.day_route_ceiling=None
        task.record("multiday",{"day_id":day,"stage":"REDISTRIBUTED_CHECKS",
                                 "checks_spent":task.route_checks-before})
    return task.selected
