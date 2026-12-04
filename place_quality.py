"""Conservative, explainable visit suitability from Amap's returned classification."""


def site_profile(place) -> dict:
    """Heuristics for planning, not an official attraction or popularity rating."""
    kind = place.type or ""
    specific = kind.split(";")[-1]
    code = place.typecode or ""
    if place.category != "景点":
        return {"kind":"other","suitability":0.,"evidence":"非景点分类","independent":False}
    if any(token in specific for token in ("停车场","售票处","卫生间","公厕","游客中心",
                                          "出入口","服务中心","商店","便利店")):
        return {"kind":"facility","suitability":.12,"evidence":f"高德细分类：{specific}",
                "independent":False}
    profiles=(
        ("history",.90,("名胜古迹","博物馆","遗址","寺庙","文物保护","历史建筑","古建筑")),
        ("nature",.88,("自然景观","森林公园","湿地公园","山岳","海滨","海滩","湖泊","瀑布")),
        ("park",.70,("城市公园","植物园","公园景区")),
        ("square",.43,("文化广场","休闲广场","人民广场")),
        ("district",.72,("历史街区","文化街区","步行街","古街")),
    )
    for label,score,markers in profiles:
        match=next((marker for marker in markers if marker in specific),None)
        if match:
            return {"kind":label,"suitability":score,"evidence":f"高德细分类：{specific}（{code or '编码未返回'}）",
                    "independent":True}
    if specific.endswith("公园"):
        return {"kind":"park","suitability":.70,"evidence":f"高德细分类：{specific}","independent":True}
    if specific.endswith("广场") and specific!="公园广场":
        return {"kind":"square","suitability":.43,"evidence":f"高德细分类：{specific}","independent":True}
    if specific=="公园广场" and place.name.endswith("广场"):
        return {"kind":"square","suitability":.43,
                "evidence":"高德公园广场分类，名称提示为广场；非官方旅游评级","independent":True}
    if place.parent_poi_id:
        return {"kind":"internal","suitability":.42,
                "evidence":"高德返回父POI ID，但细分类未表明独立旅游站点",
                "independent":False}
    return {"kind":"unclassified","suitability":.5,"evidence":
            f"高德细分类未能确认旅游代表性：{specific}","independent":True}

