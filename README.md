# 旅途智能体（本地演示）

基于 FastAPI、OpenAI Agents SDK、模型接口与高德 Web 服务的本地旅游规划项目。普通单日及单目的地多日请求由 Python 确定搜索词、核验地点、分配日期与预算并核验路线；复杂语义和补充内容可由模型处理。无需注册登录、数据库或额外中间件。

## V1.0 当前实现（2026-12-03）

普通单日与单目的地多日由服务端 Python 主导；有向路段由高德核验，未核验地点、预算未知项及部分完成日期均明确标注。修订已有多日计划时，系统重新检查旧日期对新预算、时间、交通方式、站数、必去和排除约束的适用性；未通过的旧日程不再沿用。整趟默认最多 6 次真实组合验证，已完成日期的未使用检查机会可在各日获得基础机会后分给部分完成日期；额外本地组合枚举默认最多 900 次，不提高高德请求总上限。同等站数与硬约束下，真实步行路段明显更长且质量分差距较小时，优先较短方案；90 分钟及以上的普通步行段给出明显提示。具体规则与仍存在的限制见 [最终验收](docs/FINAL_ACCEPTANCE.md)。

正式开发与面试讲解见 [项目技术总览](docs/PROJECT_OVERVIEW.md)。各批验收是历史快照，遇到不同结论以当前源码及重新运行结果为准。

## 本地运行

在项目目录打开 PowerShell，使用 Python 3.10+：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

在项目目录创建 `.env`（不要提交或公开）：

```dotenv
DEEPSEEK_API_KEY=你的模型密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
MODEL_NAME=你所使用的模型名称
AMAP_KEY=你的高德Web服务密钥
```

```powershell
python -m uvicorn main:app --host 127.0.0.1 --port 8500
```

打开 `http://127.0.0.1:8500/`。本地历史保存在 `sessions.json`，不要将其连同 `.env` 分享。已经占用 8500 端口时可改为其他端口。

测试（不消耗真实接口额度）：

```powershell
python -m unittest discover -v
python -m py_compile main.py trip_multiday.py trip_selection.py planning_task.py planning_output.py planning_core.py travel_tools.py trip_needs.py AgentFirst.py
```

地图前端测试：在当前 Windows 环境直接运行 `node test_map_race.js` 可能因父目录的 Node `realpath` 权限报 `EPERM`；可用等价方式：

```powershell
node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))"
```

## 业务流程

1. 用户提供目的地、天数、预算和偏好；没有目的地时只能返回补充信息提示。
2. 普通单目的地请求由 Python 先执行确定性地点搜索；其他复杂对话可以由模型调用工具。服务端检查高德结果的 POI ID、名称、城市、坐标、分类和来源。指定名称查询必须匹配目标身份。
3. 已核验候选按地理邻近初步分组，多日请求由服务端逐日调用单日选点算法，分组不等于已核验路线；必去点、日期、跨天去重及整趟额度统一约束。
4. `PlanDayRoute` 使用真实路段校验每一天的时间窗口；同集合有额度时继续优化顺序，尊重必去点和固定顺序；失败日期不清除其他已核验日程。
5. 已知和估算费用在选点前从整趟预算扣除；跨日门票共享余额。未知费用保持待确认，单日不用住宿时标不适用。只从选中版本生成具体地点、路线、预算和统计。
6. 前端分别显示多段真实路线，快速切换时作废旧地图请求和旧会话响应。

高德返回地点并不证明当天营业、门票有货或景点可以按时到达；营业时间、预约、排队和实时价格仍要单独确认。地图服务查询失败时不生成虚假的地点或真实路段。

## 可选结构化预算参数

网页聊天支持在消息中写“预算 500 元”。如需按人数、晚数、实际费用做精确核对，可向 `/chat` 发送 JSON，例如：

```json
{
  "message": "规划泉州三天行程，预算 1200 元",
  "destination": "泉州",
  "days": 3,
  "people": 2,
  "nights": 2,
  "rooms": 1,
  "budget_yuan": 1200,
  "include_round_trip": false,
  "expenses": [
    {"category": "住宿", "label": "住宿报价", "unit_price": 200,
     "unit": "每晚每房", "certainty": "已知", "source": "用户"},
    {"category": "餐饮", "label": "用餐估算", "unit_price": 50,
     "unit": "每日每人", "certainty": "估算", "source": "用户"}
  ]
}
```

