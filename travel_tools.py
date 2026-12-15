#旅行规划要用到的工具：景点、美食、住宿查询，以及两地之间的路线规划
#接口都来自高德地图 Web 服务，和 AgentFirst.py 里的天气工具是同一套 Key
from agents import function_tool
from dotenv import load_dotenv
from pydantic import BaseModel
from datetime import datetime
from contextvars import ContextVar
import math
import os
import re
import requests
import itertools
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from urllib.parse import urlsplit
from planning_core import VerifiedPlace, verify_place, rank_places, PlaceScore, choose_with_budget, _city_key
from planning_task import reserve_call, current_task, CallLimitReached

load_dotenv()
AMAP_KEY = os.getenv("AMAP_KEY")


def _safe_info(info) -> str:
    result = str(info or "未知错误")[:150]
    return result.replace(AMAP_KEY, "[hidden]") if AMAP_KEY else result

# 每次聊天单独保存「本轮地点查询实际返回」的 POI 身份与坐标，避免不同用户串数据。
_verified_pois: ContextVar[dict[tuple[str, str], VerifiedPlace] | None] = ContextVar(
    "verified_pois", default=None
)
_poi_photo_results: ContextVar[dict[str, dict] | None] = ContextVar(
    "poi_photo_results", default=None
)
_budget_context: ContextVar[tuple[float, int, dict[str, float]] | None] = ContextVar("budget_context", default=None)
_must_visit_context: ContextVar[tuple[set[str], str] | None] = ContextVar("must_visit_context", default=None)
_destination_context: ContextVar[str | None] = ContextVar("destination_context", default=None)


def set_destination_context(city: str | None):
    return _destination_context.set(city)


def reset_destination_context(token):
    _destination_context.reset(token)


def _check_requested_city(city: str):
    expected = _destination_context.get()
    if expected and _city_key(expected) != _city_key(city):
        raise ValueError("地图查询城市与用户指定的目的地不一致")


def set_must_visit_context(poi_ids: list[str], message: str):
    return _must_visit_context.set((set(poi_ids), message))


def reset_must_visit_context(token):
    _must_visit_context.reset(token)


def user_requires_place(place: VerifiedPlace, poi_ids: set[str], message: str) -> bool:
    if place.poi_id in poi_ids:
        return True
    for match in re.finditer(r"(?:必须去|一定要去|(?<!不)必去)", message):
        excerpt = message[max(0,match.start()-12):match.end()+12]
        # Amap may prefix a venue with its city; user may only write its shorter name.
        if place.name in excerpt or any(place.name[-n:] in excerpt
                                        for n in range(3, min(7, len(place.name)) + 1)):
            return True
    return False
_map_metrics: ContextVar[dict | None] = ContextVar("map_metrics", default=None)


def start_map_metrics():
    return _map_metrics.set({"lock": threading.Lock(), "map_calls": 0, "map_ms": 0,
                             "route_reused": 0, "search_candidates": 0,
                             "search_verified": 0})


def get_map_metrics() -> dict:
    stats = _map_metrics.get()
    return {key: value for key, value in (stats or {}).items() if key != "lock"}


def reset_map_metrics(token):
    _map_metrics.reset(token)


def _metric(name, value=1):
    stats = _map_metrics.get()
    if stats is not None:
        with stats["lock"]:
            stats[name] = stats.get(name, 0) + value


def _map_get_json(url, params, timeout, retry=True):
    """Bounded retry for transport failures; never include the key or URL in errors."""
    attempts = 2 if retry else 1
    for attempt in range(attempts):
        reserve_call("map")
        started = time.monotonic()
        _metric("map_calls")
        try:
            response = requests.get(url, params=params, timeout=timeout)
            if isinstance(response.status_code, int) and response.status_code >= 500:
                if attempt + 1 < attempts:
                    continue
                raise ValueError("地图服务暂时不可用")
            return response.json()
        except requests.RequestException as exc:
            if attempt + 1 == attempts:
                raise ValueError("地图服务连接失败或超时") from exc
        finally:
            _metric("map_ms", int((time.monotonic()-started)*1000))
    raise ValueError("地图服务暂时不可用")


def set_budget_context(total_yuan: float, people: int, ticket_prices: dict[str, float]):
    return _budget_context.set((total_yuan, people, ticket_prices))


def reset_budget_context(token):
    _budget_context.reset(token)


def start_poi_verification():
    return _verified_pois.set({}), _poi_photo_results.set({})


def stop_poi_verification(token):
    verified_token, photos_token = token
    _verified_pois.reset(verified_token)
    _poi_photo_results.reset(photos_token)


def get_poi_photo_results() -> list[dict]:
    return list((_poi_photo_results.get() or {}).values())


def get_verified_places() -> list[VerifiedPlace]:
    return list((_verified_pois.get() or {}).values())


def _photo_urls(photos) -> list[dict]:
    results = []
    for photo in photos if isinstance(photos, list) else []:
        if not isinstance(photo, dict):
            continue
        url = photo.get("url", "")
        if not isinstance(url, str):
            continue
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (host.endswith(".amap.com") or host.endswith(".autonavi.com")):
            continue
        results.append({"url": url, "title": str(photo.get("title") or "")[:80]})
        if len(results) == 3:
            break
    return results


