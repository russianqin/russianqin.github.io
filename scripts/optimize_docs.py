#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gmeek 静态站点构建后处理脚本（SEO / 性能 / 可访问性 / sitemap 自动化）。

在 Gmeek.py 生成 docs/ 之后运行，对生成出来的 HTML 统一做增强，
这样以后每发一篇新文章都会自动带上这些优化，不需要手工维护。

做的事：
  1. SEO      canonical、og:site_name、twitter card、article:published_time/tag、
              BlogPosting / Blog JSON-LD、<title> 追加站点名、rel=prev/next
  2. 分享卡片  文章 og:image 取正文第一张图（此前所有页面都复用头像）
  3. 加载性能  正文图片 loading=lazy / decoding=async、首图 fetchpriority=high、
              preconnect 提示、把 Gmeek 放在 </head> 之后的 <style> 移回 head
  4. 可访问性  正文图片 alt 取紧随其后的图注（原先一律是 "Image"）
  5. 自动化    依据 docs/ 里的实际文件重新生成 sitemap.xml，并生成 404.html
  6. 静态资源  把 static/ 下的自定义资源同步到 docs/（与 Gmeek 构建行为一致）

用法：
    python scripts/optimize_docs.py [docs_dir]
"""

from __future__ import print_function

import json
import re
import sys
from pathlib import Path
from urllib.parse import quote, unquote

DEFAULT_SITE = "https://russianqin.github.io"
# 每次构建都强制覆盖的静态文件（其余 static/ 文件只在 docs 里缺失时才拷）
STATIC_ASSETS = ("custom.css", "custom.js", "robots.txt", "primer.css", "GmeekBSZ.js")

# Gmeek 生成的分页块（只有「上一页 / 下一页」）——会被换成本站的分页导航
PAGINATION_RE = re.compile(r'<nav class="paginate-container"[\s\S]*?</nav>', re.I)

# 原本指向第三方的「首屏阻塞」资源 → 站内副本。
# primer.css 是 Gmeek 主题样式（第三方镜像站，实测首字节要 2 秒多且会阻塞渲染），
# GmeekBSZ.js 是「不蒜子」访问统计的加载器。两者都已经放进 static/。
THIRD_PARTY_LOCALIZE = (
    (
        "https://mirrors.sustech.edu.cn/cdnjs/ajax/libs/Primer/21.0.7/primer.css",
        "/primer.css",
    ),
    (
        "https://blog.meekdai.com/Gmeek/plugins/GmeekBSZ.js",
        "/GmeekBSZ.js",
    ),
    # 早期页面里留下的第三方预连接提示，顺手清掉
    ('<link rel="dns-prefetch" href="https://mirrors.sustech.edu.cn">', ""),
    ('<link rel="preconnect" href="https://mirrors.sustech.edu.cn">', ""),
)
SEO_MARK = "<!-- optimized:seo -->"  # 幂等标记：重复运行不会重复插入

# 自制页（sync_curated / sync_gallery / sync_topics 的 build_head）已经写过 canonical，
# 这里再插一条就会出现两个相同的 <link rel="canonical">。插入前先检测。
CANONICAL_RE = re.compile(r"<link\b[^>]*rel=[\"']canonical[\"']", re.I)


def has_canonical(text):
    return bool(CANONICAL_RE.search(text))

# 正文之后的模板内容（用来切出 #postBody 的范围）
POST_BODY_START = re.compile(r'<div class="markdown-body" id="postBody">', re.I)
POST_BODY_STOP = re.compile(r'<div style="font-size:small', re.I)

# 标签体不能简单写 [^>]*：属性值本身可能含 ">"（Gmeek 生成的 description 常以 ">" 开头），
# 那样匹配到的标签是残缺的，set_meta 会改不动 content，页面就留下脏 description。
TAG_BODY = r"""(?:[^>"']|"[^"]*"|'[^']*')*?"""
IMG_RE = re.compile(r"<img\b" + TAG_BODY + r">", re.I)
STYLE_RE = re.compile(r"<style\b" + TAG_BODY + r">.*?</style>", re.I | re.S)
META_RE = re.compile(r"<meta\b" + TAG_BODY + r">", re.I | re.S)

STEP_TITLE = re.compile(r"^\s*(?:\u2191|\u2b06|\^|\uff1e|>)\s*")


def log(msg):
    print("[optimize] %s" % msg)


def read_source(path):
    """读取文件，返回 (文本, 是否原本是 CRLF)。"""
    raw = Path(path).read_bytes()
    crlf = b"\r\n" in raw
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
    return text, crlf


def write_source(path, text, crlf):
    out = text.replace("\n", "\r\n") if crlf else text
    Path(path).write_bytes(out.encode("utf-8"))


def write_generated(path, text):
    """写生成文件（统一 LF，兼容 Python 3.8）。"""
    with open(str(path), "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 构建脚本，缺文件不应中断
        log("读取 %s 失败：%s" % (path, exc))
        return {}


def esc_attr(value):
    return (
        (value or "")
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def esc_xml(value):
    return (
        (value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def strip_tags(value):
    text = re.sub(r"<br\s*/?>", " ", value or "", flags=re.I)
    text = re.sub(r"<" + TAG_BODY + r">", "", text)
    return re.sub(r"\s+", " ", text).strip()


def iso_datetime(date_str, tz):
    """把 2025-06-08 变成 2025-06-08T00:00:00+03:00（og 要求 ISO 8601 时间）。"""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date_str or ""):
        return "%sT00:00:00%s" % (date_str, tz)
    return date_str


def clean_text(value, limit=160):
    """把 Gmeek 塞进 description 的 Markdown 原文清成一行纯文本。"""
    text = value or ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)          # 图片
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)      # 链接只留文字
    text = re.sub(r"<" + TAG_BODY + r">", "", text)
    text = re.sub(r"^[ \t]*[#>*+\-]+\s*", "", text, flags=re.M)  # 行首标记
    text = re.sub(r"`+|~+|\*\*?", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def timezone_offset(value):
    try:
        hours = int(value)
    except (TypeError, ValueError):
        hours = 0
    sign = "-" if hours < 0 else "+"
    hours = abs(hours)
    return "%s%02d:00" % (sign, hours)


def jsonld(obj):
    return (
        '<script type="application/ld+json">'
        + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        + "</script>"
    )


def meta_content(text, key, value):
    """读取 <meta name/property=value content=...> 的 content。"""
    for tag in META_RE.findall(text):
        if re.search(r'\b%s=["\']%s["\']' % (key, re.escape(value)), tag, re.I):
            found = re.search(r'\bcontent=["\'](.*?)["\']', tag, re.I | re.S)
            if found:
                return found.group(1)
    return None


def set_meta(text, key, value, content):
    """存在则改写 content，不存在则在 </head> 前补一条。"""
    attr = esc_attr(content)
    hit = [False]

    def repl(match):
        tag = match.group(0)
        if not re.search(r'\b%s=["\']%s["\']' % (key, re.escape(value)), tag, re.I):
            return tag
        hit[0] = True
        if re.search(r'\bcontent=["\']', tag, re.I):
            return re.sub(
                r'(\bcontent=["\'])[^"\']*(["\'])',
                lambda m: m.group(1) + attr + m.group(2),
                tag,
                count=1,
                flags=re.I,
            )
        return tag[:-1].rstrip() + ' content="%s">' % attr

    text = META_RE.sub(repl, text)
    if not hit[0]:
        snippet = '<meta %s="%s" content="%s">' % (key, esc_attr(value), attr)
        text = insert_into_head(text, snippet)
    return text


def insert_into_head(text, snippet):
    idx = text.lower().find("</head>")
    if idx < 0:
        return text
    return text[:idx] + snippet + text[idx:]


def title_with_site(text, site_name):
    """给 <title> 追加站点名（已存在则不重复）。"""
    match = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
    if not match:
        return text
    title = match.group(1).strip()
    if site_name in title:
        return text
    new_title = "%s - %s" % (title, site_name)
    return text[: match.start()] + "<title>%s</title>" % esc_attr(new_title) + text[match.end():]


def inject_attrs(tag, attrs):
    attrs = [a for a in attrs if a]
    if not attrs:
        return tag
    add = "".join(" " + a for a in attrs)
    if tag.endswith("/>"):
        return tag[:-2].rstrip() + add + ">"
    return tag[:-1].rstrip() + add + ">"


def enhance_images(region):
    """正文图片：懒加载 + 用图注补 alt（图注形如紧跟图片的 blockquote）。"""
    pieces = []
    last = 0
    for index, match in enumerate(IMG_RE.finditer(region)):
        tag = match.group(0)
        after = region[match.end(): match.end() + 400]
        caption = re.search(r"</p>\s*<blockquote>\s*<p>(.*?)</p>", after, re.I | re.S)
        if caption and re.search(r'\balt=["\']Image["\']', tag, re.I):
            text = STEP_TITLE.sub("", strip_tags(caption.group(1))).strip()
            if text:
                tag = re.sub(
                    r'alt=["\'][^"\']*["\']',
                    lambda m: 'alt="%s"' % esc_attr(text),
                    tag,
                    count=1,
                    flags=re.I,
                )
        attrs = []
        if index == 0:
            # 首图通常是文章封面的候选 LCP，保持立即加载
            if "fetchpriority=" not in tag.lower():
                attrs.append('fetchpriority="high"')
        elif "loading=" not in tag.lower():
            attrs.append('loading="lazy"')
        if "decoding=" not in tag.lower():
            attrs.append('decoding="async"')
        pieces.append(region[last:match.start()])
        pieces.append(inject_attrs(tag, attrs))
        last = match.end()
    pieces.append(region[last:])
    return "".join(pieces)


def enhance_body_images(text):
    """对页面里的 #postBody 区域做图片增强（文章页和单页都适用）。"""
    start = POST_BODY_START.search(text)
    if not start:
        return text
    stop = POST_BODY_STOP.search(text, start.end())
    if not stop:
        return text
    region = text[start.end(): stop.start()]
    return text[: start.end()] + enhance_images(region) + text[stop.start():]


def move_stray_styles(text):
    """Gmeek 把若干 <style> 放在 </head> 之后，这里搬回 head 里（保证 custom.css 仍然最后生效）。"""
    head_end = text.lower().find("</head>")
    body_start = text.lower().find("<body>")
    if head_end < 0 or body_start < 0 or body_start <= head_end:
        return text
    between = text[head_end + len("</head>"): body_start]
    blocks = STYLE_RE.findall(between)
    if not blocks:
        return text

    between_clean = STYLE_RE.sub("", between)
    head = text[:head_end]
    anchor = re.search(r"<link\b" + TAG_BODY + r"primer\.css" + TAG_BODY + r">", head, re.I)
    if anchor:
        head = head[: anchor.end()] + "".join(blocks) + head[anchor.end():]
    else:
        head = head + "".join(blocks)
    return head + "</head>" + between_clean + text[body_start:]


def posts_index(post_list):
    """把 postList.json 变成 {解码后的文件名: 元信息}，并给出按时间排序的列表。"""
    by_file = {}
    ordered = []
    for key, value in post_list.items():
        if not re.match(r"^P\d+$", key) or not isinstance(value, dict):
            continue
        post_url = (value.get("postUrl") or "").strip()
        if not post_url:
            continue
        item = {
            "num": int(key[1:]),
            "file": unquote(post_url.split("/")[-1]),
            "url": post_url,
            "title": value.get("postTitle") or "",
            "labels": value.get("labels") or [],
            "date": value.get("createdDate") or "",
        }
        by_file[item["file"]] = item
        ordered.append(item)
    ordered.sort(key=lambda item: item["num"])
    return by_file, ordered


def preconnect_hints():
    return (
        '<link rel="preconnect" href="https://avatars.githubusercontent.com" crossorigin>'
        '<link rel="dns-prefetch" href="https://avatars.githubusercontent.com">'
        '<link rel="dns-prefetch" href="https://github.com">'
    )


def detect_site(docs, config):
    """站点根地址：优先 og:url / config.siteUrl，最后用默认值。"""
    site = (config.get("siteUrl") or "").strip()
    if site:
        return site.rstrip("/")
    index = docs / "index.html"
    if index.exists():
        text, _ = read_source(index)
        found = meta_content(text, "property", "og:url")
        if found:
            return found.rstrip("/")
    return DEFAULT_SITE


COMMENT_TERM_RE = re.compile(r'setAttribute\(\s*"issue-term"\s*,\s*"title"\s*\)')


def fix_comment_term(text):
    """
    评论组件（utterances）默认按 <title> 去仓库里找对应的 Issue，
    而 <title> 带着「 - 五环魔法师」后缀、Issue 标题没有 → 永远找不到，评论就显示 0 条。
    页面的 og:title 正好是干净的标题（和 Issue 标题一致），改成用它来匹配。
    """
    if not COMMENT_TERM_RE.search(text):
        return text, 0
    return COMMENT_TERM_RE.sub('setAttribute("issue-term","og:title")', text), 1


def process_post(path, meta, ctx):
    """文章页：SEO + 结构化数据 + 图片增强。"""
    text, crlf = read_source(path)
    site = ctx["site"]
    canonical = "%s/%s" % (site, meta["url"])
    description = clean_text(meta_content(text, "name", "description")) or ctx["subtitle"]

    start_match = POST_BODY_START.search(text)
    stop_match = POST_BODY_STOP.search(text, start_match.end()) if start_match else None
    body_start = start_match.end() if start_match else -1
    body_stop = stop_match.start() if stop_match else -1

    og_image = ctx["avatar"]
    if body_start > 0 and body_stop > body_start:
        region = text[body_start:body_stop]
        first_img = IMG_RE.search(region)
        if first_img:
            src = re.search(r'\bsrc=["\']([^"\']+)["\']', first_img.group(0), re.I)
            if src:
                og_image = src.group(1)
        region = enhance_images(region)
        text = text[:body_start] + region + text[body_stop:]

    text = set_meta(text, "property", "og:image", og_image)
    text = set_meta(text, "property", "og:site_name", ctx["title"])
    text = set_meta(text, "name", "description", description)
    text = set_meta(text, "property", "og:description", description)
    text = set_meta(text, "name", "twitter:card", "summary_large_image")
    text = set_meta(text, "name", "twitter:title", meta["title"])
    text = set_meta(text, "name", "twitter:description", description)
    text = set_meta(text, "name", "twitter:image", og_image)
    text = set_meta(text, "name", "author", ctx["title"])
    if meta["date"]:
        text = set_meta(text, "property", "article:published_time", iso_datetime(meta["date"], ctx["tz"]))
    text = title_with_site(text, ctx["title"])

    extras = [preconnect_hints()]
    if not has_canonical(text):
        extras.append('<link rel="canonical" href="%s">' % esc_attr(canonical))
    extras.append(jsonld(build_post_jsonld(meta, description, og_image, ctx)))

    index = ctx["order_index"].get(meta["num"])
    if index is not None:
        ordered = ctx["ordered"]
        if index > 0:
            extras.append(
                '<link rel="prev" href="%s/%s">' % (site, ordered[index - 1]["url"])
            )
        if index < len(ordered) - 1:
            extras.append(
                '<link rel="next" href="%s/%s">' % (site, ordered[index + 1]["url"])
            )
    extras.append("".join('<meta property="article:tag" content="%s">' % esc_attr(lb) for lb in meta["labels"]))

    if SEO_MARK not in text:
        text = insert_into_head(text, SEO_MARK + "".join(extras))
    text = move_stray_styles(text)
    text, _ = fix_comment_term(text)
    write_source(path, text, crlf)


def build_post_jsonld(meta, description, image, ctx):
    data = {
        "@context": "https://schema.org",
        "@type": "BlogPosting",
        "headline": meta["title"],
        "url": "%s/%s" % (ctx["site"], meta["url"]),
        "mainEntityOfPage": {"@type": "WebPage", "@id": "%s/%s" % (ctx["site"], meta["url"])},
        "inLanguage": "zh-CN",
        "author": {"@type": "Person", "name": ctx["title"], "url": ctx["site"] + "/"},
        "publisher": {
            "@type": "Organization",
            "name": ctx["title"],
            "logo": {"@type": "ImageObject", "url": ctx["avatar"]},
        },
        "isPartOf": {"@type": "Blog", "name": ctx["title"], "url": ctx["site"] + "/"},
    }
    if description:
        data["description"] = description
    if meta["date"]:
        data["datePublished"] = meta["date"]
        data["dateModified"] = meta["date"]
    if image:
        data["image"] = [image]
    if meta["labels"]:
        data["keywords"] = ",".join(meta["labels"])
    return data


def process_page(path, ctx):
    """列表页 / 单页：SEO + 结构化数据。"""
    name = path.name
    text, crlf = read_source(path)
    site = ctx["site"]
    canonical = "%s/" % site if name == "index.html" else "%s/%s" % (site, quote(name))
    description = clean_text(meta_content(text, "name", "description")) or ctx["subtitle"]

    text = set_meta(text, "property", "og:site_name", ctx["title"])
    text = set_meta(text, "name", "description", description)
    text = set_meta(text, "property", "og:description", description)
    text = set_meta(text, "name", "twitter:card", "summary")
    text = set_meta(text, "name", "twitter:title", ctx["title"])
    text = set_meta(text, "name", "twitter:description", description)
    text = title_with_site(text, ctx["title"])
    text = enhance_body_images(text)

    if name == "index.html":
        data = {
            "@context": "https://schema.org",
            "@type": "Blog",
            "name": ctx["title"],
            "description": description,
            "url": canonical,
            "inLanguage": "zh-CN",
            "image": ctx["avatar"],
            "author": {"@type": "Person", "name": ctx["title"]},
        }
    else:
        data = {
            "@context": "https://schema.org",
            "@type": "WebPage",
            "name": re.sub(r"<[^>]+>", "", re.search(r"<title>(.*?)</title>", text, re.I | re.S).group(1)).strip()
            if re.search(r"<title>(.*?)</title>", text, re.I | re.S)
            else ctx["title"],
            "url": canonical,
            "inLanguage": "zh-CN",
            "isPartOf": {"@type": "Blog", "name": ctx["title"], "url": site + "/"},
        }

    extras = [preconnect_hints()]
    if not has_canonical(text):
        extras.append('<link rel="canonical" href="%s">' % esc_attr(canonical))
    extras.append(jsonld(data))
    if SEO_MARK not in text:
        text = insert_into_head(text, SEO_MARK + "".join(extras))
    text = move_stray_styles(text)
    text, _ = fix_comment_term(text)
    write_source(path, text, crlf)


def is_noindex_page(path, limit=4000):
    """页面 head 里带 robots noindex 的（例如被隐藏的收藏页）不写进 sitemap。"""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return False
    return 'name="robots"' in head and "noindex" in head


def build_sitemap(docs, ctx):
    entries = []

    def add(loc, lastmod=None, changefreq="monthly", priority="0.8"):
        item = ["  <url>", "    <loc>%s</loc>" % esc_xml(loc)]
        if lastmod:
            item.append("    <lastmod>%s</lastmod>" % esc_xml(lastmod))
        item.append("    <changefreq>%s</changefreq>" % changefreq)
        item.append("    <priority>%s</priority>" % priority)
        item.append("  </url>")
        entries.append("\n".join(item))

    add(ctx["site"] + "/", changefreq="daily", priority="1.0")
    for page in sorted(docs.glob("*.html")):
        if page.name in ("index.html", "404.html"):
            continue
        add("%s/%s" % (ctx["site"], quote(page.name)), changefreq="weekly", priority="0.5")
    curated_dir = docs / "curated"
    if curated_dir.is_dir():
        for page in sorted(curated_dir.glob("*.html")):
            if is_noindex_page(page):
                continue
            add("%s/curated/%s" % (ctx["site"], quote(page.name)), changefreq="monthly", priority="0.4")
    reading_dir = docs / "reading"
    if reading_dir.is_dir():
        for page in sorted(reading_dir.glob("*.html")):
            add("%s/reading/%s" % (ctx["site"], quote(page.name)), changefreq="monthly", priority="0.4")
    for item in ctx["ordered"]:
        add("%s/%s" % (ctx["site"], item["url"]), lastmod=item["date"], priority="0.8")

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )
    write_generated(docs / "sitemap.xml", xml)
    return len(entries)


def build_404(docs, ctx):
    html = """<!DOCTYPE html>
<html data-color-mode="light" lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<meta name="robots" content="noindex">
<link href="/primer.css" rel="stylesheet">
<link rel="stylesheet" href="/custom.css">
<link rel="icon" href="%s">
<title>页面不存在 - %s</title>
</head>
<body>
<div id="header"><div class="title-left">
<img src="%s" class="avatar circle" alt="avatar"><a class="blogTitle">%s</a>
</div></div>
<div id="content">
<h1 class="postTitle">404</h1>
<p>这个页面不存在，可能已经被移动或者删除了。</p>
<p><a href="/">← 回到首页</a>　<a href="/tag.html">按标签/关键词浏览全部文章</a></p>
</div>
<div id="footer"><div id="footer1">Copyright © <span id="copyrightYear"></span> <a href="/">%s</a></div></div>
<script>document.getElementById("copyrightYear").innerHTML=new Date().getFullYear();</script>
</body>
</html>
""" % (
        esc_attr(ctx["avatar"]),
        esc_attr(ctx["title"]),
        esc_attr(ctx["avatar"]),
        esc_attr(ctx["title"]),
        esc_attr(ctx["title"]),
    )
    write_generated(docs / "404.html", html)


def sync_static(root, docs):
    count = 0
    static_dir = root / "static"
    if not static_dir.is_dir():
        return count
    for src in sorted(static_dir.iterdir()):
        if not src.is_file() or src.name in ("sitemap.xml", "index.html"):
            continue
        target = docs / src.name
        if src.name in STATIC_ASSETS or not target.exists():
            target.write_bytes(src.read_bytes())
            count += 1
    return count


# 旧文归档（旧文归档 · 知乎/豆瓣/微博）的正文图片仍指向 raw.githubusercontent.com。
# 那个域名在国内经常连不上，而且每张图都要多一次跨域握手；真源其实就在本仓库的
# data/legacy-images/（275 个 webp，19MB）。构建时拷到 docs/legacy-images/，再把
# 页面里的外链换成本站路径。optimize 每轮都会重跑，所以不会被子下一次 Gmeek 覆盖。
LEGACY_IMG_REMOTE = (
    "https://raw.githubusercontent.com/russianqin/russianqin.github.io/main"
    "/data/legacy-images/"
)
LEGACY_IMG_LOCAL = "/legacy-images/"
# og:image / twitter:image / JSON-LD 里的图片地址必须是绝对 URL（社交抓取器和结构化
# 数据解析器不认相对路径），所以统一换成本站的绝对地址，img src 用它也一样能用。


def localize_legacy_images(root, docs, site):
    """旧文图片改本站托管：data/legacy-images → docs/legacy-images，并改写页面外链。"""
    src_dir = root / "data" / "legacy-images"
    if not src_dir.is_dir():
        return 0, 0
    dst_dir = docs / "legacy-images"
    dst_dir.mkdir(exist_ok=True)
    copied = 0
    for item in sorted(src_dir.iterdir()):
        if not item.is_file():
            continue
        target = dst_dir / item.name
        if not target.exists() or target.stat().st_size != item.stat().st_size:
            target.write_bytes(item.read_bytes())
            copied += 1
    target_prefix = site.rstrip("/") + LEGACY_IMG_LOCAL
    rewritten = 0
    for path in sorted(docs.rglob("*.html")):
        text, crlf = read_source(path)
        if LEGACY_IMG_REMOTE not in text:
            continue
        write_source(path, text.replace(LEGACY_IMG_REMOTE, target_prefix), crlf)
        rewritten += 1
    return copied, rewritten


def localize_third_party(docs):
    """把页面里的第三方阻塞资源换成本站副本，省掉跨域 DNS/TLS 的等待时间。"""
    count = 0
    for path in sorted(docs.rglob("*.html")):
        text, crlf = read_source(path)
        updated = text
        for remote, local in THIRD_PARTY_LOCALIZE:
            if remote in updated:
                updated = updated.replace(remote, local)
        if updated != text:
            write_source(path, updated, crlf)
            count += 1
    return count




READING_DIR = "reading"


def prune_stale_posts(docs):
    """删掉"已经不是博文"的残留页：某个 Issue 被改成独立页面、或已经被删掉。"""
    base = load_json(docs.parent / "blogBase.json")
    if not base:
        return []

    def issue_numbers(key):
        numbers = set()
        for item in (base.get(key) or {}).values():
            if not isinstance(item, dict):
                continue
            match = re.search(r"issues/(\d+)", item.get("postSourceUrl") or "")
            if match:
                numbers.add(match.group(1))
        return numbers

    posts = issue_numbers("postListJson")
    singles = issue_numbers("singeListJson")
    removed = []
    post_dir = docs / "post"
    if not post_dir.is_dir():
        return removed
    for page in sorted(post_dir.glob("*.html")):
        text, _ = read_source(page)
        match = re.search(r'github\.com/[^"\s]*?/issues/(\d+)', text)
        if not match:
            continue
        number = match.group(1)
        if number in singles or number not in posts:
            try:
                page.unlink()
                removed.append(page.name)
            except OSError:
                pass
    return removed


def strip_reading_entry(docs):
    """历史版本曾在首页插过「读书卡片 / 一行入口」，这里把它们抹掉：首页只留顶栏图标。"""
    index = docs / "index.html"
    if not index.is_file():
        return 0
    text, crlf = read_source(index)
    updated = re.sub(
        r"\s*<!-- reading-(?:shelf|line):start -->.*?<!-- reading-(?:shelf|line):end -->",
        "",
        text,
        flags=re.S,
    )
    if updated == text:
        return 0
    write_source(index, updated, crlf)
    return 1


# ---------------------------------------------------------------- 分页导航

def pagination_page_list(docs):
    """列出首页的各个分页：[（页码, 文件名）]，第 1 页是 index.html。"""
    pages = [(1, "index.html")]
    for path in sorted(docs.glob("page*.html")):
        match = re.match(r"^page(\d+)\.html$", path.name, re.I)
        if match:
            pages.append((int(match.group(1)), path.name))
    return sorted(pages)


def pagination_numbers(current, total, span=2):
    """页码条上要露出的数字：首尾页 + 当前页前后 span 页，中间用 None 表示省略号。"""
    out = []
    last = 0
    for num in range(1, total + 1):
        if not (num == 1 or num == total or abs(num - current) <= span):
            continue
        if last and num - last > 1:
            out.append(None)
        out.append(num)
        last = num
    return out


def pagination_href(number):
    """第 1 页就是站点根路径，其余是 pageN.html。"""
    return "/" if number == 1 else "/page%d.html" % number


def pagination_html(current, total):
    """生成分页控件的 HTML：页码条 + 上一页/下一页 + 跳转下拉。"""
    parts = ['<nav class="pg-nav" aria-label="分页导航">']

    parts.append('<div class="pg-pages">')
    for num in pagination_numbers(current, total):
        if num is None:
            parts.append('<span class="pg-gap" aria-hidden="true">…</span>')
        elif num == current:
            parts.append(
                '<span class="pg-num is-current" aria-current="page">%d</span>' % num
            )
        else:
            parts.append('<a class="pg-num" href="%s">%d</a>' % (pagination_href(num), num))
    parts.append("</div>")

    parts.append('<div class="pg-controls">')
    if current > 1:
        parts.append('<a class="pg-btn" rel="prev" href="%s">‹ 上一页</a>' % pagination_href(current - 1))
    else:
        parts.append('<span class="pg-btn is-disabled" aria-disabled="true">‹ 上一页</span>')
    parts.append('<span class="pg-status">第 %d / %d 页</span>' % (current, total))
    if current < total:
        parts.append('<a class="pg-btn" rel="next" href="%s">下一页 ›</a>' % pagination_href(current + 1))
    else:
        parts.append('<span class="pg-btn is-disabled" aria-disabled="true">下一页 ›</span>')
    parts.append("</div>")

    options = []
    for num in range(1, total + 1):
        options.append(
            '<option value="%s"%s>%d</option>'
            % (pagination_href(num), " selected" if num == current else "", num)
        )
    parts.append(
        '<label class="pg-jump">跳至<select class="pg-select" aria-label="跳转到指定页" '
        'onchange="if(this.value){location.href=this.value;}">%s</select>页</label>' % "".join(options)
    )

    parts.append("</nav>")
    return "".join(parts)


def rebuild_pagination(docs):
    """把所有分页页面里的「上一页 / 下一页」换成分页导航；已经是新版的跳过。"""
    pages = pagination_page_list(docs)
    if len(pages) < 2:
        return 0, 0
    total = pages[-1][0]
    changed = 0
    for number, name in pages:
        path = docs / name
        if not path.is_file():
            continue
        text, crlf = read_source(path)
        if '<nav class="pg-nav"' in text:
            continue                                   # 已经重建过，幂等
        match = PAGINATION_RE.search(text)
        if not match:
            continue                                   # 找不到原分页块就原样保留，不冒险
        updated = text[:match.start()] + pagination_html(number, total) + text[match.end():]
        write_source(path, updated, crlf)
        changed += 1
    return changed, total


def main():
    root = Path(__file__).resolve().parent.parent
    docs = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else root / "docs"
    if not docs.is_dir():
        log("找不到 docs 目录：%s" % docs)
        return 1

    pruned = prune_stale_posts(docs)
    if pruned:
        log("清理已不再是博文的残留页 %d 个：%s" % (len(pruned), "、".join(pruned[:4])))

    config = load_json(root / "config.json")
    post_list = load_json(docs / "postList.json")
    by_file, ordered = posts_index(post_list)
    site = detect_site(docs, config)

    ctx = {
        "site": site,
        "title": config.get("title") or "Blog",
        "subtitle": config.get("subTitle") or "",
        "avatar": config.get("avatarUrl") or "",
        "tz": timezone_offset(config.get("UTC", 0)),
        "ordered": ordered,
        "order_index": {item["num"]: i for i, item in enumerate(ordered)},
    }

    pages = 0
    for page in sorted(docs.glob("*.html")):
        if page.name == "404.html":
            continue
        try:
            process_page(page, ctx)
            pages += 1
        except Exception as exc:  # noqa: BLE001 - 单页失败不影响整体构建
            log("处理 %s 失败：%s" % (page.name, exc))

    posts = 0
    post_dir = docs / "post"
    for page in sorted(post_dir.glob("*.html")) if post_dir.is_dir() else []:
        meta = by_file.get(page.name)
        if not meta:
            log("postList.json 里没有 %s，跳过" % page.name)
            continue
        try:
            process_post(page, meta, ctx)
            posts += 1
        except Exception as exc:  # noqa: BLE001
            log("处理文章 %s 失败：%s" % (page.name, exc))

    cleaned = strip_reading_entry(docs)
    log("首页入口残留清理：%s" % ("已清理" if cleaned else "无"))

    pager, pager_total = rebuild_pagination(docs)
    log("分页导航：重建 %d 个页面（共 %d 页）" % (pager, pager_total))

    total = build_sitemap(docs, ctx)
    build_404(docs, ctx)
    # Pages 从 main 分支的 /docs 直接发布（2026-12-06 起不再走 artifact），这个模式下
    # GitHub 会跑 Jekyll —— 必须有 .nojekyll 才会原样发布。docs/ 每轮都会被 Gmeek
    # 覆盖，所以这个空文件每次构建都要重新生成。
    (docs / ".nojekyll").write_text("", encoding="utf-8")
    localized = localize_third_party(docs)
    synced = sync_static(root, docs)
    legacy_copied, legacy_pages = localize_legacy_images(root, docs, site)
    if legacy_copied or legacy_pages:
        log("旧文图片本地化：拷入 %d 个文件，改写 %d 个页面" % (legacy_copied, legacy_pages))
    log(
        "完成：%d 个页面、%d 篇文章，sitemap %d 条，静态资源 %d 个，第三方资源本地化 %d 个页面（站点 %s）"
        % (pages, posts, total, synced, localized, site)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
