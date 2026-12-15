"""Reconcile the current turn with a validated, typed trip snapshot."""
import re
from dataclasses import replace
from preference_tags import normalize_interests
from trip_needs import normalize_needs
from trip_multiday import _number, day_targets

EDIT = re.compile(r"调整|重新|修改|重排|优化|改为|改成|换成|改到|改回|改一下|缩短|延长")
DAY = re.compile(r"第\s*([一二两三四五六七八九\d]+)\s*天")
ALL = re.compile(r"每天|每日|全程|整趟|所有日期|全部日期|每一天|都改")
MODES = {"步行":"walking","走路":"walking","开车":"driving","驾车":"driving",
         "自驾":"driving","地铁":"transit","公交":"transit","公共交通":"transit"}


def duration(text):
    # A day ordinal (第2天) must never change the duration.
    match = re.search(r"(\d+|[一二两三四五六七八九])\s*(?:天|日游)", DAY.sub("", text))
    return _number(match[1]) if match else None


def inherit(req, previous, supplied):
    if not previous:
        return req
    cls = type(req)
    data = {k:v for k,v in previous.items() if k in cls.model_fields}
    data.update(req.model_dump(exclude_unset=True))
    # Pydantic rehydrates Expense objects and integer day keys after JSON round trips.
    for field in ("day_desired_stops","day_must_visit_poi_ids"):
        if field not in supplied:
            data[field] = {int(k):v for k,v in data.get(field,{}).items()}
    return cls.model_validate(data)


def revise(req, previous, supplied, days, destination):
    """Resolve changes per field, keeping daily overrides across subsequent turns."""
    message = req.message
    match = DAY.search(message) if previous else None
    day = _number(match[1]) if match else None
    if day is not None and not 1 <= day <= days:
        raise ValueError("调整日期超出已有行程")
    if ALL.search(message):
        day = None
    overrides = {int(k):dict(v) for k,v in previous.get("daily_changes",{}).items()
                 if 1 <= int(k) <= days}
    if not previous:
        return req, day, overrides
    if len(set(DAY.findall(message)))>1 and not ALL.search(message):
        raise ValueError("请一次调整一天，或说明要修改每天的安排")

    old = normalize_needs(previous["message"],destination,
                          mode=previous.get("transport_mode"),
                          start_time=previous.get("start_time"),end_time=previous.get("end_time"),
                          intensity=previous.get("intensity"),stay_minutes=previous.get("stay_minutes"),
                          desired_stops=previous.get("desired_stops"))
    changes = {}
    modes = re.findall("|".join(MODES), message)
    if modes and not re.search(r"少走路|不想.*步行|长距离步行",message):
        changes["transport_mode"] = MODES[modes[-1]]
    hours = re.findall(r"(?:[01]?\d|2[0-3]):[0-5]\d", message)
    if len(hours)>2:
        raise ValueError("请为本次调整提供一组起止时间")
    if len(hours)==1:
        if re.search(r"结束|截止|返程|最晚", message):
            changes["end_time"]=hours[0].zfill(5)
        elif re.search(r"开始|出发|最早", message):
            changes["start_time"]=hours[0].zfill(5)
        else:
            raise ValueError("请说明要修改开始还是结束时间")
    if len(hours)==2:
        changes.update(start_time=hours[0].zfill(5),end_time=hours[1].zfill(5))
    if re.search(r"轻松|慢游|紧凑|普通强度|常规强度", message):
        level = normalize_needs(message,destination).intensity
        changes.update(intensity=level,stay_minutes={"easy":120,"normal":90,"busy":75}[level])
    tags,blocked,_ = normalize_interests(message)
    if tags or "无偏好" in message:
        changes["interest_tags"] = list(tags)
    if blocked:
        changes["excluded_tags"] = list(blocked)
    if previous.get("days") != days and "day_must_visit_poi_ids" not in supplied:
        if any(n>days for n in req.day_must_visit_poi_ids):
            raise ValueError("缩短行程会移除已指定的必去日期，请先确认新的日期")
    updates = {}
    for key in ("transport_mode","start_time","end_time","stay_minutes","intensity",
                "interest_tags","excluded_tags"):
        if key in supplied or (day is None and key in changes):
            for row in overrides.values():
                row.pop(key,None)
            if key not in supplied:
                updates[key] = changes[key]
        elif key in changes:
            overrides.setdefault(day,{})[key] = changes[key]
            # Prevent local text from changing the baseline when parsing the history.
            if key not in ("interest_tags","excluded_tags"):
                updates[key] = getattr(old,"mode" if key=="transport_mode" else key)
    return req.model_copy(update=updates), day, overrides


def daily_override(need, changes):
    if not changes:
        return need
    params = dict(mode=need.mode,start_time=need.start_time,end_time=need.end_time,
                  stay_minutes=need.stay_minutes,intensity=need.intensity,
                  interests=list(need.interests),excludes=list(need.excludes))
    mapping = {"transport_mode":"mode","interest_tags":"interests","excluded_tags":"excludes"}
    for key,value in changes.items():
        params[mapping.get(key,key)] = value
    checked = normalize_needs("",need.destination,**params)
    return replace(need,**{key:getattr(checked,key) for key in params})


def revised_targets(req, previous, supplied, days, needs, day):
    if not previous:
        return day_targets(req.message,days,needs.desired_stops,req.day_desired_stops)
    old = previous.get("resolved_targets")
    if old is None:  # V1.0 saved only the raw input.
        old = day_targets(previous["message"],previous.get("days",days),
                          previous.get("desired_stops") or needs.desired_stops,
                          {int(k):v for k,v in previous.get("day_desired_stops",{}).items()})
    counts = [old[i] if i<len(old) else needs.desired_stops for i in range(days)]
    if "desired_stops" in supplied:
        counts = [needs.desired_stops]*days
    elif re.search(r"(?:总共|总计|整趟|全程|每天|每日).{0,10}(?:站|景点|地方)",req.message):
        counts = day_targets(req.message,days,normalize_needs(req.message,needs.destination).desired_stops)
    elif re.search(r"[一二两三四五六\d]\s*(?:站|个景点|处景点|个地方)",req.message):
        count = normalize_needs(req.message,needs.destination).desired_stops
        if day is None:
            counts = [count]*days
        else:
            counts[day-1] = count
    if "day_desired_stops" in supplied:
        for n,count in req.day_desired_stops.items():
            if not 1 <= n <= days or not 0 <= count <= 6:
                raise ValueError("指定日期的目标景点数无效")
            counts[n-1] = count
    return counts
