#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""408 语料转 RAG 切片：按章节/知识点切分，标题随正文，表格与公式不拆，输出 JSONL。"""

import json
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
OUT_DIR = Path(__file__).resolve().parent
OUT_DIR.mkdir(parents=True, exist_ok=True)

MIN_CHARS = 620      # 低于此值继续累积
MAX_CHARS = 1150     # 超过此值必须先收口
HARD_MAX = 1500      # 单块超过此值，按空行硬切

SUBJ_CODE = {
    "数据结构": "DS",
    "计算机组成原理": "CO",
    "操作系统": "OS",
    "计算机网络": "NW",
    "通用": "GN",
}

TOPIC_RULES = [
    ("code", ["代码", "算法设计", "伪代码", "C/C++", "递归", "指针", "结构体", "Partition", "非递归"]),
    ("calculation", [
        "计算", "公式", "命中率", "加速比", "吞吐率", "地址变换", "地址划分", "缺页",
        "ASL", "复杂度", "带宽", "校验", "置换", "调度", "子网", "滑动窗口", "WPL",
        "CPI", "MIPS", "有效访问时间", "周转时间", "偏移",
    ]),
    ("strategy", ["复习", "阶段", "精力", "顺序", "前置课", "时间分配", "跨考"]),
]

TAG_WORDS = ["高频", "重点", "难点", "易错"]


def detect_topic(text: str, doc_type: str) -> str:
    if doc_type == "syllabus":
        return "scope"
    if doc_type == "strategy":
        return "strategy"
    best, best_hits = "concept", 2  # 至少命中 3 个关键词才算计算/代码类
    for name, words in TOPIC_RULES:
        if name == "strategy":
            continue
        hits = sum(1 for w in words if w in text)
        if hits > best_hits:
            best, best_hits = name, hits
    return best


def detect_tags(text: str):
    return [t for t in TAG_WORDS if t in text]


def strip_file_header(text: str) -> str:
    idx = text.find("\n## ")
    return text[idx + 1:] if idx != -1 else text


def parse_blocks(text: str):
    """按标题切块，记录 h2/h3/h4；代码围栏内的 # 不当作标题。"""
    blocks = []
    cur = {"h2": "", "h3": "", "h4": "", "lines": []}
    started = False
    in_fence = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        heading = None
        if not in_fence:
            m = re.match(r"^(#{2,4})\s+(.*)$", line)
            if m:
                heading = (len(m.group(1)), m.group(2).strip())
        if heading:
            if started and "\n".join(cur["lines"]).strip():
                blocks.append(cur)
            level, title = heading
            cur = {"h2": cur["h2"], "h3": cur["h3"], "h4": cur["h4"], "lines": [], "title_level": level}
            if level == 2:
                cur.update({"h2": title, "h3": "", "h4": ""})
            elif level == 3:
                cur.update({"h3": title, "h4": ""})
            else:
                cur.update({"h4": title})
            started = True
            continue
        cur["lines"].append(line)
    if "\n".join(cur["lines"]).strip():
        blocks.append(cur)
    return blocks


def block_body(block) -> str:
    return "\n".join(block["lines"]).strip()


def block_heading(block) -> str:
    return block["h4"] or block["h3"] or block["h2"]


def render(blocks) -> str:
    parts = []
    for b in blocks:
        h = block_heading(b)
        body = block_body(b)
        parts.append(f"### {h}\n{body}" if h else body)
    return "\n\n".join(parts).strip()


def split_long_block(block, max_chars):
    lines = block["lines"]
    parts, buf, size = [], [], 0
    in_fence = False
    for line in lines:
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
        is_table = s.startswith("|")
        buf.append(line)
        size += len(line) + 1
        if size >= max_chars and not in_fence and not is_table and s == "":
            parts.append(buf)
            buf, size = [], 0
    if "\n".join(buf).strip():
        parts.append(buf)
    return parts


