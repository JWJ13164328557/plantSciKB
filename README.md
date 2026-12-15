# PlantSciKB · 植物科学文献自动整理流水线

> 每天自动检索指定**研究领域 × 期刊**的新文献 → 去重入库 → 获取全文 → 提炼核心发现与证据 →
> 生成**文献统计报表**和**按领域的知识点梳理**，并保留每一步的可追溯记录。
>
> 本目录只含代码、配置与规范文档；知识库数据（`concepts/`、`evidence/`、`raw/` …）放在 `KB_BASE` 指向的目录。

```text
检索(PubMed 主题×物种 / 核心期刊×主题 / Crossref)
  → 去重(DOI·PMID·标题) → 闸门(期刊·植物·主题·研究对象) → 论文页
  → 全文(Europe PMC / Unpaywall / OpenAlex / 预印本 / Crossref TDM / 出版商文章页 / 机构订阅 / 投放目录；存量每日补齐)
  → 深度提炼(LLM 结构化论断+原文引句，无凭据时正则兜底；无全文时摘要级提炼并标注)
  → 证据对象(区分"本文证明/作者推测/引用前人") → 实体/关系 → 主题综合
  → 统计报表 + 知识点梳理 + 知识综述(共识/冲突/开放问题) → 自检 → git
```

## 目录

```text
plantSCI/
├── config/search.yaml   ★ 研究领域（检索词）、关注期刊、检索参数 —— 日常只需改这里
├── scripts/             每日流水线用到的全部代码（全部可从入口到达）
├── tools/               手动维护与验证工具：闸门评测、期刊校验、运行对比、批量修复、审计
├── archive/             历史一次性批处理脚本，仅存档
├── tests/               离线测试（不联网，回放 PubMed XML 夹具）
├── docs/                各层数据规范 + 优化说明.md
├── cron/                定时任务样例
└── MANIFEST.md          每个脚本一句话说明
```

## 快速开始

```bash
pip install -r requirements.txt            # requests / PyYAML / PyMuPDF / anthropic(可选)
ant auth login                             # 可选：启用 LLM 抽取与综述（或 export ANTHROPIC_API_KEY=...）

export KB_BASE=/path/to/your/kb            # 知识库根目录（必设，否则会写进代码目录）
export KB_CONTACT_EMAIL=you@example.org    # 建议：NCBI/Crossref 礼貌访问；Unpaywall 必填
export NCBI_API_KEY=xxxx                   # 可选：PubMed 限速从 3 次/秒提到 10 次/秒

bash scripts/daily_pipeline.sh --check     # 预检（依赖、目录、配置）
bash scripts/daily_pipeline.sh --dry-run   # 只看阶段计划
bash scripts/daily_pipeline.sh             # 正式运行
```

常用变体：

```bash
bash scripts/daily_pipeline.sh --backfill --no-git          # 回溯 3 年补漏
bash scripts/daily_pipeline.sh --lookback-days 7            # 回溯 7 天
bash scripts/daily_pipeline.sh --only phase8_9_stats        # 只重新生成统计与知识梳理
bash scripts/daily_pipeline.sh --from phase5_deep_curate    # 从某阶段补跑当日
bash scripts/daily_pipeline.sh --resume                     # 断点续跑
python3 scripts/literature_stats.py --since 2026-01-01      # 统计某日期之后入库的文献
python3 scripts/knowledge_digest.py --theme stress-immunity # 单个领域的知识梳理
python3 scripts/knowledge_synthesis.py --theme hormone-signaling --no-llm  # 单个领域的共识/冲突/开放问题
python3 scripts/kb_index.py --sql "SELECT journal, COUNT(*) n FROM papers GROUP BY 1 ORDER BY n DESC LIMIT 10"
```

## 知识梳理怎么做的

