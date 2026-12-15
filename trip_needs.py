"""Deterministic demand extraction and bounded in-task POI search strategy."""
from dataclasses import dataclass
import os
import re

from preference_tags import TAGS, normalize_interests, tag_evidence


@dataclass(frozen=True)
class TripNeeds:
    destination: str
    interests: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    unknown_interests: tuple[str, ...] = ()
    mode: str = "walking"
    intensity: str = "normal"
    budget_yuan: float | None = None
    people: int = 1
    required_ids: tuple[str, ...] = ()
    fixed_ids: tuple[str, ...] = ()
    desired_stops: int = 2
    trip_stops: int | None = None
    start_time: str = "09:00"
    end_time: str = "18:00"
    stay_minutes: int = 90
    wants_food: bool = False
    wants_hotel: bool = False
    wants_hike: bool = False
    required_names: tuple[str, ...] = ()
    ordered_names: tuple[str, ...] = ()


def landmark_requests(message):
    """Use the same names for discovery, binding and hard order checks."""
    required, ordered = [], []
    # Support both 先去甲地，再去乙地 and 先甲地再乙地. A count is not a POI.
    separator = r"[，,、。；;！!？?\s]"
    for match in re.finditer(r"(?<!不)(?:必去|必须去|一定要去)\s*[:：]?\s*([^，,。；;！!？?\s]*)",message):
        if not match[1]:
            # Also accept a postposed requirement, e.g. "古城遗址必去".
            before = re.split(separator,message[:match.start()])[-1]
            if not re.fullmatch(r"[\w·（）()\-]{2,32}",before):
                raise ValueError("请补充必去地点名称")
            required.append(before)
        else:
            required.extend(name for name in match[1].split("、") if name)
    for sentence in re.split(r"[。；;！!？?\n]", message):
        start = re.search(r"(?<!优)先(?!生|后)", sentence)
        if not start:
            continue
        rest = sentence[start.end():]
        parts = re.split(r"(?:然后|接着|再|最后)(?!安排|找|加|选择|推荐|规划)", rest)
        if len(parts) == 1 and not rest.startswith(("去","到","游览","参观")):
            continue
        chain = []
        for part in parts:
            part = re.sub(r"^\s*(?:去|到|游览|参观|逛)?\s*", "", part)
            name = re.split(separator, part)[0]
            if name.startswith(("安排","查询","规划","推荐","考虑","看看","吃饭","休息")):
                if len(parts) == 1:
                    continue
                raise ValueError("请明确要按顺序游览的地点，例如先开元寺，再西街")
            if not re.fullmatch(r"[\w·（）()\-]{2,32}", name):
                raise ValueError("请补全指定地点及先后顺序，例如先开元寺，再西街")
            chain.append(name)
        required.extend(chain)
        if len(chain) > 1:
            if ordered and ordered != chain:
                raise ValueError("检测到多组访问顺序，请分别指定或确认一组顺序")
            if len(set(chain)) != len(chain) or len(chain)>6:
                raise ValueError("请指定 2 至 6 个不同的顺序地点")
            ordered = chain
    return tuple(dict.fromkeys(required)), tuple(ordered)


def order_verified(needs, selected, candidates):
    """Also guard later tool results when initial search could not bind all IDs."""
    if not needs.ordered_names:
        return True
    if needs.fixed_ids:
        ids = [p.poi_id for p in selected]
        return (all(key in ids for key in needs.fixed_ids) and
                all(ids.index(a) < ids.index(b) for a,b in zip(needs.fixed_ids,needs.fixed_ids[1:])))
    matches = [choose_landmark(candidates, name, needs.destination)[0]
               for name in needs.ordered_names]
    if any(p is None for p in matches):
        return False
    keys = [p.poi_id for p in matches]
    return len(set(keys)) == len(keys) and [p.poi_id for p in selected if p.poi_id in keys] == keys


