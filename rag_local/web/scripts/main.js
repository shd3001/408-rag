/* ===================================================================
   main.js — 408 知识库控制台前端
   能力：流式问答 / 资料上传入库 / 资料删除 / 规模状态 / 原文抽屉
   无框架、无构建；SSE 用 fetch + ReadableStream 手解
   =================================================================== */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n ?? 0).toLocaleString("zh-CN");

const state = { hits: [], busy: false, history: [] };

/* ---------------- 入场编排 ---------------- */
function reveal() {
  const items = $$(".reveal");
  const show = () => items.forEach((el, i) => setTimeout(() => el.classList.add("in"), i * 80));
  // 后台标签页里 rAF 可能永不触发，用定时器兜底，避免整页停在透明态
  setTimeout(show, 16);
  setTimeout(() => items.forEach((el) => el.classList.add("in")), 700);
}

/* ---------------- 轻提示 ---------------- */
let toastTimer;
function toast(msg, ms = 2600) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), ms);
}

/* ---------------- 状态与资料 ---------------- */
async function loadStats() {
  try {
    const r = await fetch("/api/stats");
    const s = await r.json();
    const docs = new Set();  // 由 /api/docs 提供篇数，这里先用片段与字数
    $("#countLine").textContent = `${s.chunks} 段知识 · ${fmt(s.chars)} 字`;
    $("#emptyChunks").textContent = s.chunks;
    $("#emptyChars").textContent = fmt(s.chars);
    $("#mSeg").textContent = s.chunks;
    const v = (s.version || "").match(/(\d{4}-\d{2}-\d{2})/);
    if (v) $("#railUpdated").textContent = `语料更新 ${v[1]}`;
    $("#mChars").textContent = fmt(s.chars);

    // 引擎状态：只告诉用户"能不能问"，不暴露模型名
    const ready = Array.isArray(s.models) ? s.models.some((m) => m.ok) : false;
    const eng = $("#engineState");
    eng.textContent = ready ? "问答引擎 · 就绪" : "问答引擎 · 未启动";
    eng.classList.toggle("off", !ready && !s.ollama ? true : !ready);

    const rail = $("#railList");
    rail.innerHTML = "";
    const order = ["数据结构", "计算机组成原理", "操作系统", "计算机网络", "通用"];
    order.forEach((name, i) => {
      const cnt = s.by_subject[name] ?? 0;
      if (!cnt && name === "通用") return;
      const b = document.createElement("button");
      b.className = "rail-item";
      b.type = "button";
      b.setAttribute("aria-pressed", "false");
      b.innerHTML = `<span class="idx">${String(i + 1).padStart(2, "0")}</span>
                     <span class="name">${esc(name)}</span>
                     <span class="cnt">${cnt}</span>`;
      b.addEventListener("click", () => {
        const q = $("#q");
        q.value = q.value.replace(/^【[^】]*】/, "").trim();
        q.value = `【${name}】${q.value}`;
        q.focus();
        $$(".rail-item", rail).forEach((x) => x.setAttribute("aria-pressed", "false"));
        b.setAttribute("aria-pressed", "true");
      });
      rail.appendChild(b);
    });
  } catch (e) {
    toast("读取知识库状态失败：" + e.message);
  }
}

