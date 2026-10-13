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

## 数据覆盖范围

地图范围是南海的一部分（东经 99°–119°、北纬 3°–23°），这是个人 Token 400 平方度订阅上限允许的范围。地图上能显示的船只数量取决于 Open Waters 在该区域实际收到的 AIS 接收站数据。该服务不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。
