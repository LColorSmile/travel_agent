import os
import sys
import json
import time
import uuid
import threading
import logging
import math
import re
import asyncio
from dataclasses import replace
from datetime import date
from io import BytesIO
#保证能 import 到同目录下的 AgentFirst（用 uvicorn 启动时不一定把它加到 sys.path）
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse,Response
from pydantic import BaseModel
from agents import Agent,OpenAIChatCompletionsModel,Runner,RunHooks,MaxTurnsExceeded
from types import SimpleNamespace
import requests
from PIL import Image, ImageDraw

#复用 AgentFirst.py 里已经建好的客户端、模型名和天气查询工具
from AgentFirst import client,MODEL_NAME,SearchWeather
from travel_tools import AMAP_KEY
#旅行规划额外用到景点、美食、住宿查询
from travel_tools import (SearchAttractions,SearchFood,SearchHotel,SearchPlaces,RankAttractions,PlanRoute,PlanDayRoute,
                          DayRouteResult,start_poi_verification,stop_poi_verification,
                          get_poi_photo_results,get_verified_places,set_budget_context,reset_budget_context,
                          start_map_metrics,get_map_metrics,reset_map_metrics,
                          set_must_visit_context,reset_must_visit_context,user_requires_place,
                          set_destination_context,reset_destination_context,
                          _search_poi,lookup_poi_id)
from planning_core import Expense, BudgetResult, evaluate_budget, VerifiedPlace
from planning_task import (PlanningTask, start_task, stop_task, CallLimitReached,
                           reserve_call, publish_task, reserve_display_map)
from planning_output import render_reply, selected_routes, outputs
from trip_needs import (normalize_needs, run_base_search, run_targeted_search,
                        resolve_fixed_order, matches_named_landmark)
from trip_selection import select_day, plan_quality, _config_int as _combination_limit
from trip_multiday import (allocate_days, day_requirements, revalidate_retained,
                           build_daily_needs)
from trip_revision import EDIT, inherit, revise, duration, revised_targets

logger = logging.getLogger(__name__)


class PlanningHooks(RunHooks):
    async def on_llm_start(self, context, agent, system_prompt, input_items):
        reserve_call("model")

class ChatRequest(BaseModel):
    message:str
    user_id:str='user'
    #带上会话 id 就把这条对话接着存进那个会话；留空后端自动新建一个
    session_id:str=''
    budget_yuan:float|None=None
    people:int=1
    days:int=1
    nights:int|None=None
    rooms:int=1
    expenses:list[Expense]=[]
    ticket_prices_yuan:dict[str,float]={}
    include_round_trip:bool=False
    must_visit_poi_ids:list[str]=[]
    destination:str|None=None
    start_date:str|None=None
    interest_tags:list[str]=[]
    excluded_tags:list[str]=[]
    transport_mode:str|None=None
    intensity:str|None=None
    desired_stops:int|None=None
    fixed_order_poi_ids:list[str]=[]
    start_time:str|None=None
    end_time:str|None=None
    stay_minutes:int|None=None
    day_desired_stops:dict[int,int]={}
    day_must_visit_poi_ids:dict[int,list[str]]={}
    repeat_poi_ids:list[str]=[]

# ---------- 会话存储 ----------
#历史对话存成一个本地 json 文件（sessions.json），不引数据库，够用也好讲清原理。
#换 SQLite 只是把 _db_load/_db_save 两个函数换掉，上面业务代码不用动。
BASE_DIR =os.path.dirname(os.path.abspath(__file__))
SESSIONS_FILE =os.path.join(BASE_DIR,"sessions.json")
_db_lock =threading.Lock()

def _db_load():
    if not os.path.exists(SESSIONS_FILE):
        return {}
    try:
        with open(SESSIONS_FILE,"r",encoding="utf-8") as f:
            data =json.load(f)
        if not isinstance(data,dict):
            raise ValueError("会话文件结构无效")
        return data
    except (OSError,ValueError,UnicodeError) as exc:
        # Never replace a damaged private history with an empty database.
        logger.error("Local session read failed: %s",type(exc).__name__)
        raise HTTPException(status_code=503,detail="本地会话文件无法读取；为保护历史记录已暂停写入，请检查或备份后修复。") from exc

def _db_save(db):
    #先写临时文件再整体替换，避免写到一半崩掉把历史全丢了
    tmp =SESSIONS_FILE+".tmp"
    with open(tmp,"w",encoding="utf-8") as f:
        json.dump(db,f,ensure_ascii=False,indent=2)
    os.replace(tmp,SESSIONS_FILE)

def _new_session(db,title="新对话"):
    sid =uuid.uuid4().hex[:12]
    now =time.time()
    db[sid]={"id":sid,"title":title,"created_at":now,"updated_at":now,"messages":[]}
    return sid

