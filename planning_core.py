"""Deterministic place, ranking and cost rules; no model or network dependency."""
from __future__ import annotations

from pydantic import BaseModel, model_validator
import math
import os
from typing import Iterable
from typing import Literal


class VerifiedPlace(BaseModel):
    poi_id: str
    name: str
    city: str
    location: str
    category: str
    type: str
    address: str = ""
    rating: float | None = None
    source: str = "amap_place_text"
    typecode: str = ""
    parent_poi_id: str = ""
    district: str = ""
    adcode: str = ""
    aliases: tuple[str, ...] = ()
    # A map entry proves the place was returned; it does not prove it is open.
    business_status: str = "未核验"


def _city_key(city: str) -> str:
    return city.strip().removesuffix("市").casefold()


def verify_place(raw: dict, city: str, category: str) -> VerifiedPlace | None:
    """Accept only a city-matching, typed map result with usable coordinates."""
    if not isinstance(raw, dict) or not city.strip():
        return None
    poi_id, name, location = raw.get("id"), raw.get("name"), raw.get("location")
    reported_city = raw.get("cityname")
    kind = raw.get("type")
    if not all(isinstance(x, str) and x.strip() for x in (poi_id, name, location, reported_city, kind)):
        return None
    if _city_key(reported_city) != _city_key(city):
        return None
    try:
        longitude, latitude = (float(x) for x in location.split(","))
    except (ValueError, AttributeError):
        return None
    if not (math.isfinite(longitude) and math.isfinite(latitude)
            and -180 <= longitude <= 180 and -90 <= latitude <= 90):
        return None
    prefixes = {"景点": "11", "餐厅": "05", "住宿": "10"}
    typecode = raw.get("typecode")
    if category in prefixes and isinstance(typecode, str) and typecode:
        if not typecode.startswith(prefixes[category]):
            return None
    elif category in prefixes:
        hints = {"景点": ("景点", "风景", "旅游", "公园", "博物馆", "名胜"),
                 "餐厅": ("餐饮", "餐厅", "小吃", "饭店", "咖啡"),
                 "住宿": ("住宿", "酒店", "宾馆", "民宿", "旅馆")}
        if not any(hint in kind for hint in hints[category]):
            return None
    rating = (raw.get("biz_ext") or {}).get("rating")
    try:
        rating = float(rating) if rating not in (None, "", []) else None
        if rating is not None and not 0 <= rating <= 5:
            rating = None
    except (ValueError, TypeError):
        rating = None
    return VerifiedPlace(poi_id=poi_id.strip(), name=name.strip(), city=reported_city,
                         location=location, category=category, type=kind,
                         address=str(raw.get("address") or ""), rating=rating,
                         typecode=typecode if isinstance(typecode, str) else "",
                         district=str(raw.get("adname") or "") if isinstance(raw.get("adname"),str) else "",
                         adcode=str(raw.get("adcode") or "") if isinstance(raw.get("adcode"),str) else "",
                         aliases=tuple(dict.fromkeys(part.strip() for part in
                                  (raw.get("alias") or "").replace("|",";").split(";")
                                  if part.strip())) if isinstance(raw.get("alias"),str) else (),
                         parent_poi_id=(raw.get("parent") or "") if isinstance(raw.get("parent"), str)
                                       and raw.get("parent") != poi_id else "")


class PlaceScore(BaseModel):
    poi_id: str
    name: str
    total: float
    metrics: dict[str, float]
    completeness: float
    reason: str
    raw_total: float | None = None
    confidence: float | None = None
    metric_sources: dict[str, str] = {}
    tag_evidence: dict[str, str] = {}
    missing_metrics: list[str] = []
    applicable_metrics: list[str] = []


WEIGHTS = {
    "preferred": {"preference": .35, "value": .25, "location": .20,
                  "cost": .10, "time": .10},
    "neutral": {"value": .40, "location": .30, "cost": .15, "time": .15},
}