async function loadDocs() {
  try {
    const r = await fetch("/api/docs");
    const d = await r.json();
    $("#docCount").textContent = `${d.total} 篇`;
    $("#mDocs").textContent = d.total;
    const box = $("#docList");
    box.innerHTML = "";
    d.docs.slice().reverse().forEach((doc) => {
      const row = document.createElement("div");
      row.className = "doc";
      const isUpload = doc.type === "upload";
      row.innerHTML = `
        <div>
          <div class="doc-name">${esc(doc.file)}</div>
          <div class="doc-meta">${esc(doc.subject || "—")} · ${doc.chunks} 片 · ${fmt(doc.chars || 0)} 字${isUpload ? " · 我传的" : ""}</div>
        </div>
        <button class="doc-del" type="button" title="删除并重建索引" aria-label="删除 ${esc(doc.file)}">
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 4h11M6 4V2.5h4V4M4 4l.7 9.5h6.6L12 4" stroke="currentColor" stroke-width="1.3" fill="none" stroke-linejoin="round"/></svg>
        </button>`;
      row.querySelector(".doc-del").addEventListener("click", () => removeDoc(doc.file));
      box.appendChild(row);
    });
  } catch (e) {
    $("#docList").innerHTML = `<div class="notice danger"><span class="mark">ERR</span><span>资料清单读取失败</span></div>`;
  }
}

async function removeDoc(file) {
  if (!confirm(`删除「${file}」？\n\n会从知识库里移除这份资料，已有答案不受影响。`)) return;
  try {
    const r = await fetch("/api/delete", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file }),
    });
    const j = await r.json();
    if (!j.ok) return toast("删除失败：" + (j.error || "未知"));
    toast("已删除，正在后台重建索引（约 30 秒）", 4000);
    loadDocs();
    setTimeout(() => { loadStats(); loadDocs(); }, 1500);
    setTimeout(() => { loadStats(); loadDocs(); }, 20000);
  } catch (e) {
    toast("删除失败：" + e.message);
  }
}

/* ---------------- 极简 Markdown 渲染 ---------------- */
function inline(t) {
  let s = esc(t);
  s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/\$([^$]{1,80})\$/g, '<code class="formula">$1</code>');
  // 引用编号 → 可点页边注
  s = s.replace(/\[(\d{1,2})\]/g, '<sup class="cite" data-n="$1" role="button" tabindex="0">$1</sup>');
  return s;
}

function md(text) {
  const lines = text.split("\n");
  const out = [];
  let i = 0;
  const flushPara = (buf) => { if (buf.length) { out.push(`<p>${inline(buf.join(" "))}</p>`); buf.length = 0; } };
  let para = [];

  while (i < lines.length) {
    const line = lines[i];

    if (/^```/.test(line.trim())) {                       // 代码块
      flushPara(para);
      const lang = line.trim().slice(3).trim();
      const code = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i].trim())) code.push(lines[i++]);
      i++;
      out.push(`<pre><code data-lang="${esc(lang)}">${esc(code.join("\n"))}</code></pre>`);
      continue;
    }

    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|?\s*$/.test(lines[i + 1])) {
      flushPara(para);                                     // 表格
      const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(cells(lines[i++]));
      out.push(
        `<table><thead><tr>${head.map((h) => `<th>${inline(h)}</th>`).join("")}</tr></thead><tbody>` +
        rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("") +
        `</tbody></table>`
      );
      continue;
    }

    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) { flushPara(para); const lv = Math.min(4, h[1].length + 1); out.push(`<h${lv}>${inline(h[2])}</h${lv}>`); i++; continue; }

    if (/^\s*>\s?/.test(line)) {
      flushPara(para);
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${inline(buf.join(" "))}</blockquote>`);
      continue;
    }

    if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
      flushPara(para);
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*•]|\d+[.)])\s+/.test(lines[i])) {
        items.push(lines[i++].replace(/^\s*([-*•]|\d+[.)])\s+/, ""));
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*•]|\d+[.)])\s+/.test(lines[i])) {
          items[items.length - 1] += " " + lines[i++].trim();   // 续行
        }
      }
      out.push(`<${ordered ? "ol" : "ul"}>${items.map((t) => `<li>${inline(t)}</li>`).join("")}</${ordered ? "ol" : "ul"}>`);
      continue;
    }

    if (!line.trim()) { flushPara(para); i++; continue; }

    para.push(line.trim());
    i++;
  }
  flushPara(para);
  return out.join("\n");
}