#旅行规划智能体：四个工具都挂上去，由它自己决定什么时候调哪个
travel_agent=Agent(
    name='travel_agent',
    instructions=(
        '你是「旅行规划大师」智能体，帮用户规划行程、推荐景点美食住宿、查询目的地天气。\n'
        '可用工具：\n'
        '- 问天气 -> SearchWeather\n'
        '- 列景点、安排行程 -> SearchAttractions\n'
        '- 推荐吃什么 -> SearchFood\n'
        '- 推荐住哪里 -> SearchHotel\n'
        '- 完整行程的景点、餐饮和住宿联合查询 -> SearchPlaces\n'
        '- 景点筛选与无偏好排序 -> RankAttractions\n'
        '- 两地之间怎么走、多远、坐什么车、顺不顺路 -> PlanRoute\n'
        '- 某一天多地点行程的顺序、逐段路程和时间校验 -> PlanDayRoute\n'
        '重要规则：\n'
        '1. 提到的景点、餐厅、酒店必须是工具查回来的真实数据，不许凭印象编造，'
        '查不到就直说查不到。\n'
        '2. 只要用户问到两点之间的距离、路线、交通方式，**必须调用 PlanRoute**，'
        '不要用自己的地理知识估算步行时间和距离。\n'
        '3. 用户请求制定具体旅游计划或安排行程时，先确认目的地。'
        '若当前消息和本次对话历史均没有明确的城市、地区或景点，只给简短的填写模板：'
        '目的地：____；出行天数：____（可选）；预算和偏好：____（可选）。'
        '用户已经提供的天数、预算可原样填写，未提供的项目留空；不要把用户提供的信息称为默认值。'
        '请用户补充目的地，不要自行选择城市，也不要生成默认方案、景点、路线或每日行程。'
        '如果目的地已明确，但天数等关键信息缺失，可追问；不要把假设写成确定的计划。\n'
        '4. 回答用中文，用 Markdown 组织：## 小标题、**加粗**要点、- 列表，'
        '涉及费用或行程安排时用表格。\n'
        '5. 制定每日多地点行程时：先用 SearchPlaces 或按需使用地点搜索工具找到真实地点，'
        'PlanDayRoute 的每站必须填写地点工具原样返回的 name 和 poi_id，不可自行编造、改写 ID，'
        '历史回答中提过的地点也须在本轮重新查询；没有可核验 POI ID 时标为待确认。'
        '按邻近区域初排每一天的真实地点及建议停留时长；逐天调用 PlanDayRoute 校验相邻路段。'
        '选景点前调用 RankAttractions；未给偏好时传空偏好。分数只使用已取得的指标，缺失价格不等于免费。'
        '把工具最终返回的顺序和到离时间写进当天行程，不要把被移除的可选地点继续写作已安排。'
        '用户明确的必去点须标记 required，不可为了凑时长移除；用户指定先后顺序时设置 fixed_order。'
        '若 PlanDayRoute 返回“无法排下”或“待确认”，如实说明哪天的哪些安排尚未核实，'
        '不能声称已验证可行；若无法调用工具，也不能声称已核验路线。'
        '默认 09:00–18:00 和未指定的停留分钟数仅是规划假设，须在回答里明确标注；'
        '营业时间、预约和排队未核验，不要写成已核实。\n'
        '6. 单独询问两地怎么走时调用 PlanRoute。调用路线工具之后正文不必重复逐段导航步骤，'
        '页面会用卡片展示路线；正文仍需给出每日顺序、时段及待确认事项。'
    ) + "\nPlanDayRoute 必须传 day_id（1 至用户要求的天数）；调整同一天时沿用 day_id，不要把候选版本当作新的一天。",
    tools=[SearchWeather,SearchAttractions,SearchFood,SearchHotel,SearchPlaces,RankAttractions,PlanRoute,PlanDayRoute],
    model=OpenAIChatCompletionsModel(model=MODEL_NAME,openai_client=client)
)

app=FastAPI(title="旅行规划大师智能体")
@app.get("/")
def home():
    return FileResponse(os.path.join(BASE_DIR, "index.html"))


def _extract_routes(items):
    return selected_routes(items)


def _route_verification_note(items, reply):
    """模型漏调工具或忽略失败状态时，服务端仍标明未核验的行程。"""
    results=[]
    for item in items:
        out=getattr(item,"output",None)
        if isinstance(out,str):
            try:
                out=json.loads(out)
            except (ValueError,TypeError):
                continue
        if isinstance(out,DayRouteResult):
            out=out.model_dump()
        if isinstance(out,dict) and "routes" in out and "status" in out:
            results.append(out)
    failed=[item for item in results if item["status"] != "可行"]
    if failed:
        reasons=[(item.get("notices") or [item["status"]])[-1] for item in failed]
        return "\n\n**路线核验提示：**" + "；".join(reasons)
    day_headers=set(re.findall(r"第\s*(?:\d+|[一二三四五六七八九十]+)\s*天", reply))
    if day_headers and len(results) < len(day_headers):
        return "\n\n**路线核验提示：**部分日期尚未完成逐段路线查询与时间校验，请将相应安排视作草案。"
    return ""


def _grounded_reply(model_reply, places, items, routes, requested, days=1):
    """Compatibility entry point: model text never proves a specific place."""
    return render_reply(places, items, routes, requested, days)


