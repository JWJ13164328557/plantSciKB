# 优化说明（2026-12）

本次在**不改变知识库数据契约**（论文页 / 证据 / 综合 / 假说的格式与八主题定义）的前提下，
对流程做了结构整理、问题修复，并补上"统计"和"知识点梳理"两块产出。

## 一、结构整理

| 之前 | 之后 |
|---|---|
| 99 个脚本平铺在 `scripts/`，只有 41 个真正被每日流水线调用 | `scripts/` 48 个（全部可从入口到达）、`tools/` 24 个维护工具、`archive/` 34 个历史一次性脚本 |
| 检索词、期刊名单写死在 3 个脚本里，各自一份且已漂移 | 统一到 `config/search.yaml`（`lit_config.py` 读取并校验） |
| 3 条导入通道各有一套闸门顺序和页面模板 | `paper_intake.py`：一条闸门链 + 一个页面模板 |
| 3 套 PubMed 请求代码（curl 子进程 / urllib GET / urllib POST） | `pubmed_client.py` 一个客户端 |
| 41 个文件写死 `/mnt/g/hermes_obsidian/hermes` | 清零：全部经 `kb_paths` 读 `KB_BASE` |
| 无测试 | `tests/` 离线测试（第一轮 22 项，第二轮后 37 项） |

## 二、修复的问题

### 检索（"相关领域、相关期刊"找得全不全）
1. **每日检索漏文献**：按出版日期 `[Date - Publication]` 回溯 1 天，提前在线、或出版日期只有"年-月"的文章会被漏掉。默认改为 Entrez 日期（`edat`），可在配置里切回 `pdat`。
2. **`"spatial transcriptom"` 少截词符**，匹配不到 transcriptome / transcriptomics；已改为 `spatial transcriptom*`。
3. **期刊定向通道检索词不加引号、不限字段**：`single nucleus OR blue light` 被 PubMed 拆词并在全部字段（含作者单位）匹配；现统一 `"短语"[Title/Abstract]`。
4. **期刊定向通道 `--max` 无效**（写死 50）。
5. **逐篇 efetch**：几百个候选就是几百次请求，线上大量运行被超时杀掉；现每批 100 篇，并在抓取前跳过已在库的 PMID。
6. **无限速/无重试**：NCBI 429 被当作"0 结果"；现统一限速（有 API key 时 10 次/秒）、指数退避重试，全部检索式失败时退出码 4。
7. 多源通道每个查询都调用 PubMed 但**结果被丢弃**，白耗配额；已移除。Crossref 年份只读 `published-print`（常为空），已加回退。
8. 联系邮箱写死为占位地址（Unpaywall 会拒绝）；改为 `KB_CONTACT_EMAIL` / 配置项。

### 去重
9. **DOI 区分大小写比较**：PubMed 给 `10.1111/NPH.x`、Crossref 给 `10.1111/nph.x`，同一篇建两页。现在 DOI 归一化（小写、去 `https://doi.org/` 前缀、修正已知导入事故），并加 PMID、标题两重键。
10. 统计报表新增"疑似重复"清单（`reports/stats/duplicates.csv`），存量重复可用 `tools/merge_exact_duplicates.py` 合并。

### 入库闸门与页面
11. **"含植物"判定几乎恒真**：物种词表用子串匹配，`fig`⊂figure、`tea`⊂instead、`pea`⊂appear、`pine`⊂spine。改为整词匹配。
12. 期刊通道写页面用 `title: {标题[:80]}` 未转义，**标题含冒号即写坏 YAML**；且不写 `themes`。统一模板后修复。
13. 三条通道闸门顺序、"文本不足"处理不一致；统一为：DOI → 去重 → 期刊 → 植物词 → 主题过滤 → 八主题 → 研究对象纯度。
14. 论文页 frontmatter 新增 `journal`、`year`、`pub_types`、`journal_tier`（下游 `article_kind`、`deep_curate_all` 本就读取 `journal:`，此前读不到）。
15. `raw/articles/` 不存在时首次导入崩溃。

### 流水线编排
16. `--only phase4_fulltext` 等定向补跑时当日页面集合为空，阶段被静默跳过；现与 `--from` 一样从磁盘重建。
17. 多源候选文件写进代码目录 `scripts/` 并被 git 提交；移到 `$KB_BASE/.pipeline_state/`。
18. `git push` 校验写死 `origin/main`（分支叫 master 即恒失败）；改为比较上游 `@{u}`。
19. 推送代理默认强行设为"WSL 网关:7897"（个人机器配置），换机器必失败；改为 `KB_GIT_PROXY` 显式开启。
20. 只要存在 `/usr/bin/python3` 就强制用它跑 PDF 阶段，即使当前 venv 已装 PyMuPDF；改为优先当前解释器，`KB_PDF_PYTHON` 可覆盖。`requirements.txt` 补上 PyMuPDF，去掉未使用的 bs4/lxml。
21. 预检新增：检索配置有效性、联系邮箱缺失提醒、未设 `KB_BASE` 提醒。
22. `batch_relationships_v2.py` 在新知识库（无 `index.md` / 无证据）上崩溃；已修。

## 三、新增产出

- **`scripts/literature_stats.py` → `reports/literature_stats.md` + `reports/stats/*.csv`**
  总览（篇数、期刊数、全文率、提炼率、核心刊占比）、按八主题、按期刊 Top 40（★ 核心刊、主要主题）、按年份、每月入库趋势、按来源、物种 Top 25、疑似重复；CSV 含每篇明细与"期刊 × 主题"矩阵，可直接用 Excel 透视。
