"""Formatting for Lark Card 2.0 and narrow screens."""

import re

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


def inline(line):
    if re.match(r"^#{1,6}\s+", line):
        title = line.split(maxsplit=1)[-1].strip().strip("*")
        line = f"**{title}**"
    # Do not create Lark mentions, custom controls or local-file links from model text.
    line = re.sub(r"<(?=/?[a-zA-Z])", "&#60;", line)
    line = re.sub(r"!?\[([^\]\n]+)\]\((?!https?://)([^)\n]+)\)", r"\1 (`\2`)", line)
    line = re.sub(
        r"!\[([^\]]*)\]\((https?://[^)]+)\)",
        lambda m: "[" + (m[1] or "图片") + "](" + m[2] + ")",
        line,
    )
    return re.sub(
        r"^(\s*)[-*] \[([xX ])\] ",
        lambda m: m[1] + ("☐ " if m[2] == " " else "☑ "),
        line,
    )


def blocks(text, limit):
    lines = text.expandtabs(4).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        match = FENCE.match(line)
        if match:
            token = match[1]
            lang = re.sub("[^a-zA-Z0-9_+-]", "", match[2])[:20]
            fence = "`" * min(12, max(3, len(token)))
            prefix = fence + lang + "\n"
            suffix = "\n" + fence
            space = max(1, limit - len(prefix) - len(suffix))
            buf = ""
            while i < len(lines):
                row = lines[i]
                i += 1
                if re.fullmatch(
                    re.escape(token[0]) + "{" + str(len(token)) + ",}", row.strip()
                ):
                    break
                if buf and len(buf) + len(row) + 1 > space:
                    yield prefix + buf + suffix
                    buf = ""
                while len(row) > space:
                    yield prefix + row[:space] + suffix
                    row = row[space:]
                buf += ("\n" if buf else "") + row
            yield prefix + buf + suffix
            continue
        if "|" in line and i < len(lines) and RULE.fullmatch(lines[i]):
            header = inline(line) + "\n" + lines[i]
            i += 1
            rows = []
            while i < len(lines) and "|" in lines[i] and not FENCE.match(lines[i]):
                rows.append(inline(lines[i]))
                i += 1
            if len(header) + max(map(len, rows), default=0) + 3 > limit:
                for row in [inline(line), *rows]:
                    for j in range(0, len(row), limit - 10):
                        yield row[j : j + limit - 10]
                continue
            buf = header
            for row in rows:
                if len(buf) + len(row) + 3 > limit:
                    yield "\n" + buf + "\n"
                    buf = header
                buf += "\n" + row
            yield "\n" + buf + "\n"
            continue
        line = inline(line)
        while len(line) > limit:
            cut = max(
                line.rfind(" ", limit // 2, limit), line.rfind("。", limit // 2, limit)
            )
            cut = cut + 1 if cut > 0 else limit
            yield line[:cut]
            line = line[cut:]
        yield line


def pages(text, limit=3200):
    result = []
    buf = ""
    tables = 0
    for block in blocks(text, limit):
        is_table = block.startswith("\n") and "|" in block
        if len(buf) + len(block) + 1 > limit or (is_table and tables >= 4):
            if buf.strip():
                result.append(buf.strip())
            buf = ""
            tables = 0
        tables += int(is_table)
        buf += ("\n" if buf else "") + block
    if buf.strip():
        result.append(buf.strip())
    return result or ["暂无内容"]


def rich_card(title, body, codes, *, markdown=True, groups=(), footer=""):
    body = re.sub(
        r"<(?=/?(?:at|person|link|img|mention|font|text_tag)\b)",
        "&#60;",
        body,
        flags=re.I,
    )

    def line(text, color="default", size="normal"):
        return dict(
            tag="div",
            width="fill",
            text=dict(
                tag="plain_text",
                text_align="left",
                text_color=color,
                text_size=size,
                content=text,
            ),
        )

    elements = [dict(tag="markdown", content=body) if markdown else line(body)]
    if codes:
        elements.append(dict(tag="hr"))
    rows = []
    columns = []
    for label, nonce in codes:
        selected = not groups and label.startswith("✓")
        option = bool(re.match(r"^(?:✓ )?\d+ ", label))
        if title.startswith(("选择窗口截图 ·", "选择画面 ·", "等待我回答 ·")):
            option = label not in ("上一页", "下一页", "刷新列表")
        if title.startswith(("最近会话 ·", "搜索结果 ·", "项目会话 ·", "选择项目 ·")):
            option = label not in (
                "上一页",
                "下一页",
                "工作台",
                "按项目查看",
                "返回项目",
                "新建 Codex",
                "新建 Claude",
            )
            selected = False
        main, _, detail = label.partition("\n")
        color = (
            "grey"
            if not nonce
            else "red"
            if label == "停止任务"
            else "blue"
            if selected or label == "提交所选"
            else "default"
        )
        contents = [line(main, color)]
        if detail:
            contents.append(line(detail, "grey", "notation"))
        button = dict(
            tag="interactive_container",
            width="fill",
            horizontal_align="left",
            has_border=True,
            border_color="blue" if selected else "grey",
            corner_radius="8px",
            padding="6px 10px 6px 10px",
            disabled=not nonce,
            behaviors=[dict(type="callback", value=dict(pilot=nonce))],
            elements=contents,
        )
        column = dict(tag="column", width="weighted", weight=1, elements=[button])
        if groups:
            columns.append(column)
            continue
        if option or not rows or rows[-1][0] or len(rows[-1][1]) >= 2:
            rows.append((option, []))
        rows[-1][1].append(column)
    if groups:
        assert sum(sum(widths) for _, widths in groups) == len(columns)
        offset = 0
        for heading, widths in groups:
            elements.append(
                dict(tag="markdown", content=f"**{heading}**", text_align="left")
            )
            for width in widths:
                row = columns[offset : offset + width]
                if width == 3 and heading == "Agent 切换":
                    for column, weight in zip(row, (5, 3, 2)):
                        column["weight"] = weight
                        column["elements"][0]["padding"] = "6px 4px 6px 4px"
                elements.append(
                    dict(
                        tag="column_set",
                        flex_mode="none",
                        columns=row,
                    )
                )
                offset += width
            elements.append(dict(tag="hr"))
        if footer:
            elements.append(line(footer, "grey", "notation"))
    for _, cols in rows:
        elements.append(dict(tag="column_set", flex_mode="none", columns=cols))
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "green" if "已选择" in title else "blue",
        },
        "body": {"elements": elements},
    }


SAMPLE = """## 界面检查 · 排版示例
**建议** 先核对按钮的点击范围，再检查深色模式。

- **标题** 随系统字号缩放
- **按钮** 选中后显示勾选状态

| 检查项 | 浅色 | 深色 |
| --- | --- | --- |
| 文字对比度 | 通过 | 待调整 |
| 图标边距 | 通过 | 通过 |

**复查步骤**
1. 切换到深色模式
2. 检查 `primary` 按钮

```swift
let spacing = 12
```
> 示例数据，仅用于检查消息显示。"""