@app.post("/chat")
async def chat(req:ChatRequest):
    started_at=time.monotonic()
    supplied_fields=set(req.model_fields_set)
    is_adjustment=bool(EDIT.search(req.message))
    prior_plan=None
    if is_adjustment and req.session_id:
        with _db_lock:
            existing=_db_load().get(req.session_id,{})
            prior_plan=next((m for m in reversed(existing.get("messages",[]))
                             if m.get("role")=="bot" and m.get("plan_id") and
                             m.get("is_plan",bool(m.get("selected_days")))),None)
    previous_input=prior_plan.get("planning_input",{}) if prior_plan else {}
    req=inherit(req,previous_input,supplied_fields)
    effective_message=req.message
    # Explicit budget in ordinary text is supported; detailed prices require user supplied structured data.
    budget_match=re.search(r"(?:总预算|预算)(?:为|是|约|[:：])?\s*(\d+(?:\.\d+)?)\s*元?",req.message)
    budget_yuan=(float(budget_match.group(1)) if budget_match and
                 "budget_yuan" not in supplied_fields else req.budget_yuan)
    stated_days=duration(req.message)
    planning_days=req.days if "days" in supplied_fields or stated_days is None else stated_days
    if not 1 <= planning_days <= 30:
        raise HTTPException(status_code=422,detail="游玩天数需在 1 至 30 天之间")
    date_match=re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?",req.message)
    stated_date=req.start_date
    if date_match and "start_date" not in supplied_fields:
        stated_date="-".join(f"{int(v):02d}" if i else v for i,v in enumerate(date_match.groups()))
    try:
        start_date=date.fromisoformat(stated_date).isoformat() if stated_date else None
    except ValueError as exc:
        raise HTTPException(status_code=422,detail="旅游开始日期应为有效的 YYYY-MM-DD") from exc
    destination_match=re.search(r"目的地\s*[:：]\s*([\u4e00-\u9fff]{2,6})(?:\s|[,，。；;]|$)",effective_message)
    if destination_match is None:
        destination_match=re.search(r"(?:去|到)([\u4e00-\u9fff]{2,5}?)(?:旅游|游玩|玩|景点|[一二两三四五六七\d]+天)",effective_message)
    if destination_match is None:
        destination_match=re.search(r"^([\u4e00-\u9fff]{2,5}?)(?:一日游|两日游|二日游|三日游|\d+日游|[一二两三四五六七\d]+天(?:旅游|游玩|行程))",effective_message.strip())
    if destination_match is None:
        destination_match=re.search(r"^([\u4e00-\u9fff]{2,5})[，,。；; ]+\s*先",req.message)
    destination=req.destination
    if destination_match and "destination" not in supplied_fields and not (previous_input and EDIT.match(destination_match[1])):
        destination=destination_match.group(1)
    planning_requested=bool(destination and (previous_input or re.search(
        r"规划|行程|旅游|游玩|(?:[一二两三四五六七八九]|\d+)日游|路线|安排|调整|修改|重排|必去|必须去|一定要去|先.+(?:再|然后|接着)",req.message)))
    if not destination and re.search(r"(?<!优)先.+(?:再|然后|接着)|(?<!不)必去|必须去|一定要去",req.message):
        raise HTTPException(422,"请提供目的地城市，以便核验指定地点与访问顺序")
    adjustment_day=None
    daily_changes={}
    needs=None
    if planning_requested:
        try:
            req,adjustment_day,daily_changes=revise(req,previous_input,supplied_fields,
                                                      planning_days,destination)
            if previous_input:
                # Parse local changes separately. The saved text keeps landmark/date
                # bindings without leaking the new day's mode or hours to other days.
                effective_message=previous_input["message"]
                if re.search(r"必去|必须去|一定要去|先.+(?:再|然后|接着)",req.message):
                    effective_message+="；"+req.message
            needs=normalize_needs(effective_message,destination,interests=req.interest_tags,
                excludes=req.excluded_tags,mode=req.transport_mode,intensity=req.intensity,
                budget_yuan=budget_yuan,people=req.people,
                required_ids=list(dict.fromkeys([*req.must_visit_poi_ids,
                   *(key for ids in req.day_must_visit_poi_ids.values() for key in ids)])),
                fixed_ids=req.fixed_order_poi_ids,desired_stops=req.desired_stops,
                start_time=req.start_time,end_time=req.end_time,stay_minutes=req.stay_minutes)
            if previous_input or "interest_tags" in supplied_fields or "excluded_tags" in supplied_fields:
                prefs=normalize_needs("",destination,interests=req.interest_tags,excludes=req.excluded_tags)
                if "interest_tags" in supplied_fields or req.interest_tags or previous_input.get("resolved_interests"):
                    needs=replace(needs,interests=prefs.interests,unknown_interests=prefs.unknown_interests)
                if "excluded_tags" in supplied_fields or req.excluded_tags:
                    needs=replace(needs,excludes=prefs.excludes)
            if previous_input and planning_days==1:
                from trip_revision import daily_override
                needs=daily_override(needs,daily_changes.get(1,{}))
                count=revised_targets(req,previous_input,supplied_fields,1,needs,adjustment_day)[0]
                needs=replace(needs,desired_stops=max(1,count))
        except ValueError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
    targets=None
    per_day={1:needs} if needs else {}
    if needs and planning_days>1:
        try:
            targets=revised_targets(req,previous_input,supplied_fields,planning_days,needs,adjustment_day)
            requirements=day_requirements(needs,effective_message,planning_days,req.day_must_visit_poi_ids)
            needs=replace(needs,desired_stops=max(1,max(targets)),trip_stops=sum(targets))
            per_day=build_daily_needs(needs,requirements,targets,daily_changes)
        except ValueError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
    try:
        budget_result=None
        if any(not math.isfinite(value) or value<0 for value in req.ticket_prices_yuan.values()):
            raise ValueError("门票价格必须为非负有限数")
        if req.nights is not None and not 0<=req.nights<=60:
            raise ValueError("住宿晚数无效")
        if not 1<=req.people<=100 or not 1<=req.rooms<=100:
            raise ValueError("出行人数或房间数量无效")
        if budget_yuan is not None:
            categories={e.category for e in req.expenses}
            nights=req.nights if req.nights is not None else max(0,planning_days-1)
            expenses=req.expenses + [Expense(category=category,label=f"{category}价格",
                        certainty="不适用" if category=="其他" or (category=="住宿" and nights==0)
                        else "未知") for category in ("住宿","餐饮","交通","门票","其他")
                        if category not in categories]
            budget_result=evaluate_budget(budget_yuan,req.people,planning_days,
                                          nights,
                                          expenses,req.rooms,req.include_round_trip)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    parse_ms=(time.monotonic()-started_at)*1000
    #先落库：拿到会话（没有就新建），把用户这条消息存进去
    with _db_lock:
        db =_db_load()
        sid =req.session_id
        if sid not in db:
            sid =_new_session(db)
        s =db[sid]
        history = [
            {"role": "assistant" if m.get("role") == "bot" else "user", "content": m["content"]}
            for m in s.get("messages", []) if m.get("role") in ("user", "bot")
        ][-20:]
        s["messages"].append({"role":"user","content":req.message,"routes":[],"time":time.time()})
        #会话标题就用第一条提问，方便回头认出是哪次对话
        if len(s["messages"])==1:
            s["title"]=req.message[:18]+("…" if len(req.message)>18 else "")
        s["updated_at"]=time.time()
        _db_save(db)

    #马上把客户发的信息传给智能体
    #Runner.run 是协程，所以这里的 chat 也要是 async def
    #注意放在锁外面跑：一次对话可能几十秒，别把写锁一直占着
    task=PlanningTask(max(1, min(planning_days, 30)),start_date=start_date,
                      planning_requested=planning_requested,
                      replaces_plan_id=prior_plan.get("plan_id") if prior_plan else None)
    task.needs=needs
    task.phase_ms["need_parse"]=parse_ms
    task.day_needs=per_day
    task.previous_targets=dict(enumerate(previous_input.get("resolved_targets",[]),1))
    if previous_input and not task.previous_targets:
        from trip_multiday import day_targets
        old_counts=day_targets(previous_input["message"],previous_input["days"],
                               previous_input.get("desired_stops") or 2,
                               {int(k):v for k,v in previous_input.get("day_desired_stops",{}).items()})
        task.previous_targets=dict(enumerate(old_counts,1))
    task.retained_time_changed=bool(previous_input and ({"start_time","end_time","stay_minutes"}
                                  & supplied_fields or re.search(r"\d:\d\d",req.message)))
    snapshots={}
    if prior_plan and prior_plan.get("verified_selected_places"):
        for snapshot in prior_plan["verified_selected_places"]:
            try:
                task.retained_places.append(VerifiedPlace.model_validate(snapshot))
            except ValueError:
                continue
        for old_day in prior_plan.get("selected_days", []):
            number=old_day.get("day_id")
            if isinstance(number,int) and 1<=number<=planning_days and old_day.get("status")=="可行":
                snapshot=dict(old_day,plan_id=task.plan_id,source_plan_id=prior_plan["plan_id"])
                snapshots[number]=snapshot
    available_for_tickets=(budget_yuan-budget_result.known_total-budget_result.estimated_total
                           if budget_result else None)
    explicit_ticket=any(e.category=="门票" for e in req.expenses)
    selection_prices={} if explicit_ticket else dict(req.ticket_prices_yuan)
    task.ticket_prices=selection_prices
    if explicit_ticket and req.ticket_prices_yuan:
        task.notices.append("已填写整趟门票费用，逐景点报价未再次累计；请确认两者覆盖范围是否相同。")
    task.ticket_available=available_for_tickets
    task.repeat_ids=set(req.repeat_poi_ids)
    task.ticket_known_available=(budget_yuan-budget_result.known_total if budget_result else None)
    if budget_result:
        task.record("budget",{"stage":"before_selection","total":budget_yuan,
                    "known":budget_result.known_total,"estimated_reserve":budget_result.estimated_total,
                    "ticket_available_expected":available_for_tickets,"unknown":budget_result.unknown,
                    "not_applicable":budget_result.not_applicable,"nights_assumed":req.nights is None})
    # No historical row becomes displayable until it has passed this turn's
    # constraints. Run this before any fallible network or model operation.
    if snapshots and needs:
        snapshot_needs={d:resolve_fixed_order(n,effective_message,task.retained_places)
                        for d,n in per_day.items()}
        revalidate_retained(task,snapshot_needs,selection_prices,available_for_tickets,snapshots)
    task_token=start_task(task)
    poi_token=start_poi_verification()
    metrics_token=start_map_metrics()
    must_visit_token=set_must_visit_context(req.must_visit_poi_ids,req.message)
    destination_token=set_destination_context(destination)
    budget_token=set_budget_context(available_for_tickets,req.people,selection_prices) if budget_yuan is not None else None
    try:
        if needs is not None:
            phase_started=time.monotonic()
            task.quality_fn=lambda entry: plan_quality(
                entry,task.day_needs.get(entry.get("day_id"),task.needs),
                {p.poi_id:p for p in get_verified_places()},task.ticket_prices)
            search_needs=replace(needs,interests=tuple(dict.fromkeys(
                tag for daily in per_day.values() for tag in daily.interests)))
            task.notices.extend(await asyncio.to_thread(run_base_search,search_needs,_search_poi,
                                                  lookup_poi_id,get_verified_places,task))
            task.phase_ms["candidate_search"]=(time.monotonic()-phase_started)*1000
            phase_started=time.monotonic()
            needs=resolve_fixed_order(needs,effective_message,get_verified_places())
            task.needs=needs
            if planning_days==1:
                task.day_needs[1]=needs
                if task.selected:
                    revalidate_retained(task,{1:needs},selection_prices,available_for_tickets)
            if planning_days>1:
                requirements=day_requirements(needs,effective_message,planning_days,
                                               req.day_must_visit_poi_ids)
                await asyncio.to_thread(allocate_days,needs,effective_message,planning_days,
                    get_verified_places(),task,selection_prices,available_for_tickets,
                    targets,requirements,{adjustment_day} if adjustment_day else None,
                    daily_changes)
            elif get_verified_places():
                decision=await asyncio.to_thread(select_day,needs,get_verified_places(),task,
                                     selection_prices,available_for_tickets,req.message)
                if (decision.chosen is None or decision.chosen.get("completion_status")!="完成") and (
                    not any(row.get("code") in ("TARGETED_SEARCH","SECOND_PAGE_SEARCH")
                            for row in task.diagnostics["termination"]) and
                    not any(row.get("stage")=="minimum_dwell" for row in task.diagnostics["termination"]) and
                    task.route_checks<_combination_limit("PLANNING_MAX_COMBINATION_CHECKS",6) and
                    task.map_calls<task.max_map_calls-task.route_reserve):
                    previous={p.poi_id for p in get_verified_places()}
                    task.notices.extend(await asyncio.to_thread(run_targeted_search,needs,_search_poi,
                                                               get_verified_places,task))
                    if {p.poi_id for p in get_verified_places()}-previous:
                        decision=await asyncio.to_thread(select_day,needs,get_verified_places(),task,
                                             selection_prices,available_for_tickets,req.message)
                if decision.chosen is None or decision.chosen.get("completion_status")!="完成":
                    task.failures[1]=decision.reason
        if needs is not None:
            task.phase_ms["selection"]=(time.monotonic()-phase_started)*1000
        selected_now=task.selected.get(1) if needs is not None else None
        completed=bool(all(task.selected.get(day,{}).get("completion_status")=="完成"
                           for day in range(1,planning_days+1))) if needs else False
        impossible_by_dwell=bool(needs and any(row.get("stage")=="minimum_dwell"
                           for row in task.diagnostics["termination"]))
        # The model cannot establish missing landmark identity once deterministic
        # search is exhausted. Avoid unsupported substitutions and wasted calls.
        unresolved_landmark=bool(needs and needs.required_names and
            task.search_calls>=task.max_search_calls and any(
                not any(matches_named_landmark(p,name,needs.destination) for p in get_verified_places())
                for name in needs.required_names))
        if (completed or unresolved_landmark or (planning_days>1 and needs is not None) or
                (impossible_by_dwell and selected_now)) and not (
                            needs.wants_food or needs.wants_hotel or needs.unknown_interests or
                              "天气" in req.message):
            result=SimpleNamespace(final_output="",new_items=[],raw_responses=[])
        else:
            phase_started=time.monotonic()
            try:
                result=await Runner.run(travel_agent,history + [{"role":"user","content":req.message}],
                                        hooks=PlanningHooks(), max_turns=task.max_model_calls)
            finally:
                task.phase_ms["model"]=(time.monotonic()-phase_started)*1000
        for out in outputs(result.new_items):
            if isinstance(out,dict) and "status" in out and "stops" in out and not out.get("plan_id"):
                task.register(out,out.get("day_id"),
                              [stop.get("poi_id","") for stop in out.get("stops",[])])
        if needs is not None and planning_days==1 and not completed and not impossible_by_dwell and get_verified_places():
            decision=await asyncio.to_thread(select_day,needs,get_verified_places(),task,
                                 selection_prices,available_for_tickets,req.message)
            if task.selected.get(1,{}).get("completion_status")!="完成":
                task.notices.append(decision.reason)
                if decision.chosen is None:
                    task.failures[1]=decision.reason
                elif decision.chosen.get("completion_status")!="完成":
                    task.failures[1]=decision.reason
        poi_photos=get_poi_photo_results()
        verified_places=get_verified_places()
        map_metrics=get_map_metrics()
    except (CallLimitReached, MaxTurnsExceeded) as exc:
        task.notices.append(str(exc))
        result=SimpleNamespace(final_output="",new_items=[],raw_responses=[])
        poi_photos=get_poi_photo_results()
        verified_places=get_verified_places()
        map_metrics=get_map_metrics()
    except Exception as exc:
        # Avoid logging request headers or URLs, which may contain API keys.
        status = getattr(exc, "status_code", None)
        logger.error("Chat upstream failed: type=%s status=%s", type(exc).__name__, status)
        if task.planning_requested:
            task.notices.append("本轮规划服务异常，仅保留符合当前要求的已核验行程。")
            result=SimpleNamespace(final_output="",new_items=[],raw_responses=[])
            poi_photos=get_poi_photo_results()
            verified_places=get_verified_places()
            map_metrics=get_map_metrics()
        else:
            with _db_lock:
                db =_db_load()
                if sid in db:
                    messages =db[sid].get("messages",[])
                    if messages and messages[-1].get("role") == "user" and messages[-1].get("content") == req.message:
                        messages.pop()
                        if not messages:
                            db.pop(sid)
                        _db_save(db)
            if status in (401, 403):
                detail = "模型服务鉴权失败，请检查 DeepSeek API Key"
            elif status == 402:
                detail = "模型服务余额不足，请检查 DeepSeek 账户额度"
            elif status == 429:
                detail = "模型服务请求过于频繁，请稍后再试"
            elif isinstance(status, int) and status >= 500:
                detail = "模型服务暂时不可用，请稍后再试"
            elif status == 400:
                detail = "模型服务拒绝了请求，请查看服务器日志中的错误类型"
            elif "Connection" in type(exc).__name__ or "Timeout" in type(exc).__name__:
                detail = "无法连接模型服务，请检查服务器网络连接"
            else:
                detail = "聊天服务处理失败，请查看服务器日志中的错误类型"
            raise HTTPException(status_code=502, detail=detail) from exc
    finally:
        stop_task(task_token)
        stop_poi_verification(poi_token)
        reset_map_metrics(metrics_token)
        reset_must_visit_context(must_visit_token)
        reset_destination_context(destination_token)
        if budget_token is not None:
            reset_budget_context(budget_token)
    output_started=time.monotonic()
    day_outcomes=[task.selected[day] for day in sorted(task.selected)]
    if prior_plan:
        # Even an unexpected upstream exception must preserve identity/evidence
        # for unaffected days and count each retained ticket exactly once.
        by_id={p.poi_id:p for p in verified_places}
        for row in day_outcomes:
            if row.get("source_plan_id"):
                for p in task.retained_places:
                    if p.poi_id in row.get("scheduled_poi_ids",[]):
                        by_id.setdefault(p.poi_id,p)
        verified_places=list(by_id.values())
        earlier_ids={row.get("poi_id") for row in prior_plan.get("verified_selected_places",[])}
        current_ids={row.get("poi_id") for row in poi_photos}
        kept_ids={stop.get("poi_id") for day in day_outcomes for stop in day.get("stops",[])}
        verified_places=[place for place in verified_places if
                         place.poi_id not in earlier_ids or place.poi_id in current_ids or
                         place.poi_id in kept_ids]
    # Standalone navigation output cannot substitute for an unverified itinerary.
    routes=[] if planning_requested and not day_outcomes else selected_routes(
        result.new_items,task,planning_days)
    reply=render_reply(verified_places,result.new_items,routes,req.message,planning_days,task)
    for day in day_outcomes:
        for warning in day.get("quality",{}).get("experience_warnings",[]):
            reply+="\n- 体验提示："+warning+"；这是建议阈值，请按实际体力调整。"
    scheduled_ids=set()
    for out in day_outcomes:
        scheduled_ids.update(stop.get("poi_id") for stop in out.get("stops",[]))
    missed=([name for name in needs.required_names if not any(
             matches_named_landmark(p,name,needs.destination) and p.poi_id in scheduled_ids
             for p in verified_places)] if needs and needs.required_names else
            [p.name for p in verified_places if user_requires_place(
                p,set(req.must_visit_poi_ids),req.message) and p.poi_id not in scheduled_ids])
    if missed:
        reply+="\n\n**必去地点尚未安排或路线未核验：**"+"、".join(dict.fromkeys(missed))
    unchecked_ids=((set(req.must_visit_poi_ids)|
                   {key for ids in req.day_must_visit_poi_ids.values() for key in ids})-
                  {p.poi_id for p in verified_places})
    if unchecked_ids:
        reply+="\n\n**另有用户指定的必去 POI ID 未经本轮高德查询核验，不计入可行行程。**"
    if budget_result:
        from collections import Counter
        selected_ids_for_budget=Counter(stop.get("poi_id") for day in day_outcomes
                                        for stop in day.get("stops",[]))
        ticket_expenses=[]
        if not any(e.category=="门票" for e in req.expenses):
            for place in verified_places:
                if place.category=="景点" and place.poi_id in selected_ids_for_budget:
                    price=req.ticket_prices_yuan.get(place.poi_id)
                    ticket_expenses.append(Expense(category="门票",label=place.name,
                                                   unit_price=price,certainty="已知" if price is not None else "未知",
                                                   source="用户" if price is not None else "未提供",unit="每人",
                                                   occurrences=selected_ids_for_budget[place.poi_id],
                                                   expense_id="ticket:"+place.poi_id))
        if ticket_expenses:
            known_expenses=[e for e in expenses if e.label!="门票价格"]
            budget_result=evaluate_budget(budget_yuan,req.people,planning_days,
                                          req.nights if req.nights is not None else max(0,planning_days-1),
                                          known_expenses+ticket_expenses,req.rooms,req.include_round_trip)
        task.record("budget",{"stage":"final","status":budget_result.status,
                    "known":budget_result.known_total,"estimated":budget_result.estimated_total,
                    "expected_remaining":budget_result.estimated_remaining,
                    "unknown":budget_result.unknown,"not_applicable":budget_result.not_applicable})
        reply+=("\n\n### 整趟预算核对\n"
                f"- 状态：{budget_result.status}；总预算 {budget_result.total_budget:.2f} 元；"
                f"已知 {budget_result.known_total:.2f} 元；估算 {budget_result.estimated_total:.2f} 元。\n"
                f"- 预计剩余可分配 {budget_result.estimated_remaining:.2f} 元（未知费用未计入）。\n"
                f"- 价格未知：{'、'.join(budget_result.unknown) or '无'}。\n"
                f"- 不适用：{'、'.join(budget_result.not_applicable) or '无'}。\n"
                +("- 住宿晚数按天数减一估算，需用户确认。\n" if req.nights is None and planning_days>1 else "")
                +"\n".join("- "+note for note in budget_result.notices))
    # 照片作为页面元数据返回，不进入模型上下文。只展示核验后正文中的地点。
    if budget_result is None and prior_plan and prior_plan.get("budget"):
        old_ids={stop.get("poi_id") for old_day in prior_plan.get("selected_days",[])
                 for stop in old_day.get("stops",[])}
        latest_ids={stop.get("poi_id") for day in day_outcomes for stop in day.get("stops",[])}
        if old_ids==latest_ids:
            budget_result=BudgetResult.model_validate(prior_plan["budget"])
            reply+="\n\n- 沿用前一有效方案的预算核对；价格与营业状况未重新验证。"
        else:
            reply+="\n\n- 景点组合已变化，原方案预算不能直接沿用；费用需重新核对。"
    selected_ids={stop.get("poi_id") for day in day_outcomes for stop in day.get("stops",[])}
    places=sorted(
        (dict(p, planning_status="已安排" if p.get("poi_id") in selected_ids else "已查询候选")
         for p in poi_photos if p.get("poi_id") in selected_ids or
         (not day_outcomes and p["name"] in reply)),
        key=lambda p: reply.find(p["name"]),
    )
    if prior_plan:
        photo_ids={p.get("poi_id") for p in places}
        for photo in prior_plan.get("places",[]):
            if photo.get("poi_id") in selected_ids and photo.get("poi_id") not in photo_ids:
                places.append(dict(photo,planning_status="已安排"))
                photo_ids.add(photo.get("poi_id"))
    #单段路线和每日校验的多段路线统一交给前端，地图按实际查到的路段绘制。
    if routes:
        logger.info("Verified route segments=%d",len(routes))

    goals_for_history=targets or ([needs.desired_stops] if needs else [])
    #再把智能体的回答存进同一个会话
    with _db_lock:
        db =_db_load()
        if sid in db:
            db[sid]["messages"].append(
                {"role":"bot","content":reply,"routes":routes,"places":places,"plan_id":task.plan_id,
                 "selected_days":day_outcomes,"replaces_plan_id":task.replaces_plan_id,
                 "verified_selected_places":[p.model_dump() for p in verified_places
                     if p.poi_id in selected_ids],
                 "budget":budget_result.model_dump() if budget_result else None,
                 "is_plan":planning_requested,"destination":destination,"requested_days":planning_days,
                 "planning_input":dict(req.model_dump(exclude={"session_id","user_id","message"}),
                                       message=effective_message,budget_yuan=budget_yuan,days=planning_days,
                                       start_date=start_date,destination=destination,
                                       daily_changes=daily_changes,
                                       resolved_targets=goals_for_history,
                                       resolved_interests=bool(needs),
                                       interest_tags=list(needs.interests+needs.unknown_interests) if needs else [],
                                       excluded_tags=list(needs.excludes) if needs else []),"time":time.time()}
            )
            db[sid]["updated_at"]=time.time()
            _db_save(db)

    model_responses=getattr(result,"raw_responses",None)
    route_stats=[day.get("statistics",{}) for day in day_outcomes if day.get("status")=="可行"]
    preference_scores=[row["metrics"]["preference"] for day in day_outcomes
                       for row in day.get("score_details",[])
                       if isinstance(row,dict) and "preference" in row.get("metrics",{})]
    candidates=map_metrics.get("search_candidates",0)
    metrics={"elapsed_ms":int((time.monotonic()-started_at)*1000),
             "map_calls":map_metrics.get("map_calls",0), "map_ms":map_metrics.get("map_ms",0),
             "route_reused":map_metrics.get("route_reused",0),
             "search_calls":task.search_calls,"search_history":task.search_history,
             "search_query_reused":task.search_reused,"route_checks":task.route_checks,
             "combination_reused":task.combination_reused,
             "local_combinations":task.local_combinations,
             "combination_quality":{str(day):row.get("quality") for day,row in task.selected.items()},
             "model_calls":max(task.model_calls,len(model_responses) if model_responses is not None else 0),
             "model_call_limit":task.max_model_calls,"map_call_limit":task.max_map_calls,
             "place_verification_rate":round(map_metrics.get("search_verified",0)/candidates,4) if candidates else None,
             "preference_match_rate":round(sum(preference_scores)/len(preference_scores),4) if preference_scores else None,
             "time_feasibility_rate":round(len(route_stats)/planning_days,4) if task.revisions else None,
             "traffic_before_seconds":sum(s.get("original_traffic_seconds") or 0 for s in route_stats
                                          if s.get("original_traffic_seconds") is not None),
             "traffic_after_seconds":sum(s.get("final_traffic_seconds") or 0 for s in route_stats
                                         if s.get("original_traffic_seconds") is not None),
             "selected_traffic_seconds":sum(s.get("final_traffic_seconds") or 0 for s in route_stats),
             "budget_status":budget_result.status if budget_result else None,
             "combination_adjusted_days":sum(bool(s.get("combination_adjusted")) for s in route_stats)}
    from collections import Counter
    from place_quality import site_profile
    chosen_places=[p for p in verified_places if p.poi_id in selected_ids]
    from collections import Counter as _Counter
    visits=_Counter(stop.get("poi_id") for day in day_outcomes for stop in day.get("stops",[]))
    unexpected_repeats={key:count for key,count in visits.items()
                        if count>1 and key not in task.repeat_ids}
    goals=targets if targets else [needs.desired_stops] if needs else []
    expected_stops=sum(goals)
    completion_ratio=(round(sum(min(task.selected.get(day,{}).get("attraction_count",0),goal)
                           for day,goal in enumerate(goals,1))/expected_stops,4)
                      if expected_stops else None)
    quality_values=[row.get("quality",{}).get("total") for row in day_outcomes]
    quality_values=[score for score in quality_values if isinstance(score,(int,float))]
    trip_quality=(round(max(0,.65*sum(quality_values)/planning_days+
                     .35*(completion_ratio or 0)-.1*len(unexpected_repeats)-
                     (.1 if budget_result and budget_result.status in ("超预算","估算超预算") else 0)),6)
                  if needs else None)
    metrics["trip_quality"]={"score":trip_quality,"completion_ratio":completion_ratio,
                             "unexpected_repeats":unexpected_repeats,
                             "daily_scores":quality_values,"budget_status":metrics["budget_status"]}
    task.record("final",{"requested_days":planning_days,
         "requested_stops":sum(targets) if targets else needs.desired_stops if needs else None,
         "scheduled_stops":sum(day.get("attraction_count",0) for day in day_outcomes),
         "completion_status":[task.selected.get(day,{}).get("completion_status","未完成")
                              for day in range(1,planning_days+1)],
         "site_types":dict(Counter(site_profile(p)["kind"] for p in chosen_places)),
         "quality":{str(day):row.get("quality") for day,row in task.selected.items()},
         "unmet":dict(task.failures),"search_calls":task.search_calls,
         "model_calls":metrics["model_calls"],"map_calls":metrics["map_calls"],
         "elapsed_ms":metrics["elapsed_ms"],"budget_status":metrics["budget_status"],
         "preference_match_rate":metrics["preference_match_rate"],
         "selected_traffic_seconds":metrics["selected_traffic_seconds"],
         "trip_quality":metrics["trip_quality"]})
    task.phase_ms["output"]=(time.monotonic()-output_started)*1000
    metrics["phase_ms"]={key:round(value,2) for key,value in task.phase_ms.items()}
    metrics["diagnostics"]=task.diagnostic_snapshot()
    logger.info("Planning metrics=%s verified_places=%d routes=%d",metrics,len(verified_places),len(routes))
    publish_task(task)
    return {"is_plan":planning_requested,"reply":reply,"user_id":req.user_id,"routes":routes,"places":places,"session_id":sid,
            "plan_id":task.plan_id,"replaces_plan_id":task.replaces_plan_id,"days":day_outcomes,
            "budget":budget_result.model_dump() if budget_result else None,"metrics":metrics}

