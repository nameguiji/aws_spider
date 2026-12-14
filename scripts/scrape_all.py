# -*- coding: utf-8 -*-
"""稳健版每日采集：抖音 7 赛道 + Amazon 4 类目。

设计原则：
- 两个数据源独立执行、独立记录状态；单个赛道/类目失败不影响其他任务。
- 网络错误有限重试；遇到验证码/403/429 时识别并停止，不尝试绕过平台限制。
- 失败时保留上次有效数据，并明确标记 stale，绝不把旧数据伪装成新数据。
- 原子写入 latest.json，并保存每次运行的历史快照。
- 保持前端原有 douyin / amazon 数据结构兼容，新增的状态字段可被旧前端忽略。

环境变量：TIKHUB_API_KEY（可选；未配置则跳过抖音）。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from requests.exceptions import RequestException, Timeout, ConnectionError as RequestsConnectionError
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "latest.json"
STATUS_OUT = ROOT / "data" / "last_run_status.json"
HISTORY_DIR = ROOT / "data" / "history"
DOUYIN_API = "https://api.tikhub.io/api/v1/douyin/billboard/fetch_hot_total_video_list"
BEIJING = timezone(timedelta(hours=8))

TRACKS = [
    ("情感语录", "情感语录"), ("不露脸", "沉浸式"), ("打赏 / 直播", "直播"),
    ("拆书 / 知识", "读书"), ("服饰推荐", "穿搭"), ("历史类", "历史"),
    ("抖音小店", "带货"),
]
PER_TRACK = 5
AMZ_CATS = [
    ("宠物用品", "pet-supplies"), ("厨房用品", "kitchen"),
    ("家居收纳", "home-garden"), ("运动户外", "sporting-goods"),
]
AMZ_TOP = 20
AMZ_MIN_ITEMS = int(os.getenv("AMAZON_MIN_ITEMS", "5"))
MAX_RETRIES = int(os.getenv("SCRAPER_MAX_RETRIES", "3"))
BASE_DELAY = float(os.getenv("SCRAPER_BASE_DELAY", "2"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def now() -> datetime:
    return datetime.now(BEIJING)


def stamp(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def read_previous() -> dict[str, Any]:
    try:
        with OUT.open(encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def retry_sleep(attempt: int, retry_after: str | None = None) -> None:
    if retry_after:
        try:
            delay = min(max(float(retry_after), 1.0), 60.0)
        except ValueError:
            delay = min(BASE_DELAY * (2 ** attempt), 30.0)
    else:
        delay = min(BASE_DELAY * (2 ** attempt), 30.0)
    time.sleep(delay + random.uniform(0, min(1.0, delay * 0.2)))


def request_with_retry(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
    """只重试可恢复的网络/服务器错误；403、验证码等不尝试规避。"""
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            response = session.request(method, url, **kwargs)
            if response.status_code in (403, 429):
                raise RuntimeError(f"HTTP {response.status_code}：平台拒绝/限流，停止本次请求")
            if response.status_code >= 500 and attempt < MAX_RETRIES - 1:
                retry_sleep(attempt, response.headers.get("Retry-After"))
                continue
            response.raise_for_status()
            return response
        except RuntimeError:
            raise
        except (Timeout, RequestsConnectionError) as exc:
            last_error = exc
            if attempt >= MAX_RETRIES - 1:
                break
            retry_sleep(attempt)
        except RequestException as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (400, 401, 402, 403, 404, 429):
                raise RuntimeError(f"HTTP {status}：请求未获允许或资源不存在") from exc
            if attempt >= MAX_RETRIES - 1:
                break
            retry_sleep(attempt)
    raise RuntimeError(f"请求重试 {MAX_RETRIES} 次仍失败：{type(last_error).__name__ if last_error else 'unknown'}")


# ---------------- 抖音 ----------------
def douyin_call(session: requests.Session, keyword: str, key: str) -> dict[str, Any]:
    body = {"keyword": keyword, "page": 1, "page_size": PER_TRACK,
            "date_window": 24, "sub_type": 1001}
    response = request_with_retry(
        session, "POST", DOUYIN_API, json=body, timeout=(10, 45),
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("TikHub 返回的不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("TikHub 返回结构异常")
    # 尽量识别常见 API 错误响应，避免把错误对象当成空榜单。
    if data.get("success") is False:
        raise RuntimeError(f"TikHub API 返回错误：{data.get('message') or data.get('msg') or data.get('code')}")
    return data


def pick_objs(data: dict[str, Any]) -> list[dict[str, Any]]:
    for path in (("data", "data", "objs"), ("data", "objs")):
        cur: Any = data
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if isinstance(cur, list):
            return [x for x in cur if isinstance(x, dict)]
    return []


def douyin_item(obj: dict[str, Any], index: int) -> dict[str, Any]:
    aid = str(obj.get("item_id") or "")
    title = str(obj.get("item_title") or "").replace("\n", " ").strip()
    if len(title) > 90:
        title = title[:90] + "…"
    like_rate = obj.get("like_rate") or 0
    try:
        like_rate = round(float(like_rate) * 100, 2)
    except (TypeError, ValueError):
        like_rate = None
    return {
        "rank": index + 1, "title": title,
        "author": str(obj.get("nick_name") or "").strip(),
        "plays": obj.get("play_cnt"), "likes": obj.get("like_cnt"),
        "fansGain": obj.get("follow_cnt"), "fans": obj.get("fans_cnt"),
        "likeRate": like_rate, "awemeId": aid,
        "url": ("https://www.douyin.com/video/" + aid) if aid else "",
    }


def stale_douyin(old: dict[str, Any] | None, reason: str) -> dict[str, Any] | None:
    if not old:
        return None
    result = dict(old)
    result.update({"status": "stale", "stale": True, "lastError": reason})
    result["tracks"] = [dict(x, status="stale", stale=True,
                             lastSuccessAt=x.get("lastSuccessAt") or old.get("fetchedAt", ""),
                             lastError=reason) if isinstance(x, dict) else x
                        for x in old.get("tracks", [])]
    return result


def stale_amazon(old: dict[str, Any] | None, reason: str) -> dict[str, Any] | None:
    if not old:
        return None
    result = dict(old)
    result.update({"status": "stale", "stale": True, "lastError": reason})
    result["categories"] = [dict(x, status="stale", stale=True,
                                 lastSuccessAt=x.get("lastSuccessAt") or old.get("fetchedAt", ""),
                                 lastError=reason) if isinstance(x, dict) else x
                             for x in old.get("categories", [])]
    return result


def scrape_douyin(previous: dict[str, Any], skip: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    old = previous.get("douyin") if isinstance(previous.get("douyin"), dict) else None
    if skip:
        return stale_douyin(old, "本轮按参数跳过，显示历史数据"), {"status": "skipped", "message": "按参数跳过"}
    key = os.getenv("TIKHUB_API_KEY", "").strip()
    if not key:
        return stale_douyin(old, "未配置 TIKHUB_API_KEY，本轮未更新"), {"status": "skipped" if old else "not_configured", "message": "未配置 TIKHUB_API_KEY"}

    old_tracks = {x.get("track"): x for x in (old or {}).get("tracks", []) if isinstance(x, dict)}
    session = requests.Session()
    session.headers.update({"User-Agent": "lan-yu-workbench/2.0"})
    tracks: list[dict[str, Any]] = []
    succeeded = 0
    partial_count = 0
    pending: list[str] = []
    errors: dict[str, str] = {}
    blocked_reason: str | None = None
    for name, keyword in TRACKS:
        if blocked_reason:
            pending.append(name)
            errors[name] = "上游服务已返回拒绝/限流，停止后续请求：" + blocked_reason
            old_track = old_tracks.get(name)
            if old_track and old_track.get("items"):
                stale = dict(old_track)
                stale.update({"status": "stale", "stale": True,
                              "lastSuccessAt": stale.get("lastSuccessAt") or (old or {}).get("fetchedAt", ""),
                              "lastError": errors[name]})
                tracks.append(stale)
            continue
        try:
            objs = pick_objs(douyin_call(session, keyword, key))
            items = [douyin_item(obj, i) for i, obj in enumerate(objs[:PER_TRACK])]
            items = [x for x in items if x["title"] or x["awemeId"]]
            if not items:
                raise RuntimeError("接口未返回有效榜单数据")
            is_partial = len(items) < PER_TRACK
            tracks.append({"track": name, "keyword": keyword, "items": items,
                           "status": "partial" if is_partial else "success",
                           "lastSuccessAt": stamp(), "stale": False})
            succeeded += 1
            partial_count += int(is_partial)
            print(f"  ✅ {name}: {len(items)} 条")
        except Exception as exc:
            pending.append(name)
            errors[name] = str(exc)[:240]
            error_text = str(exc).lower()
            if any(code in error_text for code in ("http 401", "http 402", "http 403", "http 429")) or any(word in error_text for word in ("额度不足", "余额不足", "quota exceeded", "insufficient balance", "payment required")):
                blocked_reason = str(exc)[:180]
            old_track = old_tracks.get(name)
            if old_track and old_track.get("items"):
                stale = dict(old_track)
                stale.update({"status": "stale", "stale": True,
                              "lastSuccessAt": stale.get("lastSuccessAt") or (old or {}).get("fetchedAt", ""),
                              "lastError": str(exc)[:240]})
                tracks.append(stale)
                print(f"  ⚠️ {name}: 失败，沿用历史 {len(stale['items'])} 条")
            else:
                print(f"  ❌ {name}: {type(exc).__name__}: {exc}")
        time.sleep(0.5)

    if not tracks:
        return old, {"status": "failed", "message": "所有赛道均失败且没有可用历史数据", "errors": errors}
    result = {
        "date": now().date().isoformat() if succeeded else (old or {}).get("date", ""),
        "fetchedAt": stamp() if succeeded else (old or {}).get("fetchedAt", ""),
        "source": "TikHub 抖音视频热榜（近 24 小时，按赛道关键词过滤）",
        "note": "排序为平台热度分（综合播放、互动、涨粉），不是单纯按播放量。",
        "tracks": tracks, "pending": pending,
        "status": "success" if not pending else ("partial" if succeeded else "stale"),
        "lastAttemptAt": stamp(), "errors": errors,
    }
    status = "success" if not pending and not partial_count else ("partial" if succeeded else "stale")
    return result, {"status": status, "success_count": succeeded,
                    "partial_count": partial_count, "failed_count": len(pending), "errors": errors}


# ---------------- Amazon ----------------
def parse_price(text: str | None, response_url: str = "") -> float | None:
    if not text:
        return None
    raw = text.strip()
    # 欧洲站常见格式 1.299,99；美国/加拿大/澳洲/墨西哥站常见格式 1,299.99。
    european_host = any(host in response_url.lower() for host in
                        ("amazon.de", "amazon.fr", "amazon.es", "amazon.it", "amazon.nl", "amazon.be"))
    if european_host:
        match = re.search(r"\d[\d.]*(?:,\d{1,2})?", raw)
        if not match:
            return None
        normalized = match.group(0).replace(".", "").replace(",", ".")
    else:
        match = re.search(r"\d[\d,]*(?:\.\d{1,2})?", raw)
        if not match:
            return None
        normalized = match.group(0).replace(",", "")
    try:
        return round(float(normalized), 2)
    except ValueError:
        return None


def parse_currency(text: str | None, response_url: str) -> str:
    raw = (text or "").strip()
    host = response_url.lower()
    if "amazon.com.mx" in host or "mx$" in raw.lower():
        return "MXN"
    if "£" in raw:
        return "GBP"
    if "€" in raw:
        return "EUR"
    if "¥" in raw:
        return "JPY" if "amazon.co.jp" in host else "CNY"
    if "$" in raw and "amazon.ca" in host:
        return "CAD"
    if "$" in raw and "amazon.com.au" in host:
        return "AUD"
    if "$" in raw:
        return "USD"  # 本项目当前抓取目标为 amazon.com 美国站
    return "USD" if "amazon.com/" in host else "UNKNOWN"


def parse_int(text: str | None) -> int | None:
    if not text:
        return None
    match = re.search(r"\d[\d,]*", text)
    if not match:
        return None
    try:
        return int(match.group(0).replace(",", ""))
    except ValueError:
        return None


def is_challenge_page(html: str, response_url: str = "") -> bool:
    sample = (html[:150000] + " " + response_url).lower()
    markers = ("captcha", "validatecaptcha", "robot check", "enter the characters you see",
               "sorry, we just need to make sure you're not a robot",
               "automated access to amazon data")
    return any(marker in sample for marker in markers)


def parse_amazon_page(html: str, base_url: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select("div[id^='gridItemRoot']")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for card in cards[:AMZ_TOP * 2]:
        link = card.select_one("a[href*='/dp/']")
        href = link.get("href", "") if link else ""
        asin_match = re.search(r"/dp/([A-Z0-9]{10})", href)
        asin = asin_match.group(1) if asin_match else str(card.get("data-asin") or "")
        if asin and asin in seen:
            continue
        title_el = (card.select_one("._cDEzb_p13n-sc-css-line-clamp-3_1MeIn")
                    or card.select_one("div[class*='line-clamp']")
                    or card.select_one(".p13n-sc-truncate")
                    or card.select_one("a[class*='a-link-normal'] span"))
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title:
            continue
        rank_el = card.select_one(".zg-bdg-text")
        rank = parse_int(rank_el.get_text(" ", strip=True)) if rank_el else None
        price_el = card.select_one("span[class*='p13n-sc-price']") or card.select_one("span.a-price span.a-offscreen")
        price_text = price_el.get_text(" ", strip=True) if price_el else None
        rating_el = card.select_one("span.a-icon-alt")
        rating = None
        if rating_el:
            rating_match = re.search(r"([0-5](?:\.\d+)?)", rating_el.get_text(" ", strip=True))
            rating = float(rating_match.group(1)) if rating_match else None
        review_el = (card.select_one("a[href*='customerReviews'] span")
                     or card.select_one("span.a-size-small[ dir='auto']")
                     or card.select_one(".a-size-small .a-link-normal"))
        reviews = parse_int(review_el.get_text(" ", strip=True)) if review_el else None
        items.append({"rank": rank or len(items) + 1, "title": title[:160],
                      "asin": asin, "price": parse_price(price_text, base_url),
                      "currency": parse_currency(price_text, base_url),
                      "rating": rating, "reviews": reviews,
                      "url": urljoin(base_url, href) if href else (f"https://www.amazon.com/dp/{asin}" if asin else "")})
        if asin:
            seen.add(asin)
        if len(items) >= AMZ_TOP:
            break
    return items


def scrape_amazon(previous: dict[str, Any], skip: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    old = previous.get("amazon") if isinstance(previous.get("amazon"), dict) else None
    if skip:
        return stale_amazon(old, "本轮按参数跳过，显示历史数据"), {"status": "skipped", "message": "按参数跳过"}
    old_categories = {x.get("slug"): x for x in (old or {}).get("categories", []) if isinstance(x, dict)}
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
    categories: list[dict[str, Any]] = []
    success_count = 0
    partial_count = 0
    errors: dict[str, str] = {}
    blocked_reason: str | None = None
    for name, slug in AMZ_CATS:
        if blocked_reason:
            message = "上游页面已返回拒绝/限流/验证码，停止后续请求：" + blocked_reason
            errors[slug] = message
            old_cat = old_categories.get(slug)
            if old_cat and old_cat.get("items"):
                stale = dict(old_cat)
                stale.update({"status": "stale", "stale": True,
                              "lastSuccessAt": stale.get("lastSuccessAt") or (old or {}).get("fetchedAt", ""),
                              "lastError": message})
                categories.append(stale)
            continue
        url = f"https://www.amazon.com/gp/bestsellers/{slug}/"
        try:
            response = request_with_retry(session, "GET", url, timeout=(12, 35), allow_redirects=True)
            if is_challenge_page(response.text, response.url):
                raise RuntimeError("检测到验证码/机器人校验页面，停止本类目采集")
            items = parse_amazon_page(response.text, response.url)
            if len(items) < AMZ_MIN_ITEMS:
                raise RuntimeError(f"有效商品仅 {len(items)} 条，低于最低校验阈值 {AMZ_MIN_ITEMS}，疑似页面结构变化或数据不完整")
            old_cat = old_categories.get(slug, {})
            is_partial = len(items) < AMZ_TOP
            categories.append({"cat": name, "slug": slug, "items": items,
                               "status": "partial" if is_partial else "success",
                               "stale": False, "lastSuccessAt": stamp(),
                               "itemCount": len(items), "previousLastSuccessAt": old_cat.get("lastSuccessAt")})
            success_count += 1
            partial_count += int(is_partial)
            print(f"  ✅ {name}: {len(items)} 条")
        except Exception as exc:
            message = str(exc)[:240]
            errors[slug] = message
            if any(code in str(exc) for code in ("HTTP 403", "HTTP 429", "验证码/机器人校验")):
                blocked_reason = str(exc)[:180]
            old_cat = old_categories.get(slug)
            if old_cat and old_cat.get("items"):
                stale = dict(old_cat)
                stale.update({"status": "stale", "stale": True,
                              "lastSuccessAt": stale.get("lastSuccessAt") or (old or {}).get("fetchedAt", ""),
                              "lastError": message})
                categories.append(stale)
                print(f"  ⚠️ {name}: 失败，沿用历史 {len(stale['items'])} 条")
            else:
                print(f"  ❌ {name}: {type(exc).__name__}: {message}")
        # 请求间隔是礼貌性限速，不用于绕过平台风控。
        time.sleep(2.0 + random.uniform(0.2, 0.8))

    if not categories:
        return old, {"status": "failed", "message": "所有类目均失败且没有可用历史数据", "errors": errors}
    status = "success" if not errors and not partial_count else ("partial" if success_count else "stale")
    result = {
        "date": now().date().isoformat() if success_count else (old or {}).get("date", ""),
        "fetchedAt": stamp() if success_count else (old or {}).get("fetchedAt", ""),
        "source": "Amazon Best Sellers（公开页面解析）",
        "note": "页面采集可能受平台访问限制；失败时保留历史数据并标记 stale。历史数据不代表本次实时结果。",
        "categories": categories, "status": status,
        "lastAttemptAt": stamp(), "errors": errors,
    }
    return result, {"status": status, "success_count": success_count,
                    "partial_count": partial_count, "failed_count": len(errors), "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-amazon", action="store_true")
    parser.add_argument("--skip-douyin", action="store_true")
    args = parser.parse_args()

    started_at = stamp()
    previous = read_previous()
    print(f"开始采集（北京时间 {started_at}）")
    print("== 抖音 ==")
    douyin, dy_status = scrape_douyin(previous, args.skip_douyin)
    print("== Amazon ==")
    amazon, amz_status = scrape_amazon(previous, args.skip_amazon)

    # 保留被跳过或本轮完全失败的数据；但其状态明确，不冒充本次成功。
    finished_at = stamp()
    run_status = {
        "startedAt": started_at, "finishedAt": finished_at,
        "timezone": "Asia/Shanghai", "douyin": dy_status, "amazon": amz_status,
    }
    # 独立状态文件即使在两个来源都失败时也会更新，避免监控误读上一次运行状态。
    atomic_json_write(STATUS_OUT, run_status)
    payload = {
        "version": 2,
        "generatedAt": finished_at,
        "generatedDate": now().date().isoformat(),
        "douyin": douyin,
        "amazon": amazon,
        "runStatus": run_status,
    }

    if not douyin and not amazon:
        print("\n❌ 没有可用数据，保留 latest.json；已写入本次失败状态")
        return 1

    # 原子更新，避免进程中断造成 latest.json 半截/损坏。
    atomic_json_write(OUT, payload)
    fresh_statuses = {"success", "partial"}
    fresh_any = dy_status.get("status") in fresh_statuses or amz_status.get("status") in fresh_statuses
    history_name = None
    if fresh_any:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        history_name = now().strftime("%Y-%m-%d_%H-%M-%S") + ".json"
        atomic_json_write(HISTORY_DIR / history_name, payload)

    print(f"\n✅ 写入 {OUT}")
    if history_name:
        print(f"🗂️ 历史快照：data/history/{history_name}")
    else:
        print("ℹ️ 本轮没有新鲜采集成功，不创建重复历史快照")
    for name, status in (("抖音", dy_status), ("Amazon", amz_status)):
        print(f"  {name}: {status.get('status')}（成功 {status.get('success_count', 0)}，失败 {status.get('failed_count', 0)}）")
    if dy_status.get("status") in ("failed", "partial", "stale") or amz_status.get("status") in ("failed", "partial", "stale"):
        print("⚠️ 本轮存在部分失败或沿用历史数据，请查看 runStatus/errors 和各条目的 stale 标记。")
    if not fresh_any:
        print("❌ 本轮没有任何数据源成功更新；已保留旧数据并记录失败状态。")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
