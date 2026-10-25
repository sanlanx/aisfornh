# GDELT 南海新闻

从 GDELT 2.0 按天下载全球新闻，只留下中美菲越四国与南海及其岛礁有关的文章和事件。和 AIS 地图服务互不依赖，可以单独运行。

## 运行

日期区间写在 [gdelt_scs.py](gdelt_scs.py) 开头，改这两行就行：

```python
START_DATE = "2026-01-01"
END_DATE = "2026-01-02"
```

区间是闭区间，两头都包含，上面的例子会拉 1 月 1 日和 1 月 2 日两天。日期按 UTC 算，可以写成 `2026-01-01`、`2026/1/1` 或 `20260101`。改完直接运行：

```bash
cd /home/sanlan/projects/aisfornh
python gdelt/gdelt_scs.py
```

不想改文件时，也可以在命令行临时指定，会覆盖文件里的设置：

```bash
python gdelt/gdelt_scs.py --start 2026-01-01 --end 2026-01-02
python gdelt/gdelt_scs.py --start 2026-01-01 --end 2026-01-01   # 只拉一天
python gdelt/gdelt_scs.py --workers 4                            # 并发下载数，默认 8
```

开始日期晚于结束日期，或者结束日期还没到，脚本会直接报错退出。结束日期是今天（UTC）时，只能拿到已经发布的批次，没发布的会记进当天的 `missing_slices`。

只依赖标准库和 `shapely`（项目 requirements.txt 里已有）。每天第一次跑要下载约 800 MB，之后用本地缓存，重跑一天约 40 秒（主要花在解压和逐行解析上）。区间里的日期按顺序一天一天处理，每天写一个输出目录，所以中途停掉的话，已经处理完的那些天不受影响。

## 数据来源

GDELT 每 15 分钟发布一批文件，一天 96 批。每批有英文和翻译两套，翻译那套是非英文媒体机翻成英文。脚本下载其中两张表：

| 表 | 文件 | 一行是什么 |
|---|---|---|
| GKG 文章表 | `*.gkg.csv.zip`、`*.translation.gkg.csv.zip` | 一篇文章：地点、人名、机构、主题、语气、标题 |
| 事件表 | `*.export.CSV.zip`、`*.translation.export.CSV.zip` | 一个事件：双方是谁、做了什么（CAMEO 编码）、地点、来源 URL |

mentions 表只记录事件被哪些文章再次提到，用不上，不下载。

翻译那套很重要。2026-10-24 留下的 77 篇文章里，66 篇来自翻译那套，其中中文 38 篇、越南文 24 篇。

## 过滤规则

文章要同时满足两条：

1. **涉及四国**：GKG 地点里有中国、美国、菲律宾、越南至少一国。
2. **与南海有关**，满足任一条：
   - 标题里出现南海或岛礁关键词，如"仁爱礁"、"Scarborough Shoal"、"Biển Đông"、"남중국해"（`kw:`）。
   - 地名、机构名里出现岛礁关键词，或地点坐标落在南海诸岛范围框内，范围框来自 [hifleet/regions.py](../hifleet/regions.py)（`loc:`）。
   - GDELT 把地点标成"South China Sea"，并且文章带安全类或政治类主题（`loc:south_china_sea`）。

事件的保留条件：来源文章已经选中，或者事件地点在南海、参与方有四国之一。

关键词、主题列表和排除站点都写在 [gdelt_scs.py](gdelt_scs.py) 开头的常量里，调规则改那里就行。

### 为什么"地点是南海"还要加主题条件

GDELT 的地点是自动识别的，只要文章顺带提到一句南海，就会被标成南海地点。2026-10-24 那天有 169 篇文章被标成南海，其中大半是台风预报、海洋经济博览会、海南本地新闻。所以要求文章还带下面两类主题之一：

- **安全类**：主权、领土、海军、海警、渔民、封锁、军舰、航母、潜艇等。
- **政治类**：外交谈判、结盟、制裁、国际法、条约、国家安全、元首和部长、选举、立法、抗议、政党等。

有些主题几乎每篇都带，不算在内：`MARITIME`、`MARITIME_INCIDENT`、`MILITARY`、`ARMEDCONFLICT`、`GENERAL_GOVERNMENT`、`LEADER`。

海南日报的南海网（hinews.cn）几乎每篇都被标成南海地点，所以这个站只认标题关键词和岛礁地名。

### 中文"南海"的歧义

"南海"单独出现时，排除"南海网"、佛山"南海区"、"南海路"、日本"南海海槽"（南海トラフ）、"南海电铁"，以及"台南海佃路"这类连读。"南沙""东沙"只认"南沙群岛"这样的全称，因为单写多半是广州南沙区、东沙街道。

