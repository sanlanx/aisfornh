"""从 GDELT 2.0 按天拉取 GKG 文章表和事件表，过滤出中美菲越四国与南海及其岛礁有关的新闻。

GDELT 每 15 分钟发布一批文件，一天 96 批，英文和翻译（非英文媒体机翻成英文）各一套：
  gkg.csv      GKG 文章表：每行一篇文章，带地点、人物、机构、主题、语气
  export.CSV   事件表：谁对谁做了什么（CAMEO 编码），每行一个事件，带地点和来源文章 URL
mentions 表只记录事件被哪些文章再次提到，这里用不上，不下载。

文章同时满足两条才保留，命中原因写在 reasons 字段：
  1. 涉及中美菲越至少一国：GKG 地点里有这四国
  2. 与南海有关，满足任一：
       - 标题里出现南海/岛礁关键词（kw:）
       - 地名、机构名里出现岛礁关键词，或地点落在南海诸岛范围框内（hifleet/regions.py）（loc:）
       - GKG 地点是南海，且带安全类或政治类主题（loc:south_china_sea）。
         GDELT 会把顺带提到南海的文章也标成南海，所以要加主题条件
事件表：来源文章已选中，或事件地点是南海且参与方有四国之一，就保留。

用法：
  改下面的 START_DATE、END_DATE，然后运行：
  python gdelt/gdelt_scs.py
  也可以在命令行临时指定，不用改文件：
  python gdelt/gdelt_scs.py --start 2026-01-01 --end 2026-01-02
输出 gdelt/data/<YYYYMMDD>/articles.jsonl、events.jsonl、summary.json，每天一个目录。
原始压缩包缓存在 gdelt/raw/<YYYYMMDD>/，调关键词后重跑不用重新下载（一天约 800 MB，可随时删）。
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shapely.geometry import Point, Polygon

# ===== 要拉取的日期区间，在这里改 =====
# 闭区间，两头都包含：START_DATE = "2026-01-01"、END_DATE = "2026-01-02" 就是 1 月 1 日和 1 月 2 日两天。
# 日期按 UTC 算。写法 "2026-01-01"、"2026/1/1"、"20260101" 都可以。
# 每天的原始数据约 800 MB（缓存在 gdelt/raw/），区间长了注意磁盘空间。
START_DATE = "2026-10-24"
END_DATE = "2026-10-24"
# ======================================

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from hifleet.regions import REGIONS  # noqa: E402

BASE_URL = "https://data.gdeltproject.org/gdeltv2"
# (文件后缀, 表, 是否翻译表)
FEEDS = [
    ("gkg.csv", "gkg", False),
    ("translation.gkg.csv", "gkg", True),
    ("export.CSV", "events", False),
    ("translation.export.CSV", "events", True),
]

SCS_FEATURE_ID = "-1337919"  # GDELT 地名库里 "South China Sea" 的 FeatureID
ISLAND_AREAS = {name: Polygon(pts) for name, pts in REGIONS.items()}

# 南海和岛礁关键词。英文词按整词匹配；中日韩文没有词边界，按子串匹配。
SCS_KEYWORDS = [
    # 英文（翻译表里的地名、人名机构名已机翻成英文）
    "south china sea", "west philippine sea", "spratly", "spratlys", "paracel", "paracels", "pratas",
    "macclesfield bank", "scarborough shoal", "bajo de masinloc",
    "second thomas shoal", "ayungin", "ren'ai", "mischief reef", "meiji reef", "fiery cross",
    "yongshu", "subi reef", "zhubi", "johnson south reef", "sabina shoal", "xianbin", "escoda shoal",
    "whitsun reef", "thitu", "pag-asa island", "zhongye", "woody island", "yongxing island",
    "reed bank", "huangyan island", "huangyan dao", "nansha islands", "xisha islands", "zhongsha islands", "dongsha islands", "sansha city",
    "kalayaan island group",
    "truong sa", "hoang sa", "bien dong",
    # 越南文、中文、日文、韩文（标题保留原文）
    "biển đông", "trường sa", "hoàng sa",
    "南沙群岛", "南沙群島", "西沙群岛", "西沙群島", "中沙群岛", "中沙群島", "东沙群岛", "東沙群島",
    "南沙岛礁", "西沙海域", "南沙海域", "黄岩岛", "黃岩島", "仁爱礁", "仁愛礁", "美济礁", "美濟礁",
    "永暑礁", "渚碧礁", "仙宾礁", "仙賓礁", "牛轭礁", "铁线礁", "中业岛", "永兴岛", "三沙市",
    "南中国海", "南中國海", "南シナ海", "남중국해",
]
# 只用群岛全称：单写"南沙""东沙"多半是广州南沙区、东沙街道。
# "南海" 单列：排除台南/安南的"南海"连读、海南日报的"南海网"、佛山南海区、南海路、日本南海海槽（南海トラフ）、南海电铁等同名词。
SCS_KEYWORD_RE = re.compile(
    "|".join(
        [rf"(?<![a-z]){re.escape(k)}(?![a-z])" if k.isascii() else re.escape(k) for k in SCS_KEYWORDS]
        + [r"(?<![台安])南海(?!网|網|区|區|路|街|中学|中學|公园|公園|トラフ|電鉄|電気|地震|本線)"]
    ),
    re.IGNORECASE,
)

# 中美菲越。GKG 地点用 FIPS 国家码，事件参与方用 CAMEO 国家码，统一输出成 ISO 两位码。
FIPS_TO_ISO = {"CH": "CN", "US": "US", "RP": "PH", "VM": "VN"}
CAMEO_TO_ISO = {"CHN": "CN", "USA": "US", "PHL": "PH", "VNM": "VN"}
# 海上安全类主题（GKG V1 主题按前缀匹配，同一前缀算一种）。
# MARITIME、MARITIME_INCIDENT 台风、渔业新闻都带；MILITARY、ARMEDCONFLICT、TAX_WEAPONS 连长征纪念文章都带，都不算。
SECURITY_THEME_PREFIXES = (
    "SOVEREIGNTY", "TERRITORY", "TAX_FNCACT_NAVY", "TAX_FNCACT_COAST_GUARD", "TAX_FNCACT_FISHERMAN",
    "BLOCKADE", "MARITIME_PIRACY", "MIL_", "TAX_MILITARY_TITLE_ADMIRAL", "TAX_WEAPONS_WARSHIP",
    "TAX_WEAPONS_AIRCRAFT_CARRIER", "TAX_WEAPONS_SUBMARINE", "TAX_WEAPONS_DESTROYER", "TAX_WEAPONS_FRIGATE",
)
# 政治类主题：外交、谈判、制裁、国际法、政府领导人、选举、立法、抗议、政党等。
# GENERAL_GOVERNMENT、LEADER 几乎每篇都带，不算。
POLITICAL_THEME_PREFIXES = (
    "NEGOTIATIONS", "WB_2473_DIPLOMACY_AND_NEGOTIATIONS", "WB_939_NEGOTIATION", "ALLIANCE", "SANCTIONS",
    "RELATIONS", "SOC_DIPLOMRECOG", "TAX_FNCACT_AMBASSADOR", "TAX_FNCACT_FOREIGN_MINISTER", "TAX_FNCACT_DIPLOMAT",
    "TAX_FNCACT_DEFENSE_MINISTER", "TAX_FNCACT_DEFENSE_SECRETARY", "TAX_FNCACT_SECRETARY_OF_STATE",
    "WB_962_INTERNATIONAL_LAW", "WB_1024_PUBLIC_INTERNATIONAL_LAW", "WB_1026_TREATIES", "EPU_CATS_NATIONAL_SECURITY",
    "USPEC_POLITICS_GENERAL1", "EPU_POLICY_POLITICAL", "TAX_FNCACT_PRESIDENT", "TAX_FNCACT_PRIME_MINISTER",
    "TAX_FNCACT_MINISTER", "LEGISLATION", "ELECTION", "PROTEST", "TAX_POLITICAL_PARTY", "DEMOCRACY",
    "POLITICAL_TURMOIL",
)
# 海南日报的南海网（hinews.cn）几乎每篇都被 GDELT 标成南海地点，政治类主题也很常见，
# 这个站只认标题关键词和岛礁地名，不认"地点是南海"。
SCS_LOC_EXCLUDED_SOURCES = {"hinews.cn"}


def utc_iso(stamp: str) -> str | None:
    """GDELT 的 YYYYMMDDHHMMSS 转成 ISO 8601 UTC。"""
    if len(stamp) != 14 or not stamp.isdigit():
        return None
    return f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}Z"


def to_float(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def to_int(s: str) -> int | None:
    try:
        return int(s)
    except ValueError:
        return None


def slice_stamps(day: datetime) -> list[str]:
    return [(day + timedelta(minutes=15 * i)).strftime("%Y%m%d%H%M%S") for i in range(96)]


def in_island_area(lat: float | None, lon: float | None) -> str | None:
    if lat is None or lon is None:
        return None
    p = Point(lon, lat)
    for name, area in ISLAND_AREAS.items():
        if area.contains(p):
            return name
    return None


def keyword_hits(*texts: str) -> list[str]:
    hits = set()
    for t in texts:
        hits.update(m.group(0).lower() for m in SCS_KEYWORD_RE.finditer(t))
    return sorted(hits)


def fetch(stamp: str, suffix: str, raw_dir: Path) -> bytes | None:
    """下载一批文件，返回解压后的内容；缺批（GDELT 偶尔会漏发）返回 None。"""
    path = raw_dir / f"{stamp}.{suffix}.zip"
    if not path.exists():
        url = f"{BASE_URL}/{stamp}.{suffix}.zip"
        for _ in range(3):
            try:
                with urllib.request.urlopen(url, timeout=120) as resp:
                    data = resp.read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                err = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                err = e
        else:
            print(f"  下载失败 {url}: {err}", file=sys.stderr)
            return None
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.rename(path)
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.read(zf.namelist()[0])
    except zipfile.BadZipFile:
        path.unlink()
        print(f"  压缩包损坏，已删除 {path.name}，重跑会重新下载", file=sys.stderr)
        return None


def rows(data: bytes):
    for line in io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace", newline="\n"):
        yield line.rstrip("\r\n").split("\t")


def parse_locations(field: str) -> list[dict]:
    """GKG V2 地点：类型#全名#国家码#ADM1#ADM2#纬度#经度#FeatureID#字符偏移，分号分隔。"""
    seen, out = set(), []
    for item in field.split(";"):
        f = item.split("#")
        if len(f) < 8:
            continue
        key = (f[1], f[7])
        if key in seen:
            continue
        seen.add(key)
        out.append({"type": to_int(f[0]), "name": f[1], "country": f[2],
                    "lat": to_float(f[5]), "lon": to_float(f[6]), "feature_id": f[7]})
    return out