/* ---------------- 问答（SSE） ---------------- */
function resetAnswer() {
  $("#emptyState").hidden = true;
  $("#answerBody").hidden = false;
  $("#answerMeta").innerHTML = "";
  $("#prose").innerHTML = "";
  $("#notices").innerHTML = "";
  $("#cites").innerHTML = "";
  state.hits = [];
}

function setBusy(b) {
  state.busy = b;
  $("#sendBtn").disabled = b;
  $("#sendBtn").textContent = b ? "生成中…" : "发 送";
  $("#answer").setAttribute("aria-busy", b ? "true" : "false");
}

function renderMeta(m) {
  const bits = [
    `<span><span class="k">科目 </span><span class="v">${esc(m.subject || "四科综合")}</span></span>`,
    `<span><span class="k">依据 </span><span class="v">${m.hits.length} 段资料</span></span>`,
  ];
  $("#answerMeta").innerHTML = bits.filter(Boolean).join("");
}

function renderCites(hits) {
  const box = $("#cites");
  box.innerHTML = `<div class="cites-title">出处 · 点击查看原文</div>`;
  hits.forEach((h) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "cite-row";
    b.innerHTML = `<span class="num">${String(h.n).padStart(2, "0")}</span>
      <span class="where">${esc(h.chapter)} · ${esc(h.knowledge_point)}
        <small>${esc(h.source_file)}</small>
      </span>`;
    b.addEventListener("click", () => openDrawer(h));
    box.appendChild(b);
  });
}

async function ask(question) {
  if (state.busy) return;
  const q = (question ?? $("#q").value).trim();
  if (!q) { $("#q").focus(); return; }

  setBusy(true);
  resetAnswer();
  $("#prose").innerHTML = `<span class="mono" style="color:var(--ink-3)">检索资料中…</span>`;
  rememberHistory(q);

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ q }),
    });
    if (!res.ok) {
      const j = await res.json().catch(() => ({}));
      throw new Error(j.error || `HTTP ${res.status}`);
    }

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "", answer = "", pending = false;

    const paint = () => {
      pending = false;
      $("#prose").innerHTML = md(answer) + `<span class="caret" aria-hidden="true"></span>`;
    };

    const handle = (frame) => {
      const ev = (frame.match(/^event:\s*(.+)$/m) || [, ""])[1].trim();
      const raw = (frame.match(/^data:\s*(.+)$/m) || [, "{}"])[1];
      let d = {};
      try { d = JSON.parse(raw); } catch { return; }

      if (ev === "meta") {
        state.hits = d.hits || [];
        renderMeta(d);
        $("#prose").innerHTML = "";
      } else if (ev === "gate") {
        $("#notices").insertAdjacentHTML("beforeend",
          `<div class="notice danger"><span class="mark">BLOCKED</span><span>${esc(d.msg)}</span></div>`);
        renderCites(d.hits || state.hits);
      } else if (ev === "delta") {
        answer += d.t || "";
        if (!pending) { pending = true; requestAnimationFrame(paint); }
      } else if (ev === "notice") {
        $("#notices").insertAdjacentHTML("beforeend",
          `<div class="notice"><span class="mark">NOTICE</span><span>${esc(d.msg)}</span></div>`);
      } else if (ev === "done") {
        $("#prose").innerHTML = md(answer);
        if (!d.blocked) {
          const bits = [];
          if (d.total != null) bits.push(`用时 ${d.total}s`);
          if (bits.length) {
            $("#answerMeta").insertAdjacentHTML("beforeend",
              `<span><span class="k">TIME </span><span class="v">${bits.join(" · ")}</span></span>`);
          }
          (d.warns || []).forEach((w) => $("#notices").insertAdjacentHTML("beforeend",
            `<div class="notice danger"><span class="mark">存疑</span><span>${esc(w)}</span></div>`));
        }
        renderCites(state.hits);
        bindCites();
      } else if (ev === "error") {
        $("#notices").insertAdjacentHTML("beforeend",
          `<div class="notice danger"><span class="mark">ERROR</span><span>${esc(d.msg)}</span></div>`);
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (frame.trim()) handle(frame);
      }
    }
  } catch (e) {
    $("#notices").insertAdjacentHTML("beforeend",
      `<div class="notice danger"><span class="mark">ERROR</span><span>${esc(e.message)}。检查 <code>ollama serve</code> 是否在运行、<code>server.py</code> 是否还活着。</span></div>`);
  } finally {
    setBusy(false);
    renderChips();          // 每问一次就换一批示例，避免总是那几句
    $("#q").focus();
  }
}

