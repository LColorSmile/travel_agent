# 核心业务优化与验证记录

> 下文早期批次描述保留当时验收语境；当前实现与新验证数据以 [第五批验收](ROUND2_BATCH5_ACCEPTANCE.md)、[最终验收](FINAL_ACCEPTANCE.md) 和当前源码为准。特别是“普通多日仍依赖模型”“前五条候选”等历史描述已经不代表当前源码。

## V1.0.1 本机更新与复核（2026-12-15）

### 地点与路线

- `trip_needs.py` 识别“先开元寺，再西街”等顺序要求，核验完整顺序。搜索额度耗尽且指定地标仍未核实时，直接返回未完成原因，模型不能补造缺失地点。
- 普通步行多日、每天两站时，先检查可与另一个独立景点在约 35 分钟内搭配的候选数。覆盖不足时，在原有搜索上限内定向补查。历史文化场景可补查历史文化街区、寺庙等。这里只估算距离，不能据此声明路线可行。
- `trip_multiday.py` 在候选有余量时，暂缓安排与最近候选估算步行超过 50 分钟的非必去点，先平衡各日站数。候选不足或重分配时仍可使用备选。明确徒步与非步行行程不使用上述远点筛选。指定到某日的必去点和固定顺序受保护。
- `trip_selection.py` 在多日两站且有足够核验机会时先验证成对方案，保留退回单站的机会。可用额度允许且无固定顺序时比较反向路段。路线核验、搜索与模型调用上限均未提高。
- `travel_tools.DayRouteResult` 保留 `removed`，并增加 `time_removed` 与 `budget_removed`。处理候选淘汰时依据结构化字段区分路程超时和门票超额。预算待确认提示不能作为超支证据。行程选点前的门票过滤会记录到 `metrics.diagnostics.combinations` 的 `ticket_check` 阶段。

### 交互与回归

- `trip_revision.py` 与 `main.py` 处理跨轮行程约束。修改日期、交通或预算时重新检查保留日。无新路段的规划结果清空原地图，普通天气对话保留已有行程。历史卡片使用产生它的方案编号。
- `index.html` 和 `static/js/app.js` 将可选费用按整趟合计提交。漏填总额时用浏览器表单校验提示，避免把临时错误写入聊天。正文保留未完成原因与费用提示，地点编号、评分和备选信息可展开。
- 本机使用项目虚拟环境，依赖清单包含 `socksio`，用于兼容 HTTP 客户端读取 SOCKS 代理设置的情况。会话隔离的离线测试和真实样例分别记录在[最终验收](FINAL_ACCEPTANCE.md)。在项目根目录运行以下命令即可复查离线结果。

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -q
node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))"
.\.venv\Scripts\python.exe -B batch5_fixed_experiment.py
.\.venv\Scripts\python.exe -B batch5_benchmark.py
```

## V1.0 第五批实现与操作记录（2026-12-03）

本批没有提高默认高德、模型、搜索或组合请求上限。`trip_selection.select_day` 在申请真实组合检查前计算最低停留时间与缓冲，并对同一天、相同有向站序、交通方式、时间窗、停留、预算和需求约束的组合做任务内去重；缓存失败不跨任务保留。新增 `PLANNING_MAX_LOCAL_COMBINATIONS=900`（最大 3000）为不产生 HTTP 的本地枚举设独立界限。`trip_multiday.allocate_days` 仍依次保障各日初始机会，剩余整趟组合额仅对部分完成日期做一轮有界重分配；从整趟已核验池挑选必去点附近的备选，但最终仍需调用真实有向路段。`PlanningTask._prefer` 在必去、覆盖程度相同且步行路段差异至少 45 分钟、较长单段至少 90 分钟、综合评分差不超过 0.06 时，优先已经核验的较短方案；明确徒步请求不适用该软规则。相关建议阈值不是用户硬约束。

`trip_multiday.revalidate_retained` 在沿用调整前日期时复核当前目的地、POI 身份、日期、交通方式、时间窗、站数、必去、顺序、排除条件及整趟已知门票余额，并重新计算质量和评分细节。`PlanningTask.register` 校验路段起终点与最终站点顺序一致；`planning_output` 的最终景点卡必须与已选 POI ID 一致。`main.chat` 的新文本预算、新站数及新时间窗会覆盖继承的旧约束。`planning_task.publish_task` 只向本进程短暂公布静态地图额度计数，不继续保留整个任务的地图查询响应；进程重启后的历史静态图计数无法跨进程恢复。`main._db_load` 遇到损坏的本地会话文件返回服务不可用并保留原文件，不把私密会话覆写为空。前端 `static/js/app.js` 防止重复发送和旧响应覆盖，并移除含会话内容的调试输出。

调试字段 `metrics.phase_ms` 包含 `need_parse`、`candidate_search`、`scoring`、`route_validation`、`selection`、`model`（仅调用模型时）及 `output`；`scoring` 和 `route_validation` 已包含在 `selection` 内，不可加总作为端到端时间。还提供 `combination_reused`、`local_combinations`；任务内查询和有向路段复用沿用原有逻辑。失败分支可能只包含已执行阶段，未记录的阶段不能解释为耗时零。离线对照执行 `python batch5_fixed_experiment.py`、`python batch5_benchmark.py`；整套自动化 `python -m unittest discover -q`，地图竞态 `node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))"`。在线探针 `python batch5_real_probe.py` 会消耗真实服务请求，隔离会话且仅输出脱敏摘要；结果与源码指纹见 [第五批验收](ROUND2_BATCH5_ACCEPTANCE.md)。

