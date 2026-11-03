<!-- sudo systemctl stop mysql      # 停止
sudo systemctl start mysql     # 再启动
sudo systemctl disable mysql   # 取消开机自启（需要时再手动 start） -->

# 南海 AIS 实时地图

这个小应用由 Python 后端同时连接 Open Waters AIS 和 AISStream，再通过本地 WebSocket 把合并后的船位推送给浏览器。Token 只在后端读取，浏览器不会看到它。两个数据源按 MMSI 合并，互相补充船型和静态信息，并对航速进行范围检查和交叉校验。

## 运行

```bash
cd /home/sanlan/projects/aisfornh
python -m venv .venv
. .venv/bin/activate       # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
python server.py
```

打开 <http://127.0.0.1:8000>。默认订阅范围是东经 102°–122°、北纬 3°–23°，订阅位置报文和 `ShipStaticData` 船舶静态报文。

`apikey.yaml` 可以使用下面任一种键名：

```yaml
OpenWaters: your_token
AISStream: your_aisstream_token
```

也可以用 `OPENWATERS_API_KEY` 和 `AISSTREAM_API_KEY` 环境变量覆盖配置。`OPENWATERS_APIKEY_FILE` 可指定配置文件（旧的 `AISSTREAM_APIKEY_FILE` 仍兼容）。`/healthz` 可查看连接状态和已缓存船数，不会返回 Token。

## 代码文件结构

```text
aisfornh/
├── server.py                 后端主程序：连接 AIS 数据源、合并校验、推送 /ws、瓦片和 Esri 转发
├── storage.py                MySQL 写库：船舶档案和轨迹点缓冲后批量写入
├── index.html                前端页面：Leaflet 地图、筛选面板、预警统计、船舶详情
├── schema.sql                MySQL 建库建表语句
├── security_model.yaml       安防威胁度模型的全部可调参数（注释里的符号与 README 公式对应）
├── coastline.geojson         南海诸岛岛礁轮廓（hifleet/coastline.py 生成）
├── zones.geojson             所有岛礁融合后的 12 / 24 / 200 海里分层，在他国 24 海里处收住（hifleet/zones.py 生成）
├── island_zones.geojson      每个岛礁单独的 12 / 24 海里范围（hifleet/zones.py 生成）
├── foreign_coastline.geojson 南海周边他国陆地轮廓，来自 Natural Earth 1:10m（hifleet/foreign_coast.py 生成）
├── foreign_zones.geojson     他国 200 海里范围，地图上半透明白色显示（hifleet/zones.py 生成）
├── requirements.txt          Python 依赖
├── todo.txt                  待办和需求记录
├── hifleet/
│   ├── hifleet_info.py       按 MMSI 调 HiFleet 接口查船舶档案（船型、IMO、呼号、尺寸），落盘缓存
│   ├── hifleet_search.py     浏览器版 HiFleet 查询（Playwright），用于调试接口
│   ├── hifleet_tiles.py      HiFleet 底图瓦片：现签 auth_key 的本地代理、磁盘缓存、离线批量下载
│   ├── map.html              hifleet_tiles.py serve 单独运行时的瓦片预览页
│   ├── tile_clean.py         擦掉瓦片里南海诸岛的红色岛礁虚线，生成 street-zh-clean 图层
│   ├── coastline.py          从 HiFleet 瓦片勾勒岛礁轮廓，输出 coastline.geojson
│   ├── regions.py            南海四个群岛的范围框，coastline.py 和 tile_clean.py 共用
│   ├── foreign_coast.py      下载 Natural Earth 国家边界，提取他国陆地，输出 foreign_coastline.geojson
│   ├── zones.py              由岛礁轮廓和他国陆地外扩生成 zones / island_zones / foreign_zones.geojson
│   ├── security.py           岛礁安防威胁度模型：态势 × 身份、邻船、硬规则和告警状态
│   └── flags.py              按 MMSI 前三位 MID 推断船旗国和船旗类型
├── gdelt/
│   ├── README.md             GDELT 模块说明：过滤规则、输出字段
│   ├── gdelt_scs.py          按天下载 GDELT 事件表和 GKG 文章表，过滤中美菲越与南海有关的新闻
│   ├── data/<YYYYMMDD>/      过滤结果：articles.jsonl、events.jsonl、summary.json
│   └── raw/<YYYYMMDD>/       GDELT 原始压缩包缓存（不入库）
└── tests/
    └── test_security.py      威胁度模型单元测试（合成岛礁）
```

本地生成、不纳入版本控制的文件：

- `apikey.yaml`：Open Waters / AISStream 的 Token；
- `mysql.yaml`：MySQL 连接参数（含密码）；
- `vessel_types_cache.json`：船型缓存，重启后恢复用；
- `hifleet/ship_info_cache.json`：HiFleet 船舶档案缓存，删掉会重新查询；
- `hifleet/tiles_cache/`：瓦片缓存，`street-zh` 中文底图、`street-zh-clean` 去掉红色虚线后的中文底图、`sat-zh` 卫星图。

数据文件的生成顺序：`hifleet_tiles.py download` 下载瓦片 → `coastline.py` 生成 `coastline.geojson` → `foreign_coast.py` 生成 `foreign_coastline.geojson`（只需一次）→ `zones.py` 生成三个分层文件（约 30 秒）。`server.py` 运行时只读取这些 GeoJSON，不需要重新生成。