function bindCites() {
  $$("#prose .cite").forEach((el) => {
    const n = Number(el.dataset.n);
    const hit = state.hits.find((h) => h.n === n);
    if (!hit) return;
    el.addEventListener("click", () => openDrawer(hit));
    el.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDrawer(hit); } });
  });
}

/* ---------------- 原文抽屉 ---------------- */
function openDrawer(h) {
  $("#drawerTitle").textContent = `${h.chapter} · ${h.knowledge_point}`;
  $("#drawerSub").textContent = `${h.subject} / ${h.doc_type} / ${h.topic_type} / ${h.chars} 字`;
  $("#drawerBody").textContent = h.text;
  $("#drawerFile").textContent = h.source_file;
  $("#drawer").classList.add("open");
  $("#drawer").setAttribute("aria-hidden", "false");
  $("#backdrop").classList.add("open");
  $("#drawerClose").focus();
}

function closeDrawer() {
  $("#drawer").classList.remove("open");
  $("#drawer").setAttribute("aria-hidden", "true");
  $("#backdrop").classList.remove("open");
}

/* ---------------- 上传 ---------------- */
const queue = [];
let uploading = false;

const RULE_KEY = "kb408.consent";
const SUBJ_WORDS = {
  "数据结构": ["数据结构", "data structure", "树", "图", "排序", "查找", "链表", "栈", "队列"],
  "计算机组成原理": ["组成原理", "计组", "计算机组成", "cache", "流水线", "存储", "指令", "总线"],
  "操作系统": ["操作系统", "os", "进程", "内存管理", "文件系统", "死锁", "调度"],
  "计算机网络": ["计算机网络", "计网", "网络", "tcp", "ip", "子网", "路由", "协议"],
};

function initConsent() {
  const box = $("#consent");
  if (!box) return;
  const saved = localStorage.getItem(RULE_KEY) === "1";
  box.checked = saved;
  box.closest(".consent").classList.toggle("checked", saved);
  box.addEventListener("change", () => {
    localStorage.setItem(RULE_KEY, box.checked ? "1" : "0");
    box.closest(".consent").classList.toggle("checked", box.checked);
    if (box.checked) toast("已确认，可以上传了");
  });
}

function consentOk() {
  const box = $("#consent");
  if (box && box.checked) return true;
  const drop = $("#drop");
  drop.classList.add("blocked");
  setTimeout(() => drop.classList.remove("blocked"), 420);
  toast("请先阅读并勾选上传规范（脱敏 + 合法持有）", 3200);
  $("#consent")?.closest(".consent")?.scrollIntoView({ block: "center", behavior: "smooth" });
  return false;
}

// 文件名没带科目时给一次建议（不拦截，只提示）
function subjectHint(files) {
  const prefixed = /^【(数据结构|计算机组成原理|操作系统|计算机网络)】/.test($("#q").value);
  if (prefixed) return;
  const weak = files.filter((f) => {
    const n = f.name.toLowerCase();
    return !Object.values(SUBJ_WORDS).some((ws) => ws.some((w) => n.includes(w.toLowerCase())));
  });
  if (weak.length) toast(`建议文件名带科目，如「数据结构-树与二叉树-${weak[0].name.split(".").pop()}」`, 4200);
}