## 第二轮第四批：整趟预算和普通多日规划（2026-12-03）

- `main.chat` 对有目的地的普通多日请求调用 `normalize_needs`、`run_base_search`、`allocate_days`，不等待模型自行调用工具。`trip_multiday.day_targets` 将“每天 N 站”“总共 N 站”及指定日期目标分别计算；未给出日期不造日历日。`day_requirements` 约束必去名称、POI ID 和固定顺序在指定日期；已验证候选按地点独立性和邻近分组，有余额时对过稀的日期从有盈余的日期转移可选地点，并可交换可选地点降低近似交通负担。所有正式路线仍由原 `_plan_day_route` 查真实有向路段并由 `PlanningTask.register` 再校验。
- 预算：`planning_core.Expense` 增加 `不适用`、按日/晚/房/次与次数、明确的包含关系；`evaluate_budget` 返回预计剩余额度及费用覆盖范围。`main.chat` 在选择前扣除整趟已知费用及估算预留，之后仅按**最终选中** POI 的访问次数计算已知票价；没有可靠票价时保留未知。一天不住宿自动不适用，未填住宿晚数按 `days-1` 假设并在页面提示。填写聚合门票费用时不重复计入逐 POI 价格，具体覆盖范围请用户确认。
- 整趟版本：任务保持同一个 `plan_id` 和全局地图、模型、搜索、组合计数器；`day_needs` 为各 `day_id` 保存目标与硬约束，`register` 检查跨天去重及累计门票、保留满足约束的既有日程。只调整第 N 天时沿用上次结构化输入与未调整日期，按最终选中的日期重算预算。`metrics.diagnostics.multiday`、`budget`、`final` 提供阶段证据；页面只展示各日状态及预算摘要。
- 本批离线最终验证：`python -m unittest discover -q` **102/102**（修改前 **85/85**，增长 17）；`node -e "eval(require('fs').readFileSync('test_map_race.js','utf8'))"` 两组通过；语法检查通过。固定合成数据用 `python batch4_fixed_experiment.py` 复现。真实请求分批做了泉州两日、泉州三日历史、必去开元寺、带**模拟预算输入**的泉州两日、厦门两日及隔离会话中的第 2 天调整。具体时间、地图请求、选点、源码版本和仍失败的日期见验收报告；真实场景存在不同修订快照，不能把它们伪装为统一最终版本的复测。
- 局限：用户给出的估算仍非实际报价；未知费用不能保证真实不超预算；住宿不具备酒店锚点路段，跨天车辆/住宿联动不完整；已确认某些主题多日组合仍会因 6 次整趟组合检查而只能部分完成。下一批集中性能与最终验收，不继续主动增加核心业务功能。

