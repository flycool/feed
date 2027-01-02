import io
import re
import sys
import time
import json
import sqlite3
import argparse
import subprocess
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from markitdown import MarkItDown
from configparser import ConfigParser


# 真实桌面浏览器 UA，配合下方 launch 参数降低被反爬拦截的概率
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# 匹配 /img/medium/700/1*rJfCNrY04zQjt9t3zD8fuQ.png 这类路径
MEDIUM_IMG_RE = re.compile(r"/img/medium/(\d+)/([^/?#]+)")

config_path = Path(__file__).parent / "config.ini"


def load_config():
    cfg = ConfigParser()
    if not cfg.read(config_path, encoding="utf-8"):
        raise FileNotFoundError(f"找不到配置文件: {config_path}")

    general = {
        "seen_limit": cfg.getint("general", "seen_limit", fallback=10),
        "output_dir": cfg.get("general", "output_dir", fallback="."),
        "move_file_script_path": cfg.get("general", "move_file_script_path", fallback=None),
    }

    subscriptions = {}
    for section in cfg.sections():
        if section == "general":
            continue
        feed_url = cfg.get(section, "feed_url", fallback=None)
        pre_freedium_url = cfg.get(section, "pre_freedium_url", fallback="")
        db_path = cfg.get(section, "db_path", fallback=None)
        subscriptions[section] = {
            "name": cfg.get(section, "name", fallback=section),
            "feed_url": feed_url,
            "pre_freedium_url": pre_freedium_url,
            "db_path": db_path
        }

    return general, subscriptions


# {
#   "data": {
#     "entries": [
#       {
#         "title": "文章标题",
#         "url": "文章链接",
#         "published": "发布日期",
#         "summary": "RSS 自带的摘要内容"
#       }
#     ]
#   }
# }


def init_seen_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS seen (url TEXT PRIMARY KEY)")
    conn.commit()
    return conn


def get_all_items(feed_url: str):
    cmd = [
        "feedsnap", feed_url,
        "--output", "json",
        "--limit", "10"
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"feedsnap 失败: {result.stderr}", file=sys.stderr)
        return None

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(f"解析 JSON 失败: {result.stdout}", file=sys.stderr)
        return None

    return data.get("data", {}).get("entries", [])


def filter_new_entries(entries, db_path):
    conn = init_seen_db(db_path)
    seen = {row[0] for row in conn.execute("SELECT url FROM seen")}
    conn.close()
    return [e for e in entries if e.get("url") not in seen]


def mark_seen(entry, db_path, seen_limit):
    url = entry.get("url")
    conn = init_seen_db(db_path)
    conn.execute(
        "INSERT OR IGNORE INTO seen (url) VALUES (?)", (url,))
    conn.execute(
        "DELETE FROM seen WHERE rowid not IN (SELECT rowid FROM seen ORDER BY rowid DESC LIMIT ?)", (seen_limit,))
    conn.commit()
    conn.close()


def get_html_with_playwright(context, url: str):
    # 复用 process 中创建的 context（含统一 user_agent），只按篇开/关 page
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("article", timeout=15000)
        article_html = page.locator("article").evaluate("el => el.outerHTML")
    finally:
        page.close()

    return article_html


def dedupe_code_blocks(soup: BeautifulSoup) -> BeautifulSoup:
    """删除内容完全相同的重复 <pre> 代码块，只保留第一个。"""
    seen = set()

    for pre in soup.find_all("pre"):
        text = pre.get_text()
        if text in seen:
            # 连同它外层的主题包装 div 一起删掉，避免留下空容器
            parent = pre.parent
            if parent and parent.name == "div":
                classes = set(parent.get("class", []))
                if classes & {"hidden", "dark:block", "dark:hidden"}:
                    parent.decompose()
                    continue
            else:
                pre.decompose()
        else:
            seen.add(text)

    return soup


def rewrite_medium_images(soup: BeautifulSoup) -> BeautifulSoup:
    """把 Freedium 代理的 /img/medium/... 图片地址重写为 miro.medium.com CDN 地址。"""
    for img in soup.find_all("img", src=True):
        src = img["src"]
        m = MEDIUM_IMG_RE.search(src)
        if not m:
            continue
        width = m.group(1)
        image_id = m.group(2)
        # Medium CDN 格式：v2/resize:fit:<width>/format:webp/<image_id>
        img["src"] = f"https://miro.medium.com/v2/resize:fit:{width}/format:webp/{image_id}"

    # 有些图片用 srcset，顺手处理一下
    for img in soup.find_all("img", srcset=True):
        srcset = img["srcset"]
        if "/img/medium/" in srcset:
            img["srcset"] = MEDIUM_IMG_RE.sub(
                lambda mm: f"https://miro.medium.com/v2/resize:fit:{mm.group(1)}/format:webp/{mm.group(2)}",
                srcset,
            )

    return soup


def append_blog_url(soup: BeautifulSoup, url: str) -> BeautifulSoup:
    """在文章末尾添加原文链接，方便引用。"""

    footer_p = soup.new_tag("p")
    footer_p.string = "链接: "
    link_tag = soup.new_tag("a", href=url)
    link_tag.string = url
    footer_p.append(link_tag)

    soup.append(footer_p)

    return soup