| 层 | 做法 | 防错机制 |
|---|---|---|
| 论断抽取（phase5） | 有全文时让 Claude（`claude-opus-5-5`）输出结构化论断：论断、`status`（demonstrated 本文证明 / speculated 作者推测 / cited 引用前人）、证据类型、方法、物种、基因、化合物、**逐字原文引句** | 引句必须是原文子串，否则整条丢弃；每次运行有篇数上限；按 DOI+全文哈希缓存；已开启服务端 fallbacks（拒答时自动换模型）；无凭据/失败时退回正则信号句 |
| 证据对象（phase6） | 只有"本文证明"的论断进入 `### 核心发现` 并生成证据；推测/背景单列在 `### 推测与背景` | 证据页记录 `claim_status`、`extraction: llm/regex`、原文引句；关键词规则的旧判定保留为 `evidence_type_prior` |
| 知识点梳理 | `reports/knowledge_digest.md`：代表性结论只取"本文证明"，推测单列为"待验证" | — |
| 知识综述 | `reports/synthesis/<主题>.md`：**共识**（≥2 篇论文独立证明）、**冲突**（不同论文相反结论）、**开放问题**（作者自述推测/未解问题），每条附 `[[论文]]` 与引句 | LLM 只能引用论断编号；本地校验编号存在、共识 ≥2 篇且均为"本文证明"、冲突双方不同源，不满足即丢弃；无凭据时用规则法（分子对 + 动词极性） |
| 共现假说（旧 phase8） | 默认**冻结**（`knowledge.hypotheses: frozen`），由综述的"开放问题"替代 | 需要时改为 `enabled` 或 `--only phase8_hypotheses` |

## 验证与调参工具（`tools/`）

| 工具 | 用途 |
|---|---|
| `eval_gates.py labels.csv` | 用人工标注样本评测入库闸门：P/R/F1、逐层误杀/拦截、误判清单。改规则前后各跑一次 |
| `sample_for_labeling.py --n 100` | 从真实库抽"已入库 / 被隔离 / 被拒收（`.pipeline_state/rejects-*.jsonl`）"样本，生成待标注 CSV |
| `validate_journals.py [--write]` | 用 NLM Catalog 校验核心期刊名，解析 ISSN 与 MEDLINE 缩写；`--write` 后期刊通道改用 ISSN 精确检索 |
| `compare_retrieval.py --days 7` | 同一组检索式 edat vs pdat 的命中数与重叠（只读） |
| `compare_runs.py --dates D1 D2` / `--bases A B` | 两个日期或两个知识库的统计快照、检索漏斗对比 |
| `backfill_metadata.py [--apply]` | 期刊名缺失、年份缺失或不合理（如 2031）的论文页，按 PMID 查 PubMed、按 DOI 查 Crossref 回填；默认预演，写入前自动备份 |

## 配置领域与期刊：`config/search.yaml`

| 配置项 | 作用 |
|---|---|
| `topics[*].terms` | 每个研究领域的检索词（PubMed 中按 `"短语"[Title/Abstract]` 检索，`*` 为截词） |
| `topics[*].channels` | 用于哪些通道：`pubmed`（每日主检索，自动 AND 物种限定）、`multisource`、`journal` |
| `topics[*].theme` | 对应八大主题（统计报表分组用） |
| `journals.core` | 核心期刊：期刊定向通道的检索范围，统计报表中标 ★；可写成 `{name: ..., issn: "xxxx-xxxx"}` 用 ISSN 精确检索 |
| `journals.allow` | 额外放行的期刊；JCR 植物/农学名单（`jcr_whitelist.py`）自动并入 |
| `journals.filter_mode` | `lenient`（默认，沿用旧的宽松关键词放行）/ `strict`（只收名单内期刊） |
| `retrieval.date_field` | `edat`（默认，按进入 PubMed 日期，每日不漏）/ `pdat`（旧口径，出版日期） |
| `retrieval.*` | 每式条数、批量大小、多源回溯天数等 |
| `llm.*` | LLM 抽取/综述开关（`auto`/`true`/`false`）、模型、每次运行篇数上限、输入长度上限 |
| `knowledge.hypotheses` | `frozen`（默认，冻结共现假说层）/ `enabled` |