function enqueue(files) {
  const ok = [...files].filter((f) => /\.(pdf|docx|txt|md|markdown)$/i.test(f.name));
  if (!ok.length) return toast("只支持 PDF / DOCX / TXT / MD");
  if (!consentOk()) return;                       // 规范未确认：不放行
  subjectHint(ok);
  ok.forEach((f) => queue.push(f));
  if (!uploading) runQueue();
}

async function runQueue() {
  uploading = true;
  while (queue.length) {
    const file = queue.shift();
    await uploadOne(file);
  }
  uploading = false;
  loadStats();
  loadDocs();
}

async function uploadOne(file) {
  const box = $("#jobBox");
  box.innerHTML = `
    <div class="job">
      <div class="job-name">${esc(file.name)} · ${(file.size / 1024 / 1024).toFixed(2)} MB</div>
      <div class="bar"><span id="jobBar"></span></div>
      <div class="job-stage"><span id="jobStage">上传中…</span><span id="jobPct">0%</span></div>
      <div class="job-log" id="jobLog"></div>
    </div>`;

  const fd = new FormData();
  fd.append("file", file);
  const subj = $("#q").value.match(/^【([^】]+)】/);
  if (subj && ["数据结构", "计算机组成原理", "操作系统", "计算机网络"].includes(subj[1])) fd.append("subject", subj[1]);

  try {
    const r = await fetch("/api/upload", { method: "POST", body: fd });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);

    await new Promise((resolve) => {
      const timer = setInterval(async () => {
        try {
          const s = await (await fetch(`/api/job?id=${j.job_id}`)).json();
          $("#jobBar").style.width = `${s.pct ?? 5}%`;
          $("#jobStage").textContent = s.stage || "处理中";
          $("#jobPct").textContent = `${s.pct ?? 5}%`;
          if (s.done) {
            clearInterval(timer);
            if (s.error) {
              $("#jobLog").innerHTML = `<span style="color:var(--err)">失败：${esc(s.error)}</span>`;
              toast("入库失败：" + s.error, 4000);
            } else {
              $("#jobLog").innerHTML = (s.result.brief || []).map((l) => `<div>· ${esc(l)}</div>`).join("");
              $("#jobStage").textContent = "已入库";
              const warn = (s.result.brief || []).some((l) => l.includes("个人信息"));
              toast(warn ? "已入库，但检出疑似个人信息，建议脱敏后重传" : "已入库，可以直接提问", 4000);
            }
            resolve();
          }
        } catch (e) { clearInterval(timer); resolve(); }
      }, 700);
    });
  } catch (e) {
    $("#jobLog").innerHTML = `<span style="color:var(--err)">${esc(e.message)}</span>`;
    toast("上传失败：" + e.message);
  }
}