def build_groups(blocks):
    """按 MIN/MAX 打包；优先在小节（H3/H4）边界收口。"""
    groups = []
    cur, cur_size = [], 0

    def flush():
        nonlocal cur, cur_size
        if cur:
            groups.append(list(cur))
            cur, cur_size = [], 0

    for b in blocks:
        body_len = len(block_body(b)) + len(block_heading(b)) + 10

        if body_len > HARD_MAX:               # 超大块：先收口，再硬切
            flush()
            for part in split_long_block(b, MAX_CHARS):
                pseudo = dict(b)
                pseudo["lines"] = part
                groups.append([pseudo])
            continue

        if cur:
            boundary = b["h2"] != cur[-1]["h2"] or b["h3"] != cur[-1]["h3"] or b["h4"] != cur[-1]["h4"]
            if cur_size >= MIN_CHARS and boundary:   # 已达下限且换小节 → 收口
                flush()
            elif cur_size + body_len > MAX_CHARS:    # 再加就超上限 → 收口
                flush()

        cur.append(b)
        cur_size += body_len
    flush()
    return groups


def main():
    manifest = json.loads((BASE / "manifest.json").read_text(encoding="utf-8"))
    doc_meta = {d["file"]: d for d in manifest["documents"]}

    records = []
    counters = {}
    for path in sorted(BASE.glob("*.md")):
        if path.name.startswith("00-"):
            continue
        meta = doc_meta.get(path.name, {})
        subject = meta.get("subject", "通用")
        code = SUBJ_CODE.get(subject, "GN")
        doc_type = meta.get("type", "exam_points")
        source_url = meta.get("source_url") or "；".join(meta.get("source_urls", []))

        blocks = parse_blocks(strip_file_header(path.read_text(encoding="utf-8")))
        for group in build_groups(blocks):
            body = render(group)
            if not body:
                continue
            h2 = group[0]["h2"] or "总览"
            h2_all = []
            for b in group:
                if b["h2"] and b["h2"] not in h2_all:
                    h2_all.append(b["h2"])
            h3s = [b["h3"] for b in group if b["h3"]]
            h4s = [b["h4"] for b in group if b["h4"]]
            kp = (h4s or h3s or [h2])[0]

            header_bits = [subject]
            if len(h2_all) > 1:                    # 跨章切片：把涉及的章节都写进 header
                header_bits.append(" / ".join(h2_all))
            else:
                header_bits.append(h2)
                if h3s:
                    header_bits.append(h3s[0])
            text = "【" + " · ".join(x for x in header_bits if x) + "】\n" + body

            counters[code] = counters.get(code, 0) + 1
            records.append({
                "chunk_id": f"{code}-{counters[code]:04d}",
                "subject": subject,
                "doc_type": doc_type,
                "chapter": h2,
                "chapters": h2_all,
                "section": h3s[0] if h3s else "",
                "sections": h3s,
                "knowledge_point": kp,
                "topic_type": detect_topic(body, doc_type),
                "tags": sorted(set(detect_tags(body))),
                "text": text,
                "char_len": len(text),
                "est_tokens": int(len(text) / 1.45),
                "source_file": path.name,
                "source_url": source_url,
                "source_title": meta.get("source_title", ""),
                "source_date": "2026-12-10",
                "license": "public-exam-points-personal-study",
                "corpus_version": "408-knowledge-2026-12-10",
            })

    with (OUT_DIR / "chunks.jsonl").open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (OUT_DIR / "chunks.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    by_subject, by_type, by_topic = {}, {}, {}
    for r in records:
        by_subject[r["subject"]] = by_subject.get(r["subject"], 0) + 1
        by_type[r["doc_type"]] = by_type.get(r["doc_type"], 0) + 1
        by_topic[r["topic_type"]] = by_topic.get(r["topic_type"], 0) + 1
    lens = sorted(r["char_len"] for r in records)
    stats = {
        "chunk_total": len(records),
        "total_chars": sum(r["char_len"] for r in records),
        "total_est_tokens": sum(r["est_tokens"] for r in records),
        "char_min": lens[0] if lens else 0,
        "char_median": lens[len(lens) // 2] if lens else 0,
        "char_max": lens[-1] if lens else 0,
        "over_max": sum(1 for r in records if r["char_len"] > MAX_CHARS),
        "under_300": sum(1 for r in records if r["char_len"] < 300),
        "by_subject": by_subject,
        "by_doc_type": by_type,
        "by_topic_type": by_topic,
    }
    (OUT_DIR / "chunk-stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
