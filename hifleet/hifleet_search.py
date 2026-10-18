"""用 Playwright 打开 HiFleet，在搜索框输入 MMSI，点击 Search，抓取搜索结果。

用法：
    python hifleet/hifleet_search.py 477995900
    python hifleet/hifleet_search.py 477995900 413000000 --headed -o result.json

页面本身没有把结果写进 DOM 表格，而是点击 Search 后调用一组 hifleetapi 接口，
所以这里监听这些接口的响应，直接拿到 JSON。
服务端批量查询船型用的是 hifleet_info.py（直接调接口，不开浏览器）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from playwright.async_api import Page, TimeoutError as PWTimeout, async_playwright

try:
    from hifleet_info import ship_mmsi  # python hifleet/hifleet_search.py
except ImportError:
    from hifleet.hifleet_info import ship_mmsi  # python -m hifleet.hifleet_search

URL = "https://www.hifleet.com/web/"

# 点击 Search 后页面会请求的接口：接口路径 -> 结果里的字段名。
APIS = {
    "/hifleetapi/sameShipSearch.do": "candidates",           # 同 MMSI 的候选船列表（含船型）
    "/hifleetapi/searchVesselOL.do": "vessel",               # 船位、航速、航向、状态
    "/hifleetapi/getRecentshipsVesselByMmsisAction.do": "recent",
    "/hifleetapi/getDestinationByMmsi.do": "destination",
    "/hifleetapi/gethiptoplacentime.do": "last_stop",        # 返回 XML
    "/hifleetapi/queryMyFleetsShips.do": "static",           # 呼号、IMO、船型、尺寸
}


def _parse(text: str) -> Any:
    try:
        data = json.loads(text)
    except ValueError:
        return text  # gethiptoplacentime.do 返回 XML，原样保留
    # 大多数接口包一层 {"status","msg","data"}；status=0 时 msg 是原因（如受限船舶）。
    if isinstance(data, dict) and "status" in data and "data" in data:
        if str(data["status"]) != "1":
            return {"error": data.get("msg") or "status=" + str(data["status"])}
        return data["data"]
    return data


async def _close_popup(page: Page) -> None:
    """首页常有广告弹窗，遮罩层会挡住 Search 按钮的点击。"""
    close = page.locator(".btn", has_text="Close").locator("visible=true")
    try:
        await close.first.click(timeout=4000)
    except PWTimeout:
        pass


async def search(page: Page, mmsi: str, wait_ms: int = 4000) -> dict[str, Any]:
    results: dict[str, Any] = {}

    async def on_response(resp) -> None:
        path = resp.url.split("?", 1)[0].removeprefix("https://www.hifleet.com")
        key = APIS.get(path)
        if not key or results.get(key):
            return
        # 带参数的请求只收本次 MMSI 的响应（getRecentships 没有 POST 体）。
        post = resp.request.post_data or ""
        if post and mmsi not in post:
            return
        try:
            results[key] = _parse(await resp.text())
        except Exception as exc:  # 页面跳转时 body 可能已不可读
            results[key] = {"error": repr(exc)}

    page.on("response", on_response)
    try:
        box = page.locator("input[type=search]").locator("visible=true").first
        await box.fill("")
        await box.fill(mmsi)
        # 等主接口返回，再多等一会儿让附属接口跑完。
        try:
            async with page.expect_response(
                lambda r: "/hifleetapi/sameShipSearch.do" in r.url, timeout=15000
            ):
                await page.locator(".van-search__action").locator("visible=true").first.click()
        except PWTimeout:
            pass
        await page.wait_for_timeout(wait_ms)
    finally:
        page.remove_listener("response", on_response)
    return {"mmsi": mmsi, **results}


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mmsi", nargs="+", help="一个或多个 MMSI")
    ap.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    ap.add_argument("-o", "--output", help="把结果写入 JSON 文件")
    ap.add_argument("--screenshot", action="store_true", help="每次搜索后保存截图")
    args = ap.parse_args()

    out = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not args.headed)
        page = await browser.new_page(viewport={"width": 1400, "height": 900}, locale="en-US")
        for mmsi in args.mmsi:
            if ship_mmsi(mmsi) is None:
                res = {"mmsi": mmsi, "error": "不是船舶 MMSI（应为 9 位，首位 2–7）"}
                out.append(res)
                print(json.dumps(res, ensure_ascii=False))
                continue
            # 搜索一次后左侧变成船舶详情面板，Search 按钮消失；每次重新加载回到初始状态。
            await page.goto(URL, wait_until="networkidle", timeout=60000)
            await _close_popup(page)
            res = await search(page, mmsi)
            if args.screenshot:
                await page.screenshot(path=f"hifleet_{mmsi}.png")
            out.append(res)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        await browser.close()

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print(f"已写入 {args.output}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