/* ---------------- 示例问题：随机轮换 ---------------- */
const QUESTIONS = [
  // 数据结构
  "栈和队列的区别", "二叉树已知先序和中序怎么还原", "哈夫曼树的 WPL 怎么算",
  "Prim 和 Kruskal 有什么区别", "Dijkstra 为什么不能处理负权边",
  "B+ 树为什么比 B 树更适合做索引", "折半查找的判定树怎么画",
  "散列表查找失败的 ASL 怎么算", "快速排序最坏情况是什么",
  "堆排序建堆为什么是 O(n)", "KMP 的 next 数组怎么手算", "并查集的路径压缩做了什么",
  // 计算机组成原理
  "Cache 三种映射方式有什么区别", "组相联的地址怎么划分", "平均访问时间怎么算",
  "流水线的加速比和吞吐率", "数据冒险怎么解决", "补码怎么判断溢出",
  "IEEE754 单精度怎么拆位", "总线带宽怎么算", "DMA 和中断的区别",
  "主存字位同时扩展怎么算", "硬布线和微程序控制器区别",
  // 操作系统
  "进程和线程的区别", "进程三态是怎么转换的", "PV 操作怎么写生产者消费者",
  "银行家算法怎么判断安全", "FIFO 和 LRU 有什么区别", "Belady 异常是什么",
  "快表怎么加快地址转换", "死锁的四个必要条件", "SCAN 和 SSTF 区别",
  "用户态和内核态怎么切换", "页式和段式管理的区别", "抖动是怎么回事",
  // 计算机网络
  "TCP 为什么要三次握手", "四次挥手为什么多一次", "拥塞控制的四个阶段",
  "子网划分怎么算可用主机数", "CIDR 和路由聚合是什么", "CSMA/CD 的最小帧长怎么算",
  "GBN 和 SR 的窗口大小", "DNS 递归查询和迭代查询", "NAT 有什么用",
  "CRC 校验怎么算", "TCP 和 UDP 怎么选",
  // 跨科与复习
  "408 考不考红黑树", "先学组成原理还是操作系统", "Cache 和虚拟内存有什么区别",
  "中断在组成原理和操作系统里分别考什么",
];
const CHIP_N = 6;
let lastShown = [];

function shuffle(arr) {
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  return arr;
}

function renderChips() {
  const box = $("#chips");
  let pool = QUESTIONS.filter((q) => !lastShown.includes(q));
  if (pool.length < CHIP_N) pool = QUESTIONS.slice();     // 池子换完一轮就重新洗
  const picked = shuffle(pool.slice()).slice(0, CHIP_N);
  lastShown = picked;

  box.innerHTML = "";
  picked.forEach((q, i) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chip enter";
    b.textContent = q;
    b.style.animationDelay = `${i * 40}ms`;               // 错峰入场，40ms 一级
    box.appendChild(b);
  });
  const refresh = document.createElement("button");
  refresh.type = "button";
  refresh.className = "chip chip-refresh";
  refresh.id = "chipsRefresh";
  refresh.textContent = "换一批 ↻";
  refresh.title = "换一组示例问题";
  refresh.setAttribute("aria-label", "换一批示例问题");
  box.appendChild(refresh);
}

/* ---------------- 历史（本地） ---------------- */
const HKEY = "kb408.history";
function rememberHistory(q) {
  try {
    const list = JSON.parse(localStorage.getItem(HKEY) || "[]").filter((x) => x !== q);
    list.unshift(q);
    localStorage.setItem(HKEY, JSON.stringify(list.slice(0, 6)));
    renderRecent();
  } catch {}
}

/* ---------------- 左栏三块：最近 / 分值 / 速记 ---------------- */
const WEIGHTS = [
  { name: "数据结构", score: 45, max: 45 },
  { name: "计算机组成原理", score: 45, max: 45 },
  { name: "操作系统", score: 35, max: 45 },
  { name: "计算机网络", score: 25, max: 45 },
];

function renderWeights() {
  const box = $("#railWeights");
  if (!box) return;
  box.innerHTML = WEIGHTS.map((w, i) => {
    const pct = Math.max(6, Math.round((w.score / w.max) * 100));
    return `<div class="wrow${i === 0 ? " first" : ""}">
        <div class="wrow-top"><span>${esc(w.name)}</span><span class="wval">${w.score}</span></div>
        <div class="wbar"><i style="width:${pct}%"></i></div>
      </div>`;
  }).join("");
}