def _valid_location(value: str) -> bool:
    try:
        longitude, latitude = (float(x) for x in value.split(","))
        return (math.isfinite(longitude) and math.isfinite(latitude)
                and -180 <= longitude <= 180 and -90 <= latitude <= 90)
    except (AttributeError, TypeError, ValueError):
        return False

#POI（兴趣点）的返回结构，一个地点一条
class Poi(BaseModel):
    poi_id: str     #高德的 POI ID，供单日行程绑定同一个地点
    name: str       #名称
    type: str       #分类，例如 公园广场、中餐厅
    address: str    #地址
    rating: str     #评分，没有就写 暂无
    city: str = ""
    category: str = ""
    source: str = "amap_place_text"
    typecode: str = ""
    parent_poi_id: str = ""

#三个工具查的都是同一个接口，只是 types 不同，所以把公共逻辑抽出来
def _search_poi(city: str, keywords: str, types: str, limit: int | None = None,
                page: int = 1) -> list[Poi]:
    """One bounded v3 text-search page; any further page is a separate API request."""
    try:
        limit = int(limit if limit is not None else os.getenv("PLANNING_SEARCH_PAGE_SIZE", "10"))
        max_pages = max(1,min(3,int(os.getenv("PLANNING_SEARCH_MAX_PAGES", "2"))))
    except ValueError as exc:
        raise ValueError("搜索分页配置无效") from exc
    if not 1 <= limit <= 25 or not 1 <= page <= max_pages:
        raise ValueError("搜索单页最多25条，页码不得超过任务配置上限")
    _check_requested_city(city)
    task=current_task()
    if task is not None and task.planning_requested and task.needs is not None:
        if types == "餐饮服务" and not task.needs.wants_food:
            raise ValueError("用户没有要求餐饮查询，本次仅搜索相关地点")
        if types == "住宿服务" and not task.needs.wants_hotel:
            raise ValueError("用户没有要求住宿查询，本次仅搜索相关地点")
    if not AMAP_KEY:
        raise ValueError("未配置 AMAP_KEY，请在 .env 中填入高德地图 Web 服务 Key")

    query_key=(city.strip().casefold(),keywords.strip().casefold(),types,limit,page)
    if task is not None:
        try:
            claim, value=task.claim_query(query_key)
        except CallLimitReached as exc:
            raise ValueError(str(exc)) from exc
        if claim == "cached":
            _metric("search_query_reused")
            return value
        if claim == "waiting":
            if not value.wait(15):
                raise ValueError("相同地点搜索等待超时")
            _metric("search_query_reused")
            return task.query_results.get(query_key,[])
    params = {
        "key": AMAP_KEY,
        "keywords": keywords,
        "types": types,
        "city": city,
        "citylimit": "true",   #只在指定城市内搜，避免搜到同名外地地点
        "offset": limit,
        "page": page,
        "extensions": "all",   #不加这个拿不到评分
        "output": "JSON"
    }
    try:
        res = _map_get_json("https://restapi.amap.com/v3/place/text", params, 5)
        if res.get("status") != "1":
            raise ValueError(f"地点查询失败: {_safe_info(res.get('info'))}")
        result = []
        eligible = {}
        category = {"风景名胜": "景点", "110000": "景点",
                    "餐饮服务": "餐厅", "住宿服务": "住宿"}[types]
        seen = set()
        photo_results = _poi_photo_results.get()
        raw_pois=(res.get("pois") or [])[:limit]
        duplicate_count=0
        rejected={}
        for p in raw_pois:
            _metric("search_candidates")
            place = verify_place(p, city, category)
            if place is None:
                rejected["POI_IDENTITY_UNCONFIRMED"]=rejected.get("POI_IDENTITY_UNCONFIRMED",0)+1
                if task and isinstance(p,dict):
                    task.record("rejected",{"poi_id":p.get("id"),"code":"POI_IDENTITY_UNCONFIRMED"})
                continue
            if (place.poi_id in seen or (place.name, place.location) in seen or
                    (city.strip().casefold(),place.poi_id) in (_verified_pois.get() or {})):
                duplicate_count+=1
                if task:
                    task.record("rejected",{"poi_id":place.poi_id,"code":"DUPLICATE_POI"})
                continue
            # Exact named-place requests must not silently fall back to other POIs.
            if (keywords.strip().endswith(("寺", "馆", "公园", "景区", "广场", "故居", "酒店", "饭店"))
                    and keywords.strip() not in place.name):
                rejected["CATEGORY_MISMATCH"]=rejected.get("CATEGORY_MISMATCH",0)+1
                if task:
                    task.record("rejected",{"poi_id":place.poi_id,"code":"CATEGORY_MISMATCH"})
                continue
            seen.update((place.poi_id, (place.name, place.location)))
            _metric("search_verified")
            poi = Poi(
                poi_id=place.poi_id, name=place.name,
                type=place.type.split(";")[-1],
                address=place.address or "地址未提供",
                rating=str(place.rating) if place.rating is not None else "暂无",
                city=place.city, category=place.category,
                typecode=place.typecode, parent_poi_id=place.parent_poi_id,
            )
            result.append(poi)
            eligible[(city.strip().casefold(), poi.poi_id)] = place
            if photo_results is not None:
                photo_results[poi.poi_id] = {
                    "poi_id": poi.poi_id, "name": poi.name,
                    "photos": _photo_urls(p.get("photos")),
                }
        if task:
            from collections import Counter
            from place_quality import site_profile
            known={key[1]:value for key,value in (_verified_pois.get() or {}).items()
                   if key[0]==city.strip().casefold() and value.category=="景点"}
            known.update({key[1]:value for key,value in eligible.items()
                          if value.category=="景点"})
            type_counts=Counter(site_profile(place)["kind"] for place in known.values())
            task.record("search",{"keywords":keywords,"category":types,"page":page,
                "raw_count":len(raw_pois),"verified_count":len(result),
                "duplicate_count":duplicate_count,"rejected_counts":rejected,
                "valid_travel_stops":sum(site_profile(place)["independent"] for place in known.values()),
                "site_types":dict(type_counts),
                "available_count":res.get("count"),
                "stop":"EMPTY_PAGE" if not raw_pois else "PAGE_READ"})
        if not result and page==1:
            raise ValueError("地点查询没有返回可核验 ID 与坐标的地点")
        verified = _verified_pois.get()
        if verified is not None:
            verified.update(eligible)
        if task is not None:
            task.finish_query(query_key,result)
        return result
    except Exception as e:
        if task is not None:
            task.finish_query(query_key,[])
        raise ValueError(f"查询失败: {str(e)}")


