"""Short lived, per chat planning versions and upstream call budgets."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, timedelta
import os
import threading
import time
import uuid


class CallLimitReached(ValueError):
    pass


def route_matches_stops(entry: dict) -> bool:
    """A displayed multi-stop route must connect the chosen POIs in order."""
    stops=entry.get("stops",[])
    if len(stops)<2:
        return True
    routes=entry.get("routes",[])
    return len(routes)==len(stops)-1 and all(
        route.get("origin")==left.get("name") and
        route.get("destination")==right.get("name")
        for route,left,right in zip(routes,stops,stops[1:]))


def _limit(name: str, default: int) -> int:
    try:
        return max(1, min(200, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


@dataclass
class PlanningTask:
    requested_days: int
    start_date: str | None = None
    planning_requested: bool = False
    replaces_plan_id: str | None = None
    plan_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    max_model_calls: int = field(default_factory=lambda: _limit("PLANNING_MAX_MODEL_CALLS", 12))
    max_map_calls: int = field(default_factory=lambda: _limit("PLANNING_MAX_MAP_CALLS", 30))
    max_search_calls: int = field(default_factory=lambda: _limit("PLANNING_MAX_SEARCH_CALLS", 5))
    route_reserve: int = field(default_factory=lambda: _limit("PLANNING_ROUTE_RESERVE", 8))
    model_calls: int = 0
    map_calls: int = 0
    search_calls: int = 0
    search_reused: int = 0
    search_history: list[dict] = field(default_factory=list)
    diagnostics: dict = field(default_factory=lambda: {
        "search": [], "landmarks": [], "rejected": {}, "combinations": [],
        "termination": [], "multiday": [], "budget": [], "final": {}}, repr=False)
    query_results: dict[tuple, list] = field(default_factory=dict, repr=False)
    query_pending: dict[tuple, threading.Event] = field(default_factory=dict, repr=False)
    route_cache: dict[tuple, object] = field(default_factory=dict, repr=False)
    route_pending: dict[tuple, threading.Event] = field(default_factory=dict, repr=False)
    route_checks: int = 0
    combination_results: dict[tuple, bool] = field(default_factory=dict, repr=False)
    combination_reused: int = 0
    local_combinations: int = 0
    phase_ms: dict[str, float] = field(default_factory=dict)
    needs: object | None = field(default=None, repr=False)
    ticket_prices: dict[str,float] = field(default_factory=dict, repr=False)
    ticket_available: float | None = None
    ticket_known_available: float | None = None
    day_needs: dict[int, object] = field(default_factory=dict, repr=False)
    retained_places: list[object] = field(default_factory=list, repr=False)
    retained_time_changed: bool = False
    previous_targets: dict[int,int] = field(default_factory=dict)
    repeat_ids: set[str] = field(default_factory=set, repr=False)
    day_map_ceiling: int | None = None
    day_route_ceiling: int | None = None
    quality_fn: object | None = field(default=None, repr=False)
    revisions: list[dict] = field(default_factory=list)
    selected: dict[int, dict] = field(default_factory=dict)
    failures: dict[int, str] = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, section: str, event: dict):
        """Bounded, task-local facts; never store upstream payloads or API credentials."""
        with self.lock:
            if section == "rejected":
                poi_id = event.get("poi_id")
                if poi_id and len(self.diagnostics[section]) < 60:
                    reasons = self.diagnostics[section].setdefault(poi_id, [])
                    if event.get("code") not in reasons:
                        reasons.append(event.get("code"))
            elif section == "final":
                self.diagnostics[section] = dict(event)
            elif section in self.diagnostics and len(self.diagnostics[section]) < 60:
                self.diagnostics[section].append(event)

    def diagnostic_snapshot(self) -> dict:
        """Expose bounded decision facts only; query payloads and keys stay private."""
        import copy
        with self.lock:
            return copy.deepcopy(self.diagnostics)

    def reserve(self, kind: str):
        with self.lock:
            current, limit = (self.model_calls, self.max_model_calls) if kind == "model" else (self.map_calls, self.max_map_calls)
            if kind == "map" and self.day_map_ceiling is not None:
                limit = min(limit, self.day_map_ceiling)
            if current >= limit:
                raise CallLimitReached(f"本次规划{kind == 'model' and '模型' or '地图'} API 调用已达上限（{limit} 次）")
            if kind == "model":
                self.model_calls += 1
            else:
                self.map_calls += 1

    def claim_query(self, key: tuple) -> tuple[str, object]:
        with self.lock:
            if key in self.query_results:
                self.search_reused += 1
                return "cached", self.query_results[key]
            if key in self.query_pending:
                self.search_reused += 1
                return "waiting", self.query_pending[key]
            if self.search_calls >= self.max_search_calls or (
                    self.map_calls >= max(0, self.max_map_calls-self.route_reserve)):
                raise CallLimitReached("地点搜索达到本次搜索预算，保留地图额度用于路线核验")
            event=threading.Event()
            self.query_pending[key]=event
            self.search_calls+=1
            self.search_history.append({"city":key[0],"keywords":key[1],
                                        "category":key[2],"page":key[4] if len(key)>4 else 1})
            return "owner", event

    def finish_query(self, key: tuple, results: list):
        with self.lock:
            self.query_results[key]=results
            event=self.query_pending.pop(key,None)
            if event:
                event.set()

    def claim_route(self, key: tuple) -> tuple[str, object]:
        with self.lock:
            if key in self.route_cache:
                return "cached", self.route_cache[key]
            if key in self.route_pending:
                return "waiting", self.route_pending[key]
            event=threading.Event()
            self.route_pending[key]=event
            return "owner", event

    def finish_route(self, key: tuple, route: object | None):
        with self.lock:
            if route is not None:
                self.route_cache[key]=route
            event=self.route_pending.pop(key,None)
            if event:
                event.set()

    def _day(self, explicit: int | None, names: set[str]) -> int | None:
        if explicit is not None:
            return explicit if 1 <= explicit <= self.requested_days else None
        if self.requested_days == 1:
            return 1
        # Legacy model calls without day_id: same POIs mean a revision of that day.
        matches = [(len(names & {s.get("name") for s in value.get("stops", [])}), day)
                   for day, value in self.selected.items()]
        if matches and max(score for score, _ in matches) > 0:
            return sorted(matches, key=lambda row: (-row[0], row[1]))[0][1]
        vacant = next((day for day in range(1, self.requested_days + 1) if day not in self.selected), None)
        return vacant  # Ambiguous extra attempt must never create an extra day.

    def register(self, result: dict, day_id: int | None = None, poi_ids: list[str] | None = None,
                 mode: str = "walking", constraints: tuple | None = None) -> dict:
        with self.lock:
            day = self._day(day_id, {s.get("name") for s in result.get("stops", [])} |
                            set(result.get("requested_names", [])))
            if day is None:
                self.notices.append("行程日期未明确或超出指定天数；该次候选未纳入最终方案。")
                return result
            revision = sum(r["day_id"] == day for r in self.revisions) + 1
            entry = dict(result)
            entry.update(plan_id=self.plan_id, day_id=day, revision=revision,
                         travel_date=(date.fromisoformat(self.start_date) +
                                      timedelta(days=day - 1)).isoformat() if self.start_date else None,
                         scheduled_poi_ids=list(poi_ids or result.get("scheduled_poi_ids", [])),
                         mode=mode, constraints=constraints)
            self.revisions.append(entry)
            if result.get("status") != "可行":
                self.failures[day] = (result.get("notices") or [result.get("status", "未完成")])[-1]
                return entry
            needs = self.day_needs.get(day, self.needs if day == 1 else None)
            if needs is not None:
                ids=entry["scheduled_poi_ids"]
                fixed=needs.fixed_ids
                from travel_tools import get_verified_places
                from preference_tags import tag_evidence
                from trip_needs import matches_named_landmark, order_verified
                current={place.poi_id:place for place in get_verified_places()}
                selected_places=[current.get(key) for key in ids]
                if any(place is None for place in selected_places):
                    problem="地点未在本次地图查询中通过核验"
                elif not route_matches_stops(entry):
                    problem="路线的实际路段与最终景点访问顺序不一致"
                elif not set(needs.required_ids).issubset(ids) or not set(fixed).issubset(ids):
                    problem="用户指定的必去地点或固定顺序地点未全部安排"
                elif any(not any(matches_named_landmark(place,name,needs.destination)
                                 for place in selected_places)
                          for name in needs.required_names):
                    problem="用户指定的必去地点未安排"
                elif any((tag_evidence(place,tag).match or 0)>=.6
                          for place in selected_places for tag in needs.excludes):
                    problem="方案包含用户明确排除的地点类别"
                elif not order_verified(needs,selected_places,list(current.values())):
                    problem="无法确认指定地标身份或先后顺序"
                elif any(ids.index(a)>=ids.index(b) for a,b in zip(fixed,fixed[1:])):
                    problem="用户指定的访问顺序未遵守"
                elif mode!=needs.mode:
                    problem="交通方式与用户要求不符"
                elif any(stop.get("arrival","")<needs.start_time or
                         stop.get("departure","")>needs.end_time
                         for stop in entry.get("stops",[])):
                    problem="行程超出用户要求的时间窗口"
                elif any(key not in self.repeat_ids and key in {stop.get("poi_id") for previous_day, row in self.selected.items()
                              if previous_day != day for stop in row.get("stops", [])}
                         for key in ids):
                    problem="跨天重复景点，不能重复占用旅游站点名额"
                elif self.ticket_available is not None and sum(
                    self.ticket_prices[key]*needs.people for key in ids
                    if key in self.ticket_prices) + sum(
                    self.ticket_prices[key]*needs.people for previous_day, row in self.selected.items()
                    if previous_day != day for key in row.get("scheduled_poi_ids", [])
                    if key in self.ticket_prices)>self.ticket_available:
                    problem="整趟已知门票超过扣除非门票费用及估算预留后的预计额度"
                else:
                    problem=None
                if problem:
                    entry["status"]="约束未满足"
                    entry.setdefault("notices",[]).append(problem)
                    self.failures[day]=problem
                    return entry
                target=max(needs.desired_stops,len(needs.required_ids),len(fixed))
                attraction_count=sum(place.category=="景点" for place in selected_places)
                entry["completion_status"]="完成" if attraction_count>=target else "部分完成"
                entry["attraction_count"]=attraction_count
                if self.quality_fn and not entry.get("quality"):
                    entry["quality"]=self.quality_fn(entry)
            previous = self.selected.get(day)
            if previous is None or self._prefer(entry, previous):
                self.selected[day] = entry
                self.failures.pop(day, None)
            return entry

    def _prefer(self, new: dict, old: dict) -> bool:
        new_ids, old_ids = set(new.get("scheduled_poi_ids", [])), set(old.get("scheduled_poi_ids", []))
        old_required={stop.get("poi_id") for stop in old.get("stops",[]) if stop.get("required")}
        if not old_required <= new_ids:
            return False
        if new_ids and new_ids == old_ids and new.get("mode") == old.get("mode") and new.get("constraints") == old.get("constraints"):
            return (new.get("statistics", {}).get("final_traffic_seconds", float("inf")),
                    new.get("total_minutes", float("inf"))) < (
                    old.get("statistics", {}).get("final_traffic_seconds", float("inf")),
                    old.get("total_minutes", float("inf")))
        needs=self.day_needs.get(new.get("day_id"),self.needs)
        if needs is not None:
            target=max(needs.desired_stops,len(needs.required_ids),len(needs.fixed_ids))
            new_count=new.get("attraction_count",len(new.get("stops",[])))
            old_count=old.get("attraction_count",len(old.get("stops",[])))
            if min(new_count,target)!=min(old_count,target):
                return min(new_count,target)>min(old_count,target)
            # Compare serious transfers only after equal hard-requirement and
            # stop coverage. A small score edge must not buy an extra hour of
            # walking. These are verified road times, never straight-line guesses.
            if (new_count>=2 and old_count>=2 and new.get("mode")==old.get("mode")=="walking"
                    and not needs.wants_hike and new.get("quality") and old.get("quality")):
                new_leg=new["quality"].get("max_segment_minutes",0)
                old_leg=old["quality"].get("max_segment_minutes",0)
                if (max(new_leg,old_leg)>=90 and abs(new_leg-old_leg)>=45 and
                        abs(new["quality"]["total"]-old["quality"]["total"])<=.06):
                    return new_leg<old_leg
        if new.get("quality") and old.get("quality"):
            if new["quality"]["total"] != old["quality"]["total"]:
                return new["quality"]["total"] > old["quality"]["total"]
            return tuple(sorted(new_ids)) < tuple(sorted(old_ids))
        # Explicit follow-up changes replace the earlier snapshot if they remain feasible.
        if self.replaces_plan_id and old.get("source_plan_id"):
            return True
        # Within a single planning task, later smaller subsets must not erase a
        # feasible itinerary containing more verified, scheduled stops.
        if len(new_ids) != len(old_ids):
            return len(new_ids) > len(old_ids)
        def score(entry):
            return sum(row.get("total",0) for row in entry.get("score_details",[])
                       if isinstance(row,dict))
        if score(new) != score(old):
            return score(new) > score(old)
        return True


_current: ContextVar[PlanningTask | None] = ContextVar("planning_task", default=None)


def start_task(task: PlanningTask):
    return _current.set(task)


def current_task() -> PlanningTask | None:
    return _current.get()


def stop_task(token):
    _current.reset(token)


def reserve_call(kind: str):
    task = current_task()
    if task is not None:
        task.reserve(kind)


@dataclass
class DisplayMapBudget:
    """Only counters survive the chat; keep no third-party query payloads."""
    used: int
    limit: int
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reserve(self):
        with self.lock:
            if self.used >= self.limit:
                raise CallLimitReached(f"本次规划地图 API 调用已达上限（{self.limit} 次）")
            self.used += 1


_published: dict[str, tuple[float, DisplayMapBudget]] = {}
_published_lock = threading.Lock()


def publish_task(task: PlanningTask):
    """Keep only bounded, temporary counters for later static-map requests."""
    with _published_lock:
        now = time.monotonic()
        for key, (expires, _) in list(_published.items()):
            if expires < now:
                _published.pop(key, None)
        if len(_published)>=256:
            _published.pop(min(_published,key=lambda k:_published[k][0]),None)
        _published[task.plan_id] = (now + 3600,
                                     DisplayMapBudget(task.map_calls,task.max_map_calls))


def reserve_display_map(plan_id: str):
    if not plan_id:
        return
    with _published_lock:
        entry = _published.get(plan_id)
        if entry is None:
            return  # History from an earlier process retains its existing map display.
        if entry[0] < time.monotonic():
            _published.pop(plan_id,None)
            return
        budget = entry[1]
    budget.reserve()