- **`scripts/knowledge_digest.py` → `reports/knowledge_digest.md` + `reports/digest/<主题>.md`**
  每个领域：规模、研究物种、高频基因/化合物（按支持论文数）、证据强度结构（因果级证据占比）、代表性结论（强证据优先、每篇最多 1 条、附 `[[来源]]`）、近期新增文献。
- 两者作为新阶段 `phase8_9_stats` 接入每日流水线，也可单独运行。

## 四、行为变化（升级时请留意）

| 变化 | 影响 | 如需旧行为 |
|---|---|---|
| 日期口径 edat | 每日候选会比以前多（以前漏掉的） | `retrieval.date_field: pdat` |
| 植物词整词匹配 | 纯靠子串误命中的非植物文献会在 `not_plant` 桶被拒 | — |
| 无摘要/文本过短的候选一律拒收 | PubMed 通道与多源通道口径一致 | — |
| 多源通道默认只用 Crossref，回溯 30 天（原 365 天） | 请求量大幅下降 | `KB_MULTISOURCE`、`retrieval.multisource_lookback_days` |
| 期刊通道 id 文件移到 `.pipeline_state/` | git 不再提交它 | — |
| 新论文页 slug 规则不变（`daily-<pmid>` / `ms-<doi>`） | 与存量页面兼容 | — |

## 五、验证情况

- `python3 -m pytest tests -q`：22 项全部通过（离线）。
- 用夹具构造的临时知识库跑通：导入 → 隔离 → 深度提炼（XML 全文）→ 证据 → 关系 → 综合/假说 → 统计 → 知识梳理 → 自检。
- **未在真实网络和你的真实知识库上运行**（构建环境无法访问 NCBI/Crossref）。首次部署建议：
  1. `bash scripts/daily_pipeline.sh --check`
  2. `bash scripts/daily_pipeline.sh --no-git --lookback-days 2`，看 `daily_report.md` 漏斗与 `reports/`；
  3. `python3 scripts/literature_stats.py` 对存量库出一次报表，核对"疑似重复"后再决定是否合并。

---

# 第二轮（2026-12-13）：针对客观评价中的问题

## 一、合规：移除 Sci-Hub 通道
删除 `fill_missing_pdfs.py`（默认开启 Sci-Hub 兜底）及 `archive/` 下 5 个调用它的批处理脚本，流水线去掉
`phase4b_fallback` 阶段与 `--allow-scihub` 开关。全文只走 Europe PMC / Unpaywall / OpenAlex 等合法开放获取渠道。
测试 `test_scihub_removed` 防止回流。

## 二、闸门：从"出事故补规则"到"用标注样本量化"
- `scripts/scope_gate.py`：期刊 / 植物 / 主题过滤 / 八主题 / 研究对象 五层判定的唯一入口；`decide()` 供导入，
  `evaluate()` 不短路、给出每层结论供评测。`paper_intake.admit()` 只做 DOI 与去重，内容判定全部委托它。
- `tools/eval_gates.py`：输入标注 CSV（title/abstract/journal/label），输出 P/R/F1、逐层误杀与拦截、误判清单。
- `tools/sample_for_labeling.py`：从真实库抽样待标注；新增 `.pipeline_state/rejects-YYYY-MM.jsonl` 记录每条内容层拒收，
  使"被拒的文献"也能被抽样复核（以前拒收只打印在日志里）。
- 种子样本 `tests/fixtures/gate_labels_seed.csv`（24 条，人工构造）。**它只用于回归测试，不代表真实准确率**。
  评测立刻发现一个真实漏洞：`Power plant emissions…` 因 "plant" 整词命中而通过全部五层。已在
  `species_registry` 加非生物学 "plant" 用法过滤（power/treatment/nuclear… plant），种子集 F1 0.963 → 1.000。

## 三、知识梳理（重点）
| 问题（评价中指出） | 现在 |
|---|---|
| "核心发现"靠信号词挑句子，分不清本文证明、作者推测与引用前人 | `llm_extract.py`：Claude 输出结构化论断 + `status` + 证据类型 + 逐字引句；引句不是原文子串即丢弃 |
| 证据类型靠关键词二次猜测 | LLM 按全文判定；关键词判定保留为 `evidence_type_prior` 便于对照；`--reclassify-types` 不覆盖 LLM 页 |
| 推测性句子进入证据池 | 只有 demonstrated 进入 `### 核心发现` 生成证据；推测/背景单列，不生成证据 |
| 综合页只是统计，没有"共识/争议/未解问题" | `knowledge_synthesis.py` → `reports/synthesis/<主题>.md`：共识（≥2 篇独立证明）、冲突（不同论文相反结论）、开放问题，每条附 `[[论文]]` 与原文引句 |
| LLM 归纳可能编造 | 模型只能引用论断编号；本地校验编号存在、共识 ≥2 篇且全为 demonstrated、冲突双方不同源，不合格条目丢弃并在页尾计数 |
| 共现假说层模板化、证据弱 | 默认冻结（`knowledge.hypotheses: frozen`），自检相应跳过；由"开放问题"替代 |
| 知识点梳理混入非结论句 | digest 的代表性结论只取"本文证明"，推测单列"待验证"，并链接到综述页 |

无 Anthropic 凭据时一切退回原行为（正则抽取 + 规则法综述），预检会给出提示。LLM 设置见 `config/search.yaml` 的 `llm:` 段；
`KB_LLM=off` 可临时关闭。成本控制：每次运行最多 `max_papers_per_run` 篇（默认 40），结果按 DOI+全文哈希缓存。
已开启服务端 fallbacks：模型因安全分类器拒答时由服务端换模型重试，仍拒答则该篇退回正则。