新增一个领域：在 `topics` 里加一段 `id / name / theme / channels / terms` 即可；新增关注期刊：加到 `journals.core`。
改完运行 `python3 -m pytest tests -q` 可校验配置格式（非法 channel / filter_mode 会直接报错）。

## 产出物（都在 `$KB_BASE` 下）

| 位置 | 内容 |
|---|---|
| `concepts/papers/*.md` | 每篇文献一页：元数据（含 `journal`/`year`/`themes`）、摘要、深度提炼 |
| `evidence/`、`entities/`、`relationships/` | 证据对象、基因/化合物实体、共现关系 |
| `synthesis/`、`hypotheses/` | 八主题综合页；假说页（默认冻结，不再更新） |
| `raw/papers/extractions/<slug>.json` | LLM 抽取的结构化论断（含引句、status、证据类型） |
| **`reports/synthesis/<主题>.md`** | **知识综述**：共识 / 冲突 / 开放问题，每条附来源与引句；`index.md` 为总表 |
| **`reports/literature_stats.md`** | **文献统计**：总览、按领域、按期刊 Top 40、按年份、每月入库、来源、物种、疑似重复 |
| **`reports/fulltext_gaps.md`** | **全文覆盖与缺口**：各通道贡献、每篇缺失原因、缺口集中的出版商、优先手动获取清单（`stats/fulltext_todo.csv`） |
| `raw/papers/maps/fulltext_ledger.json` / `fulltext_sources.tsv` | 全文台账（每个 DOI × 通道的原因与下次复查日）/ 全文来源登记 |
| `raw/papers/inbox/` | 投放目录：放入手动或机构下载的 PDF，自动匹配入库 |
| `reports/theme_gaps.md` | 未归属八主题文献的画像：原因、期刊、富集词，以及"加入某主题关键词 / 八主题外方向"的候选建议 |
| `reports/stats/*.csv` | 明细表：`papers.csv`、`journals.csv`、`themes.csv`、`journal_theme_matrix.csv`、`duplicates.csv` … |
| **`reports/knowledge_digest.md`** | **知识点梳理**：每个领域的研究物种、高频基因/化合物、证据强度结构、代表性结论（附来源）、近期新文献 |
| `reports/digest/<主题>.md` | 分领域的知识梳理页 |
| `daily_report.md` | 当日运行报告（检索漏斗对账、拒收明细、隔离记录、自检结果） |
| `logs/pipeline/<run_id>/` | 每次运行的 `pipeline.log`、`summary.json`、各阶段输出 |

## 流水线阶段

`bash scripts/daily_pipeline.sh --list-stages` 可查看全部阶段与是否必需。

| 阶段 | 内容 |
|---|---|
| phase3_pubmed | PubMed 主题×物种检索与导入（必需） |
| phase3b_multisource | Crossref 补充检索（`KB_MULTISOURCE=crossref,openalex,s2` 可加源） |
| phase3c_journal | 核心期刊×主题双限定检索 |
| phase4_fulltext / 4c | 当日新增：统一全文定位器（见下文"全文获取"）；归并 |
| **phase4d_backlog** | **存量全文补齐**：投放目录 PDF 按 DOI/标题匹配入库 + 缺口按优先级重试（每日最多 200 篇、6 线程并发、总时限 20 分钟、0 收获早停、通道熔断）+ 新全文立即深度提炼 |
| phase5_deep_curate | 有全文的新文献提炼物种、方法、核心发现（LLM 结构化抽取，正则兜底） |
| **phase5b_abstract_curate** | **无全文的论文做摘要级提炼**（缺摘要时按 PMID 补回），证据/综述标"摘要级"，全文到位后被覆盖；顺带对"物种为占位"的页面补摘要后重识别物种 |
| phase5_5 / 5_6 | 非植物研究对象、非八主题文献隔离（可回滚） |
| phase6 / 6a / 6b | 证据对象与实体、非植物残留回抓、关系层 |
| phase7 / phase8 | 综合页刷新与正文重建；假说生成默认冻结 |
| phase8_5 ~ 8_8 | 污染自检、PDF 溯源登记、知识库体检、标题修复 |
| **phase8_9_stats** | **文献统计报表 + 知识点梳理 + 知识综述 + 主题缺口画像**（新增） |
| phase9 / 9_5 | 中文标题、运行后闭环自检 |
| git_commit / git_push | 提交与推送（`--no-git` / `--no-push` 关闭） |