# ---------- 会话接口 ----------
#列表：只回摘要（id/标题/更新时间/条数），不回全部消息，省流量
@app.get("/sessions")
def list_sessions():
    db =_db_load()
    items =[{
        "id":s["id"],
        "title":s.get("title") or "新对话",
        "updated_at":s.get("updated_at",s.get("created_at",0)),
        "count":len(s.get("messages",[])),
    } for s in db.values()]
    #最近聊过的排在最上面
    items.sort(key=lambda x:x["updated_at"],reverse=True)
    return items

@app.post("/sessions")
def create_session():
    with _db_lock:
        db =_db_load()
        sid =_new_session(db)
        _db_save(db)
        return db[sid]

@app.get("/sessions/{sid}")
def get_session(sid:str):
    db =_db_load()
    if sid not in db:
        return {"id":sid,"title":"","messages":[]}
    return db[sid]

@app.delete("/sessions/{sid}")
def delete_session(sid:str):
    with _db_lock:
        db =_db_load()
        db.pop(sid,None)
        _db_save(db)
    return {"ok":True}

# 高德静态地图最多接受四组 paths。路线更多时，在底图上绘制其余路线；
# 坐标采用高德静态地图使用的墨卡托像素比例（zoom 级别下 512 * 2^zoom）。
MAP_COLORS = ["#2563eb", "#ff9500", "#10b981", "#d4537e", "#7f77dd",
              "#0891b2", "#dc2626", "#ca8a04", "#4f46e5", "#16a34a"]