## 四、检索与期刊
- `tools/validate_journals.py`：逐个核心期刊查 NLM Catalog，得到 ISSN、MedlineTA；`--write` 写 `config/journal_issn.json`，
  期刊通道对已解析的期刊改用 `"ISSN"[is]` 检索（刊名写法不符时不再静默 0 命中）。`journals.core` 也可直接写 `{name, issn}`。
- `tools/compare_retrieval.py`：edat vs pdat（或任意两种口径）逐主题命中数与差集，只读。
- `tools/compare_runs.py`：两个日期或两个知识库的统计快照与漏斗对比；为此 `literature_stats` 每日留档
  `reports/stats/history/summary-<date>.json`，`daily_update` 落盘 `.pipeline_state/funnel/<date>.json`。

## 五、性能：SQLite 增量缓存
`scripts/kb_index.py`：kb_scan 的解析结果按（路径, mtime, size）缓存到 `.pipeline_state/kb.sqlite`，未变的文件不再重复解析；
Markdown 仍是唯一事实来源，删掉缓存即可重建（`KB_INDEX=off` 关闭）。附带 `papers` / `evidence` 视图可直接 SQL 查询。

## 六、验证情况与仍需真实数据确认的事项
- 离线测试 37 项全部通过；夹具知识库上跑通：LLM 抽取（假客户端）→ 核心发现/推测分栏 → 证据页带 `extraction: llm`、
  引句与 LLM 证据类型 → 知识梳理 → 知识综述 → 自检 18 项 PASS。
- **以下必须在真实网络和你的知识库上确认**（构建环境访问不了 NCBI 与 Anthropic API）：
  1. LLM 抽取质量：抽 30 篇对照原文核对 status 与证据类型；看 `Extraction: LLM x / regex y（丢弃 z 条）` 的丢弃率，
     丢弃率高说明引句校验对 PDF 断行仍太严。
  2. 成本：单篇约等于全文长度的输入 token；先用 `max_papers_per_run: 10` 跑几天再放开。
  3. 闸门真实准确率：用 `sample_for_labeling.py --n 100` 抽 200 条人工标注，再跑 `eval_gates.py`；种子集的 1.0 没有意义。
  4. `validate_journals.py` 对 114 个核心期刊的解析结果：`ambiguous`/`not_found` 需人工在 config 写 ISSN。
  5. `compare_retrieval.py --days 7`：确认 edat 相比 pdat 只增不减（only_pdat 应接近 0）。
  6. 规则法综述的"冲突"只看动词极性，误报会有，建议有凭据后用 LLM 综述。

---

# 第三轮（2026-12-13）：真实库统计暴露的数据问题

在真实库（论文 7785 / 证据 18440）上只跑 `phase8_9_stats` 后发现的问题及处理：

| 问题 | 处理 |
|---|---|
| 激素主题"最新年份 = 2031" | `kb_scan` 只接受 1900 ~ 今年+1 的年份，其余视为缺失（原值保留为 `year_raw`），统计总览新增"年份缺失 / 异常"计数 |
| 期刊未知 3041 篇（39%）、年份缺失/异常 | 新工具 `tools/backfill_metadata.py`：有 PMID 的批量查 PubMed，只有 DOI 的查 Crossref；只补 frontmatter 的 `journal` / `year` 并写 `metadata_backfill` 来源记录；已有期刊名不覆盖；来源给出的年份也不合理时不写，列入报告。默认预演，`--apply` 前自动打包备份到 `_review/backup/` |
| 未归属八主题 2290 篇（29%） | 新报告 `reports/theme_gaps.md`（`scripts/theme_gaps.py`，已并入 phase8_9_stats）：未归属原因分布、期刊富集、高频富集词；对每个词看它在已归属文献里集中于哪个主题，给出"加入某主题关键词"或"八主题外方向（候选新主题/明确划为主题外）"建议，附示例标题。词表本身没有自动改——改 `themes.py` 需要你按报告判断 |
| LLM 抽取 0 条 | 不是缺陷：未配置凭据时按设计退回正则。配置 `ant auth login` 或 `ANTHROPIC_API_KEY` 后，下次深度提炼的新文献会走 LLM；存量论文需要重跑深度提炼才有结构化论断 |
| 只跑统计也显示"新增 1 篇" | 原因：`--only` 补跑时把"当日已有页面"当成了新增。现在"本次新增"只按运行前后磁盘页面之差计算，补跑处理的当日页面单独显示为"补跑处理当日已有页面 N 篇"；提交信息同步使用新口径 |

建议操作顺序：
1. `python tools/backfill_metadata.py --limit 200` 预演，看 `_review/metadata_backfill_<日期>.tsv`；
2. 没问题再全量 `--apply`（PubMed 批量 200 条/次，Crossref 逐条，三千篇约需十几分钟）；
3. 重跑 `--only phase8_9_stats`，看期刊未知与年份异常是否下降，再读 `reports/theme_gaps.md` 决定词表改动。

---

# 第四轮（2026-12-14）：真实运行的编排与自检缺陷