def parse_names(field: str) -> list[str]:
    """V2 人名、机构名：名字,偏移，分号分隔，去重保序。"""
    return list(dict.fromkeys(i.rsplit(",", 1)[0] for i in field.split(";") if i))


def parse_themes(field: str) -> list[str]:
    return list(dict.fromkeys(t for t in field.split(";") if t))


def parse_extras(field: str) -> dict:
    title = re.search(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", field, re.S)
    return {"title": html.unescape(title.group(1)).strip() if title else ""}


def parse_translation_info(field: str) -> dict:
    """翻译表：srclc:zho;eng:GT-ZHO 1.0 这样的字段。"""
    m = re.search(r"srclc:(\w+)", field)
    return {"source_lang": m.group(1) if m else "eng"}


def matched_themes(themes: list[str], prefixes: tuple[str, ...]) -> list[str]:
    """命中的主题前缀，去重保序。"""
    return list(dict.fromkeys(p for t in themes for p in prefixes if t.startswith(p)))


def countries_from_locations(locs: list[dict]) -> set[str]:
    return {FIPS_TO_ISO[l["country"]] for l in locs if l["country"] in FIPS_TO_ISO}


def filter_gkg(data: bytes, translated: bool) -> list[dict]:
    out = []
    for f in rows(data):
        if len(f) < 27:
            continue
        locs = parse_locations(f[10])
        countries = countries_from_locations(locs)
        if not countries:
            continue
        themes = parse_themes(f[7])
        persons, orgs = parse_names(f[12]), parse_names(f[14])
        title = parse_extras(f[26])["title"]
        sec = matched_themes(themes, SECURITY_THEME_PREFIXES)
        pol = matched_themes(themes, POLITICAL_THEME_PREFIXES)

        reasons = [f"kw:{k}" for k in keyword_hits(title)]
        # 地名、机构名里的关键词。"South China Sea" 这个地名本身不算，下面按主题另判
        name_kws = keyword_hits(" ".join(l["name"] for l in locs if l["feature_id"] != SCS_FEATURE_ID),
                                " ".join(orgs))
        reasons += [f"loc:{k}" for k in name_kws if f"kw:{k}" not in reasons]
        # 南海本身的坐标是海域中心 (15, 115)，正好落在中沙范围框里，不参与群岛判断
        areas = {in_island_area(l["lat"], l["lon"]) for l in locs if l["feature_id"] != SCS_FEATURE_ID}
        reasons += [f"loc:{a}" for a in sorted(areas - {None})]
        if (any(l["feature_id"] == SCS_FEATURE_ID for l in locs) and (sec or pol)
                and f[3] not in SCS_LOC_EXCLUDED_SOURCES):
            reasons.append("loc:south_china_sea")
        if not reasons:
            continue

        tone = f[15].split(",")
        out.append({
            "gkg_id": f[0],
            "date": utc_iso(f[1]),
            "reasons": reasons,
            "url": f[4],
            "source": f[3],
            "title": title,
            "translated": translated,
            "source_lang": parse_translation_info(f[25])["source_lang"] if translated else "eng",
            "countries": sorted(countries),
            "security_themes": sec,
            "political_themes": pol,
            "tone": to_float(tone[0]) if tone else None,
            "word_count": to_int(tone[6]) if len(tone) > 6 else None,
            "themes": themes,
            "locations": locs,
            "persons": persons,
            "organizations": orgs,
            "image": f[18] or None,
        })
    return out


# 事件表 61 列（GDELT 2.0 Event Codebook，下标从 0 数）：
# 0 事件ID  1 日期  6/16 参与方名  7/17 参与方国家  26 CAMEO 事件码  28 根码  29 四类（1 口头合作 2 实质合作 3 口头冲突 4 实质冲突）
# 30 Goldstein 冲突度  31 提及数  34 平均语气  51 地点类型  52 地名  53 国家码  56/57 纬经度  58 FeatureID  59 入库时间  60 来源 URL
def filter_events(data: bytes, translated: bool, selected_urls: set[str]) -> list[dict]:
    out = []
    for f in rows(data):
        if len(f) < 61:
            continue
        lat, lon = to_float(f[56]), to_float(f[57])
        url = f[60]
        four = sorted({CAMEO_TO_ISO[c] for c in (f[7], f[17]) if c in CAMEO_TO_ISO})
        reasons = []
        if url in selected_urls:
            reasons.append("article")
        if four:
            if f[58] == SCS_FEATURE_ID or SCS_KEYWORD_RE.search(f[52]):
                reasons.append("loc:south_china_sea")
            if f[58] != SCS_FEATURE_ID and (area := in_island_area(lat, lon)):
                reasons.append(f"loc:{area}")
        if not reasons:
            continue
        out.append({
            "event_id": to_int(f[0]),
            "date": f"{f[1][0:4]}-{f[1][4:6]}-{f[1][6:8]}",
            "date_added": utc_iso(f[59]),
            "reasons": reasons,
            "actor1": {"code": f[5], "name": f[6], "country": f[7]},
            "actor2": {"code": f[15], "name": f[16], "country": f[17]},
            "four_countries": four,
            "event_code": f[26],
            "event_root_code": f[28],
            "quad_class": to_int(f[29]),
            "goldstein": to_float(f[30]),
            "num_mentions": to_int(f[31]),
            "avg_tone": to_float(f[34]),
            "geo": {"type": to_int(f[51]), "name": f[52], "country": f[53],
                    "lat": lat, "lon": lon, "feature_id": f[58]},
            "url": url,
            "translated": translated,
        })
    return out


def run(day: datetime, workers: int) -> None:
    ymd = day.strftime("%Y%m%d")
    raw_dir = HERE / "raw" / ymd
    out_dir = HERE / "data" / ymd
    raw_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamps = slice_stamps(day)

    def process(stamp: str, suffix: str, table: str, translated: bool, urls: set[str]):
        data = fetch(stamp, suffix, raw_dir)
        if data is None:
            return stamp, suffix, None
        recs = filter_gkg(data, translated) if table == "gkg" else filter_events(data, translated, urls)
        return stamp, suffix, recs

    missing: set[str] = set()

    def run_table(table: str, urls: set[str]) -> list[dict]:
        jobs = [(s, suf, t, tr) for s in stamps for suf, t, tr in FEEDS if t == table]
        recs: list[dict] = []
        with ThreadPoolExecutor(workers) as pool:
            for i, (stamp, suffix, r) in enumerate(pool.map(lambda j: process(*j, urls), jobs), 1):
                if r is None:
                    missing.add(f"{stamp}.{suffix}")
                else:
                    recs.extend(r)
                if i % 24 == 0 or i == len(jobs):
                    print(f"  {table} {i}/{len(jobs)}，已选 {len(recs)} 条")
        return recs

    print(f"{day:%Y-%m-%d}：GKG 文章表")
    articles = run_table("gkg", set())
    # 同一篇文章可能在多批里重复出现，按 URL 去重，保留最早一条，命中原因取并集
    by_url: dict[str, dict] = {}
    for a in sorted(articles, key=lambda a: a["gkg_id"]):
        if (old := by_url.get(a["url"])) is None:
            by_url[a["url"]] = a
        else:
            old["reasons"] = list(dict.fromkeys(old["reasons"] + a["reasons"]))
    articles = list(by_url.values())

    print(f"{day:%Y-%m-%d}：事件表")
    events = run_table("events", set(by_url))
    events.sort(key=lambda e: (e["date_added"] or "", e["event_id"] or 0))

    for name, recs in (("articles", articles), ("events", events)):
        tmp = out_dir / f"{name}.jsonl.part"
        with tmp.open("w", encoding="utf-8") as fh:
            for r in recs:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        tmp.rename(out_dir / f"{name}.jsonl")

    reason_counts = Counter(r for a in articles for r in a["reasons"])
    summary = {
        "date": f"{day:%Y-%m-%d}",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "articles": len(articles),
        "articles_translated": sum(a["translated"] for a in articles),
        "articles_by_lang": dict(Counter(a["source_lang"] for a in articles).most_common()),
        "articles_by_country": dict(Counter(c for a in articles for c in a["countries"]).most_common()),
        "events": len(events),
        "events_by_quad_class": dict(sorted(Counter(e["quad_class"] for e in events).items())),
        "top_reasons": dict(reason_counts.most_common(30)),
        "top_sources": dict(Counter(a["source"] for a in articles).most_common(20)),
        "missing_slices": sorted(missing),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("articles", "articles_by_country", "events")}, ensure_ascii=False))
    print(f"输出 {out_dir}，缺批 {len(missing)} 个")