def matches_named_landmark(place, name: str, destination: str) -> bool:
    """A shop containing a landmark's name is not the requested landmark."""
    if getattr(place,"category","景点") != "景点":
        return False
    from place_quality import site_profile
    if getattr(place,"type",None) is not None and site_profile(place)["kind"] == "facility":
        return False
    label=place.name.removeprefix(destination)
    aliases=getattr(place,"aliases",())
    return (name == place.name or name == label or name in aliases or
            label in (name+suffix for suffix in ("景区","风景区","遗址","公园")) or
            (place.name.startswith(destination) and label == "大"+name))


def choose_landmark(places: list, name: str, destination: str, message: str = ""):
    """Return (POI, reason code). Multiple plausible identities require evidence."""
    found=[p for p in places if p.category=="景点" and
           matches_named_landmark(p,name,destination)]
    if not found:
        return None,"POI_IDENTITY_UNCONFIRMED"
    district=[p for p in found if p.district and p.district in message]
    if district:
        found=district
    exact=[p for p in found if p.name==name or name in p.aliases]
    if exact:
        found=exact
    elif len(found)>1:
        local=[p for p in found if p.name.startswith(destination)]
        if local:
            found=local
    if len(found)>1:
        return None,"AMBIGUOUS_LANDMARK"
    return found[0],"MATCHED"


def normalize_needs(message: str, destination: str, *,
                    interests: list[str] | None = None, excludes: list[str] | None = None,
                    mode: str | None = None, intensity: str | None = None,
                    budget_yuan: float | None = None, people: int = 1,
                    required_ids: list[str] | None = None,
                    fixed_ids: list[str] | None = None,
                    desired_stops: int | None = None, start_time: str | None = None,
                    end_time: str | None = None, stay_minutes: int | None = None) -> TripNeeds:
    tags, blocked, unknown = normalize_interests(message, interests, excludes)
    if mode is None:
        mode = "driving" if any(s in message for s in ("开车","自驾","驾车")) else (
            "transit" if any(s in message for s in ("公交","公共交通","地铁")) else "walking")
    if mode not in ("walking","driving","transit"):
        raise ValueError("交通方式只能是 walking、driving 或 transit")
    if intensity is None:
        intensity = "easy" if any(s in message for s in ("轻松","慢游","不赶","少走路",
                                                      "不想长时间步行","不想走太远")) else (
            "busy" if "紧凑" in message else "normal")
    if intensity not in ("easy","normal","busy"):
        raise ValueError("游览强度只能是 easy、normal 或 busy")
    explicit_stop_count=desired_stops is not None
    if desired_stops is None:
        match = re.search(r"([一二两三四五六1-6])\s*(?:站|个景点|处景点|个地方)",message)
        desired_stops = ({"一":1,"二":2,"两":2,"三":3,"四":4,"五":5,"六":6}.get(match.group(1))
                         or int(match.group(1))) if match else 2
    if not 1 <= desired_stops <= 6:
        raise ValueError("每日景点数量需在 1 至 6 之间")
    hours=re.findall(r"(?:[01]\d|2[0-3]):[0-5]\d",message)
    start_time=start_time or (hours[0] if len(hours)>=2 else "09:00")
    end_time=end_time or (hours[1] if len(hours)>=2 else "18:00")
    from datetime import datetime
    try:
        start=datetime.strptime(start_time,"%H:%M")
        end=datetime.strptime(end_time,"%H:%M")
    except ValueError as exc:
        raise ValueError("时间需使用 HH:MM") from exc
    if not 0 < (end-start).total_seconds() <= 16*3600:
        raise ValueError("每日规划结束时间必须晚于开始时间，且不超过 16 小时")
    stay=stay_minutes if stay_minutes is not None else {"easy":120,"normal":90,"busy":75}[intensity]
    if not 60 <= stay <= 480:
        raise ValueError("预计停留时间需在 60 至 480 分钟之间")
    names,ordered_names=landmark_requests(message)
    requested_ids=tuple(dict.fromkeys(x.strip() for x in (required_ids or []) if x.strip()))
    ordered_ids=tuple(dict.fromkeys(x.strip() for x in (fixed_ids or []) if x.strip()))
    extra=re.search(r"再\s*(?:安排|找|加|选择)\s*([一二两三四五六1-6])\s*(?:站|个景点|处景点|个地方)",message)
    if extra and not explicit_stop_count:
        value={"一":1,"二":2,"两":2,"三":3,"四":4,"五":5,"六":6}.get(extra.group(1)) or int(extra.group(1))
        desired_stops=max(desired_stops,value+max(len(names),len(requested_ids),len(ordered_ids)))
    if not 1 <= desired_stops <= 6:
        raise ValueError("每日景点数量需在 1 至 6 之间")
    if len(ordered_ids)>6:
        raise ValueError("固定顺序最多 6 个地点")
    return TripNeeds(destination=destination.strip(),interests=tags,excludes=blocked,
                     unknown_interests=unknown,mode=mode,intensity=intensity,
                     budget_yuan=budget_yuan,people=people,required_ids=requested_ids,
                     fixed_ids=ordered_ids,desired_stops=desired_stops,
                     start_time=start_time,end_time=end_time,stay_minutes=stay,
                     wants_food="美食" in tags or bool(re.search(r"吃什么|餐厅|餐馆|小吃",message)),
                     wants_hotel=bool(re.search(r"住宿|酒店|宾馆|住哪里",message)),
                      wants_hike=bool(re.search(r"徒步|远足|登山|长距离步行",message)),
                     required_names=names,ordered_names=ordered_names)


