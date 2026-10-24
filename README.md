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
├── security_model.json       安防预警模型参数（权重、阈值、预测窗口等）
├── coastline.geojson         南海诸岛岛礁轮廓（hifleet/coastline.py 生成）
├── zones.geojson             所有岛礁融合后的 12 / 24 / 200 海里分层（hifleet/zones.py 生成）
├── island_zones.geojson      每个岛礁单独的 12 / 24 海里范围（hifleet/zones.py 生成）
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
│   ├── zones.py              由岛礁轮廓外扩生成 zones.geojson 和 island_zones.geojson
│   ├── security.py           岛礁安防预警模型：空间、接近预测、行为评分和告警状态
│   └── flags.py              按 MMSI 前三位 MID 推断船旗国和船旗类型
└── tests/
    └── test_security.py      安防模型单元测试（合成岛礁）
```

本地生成、不纳入版本控制的文件：

- `apikey.yaml`：Open Waters / AISStream 的 Token；
- `mysql.yaml`：MySQL 连接参数（含密码）；
- `vessel_types_cache.json`：船型缓存，重启后恢复用；
- `hifleet/ship_info_cache.json`：HiFleet 船舶档案缓存，删掉会重新查询；
- `hifleet/tiles_cache/`：瓦片缓存，`street-zh` 中文底图、`street-zh-clean` 去掉红色虚线后的中文底图、`sat-zh` 卫星图。

数据文件的生成顺序：`hifleet_tiles.py download` 下载瓦片 → `coastline.py` 生成 `coastline.geojson` → `zones.py` 生成两个分层文件。`server.py` 运行时只读取这三个 GeoJSON，不需要重新生成。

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

后端提供三个接口：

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

## 船旗

船旗按 MMSI 前三位 MID（ITU 分配的海上识别码）推断，见 [hifleet/flags.py](hifleet/flags.py)，例如 412/413/414 为中国、574 为越南、477 为中国香港。后端在合并船位时写入 `flag` 字段（MID、国家代码、中文名、船旗类型），HiFleet 档案缓存也会记录同样的字段，旧缓存加载时自动补上。船旗类型分为中国、中国港澳台、南海周边国家、方便旗（巴拿马、利比里亚、马绍尔群岛等开放登记国）、其他国家、未知船旗。MID 只反映 MMSI 的注册国，个别船会误配或冒用 MMSI，所以这个结果仅供参考。

地图上船舶外圈默认按船旗类型着色，在“船舶外圈颜色”里可以切换回安防等级或距离分区。右侧“船旗”面板按类型筛选，每类下面列出船最多的几个国家；点类型右边的 ▸ 可展开，按国家单独勾选。点击船舶后，详情显示在地图左侧的面板里，按 Esc 或 × 关闭。

```bash
python hifleet/flags.py 412320512 574001230
```

## 岛礁安防预警模型

地图右上角新增安防等级统计。点击“紧急 / 预警 / 关注 / 常态 / 待评估”可展开船舶列表，按评分从高到低排列，再点击船舶定位并查看详情。原有距离分区统计仍保留；“船舶外圈颜色”可以在船旗类型、安防等级与距离分区之间切换，箭头本身仍按船型着色。统计受船型筛选影响。

后端 `hifleet/security.py` 对合并后的 AIS 船位统一评估，通过现有 `/ws` 随船位推送 `security` 字段，并每 30 秒更新时效和告警状态。`GET /api/security/model` 返回模型可用性、参数与轮廓数；`/healthz` 也包含模型状态。缺少岛礁或分区文件时显示“待评估”，不会当作安全的分区外。

默认评分为 `100 × (0.35 × 空间敏感度 + 0.45 × 接近紧迫度 + 0.20 × 行为特征)`，所有因子范围为 0–1：

| 因子 | 第一版计算规则 |
| --- | --- |
| 空间敏感度 | 轮廓内或 12 海里内为 1，12–24 海里为 0.65，24–200 海里为 0.2，分区外为 0 |
| 接近紧迫度 | 预计从外部进入 12 海里时，取 `max(0, 1 - 进入分钟数 / 预测窗口分钟数)`；已在近域且接近速度 >0.5 kn 时至少为 0.7；危险接近时为 1 |
| 行为特征 | 近 30 分钟在 24 海里内出现至少 2 次 ≥45° 转向且转向前后航速均 ≥2 kn 时为 0.5；12 海里内连续低速 ≤2 kn 达 10 分钟时为 1；二者取最大值 |

空间分区直接使用 `zones.geojson`。地图上的 12 / 24 / 200 海里分层是所有岛礁融合后的结果。另外 `python hifleet/zones.py` 会为每个岛礁轮廓单独生成 12 / 24 海里范围，写入 `island_zones.geojson`（只重新生成这个文件可加 `--islands-only`）。有船进入某个岛礁的 12 或 24 海里时，前端把这个岛礁的蓝色轮廓改为红色，并画出它自己的 12 海里（红色实线）和 24 海里（橙色虚线）边界；船离开后恢复。只统计当前筛选下显示的船，船舶详情里的“进入岛礁”一栏列出它所在的岛礁和分层。最近距离是到 `coastline.geojson` **轮廓面**的距离，轮廓内部为 0；轮廓可能是礁群外缘，不能把它等同于精确岸线或设施边界。现有轮廓没有逐岛名称，系统用“群岛名 + 轮廓编号”标识，编号在重新生成轮廓后可能改变。模型分别返回当前最近轮廓和预测最近接轮廓，二者可能不同。

航迹按有效 COG / SOG 预测，船首向仅用于数据质量提示，**不替代缺失 COG**。近似静止（<0.5 kn）时不预测未来运动。预测最长 6 小时，按初始对地航向的大地线每 5 分钟采样；对整条预测航迹计算与所有轮廓的最近距离和首次达到该距离的时间，并与 12/24/200 海里累计区域求交计算进入时间。已在区域内的进入时间为 0，预测期内不进入或无法预测为 `null`。因此这里的 DCPA / TCPA 是**有限预测窗口内相对轮廓面的最近接结果**，不是相对岛屿中心点的无限时间直线公式。距离、求交使用以 13°N、114°E 为中心的区域 AEQD 投影，轮廓简化容差 15 米；存在投影和轮廓提取误差，不用于精确导航。

默认评分达到 25 / 50 / 75 分分别对应关注 / 预警 / 紧急，以下条件会直接提高等级：

- 预计 30 分钟内从外部进入 12 海里区域：至少预警。
- 预计 10 分钟内进入 12 海里区域：紧急。
- 30 分钟内预测距轮廓 ≤1 海里：紧急。

普通评分升级需连续满足 30 秒，降级需连续满足 120 秒，直接条件立即升级。评分和最终等级可能不同，详情会显示直接触发依据或待确认等级。确认时间依赖后台 30 秒刷新或新 AIS 报文，实际确认会有一个刷新周期内的延迟。该机制减少边界跳变，并不代表已经完成业务标定。

历史在内存保留 30 分钟，最多每 15 秒加入一个样本；重复静态更新不累积历史，接收间隔超过 2 分钟会重置连续观察。历史不足会提示，不填造异常特征。船位接收超过 2 分钟未更新时停用接近预测；达到 10 分钟则清除船位和该船模型状态，上游全断线时仍会清理。浏览器超过 90 秒未收到该船评估时显示“待评估”。时效依据本服务的 `receivedAt`，目前尚未独立校验上游原始定位时间或识别 AIS 欺骗。

配置文件为项目根目录 `security_model.json`，修改权重、等级阈值、预测窗口、直接触发条件、确认时间等后，重启 `python server.py` 生效。非法权重和阈值会拒绝启动；分区宽度仍由 `hifleet/zones.py` 生成。数据可信度根据时效、运动字段完整性、历史长度和多源航速一致性给出高 / 中 / 低，它是规则标签，未经概率校准。

这是可解释的首版安防**关注优先级**模型。船型、国籍或未知身份不直接加分；尚未接入授权名单、正常航路、设施敏感度、气象、雷达或已核实的风险记录，也未实现持久告警记录、人工处置闭环和历史回放。大幅转向和低速停留可能来自正常作业，应结合实际任务复核。投入值守前需用有标注的历史航迹评估误报、漏报并调整阈值。

验证模型：

```bash
python -m unittest discover -s tests -v
```

## 数据覆盖范围

地图范围是南海的一部分（东经 102°–122°、北纬 3°–23°，比早期版本东移 3°，让南海诸岛东侧的 200 海里分层完整落在范围内），这是个人 Token 400 平方度订阅上限允许的范围。地图上能显示的船只数量取决于 Open Waters 在该区域实际收到的 AIS 接收站数据。该服务不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。

## 底图与缩放

页面默认使用 **HiFleet 中文地图**（经本地 `/tiles` 代理），原生瓦片到 18 级；地图最大缩放 20 级。左下角图层按钮可切换 HiFleet 卫星、**Esri 标准卫星影像（World Imagery，南海礁区原生约到 18 级）**、**Google 卫星**（部分礁区层级更深、更清晰）、**Esri Clarity**（备用，礁区常无覆盖）、ArcGIS 地形、ArcGIS Ocean 海洋底图、OpenStreetMap，并可叠加“海岸线/地名注记”参考层与 OpenSeaMap 航标层（默认都不勾选）。`server.arcgisonline.com` 的 Esri 瓦片（卫星影像、地形、海洋底图、海岸线注记）由后端 `/esri/` 转发，因为浏览器走系统代理时 Akamai 会返回 403，图层只剩深蓝背景。若在 `index.html` 的 `TIANDITU_TK` 填入天地图 tk，还会出现天地图中文影像底图和中文注记叠加层。各图层的版权和数据来源显示在地图右下角。

## 清理地图瓦片中的红色虚线

HiFleet 中文底图把南海诸岛的岛礁画成红色虚线圈，这些虚线已经由 `coastline.py` 改画成蓝色轮廓，所以页面默认底图用的是去掉虚线的 `street-zh-clean` 图层。

清理在请求瓦片时自动完成，不需要手动跑脚本：`hifleet_tiles.py` 收到 `/tiles/street-zh-clean/...` 请求时，先取 `street-zh` 原图，再调用 [hifleet/tile_clean.py](hifleet/tile_clean.py) 的 `remove_dashes()` 擦掉虚线，结果另存到 `hifleet/tiles_cache/street-zh-clean/`。原图缓存不改，`coastline.py` 提取轮廓还要用里面的虚线。

`tile_clean.py` 只处理 `regions.py` 里南海诸岛范围内、四周是海的小红块，城市符号、红色地名和大陆沿岸的标注都保留。调整了清理规则后，删掉 `hifleet/tiles_cache/street-zh-clean/` 目录，瓦片会在下次访问时重新生成。