| # | 问题（定位） | 修复 |
|---|---|---|
| ① | 收尾先 `log.close()` 再在推送失败分支 `log.error()` → `ValueError: I/O operation on closed file`，"跑完但没推上去"变成进程崩溃 | 退出码与结论在关闭日志**之前**确定并写出（最后一行固定为 `结论：…（exit=N）`）；`RunLogger` 关闭后置空句柄，日志写入失败不再抛错。推送失败改用独立退出码 **5**（知识工作已完成、仅未进远端），与阶段失败（1）区分 |
| ② | 提交白名单漏路径（提交后仍有 59 项未提交） | 改为"提交全部变更 + 显式排除清单"（`GIT_EXCLUDE`：`.pipeline_state/`、`logs/`、`*.tmp`、`*.lock`、`*.sqlite`、`_review/backup/` 等运行时文件；PDF 等仍由知识库 `.gitignore` 管）。用 `git status -z` 取路径，中文/空格路径不会被转义漏掉。提交后排除清单外仍有残留就记降级并列出路径 |
| ② | push 无重试 | 失败后按 15s、60s 重试两次（`KB_GIT_PUSH_RETRY_DELAYS` 可调）；远端有新提交（non-fast-forward）时不重试，直接提示先 `git pull --rebase` |
| ③ | 自检"运行健康 FAIL（综合页刷新后仍有不自洽）"与"综合页/假说页证据一致 PASS（正文未重建 0）"并存 | 后者只比对假说页证据数（假说冻结后恒为空），从不检查 phase7 判定的问题。改名"综合页自洽（与 phase7 同口径）"，直接调用 `batch_synthesis.page_consistency_issues`；核心主题页缺失算 FAIL；文案写成"数字/占位符不自洽 x 页；正文仍是旧版（body_status 非 rebuilt-*）y 页" |
| ③ | 含糊指标默认 PASS | 自检结果增加 **UNKNOWN**（算不出来，计入失败）与 **N/A**（本次不涉及，不计失败也不显示 PASS）。"没有综合页""关系层目录不存在"改为 UNKNOWN；"假说冻结""今日未导入"改为 N/A |
| ④ | 日报计数"写入 30 vs 磁盘 28，差 −2"长期 FAIL | 差额来自写入后被 phase5_5/5_6 隔离到 `_review/archive/` 的页面，旧检查只数 `concepts/papers/`。现在对账"写入 = 在库当日页面（含顶层 daily-*.md）+ 当日隔离（非植物 / 非八主题）"，只有无法解释的缺口才 FAIL |
| ⑤ | 无联系邮箱 / 无 LLM 只是一行 warn | 预检输出醒目的"能力受限"块，逐项写明影响与设置命令；自检新增"能力配置"项：未设联系邮箱判 FAIL（Unpaywall 通道实际关闭），LLM 状态写入说明 |

## 提高深度上限：两项配置（建议今天就做）

```bash
# 1) 联系邮箱 —— 打开 Unpaywall OA 通道（全文率上限的主要瓶颈）
export KB_CONTACT_EMAIL=you@your-institution.edu      # 写进 cron / 计划任务的环境
#   或 config/search.yaml 顶层：contact_email: you@your-institution.edu

# 2) LLM 抽取 —— 区分"本文证明/作者推测"，启用 LLM 综述
pip install anthropic
ant auth login            # 或 export ANTHROPIC_API_KEY=sk-ant-...
#   先把 config/search.yaml 的 llm.max_papers_per_run 设为 10 试跑几天
bash scripts/daily_pipeline.sh --check   # "能力受限"块应消失
```

## 元数据回填正式运行（期刊未知 38%、年份缺失 43%）

磁盘已有 8.4 GB 余量：回填只改 frontmatter，备份包只含被改动的页面（预计几十 MB）。

```bash
export KB_BASE=/mnt/g/hermes_obsidian/hermes KB_CONTACT_EMAIL=you@your-institution.edu NCBI_API_KEY=...
cd <代码目录>
python3 tools/backfill_metadata.py --limit 300                 # 1. 预演，看 _review/metadata_backfill_<日期>.tsv
python3 tools/backfill_metadata.py --only journal --apply      # 2. 先补期刊（PubMed 批量 200 条/次，快）
python3 tools/backfill_metadata.py --only year --apply         # 3. 再补年份
bash scripts/daily_pipeline.sh --only phase8_9_stats --no-git  # 4. 重出报表，看"期刊未知 / 年份缺失"下降多少
cd $KB_BASE && git add -A concepts && git commit -m "metadata backfill"   # 5. 单独一次提交，便于回滚
```

- 每次 `--apply` 先把将改动的页面打包到 `_review/backup/metadata_backfill_<日期>_<时间>.tar.gz`，解包覆盖即可回滚。
- 中断后直接重跑：已补好的页面不再需要回填，会被自动跳过。
- 预计耗时：有 PMID 的页面几分钟；只有 DOI 的走 Crossref，每条间隔 0.1 s（`KB_CROSSREF_GAP`），3000 条约 10–15 分钟。
- 报告里 `not_found`（来源也没有）与 `source_implausible`（来源年份也离谱）需要人工处理。
- "物种占位 50%"不在这个工具范围内：物种来自深度提炼。第五轮的摘要级提炼会按"题目 + 摘要"补上无全文论文的物种。

---

# 第五轮（2026-12-14）：全文获取（重点）+ 无全文时的降级

起因：真实库全文只有 28.5%。没有全文就没有深度提炼，后面的证据、物种、综述都会跟着退化。
原则不变：**只走合法渠道**（开放获取、预印本、出版商 TDM、你本人的机构订阅），Sci-Hub 不恢复。

## 一、旧全文流程的问题

| # | 问题 | 后果 |
|---|---|---|
| 1 | 只对**当天新增**的 DOI 尝试一次 | 约 5500 篇存量缺口从来不会再试 |
| 2 | `oa_locate`：Unpaywall 查询失败（无邮箱时 422）也写 `unpaywall_checked=True` | 配好邮箱以后，这些 DOI 也永远不会再查 Unpaywall |
| 3 | `fetch_epmc_fulltext`：`no_pmc` 记为永久失败 | PMC 收录常有 6~12 个月禁运期，过期后本可拿到 |
| 4 | 没有预印本、Crossref TDM、机构订阅通道 | 订阅期刊只能放弃 |
| 5 | 无全文的论文完全不提炼 | 约 70% 的论文没有核心发现，不生成证据，物种停在占位 |

