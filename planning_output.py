"""Render only selected, validated planning data; model prose is never POI evidence."""
import json
import re
from datetime import date, timedelta

from planning_core import PlaceScore, rank_places


def outputs(items):
    for item in items:
        value = getattr(item, "output", None)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                continue
        if hasattr(value, "model_dump"):
            value = value.model_dump()
        yield value


def chosen_days(items, task=None, days=1):
    if task is not None:
        return {k: v for k, v in task.selected.items() if 1 <= k <= days}
    from planning_task import PlanningTask
    fallback = PlanningTask(days)
    for value in outputs(items):
        if isinstance(value, dict) and "status" in value and "stops" in value:
            fallback.register(value, value.get("day_id"), value.get("scheduled_poi_ids"))
    return fallback.selected


def selected_routes(items, task=None, days=1):
    selected = chosen_days(items, task, days)
    if selected:
        return [route for day in sorted(selected) for route in selected[day].get("routes", [])]
    if task is not None and task.revisions:
        return []
    standalone = []
    for value in outputs(items):
        if isinstance(value, dict) and "status" in value and "stops" in value:
            continue
        candidates = value if isinstance(value, list) else [value]
        for route in candidates:
            if hasattr(route, "model_dump"):
                route = route.model_dump()
            if isinstance(route, dict) and {"distance", "mode", "origin", "destination"} <= route.keys():
                standalone.append(route)
    return standalone[-1:]


def render_reply(places, items, routes, requested, days=1, task=None):
    selected = chosen_days(items, task, days)
    if not places and not routes and not selected:
        weather = next((value for value in outputs(items) if isinstance(value, dict) and
                        {"city", "date", "weather_info", "temperature"} <= value.keys()), None)
        if weather:
            return (f"### 已查询天气\n- {weather['city']}：{weather['weather_info']}，"
                    f"{weather['temperature']}℃；发布时间：{weather['date']}。")
        if re.search(r"(?:你好|您好|嗨|hello|hi)[！!。\s]*$", requested.strip(), re.I):
            return "你好！告诉我目的地、天数，以及可选的预算和偏好，我可以帮你规划行程。"
        if re.search(r"(你能做什么|怎么使用|你是谁|介绍一下)", requested):
            return "我可以根据目的地查询并核验景点、餐厅和酒店，结合时间与预算规划路线。请告诉我目的地。"
        if task and task.planning_requested:
            lines=["## 行程尚未完成：本次未查得可核验的地点或可行路线。"]
            for number in range(1, days + 1):
                calendar_date=(date.fromisoformat(task.start_date) + timedelta(days=number - 1)).isoformat() if task.start_date else None
                lines.append(f"### 第 {number} 天{f'（{calendar_date}）' if calendar_date else ''}：未完成")
            return "\n".join(lines + task.notices)
        stated_days = re.search(r"\d+\s*天", requested)
        stated_budget = re.search(r"(?:总预算|预算)(?:为|是|约|[:：])?\s*\d+(?:\.\d+)?\s*元?", requested)
        return (f"目的地：____；游玩天数：{stated_days.group() if stated_days else '____'}（可选）；"
                f"预算与偏好：{stated_budget.group() if stated_budget else '____'}（可选）。\n"
                "请提供目的地；如果已经提供但尚未查到可靠地点，请稍后重试或补充城市。未核验的地点不能作为正式推荐。")

    verified = {p.poi_id: p for p in places}
    selected_ids = {stop.get("poi_id") for day in selected.values() for stop in day.get("stops", [])}
    score_by_id = {}
    for value in outputs(items):
        if isinstance(value, list):
            for row in value:
                if isinstance(row, dict) and "metrics" in row and "poi_id" in row:
                    try:
                        score = PlaceScore.model_validate(row)
                        score_by_id[score.poi_id] = score
                    except ValueError:
                        pass
    for day in selected.values():
        for row in day.get("score_details", []):
            try:
                score = PlaceScore.model_validate(row)
                score_by_id[score.poi_id] = score
            except ValueError:
                pass
    attractions = [p for p in places if p.category == "景点"]
    if attractions:
        preferences=(list(task.needs.interests)+list(task.needs.unknown_interests)
                     if task is not None and task.needs is not None else [])
        excluded=list(task.needs.excludes) if task is not None and task.needs is not None else []
        for score in rank_places(attractions,preferences,exclude_tags=excluded):
            score_by_id.setdefault(score.poi_id, score)

    lines = ["## 已核验地点与行程", "地点记录存在不代表实时营业或可入场；营业时间、门票与预约情况仍需确认。"]
    for day_id in range(1, max(1, days) + 1):
        if selected or (task is not None and (task.revisions or task.planning_requested)):
            day = selected.get(day_id)
            if day:
                calendar_date=f"（{day['travel_date']}）" if day.get("travel_date") else ""
                progress=day.get("completion_status","可行")
                lines.append(f"### 第 {day_id} 天{calendar_date}：{progress}")
                if progress=="部分完成" and task and task.needs:
                    requested=task.day_needs.get(day_id,task.needs).desired_stops
                    lines.append(f"- 用户希望 {requested} 站，实际核验并安排 {day.get('attraction_count',len(day.get('stops',[])))} 个景点。")
                    if task.failures.get(day_id):
                        lines.append("- 未完成原因："+task.failures[day_id])
                for stop in day.get("stops", []):
                    poi = verified.get(stop.get("poi_id"))
                    if poi is None:
                        continue
                    score = score_by_id.get(poi.poi_id)
                    detail = f"；评分 {score.total:.2f}；{score.reason}" if score else ""
                    lines.append(f"- {stop['arrival']}—{stop['departure']} {poi.name}（POI ID：{poi.poi_id}）{detail}")
                lines += [f"- {note}" for note in day.get("notices", [])]
                if day.get("removed"):
                    lines.append("- 未安排的可选地点：" + "、".join(day["removed"]))
            else:
                reason = task.failures.get(day_id, "尚未完成该日的实际路线与时间核验") if task else "尚未完成该日的实际路线与时间核验"
                calendar_date=(date.fromisoformat(task.start_date) + timedelta(days=day_id - 1)).isoformat() if task and task.start_date else None
                lines.append(f"### 第 {day_id} 天{f'（{calendar_date}）' if calendar_date else ''}：未完成\n- {reason}")
    candidate = [p for p in places if p.poi_id not in selected_ids]
    if candidate:
        lines.append("### 已查询候选地点（未安排入行程）")
        for p in candidate:
            score = score_by_id.get(p.poi_id)
            detail = f"；评分 {score.total:.2f}；{score.reason}" if score else ""
            lines.append(f"- {p.name}（{p.city}；POI ID：{p.poi_id}）{detail}")
    if routes:
        lines.append("### 已核验路线")
        lines += [f"- {r['origin']} → {r['destination']}：{r['mode']}，{r['duration']}，{r['distance']}" for r in routes]
    if task is not None:
        lines += [f"- {note}" for note in task.notices]
    return "\n".join(lines)

