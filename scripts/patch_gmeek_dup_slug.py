#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patch_gmeek_dup_slug.py —— 同标题的多个 Issue 自动错开文件名

## 问题

Gmeek 的 `createFileName()` 只做「标题 → 拼音 → 过滤非法字符」，**没有查重**：

    def createFileName(self,issue,useLabel=False):
        ...
        fileName=Pinyin().get_pinyin(issue.title)
        fileName=re.sub(r'[<>:/\\|?*"]|[\\0-\\31]', '-', fileName)
        return fileName

标题完全相同的两个 Issue 会得到同一个文件名，于是写进同一个
`docs/post/xxx.html` —— 后渲染的那个覆盖先渲染的那个：

* `postListJson` 里两条记录、`postUrl` 相同 → 首页 / 分页列表 / RSS 各出现两次，
  点进去却是同一页；
* 先渲染的那版正文在站上彻底消失（Issue 里还在）。

2026-12 实测 6 对（同一篇文章的不同平台归档版，不是重复内容）：

    #342 / #520  《圣愚》                     知乎 / 豆瓣
    #332 / #436  《谈谈根据地》               知乎 / 豆瓣
    #343 / #521  《凡客体上陆伯言》           知乎 / 豆瓣
    #295 / #519  《颐》之《中孚》：亚历山大·宋  微博 / 豆瓣
    #183 / #408  《金字塔原则，可以帮助我们…》  微博 / 知乎
    #76  / #77   《网页链接](https…》          微博 / 微博

结果：列表里 550 条、实际只有 544 个页面；6 篇各出现两次、指向同一页。

## 补丁做的事

在 `createFileName()` 末尾（`fileName=re.sub(...)` 之后）注入一行查重调用，
注入的 `_gm_dedupe_name(blog, issue, name, use_label)` 规则：

    **同名（同标题）的一组 Issue 里，编号最小的保留原文件名，其余加 "-编号" 后缀。**

为什么这样定，为什么不出乱子：

* `runAll()` 按 **issue 编号升序** 处理（`_gm_all_open_issues()` 返回
  `[found[n] for n in sorted(found)]`，见 patch_gmeek_issue_paging.py）。
  所以处理某个编号时，`blogBase["postListJson"]` 里已经登记的条目全是**编号更小**
  的；「已登记条目里有人占了同一个文件名」⇔「存在编号更小的同名 Issue」。
* `runOne()`（opened / edited 事件）拿到的是上一次构建留下的 blogBase.json，
  里面同样只有编号更小的条目可能占着原名 —— 两条路径判定结果一致。
* 编号最小的那个永远先到、永远占原名；编号大的永远拿 `-编号`。不依赖遍历顺序，
  反复构建结果稳定，不会今天叫 A 明天叫 B。

注意：`useLabel=True` 的单页（个人页面 / 日日新 / 释略大典 / quest in Moscow）
不做处理 —— 它们本来就是按标签名定文件名，不走标题拼音。

## 失败策略

与 patch_gmeek_plist_order.py 一致：**找不到锚点只告警、不中止构建**。
没打上补丁的后果就是回到今天的样子（6 对同页），站点本身仍可正常发布；
不该为了这个把整条发布链路卡红。

用法（workflow 里，克隆完 Gmeek、打完其他补丁之后）：
    python scripts/patch_gmeek_dup_slug.py /opt/Gmeek/Gmeek.py
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys

MARKER = "# ==== injected by patch_gmeek_dup_slug.py ===="
ANCHOR = "blog=GMEEK(options)"

DEF_RE = re.compile(r"(?m)^(?P<indent>[ \t]*)def createFileName\(self,issue,useLabel=False\):[ \t]*$")
# createFileName 里的那一行 https://... 不涉及，只认 fileName=re.sub(
SUB_RE = re.compile(r"(?m)^(?P<indent>[ \t]*)fileName=(?P<expr>re\.sub\([^\n]*\))[ \t]*$")

_CALL = "{indent}fileName=_gm_dedupe_name(self,issue,fileName,useLabel)"

_HELPER = r'''__MARKER__
def _gm_dedupe_name(blog, issue, name, use_label):
    """同名（同标题）的 Issue 别挤在同一个文件里 —— 编号最小的保留原名，其余加 -编号。

    Gmeek 的 createFileName() 只按「标题拼音」算文件名、不查重：同标题的两篇
    （比如同一篇文章的知乎版和豆瓣版）会写进同一个 docs/post/xxx.html，后写的
    把先写的盖掉，列表里还多出一条指向同一页的重复链接。

    runAll 按编号升序处理（_gm_all_open_issues 返回 sorted），处理较大的编号时，
    postListJson 里已登记的只会是编号更小的条目 —— 所以「已登记的同名文件」
    就等于「存在编号更小的同名 Issue」。runOne 读的是上次的 blogBase.json，
    判定结果相同。编号最小的先到先得，结果与遍历顺序无关。
    """
    if use_label:
        return name                      # 单页按标签名命名，不参与查重
    target = name + ".html"
    try:
        mine = int(issue.number)
        items = list((blog.blogBase.get("postListJson") or {}).items())
    except Exception:                    # noqa: BLE001 - 任何异常都退回原行为
        return name
    for key, item in items:
        if not isinstance(item, dict):
            continue
        num = key[1:] if key[:1] == "P" else ""
        if not num.isdigit() or int(num) >= mine:
            continue                     # 只跟编号更小的比（先登记的）
        html_dir = item.get("htmlDir") or ""
        fname = re.split(r"[\\/]", html_dir)[-1] if html_dir else ""
        if fname == target or (not fname and item.get("postTitle") == issue.title):
            return "%s-%d" % (name, mine)
    return name


'''


def patch(path: pathlib.Path) -> int:
    source = path.read_text(encoding="utf-8")

    if MARKER in source:
        print("[patch-dup] 已注入过，跳过：%s" % path)
        return 0

    definition = DEF_RE.search(source)
    if not definition:
        print("[patch-dup] ⚠️ 找不到 createFileName，跳过注入（Gmeek 上游可能改版，构建继续）")
        return 0

    # 只在 createFileName 这一段里找 fileName=re.sub(...)
    tail = source[definition.end():]
    stop = re.search(r"(?m)^    def |^####", tail)
    region = tail[: stop.start()] if stop else tail
    match = SUB_RE.search(region)
    if not match:
        print("[patch-dup] ⚠️ createFileName 里找不到 fileName=re.sub(...)，跳过注入（构建继续）")
        return 0

    start = definition.end() + match.end()
    call = "\n" + _CALL.format(indent=match.group("indent"))
    patched = source[:start] + call + source[start:]

    if ANCHOR not in patched:
        print("[patch-dup] ⚠️ 找不到注入锚点 %r，跳过" % ANCHOR)
        return 0
    patched = patched.replace(ANCHOR, _HELPER.replace("__MARKER__", MARKER) + ANCHOR, 1)

    path.write_text(patched, encoding="utf-8")
    print("[patch-dup] 已注入：同标题 Issue 按编号自动错开文件名")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="给 Gmeek 加同标题 Issue 文件名查重")
    parser.add_argument("gmeek_py", nargs="?", default="/opt/Gmeek/Gmeek.py")
    args = parser.parse_args()
    path = pathlib.Path(args.gmeek_py)
    if not path.is_file():
        print("[patch-dup] ⚠️ 找不到 %s，跳过" % path)
        return 0
    return patch(path)


if __name__ == "__main__":
    sys.exit(main())