`ticket_prices_yuan` 可传用户已核对的 `{高德POI_ID: 每人门票价格}`，已知费用会参与可选景点筛选；其余门票仍按未知处理。默认预算不含往返目的地交通，`include_round_trip=true` 且提供对应费用时才纳入。住宿晚数未提供时假设为 `days-1`；要精确计算请显式填写。网页暂未提供逐项费用表单，结构化字段供本地 API 演示。

费用 `certainty` 支持 `已知`、`估算`、`未知`、`不适用`；`source` 使用 `用户`、`已核验来源`、`未提供`。`unit` 支持 `整趟`、`每人`、`每日`、`每晚`、`每房`、`每次`、`每日每人`、`每晚每人`、`每晚每房`；`occurrences` 为次数，默认为 1。已有包含关系时可填 `expense_id` 和 `included_in`，相同费用 ID 会报错。已填整趟门票费用和逐 POI 价格时，系统不会把两者重复加总，但会提示用户确认覆盖范围。`/chat.budget` 返回 `known_total`、`estimated_total`、`expected_total`、`estimated_remaining`、`unknown`、`not_applicable` 与 `coverage`；费用未知时不能据此保证实际不超预算。

普通多日默认每天两站；“三天总共六站”与“每天两站”分别解析，`day_desired_stops` 可指定 `{天数: 目标站数}`，`day_must_visit_poi_ids` 可将已核验 POI ID 绑定日期。默认同一景点不可跨天重复占名额，用户明确重复访问时可传 `repeat_poi_ids` 并按实际访问次数计费。合法 `start_date` 决定日历日期；未提供时返回 `travel_date: null`。调整某天时携带 `session_id`，例如“调整第2天的路线”，会沿用此前保存的结构化需求并保留其他有效日期。整趟地图和模型请求上限不按天重置；单个日期先分得可用的组合与地图额度。已核验酒店作为每日路线锚点尚未接入。

`must_visit_poi_ids` 可传用户明确指定的必去地点 ID；自然语言中的“必去／必须去／一定要去”也会尝试匹配本轮已核验地点。无法匹配或没有安排时会提示用户，不会擅自删除已识别的必去点。

`destination` 可用于强制地点工具使用用户指定的城市；网页自然语言中“目的地：泉州”“去泉州旅游”也会尝试识别。复杂表述或跨城市行程建议在 API 请求中显式提供该字段。

## 参数与边界

| 项目 | 默认值/规则 |
| --- | --- |
| 单日时间 | 09:00–18:00，属于规划假设 |
| 停留时长 | 每个景点默认 90 分钟，允许 15–480 分钟 |
| 换乘缓冲 | 每段额外 10 分钟，允许 0–60 分钟 |
| 每日景点上限 | 6 个 |
| 候选上限 | 6 个；≤4 个地点有限枚举，更多地点最多 12 次直线距离 2-opt 迭代 |
| 地图优化附加调用 | 最多 8 个新的方向性路段，优化检查最长 8000 毫秒；单路段请求 8 秒超时 |
| 地图查询 | 单次规划全部高德 HTTP 请求统一受 PLANNING_MAX_MAP_CALLS（默认 30）限制；POI、天气、基础路线、优化路线、删点重算、独立路线、多日路线及有效 plan_id 的静态地图均计数。单日额外优化最多 8 个新路段仅是局部限制，不等于总请求上限。 |
| 景点权重 | 有偏好：偏好 .35／价值 .25／位置 .20／消费 .10／时间 .10；无偏好：价值 .40／位置 .30／消费 .15／时间 .15 |
| 地点价格 | 不自动臆测；未知费用不计为零，预算结果标待确认 |
| 整趟多日组合检查 | `PLANNING_MAX_COMBINATION_CHECKS=6` 为整趟总量；先给各日期基础机会，未使用的机会可对部分完成日期再试一次；本地枚举另受 `PLANNING_MAX_LOCAL_COMBINATIONS=900` 限制（有效范围 1–3000） |