def lookup_poi_id(city: str, poi_id: str) -> VerifiedPlace | None:
    """Query an explicitly requested ID; detail access may depend on Amap permissions."""
    _check_requested_city(city)
    if not AMAP_KEY or not poi_id.strip():
        return None
    task=current_task()
    key=(city.strip().casefold(),poi_id.strip(),"poi_detail",1)
    if task:
        claim,value=task.claim_query(key)
        if claim=="cached":
            _metric("search_query_reused")
            return value[0] if value else None
        if claim=="waiting":
            if not value.wait(15):
                return None
            cached=task.query_results.get(key,[])
            return cached[0] if cached else None
    found=None
    try:
        raw=_map_get_json("https://restapi.amap.com/v3/place/detail",
                          {"key":AMAP_KEY,"id":poi_id,"extensions":"all","output":"JSON"},5)
        for item in raw.get("pois",[])[:1]:
            if not isinstance(item,dict) or item.get("id")!=poi_id:
                continue
            code=str(item.get("typecode") or "")
            category=next((label for prefix,label in (("11","景点"),("05","餐厅"),("10","住宿"))
                           if code.startswith(prefix)),None)
            if category:
                found=verify_place(item,city,category)
            if found:
                verified=_verified_pois.get()
                if verified is not None:
                    verified[(city.strip().casefold(),found.poi_id)]=found
                photos=_poi_photo_results.get()
                if photos is not None:
                    photos[found.poi_id]={"poi_id":found.poi_id,"name":found.name,
                                          "photos":_photo_urls(item.get("photos"))}
                break
    except (ValueError,requests.RequestException):
        pass
    finally:
        if task:
            task.finish_query(key,[found] if found else [])
    return found

@function_tool
def SearchAttractions(city: str, keywords: str = "景点") -> list[Poi]:
    """查询某个城市的景点、值得一去的地方，返回名称、分类、地址和评分。

    规划行程、用户问某地有什么好玩的时候调用。

    Args:
        city: 城市名，例如 泉州、厦门
        keywords: 搜索关键词，可选，例如 古城、博物馆、海边
    """
    return _search_poi(city, keywords, "风景名胜")

@function_tool
def SearchFood(city: str, keywords: str = "特色美食") -> list[Poi]:
    """查询某个城市的餐厅和特色美食，返回名称、分类、地址和评分。

    用户问吃什么、要推荐当地美食的时候调用。

    Args:
        city: 城市名，例如 泉州、厦门
        keywords: 搜索关键词，可选，例如 面线糊、姜母鸭、小吃街
    """
    return _search_poi(city, keywords, "餐饮服务")

@function_tool
def SearchHotel(city: str, keywords: str = "酒店") -> list[Poi]:
    """查询某个城市的住宿，返回名称、分类、地址和评分。

    用户问住哪里、要订酒店的时候调用。

    Args:
        city: 城市名，例如 泉州、厦门
        keywords: 搜索关键词，可选，例如 民宿、经济型、近地铁
    """
    return _search_poi(city, keywords, "住宿服务")


class BatchPlaceResult(BaseModel):
    attractions: list[Poi]
    food: list[Poi]
    hotels: list[Poi]
    notices: list[str]