## 二、改了什么

| 模块 | 内容 |
|---|---|
| `scripts/fulltext_locate.py`（新） | 统一定位器，按顺序尝试：Europe PMC XML → Unpaywall → OpenAlex（全部 locations，含仓储与预印本）→ bioRxiv/medRxiv（正式 DOI 反查预印本，优先 JATS XML，否则全文 PDF）→ Crossref TDM 链接（`intended-application=text-mining`，可带出版商令牌；PDF 或 XML 都收）→ 机构订阅（可选）。拿到第一份合格全文即停。PDF 必须通过一致性校验：前 3 页出现该 DOI，或标题中大部分实词出现，否则记 `pdf_mismatch` 不入库。这条是为了防止落地页解析拿到别的论文或补充材料 |
| 台账 `raw/papers/maps/fulltext_ledger.json` | 每个 DOI × 通道记录原因、日期和下次复查日。复查间隔：无 OA 版本 45 天；PMC 未收录 60 天；不在 bioRxiv 或没有 TDM 链接 90 天；PDF 不符 30 天；网络错误或限流 2 天。缺配置（无邮箱、未配机构访问）不记日期，配好后立即补查。间隔可在 `config fulltext.recheck_days` 里覆盖 |
| 来源登记 `raw/papers/maps/fulltext_sources.tsv` | 记录每份全文来自哪个通道、哪个 URL，供缺口报告按通道归因、跨运行对比增益 |
| `phase4_fulltext` | 当日新增论文改走统一定位器，取代原来的 `fetch_epmc_fulltext` + `oa_locate` 两段 |
| **`phase4d_backlog`（新阶段）** | 每次运行做三件事：① 投放目录入库；② 从存量缺口里挑出"到期可重试"的论文，按预算（`config fulltext.backlog_daily`，默认 200）尝试，核心期刊和新论文优先；③ 新拿到全文的论文用确定的 DOI→页面→文件映射立即深度提炼。这一阶段不依赖"当天有没有新文献" |
| `scripts/fulltext_inbox.py`（新） | 投放目录 `raw/papers/inbox/`，以及 `KB_FULLTEXT_INBOX` 指定的外部目录（如 Zotero storage）。识别顺序：文件名里的 DOI（`/` 可写作 `_` 或 `%2F`）→ PDF 内文中的 DOI → 首页包含库内论文的完整标题。库内目录的文件入库后移到 `_ingested/`；外部目录只复制，按内容哈希记账。匹配不上的列在 `_review/inbox_unmatched.tsv` |
| 机构订阅通道 | 三种配置：`KB_EZPROXY_PREFIX`、`KB_FULLTEXT_COOKIES`（浏览器导出的 cookies.txt）、`KB_FULLTEXT_PROXY`。流程是解析 doi.org 落地页 → 取 `citation_pdf_url` → 下载并校验。默认每次请求间隔 ≥5 秒、每日上限 60 篇。凭据只从环境变量读取，不写进配置或仓库 |
| `scripts/fulltext_gaps.py`（新，接入 `phase8_9_stats`） | 生成 `reports/fulltext_gaps.md`，包括：覆盖率、各通道贡献、每篇缺失原因及补救路径、缺口集中的出版商（附 TDM 申请建议）、各主题全文率、优先手动获取清单（附 doi.org 链接和机构代理链接）。另外生成 `stats/fulltext_todo.csv`，以及每日快照 `stats/history/fulltext_coverage-<日期>.json` |
| 旧脚本修正 | `oa_locate`：只有查询成功才记"已查"，占位邮箱不再发请求。`fetch_epmc_fulltext`：失败缓存超过 60 天自动失效（`KB_EPMC_FAIL_TTL_DAYS`），无日期的旧记录视为已过期 |

## 三、下游降级：只有摘要的论文

| 层 | 处理 |
|---|---|
| **`phase5b_abstract_curate`（新阶段，`scripts/abstract_curate.py`）** | 处理"无全文且未提炼"的论文。页面缺英文摘要但有 PMID 时，先从 PubMed 补回 `## 摘要`（真实库约 1400 页缺摘要段）。然后抽取 1~4 条结论句：LLM 可用时用与全文相同的 schema，引句必须是摘要原文；否则用规则，比全文版多认 "Here we show / Our results suggest" 等摘要句式，并排除 "However / previously / remains unclear" 这类背景句。物种按"题目 + 摘要"识别，写入 `**来源类型**: 摘要` 和 `curation_level: abstract`。每次上限由 `config fulltext.abstract_curate_max` 控制，默认 800 |
| 证据层 | 摘要级论文的证据带 `evidence_level: "abstract"` |
| 知识综述 | 引用处标"摘要级"；页首写明摘要级论断条数；只由摘要级论断支持的共识注明"（⚠ 仅摘要级支持，待全文核实）" |
| 知识点梳理 | 代表性结论优先选全文级证据，摘要级的标【摘要级】，并写明摘要级证据的条数 |
| 统计报表 | 新增一行"其中仅摘要级（无全文）" |
| 全文到位后 | `deep_curate_all` 整段覆盖，`curation_level` 改为 `fulltext`。没有 LLM 时会删除摘要级 sidecar，避免旧论断冒充全文论断 |

## 四、自检与预检

