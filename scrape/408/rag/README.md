# 408 RAG 知识库切片 · 使用说明

| 项 | 内容 |
|---|---|
| 语料版本 | `408-knowledge-2026-12-10` |
| 源语料 | `../` 目录 9 篇 Markdown（四科考纲 + 四科考点 + 复习策略），共约 1.86 万字 |
| 切片结果 | 28 个 chunk，21,370 字，估算 14,723 tokens |
| 切片规格 | 目标 620–1150 字（约 430–790 tokens），实测 321–997 字，中位数 796 字 |
| 产出 | `chunks.jsonl`（灌库主文件）、`chunks.json`（同内容数组版）、`chunk-stats.json`、`build_chunks.py`（可复跑） |

## 一、切片规则（对应 PRD 的 FR-06 / FR-07）

1. **按章节与知识点切，不按固定字数硬切**：遇到新的小节（H3/H4）边界且已累积 ≥620 字时收口，保证一个切片内不混两个知识点。
2. **标题随正文**：每个切片把所属章节/小节标题以 `###` 保留在正文里，再在首行加 `【科目 · 章节 · 小节】` 上下文头——检索命中后模型能直接看懂这段在讲哪一章。
3. **表格整块不拆**：表格行（以 `|` 开头）内部不设切点，考情权重表、公式速查表在本批切片中均完整。
4. **公式与解释同片**：LaTeX 原串（`$O(\log_2 n)$`、`$2|E|$`、`$N_h = N_{h-1} + N_{h-2} + 1$`）与相邻解释文字不被切点分开。
5. **代码围栏内不切**：` ``` ` 之间的内容视为不可分割块（避免把代码从中间截断）。
6. **跨章合并时记录全部章节**：如挂载了两章，`chapters` 字段是数组，`text` 头部会列出「六、查找 / 七、排序」，不会出现"内容在第七章、元数据写第六章"的错配。

## 二、字段字典

| 字段 | 类型 | 说明 | 示例 |
|---|---|---|---|
| `chunk_id` | string | 切片唯一编号，科目前缀 + 序号 | `DS-0004` |
| `subject` | string | 四科之一或「通用」 | `数据结构` |
| `doc_type` | enum | `syllabus`（考纲）/ `exam_points`（考点）/ `strategy`（策略） | `exam_points` |
| `chapter` | string | 主章节（切片起始处所属章） | `二、分模块考点精析` |
| `chapters` | array | 切片实际覆盖的全部章节（可能跨章） | `["六、查找","七、排序"]` |
| `section` | string | 主小节（首个小节标题） | `模块五：树与二叉树（408 核心中的核心）` |
| `sections` | array | 覆盖的全部小节 | `["模块一：绪论","模块二：线性表"]` |
| `knowledge_point` | string | 知识点标签，粒度最细的标题 | `模块五：树与二叉树` |
| `topic_type` | enum | `scope` / `concept` / `calculation` / `code` / `strategy` | `calculation` |
| `tags` | array | 文中出现的高频/重点/难点/易错标签 | `["易错","高频"]` |
| `text` | string | 切片正文（含上下文头与标题） | 见 `chunks.jsonl` |
| `char_len` | int | 正文字符数 | 796 |
| `est_tokens` | int | 估算 token（chars ÷ 1.45，中文经验值） | 549 |
| `source_file` | string | 溯源到源文件 | `05-考点-数据结构高频易错地图.md` |
| `source_url` | string | 原始网页 URL（多个用「；」分隔） | `https://yangxiaoming.online/post/article-159` |
| `source_title` | string | 原始页面标题 | `2028 计算机 408 考研：数据结构全科目考点地图` |
| `source_date` | string | 采集日期 | `2026-12-10` |
| `license` | string | 使用范围标记 | `public-exam-points-personal-study` |
| `corpus_version` | string | 语料版本，用于回答时标注知识版本 | `408-knowledge-2026-12-10` |

## 三、灌库三步

**Step 1｜生成向量**
把 `chunks.jsonl` 的 `text` 字段送 embedding 模型（中文场景建议 BGE-M3 / text-embedding-3-large 一类），同时建议对 `text` 再建一路 BM25 关键词索引——408 有大量专有词（`nextval`、`TLB`、`CIDR`、`KMP`），纯向量容易漏。

**Step 2｜写入向量库**
每个 chunk 存「向量 + text + 全部元数据」，向量库需支持按 `subject`、`doc_type` 过滤（这就是 PRD 里"检索前按科目过滤"的落地方式）。

```python
# 伪代码，字段名与库无关
for r in chunks:
    store.upsert(
        id=r["chunk_id"],
        vector=embed(r["text"]),
        payload={k: r[k] for k in ("subject", "doc_type", "chapter", "chapters",
                                   "knowledge_point", "topic_type", "tags",
                                   "char_len", "source_url", "corpus_version")},
        text=r["text"],
    )
```

**Step 3｜检索策略**
- 先判科目（问题里出现"页表/进程"→操作系统；"Cache/流水线"→组成原理），用 `subject` 过滤后再检索，避免四科术语互串。
- 混合检索：向量 top 20 + BM25 top 20 → 重排取 top 5 进上下文。
- 域名分权重：问"考不考"优先 `doc_type=syllabus`；问"怎么算"优先 `doc_type=exam_points` 且 `topic_type=calculation`。
- 上下文头 `【科目 · 章节】` 不要剥离，它是模型判断依据范围的重要信号。

## 四、验收自检

- [x] `chunks.jsonl` 每行均可被 `json.loads` 解析（28/28 通过）
- [x] 无超长切片（最大 997 字 < 上限 1150）
- [x] 无碎片切片（最小 321 字，无 <300 字的残片）
- [x] 表格未被截断（考情权重表、写策略对比、公式速查表均完整）
- [x] 每个切片均有 `subject` / `doc_type` / `chapter` / `source_url` / `corpus_version`
- [x] 公式 LaTeX 原串与解释文字同片（已抽查 `05`、`08` 两类公式密集切片）

## 五、已知局限（交付时应当如实告知）

1. **语料偏薄**：2.1 万字只能覆盖考纲骨架与考点定位，**不够答细节题**——比如"B+ 树删除的具体合并步骤""TCP 快恢复的 cwnd 变化"这类，仍需用户上传讲义或教材（这部分按合规要求未采集）。
2. **无真题与例题**：计算题分步讲解缺例题支撑，一期会答得比较"教科书腔"，需要补例题语料。
3. **`topic_type` 是关键词启发式**：不是人工标注，会有误判（如考纲条目被判成 `scope` 是有意为之，但考点里个别概念段落可能落到 `calculation`）。二期建议人工抽检 30% 后修正。
4. **来源为公开站点转载**：考纲结构可靠，但个别转载有错漏（已在校正处标注，如"图"章第（四）项被误写为"树与二叉树的应用"），正式上线前建议与官方大纲原文再核一次。
5. **`est_tokens` 为估算值**：按中文字符 ÷1.45 折算，实际值依模型分词器不同浮动 ±20%，做成本预算时留余量。

## 六、复跑方式

```bash
cd scrape/408/rag
python build_chunks.py      # 重新切片并覆盖 chunks.jsonl / chunks.json / chunk-stats.json
```

源语料有增补（比如你上传了新讲义整理成 md 放进 `../`）时，改 `manifest.json` 的 `documents` 数组再复跑即可，切片规则与字段保持不变。

> 合规声明：本切片集源自公开可访问页面的考点结构与知识点条目，用于个人学习与研究；不包含教材正文、真题商业解析与付费内容。对外分发或商用前请核对各来源的使用条款并按需取得授权。