@function_tool
def SearchPlaces(city: str, attraction_keywords: str = "景点",
                 food_keywords: str = "特色美食", hotel_keywords: str = "酒店") -> BatchPlaceResult:
    """完整行程所需的景点、餐饮和住宿并行查询，最多三个地图请求。

    Args:
        city: 目的城市
        attraction_keywords: 景点搜索词
        food_keywords: 餐厅搜索词
        hotel_keywords: 酒店搜索词
    """
    queries = [("attractions", attraction_keywords, "风景名胜"),
               ("food", food_keywords, "餐饮服务"),
               ("hotels", hotel_keywords, "住宿服务")]
    result = {"attractions": [], "food": [], "hotels": []}
    notices = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {label: pool.submit(copy_context().run, _search_poi, city, keyword, category)
                   for label, keyword, category in queries}
        for label, future in futures.items():
            try:
                result[label] = future.result()
            except ValueError:
                notices.append(f"{label} 查询失败，相应地点待确认。")
    return BatchPlaceResult(**result, notices=notices)


@function_tool
def RankAttractions(city: str, preferences: list[str] | None = None,
                    anchor_poi_ids: list[str] | None = None) -> list[PlaceScore]:
    """对本轮已核验景点确定性排序；偏好是用户提出的关键词，锚点是已选地点 POI ID。

    Args:
        city: 目的城市
        preferences: 用户偏好词，没有时留空，使用无偏好评分策略
        anchor_poi_ids: 已确定地点的高德 POI ID，可留空
    """
    places = [p for p in get_verified_places() if p.city.removesuffix("市") == city.strip().removesuffix("市")]
    anchor_ids = set(anchor_poi_ids or [])
    return rank_places(places, preferences, [p for p in places if p.poi_id in anchor_ids])


#---------------- 路线规划 ----------------

#一条路线规划结果
class RouteInfo(BaseModel):
    mode: str           #出行方式：步行 / 驾车 / 公交
    origin: str         #起点名称（用 POI 匹配到的真实名称）
    destination: str    #终点名称
    distance: str       #距离，已经格式化成人能读的样子
    duration: str       #耗时，同上
    steps: str          #关键步骤，每条一行
    polyline: str = ""  #路线坐标，"经度,纬度;经度,纬度"，用来在地图上画线
    duration_seconds: int = 0  #供行程时间校验，不能从格式化后的文字反推
    distance_meters: int = 0

#把地名换成经纬度。
#注意：路径规划接口不认地名（传地名会 INVALID_PARAMS），必须先转成坐标；
#而用 geocode 接口定位会串到别的地方（实测开元寺到清净寺算出 98 公里），
#所以这里统一用 POI 搜索来定位，配合 citylimit 更准
def _locate(name: str, city: str) -> tuple[str, str]:
    _check_requested_city(city)
    params = {
        "key": AMAP_KEY,
        "keywords": name,
        "city": city,
        "citylimit": "true",
        "offset": 1,
        "page": 1,
        "output": "JSON"
    }
    res = _map_get_json("https://restapi.amap.com/v3/place/text", params, 5)
    if res.get("status") != "1" or not res.get("pois"):
        raise ValueError(f"找不到「{name}」的位置，换个说法试试")
    for raw in res["pois"]:
        place = verify_place(raw, city, "其他")
        if place is not None and place.name == name:
            verified = _verified_pois.get()
            if verified is not None:
                verified[(city.strip().casefold(), place.poi_id)] = place
            return place.location, place.name
    raise ValueError(f"「{name}」的名称、城市或坐标未经高德核验")

def _fmt_distance(meters: str) -> str:
    m = int(float(meters))
    return f"{m} 米" if m < 1000 else f"{m/1000:.1f} 公里"

def _fmt_duration(seconds: str) -> str:
    t = int(float(seconds))
    if t < 60: return f"{t} 秒"
    if t < 3600: return f"{max(t//60, 1)} 分钟"
    return f"{t//3600} 小时 {(t%3600)//60} 分钟"

#静态地图的 URL 长度有限，点数太多要先抽稀（保留首尾，中间等距取点）
def _sample(points: list[str], max_n: int = 60) -> list[str]:
    if len(points) <= max_n:
        return points
    step = (len(points) - 1) / (max_n - 1)
    idx = sorted({round(i * step) for i in range(max_n)})
    return [points[i] for i in idx]