const NOTES = [
  "「快些选堆」不稳定：快速、希尔、简单选择、堆排序；其余插入、冒泡、归并、基数都稳定。",
  "散列表查找失败的 ASL，分母是散列函数取模的基数 p，不是表长 m，也不是元素个数 n。",
  "哈夫曼树形态不唯一，但最优 WPL 唯一；n 个叶结点共 2n−1 个结点，没有度为 1 的结点。",
  "无向图用邻接表存，边表结点数是 2|E|（每条边存两次），不是 |E|。",
  "next 数组默认位序从 1 开始：next[1]=0、next[2]=1；题目给 0 起编就整体减 1。",
  "折半查找判定树：mid 向下取整时，每结点「右子树结点数 − 左子树结点数」为 0 或 1。",
  "流水线三类冒险：结构冲突加部件、数据冲突靠旁路与停顿、控制冲突靠预测与延迟槽。",
  "Cache 写回要置脏位，只有替换时才写主存；写直达则每次写都同时写两者。",
  "FIFO 可能出现 Belady 异常（物理块增多反而缺页变多），LRU 不会。",
  "页式地址变换：页号 = 逻辑地址 ÷ 页大小，页内偏移 = 逻辑地址 mod 页大小。",
  "三次握手是为了确认双方「发得出、收得到」；四次挥手是因为 TCP 是全双工，需各自关闭。",
  "拥塞控制：慢开始指数增长到 ssthresh 转拥塞避免线性增长；超时则 ssthresh 减半、cwnd=1。",
];
let noteIdx = -1;

function renderCard() {
  const body = $("#cardBody");
  if (!body) return;
  let i = Math.floor(Math.random() * NOTES.length);
  if (i === noteIdx) i = (i + 1) % NOTES.length;
  noteIdx = i;
  body.textContent = NOTES[i];
}

function renderRecent() {
  const box = $("#recentList");
  if (!box) return;
  let list = [];
  try { list = JSON.parse(localStorage.getItem(HKEY) || "[]"); } catch {}
  if (!list.length) {
    box.innerHTML = `<div class="recent-empty">还没有提问记录。<br>问过的题会出现在这里，点一下可重问。</div>`;
    return;
  }
  box.innerHTML = "";
  list.slice(0, 4).forEach((q) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "recent-item";
    b.title = q;
    b.textContent = q;
    b.addEventListener("click", () => { $("#q").value = q; ask(q); });
    box.appendChild(b);
  });
}

/* ---------------- 绑定 ---------------- */
function bind() {
  $("#askForm").addEventListener("submit", (e) => { e.preventDefault(); ask(); });

  $("#q").addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); ask(); }
  });

  $("#clearBtn").addEventListener("click", () => {
    $("#q").value = "";
    $("#q").focus();
    $("#emptyState").hidden = false;
    $("#answerBody").hidden = true;
  });

  $("#chips").addEventListener("click", (e) => {
    if (e.target.closest("#chipsRefresh")) {
      renderChips();
      $("#chips").querySelector(".chip")?.focus();
      return;
    }
    const chip = e.target.closest(".chip");
    if (!chip) return;
    $("#q").value = chip.textContent;
    ask(chip.textContent);
  });

  const drop = $("#drop");
  drop.addEventListener("click", () => $("#fileInput").click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#fileInput").click(); } });
  drop.setAttribute("tabindex", "0");
  drop.setAttribute("role", "button");
  $("#fileInput").addEventListener("change", (e) => { enqueue(e.target.files); e.target.value = ""; });

  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("hot"); }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("hot"); }));
  drop.addEventListener("drop", (e) => { if (e.dataTransfer?.files?.length) enqueue(e.dataTransfer.files); });

  $("#cardNext")?.addEventListener("click", renderCard);

  $("#drawerClose").addEventListener("click", closeDrawer);
  $("#backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
}

/* ---------------- 启动 ---------------- */
document.addEventListener("DOMContentLoaded", async () => {
  reveal();
  bind();
  initConsent();
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const td = $("#topDate");
  if (td) td.textContent = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;

  renderChips();
  renderRecent();
  renderWeights();
  renderCard();
  await loadStats();
  await loadDocs();

  // 深链：/?q=问题 直接提问，便于分享与自测
  const deep = new URLSearchParams(location.search).get("q");
  if (deep) {
    $("#q").value = deep;
    ask(deep);
  }
});
