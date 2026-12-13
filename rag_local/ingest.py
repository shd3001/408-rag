#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
408 资料一键入库：PDF / DOCX / TXT / MD → 切片 → 重建索引。全程本机，不上传任何服务器。

用法：
    python ingest.py "C:/Users/me/讲义.pdf"                 # 单个文件
    python ingest.py "C:/Users/me/408资料"                  # 整个目录（递归）
    python ingest.py "x.pdf" --subject 数据结构              # 手动指定科目
    python ingest.py "x.pdf" --dry-run                      # 只看解析结果，不写文件、不重建
    python ingest.py "x.pdf" --no-build                     # 只写 md + manifest，稍后手动重建

依赖：pypdf（仅 PDF 需要）；DOCX 用标准库 zipfile+xml 解析，TXT/MD 直接读。
"""

import argparse
import json
import re
import subprocess
import sys
import time
import unicodedata
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

sys.stdout.reconfigure(encoding="utf-8")

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parent / "scrape/408"          # md 落地目录
RAG_DIR = CORPUS / "rag"                      # build_chunks.py 所在
MANIFEST = CORPUS / "manifest.json"
SUPPORTED = {".pdf", ".docx", ".txt", ".md", ".markdown"}

SUBJECTS = ["数据结构", "计算机组成原理", "操作系统", "计算机网络"]
SUBJECT_HINT = {
    "数据结构": ["二叉树", "链表", "栈", "队列", "哈夫曼", "并查集", "邻接", "排序", "查找", "KMP",
              "binary tree", "linked list", "heap", "hash table", "traversal"],
    "计算机组成原理": ["cache", "流水线", "主存", "补码", "浮点", "指令", "寻址", "总线", "alu",
                 "pipeline", "floating point", "instruction", "memory hierarchy"],
    "操作系统": ["进程", "线程", "信号量", "死锁", "页表", "缺页", "inode", "调度", "临界区",
              "process", "thread", "scheduling", "deadlock", "page table", "semaphore"],
    "计算机网络": ["tcp", "udp", "子网", "路由", "csma", "握手", "拥塞", "dns", "http", "crc",
               "subnet", "routing", "congestion", "handshake", "ethernet"],
}
PII_PAT = {
    "手机号": r"1[3-9]\d{9}",
    "身份证": r"\d{17}[\dXx]",
    "邮箱": r"[\w.+-]+@[\w-]+\.[\w.]+",
}


# ---------------- 文本抽取 ----------------
def extract_pdf(path: Path):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise RuntimeError("缺少 pypdf：先执行  python -m pip install pypdf")
    reader = PdfReader(str(path))
    pages = [(p.extract_text() or "") for p in reader.pages]
    return pages, "pypdf"


def extract_docx(path: Path):
    """标准库解析：word/document.xml 里所有 w:t 按段落聚合，表格一并纳入。"""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml")
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    root = ET.fromstring(xml)
    lines = []
    for p in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
        texts = [t.text or "" for t in p.findall(".//w:t", ns)]
        line = "".join(texts).strip()
        if line:
            lines.append(line)
    text = "\n".join(lines)
    return [text], "zipfile+xml"


def extract_text_file(path: Path):
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return [raw.decode(enc)], enc
        except UnicodeDecodeError:
            continue
    return [raw.decode("utf-8", errors="ignore")], "utf-8(忽略错误)"


def extract(path: Path):
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext in (".txt", ".md", ".markdown"):
        return extract_text_file(path)
    raise ValueError(f"不支持的类型：{ext}")


# ---------------- 清洗 ----------------
PAGE_NO = re.compile(r"^\s*[-—–\s]*\d{1,4}[-—–\s]*$")
HEAD_PAT = re.compile(
    r"^(第[一二三四五六七八九十百零]+[章节讲部分]"
    r"|[一二三四五六七八九十]+[、.]"
    r"|\d+(\.\d+){0,2}[、.]\s*\S"
    r"|【[^】]{2,20}】)"
)
SENT_PUNCT = "。，,；;！？!?"


def is_heading(line: str) -> bool:
    """短、无句内标点、匹配编号样式，才算标题（避免把编号句子当标题）。"""
    t = line.strip()
    if len(t) > 28 or not HEAD_PAT.match(t):
        return False
    if any(c in t for c in SENT_PUNCT):
        return False
    return True
SENT_END = "。！？；：.!?;:）)】」』"


def clean_pages(pages):
    """去页眉页脚重复行、页码、断行，返回整段文本。"""
    pages = [[l.rstrip() for l in p.splitlines()] for p in pages]

    # 页眉页脚：出现在 >=60% 页面的短行（<=30 字）
    if len(pages) >= 3:
        freq = {}
        for p in pages:
            for l in set(p[:3] + p[-3:]):
                s = l.strip()
                if 0 < len(s) <= 30:
                    freq[s] = freq.get(s, 0) + 1
        junk = {s for s, c in freq.items() if c >= max(3, int(len(pages) * 0.6))}
        pages = [[l for l in p if l.strip() not in junk] for p in pages]

    out = []
    for p in pages:
        for line in p:
            s = line.strip()
            if not s or PAGE_NO.match(s):
                continue
            out.append(s)

    # 合并被硬换行切断的句子：上一行不以句末标点结尾，且不是标题
    merged = []
    for s in out:
        prev = merged[-1] if merged else ""
        can_join = (
            bool(merged)
            and not is_heading(s) and not is_heading(prev)
            and prev[-1] not in SENT_END and not prev.endswith("：")
            and len(prev) > 12
            and not s.startswith(("|", "-", "•", "·"))
            and not re.match(r"^(第[一二三四五六七八九十]+[章节]|[一二三四五六七八九十]+、)", s)
        )
        if can_join:
            joiner = " " if (prev[-1].isascii() and s[:1].isascii()) else ""
            merged[-1] = prev + joiner + s
        else:
            merged.append(s)
    text = "\n".join(merged)
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[ \t\u3000]{2,}", "  ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def structure_markdown(text, title):
    """识别章节 → 提升为 ## / ###，让切片能带上有意义的 knowledge_point。"""
    lines = text.splitlines()
    heads = [l for l in lines if is_heading(l)]
    use_heads = len(heads) >= 3            # 少于 3 个标题就当作无结构文档

    md = [f"## {title}"]
    for l in lines:
        if use_heads and is_heading(l):
            md.append(f"\n### {l.strip()}")
        else:
            md.append(l)
    return "\n".join(md), use_heads, len(heads)


