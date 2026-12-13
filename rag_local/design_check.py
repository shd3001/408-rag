#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""去 AI 味验收断言：把「AI 腔调」写成可执行检查，改一次跑一次。

用法： python design_check.py
出口： 全部 PASS 返回 0，否则返回 1
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CSS = ROOT / "web/styles"
HTML = ROOT / "web/index.html"
JS = ROOT / "web/scripts/main.js"

css_all = "\n".join(p.read_text(encoding="utf-8") for p in sorted(CSS.glob("*.css")))
html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def strip_at_blocks(css: str) -> str:
    """剥掉 @media / @keyframes 等嵌套块，剩下的才是平铺规则。"""
    out, i, n = [], 0, len(css)
    while i < n:
        m = re.compile(r"@(media|keyframes|supports|font-face|import)[^{;]*\{").match(css, i)
        if m:
            depth, j = 1, m.end()
            while j < n and depth:
                if css[j] == "{":
                    depth += 1
                elif css[j] == "}":
                    depth -= 1
                j += 1
            i = j
            continue
        out.append(css[i])
        i += 1
    return "".join(out)


# 先去掉注释，否则注释会混进选择器文本导致精确匹配失败
FLAT_CSS = strip_at_blocks(re.sub(r"/\*.*?\*/", "", css_all, flags=re.S))


def rules_of(selector: str):
    """返回到该选择器（精确匹配）块内的声明文本。"""
    blocks = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", FLAT_CSS):
        sel, body = m.group(1), m.group(2)
        if any(part.strip() == selector for part in sel.split(",")):
            blocks.append(body)
    return "\n".join(blocks)


# 1 胶囊圆角（AI 生成 UI 的标志形状）
check("1 无 border-radius: 999px", "999px" not in css_all and "9999px" not in css_all)

# 2 旋转印章已删除
check("2 印章已删除", ".stamp" not in css_all and "rotate(-6.5deg)" not in css_all
      and "本地推理" not in html)

# 3 Q 水印与「待 问」大字已删除
check("3 无装饰水印/大字空态", 'content: "Q"' not in css_all and "待 问" not in html)

# 4 不再有「英文缩写 / 中文」双行微标签
bilingual = re.findall(r"[A-Z]{3,}\s*/\s*[\u4e00-\u9fff]", html + js)
check("4 无双语微标签", not bilingual, f"命中 {bilingual[:3]}")

# 5 圆角取值种类 ≤ 3
radius_vals = set(re.findall(r"border-radius:\s*([^;]+);", css_all))
radius_vals = {v.strip() for v in radius_vals if "var(" not in v}
check("5 border-radius 种类 ≤ 3", len(radius_vals) <= 3, f"{sorted(radius_vals)}")

# 6 提问区不再是"边框+底色+阴影"的卡片
ask = rules_of(".ask")
card_like = ("border: 1px" in ask or "border: 1px solid" in ask) and "background:" in ask
check("6 提问区已去卡片化", not card_like and "border-bottom" in ask)

# 7 正文有首行缩进（印刷感的关键一行）
prose_p = rules_of(".prose p")
check("7 正文首行缩进", "text-indent" in prose_p, prose_p.replace("\n", " ")[:60])

# 8 去掉氛围光晕
body_before = re.search(r"body::before\s*\{([^}]*)\}", css_all)
check("8 body::before 无径向渐变",
      bool(body_before) and "radial-gradient" not in body_before.group(1))

# 9 mono 不用于按钮/标签（只给数字、编号、代码）
mono_leak = []
for sel in (".btn", ".chip", ".chip-refresh", ".rules li", ".rail-hint", ".cite-row"):
    if "font-mono" in rules_of(sel):
        mono_leak.append(sel)
check("9 mono 未用于按钮/标签", not mono_leak, f"{mono_leak}")

# 10 宽字距滥用收敛（≤3 处 0.1em 以上）
wide = re.findall(r"letter-spacing:\s*0\.(?:1|2)\d*em", css_all)
check("10 宽字距 ≤ 3 处", len(wide) <= 3, f"当前 {len(wide)} 处")

# 11 关键技术词已不在页面上（延续"只讲怎么用"的约定）
tech_words = ["向量", "切片", "混合检索", "真公式", "qwen", "检索诊断", "词项"]
hit = [w for w in tech_words if w in html or w in js]
if "score" in re.sub(r"(?s)/\*.*?\*/", "", html):
    hit.append("score")
check("11 页面无技术词", not hit, f"{hit}")

# 12 小标不再用 uppercase + 大写字距
uppercase = re.findall(r"text-transform:\s*uppercase", css_all)
check("12 无 text-transform: uppercase", not uppercase, f"{len(uppercase)} 处")

# ---- 输出 ----
width = max(len(n) for n, _, _ in results)
fails = 0
for name, ok, detail in results:
    flag = "PASS" if ok else "FAIL"
    print(f"[{flag}] {name.ljust(width)}  {detail}")
    if not ok:
        fails += 1
print(f"\n{len(results) - fails}/{len(results)} 项通过")
sys.exit(0 if fails == 0 else 1)