def _map_pixel(lng, lat, zoom, center_lng, center_lat, width, height):
    size = 512 * (2 ** zoom)

    def project(x, y):
        return ((x + 180) / 360 * size,
                (1 - math.asinh(math.tan(math.radians(y))) / math.pi) / 2 * size)

    x, y = project(lng, lat)
    cx, cy = project(center_lng, center_lat)
    return (round(width / 2 + x - cx), round(height / 2 + y - cy))


def _draw_routes(image_bytes, segments, location, zoom, width, height, color_offset):
    center_lng, center_lat = (float(v) for v in location.split(','))
    if not all(math.isfinite(v) for v in (center_lng, center_lat)):
        raise ValueError("Invalid map center")
    image = Image.open(BytesIO(image_bytes)).convert("RGB")
    if image.size != (width, height):
        raise ValueError("Unexpected map image size")
    draw = ImageDraw.Draw(image)
    for index, segment in enumerate(segments):
        points = []
        for pair in segment.split(';'):
            lng, lat = (float(v) for v in pair.split(','))
            if not all(math.isfinite(v) for v in (lng, lat)) or not -85 <= lat <= 85:
                raise ValueError("Invalid route coordinate")
            points.append(_map_pixel(lng, lat, zoom, center_lng, center_lat, width, height))
        if len(points) < 2:
            raise ValueError("Incomplete route")
        color = MAP_COLORS[(index + color_offset) % len(MAP_COLORS)]
        draw.line(points, fill=color, width=5, joint="curve")
        for x, y in (points[0], points[-1]):
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=color)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


