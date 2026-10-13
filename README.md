# 南海 AIS 实时地图

这个小应用由 Python 后端连接 Open Waters AIS，再通过本地 WebSocket 把船位推送给浏览器。Token 只在后端读取，浏览器不会看到它。Open Waters 的 `/v0/stream` 提供 aisstream.io 兼容协议，因此网页数据格式无需改变。

## 运行

```bash
cd /home/sanlan/projects/aisfornh
python -m venv .venv
. .venv/bin/activate       # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
python server.py
```

打开 <http://127.0.0.1:8000>。默认订阅范围是东经 99°–119°、北纬 3°–23°，只订阅 `PositionReport`。

`apikey.yaml` 可以使用下面任一种键名：

```yaml
OpenWaters: your_token
# 或 Token: your_token
```

也可以通过 `OPENWATERS_APIKEY_FILE` 指定 Token 文件（旧的 `AISSTREAM_APIKEY_FILE` 仍兼容）。`/healthz` 可查看连接状态和已缓存船数，不会返回 Token。

## 代码处理流程

整个应用分为后端中转和浏览器显示两部分：

```text
Open Waters AIS
      │ WebSocket 实时船舶报文
      ▼
server.py
      │ 解析、校验、缓存
      │ 本地 WebSocket /ws
      ▼
index.html
      │ Leaflet 地图
      ▼
船舶标记和详情弹窗
```

### 1. 服务启动

运行 `python server.py` 后，程序会创建 `aiohttp` Web 服务，并初始化三个运行时对象：

- `app["clients"]`：已连接的浏览器 WebSocket 客户端；
- `app["vessels"]`：按 MMSI 保存的最新船位；
- `app["status"]`：Open Waters 连接状态。

启动钩子会先调用 `load_api_key()` 检查 Token 文件，然后创建后台任务 `ais_stream_loop()`。Token 只由后端读取，不会发送给浏览器。

### 2. 连接 Open Waters

`ais_stream_loop()` 连接：

```text
wss://ais.openwaters.io/v0/stream
```

连接成功后发送订阅条件：

- 纬度 3°–23°；
- 经度 99°–119°；
- `PositionReport`、Class B 和远距离 AIS 位置报文。

这个范围面积为 400 平方度，符合个人 Token 的限制。Open Waters 的兼容接口返回的报文格式与 aisstream.io 类似，因此现有解析逻辑可以继续使用。

### 3. 解析 AIS 消息

后端收到文本或二进制 WebSocket 消息后，先用 `json.loads()` 转成字典，再交给 `normalize_position()`。

这个函数会：

1. 从 `Message` 中找到位置报文；
2. 读取 MMSI、纬度、经度；
3. 读取船名、航速、航向、船艏向和导航状态；
4. 检查 MMSI 和经纬度是否存在、是否在合法范围内；
5. 生成前端统一使用的船位对象；
6. 添加 `receivedAt`，记录后端收到消息的时间。

如果报文不是位置报文，或者缺少有效位置，后端会忽略它。

### 4. 更新后端缓存

解析成功后，后端使用 MMSI 作为键保存数据：

```python
app["vessels"][vessel["mmsi"]] = vessel
```

同一艘船的新消息会覆盖旧消息，因此缓存中每艘船只保留最新状态。缓存只存在内存中，服务重启后会清空。

后端每隔约 60 秒检查一次缓存，删除超过 10 分钟没有更新的船舶，避免缓存无限增长。

### 5. 推送给浏览器

浏览器访问页面后，会连接本地接口：

```text
ws://127.0.0.1:8000/ws
```

连接建立后，后端依次发送：

- `status`：当前后端与 Open Waters 的连接状态；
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

`index.html` 使用 Leaflet 加载 OpenStreetMap 底图，并维护两个前端缓存：

- `markers`：MMSI 到地图标记的对应关系；
- `lastSeen`：每艘船最近一次收到数据的时间。

浏览器收到 `snapshot` 或 `position` 消息后调用 `updateVessel()`：

- 第一次看到某艘船时，创建地图标记；
- 已存在的船只只更新位置和箭头方向；
- 根据航速改变标记颜色；
- 点击标记时显示船舶详情。

前端每 30 秒检查一次，如果船舶超过 10 分钟没有更新，就从地图上移除。

### 7. 断线重连和关闭

如果浏览器和本地后端断开，前端会在 2 秒后重新连接 `/ws`。

如果后端和 Open Waters 断开，后端会自动重连，等待时间从 1 秒逐步增加，最长 30 秒。连接状态会同步显示在页面右上角。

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

## 数据覆盖范围

地图范围是南海的一部分（东经 99°–119°、北纬 3°–23°），这是个人 Token 400 平方度订阅上限允许的范围。地图上能显示的船只数量取决于 Open Waters 在该区域实际收到的 AIS 接收站数据。该服务不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。
