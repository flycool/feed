import io
import re
import sys
import json
import subprocess
import feedparser
from pathlib import Path
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from markitdown import MarkItDown

FEED_URL = "https://proandroiddev.com/feed"
SEEN_DB = Path.home() / ".feedsnap" / "proandroiddev_seen.db"
MD_DIR = Path("D:/resources/Downloads")
move_file_script_path = "E:/BaiduSyncdisk/movefile.pyw"
pre_freedium_url = "https://freedium-mirror.cfd/"

# 匹配 /img/medium/700/1*rJfCNrY04zQjt9t3zD8fuQ.png 这类路径
MEDIUM_IMG_RE = re.compile(r"/img/medium/(\d+)/([^/?#]+)")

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


def get_new_items():
    cmd = [
        "feedsnap", FEED_URL,
        "--dedup",
        "--seen-db", str(SEEN_DB),
        "--output", "json",
        "--limit", "10"
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"feedsnap 失败: {result.stderr}", file=sys.stderr)
        return None
    data = json.loads(result.stdout)
    return data.get("data", {}).get("entries", [])


def get_html_with_playwright(browser, url: str):
    page = browser.new_page()

    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("article", timeout=15000)
    article_html = page.locator("article").evaluate("el => el.outerHTML")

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
                classes = parent.get("class", [])
                if any(c in classes for c in ["hidden dark:block", "hidden", "dark:block"]):
                    parent.decompose()
            else:
                pre.decompose()
        else:
            seen.add(text)

    return soup


# def normalize_code_blocks(soup: BeautifulSoup) -> BeautifulSoup:
#     """把 shiki 高亮结构的 <pre> 归一化为干净的 <pre><code>，去掉 span 包裹。"""
#     for pre in soup.find_all("pre"):
#         # 提取纯文本：每个 <span class="line"> 是一行
#         lines = pre.find_all("span", class_="line")
#         if lines:
#             code_text = "\n".join(line.get_text() for line in lines)
#         else:
#             code_text = pre.get_text()

#         # 尝试从外层 class 推断语言（可选）
#         lang = "kotlin"
#         code_tag = pre.find("code")
#         if code_tag and code_tag.get("class"):
#             for cls in code_tag["class"]:
#                 if cls.startswith("language-"):
#                     lang = cls.replace("language-", "")
#                     break

#         # 重建干净的 pre/code
#         new_pre = soup.new_tag("pre")
#         new_code = soup.new_tag("code")
#         if lang:
#             new_code["class"] = f"language-{lang}"
#         new_code.string = code_text
#         new_pre.append(new_code)

#         # 替换原来的 pre
#         pre.replace_with(new_pre)

#     return soup


def rewrite_medium_images(soup: BeautifulSoup) -> BeautifulSoup:
    """把 Freedium 代理的 /img/medium/... 图片地址重写为 miro.medium.com CDN 地址。"""
    for img in soup.find_all("img", src=True):
        src = img["src"]
        m = MEDIUM_IMG_RE.search(src)
        if not m:
            continue
        width = m.group(1)
        image_id = m.group(2)
        # Medium CDN 格式：v2/resize:fit:<width>/<image_id>
        img["src"] = f"https://miro.medium.com/v2/resize:fit:{width}/{image_id}"

    # 有些图片用 srcset，顺手处理一下
    for img in soup.find_all("img", srcset=True):
        srcset = img["srcset"]
        if "/img/medium/" in srcset:
            img["srcset"] = MEDIUM_IMG_RE.sub(
                lambda mm: f"https://miro.medium.com/v2/resize:fit:{mm.group(1)}/{mm.group(2)}",
                srcset,
            )

    return soup


def append_blog_url(soup: BeautifulSoup, url: str) -> BeautifulSoup:
    """在文章末尾添加原文链接，方便引用。"""
    article = soup.find("article")
    if not article:
        return soup

    # 创建一个新的段落，包含原文链接
    footer_p = soup.new_tag("p")
    footer_p.string = "原文链接: "
    link_tag = soup.new_tag("a", href=url)
    link_tag.string = url
    footer_p.append(link_tag)

    # 添加到文章末尾
    article.append(footer_p)

    return soup


def get_html(browser, entry):
    url = entry.get("url", "")
    freeurl = pre_freedium_url + url.split("://")[-1].split("/", 1)[-1]
    print(f"Fetching HTML for: {entry.get('title', 'Untitled')} -> {freeurl}")

    html = get_html_with_playwright(browser, freeurl)
    soup = BeautifulSoup(html, "html.parser")

    soup = dedupe_code_blocks(soup)
    # soup = normalize_code_blocks(soup)
    soup = rewrite_medium_images(soup)
    soup = append_blog_url(soup, freeurl)
    return str(soup)


def safe_filename(title: str, max_len: int = 120) -> str:
    # 替换 Windows 非法字符
    name = re.sub(r'[<>:"/\\|?*]', '_', title)
    # 去掉首尾空格和点（Windows 不允许文件名以点或空格结尾）
    name = name.strip(" .")
    # 限制长度，避免路径过长 (windows 260 字符限制)
    return name[:max_len] or "untitled"


def run_move_file_script():
    cmd = ["python", str(move_file_script_path)]
    result = subprocess.run(
        cmd, capture_output=True, text=True
    )
    if result.returncode != 0:
        print(
            f"movefile 失败: {result.stderr.decode(errors='replace')}", file=sys.stderr)
        return False
    return True


def convert_with_markitdown(html, entry, output_path: Path):
    date = entry.get("published", "")
    title = entry.get("title", "Untitled")
    filename = f"{date} {title}.md"

    filename = safe_filename(filename)

    md = MarkItDown()
    result = md.convert_stream(
        io.BytesIO(html.encode("utf-8")),
        file_extension=".html"
    )
    markdown_text = result.text_content
    with open(output_path / filename, "w", encoding="utf-8") as f:
        f.write(markdown_text)


def process():
    MD_DIR.mkdir(exist_ok=True)

    new_entries = get_new_items()
    if not new_entries:
        print("没有新文章。")
        sys.exit(0)

    print(f"发现 {len(new_entries)} 篇新文章，开始逐个转换：\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        success = 0
        for _, entry in enumerate(new_entries[:3], 0):
            cleaned_html = get_html(browser, entry)

            convert_with_markitdown(cleaned_html, entry, MD_DIR)
            success += 1

        browser.close()

    print(f"\n完成：{success}/{len(new_entries)} 篇转换成功。")

    # run_move_file_script()

    # print("\nmovefile successfully")


if __name__ == "__main__":
    process()