def rank_places(places: Iterable[VerifiedPlace], preferences: list[str] | None = None,
                anchors: list[VerifiedPlace] | None = None,
                known_prices: dict[str, float] | None = None,
                stay_minutes: dict[str, int] | None = None,
                weights: dict[str, float] | None = None,
                exclude_tags: list[str] | None = None,
                confidence_lambda: float | None = None) -> list[PlaceScore]:
    """Weighted 0..1 signals, with explicit missingness and independent confidence."""
    from preference_tags import normalize_interests, tag_evidence
    tags, excluded, unknown = normalize_interests("", preferences, exclude_tags)
    base = dict(weights or WEIGHTS["preferred" if tags or unknown else "neutral"])
    if not base or any(k not in {"preference", "value", "location", "cost", "time"} or
                       not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
                       for k, v in base.items()) or sum(base.values()) <= 0:
        raise ValueError("景点权重必须为非负且总和大于零")
    if confidence_lambda is None:
        try:
            confidence_lambda = float(os.getenv("PLANNING_CONFIDENCE_LAMBDA", "0.20"))
        except ValueError as exc:
            raise ValueError("评分置信度系数必须是 0 至 0.6") from exc
    if not math.isfinite(confidence_lambda) or not 0 <= confidence_lambda <= .6:
        raise ValueError("评分置信度系数必须是 0 至 0.6")
    result = []
    for place in {p.poi_id: p for p in places if p.category == "景点"}.values():
        exclusion = [tag for tag in excluded if (tag_evidence(place, tag).match or 0) >= .6]
        if exclusion:
            continue
        metrics: dict[str, float] = {}
        sources: dict[str, str] = {}
        evidence: dict[str, str] = {}
        reliability: dict[str, float] = {}
        applicable = {"value"}
        if tags or unknown:
            applicable.add("preference")
            assessments = [tag_evidence(place, tag) for tag in tags]
            evidence = {row.tag: row.evidence for row in assessments}
            evidence.update({tag: "偏好未识别，待确认" for tag in unknown})
            assessed = [row for row in assessments if row.match is not None]
            if assessed:
                metrics["preference"] = sum(row.match for row in assessed) / len(assessed)
                reliability["preference"] = sum(1 if row.source in ("type", "category") else .6
                                                 for row in assessed) / (len(tags)+len(unknown))
                sources["preference"] = "高德细分类优先；名称仅作辅助；未确认标签未按零分处理"
        if place.rating is not None:
            metrics["value"] = place.rating / 5
            sources["value"] = "高德评分仅作游览价值代理"
            reliability["value"] = .65
        other_anchors = [p for p in anchors or [] if p.poi_id != place.poi_id]
        if other_anchors:
            applicable.add("location")
            lng, lat = (float(x) for x in place.location.split(","))
            distances = []
            for anchor in other_anchors:
                x, y = (float(v) for v in anchor.location.split(","))
                distances.append(math.hypot((lng-x)*111*math.cos(math.radians((lat+y)/2)),
                                            (lat-y)*111))
            metrics["location"] = max(0., 1 - min(distances)/12)
            sources["location"] = "到已选地点的近似直线距离；路线以地图实际耗时核验"
            reliability["location"] = .65
        if known_prices is not None:
            applicable.add("cost")
            price = known_prices.get(place.poi_id)
            if price is not None and isinstance(price,(int,float)) and math.isfinite(price) and price >= 0:
                metrics["cost"] = 1 / (1 + price / 100)
                sources["cost"] = "用户提供的票价"
                reliability["cost"] = 1.
        if stay_minutes is not None:
            applicable.add("time")
            minutes = stay_minutes.get(place.poi_id)
            if minutes is not None and 15 <= minutes <= 480:
                metrics["time"] = 1 - (minutes-15)/465
                sources["time"] = "规划停留时长（假设或用户输入）"
                reliability["time"] = .5
        applicable_weight = sum(base.get(k,0) for k in applicable)
        observed_weight = sum(base.get(k,0) for k in metrics)
        raw = (sum(metrics[k]*base.get(k,0) for k in metrics)/observed_weight
               if observed_weight else 0.)
        completeness = observed_weight / applicable_weight if applicable_weight else 0.
        confidence = (sum(base.get(k,0)*reliability.get(k,0) for k in applicable)
                      / applicable_weight if applicable_weight else 0.)
        total = raw*(1-confidence_lambda*(1-confidence))
        labels = {"preference":"兴趣偏好", "value":"高德评分代理", "location":"邻近已选地点",
                  "cost":"已知价格", "time":"预计停留"}
        reason = "；".join(f"{labels[k]} {v:.2f}（{sources[k]}）" for k,v in metrics.items())
        if evidence:
            reason += "；" + "；".join(f"{tag}：{why}" for tag,why in evidence.items())
        missing = sorted(applicable-set(metrics))
        if missing:
            reason += "；缺失待确认：" + "、".join(missing)
        if not reason:
            reason = "可用评分信息不足，按 POI ID 稳定排序"
        result.append(PlaceScore(poi_id=place.poi_id,name=place.name,total=round(total,6),
                                 raw_total=round(raw,6),confidence=round(confidence,6),
                                 completeness=round(completeness,6),metrics=metrics,reason=reason,
                                 metric_sources=sources,tag_evidence=evidence,
                                 missing_metrics=missing,applicable_metrics=sorted(applicable)))
    return sorted(result,key=lambda item:(-item.total,-(item.confidence or 0),
                                          -item.completeness,item.poi_id))