def base_search_strategy(needs: TripNeeds) -> tuple[tuple[str,str],...]:
    """Same structured demand -> same query sequence; scenic-only unless requested."""
    queries=[(name,"风景名胜") for name in needs.required_names]
    themes = {
        "自然风光": ("自然风景", "公园"),
        "历史文化": ("历史古迹", "博物馆"),
        "休闲娱乐": ("游乐园", "景点"),
        "亲子": ("动物园", "公园"),
        "美食": ("景点", "公园"),
    }
    for tag in needs.interests:
        queries.extend((keyword,"风景名胜") for keyword in themes[tag])
    if not needs.interests:
        queries.extend((keyword,"风景名胜") for keyword in ("景点","公园","历史古迹"))
    if needs.wants_food:
        queries.append(("特色美食","餐饮服务"))
    if needs.wants_hotel:
        queries.append(("酒店","住宿服务"))
    return tuple(dict.fromkeys((keyword,category) for keyword,category in queries))


def needs_more_candidates(needs: TripNeeds, places: list, searches_done: int) -> bool:
    from place_quality import site_profile
    attractions=[p for p in places if p.category=="景点" and
                 site_profile(p)["independent"] and
                 not any((tag_evidence(p,tag).match or 0)>=.6 for tag in needs.excludes)]
    whole_target=needs.trip_stops or needs.desired_stops
    if len(attractions) < max(3,needs.desired_stops*2,
                               whole_target+min(2,whole_target//2)):
        return True
    if searches_done < 2 and not needs.required_names:
        return True
    if needs.trip_stops and needs.desired_stops==2 and needs.mode=="walking" and not needs.wants_hike:
        # Proximity is evidence for deeper discovery only, never route validation.
        from trip_selection import approx_minutes
        from preference_tags import same_site
        close={p.poi_id for p in attractions if any(q.poi_id!=p.poi_id and
               not same_site(q,p) and not same_site(p,q) and
               approx_minutes(p,q,"walking")<=35 for q in attractions)}
        if len(close)<whole_target:
            return True
    if needs.interests:
        return not all(sum((tag_evidence(p,tag).match or 0)>=.6 for p in attractions)
                       >=whole_target for tag in needs.interests)
    if sum(site_profile(p)["kind"] in ("history","nature","district","park")
           for p in attractions) < whole_target:
        return True
    return len({site_profile(p)["kind"] for p in attractions if
                site_profile(p)["kind"] not in ("square","unclassified","local_green")}) < 2


def run_base_search(needs: TripNeeds, search_fn, detail_fn, verified_fn,
                    task) -> list[str]:
    """Use a few deterministic queries, reserving map calls for directed routes."""
    notices=[]
    try:
        page_size=max(1,min(25,int(os.getenv("PLANNING_SEARCH_PAGE_SIZE","10"))))
        page_limit=max(1,min(3,int(os.getenv("PLANNING_SEARCH_MAX_PAGES","2"))))
        candidate_limit=max(3,min(80,int(os.getenv("PLANNING_MAX_VERIFIED_CANDIDATES","36"))))
    except ValueError as exc:
        raise ValueError("候选与分页配置无效") from exc
    for poi_id in tuple(dict.fromkeys((*needs.required_ids,*needs.fixed_ids))):
        if any(p.poi_id==poi_id for p in verified_fn()):
            continue
        try:
            if detail_fn(needs.destination,poi_id) is None:
                notices.append("必去 POI ID 未能通过高德详情验证；不能替换为同名猜测地点")
        except ValueError:
            notices.append("必去 POI ID 的地图详情不可用，地点待确认")
    searches_done=0
    searched=[]
    for keyword,types in base_search_strategy(needs):
        optional_category=types in ("餐饮服务","住宿服务")
        if not optional_category and searches_done and not needs_more_candidates(
                needs,verified_fn(),searches_done) and keyword not in needs.required_names:
            continue
        if len({p.poi_id for p in verified_fn() if p.category=="景点"})>=candidate_limit and keyword not in needs.required_names:
            task.record("termination",{"code":"CANDIDATE_LIMIT_REACHED"})
            break
        if optional_category and any(p.category==("餐厅" if types=="餐饮服务" else "住宿")
                                     for p in verified_fn()):
            continue
        try:
            search_fn(needs.destination,keyword,types)
        except ValueError as exc:
            # Key, location, permission or query-limit errors cannot become POI facts.
            notices.append(f"基础搜索“{keyword}”未返回可验证地点：{str(exc)[:90]}")
        searched.append((keyword,types))
        if keyword in needs.required_names and page_limit>1 and not any(
                matches_named_landmark(p,keyword,needs.destination) for p in verified_fn()):
            first=next((row for row in task.diagnostics["search"] if row["keywords"]==keyword
                        and row["page"]==1),None)
            if first and first["raw_count"]>=page_size:
                try:
                    search_fn(needs.destination,keyword,types,limit=page_size,page=2)
                except ValueError as exc:
                    notices.append(f"指定地标“{keyword}”分页检索受限：{str(exc)[:90]}")
        if keyword in needs.required_names and not any(
                matches_named_landmark(p,keyword,needs.destination) for p in verified_fn()) and (
                task.search_calls<task.max_search_calls and
                task.map_calls<max(0,task.max_map_calls-task.route_reserve)):
            # Querying the city-qualified name is an evidence-gathering step,
            # not permission to accept a shop with a matching substring.
            qualified=keyword if keyword.startswith(needs.destination) else needs.destination+keyword
            if qualified!=keyword:
                try:
                    search_fn(needs.destination,qualified,types,limit=page_size)
                    task.record("landmarks",{"requested":keyword,"stage":"CITY_QUALIFIED_QUERY"})
                except ValueError as exc:
                    notices.append(f"地标“{keyword}”限定城市名称检索未完成：{str(exc)[:90]}")
        searches_done+=1
        if searches_done>=task.max_search_calls:
            task.record("termination",{"code":"SEARCH_LIMIT_REACHED"})
            break
    for _ in range(2 if needs.trip_stops else 1):
        if not needs_more_candidates(needs,verified_fn(),searches_done):
            break
        before=task.search_calls
        notices.extend(run_targeted_search(needs,search_fn,verified_fn,task,
                                            page_size=page_size,page_limit=page_limit,
                                            candidate_limit=candidate_limit))
        if task.search_calls==before or task.search_calls>=task.max_search_calls:
            break
    task.record("termination",{"code":"COVERAGE_MET" if not needs_more_candidates(
        needs,verified_fn(),searches_done) else "INSUFFICIENT_CANDIDATES"})
    return notices


def run_targeted_search(needs: TripNeeds, search_fn, verified_fn, task, *,
                        page_size: int | None = None, page_limit: int | None = None,
                        candidate_limit: int | None = None) -> list[str]:
    """At most one extra query after a deficient search or combination."""
    from place_quality import site_profile
    page_size=page_size or max(1,min(25,int(os.getenv("PLANNING_SEARCH_PAGE_SIZE","10"))))
    page_limit=page_limit or max(1,min(3,int(os.getenv("PLANNING_SEARCH_MAX_PAGES","2"))))
    candidate_limit=candidate_limit or max(3,min(80,int(os.getenv("PLANNING_MAX_VERIFIED_CANDIDATES","36"))))
    known={p.poi_id for p in verified_fn() if p.category=="景点"}
    if len(known)>=candidate_limit:
        task.record("termination",{"code":"CANDIDATE_LIMIT_REACHED"})
        return []
    if task.search_calls>=task.max_search_calls or task.map_calls>=max(0,task.max_map_calls-task.route_reserve):
        task.record("termination",{"code":"SEARCH_LIMIT_REACHED"})
        return []
    kinds={site_profile(p)["kind"] for p in verified_fn() if p.category=="景点"}
    if "历史文化" in needs.interests:
        options=("历史文化街区","寺庙","古建筑","博物馆")
    elif "自然风光" in needs.interests:
        options=("森林公园","海滨","自然风景")
    else:
        options=(("博物馆","历史古迹","文化街区") if "history" not in kinds else
                 ("自然风景","城市公园","博物馆"))
    queried={(row["keywords"],row["category"],row["page"]) for row in task.search_history}
    for keyword in options:
        if (keyword,"风景名胜",1) in queried:
            continue
        try:
            search_fn(needs.destination,keyword,"风景名胜",limit=page_size)
        except ValueError as exc:
            task.record("termination",{"code":"SEARCH_LIMIT_REACHED" if
                 task.search_calls>=task.max_search_calls else "SEARCH_UNAVAILABLE"})
            return [f"定向补充“{keyword}”未完成：{str(exc)[:90]}"]
        task.record("termination",{"code":"TARGETED_SEARCH","keywords":keyword})
        return []
    for row in task.diagnostics["search"]:
        keyword=row["keywords"]
        if row["page"]!=1 or row["raw_count"]<page_size or page_limit<2 or (
            keyword,row["category"],2) in queried:
            continue
        try:
            search_fn(needs.destination,keyword,row["category"],limit=page_size,page=2)
        except ValueError as exc:
            return [f"候选分页“{keyword}”未完成：{str(exc)[:90]}"]
        task.record("termination",{"code":"SECOND_PAGE_SEARCH","keywords":keyword})
        return []
    task.record("termination",{"code":"INSUFFICIENT_CANDIDATES"})
    return []


def resolve_fixed_order(needs: TripNeeds, message: str, places: list) -> TripNeeds:
    """Extract only names that are both in the user's ordering sentence and verified."""
    if needs.fixed_ids or not needs.ordered_names:
        return needs
    from dataclasses import replace
    ids=[]
    for name in needs.ordered_names:
        chosen,_=choose_landmark(places,name,needs.destination,message)
        if not chosen or chosen.poi_id in ids:
            return needs
        ids.append(chosen.poi_id)
    return replace(needs,fixed_ids=tuple(ids),required_ids=tuple(dict.fromkeys(
        (*needs.required_ids,*ids))))