记录日期：2026-12-01。以下结果仅针对当次源码及所列测试环境，不代表不同模型、城市或实时交通下的普遍效果。

## 修改前后结构

| 环节 | 修改前 | 修改后 |
| --- | --- | --- |
| 搜索与校验 | 搜索结果只要求 ID、名称和坐标；单日路线本轮校验 ID/名称 | `planning_core.VerifiedPlace` 统一校验城市、分类、坐标和来源；搜索去重；指定名称精确匹配；单段路线也校验位置 |
| 推荐文字 | 模型自由写地点，主要靠提示词约束 | `main._grounded_reply` 只展示工具实际查询出的具体地点及可行日路线；无数据时提示待确认 |
| 景点选择 | 模型初选；没有程序综合分 | `rank_places` 归一化、按有效权重重算，提供稳定排序和评分理由；路线不足时按分数删可选地点 |
| 预算 | 模型按提示描述预算 | `evaluate_budget` 区分整趟、人数、晚数、房间、估算和未知；已知门票参与候选过滤，必去超额报错 |
| 单日顺序 | 最近邻 + 少量近似候选，每次最多比较两个顺序 | ≤4 站有限枚举；较多站有限次最近邻/2-opt；最多 6 个候选、8 个额外有向路段，保留原始可行方案 |
| 多日安排 | 模型自由分天，逐天调用既有路线工具 | `group_trip_places` 可确定性分组并注明尚未校验；已有逐天工具继续负责真实交通和时间 |
| 地图与稳定性 | 已能画多段路线；旧地图请求使用 AbortController 和请求序号防覆盖 | 增加旧会话请求防覆盖；限定查询重试和脱敏错误；记录本轮调用和路段复用次数 |

数据流：用户消息 → 模型调用 `SearchPlaces`／其他地点工具 → `verify_place` → `RankAttractions` → `PlanDayRoute` → `evaluate_budget` → `_grounded_reply` → 前端逐段地图。模型负责语义理解及触发工具；评分、硬性校验及已验证文字输出由程序负责。地图真实路段与各地点的营业状态是不同判断。

## 各阶段改动

