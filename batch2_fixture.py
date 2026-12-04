"""Entirely synthetic, fixed data for repeatable algorithm comparisons."""
from planning_core import verify_place
from travel_tools import RouteInfo


RAW = [
    dict(id="poi-old", name="古城遗址", cityname="泉州市", location="118.0000,24.0000",
         type="风景名胜;名胜古迹;遗址", typecode="110000", address="中心区",
         biz_ext={"rating":"4.6"}),
    dict(id="poi-far", name="海湾森林公园", cityname="泉州市", location="118.0800,24.0000",
         type="风景名胜;公园广场;森林公园", typecode="110101", address="海湾区",
         biz_ext={"rating":"4.8"}),
    dict(id="poi-museum", name="城市博物馆", cityname="泉州市", location="118.0100,24.0000",
         type="风景名胜;博物馆", typecode="110000", address="中心区",
         biz_ext={"rating":"4.7"}),
    dict(id="poi-child", name="古城遗址东门", cityname="泉州市",
         location="118.0005,24.0000", parent="poi-old",
         type="风景名胜;名胜古迹;入口", typecode="110000",
         biz_ext={"rating":"4.9"}),
    dict(id="poi-river", name="滨江公园", cityname="泉州市", location="118.0200,24.0000",
         type="风景名胜;公园广场;城市公园", typecode="110101",
         biz_ext={"rating":"4.4"}),
    dict(id="poi-unrated", name="无资料园区", cityname="泉州市", location="118.0300,24.0000",
         type="风景名胜", typecode="110000", biz_ext={"rating":"4.9"}),
]

PLACES = [verify_place(raw,"泉州","景点") for raw in RAW]
assert all(PLACES)
BY_ID = {place.poi_id: place for place in PLACES}
BY_NAME = {place.name: place for place in PLACES}

# Directed synthetic walking minutes. Missing arcs are deliberately expensive.
MINUTES = {
    ("poi-old","poi-far"):100, ("poi-far","poi-old"):115,
    ("poi-old","poi-museum"):10, ("poi-museum","poi-old"):12,
    ("poi-old","poi-child"):3, ("poi-child","poi-old"):4,
    ("poi-old","poi-river"):25, ("poi-river","poi-old"):22,
    ("poi-museum","poi-river"):20, ("poi-river","poi-museum"):18,
    ("poi-far","poi-river"):75, ("poi-river","poi-far"):80,
    ("poi-museum","poi-far"):90, ("poi-far","poi-museum"):95,
}


def route(left, right, city, mode, locations=None):
    assert locations and locations[left][0] == BY_NAME[left].location
    assert locations[right][0] == BY_NAME[right].location
    a, b = BY_NAME[left].poi_id, BY_NAME[right].poi_id
    minutes = MINUTES.get((a,b),55)
    return RouteInfo(mode="步行", origin=left, destination=right,
                     distance=f"{minutes*80} 米", duration=f"{minutes} 分钟",
                     steps="仅供离线模拟", duration_seconds=minutes*60,
                     distance_meters=minutes*80,
                     polyline=f"{BY_ID[a].location};{BY_ID[b].location}")