# 地图代理：浏览器不直接拿 Key，后端请求底图并返回图片。
@app.get("/map")
def map_image(location: str = "", polylines: str = "", zoom: int = 14,
              width: int = 480, height: int = 620, color_offset: int = 0,
              plan_id: str = ""):
    if not AMAP_KEY:
        return Response(content="未配置高德 Web 服务 Key", status_code=503, media_type="text/plain; charset=utf-8")
    if (not 1 <= zoom <= 17 or not 1 <= width <= 1024 or not 1 <= height <= 1024
            or not 0 <= color_offset < len(MAP_COLORS)):
        raise HTTPException(422, "地图缩放级别或图片尺寸超出范围")
    #polylines 里每段用 | 分隔，段内是 "经度,纬度;经度,纬度"
    paths = []
    segments = [s for s in polylines.split("|") if s.strip()]
    if len(segments) <= 4:
        for i, seg in enumerate(segments):
            color = MAP_COLORS[(i + color_offset) % len(MAP_COLORS)].replace("#", "0x")
            paths.append(f"5,{color},1,,:{seg.strip()}")
    params = {
        "key": AMAP_KEY,
        "location": location,
        "zoom": str(zoom),
        "size": f"{width}*{height}",
        "scale": "1",
    }
    if paths:
        params["paths"] = "|".join(paths)
    try:
        for attempt in range(2):
            try:
                try:
                    reserve_display_map(plan_id)
                except CallLimitReached as exc:
                    return Response(content=str(exc),status_code=429,media_type="text/plain; charset=utf-8")
                res = requests.get("https://restapi.amap.com/v3/staticmap", params=params, timeout=12)
                break
            except requests.RequestException as exc:
                if attempt == 1:
                    logger.error("Map upstream connection failed: type=%s", type(exc).__name__)
                    return Response(content="无法连接高德地图服务，请检查服务器网络连接", status_code=502, media_type="text/plain; charset=utf-8")
        #高德出图失败时返回的是 json，原样透出去前端能看出问题
        media = res.headers.get("Content-Type", "")
        if res.status_code != 200 or "image/" not in media.lower():
            try:
                error = res.json()
            except ValueError:
                error = {}
            info = str(error.get("info", "地图服务未返回图片"))[:100] if isinstance(error, dict) else "地图服务未返回图片"
            code = str(error.get("infocode", ""))[:20] if isinstance(error, dict) else ""
            if AMAP_KEY:
                info,code=info.replace(AMAP_KEY,"[hidden]"),code.replace(AMAP_KEY,"[hidden]")
            logger.error("Map upstream rejected request: status=%s info=%s code=%s", res.status_code, info, code)
            return Response(content=f"高德地图请求失败：{info}" + (f"（错误码 {code}）" if code else ""), status_code=502, media_type="text/plain; charset=utf-8")
        if len(segments) > 4:
            return Response(content=_draw_routes(res.content, segments, location, zoom,
                                                 width, height, color_offset), media_type="image/png")
        return Response(content=res.content, media_type=media)
    except Exception as exc:
        logger.error("Map processing failed: type=%s", type(exc).__name__)
        return Response(content="地图处理失败，请查看服务器日志", status_code=502, media_type="text/plain; charset=utf-8")

#服务器要挂载当前目录
#注意 directory="." 取的是「启动命令所在目录」，所以要在本项目目录下启动，
#否则这里找不到 index.html，首页会 404
app.mount("/static",StaticFiles(directory=os.path.join(BASE_DIR,"static")),name="static")

if __name__=="__main__":
    import uvicorn
    uvicorn.run("main:app",host="0.0.0.0",port=8500,reload=True)