## 输出

```text
gdelt/
├── gdelt_scs.py
├── data/<YYYYMMDD>/          过滤结果，一天约 500 KB
│   ├── articles.jsonl        文章，一行一个 JSON，按 URL 去重
│   ├── events.jsonl          事件，一行一个 JSON
│   └── summary.json          当天统计
└── raw/<YYYYMMDD>/           GDELT 原始压缩包缓存，一天约 800 MB，不入 git，可随时删
```

选 JSONL 是因为规则还在调整，不想先定死表结构。按天分目录方便重跑某一天。以后要进 MySQL 可以按行直接导入。

### articles.jsonl

| 字段 | 说明 |
|---|---|
| `gkg_id` | GDELT 文章记录 ID |
| `date` | GDELT 收录时间（UTC） |
| `reasons` | 命中原因，如 `["kw:仁爱礁", "loc:spratly", "loc:south_china_sea"]` |
| `url`、`source`、`title` | 原文链接、站点、标题（原文语言） |
| `translated`、`source_lang` | 是否来自翻译那套，原文语言代码（`zho`、`vie`、`kor`…） |
| `countries` | 文章地点涉及的四国，ISO 两位码 |
| `security_themes`、`political_themes` | 命中的安全类、政治类主题 |
| `tone` | 语气，负数偏负面 |
| `word_count` | 字数 |
| `themes` | 全部 GKG 主题 |
| `locations` | 地点列表：类型、名称、FIPS 国家码、经纬度、FeatureID |
| `persons`、`organizations` | 人名、机构名（英文，翻译那套是机翻的） |
| `image` | 文章配图 |

### events.jsonl

| 字段 | 说明 |
|---|---|
| `event_id`、`date`、`date_added` | 事件 ID、事件日期、GDELT 收录时间（UTC） |
| `reasons` | `article` 表示来源文章已选中，`loc:...` 表示事件地点在南海 |
| `actor1`、`actor2` | 双方的 CAMEO 代码、名称、国家 |
| `four_countries` | 双方中属于四国的，ISO 两位码 |
| `event_code`、`event_root_code` | CAMEO 事件码和根码，如 `042` 是访问、`17` 是强迫 |
| `quad_class` | 1 口头合作、2 实质合作、3 口头冲突、4 实质冲突 |
| `goldstein` | Goldstein 分值，-10（最冲突）到 +10（最合作） |
| `num_mentions`、`avg_tone` | 提及次数、平均语气 |
| `geo` | 事件地点 |
| `url`、`translated` | 来源文章、是否来自翻译那套 |

### summary.json

记录当天文章数和事件数，以及按语言、国家、来源站点、命中原因、冲突合作四类的分布。`missing_slices` 列出 GDELT 没发布或下载失败的批次，正常是空列表。

## 已知误报

GDELT 的地点和主题都是机器标注的，每天仍会混进一些误报，抽查 `reasons` 能看出原因：

- 标题里的同名词，如"南海新都会停车场"。
- 被标成南海地点、又带政治类主题的国内政治报道，如长征纪念、党建文章。
- 越南气象新闻里的"Biển Đông"（越南对南海的叫法）。

要进一步减少误报，可以加站点黑名单，或者抓正文再判断。正文要另外请求原网页，目前没做。

## 为什么没用 gdelt（gdeltPyR）包

`gdelt` 包（`gd2 = gdelt.gdelt(version=2); gd2.Search(...)`）在这里试过，用的是 2026-10-24 同一天的数据：

- **不加 `coverage=True` 只拉一批**。`gd2.Search(['2026 Oct 24'], table='gkg')` 只返回 23:45 那一批，577 行，不是一整天。拉整天必须加 `coverage=True`。
- **会静默丢批次**。这个包的下载超时写死为 5 秒，超时的批次只发一个警告就跳过。实测英文 GKG 少了 1 批（62744 行，完整是 63438 行），翻译 GKG 少了 23 批（110609 行，完整是 143861 行）。
- **整天的数据都读进 pandas**。只读英文 GKG，DataFrame 就有 915 MB，加上翻译那套进程峰值到 2.4 GB。这里是每读一批就过滤，内存只留命中的几十条。
- **没有本地缓存**。每次调规则重跑都要重新下载 800 MB。
- 另外还要装 pandas，这个项目原本不用。

所以这里直接按 GDELT 的文件地址下载。下载失败会重试 3 次，结果记在 `missing_slices` 里。原始压缩包缓存在本地。如果只想快速看一下字段，用 `gdelt` 包加 `coverage=True` 也可以。