#高德返回的 instruction 里可能带 HTML 标签，去掉
def _clean(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()

def _plan_route(origin: str, destination: str, city: str, mode: str,
                locations: dict[str, tuple[str, str]] | None = None) -> RouteInfo:
    if not AMAP_KEY:
        raise ValueError("未配置 AMAP_KEY，请在 .env 中填入高德地图 Web 服务 Key")

    try:
        a_lnglat, a_name = locations[origin] if locations and origin in locations else _locate(origin, city)
        b_lnglat, b_name = locations[destination] if locations and destination in locations else _locate(destination, city)

        if mode == "driving":
            label, url = "驾车", "https://restapi.amap.com/v3/direction/driving"
            params = {"key": AMAP_KEY, "origin": a_lnglat, "destination": b_lnglat, "output": "JSON"}
        elif mode == "transit":
            label, url = "公交", "https://restapi.amap.com/v3/direction/transit/integrated"
            params = {"key": AMAP_KEY, "origin": a_lnglat, "destination": b_lnglat, "city": city, "output": "JSON"}
        else:
            label, url = "步行", "https://restapi.amap.com/v3/direction/walking"
            params = {"key": AMAP_KEY, "origin": a_lnglat, "destination": b_lnglat, "output": "JSON"}

        # One HTTP request per directed edge keeps the day optimizer's call cap exact.
        res = _map_get_json(url, params, 8, retry=False)
        distance = duration = ""
        steps: list[str] = []
        raw_points: list[str] = []      #画地图用的原始坐标点

        def add_poly(pl: str):
            for pair in (pl or "").split(";"):
                if "," in pair:
                    raw_points.append(pair)

        if mode == "transit":
            transits = (res.get("route") or {}).get("transits") or []
            if not transits:
                raise ValueError(f"没查到公交方案: {_safe_info(res.get('info'))}")
            t = transits[0]
            distance, duration = t.get("distance", ""), t.get("duration", "")
            for seg in t.get("segments") or []:
                bus = (seg.get("bus") or {}).get("buslines") or []
                if bus:
                    line = bus[0]
                    add_poly(line.get("polyline"))
                    steps.append(f"乘 {line.get('name','公交')}，坐 {line.get('via_num','?')} 站到 {line.get('end_stop','')}")
                else:
                    walk = seg.get("walking") or {}
                    for st in walk.get("steps") or []:
                        add_poly(st.get("polyline"))
                    steps.append(f"步行约 {walk.get('distance','?')} 米")
        else:
            paths = (res.get("route") or {}).get("paths") or []
            if not paths:
                raise ValueError(f"没查到路线: {_safe_info(res.get('info'))}")
            p = paths[0]
            distance, duration = p.get("distance", ""), p.get("duration", "")
            for s in p.get("steps") or []:
                add_poly(s.get("polyline"))          #坐标全要，用来画完整路线
                ins = _clean(s.get("instruction"))
                road = _clean(s.get("road")) if s.get("road") else ""
                if len(steps) < 6:                   #文字步骤只留前几条，别把回答撑爆
                    steps.append(f"{ins}（{road}）" if road else ins)

        if distance in (None, "") or duration in (None, ""):
            raise ValueError("路线服务缺少距离或耗时，无法核验行程")
        return RouteInfo(
            mode=label,
            origin=a_name,
            destination=b_name,
            distance=_fmt_distance(distance),
            duration=_fmt_duration(duration),
            steps="\n".join(steps),
            polyline=";".join(_sample(raw_points)),
            duration_seconds=int(float(duration)),
            distance_meters=int(float(distance)),
        )
    except Exception as e:
        raise ValueError(f"路线规划失败: {str(e)}")


@function_tool
def PlanRoute(origin: str, destination: str, city: str = "泉州", mode: str = "walking") -> RouteInfo:
    """查询两个具体地点间的一段真实路线，返回距离、耗时、步骤与地图轨迹。

    Args:
        origin: 起点地名，例如 开元寺
        destination: 终点地名，例如 清净寺
        city: 城市名，用于限定地点搜索
        mode: walking 步行 / driving 驾车 / transit 公交；默认 walking
    """
    return _plan_route(origin, destination, city, mode)


class DayStop(BaseModel):
    name: str
    poi_id: str  #必须来自本轮地点工具的结果，不能仅凭名称猜测
    stay_minutes: int = 90  #模型建议的游览时长；缺失时用规划假设
    required: bool = False  #仅用户明确说必去、已预约时为 True


class ScheduledStop(BaseModel):
    name: str
    arrival: str
    departure: str
    stay_minutes: int
    poi_id: str = ""
    required: bool = False


class DayRouteResult(BaseModel):
    status: str
    stops: list[ScheduledStop]
    routes: list[RouteInfo]
    removed: list[str]
    budget_removed: list[str] = []
    time_removed: list[str] = []
    notices: list[str]
    total_minutes: int
    score_details: list[PlaceScore] = []
    statistics: dict[str, int | None] = {}
    plan_id: str | None = None
    day_id: int | None = None
    revision: int | None = None
    travel_date: str | None = None
    scheduled_poi_ids: list[str] = []


def _clock(value: str) -> int:
    try:
        parsed = datetime.strptime(value, "%H:%M")
    except ValueError as exc:
        raise ValueError("时间请使用 HH:MM，例如 09:00") from exc
    return parsed.hour * 60 + parsed.minute


def _time_label(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _nearby_order(stops: list[DayStop], locations: dict[str, tuple[str, str]]) -> list[DayStop]:
    """只用坐标提出候选顺序；最终可行性仍以实际路由耗时为准。"""
    if len(stops) < 3:
        return stops[:]
    remaining = stops[1:]
    ordered = stops[:1]
    while remaining:
        lng, lat = map(float, locations[ordered[-1].name][0].split(","))
        def distance(stop: DayStop) -> float:
            x, y = map(float, locations[stop.name][0].split(","))
            return (math.radians(x - lng) * math.cos(math.radians((y + lat) / 2))) ** 2 + math.radians(y - lat) ** 2
        closest = min(remaining, key=distance)
        ordered.append(closest)
        remaining.remove(closest)
    return ordered


def _candidate_orders(stops: list[DayStop], locations: dict[str, tuple[str, str]],
                      max_candidates: int = 6, max_iterations: int = 12) -> list[list[DayStop]]:
    """保持首站，按直线距离挑少量候选；实际优劣由路径接口判断。"""
    if len(stops) < 3:
        return []

    def approximate_length(order: list[DayStop]) -> float:
        total = 0.0
        for left, right in zip(order, order[1:]):
            lng1, lat1 = map(float, locations[left.name][0].split(","))
            lng2, lat2 = map(float, locations[right.name][0].split(","))
            mean_lat = math.radians((lat1 + lat2) / 2)
            total += math.hypot((lng2 - lng1) * math.cos(mean_lat), lat2 - lat1)
        return total

    original = tuple(stop.poi_id for stop in stops)
    nearby = _nearby_order(stops, locations)
    candidates = {}
    if len(stops) <= 4:
        for permutation in itertools.permutations(stops[1:]):
            proposal = [stops[0], *permutation]
            key = tuple(stop.poi_id for stop in proposal)
            if key != original:
                candidates[key] = proposal
    else:
        current = nearby[:]
        for _ in range(max_iterations):
            proposals = []
            for start in range(1, len(stops) - 1):
                for end in range(start + 1, len(stops)):
                    proposal = current[:start] + list(reversed(current[start:end + 1])) + current[end + 1:]
                    key = tuple(stop.poi_id for stop in proposal)
                    if key != original:
                        candidates[key] = proposal
                    proposals.append(proposal)
            next_order = min(proposals, key=lambda row: (approximate_length(row), tuple(p.poi_id for p in row)))
            if approximate_length(next_order) >= approximate_length(current) - 1e-9:
                break
            current = next_order
    nearby_key = tuple(stop.poi_id for stop in nearby)
    if nearby_key != original:
        candidates[nearby_key] = nearby
    ranked = sorted(candidates.values(), key=lambda row: (approximate_length(row),
                     tuple(s.poi_id for s in row)))
    return ranked[:max_candidates]


def _plan_day_route(city: str, stops: list[DayStop], start_time: str = "09:00",
                    end_time: str = "18:00", mode: str = "walking",
                    fixed_order: bool = False, transfer_buffer_minutes: int = 10,
                    max_extra_calls: int = 8, max_candidates: int = 6,
                    max_optimization_ms: int = 8000,
                    preferences: list[str] | None = None) -> DayRouteResult:
    _check_requested_city(city)
    if not city.strip() or not 1 <= len(stops) <= 6:
        raise ValueError("需要明确城市，且单日填写 1～6 个地点")
    if mode not in ("walking", "driving", "transit"):
        raise ValueError("出行方式只能是 walking、driving 或 transit")
    stops = [stop.model_copy(update={"name": stop.name.strip(), "poi_id": stop.poi_id.strip()}) for stop in stops]
    names = [stop.name for stop in stops]
    if any(not name for name in names) or len(set(names)) != len(names):
        raise ValueError("单日地点名称不能留空或重复")
    if any(not stop.poi_id for stop in stops) or len({stop.poi_id for stop in stops}) != len(stops):
        raise ValueError("每个地点必须提供不同的高德 POI ID")
    if any(not 15 <= stop.stay_minutes <= 480 for stop in stops):
        raise ValueError("每处停留时间须在 15～480 分钟之间")
    if not 0 <= transfer_buffer_minutes <= 60:
        raise ValueError("每段路程的缓冲时间须在 0～60 分钟之间")
    if not 0 <= max_extra_calls <= 20 or not 1 <= max_candidates <= 24 or not 1 <= max_optimization_ms <= 60000:
        raise ValueError("优化调用、候选数量或耗时上限无效")
    begin, end = _clock(start_time), _clock(end_time)
    if not 0 < end - begin <= 16 * 60:
        raise ValueError("单日结束时间必须晚于开始时间，且跨度不超过 16 小时")

    notices = ["仅核验地点间交通时间与停留时间；营业时间、预约、用餐和现场排队尚未核验。"]
    notices.append(f"每段路程额外预留 {transfer_buffer_minutes} 分钟换乘或步行缓冲。")
    if start_time == "09:00" and end_time == "18:00":
        notices.append("09:00–18:00 为未指定时段时采用的规划假设。")
    verified = _verified_pois.get() or {}
    locations = {}
    must_visit = _must_visit_context.get() or (set(), "")
    updated_stops = []
    for stop in stops:
        place = verified.get((city.strip().casefold(), stop.poi_id))
        if place is None or stop.name != place.name:
            return DayRouteResult(status="待确认", stops=[], routes=[], removed=[],
                                  notices=notices + [f"「{stop.name}」不在本轮高德查询的地点结果中，请先查询并选用原始名称及 POI ID。"],
                                  total_minutes=0)
        locations[stop.name] = (place.location, place.name)
        updated_stops.append(stop.model_copy(update={"required": stop.required or user_requires_place(place,*must_visit)}))
    stops = updated_stops

    task=current_task()
    budget = _budget_context.get()
    effective_preferences=(list(task.needs.interests)+list(task.needs.unknown_interests)
                           if task and task.needs else preferences)
    scores = rank_places([verified[(city.strip().casefold(), stop.poi_id)] for stop in stops],effective_preferences,
                         anchors=[verified[(city.strip().casefold(), stops[0].poi_id)]],
                         stay_minutes={stop.poi_id: stop.stay_minutes for stop in stops},
                         known_prices=budget[2] if budget else None,
                         exclude_tags=list(task.needs.excludes) if task and task.needs else None)
    score_by_id = {score.poi_id: score for score in scores}
    budget_removed = []
    if budget:
        total, people, prices = budget
        chosen, unresolved = choose_with_budget(scores, {k: v * people for k, v in prices.items()},
                                                 total, {s.poi_id for s in stops if s.required})
        chosen_set = set(chosen) | set(unresolved)
        budget_removed = [s.name for s in stops if s.poi_id not in chosen_set and not s.required]
        stops = [s for s in stops if s.poi_id in chosen_set or s.required]
        if budget_removed:
            notices.append("已按用户提供的门票价格和总预算移除可选地点：" + "、".join(budget_removed))
        if unresolved:
            notices.append("部分门票价格未知，预算符合情况待确认；不能把未知费用计为零。")
        if not stops:
            return DayRouteResult(status="费用待确认", stops=[], routes=[], removed=budget_removed, budget_removed=budget_removed,
                                  notices=notices + ["已知价格的可选地点超出预算，无法形成已核实预算的行程。"], total_minutes=0)
        mandatory_cost = sum(prices.get(s.poi_id, 0) * people for s in stops if s.required and s.poi_id in prices)
        if mandatory_cost > total:
            return DayRouteResult(status="超预算", stops=[], routes=[], removed=budget_removed, budget_removed=budget_removed,
                                  notices=notices + ["必去地点的已知门票费用超过预算，请提高预算或调整要求。"], total_minutes=0)
    route_cache: dict[tuple[str, str], RouteInfo] = {}
    extra_calls = 0
    optimization_start = time.monotonic()
    compared = 0
    original_routes = []
    original_minutes = 0

    def check(order: list[DayStop], alternative: bool = False) -> tuple[list[RouteInfo], int]:
        nonlocal extra_calls
        routes = []
        minutes = sum(stop.stay_minutes for stop in order)
        for left, right in zip(order, order[1:]):
            key = (left.name, right.name)
            if key not in route_cache:
                task=current_task()
                shared_key=(city.strip().casefold(),mode,left.poi_id,right.poi_id,
                            locations[left.name][0],locations[right.name][0])
                claim, value=task.claim_route(shared_key) if task else ("owner",None)
                if claim == "cached":
                    route_cache[key]=value
                    _metric("route_reused")
                elif claim == "waiting":
                    if not value.wait(15) or shared_key not in task.route_cache:
                        raise ValueError("相同路段查询失败或超时")
                    route_cache[key]=task.route_cache[shared_key]
                    _metric("route_reused")
                else:
                    try:
                        if alternative:
                            extra_calls += 1
                        route_cache[key] = _plan_route(left.name, right.name, city, mode, locations)
                    except Exception:
                        if task:
                            task.finish_route(shared_key,None)
                        raise
                    if task:
                        task.finish_route(shared_key,route_cache[key])
            else:
                _metric("route_reused")
            route = route_cache[key]
            routes.append(route)
            minutes += math.ceil(route.duration_seconds / 60) + transfer_buffer_minutes
        return routes, minutes

    def choose_better(order, routes, minutes):
        nonlocal compared
        if fixed_order:
            return order, routes, minutes
        initial_minutes = minutes
        failed = False
        for candidate in _candidate_orders(order, locations, max_candidates):
            if (time.monotonic()-optimization_start)*1000 >= max_optimization_ms:
                notices.append("顺序优化达到耗时上限，已保留核验过的较优路线。")
                break
            task=current_task()
            missing = sum((left.name, right.name) not in route_cache and
                          (task is None or (city.strip().casefold(),mode,left.poi_id,right.poi_id,
                             locations[left.name][0],locations[right.name][0]) not in task.route_cache)
                          for left, right in zip(candidate, candidate[1:]))
            if missing + extra_calls > max_extra_calls:
                continue
            try:
                candidate_routes, candidate_minutes = check(candidate, alternative=True)
                compared += 1
            except CallLimitReached:
                notices.append("地图调用已达到本次规划上限，保留此前可行路线。")
                break
            except Exception:
                failed = True
                continue  # 已核验的原路线仍有效，候选失败不应让整天变成待确认。
            if candidate_minutes < minutes:
                order, routes, minutes = candidate, candidate_routes, candidate_minutes
        if minutes < initial_minutes:
            notices.append(f"已比较候选顺序并用真实路段核验，预计节省 {initial_minutes - minutes} 分钟。")
        elif failed:
            notices.append("部分候选顺序的路段查询失败，已沿用核验过的路线。")
        return order, routes, minutes

    order = stops[:]
    time_removed: list[str] = []
    def removals():
        return dict(removed=budget_removed+time_removed, budget_removed=budget_removed,
                    time_removed=time_removed)
    try:
        routes, minutes = check(order)
        original_routes, original_minutes = routes[:], minutes
        optimization_start = time.monotonic()
        order, routes, minutes = choose_better(order, routes, minutes)
        while minutes > end - begin:
            optional = min((i for i in range(len(order)) if not order[i].required),
                            key=lambda i: (score_by_id[order[i].poi_id].total
                                           if order[i].poi_id in score_by_id else -1,
                                           score_by_id[order[i].poi_id].completeness
                                           if order[i].poi_id in score_by_id else 0, -i), default=None)
            if optional is None:
                return DayRouteResult(status="无法排下", stops=[], routes=[], **removals(),
                                      notices=notices + ["必去地点的停留与实际交通耗时超过可用时段，请延长时间或调整要求。"],
                                      total_minutes=minutes)
            time_removed.append(order.pop(optional).name)
            if not order:
                return DayRouteResult(status="无法排下", stops=[], routes=[], **removals(),
                                      notices=notices + ["可用时段不足以安排任何地点。"], total_minutes=0)
            routes, minutes = check(order)
        if time_removed:
            order, routes, minutes = choose_better(order, routes, minutes)
    except Exception as exc:
        return DayRouteResult(status="待确认", stops=[], routes=[], **removals(),
                              notices=notices + [f"路段查询失败，无法核验整天行程：{exc}"], total_minutes=0)

    removed=budget_removed+time_removed
    if removed:
        notices = [note for note in notices if "预计节省" not in note]
        notices.append("景点组合已调整；调整前后的交通耗时差异不能视作同一景点集合的排序收益。")
    if time_removed:
        notices.append("时间不够，已移除可选地点：" + "、".join(time_removed) + "；必去地点未移除。")
    schedule = []
    current = begin
    for index, stop in enumerate(order):
        if index:
            current += math.ceil(routes[index - 1].duration_seconds / 60) + transfer_buffer_minutes
        schedule.append(ScheduledStop(name=locations[stop.name][1], arrival=_time_label(current),
                                      departure=_time_label(current + stop.stay_minutes),
                                      stay_minutes=stop.stay_minutes, poi_id=stop.poi_id,
                                      required=stop.required))
        current += stop.stay_minutes
    return DayRouteResult(status="可行", stops=schedule, routes=routes, **removals(),
                          notices=notices, total_minutes=minutes,
                           score_details=[score_by_id[stop.poi_id] for stop in order
                                          if stop.poi_id in score_by_id],
                           statistics={"original_minutes": original_minutes if len(order) == len(stops) else None,
                                      "final_minutes": minutes,
                                       "original_distance_meters": sum(r.distance_meters for r in original_routes) if len(order) == len(stops) else None,
                                      "final_distance_meters": sum(r.distance_meters for r in routes),
                                       "original_traffic_seconds": sum(r.duration_seconds for r in original_routes) if len(order) == len(stops) else None,
                                      "final_traffic_seconds": sum(r.duration_seconds for r in routes),
                                      "compared_orders": compared,
                                      "direction_calls": len(route_cache),
                                       "retained_stops": len(order), "removed_stops": len(removed),
                                       "combination_adjusted": int(bool(removed))})


@function_tool
def PlanDayRoute(city: str, stops: list[DayStop], start_time: str = "09:00",
                 end_time: str = "18:00", mode: str = "walking",
                 fixed_order: bool = False, transfer_buffer_minutes: int = 10,
                 preferences: list[str] | None = None, day_id: int | None = None) -> DayRouteResult:
    """校验某一天的景点顺序和所有相邻路段；比较候选顺序，超时再删可选地点。

    仅在目的地明确且已用地点工具搜出真实地点后调用；stops 的 name 和 poi_id
    必须逐字复制对应搜索结果。每个地点的 stay_minutes
    是建议停留分钟数；只有用户明确必去的地点才设 required=true。
    遇到路由失败会返回「待确认」，绝不编造耗时或声称整天可行。

    Args:
        city: 用户指定的城市
        stops: 当天建议顺序的 1～6 个地点，含高德 poi_id、原始名称与停留时长
        start_time: 当天可用时段开始，HH:MM；未指定时采用 09:00 规划假设
        end_time: 当天可用时段结束，HH:MM；未指定时采用 18:00 规划假设
        mode: walking / driving / transit，默认步行
        fixed_order: 用户要求按指定顺序游览时为 true，不进行顺路重排
        transfer_buffer_minutes: 每段路程额外预留的缓冲分钟数，默认为 10
        preferences: 用户提供的偏好词；未提供则传空列表
        day_id: 实际游玩日期编号，从 1 开始；同一天的反复调整沿用此编号
    """
    result = _plan_day_route(city, stops, start_time, end_time, mode, fixed_order,
                             transfer_buffer_minutes, preferences=preferences)
    task = current_task()
    if task is not None:
        entry = task.register(result.model_dump(), day_id,
                              [stop.poi_id for stop in result.stops], mode,
                              (start_time, end_time, fixed_order, transfer_buffer_minutes))
        result = result.model_copy(update={key: entry[key] for key in
                    ("plan_id", "day_id", "revision", "travel_date", "scheduled_poi_ids") if key in entry})
    return result