def parse_date(s: str) -> datetime:
    """"2026-01-01"、"2026/1/1"、"20260101" 都转成当天 0 点 UTC。"""
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise SystemExit(f"日期格式不对：{s!r}，请写成 2026-01-01、2026/1/1 或 20260101")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default=START_DATE, help=f"开始日期（含），默认取文件里的 START_DATE={START_DATE}")
    ap.add_argument("--end", default=END_DATE, help=f"结束日期（含），默认取文件里的 END_DATE={END_DATE}")
    ap.add_argument("--workers", type=int, default=8, help="并发下载数")
    args = ap.parse_args()

    start, end = parse_date(args.start), parse_date(args.end)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if start > end:
        raise SystemExit(f"开始日期 {start:%Y-%m-%d} 晚于结束日期 {end:%Y-%m-%d}")
    if end > today:
        raise SystemExit(f"结束日期 {end:%Y-%m-%d} 还没到（今天 UTC 是 {today:%Y-%m-%d}），GDELT 没有数据")
    if end == today:
        print(f"注意：今天 {today:%Y-%m-%d}（UTC）还没过完，只能拿到已发布的批次，其余记为缺批")

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    print(f"日期区间 {start:%Y-%m-%d} 至 {end:%Y-%m-%d}，共 {len(days)} 天")
    for day in days:
        run(day, args.workers)


if __name__ == "__main__":
    main()
