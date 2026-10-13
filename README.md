# 南海 AIS 实时地图

这个小应用由 Python 后端连接 AISStream，再通过本地 WebSocket 把船位推送给浏览器。API Key 只在后端读取，浏览器不会看到它。

## 运行

```bash
cd /home/sanlan/projects/aisfornh
python -m venv .venv
. .venv/bin/activate       # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
python server.py
```

打开 <http://127.0.0.1:8000>。默认订阅范围是东经 99°–122°、北纬 3°–23°，只订阅 `PositionReport`。

`apikey.yaml` 可以使用下面任一种键名，兼容下载文件中的拼写：

```yaml
AISStream: your_api_key
# 或 AISSream: your_api_key
```

也可以通过 `AISSTREAM_APIKEY_FILE` 指定密钥文件。`/healthz` 可查看连接状态和已缓存船数，不会返回 API Key。

## 数据覆盖范围

地图范围是完整的南海矩形，但地图上能显示的船只数量取决于 AISStream 在该区域实际收到的 AIS 接收站数据。免费流并不保证卫星 AIS 的全球覆盖，因此开放海域可能明显少于香港、港口和沿岸区域。要获得更完整的远洋船位，需要使用带卫星 AIS 覆盖的商业数据源。