评分归一化范围为 0–1；游览价值用高德有效评分除以 5，位置用距已选锚点的直线距离 `max(0,1-km/12)` 计算（**12 千米截断**，按当前 `planning_core.rank_places` 源码；早期“20 千米”记述已失效），已知门票按 `1/(1+价格/100)` 计算，时间基于路线工具收到的停留时长（若未指定，90 分钟是规划假设）。没有有效指标时排除该项权重，显示可用权重比例（数据完整度），同分按 POI ID 排序。模型可提供偏好词辅助匹配；没有有效数据时不会伪造评分。

高德 [开放平台服务协议](https://lbs.amap.com/pages/terms) 对存储、缓存地图相关内容有限制，因此没有设置跨请求 POI／路线持久缓存；一次规划内仅复用已经查询的有向路段。完整行程的景点、餐饮、住宿可通过 `SearchPlaces` 最多 3 路并行获取。响应 `metrics` 报告耗时、地图调用次数、地点候选验证通过率、偏好匹配度、单日时间可行率、路线前后交通秒数、单轮路段复用次数和可获得的模型调用次数；未取得分母时相应比率为 `null`，地图静态图另走 `/map`，不计入聊天请求的地图次数。目前不声称跨请求缓存命中率。

设计与测试说明见 [开发文档](docs/DEVELOPMENT.md)。

第四、五批固定数据可运行 `python batch4_fixed_experiment.py`、`python batch5_fixed_experiment.py` 和 `python batch5_benchmark.py`；完整回归使用 `python -m unittest discover -q` 和上述前端地图测试。隔离真实接口探针为 `python batch5_real_probe.py`，会消耗自己的真实高德/模型额度，不属于离线测试。当前验收见 [第五批验收](docs/ROUND2_BATCH5_ACCEPTANCE.md) 与 [最终验收](docs/FINAL_ACCEPTANCE.md)。

## 第二轮核心业务修复

每次聊天生成 plan_id；PlanDayRoute 接受 day_id（从 1 开始）并返回 revision，同一天多次候选只显示选中方案，失败尝试不覆盖已有可行日程。明确调整历史会话时，响应的 replaces_plan_id 指向被调整的计划；可行旧日期保留为带来源的快照。文字、地点卡片、地图、票价与统计读取同一有效版本。没有已验证地点时不返回模型生成的具体地点；天气和问候保持正常。营业及入场仍需另行确认。

可配置 PLANNING_MAX_MODEL_CALLS=12 和 PLANNING_MAX_MAP_CALLS=30，按一次完整聊天统一计算模型和高德请求；有效计划 ID 的静态地图出图在当前进程共享地图额度。达到限额后保留已核验可行日程。地图服务响应不落盘缓存。历史地图跨进程恢复时仍可显示，但旧任务计数器已经失效。交通优化的原始/最终耗时仅在景点集合相同且约束一致时比较；删点属于景点组合变化。

运行 python -m unittest discover -q 与 node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))" 进行回归。修改记录和真实接口复测见 ROUND2_ACCEPTANCE.md。

日期说明：/chat 可传 start_date=YYYY-MM-DD，也可在消息中写出完整年月日；输出中的 day_id 表示旅游第几天，revision 表示同日修订，travel_date 仅在用户给出合法日期时计算。不提供日期时不自行推断实际日历日期。

## 第二轮第二批：单日决策算法（2026-12-02）

普通单日规划在 `main.chat` 内先标准化需求，再由 Python 生成固定的候选搜索序列，调用高德核验地点，由 Python 在全部已验证候选中尝试受限组合和实际有向路线；有空缺或复杂语义时才调用模型补充。模型提交的路线仍由 `PlanningTask.register` 校验。多日场景沿用现有 `day_id` 和版本管理，不提供新的跨天全局优化。

无兴趣偏好时的基础关键词为「景点、公园、历史古迹」；自然风光为「自然风景、公园」；历史文化为「历史古迹、博物馆」。必去和固定顺序中提到的具体地标先搜索。餐饮和住宿只有用户明确提出时才搜索。一个任务内相同搜索或有向路段会复用已查询结果，不做跨请求的地图数据缓存。每次规划默认最多 5 次候选搜索，整体高德 HTTP 上限仍为 30 次，并给路线预留 8 次；组合验证默认至多 6 次，每轮最多考虑 10 个组合候选。实际上限以最先触发的限制为准。