- **自检新增"全文通道运转"项。** 存量补齐从未运行或超过 3 天未运行时判 FAIL。这一项只检查流程是否在跑；覆盖率高低受订阅限制，不算故障，因此只写入说明，内容包括覆盖率、各通道来源、摘要级篇数。
- **预检"能力受限"块新增一条"订阅期刊没有全文通道"。** 条件是机构访问、TDM 令牌、外部投放目录都没配置，并且投放目录为空。

## 五、增益怎么量（构建环境访问不了这些 API，下面的数要在你的机器上跑）

已验证：64 项离线测试通过（新增 17 项），HTTP 全部用假对象，覆盖每个通道的成功和失败路径、复查日期、PDF 一致性校验、投放目录三种匹配方式、摘要级提炼→证据标注→全文覆盖的完整链路、缺口报告。另外在一个临时库上实际跑了一遍 `phase4d_backlog → phase5b → phase8_9_stats`：网络被拒时各通道记 `net_*`，2 天后重试，流程正常结束。

**未验证：** 各通道在真实网络上的命中率。建议按这个顺序实测：

```bash
export KB_BASE=/mnt/g/hermes_obsidian/hermes
python3 scripts/fulltext_gaps.py                             # 0. 基线：记下"有全文"与原因分布
export KB_CONTACT_EMAIL=you@your-institution.edu             # 1. 打开 Unpaywall
python3 scripts/fulltext_locate.py --backlog --budget 100    # 2. 试跑 100 篇：末尾打印"新获全文 N"、各通道 +n、未获原因 Top 10
python3 scripts/fulltext_gaps.py                             # 3. 对比覆盖率；第六节就是手动获取清单
# 4. 按清单从图书馆下载若干篇放进 $KB_BASE/raw/papers/inbox/，然后：
python3 scripts/fulltext_inbox.py --dry-run                  #    看能匹配几篇
bash scripts/daily_pipeline.sh --only phase4d_backlog,phase5b_abstract_curate,phase6_evidence,phase8_9_stats --no-git
python3 tools/compare_runs.py --dates <基线日期> <今天>       # 5. totals 里 fulltext / curated / curated_abstract 的变化
```

可以确定的结构性增益：

- 存量缺口从"永不重试"变成按预算轮询。每天 200 篇，约 4 周轮完一遍，之后按复查间隔滚动。
- 有英文摘要的未提炼论文全部进入摘要级提炼，每次 800 篇，几次运行就能覆盖完。

摘要级提炼能抽出结论句的比例，取决于摘要的写法。测试夹具里 4 条摘要有 2 条抽到，样本太小，不代表真实比例；实际以运行日志里的"写入 / 摘要无结论句"计数为准。

## 六、需要你决定或配合的事

1. **联系邮箱**：这仍然是成本最低的一步。不设置的话，Unpaywall 整个通道都会跳过。
2. **机构访问方式**：最省事的是投放目录，零配置。全自动可以用 EZproxy 加 cookies。使用前请确认学校订阅许可是否允许程序化下载；不允许的话，只用投放目录手动放文件。
3. **TDM 令牌**：缺口集中在 Elsevier 或 Wiley 时，可以申请出版商的 TDM 令牌，许多机构的订阅包含 TDM 权利。具体哪个出版商缺口最多，见报告第四节。

---

# 第六轮（2026-12-14）：第五轮真实运行暴露的 7 个问题

| # | 现象（你的报告） | 原因 | 修复 |
|---|---|---|---|
| ① | `phase4d_backlog` 跑满 90 分钟超时、净收益 0 篇，占整轮 82% 时长 | 有四个原因叠在一起。① 200 篇 × 6 通道是串行的，每个请求超时 40 秒。② 没设邮箱时 Unpaywall 被记为"跳过但随时可重试"，于是每篇论文永远处于"到期"状态，都会被选中。③ 一直没有收获也不停。④ 网络或限流错误也不会让该通道停下 | 1. 本次不可用的通道直接不试（无邮箱时不走 Unpaywall，未配置时不走机构通道），挑选到期论文也只看可用通道<br>2. 6 线程并发，单次请求超时降到 20 秒（`KB_FULLTEXT_TIMEOUT`）<br>3. 每个通道设本次尝试上限（`channel_budget`）<br>4. **熔断**：某通道连续 8 次网络、限流或 403 错误，本次就停用它<br>5. **早停**：处理 60 篇仍 0 收获，就停止本次<br>6. **总时限** 20 分钟（`max_minutes`）；外层超时只作兜底<br>7. 进度每 10 篇打印一行（各通道 尝试/命中），结束时写明停止原因<br>以上参数都在 `config fulltext` 里 |
| ② | 长阶段完全静默，90 分钟日志里没有一行进度 | `run_cmd` 用 `subprocess.run(stdout=PIPE)`，输出整体缓冲，结束后才回放 | 改为 `Popen` 逐行读取：<br>· 每行实时写入 `<阶段>.out`（可以 `tail -f`）<br>· 每 5 秒至多转写 1 行到 `pipeline.log`（行首 `│`）<br>· 无输出时每 2 分钟一行心跳（已运行多久、最后一行内容）<br>· 超时时写明最后一行输出<br>· 子进程强制设 `PYTHONUNBUFFERED=1` |
| ③ | "能力配置"每天 FAIL，会把真报警淹掉 | 把"可选能力未配置"当成了故障 | 自检新增 **CONFIG** 状态：会显示、会进日报，但不计入失败，也不触发顶部横幅。无联系邮箱或无 LLM 时返回 CONFIG，两者都具备时 PASS |
| ④ | 日报计数还有 +2 | 写入数由各通道各自上报：PubMed 写在 `daily_runs/*.md` 里，多源和期刊通道只写在日志里。自检拿这个数和磁盘对账，两边口径不一致（daily 与 multisource 的计数有重叠） | 改在生成端修：唯一的写页函数 `paper_intake.write_paper_page` 每写一页，就把 slug 和来源登记到 `_review/daily_runs/<日期>_written.tsv`。自检按 slug 去重后逐篇对账：当日写入 = 在库 + 已隔离（任何 `_review/archive/*`），其余列为"去向不明"并给出例子。旧的计数行不再参与计算 |
| ⑤ | 翻译 0/28，阶段却 `exit=0` | 脚本 0 成功也返回 0 | 1. MyMemory 连续 5 次失败就熔断，不再逐条空打<br>2. 有 LLM 凭据时，剩余标题一次请求批量翻译作后备（译文同样经过 `looks_translated` 校验）<br>3. 待译标题全部失败时以 **exit=3** 退出，流水线记降级"标题翻译 0 成功" |
| ⑥ | 物种 44.5% 为占位 | 物种只按"题目 + 摘要"判定（全文兜底的错误率太高，早已停用），而很多页面没有摘要 | 低成本改进：`phase5b` 对"已提炼但物种为占位"的页面（每次最多 1000 篇，`species_refresh_max`），先按 PMID 从 PubMed 补回摘要，再跑同一套物种识别；仍然识别不出的保持占位，不猜 |
| ⑦ | 1427 项未提交，最后提交停在 08:37，那次 push 失败 | 没有你的现场，无法断定是哪一种，最可能是以下几种叠加：① 第五轮的长运行被外层定时器杀掉，没走到 git 阶段；② 之后的手动运行带了 `--no-git` 或 `--only`；③ 被杀进程留下的 `.git/index.lock` 让之后每次 `git add` 都失败；④ 08:37 推送失败时远端领先、凭据过期或网络问题 | 1. 新增 `tools/git_doctor.py`，逐项查以上原因，并给出不丢数据的恢复步骤<br>2. `git_commit` 遇到失效锁（超过 10 分钟且没有 git 进程）时自动清除；锁仍有效时记降级<br>3. `--no-git` 运行结束时提示"有 N 项未提交"<br>4. 超过 3000 项的报错改为指向 `git_doctor --commit` |

