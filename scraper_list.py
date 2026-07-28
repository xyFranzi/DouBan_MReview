from __future__ import annotations

import asyncio
import csv
import random
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urljoin

from playwright.async_api import Page, async_playwright


USER_ID = ""  # 替换为你的豆瓣用户 ID

START_URL = (
    f"https://movie.douban.com/people/{USER_ID}/collect"
    "?start=0&sort=time&rating=all&filter=all&mode=list"
)

OUTPUT_PATH = Path("data") / f"douban_{USER_ID}_watched.csv"

# 学习阶段先限制页数，验证无误后再改成 None。
MAX_PAGES: int | None = 3


@dataclass
class WatchedMovie:
    subject_id: str
    title: str
    user_rating: int | None
    watched_date: str | None
    tags: str | None
    comment: str | None
    subject_url: str


def clean_text(value: str | None) -> str | None:
    """合并多余空白字符。"""
    if not value:
        return None

    cleaned = " ".join(value.split())
    return cleaned or None


def extract_subject_id(url: str) -> str:
    match = re.search(r"/subject/(\d+)/", url)
    return match.group(1) if match else ""


def extract_rating(class_names: str | None) -> int | None:
    """
    豆瓣用户评分常见 class：
    rating1-t、rating2-t ... rating5-t
    """
    if not class_names:
        return None

    match = re.search(r"rating([1-5])-t", class_names)
    return int(match.group(1)) if match else None


async def text_or_none(locator) -> str | None:
    if await locator.count() == 0:
        return None

    return clean_text(await locator.first.inner_text())


async def parse_current_page(page: Page) -> list[WatchedMovie]:
    results: list[WatchedMovie] = []

    items = page.locator("li.item")
    item_count = await items.count()

    print(f"本页检测到 {item_count} 条记录")

    for index in range(item_count):
        item = items.nth(index)

        title_link = item.locator(".title a").first

        if await title_link.count() == 0:
            print(f"跳过第 {index + 1} 条：没有找到电影链接")
            continue

        raw_title = clean_text(await title_link.inner_text()) or ""
        subject_url = await title_link.get_attribute("href")

        if not subject_url:
            print(f"跳过第 {index + 1} 条：链接为空")
            continue

        subject_url = urljoin(page.url, subject_url)

        # 有些页面可能把“修改”“删除”等文字混入标题区域。
        title = (
            raw_title
            .replace("修改", "")
            .replace("删除", "")
            .strip()
        )

        rating_locator = item.locator(".date span[class*='rating']")
        rating_classes = None

        if await rating_locator.count() > 0:
            rating_classes = await rating_locator.first.get_attribute("class")

        date_text = await text_or_none(item.locator(".date"))

        # 日期节点里可能包含评分图标对应的隐藏内容，
        # 因此只保留 YYYY-MM-DD。
        watched_date = None
        if date_text:
            date_match = re.search(r"\d{4}-\d{2}-\d{2}", date_text)
            if date_match:
                watched_date = date_match.group(0)

        tags_text = await text_or_none(item.locator(".tags"))
        if tags_text:
            tags_text = re.sub(r"^标签:\s*", "", tags_text)

        comment_text = await text_or_none(item.locator(".comment"))

        movie = WatchedMovie(
            subject_id=extract_subject_id(subject_url),
            title=title,
            user_rating=extract_rating(rating_classes),
            watched_date=watched_date,
            tags=tags_text,
            comment=comment_text,
            subject_url=subject_url,
        )

        results.append(movie)

    return results


async def detect_block_page(page: Page) -> bool:
    body_text = clean_text(await page.locator("body").inner_text()) or ""

    warning_keywords = (
        "检测到有异常请求",
        "访问频繁",
        "验证码",
        "登录豆瓣",
        "sec.douban.com",
    )

    return any(keyword in body_text for keyword in warning_keywords)


async def find_next_page(page: Page) -> str | None:
    next_link = page.locator("span.next a").first

    if await next_link.count() == 0:
        return None

    href = await next_link.get_attribute("href")
    return urljoin(page.url, href) if href else None


def save_csv(records: list[WatchedMovie]) -> None:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "subject_id",
        "title",
        "user_rating",
        "watched_date",
        "tags",
        "comment",
        "subject_url",
    ]

    with OUTPUT_PATH.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()

        for record in records:
            writer.writerow(asdict(record))


async def main() -> None:
    all_records: list[WatchedMovie] = []
    seen_subject_ids: set[str] = set()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=False,
        )

        context = await browser.new_context(
            locale="zh-CN",
            viewport={"width": 1440, "height": 900},
        )

        page = await context.new_page()
        current_url: str | None = START_URL
        page_number = 1

        while current_url:
            if MAX_PAGES is not None and page_number > MAX_PAGES:
                print(f"已达到测试上限：{MAX_PAGES} 页")
                break

            print(f"\n正在读取第 {page_number} 页：")
            print(current_url)

            response = await page.goto(
                current_url,
                wait_until="domcontentloaded",
                timeout=60_000,
            )

            if response is None:
                print("没有收到正常的 HTTP 响应，停止采集。")
                break

            if response.status in {403, 418, 429}:
                print(f"服务器返回 {response.status}，停止采集。")
                break

            if await detect_block_page(page):
                print("检测到登录、验证码或访问限制页面，停止采集。")
                break

            try:
                await page.wait_for_selector(
                    "li.item",
                    timeout=15_000,
                )
            except Exception:
                print("没有找到 li.item，请检查页面结构或访问权限。")
                break

            current_records = await parse_current_page(page)

            for record in current_records:
                dedup_key = record.subject_id or record.subject_url

                if dedup_key in seen_subject_ids:
                    continue

                seen_subject_ids.add(dedup_key)
                all_records.append(record)

            print(f"当前累计：{len(all_records)} 条")

            next_url = await find_next_page(page)

            if not next_url:
                print("没有下一页，采集结束。")
                break

            # 不要高频请求。这里使用 5～8 秒随机停顿。
            delay = random.uniform(5, 8)
            print(f"等待 {delay:.1f} 秒后读取下一页")
            await asyncio.sleep(delay)

            current_url = next_url
            page_number += 1

        await browser.close()

    save_csv(all_records)
    print(f"\n已保存至：{OUTPUT_PATH.resolve()}")
    print(f"共保存 {len(all_records)} 条记录")


if __name__ == "__main__":
    asyncio.run(main())