def get_html(context, entry, sub, max_retries=3):
    url = entry.get("url", "")
    path = url.split("://")[-1].split("/", 1)[-1]
    freeurl = url if not sub.get(
        "pre_freedium_url") else sub["pre_freedium_url"] + path

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            print(
                f"Fetching HTML ({attempt}/{max_retries}): {entry.get('title', 'Untitled')} -> {freeurl}")

            html = get_html_with_playwright(context, freeurl)
            soup = BeautifulSoup(html, "html.parser").find("article")

            pre_codes = soup.find_all("pre")
            for pre in pre_codes:
                code = pre.get_text()
                if code.strip() == "":
                    raise ValueError("Empty <pre> block found")

            soup = dedupe_code_blocks(soup)
            soup = rewrite_medium_images(soup)
            soup = append_blog_url(soup, freeurl)

            return str(soup)

        except Exception as e:
            last_err = e
            print(f"  第 {attempt} 次失败: {e}", file=sys.stderr)
            if attempt < max_retries:
                time.sleep(2 * attempt)  # 指数退避

    raise RuntimeError(f"重试 {max_retries} 次后仍失败: {last_err}")


def safe_filename(title: str, max_len: int = 120) -> str:
    # 替换 Windows 非法字符
    name = re.sub(r'[<>:"/\\|?*]', '_', title)
    # 去掉首尾空格和点（Windows 不允许文件名以点或空格结尾）
    name = name.strip(" .")
    # 限制长度，避免路径过长 (windows 260 字符限制)
    return name[:max_len] or "untitled"


def run_move_file_script(move_file_script_path):
    cmd = ["python", move_file_script_path]
    result = subprocess.run(
        cmd, capture_output=True, text=True
    )
    if result.returncode != 0:
        print(
            f"movefile 失败: {result.stderr}", file=sys.stderr)
        return False
    return True


def convert_with_markitdown(md: MarkItDown, html: str, entry: dict, output_path: Path):
    date = safe_filename(entry.get("published", ""))
    title = safe_filename(entry.get("title", "Untitled"))
    filename = f"{date} {title}.md"

    result = md.convert_stream(
        io.BytesIO(html.encode("utf-8")),
        file_extension=".html"
    )
    markdown_text = result.text_content

    if not markdown_text.strip():
        print(f"  转换结果为空: {filename}", file=sys.stderr)
        return False

    with open(output_path / filename, "w", encoding="utf-8") as f:
        f.write(markdown_text)

    return True


def choose_subscriptions(subscriptions: dict):
    parser = argparse.ArgumentParser(description="选择要处理的订阅")
    parser.add_argument(
        "subs", nargs="*",
        help="订阅 id，多个用空格分隔；不传则交互选择"
    )
    parser.add_argument("--all", action="store_true", help="处理所有订阅")
    args = parser.parse_args()

    if args.all:
        return list(subscriptions.keys())

    if args.subs:
        invalid = [s for s in args.subs if s not in subscriptions]
        if invalid:
            print(f"未知订阅: {invalid}", file=sys.stderr)
            sys.exit(1)
        return args.subs

    # 交互选择
    keys = list(subscriptions.keys())
    print("可用订阅：")
    for i, k in enumerate(keys, 1):
        print(f"  {i}. {k} ({subscriptions[k]['name']})")
    print("  0. 全部")
    choice = input("输入编号（多个用逗号分隔）: ").strip()
    if choice == "0":
        return keys
    indices = [int(x.strip())
               for x in choice.split(",") if x.strip().isdigit()]
    return [keys[i - 1] for i in indices if 1 <= i <= len(keys)]


def process():
    general, subscriptions = load_config()
    SEEN_LIMIT = general["seen_limit"]
    MD_DIR = Path(general["output_dir"])
    # move_file_script_path = general["move_file_script_path"]

    slected = choose_subscriptions(subscriptions)
    if not slected:
        print("未选择任何订阅。")
        sys.exit(0)

    MD_DIR.mkdir(parents=True, exist_ok=True)
    md = MarkItDown()

    with sync_playwright() as p:
        # disable-gpu 避免某些环境下的渲染问题
        browser = p.chromium.launch(headless=True, args=["--disable-gpu"])
        context = browser.new_context(user_agent=USER_AGENT)
        context.route("**/*", lambda route: route.abort()
                      if route.request.resource_type in ("image", "font", "media")
                      else route.continue_())

        for sub_id in slected:
            sub = subscriptions[sub_id]
            print(f"\n=== 处理订阅: {sub['name']} ===")
            all_items = get_all_items(sub["feed_url"])
            if not all_items:
                continue
            new_entries = filter_new_entries(all_items, sub["db_path"])
            if not new_entries:
                print("没有新文章。")
                continue
            print(f"发现 {len(new_entries)} 篇新文章，开始逐个转换：\n")

            success = 0
            for entry in new_entries:
                try:
                    cleaned_html = get_html(context, entry, sub)
                    if convert_with_markitdown(md, cleaned_html, entry, MD_DIR):
                        mark_seen(entry, sub["db_path"], SEEN_LIMIT)
                        success += 1
                except Exception as e:
                    print(
                        f"处理文章时出错 {entry.get('title', 'Untitled')}: {e}", file=sys.stderr)
            print(f"\n完成：{success}/{len(new_entries)} 篇转换成功。")
                                 
        context.close()
        browser.close()
    

    # run_move_file_script(move_file_script_path)

    # print("\nmovefile successfully")


if __name__ == "__main__":
    process()