长阶段的子进程输出会实时写入 `logs/pipeline/<run_id>/<阶段>.out`（可 `tail -f`），并节流转写到 `pipeline.log`（行首 `│`），无输出时每 2 分钟一行心跳。

退出码：`0` 成功；`1` 必需阶段失败（或 `--strict` 下有降级）；`2` 参数/预检失败；`3` 已有实例在运行；`5` 知识工作已完成但 git 推送失败（已自动重试 2 次）。日志最后一行"结论：…（exit=N）"给出原因。
检索脚本单独运行时，全部检索式失败返回 `4`（网络或 NCBI 不可达不再被当成"今天 0 篇"）。

## 全文获取（第五轮重点）

没有全文，后面的提炼、证据、综述都会退化。现在的做法：

1. **统一定位器** `scripts/fulltext_locate.py`，按顺序尝试，拿到第一份合格全文即停：
   Europe PMC XML → Unpaywall → OpenAlex（含仓储/预印本位置）→ bioRxiv/medRxiv 预印本（正式 DOI 反查）→
   Crossref TDM 链接 → **出版商文章页**（第七轮）→ 机构订阅（可选）。PDF 须通过一致性校验（前 3 页出现该 DOI 或标题大部分实词）。
2. **台账与复查**：每个 DOI × 通道记录原因与下次复查日。无 OA 版本 45 天后复查、PMC 未收录 60 天（禁运期）、
   网络/限流 2 天；缺配置（如无邮箱）不记日期，配好后立即补查。
3. **存量补齐**（`phase4d_backlog`）：每天从缺口里挑"到期"的论文（核心期刊、新论文优先）。
4. **用你的机构权限**（都只从环境变量读，遵守所在机构的订阅许可）：
   - 最省事：把图书馆下载的 PDF 丢进 `$KB_BASE/raw/papers/inbox/`，或 `export KB_FULLTEXT_INBOX=~/Zotero/storage`（只复制）；
     文件名随意，按文件名 DOI → PDF 内 DOI → 标题自动匹配。清单见 `reports/fulltext_gaps.md` 第六节。
   - 自动：`KB_EZPROXY_PREFIX="https://login.ezproxy.<学校>.edu/login?url="`、`KB_FULLTEXT_COOKIES=~/cookies.txt`（浏览器导出的
     Netscape 格式）或 `KB_FULLTEXT_PROXY=http://...`；默认每次请求间隔 ≥5 秒、每日 ≤60 篇（`KB_INSTITUTION_GAP` / `KB_INSTITUTION_DAILY_MAX`）。
   - 出版商 TDM 令牌：`KB_ELSEVIER_API_KEY`、`KB_WILEY_TDM_TOKEN`，或 `KB_TDM_HEADERS_FILE`（`{"host": {"Header": "value"}}`）。
