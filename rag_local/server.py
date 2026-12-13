#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
408 知识库控制台 · 本地 Web 服务（零框架，只用标准库 + 已装的 pypdf）

启动： python server.py            → http://127.0.0.1:8808
      python server.py --port 9000

接口：
  GET  /api/stats            知识库规模 + 三档模型齐备状态
  GET  /api/docs             资料清单（manifest.documents）
  POST /api/search           {q} → Top-K 命中与分数（不调大模型）
  POST /api/ask              {q, model?} → SSE 流式答案
  POST /api/upload           multipart 文件 → {job_id}，后台解析入库
  GET  /api/job?id=xxx       上传任务进度
  POST /api/delete           {file} → 删除资料并后台重建
"""

import argparse
import json
import re
import threading
import time
import traceback
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import rag  # 复用检索/向量/提示词逻辑，避免两套实现漂移

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
CORPUS = HERE.parent / "scrape/408"
MANIFEST = CORPUS / "manifest.json"
UPLOAD_TMP = HERE / ".uploads"
UPLOAD_TMP.mkdir(exist_ok=True)
MAX_UPLOAD = 60 * 1024 * 1024

JOBS = {}          # job_id -> {stage, pct, done, result, error, name}
JOBS_LOCK = threading.Lock()


# ---------------- 检索 ----------------
def retrieve(query, k=rag.TOP_K):
    """与 rag.py 完全一致的排序逻辑，额外返回可用于展示的字段。"""
    bm, vecs, records = rag.load_store()
    kw = rag.bm25_scores(query, bm)
    kw_max = max(kw.values()) if kw else 1.0

    qv = None
    vec_ok = bool(vecs)
    if vec_ok:
        try:
            qv = rag.embed([query])[0]
        except Exception:
            vec_ok = False

    subj = rag.detect_subject(query)
    dw = rag.doc_weight(query)
    q_terms = set(rag.tokenize(query)) - rag.STOP
    tf_by_id = {d["chunk_id"]: d["tf"] for d in bm["docs"]}

    scored = []
    for cid, rec in records.items():
        kw_s = kw.get(cid, 0.0) / kw_max if kw_max else 0.0
        vec_s = rag.cosine(qv, vecs[cid]) if (qv and cid in vecs) else 0.0
        score = (rag.W_VEC * vec_s + rag.W_KW * kw_s) if qv else kw_s
        if q_terms:
            tf = tf_by_id.get(cid, {})
            cov = sum(1 for t in q_terms if t in tf) / len(q_terms)
            score *= 0.85 + 0.30 * cov
        if subj:
            score *= 1.0 if rec["subject"] == subj else 0.45
        score *= dw.get(rec["doc_type"], 1.0)
        scored.append((score, cid))

    scored.sort(reverse=True)
    hits = []
    for s, cid in scored[:k]:
        if s <= 0.01:
            continue
        r = records[cid]
        hits.append({
            "n": len(hits) + 1,
            "chunk_id": cid,
            "score": round(s, 3),
            "subject": r["subject"],
            "doc_type": r["doc_type"],
            "chapter": r["chapter"],
            "knowledge_point": r["knowledge_point"],
            "topic_type": r["topic_type"],
            "tags": r.get("tags", []),
            "chars": r["char_len"],
            "source_file": r["source_file"],
            "source_url": r["source_url"],
            "text": r["text"],
        })
    return hits, subj, vec_ok


def build_payload(query, hits):
    """组装上下文与门禁判断，返回 (payload, calc_intent, gate_msg)。"""
    ctx, used = [], 0
    for h in hits:
        block = f"[{h['n']}] 【{h['subject']} · {h['chapter']} · {h['knowledge_point']}】\n{h['text']}"
        if used + len(block) > rag.CTX_CHARS:
            break
        ctx.append(block)
        used += len(block)

    ctx_text = "\n".join(ctx)
    calc_intent = any(k in query for k in rag.CALC_HINT)
    gate_msg = None
    if calc_intent and not rag.has_real_formula(ctx_text):
        gate_msg = ("资料中没有可用的公式依据，本次不生成数值。"
                    "建议上传含该公式的讲义，或改问概念。")

    model, why = rag.pick_model(query, [(h["score"], {"topic_type": h["topic_type"]}) for h in hits])
    opts = {"temperature": 0.2, **rag.MODEL_PARAMS.get(model, rag.MODEL_PARAMS[rag.MODEL_FAST])}
    user = "【资料】\n" + "\n\n".join(ctx) + f"\n\n【问题】\n{query}"
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": rag.SYSTEM},
                     {"role": "user", "content": user}],
        "stream": True,
        "think": False,
        "options": opts,
    }
    return payload, calc_intent, gate_msg, used, why


def post_answer_warnings(answer, query):
    """答案生成后的确定性校验：算式自洽 + 自设参数。"""
    warns = []
    m2 = re.search(r"2\s*\^\s*\{?(\d{1,2})\}?", answer.replace(" ", ""))
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?!\.)", answer)
            if len(x.replace(",", "")) >= 2]
    if m2 and nums:
        expect = 2 ** int(m2.group(1)) - 2
        if not any(abs(n - expect) <= 2 for n in nums):
            warns.append(f"算式与结果不自洽：文中是 2^{m2.group(1)}-2={expect}，与给出的数值对不上。")
    if "假设" in answer and not re.search(r"\d", query):
        warns.append("模型自行假设了题干未给出的参数，该数值不可采信。")
    return warns


# ---------------- 上传 ----------------
def run_ingest(job_id, file_path: Path, subject=None):
    def set_stage(stage, pct):
        with JOBS_LOCK:
            JOBS[job_id].update({"stage": stage, "pct": pct})

    try:
        set_stage("解析文档", 15)
        import subprocess
        cmd = [__import__("sys").executable, "ingest.py", str(file_path)]
        if subject:
            cmd += ["--subject", subject]
        r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True,
                           encoding="utf-8", timeout=1800)
        out = (r.stdout or "") + (r.stderr or "")
        set_stage("切片与向量化", 70)

        ok = "入库完成" in out or "已写入" in out
        # 只把用户看得懂的事实转成摘要：页数/字数、归入科目、脱敏提醒、是否入库
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        brief = []
        mp = re.search(r"解析\s+\S+｜(\d+) 页｜(\d+) 字", out)
        if mp:
            brief.append(f"共 {mp.group(1)} 页 / {mp.group(2)} 字")
        ms = re.search(r"科目\s+([^\s｜]+)", out)
        if ms:
            brief.append(f"归入「{ms.group(1)}」")
        if "检出疑似个人信息" in out:
            brief.append("检出疑似个人信息，建议脱敏后重新上传")
        if not ok and ("文字过少" in out or "已跳过" in out):
            brief.append("文字太少（可能是扫描件或空文档），未入库")
        if ok:
            brief.append("已整理进知识库，可以直接提问")
        result = {"ok": ok, "file": file_path.name, "brief": brief}
        set_stage("完成", 100)
        with JOBS_LOCK:
            JOBS[job_id].update({"done": True, "result": result})
    except Exception as e:
        with JOBS_LOCK:
            JOBS[job_id].update({"done": True, "error": f"{type(e).__name__}: {e}"})
    finally:
        try:
            file_path.unlink(missing_ok=True)
            file_path.parent.rmdir()
        except Exception:
            pass


def rebuild_async():
    import subprocess
    import sys
    try:
        subprocess.run([sys.executable, "build_chunks.py"], cwd=str(CORPUS / "rag"),
                       capture_output=True, timeout=900)
        subprocess.run([sys.executable, "rag.py", "build"], cwd=str(HERE),
                       capture_output=True, timeout=1800)
    except Exception:
        traceback.print_exc()


# ---------------- multipart ----------------
def parse_multipart(body: bytes, boundary: bytes):
    out = {}
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        head_txt = head.decode("utf-8", "ignore")
        m = re.search(r'name="([^"]+)"', head_txt)
        if not m:
            continue
        fn = re.search(r'filename="([^"]*)"', head_txt)
        out[m.group(1)] = {"filename": fn.group(1) if fn else None, "data": data}
    return out


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}")

    # ---- 工具 ----
    def _json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _file(self, path: Path):
        if not path.exists() or not path.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
                 ".woff2": "font/woff2", ".ico": "image/x-icon"}.get(path.suffix, "application/octet-stream")
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse(self, event, data):
        chunk = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        self.wfile.write(chunk.encode("utf-8"))
        self.wfile.flush()

    # ---- 路由 ----
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p in ("/", "/index.html"):
                return self._file(WEB / "index.html")
            if p.startswith("/styles/") or p.startswith("/scripts/"):
                return self._file(WEB / p.lstrip("/"))
            if p == "/api/stats":
                return self._json(api_stats())
            if p == "/api/docs":
                return self._json(api_docs())
            if p == "/api/job":
                jid = (parse_qs(u.query).get("id") or [""])[0]
                with JOBS_LOCK:
                    job = JOBS.get(jid)
                return self._json(job or {"error": "no such job"}, 200 if job else 404)
            return self._json({"error": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            return self._json({"error": "文件超过 60MB"}, 413)

        if u.path == "/api/upload":
            ctype = self.headers.get("Content-Type", "")
            m = re.search(r"boundary=(.+)$", ctype)
            if not m:
                return self._json({"error": "需要 multipart/form-data"}, 400)
            body = self.rfile.read(length)
            parts = parse_multipart(body, m.group(1).strip().strip('"').encode())
            f = parts.get("file")
            if not f or not f.get("filename"):
                return self._json({"error": "没有收到文件"}, 400)
            subject = None
            if parts.get("subject"):
                subject = parts["subject"]["data"].decode("utf-8", "ignore").strip() or None
            name = Path(f["filename"]).name
            if Path(name).suffix.lower() not in {".pdf", ".docx", ".txt", ".md", ".markdown"}:
                return self._json({"error": "只支持 PDF / DOCX / TXT / MD"}, 400)
            jid = uuid.uuid4().hex[:12]
            # 每个任务一个子目录，保留原始文件名（否则切片文件名会被拼上 job id）
            job_dir = UPLOAD_TMP / jid
            job_dir.mkdir(parents=True, exist_ok=True)
            tmp = job_dir / name
            tmp.write_bytes(f["data"])
            with JOBS_LOCK:
                JOBS[jid] = {"stage": "排队中", "pct": 5, "done": False, "name": name,
                             "result": None, "error": None}
            threading.Thread(target=run_ingest, args=(jid, tmp, subject), daemon=True).start()
            return self._json({"job_id": jid, "name": name})

        if u.path == "/api/delete":
            body = json.loads(self.rfile.read(length) or b"{}")
            return self._json(api_delete(body.get("file", "")))

        if u.path not in ("/api/ask", "/api/search"):
            return self._json({"error": "not found"}, 404)

        body = json.loads(self.rfile.read(length) or b"{}")
        query = (body.get("q") or "").strip()
        if not query:
            return self._json({"error": "问题为空"}, 400)

        try:
            hits, subj, vec_ok = retrieve(query, int(body.get("k") or rag.TOP_K))
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": f"检索失败：{e}"}, 500)

        if u.path == "/api/search":
            return self._json({"query": query, "subject": subj, "vector": vec_ok,
                              "hits": [{k: v for k, v in h.items() if k != "text"} |
                                       {"preview": h["text"][:240]} for h in hits]})

        # ---- SSE 流式问答 ----
        self.close_connection = True          # SSE 结束后由服务端收尾，避免 keep-alive 挂住
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        payload, calc_intent, gate_msg, used, why = build_payload(query, hits)
        meta = {"model": payload["model"], "why": why, "subject": subj, "vector": vec_ok,
                "used_chars": used, "calc": calc_intent, "hits": hits}
        self._sse("meta", meta)

        if gate_msg:
            self._sse("gate", {"msg": gate_msg, "hits": meta["hits"]})
            self._sse("done", {"blocked": True})
            return

        if body.get("model"):
            payload["model"] = rag.MODEL_ALIAS.get(body["model"], payload["model"])

        t0 = time.time()
        first = None
        parts = []
        rag.THINK_STAT.update({"chunks": 0, "reason": ""})
        try:
            try:
                stream = rag.post_stream(f"{rag.OLLAMA}/api/chat", payload)
                for piece in stream:
                    if first is None:
                        first = time.time() - t0
                    parts.append(piece)
                    self._sse("delta", {"t": piece})
            except Exception as e:
                # 模型未装（404）→ 回退主模型；其它错误直接抛给前端
                msg = str(e)
                if "404" in msg and payload["model"] != rag.MODEL_FAST:
                    payload["model"] = rag.MODEL_FAST
                    payload["options"] = {"temperature": 0.2, **rag.MODEL_PARAMS[rag.MODEL_FAST]}
                    self._sse("notice", {"msg": f"该模型未安装，已回退 {rag.MODEL_FAST}"})
                    for piece in rag.post_stream(f"{rag.OLLAMA}/api/chat", payload):
                        if first is None:
                            first = time.time() - t0
                        parts.append(piece)
                        self._sse("delta", {"t": piece})
                else:
                    raise

            answer = "".join(parts)
            warns = post_answer_warnings(answer, query)
            if calc_intent:
                warns.append("数值请按资料公式自行复核：本地 7B 模型的算术不可全信。")
            self._sse("done", {
                "model": payload["model"],
                "first": round(first, 2) if first is not None else None,
                "total": round(time.time() - t0, 2),
                "chars": len(answer),
                "warns": warns,
                "think": rag.THINK_STAT["chunks"],
            })
        except Exception as e:
            traceback.print_exc()
            self._sse("error", {"msg": f"{type(e).__name__}: {e}"})


# ---------------- API 实现 ----------------
def api_stats():
    bm, vecs, records = rag.load_store()
    by_sub, by_type = {}, {}
    for r in records.values():
        by_sub[r["subject"]] = by_sub.get(r["subject"], 0) + 1
        by_type[r["doc_type"]] = by_type.get(r["doc_type"], 0) + 1

    models = []
    try:
        import urllib.request
        with urllib.request.urlopen(f"{rag.OLLAMA}/api/tags", timeout=4) as r:
            tags = json.loads(r.read().decode())
        installed = {m.get("name", "") for m in tags.get("models", [])}
    except Exception:
        installed = set()

    for alias, name in rag.MODEL_ALIAS.items():
        models.append({"alias": alias, "name": name,
                       "ok": name in installed or (":" not in name and f"{name}:latest" in installed)})

    return {
        "chunks": len(records),
        "chars": sum(r["char_len"] for r in records.values()),
        "vectors": len(vecs),
        "terms": len(bm["df"]),
        "by_subject": by_sub,
        "by_type": by_type,
        "models": models,
        "ollama": bool(installed),
        "version": "408-knowledge-2026-12-10",
    }


def api_docs():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    docs = []
    bm, vecs, records = rag.load_store()
    chunk_by_file = {}
    for r in records.values():
        chunk_by_file[r["source_file"]] = chunk_by_file.get(r["source_file"], 0) + 1
    for d in data.get("documents", []):
        docs.append({
            "file": d.get("file"),
            "subject": d.get("subject"),
            "type": d.get("type"),
            "chars": d.get("chars"),
            "chunks": chunk_by_file.get(d.get("file"), 0),
            "source": d.get("source_url"),
            "title": d.get("source_title"),
        })
    return {"total": len(docs), "docs": docs}


def api_delete(filename):
    if not filename or "/" in filename or "\\" in filename:
        return {"ok": False, "error": "非法文件名"}
    path = CORPUS / filename
    if not path.exists():
        return {"ok": False, "error": "文件不存在"}
    path.unlink()
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    before = len(data.get("documents", []))
    data["documents"] = [d for d in data["documents"] if d.get("file") != filename]
    data["total_files"] = len(data["documents"])
    MANIFEST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    threading.Thread(target=rebuild_async, daemon=True).start()
    return {"ok": True, "removed": before - len(data["documents"]), "rebuilding": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8808)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"\n  408 知识库控制台  →  http://{args.host}:{args.port}\n"
          f"  知识库：{CORPUS}\n  模型：{rag.MODEL_FAST}（默认）\n  按 Ctrl+C 停止\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