class Expense(BaseModel):
    category: Literal["住宿", "餐饮", "交通", "门票", "其他"]
    label: str
    unit_price: float | None = None
    certainty: Literal["已知", "估算", "未知", "不适用"] = "未知"
    unit: Literal["整趟", "每人", "每日", "每晚", "每房", "每次", "每日每人", "每晚每人", "每晚每房"] = "整趟"
    # 费用必须来自用户或可信价格服务；模型猜测不可作为「已知」。
    source: Literal["用户", "已核验来源", "未提供"] = "未提供"
    occurrences: int = 1
    expense_id: str | None = None
    included_in: str | None = None

    @model_validator(mode="after")
    def check_amount(self):
        if self.unit_price is not None and (not math.isfinite(self.unit_price) or self.unit_price < 0):
            raise ValueError("费用必须为非负有限数")
        if not 1 <= self.occurrences <= 365:
            raise ValueError("费用次数需在 1 至 365 之间")
        return self


class BudgetResult(BaseModel):
    status: str
    total_budget: float
    known_total: float
    estimated_total: float
    unknown: list[str]
    remaining_known: float
    notices: list[str]
    estimated_remaining: float = 0
    expected_total: float = 0
    not_applicable: list[str] = []
    coverage: list[str] = []


def evaluate_budget(total_budget: float, people: int, days: int, nights: int,
                    expenses: list[Expense], rooms: int = 1,
                    include_round_trip: bool = False) -> BudgetResult:
    if not math.isfinite(total_budget) or total_budget < 0 or not 1 <= people <= 100 or not 1 <= days <= 60 or not 0 <= nights <= 60 or not 1 <= rooms <= 100:
        raise ValueError("预算、人数、天数、住宿晚数或房间数无效")
    factors = {"整趟": 1, "每人": people, "每日": days, "每晚": nights,
               "每房": rooms, "每次": 1, "每日每人": days * people,
               "每晚每人": nights * people, "每晚每房": nights * rooms}
    known = estimated = 0.
    unknown = []
    not_applicable = []
    coverage = []
    seen_ids = set()
    expense_ids = {e.expense_id for e in expenses if e.expense_id}
    for expense in expenses:
        if expense.expense_id:
            if expense.expense_id in seen_ids:
                raise ValueError("重复的费用 ID")
            seen_ids.add(expense.expense_id)
        if expense.included_in and expense.included_in in expense_ids:
            not_applicable.append(expense.label+"（已包含在其他费用）")
            continue
        if expense.category == "交通" and expense.label == "往返目的地" and not include_round_trip:
            not_applicable.append(expense.label)
            continue
        if expense.certainty == "不适用" or (nights == 0 and expense.category == "住宿"):
            not_applicable.append(expense.label)
            continue
        coverage.append(expense.category)
        if expense.unit_price is None or expense.certainty == "未知" or expense.source == "未提供":
            unknown.append(expense.label)
            continue
        if not math.isfinite(expense.unit_price) or expense.unit_price < 0:
            raise ValueError("费用必须为非负有限数")
        amount = expense.unit_price * factors[expense.unit] * expense.occurrences
        if expense.certainty == "已知" and expense.source in ("用户", "已核验来源"):
            known += amount
        else:
            estimated += amount
    if known > total_budget:
        status = "超预算"
    elif known + estimated > total_budget:
        status = "估算超预算"
    elif unknown:
        status = "费用待确认"
    elif estimated:
        status = "估算范围内"
    else:
        status = "已知费用范围内"
    notices = ["往返目的地交通" + ("计入" if include_round_trip else "不计入") + "预算。"]
    if unknown:
        notices.append("未获可靠价格的费用未按零元计算，无法保证最终不超预算。")
    if estimated:
        notices.append("估算价格可能变动，不代表实际最终消费。")
    return BudgetResult(status=status, total_budget=total_budget,
                        known_total=round(known, 2), estimated_total=round(estimated, 2),
                        unknown=unknown, remaining_known=round(total_budget-known, 2),
                        estimated_remaining=round(total_budget-known-estimated, 2),
                        expected_total=round(known+estimated, 2),
                        not_applicable=not_applicable, coverage=sorted(set(coverage)), notices=notices)