def guess_subject(text, filename):
    probe = (filename + " " + text[:3000]).lower()
    scores = {s: sum(1 for k in ks if k.lower() in probe) for s, ks in SUBJECT_HINT.items()}
    best = max(scores, key=scores.get)
    return (best if scores[best] >= 2 else None), scores


def scan_pii(text):
    hits = {}
    for name, pat in PII_PAT.items():
        n = len(re.findall(pat, text))
        if n:
            hits[name] = n
    return hits


# ---------------- 落盘与入库 ----------------
def slugify(name: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", name).strip("-")
    return s or "upload"


def write_md(md_body, subject, src: Path, stats):
    name = slugify(src.stem)
    out = CORPUS / f"10-上传-{name}.md"
    header = (
        f"# {src.stem}（用户上传）\n\n"
        "| 项 | 内容 |\n|---|---|\n"
        f"| 科目 | {subject} |\n"
        "| 类型 | `upload`（用户上传资料） |\n"
        f"| 来源 | `{src}` |\n"
        f"| 解析方式 | {stats['method']} |\n"
        f"| 抓取状态 | 成功（{stats['pages']} 页 / {stats['chars']} 字） |\n"
        f"| 入库时间 | {time.strftime('%Y-%m-%d %H:%M')} |\n"
    )
    out.write_text(header + "\n" + md_body, encoding="utf-8")
    return out


def update_manifest(out_md: Path, subject, src: Path, stats):
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    docs = data.get("documents", [])
    entry = {
        "file": out_md.name,
        "subject": subject,
        "type": "upload",
        "chars": stats["chars"],
        "source_url": "local-upload",
        "source_title": f"用户上传：{src.name}",
        "fetch_method": stats["method"],
        "status": "success",
        "uploaded_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    docs = [d for d in docs if d.get("file") != out_md.name] + [entry]
    data["documents"] = docs
    data["total_files"] = len(docs)
    MANIFEST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(docs)


def rebuild():
    """先重切分片，再重建向量（只算新增片，旧的走缓存）。"""
    print("\n→ 重切分片（build_chunks.py）…")
    r1 = subprocess.run([sys.executable, "build_chunks.py"], cwd=str(RAG_DIR),
                        capture_output=True, text=True, encoding="utf-8")
    if r1.returncode:
        print(r1.stdout[-800:] + r1.stderr[-800:])
        return False, "切片失败"
    print("  " + (r1.stdout.strip().splitlines() or ["完成"])[-1])

    print("→ 重建向量（rag.py build）…")
    r2 = subprocess.run([sys.executable, "rag.py", "build"], cwd=str(HERE),
                        capture_output=True, text=True, encoding="utf-8")
    if r2.returncode:
        print(r2.stdout[-800:] + r2.stderr[-800:])
        return False, "向量化失败"
    tail = [l for l in r2.stdout.strip().splitlines() if l.strip()]
    for line in tail[-6:]:
        print("  " + line)
    return True, "ok"


# ---------------- 主流程 ----------------
def process(path: Path, args):
    ext = path.suffix.lower()
    if ext not in SUPPORTED:
        print(f"[跳过] {path.name}：不支持的格式（支持 PDF/DOCX/TXT/MD）")
        return None

    t0 = time.time()
    pages, method = extract(path)
    text = clean_pages(pages)
    chars = len(text)

    if chars < 200:
        print(f"[警告] {path.name}：只提取到 {chars} 字，可能是扫描件/加密 PDF/空文档，建议先转成可复制文字的版本")
        if not args.force:
            print("       已跳过（确认要入库可加 --force）")
            return None

    per_page = chars / max(1, len(pages))
    if ext == ".pdf" and per_page < 80:
        print(f"[提示] {path.name}：平均每页仅 {per_page:.0f} 字，很可能是扫描版，识别质量会差")

    subject, scores = guess_subject(text, path.name)
    if args.subject:
        subject = args.subject
    elif not subject:
        subject = "通用"
        print(f"[提示] {path.name}：科目识别不出（四科关键词命中都 <2），已归入「通用」；"
              f"可用 --subject 指定。命中情况：{scores}")

    md_body, has_heads, n_heads = structure_markdown(text, path.stem)
    est_chunks = max(1, round(len(md_body) / 900))
    stats = {"method": method, "pages": len(pages), "chars": chars}

    print(f"\n=== {path.name} ===")
    print(f"  解析  {method}｜{len(pages)} 页｜{chars} 字｜{time.time()-t0:.1f}s")
    print(f"  结构  {'识别到 %d 个标题' % n_heads if has_heads else '未发现章节标题，按段落切'}")
    print(f"  科目  {subject}｜预计切成约 {est_chunks} 片")

    pii = scan_pii(text)
    if pii:
        print(f"  ⚠ 检出疑似个人信息 {pii} —— 入库前建议先脱敏（人名/手机号/证件号/机构名）")

    if args.dry_run:
        print("\n  —— 清洗后预览（前 600 字）——")
        print("  " + md_body[:600].replace("\n", "\n  "))
        print("\n  [dry-run] 未写入任何文件")
        return stats

    out = write_md(md_body, subject, path, stats)
    n_docs = update_manifest(out, subject, path, stats)
    print(f"  写入  {out.name}｜manifest 现有 {n_docs} 篇")
    return stats


def main():
    ap = argparse.ArgumentParser(description="408 资料一键入库")
    ap.add_argument("target", help="文件或目录路径")
    ap.add_argument("--subject", choices=SUBJECTS, help="强制指定科目")
    ap.add_argument("--dry-run", action="store_true", help="只解析预览，不写文件、不重建")
    ap.add_argument("--no-build", action="store_true", help="只写 md 与 manifest，不重建索引")
    ap.add_argument("--force", action="store_true", help="文本过少也强制入库")
    args = ap.parse_args()

    target = Path(args.target)
    if not target.exists():
        sys.exit(f"路径不存在：{target}")

    files = [target] if target.is_file() else sorted(
        p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED)
    if not files:
        sys.exit("没有找到可处理的文件（PDF/DOCX/TXT/MD）")

    print(f"待处理 {len(files)} 个文件")
    done = 0
    for f in files:
        if process(f, args):
            done += 1

    if done and not args.dry_run and not args.no_build:
        ok, msg = rebuild()
        print(f"\n{'✅ 入库完成' if ok else '⚠ 入库未完成'}：{done} 个文件，{msg}")
        if ok:
            print("直接提问试试：  python rag.py ask \"你刚上传的资料里的某个概念\"")
    elif args.dry_run:
        print(f"\n[dry-run] 共解析 {done} 个文件，未改动知识库")
    elif done:
        print(f"\n已写入 {done} 个文件；重建索引请执行： python rag.py build")


if __name__ == "__main__":
    main()