我方 24 / 200 海里层遇到他国陆地外扩 24 海里的范围就收住，不再向外；被它隔开、不连着我方岛礁的另一侧海域也去掉。12 海里层不让。他国 200 海里范围单独用半透明白色画在分层下面，和绿色重叠的部分就是双方 200 海里重叠区。“24–200 海里”预警只统计绿色区域内的船，其余归入“分层外”。他国范围按 Natural Earth 陆地轮廓直接外扩，不是各国主张的领海基线。

## 写入 MySQL

船舶档案和轨迹点可以写进 MySQL，表结构见 [schema.sql](schema.sql)（`mysql -u root -p < schema.sql` 建表）。在项目目录放一个 `mysql.yaml`（已加入 `.gitignore`）：

```yaml
host: 127.0.0.1
port: 3306
user: root
password: your_password
database: aisfornh
```

也可以用 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_DATABASE` 环境变量。没有配置密码时不写库，地图照常运行。写库逻辑在 [storage.py](storage.py)：数据先进内存缓冲，每 5 秒批量写一次（`DB_FLUSH_SECONDS`）；同一艘船的轨迹点至少间隔 30 秒才存一个（`DB_POSITION_INTERVAL`，设为 0 则全存）。数据库连不上时只记日志并重试。所有时间都按 UTC 存。

## 代码处理流程

整个应用分为后端中转和浏览器显示两部分：

```text
Open Waters AIS ─┐
                 ├─ WebSocket 实时船舶报文 ─> server.py
AISStream     ───┘                              │ 合并、校验、缓存
                                                │ 本地 WebSocket /ws
      ▼
index.html
      │ Leaflet 地图
      ▼
