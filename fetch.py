#!/usr/bin/env python3
"""每晚摘要抓取层：只抓原始数据存 JSON，筛选/成稿由 Muse 完成。

数据源（全部公开接口，仅标准库）：
- Epic: freeGamesPromotions API (country=MY)，当前免费 + 即将免费
- Steam: 商店搜索 HTML (specials + maxprice=free, cc=MY)，只留 -100% 且
  appdetails type=game 的本体（过滤 DLC/免费周末类条目靠 type 与折扣双重判断）
- App Store CN/TW: iTunes RSS 免费榜。局限：Apple 公开接口不提供价格历史，
  无法区分「限免」与「一直免费」，这里只给候选榜单，是否限免由 Muse 复核。
- 马来西亚电影: GSC 首页海报卡片（Now Showing/Advance/Coming Soon 混合列表，
  无上映日期字段），Muse 与昨日数据 diff 判断新增；日期仍需 Muse 搜索确认。

单源失败不拖垮整体，记入 errors。输出 data/latest.json。
"""
import argparse
import html as html_mod
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"}
TIMEOUT = 30


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", "ignore")


def get_json(url):
    return json.loads(get(url))


# ---------------------------------------------------------------- Epic
def fetch_epic():
    url = ("https://store-site-backend-static-ipv4.ak.epicgames.com/"
           "freeGamesPromotions?locale=en-US&country=MY&allowCountries=MY")
    elements = get_json(url)["data"]["Catalog"]["searchStore"]["elements"]
    out = []
    for e in elements:
        promos = e.get("promotions") or {}
        for status, key in (("current", "promotionalOffers"),
                            ("upcoming", "upcomingPromotionalOffers")):
            for group in promos.get(key) or []:
                for offer in group.get("promotionalOffers") or []:
                    if (offer.get("discountSetting") or {}).get(
                            "discountPercentage") != 0:
                        continue
                    slug = e.get("productSlug") or e.get("urlSlug") or ""
                    if isinstance(slug, list):
                        slug = slug[0] if slug else ""
                    out.append({
                        "title": e.get("title"),
                        "url": (f"https://store.epicgames.com/en-US/p/{slug}"
                                if slug else "https://store.epicgames.com/"
                                             "en-US/free-games"),
                        "status": status,
                        "starts_at": offer.get("startDate"),
                        "ends_at": offer.get("endDate"),
                        # 免费期 API 原价字段为 0，拿不到原价
                        "original_price": None,
                        "source": "epic-freeGamesPromotions",
                    })
    return out


# ---------------------------------------------------------------- Steam
def fetch_steam():
    url = ("https://store.steampowered.com/search/results/?query&start=0"
           "&count=100&specials=1&maxprice=free&cc=MY&l=english")
    page = get(url)
    rows = re.split(r'data-ds-appid="(\d+)"', page)
    # rows: [pre, appid, chunk, appid, chunk, ...]
    candidates = []
    for i in range(1, len(rows) - 1, 2):
        appid, chunk = rows[i], rows[i + 1][:4000]
        pct = re.search(r'discount_pct[^>]*>(-\d+)%', chunk)
        if not pct or pct.group(1) != "-100":
            continue
        title = re.search(r'<span class="title">([^<]+)</span>', chunk)
        orig = re.search(r'discount_original_price">([^<]+)<', chunk)
        candidates.append({
            "appid": appid,
            "title": html_mod.unescape(title.group(1)) if title else None,
            "original_price": orig.group(1) if orig else None,
        })
    out, excluded = [], []
    for c in candidates:
        detail = get_json(
            "https://store.steampowered.com/api/appdetails"
            f"?appids={c['appid']}&cc=MY&l=english")[c["appid"]]
        data = detail.get("data") or {}
        item = {
            "title": data.get("name") or c["title"],
            "url": f"https://store.steampowered.com/app/{c['appid']}/",
            "appid": int(c["appid"]),
            "type": data.get("type"),
            "discount_percent": 100,
            "original_price": ((data.get("price_overview") or {})
                               .get("initial_formatted")
                               or c["original_price"]),
            "ends_at": None,  # Steam 公开接口不给折扣截止时间
            "source": "steam-search+appdetails",
        }
        # 只报本体：type=game；DLC/音乐包等排除并记录
        (out if data.get("type") == "game" else excluded).append(item)
    return out, excluded


# ---------------------------------------------------------------- App Store
def _rss_link(entry):
    link = entry.get("link") or {}
    if isinstance(link, list):
        link = link[0] if link else {}
    return (link.get("attributes") or {}).get("href")


def fetch_appstore(country):
    url = (f"https://itunes.apple.com/{country}/rss/"
           "topfreeapplications/limit=25/json")
    entries = get_json(url)["feed"]["entry"]
    out = []
    for rank, e in enumerate(entries, 1):
        out.append({
            "rank": rank,
            "title": (e.get("im:name") or {}).get("label"),
            "url": _rss_link(e),
            "category": ((e.get("category") or {}).get("attributes")
                         or {}).get("label"),
            "artist": (e.get("im:artist") or {}).get("label"),
            "price": "Free",
            "original_price": None,
            "ends_at": None,
            "note": "免费榜候选，Apple 接口无价格历史，"
                    "是否限免需 Muse 复核",
            "source": f"itunes-rss-{country}",
        })
    return out


# ---------------------------------------------------------------- Movies MY
def fetch_movies_my():
    page = get("https://www.gsc.com.my/")
    out, seen = [], set()
    for block in re.split(r'movie-poster-card', page)[1:]:
        block = block[:3000]
        title = re.search(r'class="title-text[^"]*"[^>]*>([^<]+)<', block)
        link = re.search(r'href="(/movie/[^"]+)"', block)
        if not title:
            continue
        name = html_mod.unescape(title.group(1)).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({
            "title": name,
            "url": ("https://www.gsc.com.my" + link.group(1)
                    if link else "https://www.gsc.com.my/"),
            "release_date": None,  # GSC 首页卡片无日期，Muse 搜索确认
            "note": "GSC Now Showing/Advance/Coming Soon 混合列表，"
                    "与昨日 diff 判断新增",
            "source": "gsc-homepage",
        })
    if not out:
        raise RuntimeError("GSC 页面未解析到任何电影卡片，页面结构可能已变")
    return out


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/latest.json")
    args = ap.parse_args()

    result = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "epic": [], "steam": [], "appstore_cn": [], "appstore_tw": [],
        "movies_my": [], "errors": [],
    }
    jobs = [
        ("epic", fetch_epic),
        ("appstore_cn", lambda: fetch_appstore("cn")),
        ("appstore_tw", lambda: fetch_appstore("tw")),
        ("movies_my", fetch_movies_my),
    ]
    for key, fn in jobs:
        try:
            result[key] = fn()
        except Exception as exc:  # 单源失败不拖垮整体
            result["errors"].append({"source": key, "error": repr(exc)})
    try:
        result["steam"], excluded = fetch_steam()
        if excluded:
            result["errors"].append({
                "source": "steam-excluded-non-game",
                "error": "已过滤非本体 -100% 条目: " + ", ".join(
                    f"{x['title']}({x['type']})" for x in excluded),
            })
    except Exception as exc:
        result["errors"].append({"source": "steam", "error": repr(exc)})

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    counts = {k: len(result[k]) for k in
              ("epic", "steam", "appstore_cn", "appstore_tw", "movies_my")}
    print(json.dumps({"counts": counts, "errors": result["errors"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
