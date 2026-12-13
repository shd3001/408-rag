#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
408 RAG 本地知识库（零第三方依赖，只用 Python 标准库 + 本机 Ollama）

用法：
    python rag.py build                 建索引（向量 + 关键词），首次较慢
    python rag.py search "问题"         只检索，不调用大模型（用于验收检索质量）
    python rag.py ask "问题"            检索 + 本地模型生成答案
    python rag.py ask --model light "…" 指定模型档位：fast / light / vision
    python rag.py stats                 查看知识库与本地模型状态

全部推理都在本机完成，不调用任何云端接口。

前置：
    1) Ollama 已运行：curl http://localhost:11434/api/tags
    2) 已拉 embedding 模型：ollama pull bge-m3
    3) 已拉对话模型（本机已有 qwen3-vl:8b 可直接用）
"""

import hashlib
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

# ---------------- 配置 ----------------
OLLAMA = "http://localhost:11434"
EMBED_MODEL = "bge-m3"                 # 中文召回首选；轻量替换：nomic-embed-text
MODEL_FAST = "qwen2.5:7b"      # 主模型：概念答疑 + 常规推导（非思维链，8GB 可全量进显存）
MODEL_LIGHT = "qwen2.5:3b"     # 轻量档：摘要/分类/长文预处理（未安装时自动回退 fast）
MODEL_VISION = "qwen3-vl:8b"   # 可选：看图/截图；思维链模型，明知首字慢、易空答，非必要不用
MODEL_ALIAS = {"fast": MODEL_FAST, "light": MODEL_LIGHT, "vision": MODEL_VISION}
MODEL_PARAMS = {
    MODEL_FAST: {"num_ctx": 8192, "num_predict": 1400},
    MODEL_LIGHT: {"num_ctx": 4096, "num_predict": 800},
    MODEL_VISION: {"num_ctx": 4096, "num_predict": 2400},
}
CHUNKS = Path(__file__).resolve().parent.parent / "scrape/408/rag/chunks.jsonl"
STORE = Path(__file__).resolve().parent / "store"
TOP_K = 3                              # 低配默认 3 片；算力充足可调 5
W_VEC, W_KW = 0.65, 0.35               # 向量分与关键词分权重
CTX_CHARS = 5000                       # 送模型的资料总字数上限（低配控上下文）

# ---------------- 工具 ----------------
def post(url, payload, timeout=180):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


THINK_STAT = {"chunks": 0, "reason": ""}


def post_stream(url, payload, timeout=300):
    """流式返回正文；思维链片段单独计数，不混进答案。"""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    THINK_STAT.update({"chunks": 0, "reason": ""})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for line in r:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                continue
            msg = obj.get("message", {})
            if msg.get("thinking"):
                THINK_STAT["chunks"] += 1
            piece = msg.get("content", "")
            if piece:
                yield piece
            if obj.get("done"):
                THINK_STAT["reason"] = obj.get("done_reason", "")
                break


def embed(texts):
    """优先用 /api/embed（批处理）；失败回退 /api/embeddings（单条）。"""
    try:
        out = post(f"{OLLAMA}/api/embed", {"model": EMBED_MODEL, "input": texts})
        if "embeddings" in out:
            return out["embeddings"]
    except urllib.error.HTTPError as e:
        if e.code not in (404, 400):
            raise
    vecs = []
    for t in texts:
        out = post(f"{OLLAMA}/api/embeddings", {"model": EMBED_MODEL, "prompt": t})
        vecs.append(out["embedding"])
    return vecs


LATIN = re.compile(r"[a-z0-9_+#\.]{2,}")
CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = {"怎么", "什么", "为什", "么算", "如何", "哪些", "是否", "可以", "这个", "那个",
        "我们", "一下", "请问", "能否", "的区", "有什", "么区", "为什", "么要"}


def tokenize(text):
    text = text.lower()
    toks = LATIN.findall(text)
    han = "".join(CJK.findall(text))
    toks += [han[i:i + 2] for i in range(len(han) - 1) if han[i:i + 2] not in STOP]
    return toks


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


SUBJECT_HINTS = {
    "数据结构": ["二叉树", "链表", "栈", "队列", "邻接", "哈夫曼", "并查集", "散列", "哈希",
              "kmp", "排序", "查找", "复杂度", "prim", "kruskal", "dijkstra", "b+树"],
    "计算机组成原理": ["cache", "流水线", "主存", "寻址", "指令", "cpi", "mips", "补码",
                 "浮点", "ieee754", "总线", "alu", "数据通路", "相联", "存储器"],
    "操作系统": ["进程", "线程", "信号量", "pv", "临界区", "死锁", "银行家", "页表", "缺页",
             "页面置换", "inode", "文件系统", "磁盘调度", "系统调用", "用户态"],
    "计算机网络": ["tcp", "udp", "子网", "路由", "csma", "拥塞", "握手", "dns", "http",
               "arp", "crc", "以太网", "滑动窗口", "cidr", "奈奎斯特", "香农"],
}


def detect_subject(q):
    ql = q.lower()
    scores = {s: sum(1 for k in ks if k in ql) for s, ks in SUBJECT_HINTS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] >= 1 else None


SCOPE_INTENT = ["考不考", "范围", "大纲", "考纲", "分值", "多少分", "考什么", "考哪些", "重点吗"]
STRATEGY_INTENT = ["复习", "先学", "顺序", "精力", "时间分配", "计划", "怎么安排", "跨考"]


def doc_weight(query):
    """按提问意图给文档类型加权：问范围→考纲优先；问解法→考点优先；问复习→策略优先。"""
    q = query.lower()
    w = {"upload": 1.18, "exam_points": 1.10, "syllabus": 0.90, "strategy": 0.85}
    if any(k in q for k in SCOPE_INTENT):
        w["syllabus"] = 1.25
        w["exam_points"] = 0.85
    if any(k in q for k in STRATEGY_INTENT):
        w["strategy"] = 1.25
    return w


# ---------------- 建库 ----------------
def cmd_build():
    if not CHUNKS.exists():
        sys.exit(f"找不到语料：{CHUNKS}")
    records = [json.loads(l) for l in CHUNKS.open(encoding="utf-8") if l.strip()]
    STORE.mkdir(exist_ok=True)
    print(f"语料 {len(records)} 片，约 {sum(r['char_len'] for r in records)} 字")

    # 1) 关键词索引（永远可用）
    df = {}
    docs = []
    for r in records:
        tf = {}
        toks = tokenize(r["text"])
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        for t in tf:
            df[t] = df.get(t, 0) + 1
        docs.append({"chunk_id": r["chunk_id"], "len": len(toks), "tf": tf})
    avg_len = sum(d["len"] for d in docs) / len(docs)
    (STORE / "bm25.json").write_text(
        json.dumps({"docs": docs, "df": df, "avg_len": avg_len, "n": len(docs)}, ensure_ascii=False),
        encoding="utf-8")
    print(f"关键词索引完成：{len(df)} 个词项")

    # 2) 向量索引（需要 embedding 模型）
    cache_file = STORE / "vectors.json"
    cache = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    vectors, todo, todo_idx = {}, [], []
    for i, r in enumerate(records):
        key = f"{r['chunk_id']}:{EMBED_MODEL}:{hashlib.md5(r['text'].encode()).hexdigest()[:8]}"
        if key in cache:
            vectors[r["chunk_id"]] = cache[key]
        else:
            todo.append(r["text"])
            todo_idx.append((r["chunk_id"], key))

    if todo:
        print(f"需要向量化 {len(todo)} 片（首次约 1–3 分钟）…")
        t0 = time.time()
        try:
            for start in range(0, len(todo), 8):
                batch = todo[start:start + 8]
                vecs = embed(batch)
                for (cid, key), v in zip(todo_idx[start:start + 8], vecs):
                    vectors[cid] = v
                    cache[key] = v
                print(f"  {min(start + 8, len(todo))}/{len(todo)}", end="\r")
            print(f"\n向量化完成，耗时 {time.time() - t0:.1f}s")
        except urllib.error.HTTPError as e:
            print(f"\n[失败] embedding 模型不可用（HTTP {e.code}）。先执行：ollama pull {EMBED_MODEL}")
            print("关键词索引已建好，仍可用 search 模式；补齐模型后重跑 build 即可。")
        cache_file.write_text(json.dumps(cache), encoding="utf-8")

    (STORE / "vectors.json").write_text(json.dumps(vectors), encoding="utf-8")
    print(f"向量库：{len(vectors)}/{len(records)} 片")
    cmd_stats()


def load_store():
    bm = json.loads((STORE / "bm25.json").read_text(encoding="utf-8"))
    vec_file = STORE / "vectors.json"
    vecs = json.loads(vec_file.read_text(encoding="utf-8")) if vec_file.exists() else {}
    records = {json.loads(l)["chunk_id"]: json.loads(l)
               for l in CHUNKS.open(encoding="utf-8") if l.strip()}
    return bm, vecs, records


def bm25_scores(query, bm, k1=1.2, b=0.75):
    q_toks = tokenize(query)
    n, avg = bm["n"], bm["avg_len"]
    out = {}
    for d in bm["docs"]:
        s = 0.0
        for t in q_toks:
            if t not in d["tf"]:
                continue
            dfi = bm["df"].get(t, 0)
            idf = math.log(1 + (n - dfi + 0.5) / (dfi + 0.5))
            tf = d["tf"][t]
            s += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * d["len"] / avg))
        if s:
            out[d["chunk_id"]] = s
    return out


def cmd_search(query, k=TOP_K, show=True):
    bm, vecs, records = load_store()
    kw = bm25_scores(query, bm)
    kw_max = max(kw.values()) if kw else 1.0

    qv = None
    if vecs:
        try:
            qv = embed([query])[0]
        except Exception as e:
            print(f"[提示] 向量检索不可用（{type(e).__name__}），仅用关键词。")

    subj = detect_subject(query)
    dw = doc_weight(query)
    q_terms = set(tokenize(query)) - STOP          # 查询词，用于算覆盖率
    tf_by_id = {d["chunk_id"]: d["tf"] for d in bm["docs"]}
    scored = []
    for cid, rec in records.items():
        kw_s = kw.get(cid, 0.0) / kw_max if kw_max else 0.0
        vec_s = cosine(qv, vecs[cid]) if qv and cid in vecs else 0.0
        score = (W_VEC * vec_s + W_KW * kw_s) if qv else kw_s
        # 查询词覆盖率：命中越多说明越"对题"，抑制长文里的泛词优势
        if q_terms:
            tf = tf_by_id.get(cid, {})
            cov = sum(1 for t in q_terms if t in tf) / len(q_terms)
            score *= 0.85 + 0.30 * cov
        if subj:                                   # 科目判定明确时，非本科技巧性降权
            score *= 1.0 if rec["subject"] == subj else 0.45
        score *= dw.get(rec["doc_type"], 1.0)
        scored.append((score, cid))
    scored.sort(reverse=True)
    hits = [(s, records[c]) for s, c in scored[:k] if s > 0.01]

    if show:
        print(f"\n问题：{query}\n识别科目：{subj or '未识别（四科混检）'}\n")
        for i, (s, r) in enumerate(hits, 1):
            print(f"[{i}] {s:.3f}  {r['chunk_id']}  {r['subject']} / {r['doc_type']} / {r['topic_type']}")
            print(f"    {r['chapter'][:40]} | {r['char_len']} 字")
            print(f"    {r['text'][1:120].replace(chr(10), ' ')}…\n")
    return hits


# ---------------- 生成 ----------------
SYSTEM = """你是 408 考研（数据结构、计算机组成原理、操作系统、计算机网络）答疑助手。
铁律（按优先级，违反即视为回答失败）：
1. 【禁止自造公式】公式必须原样来自【资料】。资料里没有该公式时，只能回答"资料未提供该公式，请查阅 XX 章"，不得变形、拼接、推导出新公式。
2. 【禁止自设参数】题干没给的数值（块大小、页大小、地址位数、时钟周期、子网掩码等）必须追问，一个都不许假设；也不许为了演示自行举例（如「假设掩码为 255.255.255.224」）。
3. 【只用资料】不得使用资料之外的知识补全；资料不足时直接说"资料未覆盖"，并指出该查哪一章。
4. 概念题按四段答：定义 → 易混辨析 → 常见考法 → 出处。
5. 计算题按五段答：已知 → 公式（注明出自哪条资料）→ 代入 → 结果（带单位）→ 校验；任何一段缺依据就停下来说明缺失。
6. 每条结论后用 [编号] 标注出处；不要编造书名、页码。
7. 输出用 Markdown，公式用行内 LaTeX。"""


CALC_HINT = ["算", "求", "多少", "公式", "复杂度", "命中率", "加速比", "占几", "多少位",
             "计算", "推导", "值是多少"]
LIGHT_HINT = ["摘要", "总结一下", "提取", "分类", "列表", "翻译", "润色"]
# 只认"真公式"：LaTeX 行内公式、赋值式（左边是符号/中文指标名）、乘除号
FORMULA_PAT = re.compile(
    r"\$[^$]{2,}\$"                      # $...$
    r"|[A-Za-z\u4e00-\u9fff]{1,10}\s*=\s*[0-9A-Za-z(（]"   # X = ...
    r"|[÷×]|∑|\bO\([^)]+\)"               # 运算符与时间复杂度
)


def has_real_formula(text: str) -> bool:
    return bool(FORMULA_PAT.search(text))
VISION_HINT = ["图", "截图", "图片", "这张", "界面"]


def pick_model(query, hits, forced=None):
    """显式指定优先；否则全本地路由：默认 fast，短任务走 light，图像走 vision。"""
    if forced:
        return MODEL_ALIAS.get(forced, forced), f"手动指定（{forced}）"
    if any(k in query for k in VISION_HINT):
        return MODEL_VISION, "路由：涉及图像 → qwen3-vl:8b（首字较慢，慎用）"
    if any(k in query for k in LIGHT_HINT):
        return MODEL_LIGHT, "路由：短任务（摘要/提取/分类） → qwen2.5:3b"
    return MODEL_FAST, "路由：问答与推导 → qwen2.5:7b"


def cmd_ask(query, k=TOP_K, forced_model=None):
    hits = cmd_search(query, k=k, show=True)
    if not hits:
        sys.exit("检索无结果：检查 chunks.jsonl 是否已建库。")

    ctx, used = [], 0
    for i, (_, r) in enumerate(hits, 1):
        block = f"[{i}] 【{r['subject']} · {r['chapter']} · {r['knowledge_point']}】\n{r['text']}"
        if used + len(block) > CTX_CHARS:
            break
        ctx.append(block)
        used += len(block)

    # 计算类问题：检索片段里没有公式依据时，直接降级，不让模型编公式编数值
    ctx_text = "\n".join(ctx)
    calc_intent = any(k in query for k in CALC_HINT)
    has_formula = has_real_formula(ctx_text)
    if calc_intent and not has_formula:
        print("═" * 60)
        print("⚠ 已拦截：资料中没有可用的公式依据，本次不生成数值。\n")
        print("资料里与此题最相关的原文：\n")
        for i, (_, r) in enumerate(hits, 1):
            print(f"[{i}] {r['subject']} · {r['chapter']} · {r['knowledge_point']}")
            print(f"    {r['text'][:220].replace(chr(10), ' ')}…\n")
        print("建议：① 把含该公式的讲义章节上传入库；② 或改问概念（如「组相联和直接映射的区别」）。")
        print("═" * 60)
        return
    user = "【资料】\n" + "\n\n".join(ctx) + f"\n\n【问题】\n{query}"
    model, why = pick_model(query, hits, forced_model)
    opts = {"temperature": 0.2, **MODEL_PARAMS.get(model, MODEL_PARAMS[MODEL_FAST])}
    print(f"模型：{model}｜{why}\n")
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": user}],
        "stream": True,
        "think": False,
        "options": opts,
    }
    print("=" * 60 + "\n")
    t0 = time.time()
    first = None
    answer_parts = []
    try:
        for piece in post_stream(f"{OLLAMA}/api/chat", payload):
            if first is None:
                first = time.time() - t0
            answer_parts.append(piece)
            print(piece, end="", flush=True)
    except urllib.error.HTTPError as e:
        if e.code == 404 and model != MODEL_FAST:
            print(f"\n[模型未安装] {model} 不在本机，回退 {MODEL_FAST}\n"
                  f"（需要它就先跑：ollama pull {model}）\n")
            payload["model"] = MODEL_FAST
            payload["options"] = {"temperature": 0.2, **MODEL_PARAMS[MODEL_FAST]}
        elif e.code == 400:
            payload.pop("think", None)          # 老版本 Ollama 不认 think 参数
        else:
            sys.exit(f"\n[调用失败 HTTP {e.code}] 检查 ollama 是否运行、模型是否已 pull。")
        for piece in post_stream(f"{OLLAMA}/api/chat", payload):
            if first is None:
                first = time.time() - t0
            answer_parts.append(piece)
            print(piece, end="", flush=True)
    print("\n" + "=" * 60)
    first_s = f"{first:.1f}s" if first is not None else "未产出"
    print(f"首字 {first_s} | 总耗时 {time.time() - t0:.1f}s | 资料 {len(ctx)} 片 / {used} 字")
    if THINK_STAT["chunks"]:
        print(f"提示：该模型输出了 {THINK_STAT['chunks']} 段思维链（已丢弃），"
              f"结束原因 {THINK_STAT['reason'] or 'stop'}")
    answer = "".join(answer_parts)
    warns = []
    m2 = re.search(r"2\s*\^\s*\{?(\d{1,2})\}?", answer.replace(" ", ""))
    # 取 ≥2 位且不是点分十进制掩码段（255. 之类）的数字
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?!\.)", answer)
            if len(x.replace(",", "")) >= 2]
    if m2 and nums:
        expect = 2 ** int(m2.group(1)) - 2
        if not any(abs(n - expect) <= 2 for n in nums):
            warns.append(f"算式与结果不自洽：答案里写的是 2^{m2.group(1)}-2={expect}，"
                         f"但正文给出的数值是 {max(nums)}，两者对不上。")
    if "假设" in answer and not re.search(r"\d", query):
        warns.append("模型自行假设了题干未给出的参数（问题里没有任何数值），该结果不可采信。")
    if warns:
        print("\n" + "!" * 60)
        for w in warns:
            print(f"⚠ 数值存疑：{w}")
        print("!" * 60)
    if calc_intent:
        print("⚠ 数值请按资料公式自行复核一遍：本地 7B 模型的算术不可全信。")
    print("出处：")
    for i, (_, r) in enumerate(hits, 1):
        print(f"  [{i}] {r['source_file']} · {r['chapter']} · {r['source_url']}")


def cmd_stats():
    bm, vecs, records = load_store()
    by_sub, by_type = {}, {}
    for r in records.values():
        by_sub[r["subject"]] = by_sub.get(r["subject"], 0) + 1
        by_type[r["doc_type"]] = by_type.get(r["doc_type"], 0) + 1
    print(f"\n知识库：{len(records)} 片 / {sum(r['char_len'] for r in records.values())} 字")
    print(f"按科目：{by_sub}")
    print(f"按类型：{by_type}")
    print(f"向量覆盖：{len(vecs)} 片 | 词项数：{len(bm['df'])}")

    # 本地模型是否齐备（只查本机，不联网）
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=5) as resp:
            tags = json.loads(resp.read().decode("utf-8"))
        installed = {m.get("name", "") for m in tags.get("models", [])}

        def has(name: str) -> bool:
            return name in installed or (":" not in name and f"{name}:latest" in installed)

        print("\n本地模型：")
        for alias, name in MODEL_ALIAS.items():
            ok = has(name)
            print(f"  [{'✓' if ok else '✗'}] {alias:<6} {name}"
                  + ("" if ok else f"    → 需执行：ollama pull {name}"))
    except Exception:
        print("\n本地模型：无法查询（Ollama 未运行？）")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "build":
        cmd_build()
    elif cmd == "search":
        cmd_search(" ".join(sys.argv[2:]))
    elif cmd == "ask":
        args = sys.argv[2:]
        forced = None
        if args and args[0] in ("--model", "-m") and len(args) >= 3:
            forced, args = args[1], args[2:]
        cmd_ask(" ".join(args), forced_model=forced)
    elif cmd == "stats":
        cmd_stats()
    else:
        sys.exit(__doc__)