## 版本化恢复步骤（在你的机器上，按顺序；都不会丢弃改动）

```bash
export KB_BASE=/mnt/g/hermes_obsidian/hermes
cd <代码目录>
python3 tools/git_doctor.py --fetch          # 1. 体检：锁文件、被杀/未提交的运行、推送失败类型、领先/落后、积压分布
python3 tools/git_doctor.py --clear-lock     # 2. 只有体检报告了"遗留的 index.lock"才需要
python3 tools/git_doctor.py --commit         # 3. 积压改动按顶层目录分批做本地提交（concepts / evidence / reports …各一个），
                                             #    运行日志与缓存按排除清单不提交；任何一批都可单独 git revert
git -C "$KB_BASE" pull --rebase              # 4. 只有体检报告"远端有本地没有的提交"才需要；有冲突就停下手工处理
git -C "$KB_BASE" push                       # 5. 推送；还失败就重跑第 1 步看失败类型（认证 / 网络 / 体积）
```

做完后"运行健康"里的旧推送失败会在下一次正常运行后消失：那一项读的是最近一次运行的 summary。

## 验证

- 76 项离线测试通过（新增 12 项）。覆盖：0 收获早停、不可用通道不试、单通道熔断不影响其他通道、通道预算、总时限、并发提速、挑选论文只看可用通道、`run_cmd` 实时转写与超时、跨通道写入底账对账（重复、隔离、去向不明）、翻译熔断与 exit=3、物种占位重识别、`git_doctor`（失效锁、被杀运行、远端领先、分批提交且不提交日志）。
- 在临时库上跑了 `phase4d_backlog → phase5b → phase9_translate`：网络全部被拒时，存量补齐 1.8 秒结束（第五轮的实现会逐条等待超时）。
- 真实网络下的命中率仍需你实测，命令见第五轮第五节。现在 `fulltext_locate.py` 结束时会打印各通道的"尝试/命中"和停止原因，能直接看出哪条通道值得留。

---

# 第七轮（2026-12-14）：出版商文章页 PDF 通道

你的反馈：“大部分期刊在官网文献页面都有 PDF 的下载接口”。确实如此。之前的定位器只走开放获取 API（Europe PMC、Unpaywall、OpenAlex 等），没有直接去出版商文章页取 PDF，所以在校园网下本来能下的订阅期刊也被记成了“无开放获取版本”。这一轮补上这条通道。

## 一、怎么取

新通道名为 `publisher`，放在 Crossref TDM 之后、机构通道之前，已写进 `config fulltext.channels`。每篇论文按下面四步走：

1. **DOI → 文章页地址**：调用 doi.org 的句柄 API，只问地址，不访问出版商；取不到时退回 `https://doi.org/<DOI>` 跳转。
2. **文章页 → PDF 地址**：
   - 先读页面元数据 `citation_pdf_url`，Highwire/Google Scholar 标准，Wiley、Springer、Nature、OUP、Elsevier、Frontiers、MDPI、PNAS、ASPB 等都提供。
   - 没有元数据时，按出版商地址规则生成候选：
     - Wiley：`/doi/pdfdirect/`
     - Springer：`/content/pdf/<DOI>.pdf`
     - Nature：`/articles/<id>.pdf`
     - BMC：`/counter/pdf/`
     - Frontiers / MDPI：`/pdf`
     - ScienceDirect：`pdfft`
     - Atypon 平台（PNAS、Science、ACS、T&F、APS、Annual Reviews 等）：`/doi/pdf/`