1. **真实性**：`planning_core.py` 的 `VerifiedPlace`、`verify_place`；`travel_tools.py` 的 `_search_poi`、`_locate`、`_plan_day_route` 与目的地上下文；`main.py` 的 `_grounded_reply`。避免虚构 ID、城市错配、错误坐标、类别错配和模型自行写出的地点进入已验证列表；用户显式指定目的地时拒绝模型跨城搜索。
2. **评分**：`planning_core.py` 的 `WEIGHTS`、`rank_places`；`travel_tools.py` 的 `RankAttractions`、`_plan_day_route`。使用实际地图评分作为一个可用但不完美的价值信号；有偏好时可匹配候选名称、分类、地址中的关键词。距已选锚点的位置分是近似筛选，不代替真实交通。
3. **预算**：`planning_core.py` 的 `Expense`、`evaluate_budget`、`choose_with_budget`；`travel_tools.py` 的单轮预算与必去地点上下文及 `_plan_day_route`；`main.py` 的 `ChatRequest` 与 `/chat`。非门票费用先占用总预算，门票按用户可靠输入计算；住房按晚数和计价单位计费，缺失的类别显式标注未知。用户明确的必去 ID 优先于模型给出的 `required=false`。
4. **路线**：`travel_tools.py` 的 `_candidate_orders`、`_plan_day_route`、`DayRouteResult.statistics`。比较真实有向路段耗时；优化较差或接口失败时沿用原路线，除非原路线本身就不能在时间窗内安排。超过时段再考虑可选点，`required` 不删，`fixed_order` 不重排。
5. **稳定性**：`travel_tools.py` 的 `SearchPlaces`（3 路受限并发）、`_map_get_json`（一次有限重试）、地图计数；`static/js/app.js` 的 `chatViewId` 与原地图请求序号；`AgentFirst.py` 的天气网络异常脱敏。遵守[高德开放平台服务协议](https://lbs.amap.com/pages/terms)，未加入跨请求地图数据缓存；单次路线规划中按有向路段复用。
6. **验证**：`test_planning_core.py`、`test_chat_integration.py`、`test_route_planning.py`、`test_map_race.js`；此文档和 `README.md`。使用模拟外部调用的测试覆盖缺目的地、无偏好、固定顺序、必去点、预算不足、价格未知、虚构或错误地点、接口超时和多段地图竞态。

## 计算与约束

- 每项分数先归一化为 0–1；有效指标的加权平均为 `Σ(有效权重×指标分)/Σ有效权重`。数据完整度为 `Σ有效权重/Σ配置权重`。无偏好时不生成偏好分，未获取的价格、评分、锚点及停留时长不补零。评分相同按完整度、POI ID 排序。
- 有偏好权重：偏好 35%、高德评分 25%、位置 20%、消费 10%、时间 10%。无偏好权重：高德评分 40%、位置 30%、消费 15%、时间 15%。用户语义词匹配依赖模型调用参数；模型漏调工具时仍只展示已核验地点，但排序可能按无偏好策略。
- 位置指标为距锚点最近的近似直线距离 `max(0,1-km/12)`，以 `planning_core.rank_places` 当前实现为准；旧稿“20 千米”是过期说明。最终路线优劣看地图实际有向交通时间，路段时间向上取整到分钟，每段另加 10 分钟缓冲。
- 单日目标优先保留必去点与时间可行性；在同一景点集合和时间窗口下只选择核验后耗时更短的路线。候选优化的 8000 毫秒为**检查下一次路段之前**的限制，单次已启动请求还可能持续其自身的 8 秒超时。
- 总预算结果：仅“已知”且明确来自用户或已核验来源的费用进入已知合计；估算金额单列；价格缺失或来源未提供进入未知项。`known > budget` 报超额，`known + estimate > budget` 报估算超额，未知费用存在则不能声称确定不超支。

## 真实测试结果与量化对比

| 指标 | 修改前基线 | 修改后 | 解释 |
| --- | --- | --- | --- |
| Python 单元／模拟集成测试 | 14/14 通过 | 35/35 通过 | 运行 `python -m unittest discover -q`；新增校验、预算、异常、跨天及模型输出测试 |
| Python 语法检查 | 通过 | 通过 | `python -m py_compile main.py travel_tools.py planning_core.py AgentFirst.py` |
| JS 地图竞态 | 直接 `node test_map_race.js` 遇 Windows Node `EPERM`，未得结论 | 等价 `node -e ...` 运行通过 | 覆盖地图 fetch、图片解码、重置、多段和会话切换 |
| 四点方向性模拟路段耗时 | 121 分钟 | 3 分钟 | 用修改前“仅比较两个近似候选”的候选集合重建相同模拟情境；新实现查更多候选。**此为测试桩数据，并非真实旅游时间** |
| 原有三点模拟案例 | 已能优化至 40 分钟 | 40 分钟 | 旧逻辑已能处理，未将既有收益归功于这次改动 |
| 高德真实地点查询 | 无此次修改前同条件记录 | 1 个经核验候选 | 单次接口抽样；不能据此推断总体验证通过率 |
| 高德真实步行路段 | 无此次修改前同条件记录 | 1 段可行，1183 秒 | 对两处本轮搜索所得地点进行一次实际路段调用；不包含实时营业验证 |
| 高德真实多段静态图 | 无同条件记录 | HTTP 200，`image/png` | 一次含两段轨迹的静态图请求，响应体 91807 字节 |
| 模型、缓存差异 | 未测 | 未测 | 未对两个真实模型运行同条件规划；无跨请求地图缓存，不报告命中率 |

上述四点模拟例中的路段耗时刻意设置成方向相关；旧候选集合和新候选集合共用同一模拟地图返回值，代码见 `test_route_planning.py::test_four_stops_exceed_old_two_candidate_limit`。真实 API 请求总数依不同抽样调用而不同；单次真实步行抽样包括 2 次 POI 查询和 1 次方向查询。没有执行真实模型计费接口的多模型对比，模型之间的推荐质量与调用耗时仍属未验证。

## 已知限制与后续验证

- **已验证**：接口测试中 POI 存在性、城市与坐标有效性，真实路段与一张真实地图图像；程序在模型编造具体地点时不会把它展示为已核验推荐。
- **设计假设**：地图评分可作“游览价值”的代理；无用户时段时 09:00–18:00、停留 90 分钟、缓冲 10 分钟；自然语言预算只识别“预算 N 元”一类写法；无显式住宿晚数时按 `days-1` 假设。
- **未验证**：真实门票／住宿价格、餐饮消费、开放时段、预约、交通拥堵、出发地往返费用与多模型真实效果。模型漏调用路线工具时会得到待确认提示，无法保证自动完成整趟行程。不同模型的内容差异不能由编排代码完全消除。
- **仍需改进**：真实长期运营中的定位识别、城市行政区粒度与地点别名，精细偏好语义匹配，跨天住宿与交通联合优化，价格来源接入。自然语言目的地只识别部分格式，复杂写法宜显式填 `destination`。当前不为此增加数据库、登录或新的基础设施。

完整启动、预算 JSON 示例及参数默认值见 `README.md`。

## 第二轮第一批修复：版本与请求边界

main.py 中 PlanningHooks 在模型请求前扣 PLANNING_MAX_MODEL_CALLS；travel_tools.py 的 _map_get_json 对所有 POI、天气与路线 HTTP 请求在执行前扣 PLANNING_MAX_MAP_CALLS；静态出图通过 plan_id 在当前进程共享上限。两者默认分别 12、30，可用环境变量调整至 1—200。单日额外路线局部上限仍为 8，但原先 README 所称的 5+8 次地图总请求上限不成立，已纠正。

planning_task.py 的 PlanningTask 按 plan_id、day_id、revision 组织有效版本；本次 PlanDayRoute 的旧式无 day_id 输出使用地点重叠作有限推断，不能把无归属候选当作新日期。跨轮调整采用 replaces_plan_id，并延续未改动的已核验日程快照；此快照不放进本轮工具的 POI 验证表。planning_output.py 仅使用选中的日程和验证通过的地点生成展示，文字与结构化数据绑定；模型原文不能绕过验证。营业与入场未自动校验。

最终统计中，原始与最终交通耗时仅在同一集合与约束下可比；若时间迫使删除景点，original_traffic_seconds 为 null，使用 combination_adjusted_days 标注，selected_traffic_seconds 单列实际选中路线时长。需求缺少可靠价格时仍按未知费用展示。单元与模拟测试运行 python -m unittest discover -q；前端地图测试见 README；真实复测与局限详见 ROUND2_ACCEPTANCE.md。

日期说明：/chat 可传 start_date=YYYY-MM-DD，也可在消息中写出完整年月日；输出中的 day_id 表示旅游第几天，revision 表示同日修订，travel_date 仅在用户给出合法日期时计算。不提供日期时不自行推断实际日历日期。

## 第二批决策实现与验证

- `trip_needs.TripNeeds/normalize_needs`：分开保存目的地、兴趣、排除、交通方式、旅游强度、总预算、必去 ID/名称、固定顺序、停留与时间窗口。单日普通需求由 `main.chat` 创建；复杂自由文本仍可能需要模型补充。`base_search_strategy` 固定关键词；`run_base_search` 判断候选数/分类覆盖并在 `PlanningTask.claim_query` 搜索限额与路线预留之内执行。每次只取高德前 5 条有效结果，明显影响候选代表性。`resolve_fixed_order` 必须找到真实地标，名称里含有“西街”的商店不能替代“西街”。同名地点优先目的地开头的真实地标；市级行政区域内的同名景点仍有歧义。
- `preference_tags.TAGS/normalize_interests/tag_evidence/same_site`：自然、历史、休闲、亲子、美食分别映射高德细分类关键词；代码和分类先于名称，不能确定返回 `None`。否定语形成排除；交通、步行、预算与兴趣分开。只用高德明确 `parent` ID 合并景区子点，近距离的独立 POI 不合并；缺乏父子信息时保持原状。
- `planning_core.rank_places`：每个指标范围 0—1。价值为高德评分/5（仅代理，可靠度 0.65）；位置为 `max(0,1-min(已选锚点直线距离千米)/12)`（仅初排，可靠度 0.65）；消费为 `1/(1+已知门票/100)`；时间为 `1-(计划停留分钟-15)/465`（仅计划假设，可靠度 0.5）；兴趣为已判断标签匹配的均值。配置权重沿用 35/25/20/10/10 或 40/30/15/15。原始 `S=Σ(w×m)/Σ(已观测 w)`；适用项完整度 `C_data=Σ(已观测 w)/Σ(适用 w)`；另以指标来源的可靠度计算 `C_conf=Σ(w×r)/Σ(适用 w)`；最终 `S_adj=S×(1-λ×(1-C_conf))`，`λ=PLANNING_CONFIDENCE_LAMBDA` 默认 0.20，限定 0—0.6。不适用位置/成本/时间在缺锚点、未输入价格、未安排停留时不参加完整度分母。缺失评级不会自动为 0。输出 `metrics`、`metric_sources`、`missing_metrics`、`tag_evidence`、`confidence`、`raw_total` 与 POI ID；同分依置信度、完整度和 ID 稳定排序。
- `trip_selection.select_day`：先校验必去和预算已知票价，按当前景点选可行锚点；对剩余已验证地点按上下文位置分、类型重复与近似额外交通排序；每次插入最多核验有限候选，交由 `_plan_day_route` 验证高德实际有向路段、停留、缓冲、固定顺序、预算。失败则试下一组合，达到任务上限保留旧可行方案，若两站仅安排一站标记部分完成。`PLANNING_MAX_COMBINATION_CHECKS` 默认 6（最大 24），`PLANNING_MAX_COMBINATION_CANDIDATES` 默认 10（最大 24）；实际路线方向与 `_plan_day_route` 的每段缓冲仍由原有模块处理。
- `trip_selection.plan_quality`：同一景点集合先比同交通方式/约束下实际交通耗时；跨集合有偏好时 0.35 兴趣+0.25 高德评分代理+0.25 交通效率+0.15 类型多样性；无偏好时 0.55 价值+0.30 交通+0.15 多样性。单站交通项不适用，交通 `1/(1+耗时/(45 分钟×段数))`，数据缺失时权重重新归一。乘以 `(0.5+0.5×完成站数比例)` 与 `(0.85+0.15×实际计划停留分钟/(窗口分钟×0.6))`（后一比率截断为 1）。预算未知字段独立列出。`PlanningTask.register/_prefer` 在真实性、必去、固定次序、时间窗和已知门票超额验证后比较质量；不同集合的交通变化不能当作同集合排序收益。
- `planning_task.claim_query/claim_route`：仅一次任务内用 `Event` 合并并发同键查询；路段键区分方向、交通方式、坐标与城市。`PLANNING_MAX_SEARCH_CALLS=5`、`PLANNING_ROUTE_RESERVE=8`，共同受 `PLANNING_MAX_MAP_CALLS=30` 限制。模型上限 `PLANNING_MAX_MODEL_CALLS=12`，静态地图仍按有效 `plan_id` 计入。客户端不缓存高德数据跨请求。响应 `metrics.search_history` 仅含城市、关键词和类别，不含 Key。

回归测试：`test_batch2.py` 和原有用例共计见最新 `python -m unittest discover -q` 实际结果，前端 `test_map_race.js` 仍独立执行；同一合成对照数据记录于 `batch2_fixture.py`，实测时先限制地图/模型调用和把会话写入系统临时目录。详细结果、基线与尚未验证项见 `ROUND2_BATCH2_ACCEPTANCE.md`。

## 第二轮第三批：候选质量、地标、体验与结构化诊断（2026-12-03）

本批开始时重跑 70 项 Python 测试、两组 Node 地图竞态测试与语法检查均通过。第二批报告形成后，源码已包含 `place_quality.py`、默认每页 10 条、受限分页与定向补充，但这些新分支尚未直接进入方案评分或全面测试；因此报告的“每词 5 条”和旧真实场景不可直接视为本批修改前的当前实现。

`PlanningTask.diagnostics` 是单次聊天内的有界事实记录：`search` 记录关键词、页码、原始/核验/重复数量、累计有效独立站点与类别分布，`landmarks` 记录地标身份结果，`rejected` 按 POI ID 去重原因码，`combinations` 记录每次组合 ID、实际路线验证状态和真实交通秒数，`termination` 记录触及的阶段性界限，`final` 只根据有效日程生成。`main.chat` 返回 `metrics.diagnostics`，不把尝试中的废弃路线计入最终交通统计，不落盘高德原始搜索响应；API Key 不进入诊断字段。失败码按 `_plan_day_route` 返回状态和提示记录，不凭最终结果猜测某个未尝试地点“无法到达”。

`trip_needs` 按任务限额先查必去和固定顺序名称，第一页未确认且满页时有限查第二页，仍未确认则在额度内尝试 `城市+原始名称`；在区县和地图别名证据不足时由 `choose_landmark` 拒绝歧义。`matches_named_landmark` 不再以任意前缀加地标名的模糊后缀接受地点，实际分类为商家或设施时不接受。用户说“必去某地，再安排一个景点”时解析为目标两站，显式 `desired_stops` 仍优先。当前 `_search_poi` 走高德 v3 文本搜索，`offset/page`、`city/citylimit` 和 `extensions=all` 与[官方 v3 文档](https://lbs.amap.com/api/webservice/guide/api-advanced/search/)对应；一页一次 HTTP 计数，最高 25 条。不同城市和其他候选不按固定名单特判。

`place_quality.site_profile` 给出 `kind/suitability/evidence/independent`：分类可识别的寺庙、博物馆、自然景点可保留独立旅游价值，即使高德给出上层 POI；明确设施和无法确认独立性的内部点默认不占站，用户必去例外。广场、城市公园和街区分别处理，没有一律禁止。`trip_selection.select_day` 在评分代理之外用温和的 `suitability` 排候选、优先测试不同新增地点，在同额度内寻找可行替代；每个候选保留清晰拒绝原因。`PlanningTask._prefer` 在跨集合比较时优先保证明确目标站数和必去地点，再按质量选择；同一站点集合、方式及约束下仍优先真实交通时间。`plan_quality` 除原 `legacy_total` 外报告独立的站点适用性、交通占比、最长步行路段、软警告及调整后的 `total`；阈值为用户体验实验假设，并非官方行业标准。两站最短停留及缓冲已超过窗口时，先记录 `TIME_WINDOW_EXCEEDED`，不靠模型补充无意义候选。

受控真实复测中，09:00—13:00 的轻松两站若每站停留 120 分钟，仅停留就达到 240 分钟，加 10 分钟缓冲至少需 250 分钟，算法不能以缩短用户停留或切换交通方式假装完成。固定“开元寺→西街”在限额内仍没有查到足够可信的西街景点身份；西街检索第一页、第二页及额外的城市限定名称查询均为实际高德响应快照，不能推出该地点不存在。完整逐场结果、同一合成数据的第二批/第三批对照和未解决问题见 `ROUND2_BATCH3_ACCEPTANCE.md`；现有多日模型辅助路线仍未变成跨天全局优化器。