5. **出版商文章页通道**（`publisher`，第七轮）：DOI 解析到出版商文章页 → 读页面元数据 `citation_pdf_url`
   （几乎所有出版商都有）→ 没有时按出版商 PDF 地址规则（Wiley `/doi/pdfdirect/`、Springer `/content/pdf/`、
   Nature `.pdf`、BMC、Frontiers、MDPI、ScienceDirect、Atypon 平台 `/doi/pdf/` 等）→ 用**你本人的访问权限**下载
   （校园 IP / VPN 直连；配了 `KB_FULLTEXT_COOKIES` / `KB_FULLTEXT_PROXY` / `KB_EZPROXY_PREFIX` 时一并使用）。
   规矩：同一域名请求间隔 ≥5 秒（`KB_PUBLISHER_GAP`）、每域名每次运行 ≤40 次（`KB_PUBLISHER_DOMAIN_MAX`）、
   遵守 robots.txt；遇到验证码/机器人挑战**只退避**（本次停用该域名，14 天后再试），连续 3 次 403 也停用该域名；
   从不换身份、不绕过。失败原因（付费墙 / 403 / 验证码 / robots / 页面无 PDF 链接）进台账和缺口报告的"按域名"表。
   本机诊断：`python3 tools/probe_publisher.py <DOI> ...` 逐步打印每一步。
6. **摘要级降级**：仍没有全文的论文从摘要抽结论句与物种（`**来源类型**: 摘要`），证据带 `evidence_level: "abstract"`，
   综述/梳理里标"摘要级"，只由摘要级支持的共识会单独注明。

手动命令：

```bash
export KB_CONTACT_EMAIL=you@your-institution.edu          # 第一步，最便宜
python3 scripts/fulltext_locate.py --backlog --budget 100  # 试跑 100 篇，末尾打印各通道新增与未获原因
python3 tools/probe_publisher.py 10.1111/nph.18000         # 出版商文章页通道在你的网络下能否下载（不写文件）
python3 scripts/fulltext_locate.py --backlog --channels publisher --budget 30 --workers 2
python3 scripts/fulltext_inbox.py --dry-run                # 看投放目录能匹配几篇
python3 scripts/fulltext_gaps.py                           # 生成 reports/fulltext_gaps.md
```

## 版本化出问题时

`python tools/git_doctor.py`（只读）会查出：遗留的 `.git/index.lock`、未走到 git 阶段的运行（被杀 / `--no-git`）、
最近一次推送失败的类型（远端领先 / 认证 / 网络）、积压改动按目录的分布，并给出不丢数据的恢复步骤；
`--clear-lock` 删除失效锁，`--commit` 把积压改动按顶层目录分批做本地提交。

## 测试

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests -q
```

测试全部离线：回放 PubMed / NLM Catalog 响应、用假 Claude 客户端，覆盖解析、DOI 归一化、去重、闸门与闸门评测、
页面 YAML 合法性、漏斗对账、LLM 引句校验与拒答回退、证据层对接、共识/冲突/开放问题校验、SQLite 增量缓存、
期刊 ISSN 子句、运行对比、流水线 CLI。

## 调度

见 `cron/install.md`（系统 crontab 或 Hermes cron，每天 08:00）。

## 本次优化做了什么

见 [`docs/优化说明.md`](docs/优化说明.md)：修复的问题清单、结构调整、行为变化与迁移注意事项。

## 已知限制

- 订阅期刊的全文需要机构权限（投放目录 / 机构代理 / TDM 令牌）；都没有时只能做摘要级提炼，报表如实显示全文率与提炼层级。
- 各全文通道只在离线假 HTTP 上测试过（构建环境访问不了这些 API），真实命中率需在你的机器上用 `fulltext_locate.py --backlog --budget 100` 实测。
- 无 LLM 凭据时，证据类型、基因/化合物/物种为规则自动标注，规则法综述只是线索；引用前请回原文核对。
- LLM 路径只在离线假客户端上测试过，真实调用的质量与成本需要在你的库上抽样核对（见 `docs/优化说明.md` 第二轮）。
- 期刊定向通道默认按刊名匹配 `[Journal]`；运行 `tools/validate_journals.py --write` 后改用 ISSN。
- 全文只走合法渠道（开放获取、预印本、出版商 TDM、你本人的机构订阅）；Sci-Hub 通道已移除。

## 许可

代码 MIT（见 `LICENSE`）。知识内容建议 CC BY 4.0；文献原文、图表与摘要版权归原作者与出版方。