船舶标记和详情弹窗
```

### 1. 服务启动

运行 `python server.py` 后，程序会创建 `aiohttp` Web 服务，并初始化数据源缓存：

- `app["clients"]`：已连接的浏览器 WebSocket 客户端；
- `app["source_vessels"]`：每个数据源按 MMSI 保存的最新船位；
- `app["source_static"]`：每个数据源按 MMSI 保存的静态船型；
- `app["vessels"]`：两个数据源合并后的船位；
- `app["status"]`：两个数据源的连接状态。

启动钩子会读取两个 Token，并为每个已配置的数据源创建独立的后台任务。一个数据源断线时不会阻塞另一个数据源。

### 2. 连接两个 AIS 数据源

后端为每个数据源创建独立的 `ais_source_loop()` 连接。Open Waters 使用：

```text
wss://ais.openwaters.io/v0/stream
```

连接成功后发送订阅条件：

- 纬度 3°–23°；
- 经度 102°–122°；
- `PositionReport`、Class B、远距离 AIS 位置报文；
- `ShipStaticData`（type 5，Class A 静态报文）和 `StaticDataReport`（type 24，Class B 静态报文）。南海大量渔船、小船是 Class B，只发 type 24，所以两种静态报文都要订阅才能拿到它们的船型。

这个范围面积为 400 平方度，符合个人 Token 的限制。Open Waters 的兼容接口返回的报文格式与 aisstream.io 类似，因此现有解析逻辑可以继续使用。

AISStream 使用：

```text
wss://stream.aisstream.io/v0/stream
```

两个数据源都订阅位置报文和 `ShipStaticData`。数据源状态会在页面右上角分别显示。

### 3. 解析 AIS 消息

后端收到文本或二进制 WebSocket 消息后，先用 `json.loads()` 转成字典。位置报文交给 `normalize_position()`，静态船舶报文交给 `normalize_static()`。

这个函数会：

1. 从 `Message` 中找到位置报文；
2. 读取 MMSI、纬度、经度；
3. 读取船名、航速、航向、船艏向和导航状态；
4. 检查 MMSI 和经纬度是否存在、是否在合法范围内；
5. 生成前端统一使用的船位对象；
6. 添加 `receivedAt`，记录后端收到消息的时间。

静态报文会按 MMSI 暂存船型，后续位置报文会合并这份信息；如果报文不是支持的位置或静态报文，或者位置报文缺少有效位置，后端会忽略它。

Class A 的 `ShipStaticData`（type 5）还带 IMO、呼号和目的港。IMO 为 0（没有 IMO 的船）或校验位不对的会被丢弃。Class B 小船的 type 24 报文没有 IMO。

### 船型来源：HiFleet（按 MMSI）

每出现一条新船，后端会在后台按 MMSI 查 HiFleet 的船舶档案（[hifleet/hifleet_info.py](hifleet/hifleet_info.py)）。它直接调用网页 Search 背后的 `sameShipSearch.do` 接口，不启动浏览器。HiFleet 的船型（如 `Bulk_carrier`、`Fishing_vessel`、`Tug`）会归并到地图的船型类别。受限船舶或船型为 Unknown 时，再用搜索框下拉建议接口 `getShipSuggest.do` 补一个中文船型。船型只用 HiFleet 的结果，不再用 AIS 船型编码或船名推断；HiFleet 查不到船型的船显示为“未知类型”。

查询结果按 MMSI 写进 `hifleet/ship_info_cache.json`，已缓存的 MMSI 不会重复查，只有新出现的才排队，请求之间间隔 1.5 秒。查到的档案 90 天后重查一次（MMSI 偶尔会重新分配），查不到、受限或船型未知的 7 天后重查，网络错误 10 分钟后重试。岸台、航标等非船舶 MMSI（不是 9 位或首位不在 2–7）不查。HiFleet 档案里的 IMO、呼号会补到 AIS 没播这些字段的船上。

单独查询或调试：

```bash
python hifleet/hifleet_info.py 477996280 412320512   # 接口查询，结果也会写入缓存
python hifleet/hifleet_search.py 477996280 --headed  # 浏览器版：输入 MMSI、点击 Search
```

### 4. 更新后端缓存

解析成功后，后端先按“数据源 + MMSI”保存数据，再按 MMSI 合并：

```python
app["vessels"][vessel["mmsi"]] = vessel
```

合并时优先使用最新位置，同时从另一个数据源补充船型、船名等信息。缓存只存在内存中，服务重启后会清空。

航速校验包含两层：AIS 航速必须在 `0–102.2 kn` 范围内，超出范围的数据会被丢弃；当两个数据源在 5 分钟内都提供航速时，后端会比较两者，允许误差为 `max(2 kn, 较大值的 35%)`，并把结果标记为“一致”或“有差异”。结果和各数据源的航速会显示在船舶详情中。

后端每隔约 60 秒检查一次缓存，删除超过 10 分钟没有更新的船舶，避免缓存无限增长。

### 5. 推送给浏览器

浏览器访问页面后，会连接本地接口：

```text
ws://127.0.0.1:8000/ws
```

连接建立后，后端依次发送：

- `status`：两个数据源的连接状态；
- `snapshot`：当前缓存中的全部船舶。

之后每收到一条新的 AIS 船位，后端就向所有浏览器发送：

```json
{
  "type": "position",
  "vessel": {
    "mmsi": 123456789,
    "latitude": 10.5,
    "longitude": 110.2
  }
}
```

这样浏览器不需要直接连接 Open Waters，也不会接触 Token。

### 6. 浏览器更新地图

`index.html` 使用 Leaflet 加载 OpenStreetMap 底图，并维护三个前端缓存：

- `markers`：MMSI 到地图标记的对应关系；
- `vessels`：MMSI 到最新船位和船型的对应关系；
- `lastSeen`：每艘船最近一次收到数据的时间。

浏览器收到 `snapshot` 或 `position` 消息后调用 `updateVessel()`：

- 第一次看到某艘船时，创建地图标记；
- 已存在的船只只更新位置和箭头方向；
- 根据船型改变箭头颜色，外圈按船旗类型、安防等级或距离分区着色；
- 点击标记时显示船舶详情。

页面右上角的“船只类型”面板按船型筛选。船型只来自 HiFleet 按 MMSI 查到的档案（见上文“船型来源：HiFleet”），AIS 静态报文里的船型编码只保留原值显示在详情里，不参与分类；HiFleet 查不到船型的船归入“未知类型”。

服务刚启动时，新出现的船要排队等 HiFleet 查询（每次间隔 1.5 秒），这段时间显示为“未知类型”。已查过的 MMSI 直接读 `hifleet/ship_info_cache.json`，不用再等。另外后端把已判明的船型和 IMO、呼号按 MMSI 写进 `vessel_types_cache.json`（每 2 分钟写一次，2 小时 TTL），重启后立即恢复；可用环境变量 `VESSEL_TYPE_CACHE_FILE` 指定其他位置。

前端每 30 秒检查一次，如果船舶超过 10 分钟没有更新，就从地图上移除。

### 7. 断线重连和关闭

如果浏览器和本地后端断开，前端会在 2 秒后重新连接 `/ws`。

如果后端和任一 AIS 数据源断开，该数据源会自动重连，等待时间从 1 秒逐步增加，最长 30 秒。连接状态会同步显示在页面右上角。

服务退出时，`on_cleanup()` 会取消后台 AIS 任务并关闭上游连接。

### 8. 本地接口

后端提供以下接口：

```text
GET /
```

返回地图页面。

```text
GET /ws
```

向浏览器推送实时船位、状态和缓存快照。

```text
GET /healthz
```

返回连接状态、缓存船数和订阅范围，不返回 Token。

下面几个接口读 MySQL，没配置数据库时返回 503。只查库，不含写库缓冲里最近几秒的点。

```text
GET /api/track/{mmsi}?hours=24
```

一艘船最近 1–72 小时的轨迹，点击船舶时前端调用。

```text
GET /api/history/vessels?start=...&end=...
```

时间段 `[start, end)` 内有轨迹点的船，跨度最长 31 天，最多 10000 艘，按段内最后出现时间倒序。每艘船带档案（IMO、船型、尺寸、载重吨、船旗、船名、呼号）、段内点数 `pointCount`、段内首个点时间 `firstInRange`、段内最后一个点 `lastPosition`，以及当前是否在实时地图上 `live`。

```text
GET /api/history/tracks?start=...&end=...
```

时间段内所有船的轨迹，跨度最长 72 小时。`tracks` 每项是一艘船，`points` 里每个点为 `[Unix 秒, 纬度, 经度, 航速, 航向]`。总点数超过 50000 时每艘船按同一间隔 `stride` 抽稀（保留首末点）；库里超过 50 万点时只读前 50 万点，`truncated` 为 `true`。

```text
GET /api/vessels/by-type?type=货船
```

按船型查船，返回内容和 `/api/history/vessels` 相同的详细档案及库里最后一个点（没有段内统计）。`type` 用地图上的船型名，`未知类型` 查 HiFleet 船型未知或没查到的船。

`start`、`end` 可以是 Unix 秒，也可以是 ISO 8601。ISO 不带时区时按 UTC，北京时间要写 `+08:00`，在 URL 里写成 `%2B08:00`。例如：

```bash
curl 'http://127.0.0.1:8000/api/history/vessels?start=2026-10-24T08:00:00%2B08:00&end=2026-10-24T20:00:00%2B08:00'
```

页面右上角“历史查询（数据库）”面板调用这三个接口：选好开始、结束时间后，“查船只”列出时段内的船，“画轨迹”按船型颜色画出全部船的轨迹，“按船型查询”列出该船型的船。点列表里的船，在线的跳到实时位置，不在线的在库里最后位置打点并显示档案。

## 船旗

船旗按 MMSI 前三位 MID（ITU 分配的海上识别码）推断，见 [hifleet/flags.py](hifleet/flags.py)，例如 412/413/414 为中国、574 为越南、477 为中国香港。后端在合并船位时写入 `flag` 字段（MID、国家代码、中文名、船旗类型），HiFleet 档案缓存也会记录同样的字段，旧缓存加载时自动补上。船旗类型分为中国、中国港澳台、南海周边国家、方便旗（巴拿马、利比里亚、马绍尔群岛等开放登记国）、其他国家、未知船旗。MID 只反映 MMSI 的注册国，个别船会误配或冒用 MMSI，所以这个结果仅供参考。

地图上船舶外圈默认按船旗类型着色，在“船舶外圈颜色”里可以切换回安防等级或距离分区。右侧“船旗”面板按类型筛选，每类下面列出船最多的几个国家；点类型右边的 ▸ 可展开，按国家单独勾选。点击船舶后，详情显示在地图左侧的面板里，按 Esc 或 × 关闭。

```bash
python hifleet/flags.py 412320512 574001230
```

## 岛礁安防威胁度模型

地图右上角显示安防等级统计。点击“紧急 / 预警 / 关注 / 常态 / 待评估”可展开船舶列表，按处置优先级从高到低排列，再点击船舶定位并查看详情。“船舶外圈颜色”可以在船旗类型、安防等级与距离分区之间切换，箭头本身仍按船型着色。统计受船型、船旗筛选影响。

后端 `hifleet/security.py` 对合并后的 AIS 船位统一评估，通过 `/ws` 随船位推送 `security` 字段，并每 30 秒更新时效和告警状态。`GET /api/security/model` 返回模型可用性、全部参数与轮廓数；`/healthz` 也包含模型状态。缺少岛礁或分区文件时显示“待评估”，不会当作安全的分区外。

下文公式中的希腊字母和带下标的符号都是可调参数，取值在 `security_model.yaml` 里，每个参数的注释开头写着同一个符号，各节末尾的表格列出了符号与配置键的对应关系。12 / 24 / 200 海里是分区本身（由 `hifleet/zones.py` 生成），不是可调参数。

符号约定：

| 符号 | 含义 | 符号 | 含义 |
|---|---|---|---|
| w | 权重 | b | 某项行为的分值 |
| v | 航速阈值（kn） | R、D | 距离阈值（海里） |
| T、t | 时长阈值 | φ、ψ、ε | 角度阈值（度） |
| N | 次数阈值 | Ω | 船型或取值列表 |
| d | 船到最近岛礁轮廓的距离 | β | 船指向轮廓最近点的方位 |

### 总体结构

模型分成两条轴：态势分 S 回答“在哪、怎么动”，身份分 I 回答“是谁”。

```text
态势分   S = 1 − (1 − w_P·P)(1 − w_A·A)(1 − w_B·B)(1 − w_G·G)     P 位置 · A 运动 · B 行为 · G 外方集群
身份分   I = √(C_type(t) × C_flag(g))                              我方力量 I = 0
威胁度     = 100 × S × (λ + (1 − λ) × I)
最终等级   = max(分数阈值等级, 硬规则下限)
处置优先级 = 威胁度 × (1 − μ × Ctrl)，与我方力量对峙时再 × γ
```

- 身份用乘法：身份本身不构成威胁，远在分区外的军舰不会报警。λ 是身份系数下限，让我方船只也保留搁浅、抵近这类安全提示。
- 态势用 noisy-OR：任意一个因子高，S 就高；几个因子都中等时会叠加，不会像线性加权那样被压住。w 越大，该因子对 S 的影响越大。
- 附近的我方船只不降低威胁度，只降低处置优先级。威胁度只看目标船自身的位置、行为和身份。管控有效时，目标船掉头、停止逗留、离开 12 海里，威胁度会通过 P、A、B 自然下降。告警按威胁度触发，列表排序按处置优先级。

### 1. 总评分与等级

威胁度达到 Θ₁ / Θ₂ / Θ₃ 分别对应关注 / 预警 / 紧急。普通升级需持续 t_up，降级需持续 t_down，用来减少边界跳变。硬规则命中时立即升级。我方力量的等级只由硬规则决定，它的分数仅用于排序。

| 符号 | 配置键 | 含义 |
|---|---|---|
| λ | `score.identityFloor` | 身份系数下限 |
| w_P、w_A、w_B、w_G | `score.situationWeights.position / approach / behavior / cluster` | 态势分中四个因子的权重 |
| Θ₁、Θ₂、Θ₃ | `score.thresholds.attention / warning / urgent` | 关注、预警、紧急的分数阈值 |
| t_up、t_down | `score.upgradeSeconds / downgradeSeconds` | 升级、降级需持续的秒数 |

### 2. 数据时效

船位接收超过 t_fresh 视为延迟：停用航迹预测，运动因子 A 记为 0，置信度降为低。超过 t_stale 视为过期：返回“待评估”，并清除该船的模型状态。历史在内存保留 T_hist，最多每 Δt_s 记一个样本。重复推送和静态资料刷新不累积历史；接收中断超过 t_fresh，连续观察重新开始。时效以本服务的 `receivedAt` 为准。浏览器超过 90 秒未收到该船评估时显示“待评估”。

| 符号 | 配置键 | 含义 |
|---|---|---|
| t_fresh | `data.freshSeconds` | 延迟阈值 |
| t_stale | `data.staleSeconds` | 过期阈值，须大于 t_fresh |
| T_hist | `data.historyMinutes` | 历史保留时长 |
| Δt_s | `data.sampleSeconds` | 历史采样最小间隔 |

### 3. 位置因子 P

按到最近岛礁**轮廓面**的距离 d，在节点 (d_i, p_i) 之间做分段线性插值，所以 12 海里线两侧不会跳变；d 超过最后一个节点时 P = 0。

```text
P(d) = p_i + (p_{i+1} − p_i) × (d − d_i) / (d_{i+1} − d_i)，   d_i ≤ d ≤ d_{i+1}
```

最近距离指到 `coastline.geojson` 轮廓面的距离，轮廓内部为 0。不在我方分层里的船（200 海里外，或在他国 24 海里收住线外）P 为 0，逗留、反复机动、漂航、AIS 静默这些按距离判断的行为也不计分；进入 12 / 24 海里的时间按收住后的分层计算。方位 β 指船指向轮廓上最近点的方位，不是指向岛礁中心。

| 符号 | 配置键 | 含义 |
|---|---|---|
| (d_i, p_i) | `position.curve` | 插值节点 [距离, P]，d_0 = 0，距离递增 |

### 4. 运动因子 A（航速、航向）

航迹按有效 COG / SOG 匀速外推，最长 T_pred，每 Δt_pred 采样一段大地线。系统求出它与 12 / 24 / 200 海里累计区域的进入时间 T₁₂、T₂₄，以及与所有轮廓的最近会遇距离 DCPA 和到达时间 TCPA。船速低于 v_min 时不预测。

```text
A₁₂   = exp(−T₁₂ / τ)                                            只对 12 海里外的船计算
A₂₄   = α × exp(−T₂₄ / τ)                                        只对 24 海里外的船计算
A_cpa = max(0, 1 − DCPA / D_cpa) × exp(−TCPA / τ) × (d − DCPA) / d   只在航迹会比当前更接近时计算
A     = max(A₁₂, A₂₄, A_cpa, 船首向项)
```

航速通过进入时间起作用：同样正对岛礁航行，航速越快，T₁₂ 越短，A₁₂ 越大。τ 越小，A 对远处来船越不敏感。已在 12 海里内且正在离开的船，A 为 0。`(d − DCPA) / d` 这一项让平行擦过的船不会只因为本来就近而得高分。

| 符号 | 配置键 | 含义 |
|---|---|---|
| T_pred | `approach.predictionMinutes` | 航迹预测窗口 |
| Δt_pred | `approach.predictionStepMinutes` | 预测采样步长 |
| v_min | `approach.minSpeedKn` | 低于此航速不预测 |
| τ | `approach.timeScaleMinutes` | 时间衰减常数 |
| α | `approach.entry24Factor` | 预计进入 24 海里的系数 |
| D_cpa | `approach.cpaScaleNm` | 最近会遇距离分的尺度 |
| v_close | `approach.closingReportKn` | 12 海里内说明“正在接近”的接近速度阈值 |

### 5. 船首向因子

- 低速（< v_hdg）时 COG 不可信，改用船首向判断：从船位沿船首向画一条长 R_ray 的射线，与任意轮廓相交时，A 至少为 a_hdg。射线判断不依赖单个最近点，狭长礁盘也适用。
- 转向先兆：T_turn 内船首向与方位 β 的夹角减小 ≥ Δψ，转向后夹角 ≤ ψ_max，且 COG 尚未跟上时，A 至少为 η × P。
- 船首向仍**不替代缺失的 COG** 做航迹预测。

| 符号 | 配置键 | 含义 |
|---|---|---|
| v_hdg | `heading.lowSpeedKn` | 低于此航速改用船首向 |
| R_ray | `heading.rayNm` | 船首向射线长度 |
| a_hdg | `heading.lowSpeedFloor` | 低速船头对岛时 A 的下限 |
| T_turn | `heading.turnWindowMinutes` | 转向先兆观察窗口 |
| Δψ | `heading.turnTowardDeg` | 夹角至少减小的度数 |
| ψ_max | `heading.turnTowardMaxOffsetDeg` | 转向后夹角上限 |
| η | `heading.turnTowardFactor` | 转向先兆时 A 的下限系数 |

### 6. 行为因子 B（各项取最大值）

```text
B = max(b_loi 或 b_loi⁺, b_turn, b_work, b_mis, b_dr, b_kin, b_gap, b_prot)    只取实际命中的项
```

| 编号 | 行为 | 条件 | 分值 |
|---|---|---|---|
| 6.1 | 逗留 | R_loi 内航速 ≤ v_loi 持续 ≥ T_loi | 12 海里外 b_loi，12 海里内 b_loi⁺ |
| 6.2 | 反复机动 | R_loi 内，T_hist 内出现 ≥ N_turn 次 ≥ φ_turn 的转向，转向前后航速均 ≥ v_turn | b_turn |
| 6.3 | 作业航速 | 12 海里内，航速位于船型 t 的作业区间 [v_lo(t), v_hi(t)]，持续 ≥ T_work | b_work |
| 6.4 | 航速与船型不符 | 航速 > ρ × v_max(t)，持续 ≥ T_mis | b_mis，并降低置信度 |
| 6.5 | 航首向背离 | 见下文 | b_dr |
| 6.6 | 船位与报告运动不一致 | T_hist 内出现 ≥ N_kin 次 | b_kin，并降低置信度 |
| 6.7 | AIS 静默后重现 | 失联 > T_gap 后重新出现在 R_gap 内，此后保留 T_mem | b_gap |
| 6.8 | 我方民船受威胁 | 外籍目标船型属于 Ω_prot 时，`b_prot = min(1, Σ ω(t) × w(d))`，对附近每艘我方民船求和 | b_prot |

6.5 航首向背离：船首向与对地航向不一致大多有正常原因，判断前先逐一排除：

1. 只判断航速 ≥ v_dr 的船。允许偏角随航速变化：`φ_allow = asin(min(1, c / SOG)) + δ`。船越慢，允许偏角越大。
2. T_dr 窗口内至少 N_dr 个样本超过 φ_allow 才算持续背离，单条报文的抖动直接忽略。
3. 船首向变化 < ε_hdg 而 COG 变化 > ε_cog：判为传感器卡死，写入数据限制。
4. 夹角 ≥ φ_rev：判为倒车或罗经配置错误，写入数据限制。
5. AIS 导航状态属于 Ω_nav（如受限操纵），或 R_tow 内有 Ω_tow 船型、航速差 < Δv_tow、航向差 < Δφ_tow：按作业或拖带处理，只写说明。
6. 排除以上原因后，在 R_dr 内的才计 b_dr；R_dr 外只写说明。

6.6 船位与报告运动不一致：用间隔在 [Δt_min, Δt_max] 内的两个船位推算航速、航向，与报告的 SOG / COG 比较。

- 推算航速 > v_jump：判为船位跳变。
- 两端 COG 相差 ≤ ε_steady（航向稳定）时：推算航速与 SOG 之差 > max(Δv_kin, r_kin × SOG)，判为航速不符；若 SOG ≥ v_dr，推算航向与 COG 之差 > Δφ_kin，判为航向不符。
- 转向过程中位移比航程短，只检查船位跳变。

这一项比船首向背离更能发现数据伪造，因为船首向也是船自己报的。

| 符号 | 配置键 | 符号 | 配置键 |
|---|---|---|---|
| v_loi | `behavior.loiterSpeedKn` | T_loi | `behavior.loiterMinutes` |
| R_loi | `behavior.loiterZoneNm` | b_loi、b_loi⁺ | `behavior.loiterScore / loiterScoreInner` |
| φ_turn | `behavior.turnDeg` | N_turn | `behavior.turnCount` |
| v_turn | `behavior.turnMinSpeedKn` | b_turn | `behavior.turnScore` |
| [v_lo(t), v_hi(t)] | `behavior.workSpeedKn` | T_work | `behavior.workMinutes` |
| b_work | `behavior.workScore` | v_max(t) | `behavior.typicalMaxSpeedKn` |
| ρ | `behavior.mismatchRatio` | T_mis | `behavior.mismatchMinutes` |
| b_mis | `behavior.mismatchScore` | v_dr | `behavior.driftMinSpeedKn` |
| c | `behavior.maxCurrentKn` | δ | `behavior.driftMarginDeg` |
| T_dr | `behavior.driftWindowMinutes` | N_dr | `behavior.driftMinSamples` |
| R_dr | `behavior.driftZoneNm` | b_dr | `behavior.driftScore` |
| ε_hdg | `behavior.headingStuckDeg` | ε_cog | `behavior.headingStuckCogDeg` |
| φ_rev | `behavior.reverseMinDeg` | Ω_tow | `behavior.towTypes` |
| R_tow | `behavior.towDistanceNm` | Δv_tow | `behavior.towSpeedDiffKn` |
| Δφ_tow | `behavior.towCourseDiffDeg` | Ω_nav | `behavior.driftExplainedNavStatus` |
| Δt_min | `behavior.kinematicMinSeconds` | Δt_max | `behavior.kinematicMaxSeconds` |
| ε_steady | `behavior.kinematicSteadyDeg` | Δv_kin | `behavior.kinematicSpeedDiffKn` |
| r_kin | `behavior.kinematicSpeedDiffRatio` | Δφ_kin | `behavior.kinematicCourseDiffDeg` |
| v_jump | `behavior.jumpSpeedKn` | N_kin | `behavior.kinematicMinCount` |
| b_kin | `behavior.kinematicScore` | T_gap | `behavior.gapMinutes` |
| R_gap | `behavior.gapZoneNm` | b_gap | `behavior.gapScore` |
| T_mem | `behavior.gapMemoryMinutes` | T_forget | `behavior.gapForgetHours`（船位清除后记住最后出现时间的时长） |
| Ω_prot | `behavior.protectTypes` | ω(t)、ω₀ | `behavior.protectWeights`（`default` 即 ω₀） |

### 7. 邻船与外方集群

只统计 R_nb 内数据新鲜的船，每艘邻船按距离加权：

```text
w(d) = exp(−d / d₀)
```

d₀ 越大，远处邻船的影响越大。邻船信息取其上一次评估的结果（最多晚一个刷新周期），通过边长 Δg 的网格索引查询。

- 外方集群 G：只对外籍目标计算，`G = 1 − exp(−Σ g × m × w(d) / κ)`。κ 越大，需要越多邻船才能把 G 推高。
  - g 为船旗关系：同一国家为 g₁；同属一个关注方分组（如同为声索国）但国家不同为 g₂；其他为 0。
  - m 为运动协同：两船都在逗留，或航向差 < Δφ_cl 且航速差 < Δv_cl 时为 1，否则为 m₀。
  - Ω_excl 中的船型不计入集群，避免把航道上同向行驶的商船当成编队。
- 护渔编队：外籍 Ω_escT 船在 R_esc 内有同国 Ω_esc 船时，船型系数提高到 c_esc。
- 管控度：只对外籍目标计算，`Ctrl = 1 − exp(−Σ k(t) × w(d))`，k(t) 按我方船型取值。处置优先级 = 威胁度 × (1 − μ × Ctrl)，μ 是最大折减比例。
- 对峙：外籍目标属于 Ω_so，且我方力量在 R_so 内时，标记为对峙，处置优先级再 × γ（上限 100）。

详情面板列出参与计算的邻船，包括距离、敌我和角色（集群、护航、伴随、被贴近、我方管控、对峙），每个分数都能追溯到具体是哪几艘船。

| 符号 | 配置键 | 符号 | 配置键 |
|---|---|---|---|
| R_nb | `neighbors.radiusNm` | d₀ | `neighbors.distanceScaleNm` |
| Δg | `neighbors.gridDeg` | κ | `neighbors.clusterSaturation` |
| g₁ | `neighbors.clusterSameCountry` | g₂ | `neighbors.clusterSameGroup` |
| Δφ_cl | `neighbors.clusterCourseDiffDeg` | Δv_cl | `neighbors.clusterSpeedDiffKn` |
| m₀ | `neighbors.clusterLoose` | Ω_excl | `neighbors.clusterExcludeTypes` |
| Ω_escT | `neighbors.escortTargetTypes` | Ω_esc | `neighbors.escortTypes` |
| R_esc | `neighbors.escortNm` | c_esc | `neighbors.escortTypeFactor` |
| k(t) | `neighbors.controlWeights` | μ | `neighbors.controlMaxReduction` |
| Ω_so | `neighbors.standoffTypes` | R_so | `neighbors.standoffNm` |
| γ | `neighbors.standoffBoost` | | |

### 8. 身份因子 I

```text
I = √(C_type(t) × C_flag(g))     t 为船型，g 为船旗分组
```

用几何平均，避免单一维度把结果拉到极端。C_type(t) 按船型取值，未列出的船型按“其他船舶”。C_flag(g) 按船旗分组取值：国家代码按 `flagGroups` 的顺序匹配，第一个命中的分组生效；没有命中任何分组的国家取 C_other，MMSI 无法推断船旗时取 C_unk。

敌我划分：

- 我方力量：船旗分组属于 Ω_own，且船型属于 Ω_force。我方力量的 I 为 0。
- 我方民船：属于 Ω_own 的其他船。港澳台是否算我方民船，在 Ω_own 里增删即可。
- 关注方：船旗分组属于 Ω_concern。
- 中立：其他外籍船。
- 未知：船旗未知，是否按外籍套用硬规则由 F_unk 决定。

目前还没有 MMSI 白名单，我方力量完全依赖“船旗 + HiFleet 船型”推断。执法/公务船、科考/调查船已从原来的“服务船”中拆分出来。服务启动时，`hifleet/ship_info_cache.json` 中已缓存的船会按新规则重新归类。

这里的船旗分组只用于威胁度计算。右侧“船旗”筛选面板仍使用 `hifleet/flags.py` 的分组，两者相互独立。

| 符号 | 配置键 | 含义 |
|---|---|---|
| C_type(t) | `identity.typeFactors` | 船型系数 |
| g、C_flag(g) | `identity.flagGroups`（每组的 `factor`） | 船旗分组及其系数 |
| C_other | `identity.otherFlagFactor` | 未命中任何分组的国家 |
| C_unk | `identity.unknownFlagFactor` | 船旗未知 |
| Ω_own | `identity.ownGroups` | 我方船旗分组 |
| Ω_force | `identity.ownForceTypes` | 我方力量船型 |
| Ω_concern | `identity.concernGroups` | 关注方船旗分组 |

### 9. 硬规则（等级下限，命中即立即升级）

| 编号 | 条件 | 下限 |
|---|---|---|
| 9.1 | 外籍 Ω_sens 船位于 12 海里内，或预计 T_sens 内进入 | 紧急 |
| 9.2 | 外籍船进入 12 海里。Ω_transit 船型正常航行时按过境豁免，逗留或作业不豁免 | L_in |
| 9.3 | 外籍船预计 T_entry 内进入 12 海里 | 预警 |
| 9.4 | 外籍 Ω_dredge 船在 12 海里内持续作业（6.3） | 预警 |
| 9.5 | 当前在 D_ca 外，预测 T_ca 内距轮廓不足 D_ca | 紧急（我方船只为关注） |
| 9.6 | 外籍船在 R_loi 内逗留（6.1） | L_loi |
| 9.7 | 外籍 Ω_har 船在 R_har 内贴近我方 Ω_harT 船 | 预警 |
| 9.8 | 船旗未知时，F_unk 为真则按外籍套用 9.2–9.7 | — |

详情面板会列出命中的硬规则，以及分数等级与最终等级之间的差别。

| 符号 | 配置键 | 符号 | 配置键 |
|---|---|---|---|
| Ω_sens | `rules.sensitiveTypes` | T_sens | `rules.sensitiveEntryMinutes` |
| L_in | `rules.foreignInsideLevel` | Ω_transit | `rules.foreignInsideTransitExempt` |
| T_entry | `rules.foreignEntryMinutes` | Ω_dredge | `rules.dredgeTypes` |
| D_ca | `rules.closeApproachNm` | T_ca | `rules.closeApproachMinutes` |
| L_loi | `rules.foreignLoiterLevel` | Ω_har | `rules.harassTypes` |
| Ω_harT | `rules.harassTargetTypes` | R_har | `rules.harassNm` |
| F_unk | `rules.unknownFlagIsForeign` | | |

### 10. 置信度

置信度是规则标签，没有经过概率校准：

- 数据延迟，或运动字段缺失：低。
- 历史观察 ≥ T_conf，且两个数据源航速一致：高。
- 其他情况：中。
- 船型未知时最高为 q_unk。
- q_down 为真时，出现航速与船型不符（6.4）或船位与报告运动不一致（6.6），再降一档。

| 符号 | 配置键 |
|---|---|
| T_conf | `confidence.highObservedMinutes` |
| q_unk | `confidence.unknownTypeCap` |
| q_down | `confidence.anomalyDowngrade` |

### 修改参数

参数文件是项目根目录的 `security_model.yaml`，修改后重启 `python server.py` 生效。看 README 里的公式找到想调的符号，再到配置文件里搜同一个符号，就能找到对应的键。加载时会严格校验，以下情况都会拒绝启动：

- 缺少配置项，或出现未知配置项（防止拼写错误被静默忽略）
- 负数
- Θ₁ < Θ₂ < Θ₃ 不成立，或 t_fresh ≥ t_stale
- 权重、分值、系数超出 0–1
- 引用了不存在的船旗分组或等级

分区宽度由 `hifleet/zones.py` 生成，不在这个文件里。

### 局限

- 只用 AIS 数据。军舰常常关闭 AIS，这类船模型看不到。同理，“附近没有我方力量”只能说明 AIS 上没有看到。
- 船旗按 MMSI 的 MID 推断，反映的是注册国，可能被误配或冒用。
- 船型来自 HiFleet，执法船、科考船的识别依赖其登记信息。
- 各船型的典型航速、作业航速，以及所有系数，都是按经验设定的。投入值守前，需要用落库后有标注的历史航迹评估误报和漏报，并重新标定。
- 距离和求交在以 13°N、114°E 为中心的 AEQD 投影中计算，轮廓简化容差 15 米。分区不是法律界线，结果不能用于精确导航。
- 尚未接入授权船舶白名单、正常航路、设施敏感度、气象、雷达或已核实的风险记录，也没有持久告警记录、人工处置闭环和历史回放。

验证模型：

```bash
python -m unittest discover -s tests -v
```

## GDELT 新闻

[gdelt/gdelt_scs.py](gdelt/gdelt_scs.py) 按天下载 GDELT 2.0 的新闻数据，只留下中美菲越四国与南海及其岛礁有关的文章和事件，不依赖 AIS 服务：

```bash
python gdelt/gdelt_scs.py                                       # 日期区间改 gdelt_scs.py 开头的 START_DATE、END_DATE
python gdelt/gdelt_scs.py --start 2026-01-01 --end 2026-01-02   # 或者命令行临时指定，闭区间
```

过滤规则、输出字段和已知误报见 [gdelt/README.md](gdelt/README.md)。

## 数据覆盖范围

地图范围是南海的一部分（东经 102°–122°、北纬 3°–23°，比早期版本东移 3°，让南海诸岛东侧的 200 海里分层完整落在范围内），这是个人 Token 400 平方度订阅上限允许的范围。地图上能显示的船只数量取决于 Open Waters 在该区域实际收到的 AIS 接收站数据。该服务不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。

## 底图与缩放

页面默认使用 **HiFleet 中文地图**（经本地 `/tiles` 代理），原生瓦片到 18 级；地图最大缩放 20 级。左下角图层按钮可切换 HiFleet 卫星、**Esri 标准卫星影像（World Imagery，南海礁区原生约到 18 级）**、**Google 卫星**（部分礁区层级更深、更清晰）、**Esri Clarity**（备用，礁区常无覆盖）、ArcGIS 地形、ArcGIS Ocean 海洋底图、OpenStreetMap，并可叠加“海岸线/地名注记”参考层与 OpenSeaMap 航标层（默认都不勾选）。`server.arcgisonline.com` 的 Esri 瓦片（卫星影像、地形、海洋底图、海岸线注记）由后端 `/esri/` 转发，因为浏览器走系统代理时 Akamai 会返回 403，图层只剩深蓝背景。若在 `index.html` 的 `TIANDITU_TK` 填入天地图 tk，还会出现天地图中文影像底图和中文注记叠加层。各图层的版权和数据来源显示在地图右下角。

## 清理地图瓦片中的红色虚线

HiFleet 中文底图把南海诸岛的岛礁画成红色虚线圈，这些虚线已经由 `coastline.py` 改画成蓝色轮廓，所以页面默认底图用的是去掉虚线的 `street-zh-clean` 图层。

清理在请求瓦片时自动完成，不需要手动跑脚本：`hifleet_tiles.py` 收到 `/tiles/street-zh-clean/...` 请求时，先取 `street-zh` 原图，再调用 [hifleet/tile_clean.py](hifleet/tile_clean.py) 的 `remove_dashes()` 擦掉虚线，结果另存到 `hifleet/tiles_cache/street-zh-clean/`。原图缓存不改，`coastline.py` 提取轮廓还要用里面的虚线。

`tile_clean.py` 只处理 `regions.py` 里南海诸岛范围内、四周是海的小红块，城市符号、红色地名和大陆沿岸的标注都保留。调整了清理规则后，删掉 `hifleet/tiles_cache/street-zh-clean/` 目录，瓦片会在下次访问时重新生成。
