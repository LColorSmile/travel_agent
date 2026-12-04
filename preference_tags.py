"""Small, inspectable tourism interest taxonomy based on returned POI types."""
from dataclasses import dataclass
import re


TAGS = {
    "自然风光": {
        "aliases": ("自然风光", "自然景观", "山水", "亲近自然", "山林", "海景"),
        "type": ("自然景观", "森林公园", "湿地公园", "山岳", "海滨", "海滩",
                 "湖泊", "瀑布", "风景区", "城市公园"),
        "name": ("森林公园", "湿地公园", "海湾", "山", "湖", "滨江公园"),
    },
    "历史文化": {
        "aliases": ("历史文化", "历史", "文化古迹", "古迹", "人文", "博物馆", "古城"),
        "type": ("名胜古迹", "古迹", "遗址", "博物馆", "文物保护", "历史建筑", "寺庙"),
        "name": ("古城", "古寺", "遗址", "博物馆", "古街"),
    },
    "休闲娱乐": {
        "aliases": ("休闲娱乐", "休闲", "娱乐", "游乐", "主题乐园"),
        "type": ("游乐园", "主题公园", "度假村", "休闲场所", "休闲娱乐", "剧院"),
        "name": ("游乐园", "主题乐园", "欢乐谷"),
    },
    "亲子": {
        "aliases": ("亲子", "带孩子", "带娃", "儿童", "家庭出游"),
        "type": ("儿童乐园", "动物园", "水族馆", "科技馆", "亲子"),
        "name": ("动物园", "海洋馆", "儿童乐园"),
    },
    "美食": {
        "aliases": ("美食", "小吃", "特色餐饮", "地道餐厅"),
        "type": ("餐饮服务", "特色/地方风味餐厅", "小吃快餐店"),
        "name": ("美食街",),
    },
}
TRANSPORT_WORDS = ("步行", "少走路", "减少步行", "自驾", "开车", "公交", "地铁", "打车",
                   "低预算", "省钱", "便宜", "预算", "赶时间")
NEGATIONS = ("不想去", "不喜欢", "避开", "排除", "不要", "不去", "拒绝")


@dataclass(frozen=True)
class TagEvidence:
    tag: str
    match: float | None  # None means the returned data cannot establish a category.
    evidence: str
    source: str


def normalize_interests(text: str, explicit: list[str] | None = None,
                        excludes: list[str] | None = None) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return interests, exclusions and unknown semantic requests in stable order."""
    text = text or ""
    requested = set()
    excluded = set()
    unknown = set()
    for label, rule in TAGS.items():
        for alias in rule["aliases"]:
            if alias not in text:
                continue
            for match in re.finditer(re.escape(alias), text):
                before = text[max(0, match.start()-9):match.start()]
                if any(before.endswith(neg) or re.search(re.escape(neg) + r".{0,4}$", before)
                       for neg in NEGATIONS):
                    excluded.add(label)
                else:
                    requested.add(label)
    for values, target in ((explicit or [], requested), (excludes or [], excluded)):
        for value in values:
            clean = value.strip()
            if not clean or any(word in clean for word in TRANSPORT_WORDS):
                continue
            match = next((tag for tag, rule in TAGS.items()
                          if clean == tag or clean in rule["aliases"]), None)
            if match:
                target.add(match)
            elif values is explicit:
                unknown.add(clean)
    requested -= excluded
    return tuple(sorted(requested)), tuple(sorted(excluded)), tuple(sorted(unknown))


def tag_evidence(place, tag: str) -> TagEvidence:
    if tag not in TAGS:
        return TagEvidence(tag, None, "未建立该兴趣的可靠映射，待确认", "unknown")
    if tag == "美食" and place.category == "餐厅":
        return TagEvidence(tag, 1.0, "高德餐饮类别", "category")
    if place.category not in ("景点", "餐厅"):
        return TagEvidence(tag, 0.0, "地点类别不属于该旅游兴趣", "category")
    if tag == "美食" and place.category == "景点":
        # Food streets can be scenic POIs, but never infer food from a generic site.
        pass
    elif place.category == "餐厅":
        return TagEvidence(tag, 0.0, "高德餐饮类别与景点兴趣不符", "category")
    kind = place.type or ""
    code = place.typecode or ""
    rule = TAGS[tag]
    strongest = next((term for term in rule["type"] if term in kind), None)
    if strongest:
        return TagEvidence(tag, 1.0, f"高德类别含“{strongest}”"
                           + (f"（类型编码 {code}）" if code else ""), "type")
    name_hint = next((term for term in rule["name"] if term in place.name), None)
    if name_hint and (code.startswith("11") or (tag == "美食" and place.category == "餐厅")):
        return TagEvidence(tag, .6, f"高德景点类别已验证；名称“{name_hint}”仅作辅助线索", "name")
    if any(term in kind for other, config in TAGS.items() if other != tag
           for term in config["type"]) and "风景名胜;" in kind:
        return TagEvidence(tag, 0.0, "高德细分类指向其他明确主题", "type")
    return TagEvidence(tag, None, "只有宽泛类别或属性不足，不能确认该主题", "unknown")


def same_site(parent, child) -> bool:
    """Require an explicit Amap parent ID; closeness and name alone are insufficient."""
    return bool(child.parent_poi_id and child.parent_poi_id == parent.poi_id
                and child.poi_id != parent.poi_id and child.city == parent.city)


def dominant_theme(place) -> str | None:
    known = [(tag, tag_evidence(place, tag)) for tag in TAGS if tag != "美食"]
    matches = sorted((tag for tag, evidence in known if evidence.match == 1.0))
    return matches[0] if matches else None

