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

打开 <http://127.0.0.1:8000>。默认订阅范围是东经 99°–119°、北纬 3°–23°，订阅位置报文和 `ShipStaticData` 船舶静态报文。

`apikey.yaml` 可以使用下面任一种键名：

```yaml
OpenWaters: your_token
AISStream: your_aisstream_token
```

也可以用 `OPENWATERS_API_KEY` 和 `AISSTREAM_API_KEY` 环境变量覆盖配置。`OPENWATERS_APIKEY_FILE` 可指定配置文件（旧的 `AISSTREAM_APIKEY_FILE` 仍兼容）。`/healthz` 可查看连接状态和已缓存船数，不会返回 Token。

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
- 经度 99°–119°；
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

每出现一条新船，后端会在后台按 MMSI 查 HiFleet 的船舶档案（[hifleet/hifleet_info.py](hifleet/hifleet_info.py)）。它直接调用网页 Search 背后的 `sameShipSearch.do` 接口，不启动浏览器。HiFleet 的船型（如 `Bulk_carrier`、`Fishing_vessel`、`Tug`）会归并到地图的船型类别。受限船舶或船型为 Unknown 时，再用搜索框下拉建议接口 `getShipSuggest.do` 补一个中文船型。船型优先级：HiFleet > AIS 船型编码 > 船名关键词推断。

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
- 根据 AIS 船型改变标记颜色；
- 点击标记时显示船舶详情。

页面右上角的“船只类型”面板可以同时勾选多个类型，地图只显示选中的船只。船型优先来自 AIS 静态报文中的 `Type` / `ShipType` 编码——Class A 来自 `ShipStaticData`，Class B 来自 `StaticDataReport` 的 `ReportB.ShipType`——后端把编码归并为捕捞船、拖船、客船、货船、油轮等类别；如果静态编码暂时没有上报，会根据船名中的 `tanker`、`cargo`、`fishing`、`tug` 等常见关键词进行补充推断。详情弹窗会显示类型来源；两种方式都无法判断时才归入“未知类型”。

需要注意：AIS 位置报文（type 1/2/3）本身不含船型，船型只来自静态报文，而静态报文很稀疏（Class A 约每 6 分钟才播一次）。因此服务刚启动时大部分船是“未知类型”，要随着静态报文陆续到达才逐步填充。为避免每次重启都从头再等，后端把已判明的船型按 MMSI 缓存到磁盘（`vessel_types_cache.json`，默认 2 小时 TTL），重启后立即恢复；可用环境变量 `VESSEL_TYPE_CACHE_FILE` 指定其他位置。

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

## 岛礁安防预警模型

地图右上角新增安防等级统计。点击“紧急 / 预警 / 关注 / 常态 / 待评估”可展开船舶列表，按评分从高到低排列，再点击船舶定位并查看详情。原有距离分区统计仍保留；“船舶外圈颜色”可以在安防等级与距离分区之间切换，箭头本身仍按船型着色。统计受船型筛选影响。

后端 `hifleet/security.py` 对合并后的 AIS 船位统一评估，通过现有 `/ws` 随船位推送 `security` 字段，并每 30 秒更新时效和告警状态。`GET /api/security/model` 返回模型可用性、参数与轮廓数；`/healthz` 也包含模型状态。缺少岛礁或分区文件时显示“待评估”，不会当作安全的分区外。

默认评分为 `100 × (0.35 × 空间敏感度 + 0.45 × 接近紧迫度 + 0.20 × 行为特征)`，所有因子范围为 0–1：

| 因子 | 第一版计算规则 |
| --- | --- |
| 空间敏感度 | 轮廓内或 12 海里内为 1，12–24 海里为 0.65，24–200 海里为 0.2，分区外为 0 |
| 接近紧迫度 | 预计从外部进入 12 海里时，取 `max(0, 1 - 进入分钟数 / 预测窗口分钟数)`；已在近域且接近速度 >0.5 kn 时至少为 0.7；危险接近时为 1 |
| 行为特征 | 近 30 分钟在 24 海里内出现至少 2 次 ≥45° 转向且转向前后航速均 ≥2 kn 时为 0.5；12 海里内连续低速 ≤2 kn 达 10 分钟时为 1；二者取最大值 |

空间分区直接使用 `zones.geojson`。最近距离是到 `coastline.geojson` **轮廓面**的距离，轮廓内部为 0；轮廓可能是礁群外缘，不能把它等同于精确岸线或设施边界。现有轮廓没有逐岛名称，系统用“群岛名 + 轮廓编号”标识，编号在重新生成轮廓后可能改变。模型分别返回当前最近轮廓和预测最近接轮廓，二者可能不同。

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

地图范围是南海的一部分（东经 99°–119°、北纬 3°–23°），这是个人 Token 400 平方度订阅上限允许的范围。地图上能显示的船只数量取决于 Open Waters 在该区域实际收到的 AIS 接收站数据。该服务不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。

## 底图与缩放

页面默认使用 **HiFleet 中文地图**（经本地 `/tiles` 代理），原生瓦片到 18 级；地图最大缩放 20 级。左下角图层按钮可切换 HiFleet 卫星、**Esri 标准卫星影像（World Imagery，南海礁区原生约到 18 级）**、**Google 卫星**（部分礁区层级更深、更清晰）、**Esri Clarity**（备用，礁区常无覆盖）、ArcGIS 地形、ArcGIS Ocean 海洋底图、OpenStreetMap，并可叠加“海岸线/地名注记”参考层与 OpenSeaMap 航标层（默认都不勾选）。`server.arcgisonline.com` 的 Esri 瓦片（卫星影像、地形、海洋底图、海岸线注记）由后端 `/esri/` 转发，因为浏览器走系统代理时 Akamai 会返回 403，图层只剩深蓝背景。若在 `index.html` 的 `TIANDITU_TK` 填入天地图 tk，还会出现天地图中文影像底图和中文注记叠加层。各图层的版权和数据来源显示在地图右下角。

## 清理地图瓦片中的红色虚线

如果红色虚线已经烘焙进 HiFleet 瓦片，可用 `clean_red_dashes.py` 批量清理。脚本只匹配红色明显占优的像素，蓝色线不会进入掩膜；原瓦片不会被覆盖，输出目录保持原有目录结构：

```bash
python clean_red_dashes.py \
  hifleet/tiles_cache/street-zh \
  hifleet/tiles_cache/street-zh-clean \
  --batch
```

先用单个瓦片抽样确认：

```bash
python clean_red_dashes.py input.png output.png
```

确认效果后，将网页默认图层的缓存目录改为清理后的目录，或把清理后的文件复制回原目录（建议先备份）。如果地名或道路中的红色也被清理，可提高 `--red-min`、`--radius`，或进一步收紧脚本中的红色阈值。