单个景点评分沿用原权重（有兴趣 35/25/20/10/10，无兴趣 40/30/15/15），依次是兴趣、评分代理、相对已选地点位置、已知门票、计划停留时长；不适用指标不参与分母，应有但缺失的指标重新归一化并单独标示。`PLANNING_CONFIDENCE_LAMBDA=0.20` 将资料来源可靠度纳入温和修正。标签以高德细分类为主要依据，只有经验证的名称线索才作辅助，不能据此推断营业或票价。组合质量评价使用实际路线、偏好、评分代理和类型多样性，站点未达到要求时标记「部分完成」，未知门票不当作免费。

`/chat` 可选字段：`interest_tags`、`excluded_tags`、`transport_mode`（walking/driving/transit）、`intensity`（easy/normal/busy）、`desired_stops`、`fixed_order_poi_ids`、`start_time`、`end_time`、`stay_minutes`；已有目的地、预算和必去 POI ID 字段继续有效。未提供时默认步行、普通强度、两站、09:00—18:00、每站 90 分钟。文字表达的固定顺序须查询到对应地标；含有该名称的商店不能代替指定地标。返回的 `metrics` 增加 `search_calls`、`search_history`、`search_query_reused`、`route_checks` 和 `combination_quality`。指标及受控真实回归详见 [第二批验收报告](docs/ROUND2_BATCH2_ACCEPTANCE.md)。

验证：`python -m unittest discover -q`；`node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))"`。实际高德查询会产生调用，离线自动化测试使用合成地点与有向路段桩。

## 第二轮第三批：候选质量、体验与诊断（2026-12-03）

普通单日规划优先查询用户明确指定的地标，再按兴趣或无偏好基础关键词取得候选。若独立旅游站点或类别覆盖不足，会在剩余搜索额度和路线预留内定向补充；地标在第一页未确认且返回满页时可查第二页，仍未确认时可试城市限定名称。原始名称、别名、区县和 POI 分类共同约束身份；包含地标词的商家与设施不能冒充地标。缺少证据时明确返回未完成。当前使用高德 v3 地点搜索；[官方参数文档](https://lbs.amap.com/api/webservice/guide/api-advanced/search/)建议每页不超过 25 条。默认 `PLANNING_SEARCH_PAGE_SIZE=10`（1—25）、`PLANNING_SEARCH_MAX_PAGES=2`（1—3）、`PLANNING_MAX_VERIFIED_CANDIDATES=36`（3—80）；一次翻页也消耗一次搜索请求和地图请求。原有模型 12／地图 30／搜索 5／路线预留 8／组合检查 6 的默认额度未提高。

地点的 `site_profile` 从高德细分类及父 POI 信息推导旅游站点适用性，属于程序经验判断，不是景区评级。非用户指定的设施与未证实可独立游览的内部点不占默认站点；明确指定的 POI 仍保留。单点原有权重维持不变；方案质量额外给出 `legacy_total`（原口径）与 `total`（含温和适用性和交通负担调整），同一集合仍先比较已核验的真实交通耗时，跨集合先满足用户要求的站数再比较体验分。未知门票不计为免费。若最短停留加每段 10 分钟缓冲已超过窗口，直接注明确定性的时间不足，不耗费路段请求。

步行单段建议阈值由 `PLANNING_WALK_SEGMENT_EASY_MINUTES=20`、`PLANNING_WALK_SEGMENT_NORMAL_MINUTES=35`、`PLANNING_WALK_SEGMENT_BUSY_MINUTES=50` 控制；日内交通占时间窗建议比例 `PLANNING_DAILY_TRAFFIC_SHARE=.30`。这些只是体验软评价，超出会在结果提示并适度降低方案评分；明确提出徒步不套用普通步行软限制，不改变用户指定的交通方式或停留时间。轻松强度默认停留 120 分钟，09:00—13:00 两站加缓冲至少需要 250 分钟，故只能标为部分完成。

`/chat` 的 `metrics.diagnostics` 返回本次任务的搜索、地标匹配、去重与淘汰、组合验证、终止码和最终方案摘要；只记录必要的关键词、数量、POI ID 及原因，不保存高德原始响应或 API Key。用户正文仅显示未完成原因和必要的体验提示。历史第二批真实结果属于当时的地图响应与源码快照，第三批受控复测和固定数据对照见 [第三批验收报告](docs/ROUND2_BATCH3_ACCEPTANCE.md)。