3. **下载**：用你本人的访问权限。
   - 默认是本机网络，在校园网或 VPN 下就带着学校的 IP 授权，并保留会话 cookies，因为多数出版商要求先打开文章页、再在同一会话里下载 PDF。
   - 配置了 `KB_FULLTEXT_COOKIES`、`KB_FULLTEXT_PROXY` 或 `KB_EZPROXY_PREFIX` 时一并使用。EZproxy 改写后的域名（如 `onlinelibrary-wiley-com.ezproxy…`）也能套用上面的规则。
4. **校验**：PDF 前 3 页必须出现该 DOI 或标题的大部分实词，否则记 `pdf_mismatch`，不入库。

## 二、规矩（只用你合法的访问权限，不绕过任何限制）

| 项目 | 做法 |
|---|---|
| 限速 | 同一域名请求间隔 ≥5 秒（`KB_PUBLISHER_GAP`），每域名每次运行 ≤40 次（`KB_PUBLISHER_DOMAIN_MAX`）。不同出版商可以并行，同一出版商严格串行 |
| robots.txt | 每个域名读一次，不允许的路径不访问，记 `robots_disallow`，90 天后再看 |
| 验证码 / 机器人挑战 | 只退避：该域名本次运行停用，14 天后再试。不换 UA、不重试、不用任何绕过手段。文章页里只是嵌了 reCAPTCHA 脚本（评论区常见）的正常页面不算挑战 |
| 403 | 同一域名连续 3 次 403，本次停用该域名 |
| 断网 / 超时 | 照常触发整条通道的熔断（第六轮机制）；单个域名的失败不会停掉整条通道 |
| 预算 | `channel_budget.publisher: 150`，另受第六轮的总时限 20 分钟和 0 收获早停约束 |
| Sci-Hub | 不使用 |

## 三、失败原因与缺口报告

台账（`fulltext_ledger.json`）里出版商通道的原因带域名，如 `paywall_html@onlinelibrary.wiley.com`。

`reports/fulltext_gaps.md` 有两处变化：

- **第三节**新增 5 类原因，每类附补救路径：
  - 出版商页：付费墙（当前网络无订阅权限）
  - 出版商页：机器人验证（已退避）
  - 出版商页：robots.txt 不允许
  - 出版商页：403 拒绝访问
  - 出版商页：页面上没找到 PDF 链接
- **第四节**新增“出版商文章页通道（按域名）”表，列出每个域名的 成功 / 付费墙 / 403 / 验证码 / robots 禁止 / 无 PDF 链接 / 其他。看这张表就知道：
  - 哪家出版商你们学校有订阅；
  - 哪家需要换到校园网或 VPN；
  - 哪家只能在浏览器里手动下载后放进投放目录。

复查间隔如下：

| 原因 | 复查间隔 |
|---|---|
| 付费墙 | 60 天（换了网络环境可用 `--force` 立即重试） |
| 验证码 | 14 天 |
| robots 禁止 | 90 天 |
| 域名本次上限 / 本次停用 | 下次运行就继续 |

## 四、在你的机器上怎么测

```bash
export KB_BASE=/mnt/g/hermes_obsidian/hermes
cd <代码目录>
# 0. 连上校园网或 VPN（或设置 KB_FULLTEXT_COOKIES=~/cookies.txt / KB_EZPROXY_PREFIX=...）

# 1. 单篇诊断：挑 3~5 个不同出版商的 DOI（Wiley、Springer/Nature、OUP、Elsevier、Frontiers 各一）
python3 tools/probe_publisher.py 10.1111/nph.xxxxx 10.1093/plcell/xxxx 10.1038/s41477-xxx 10.1016/j.molp.xxxx
#    每篇打印：DOI 解析 → GET 文章页（状态码、跳转到哪）→ PDF 候选 → GET PDF → 结论
#    默认不写任何文件；加 --save /tmp/probe 可以把拿到的 PDF 存下来人工核对

# 2. 小批量：只走出版商通道，30 篇，2 线程（同一出版商仍是 5 秒一次）
python3 scripts/fulltext_locate.py --backlog --channels publisher --budget 30 --workers 2
#    末尾打印 尝试/命中 与按原因计数；新 PDF 进 raw/papers/all_pdfs/，来源登记为 publisher

# 3. 看按域名的结果
python3 scripts/fulltext_gaps.py      # reports/fulltext_gaps.md 第四节“出版商文章页通道（按域名）”
```

如果某家出版商在校园网下也一直是“页面上没找到 PDF 链接”，把 `probe_publisher.py` 对该 DOI 的输出发给我，我按它的页面结构补地址规则。

## 五、验证

- 90 项离线测试通过，新增 14 项（`tests/test_round7.py`）。覆盖：
  - 地址获取：`citation_pdf_url` 成功并带 Referer；无元数据时按规则出候选
  - 校验：下错 PDF 被拒
  - 地址规则：Atypon / Springer / EZproxy 改写域名
  - 失败分类：付费墙 HTML、验证码退避并停用域名（第二篇不再访问该出版商）、带 reCAPTCHA 脚本的正常文章页不误判
  - 访问约束：robots 禁止不访问、每域名上限、连续 403 停用、同域名间隔生效
  - 接入：并入 `locate()` 后单域名 403 不触发整通道熔断、断网仍熔断；台账记录成功来源域名；缺口报告的原因分类与域名表；诊断工具输出
- 第六轮的一项测试相应更新：新增通道对老论文也是“到期”的，所以存量补齐会把它们再试一遍出版商通道，这是预期行为。
- 构建环境访问不了 doi.org 和出版商网站，真实命中率需要你按第四节实测。在这里跑 `probe_publisher.py`，会按预期报告网络被拒，并正常退出。