def choose_with_budget(scores: list[PlaceScore], prices: dict[str, float | None],
                       available: float, required_ids: set[str] | None = None) -> tuple[list[str], list[str]]:
    """Choose required first, then high ranked priced options. Unknown prices stay unresolved."""
    required_ids = required_ids or set()
    selected, unresolved = [], []
    remaining = available
    for score in sorted(scores, key=lambda s: (s.poi_id not in required_ids, -s.total, s.poi_id)):
        price = prices.get(score.poi_id)
        if price is None:
            if score.poi_id in required_ids:
                selected.append(score.poi_id)
            unresolved.append(score.poi_id)
            continue
        if not math.isfinite(price) or price < 0:
            raise ValueError("门票费用无效")
        if score.poi_id in required_ids or price <= remaining:
            selected.append(score.poi_id)
            remaining -= price
    return selected, unresolved


def group_trip_places(places: list[VerifiedPlace], days: int, stay_minutes: int = 90,
                      window_minutes: int = 540) -> list[list[VerifiedPlace]]:
    """Cluster verified attractions across days; per-day traffic still needs routing."""
    if not 1 <= days <= 60 or not 15 <= stay_minutes <= 480 or window_minutes <= 0:
        raise ValueError("跨天分组参数无效")
    candidates = {p.poi_id: p for p in places if p.category == "景点"}
    selected = sorted(candidates.values(), key=lambda p: p.poi_id)
    capacity = min(6, max(1, window_minutes // stay_minutes))
    if len(selected)>days*capacity:
        raise ValueError("给定天数和时段不足以容纳所有候选景点，请减少可选地点")
    if not selected:
        return []
    def distance(a,b):
        x,y=map(float,a.location.split(",")); u,v=map(float,b.location.split(","))
        return math.hypot((x-u)*math.cos(math.radians((y+v)/2)),y-v)
    anchors=[selected[0]]
    while len(anchors)<min(days,len(selected)):
        remaining=[p for p in selected if p not in anchors]
        anchors.append(max(remaining,key=lambda p:(min(distance(p,a) for a in anchors),p.poi_id)))
    groups=[[a] for a in anchors]
    for place in selected:
        if place in anchors:
            continue
        # Assign to the closest existing cluster with capacity; avoid one day
        # consuming all nearby candidates while other days remain empty.
        group=min((g for g in groups if len(g)<capacity),
                  key=lambda g:(min(distance(place,p) for p in g),len(g),anchors.index(g[0])))
        group.append(place)
    return groups

