# 脚本清单（MANIFEST）

> 由 `/tmp` 下的生成脚本按目录与职责整理；说明取自各文件 docstring 首行。

| 目录 | 文件数 | 用途 |
|---|---:|---|
| `scripts/` | 56 | 每日流水线会用到的全部代码（入口、公共库、各阶段） |
| `tools/` | 32 | 手动维护与验证工具：闸门评测、期刊校验、运行对比、批量修复、审计（不在每日流水线里） |
| `archive/` | 29 | 历史一次性批处理脚本（2026-08 前后针对特定批次），仅供参考，不建议再运行 |

## scripts/（流水线）

### 入口与编排

| 文件 | 说明 |
|---|---|
| `daily_pipeline.sh` | PlantSciKB 每日文献流水线 —— 唯一的 shell 入口 |
| `daily_full_pipeline.py` | PlantSciKB 每日文献流水线 —— 单一入口。 |
| `pipeline_selfcheck.py` | pipeline_selfcheck.py — 每日流水线运行后的闭环自检。 |

### 配置与公共库（2026-12 新增/重构）

| 文件 | 说明 |
|---|---|
| `lit_config.py` | lit_config.py — 检索配置（领域 / 期刊 / 检索参数）的唯一读取入口。 |
| `kb_paths.py` | kb_paths.py — 知识库根目录的唯一解析入口。 |
| `pubmed_client.py` | pubmed_client.py — NCBI E-utilities 的唯一客户端（检索 + 批量抓取 + 解析）。 |
| `paper_ids.py` | paper_ids.py — 文献标识符归一化与"库内已有文献"索引（去重的唯一实现）。 |
| `paper_intake.py` | paper_intake.py — 入库闸门链 + 概念页写入的唯一实现。 |
| `scope_gate.py` | scope_gate.py — 入库内容判定的统一入口（期刊 / 植物 / 主题 / 研究对象）。 |
| `kb_scan.py` | kb_scan.py — 只读扫描知识库，把论文页 / 证据页解析成结构化记录。 |
| `kb_index.py` | kb_index.py — 知识库解析结果的 SQLite 缓存（增量，按文件 mtime/size 失效）。 |
| `frontmatter.py` | frontmatter.py - 知识库 YAML frontmatter 的唯一读写契约。 |
| `text_utils.py` | text_utils.py — 文本清洗与 YAML 安全的唯一实现。 |

### 文献检索（三通道）

| 文件 | 说明 |
|---|---|
| `daily_update.py` | 每日植物学文献自动检索与完整导入（PubMed 主通道） |
| `journal_focus_search.py` | journal_focus_search.py — 白名单期刊 × 主题 双重限定检索（第二通道） |
| `multi_source_search.py` | 多源文献检索（补充通道）：Crossref / OpenAlex / Semantic Scholar /（可选）网页 |

### 主题 / 物种 / 纯度闸门

| 文件 | 说明 |
|---|---|
| `themes.py` | 主题词表 = 知识库唯一的"主题↔证据标签"契约（2026-11-02）。 |
| `topic_gate.py` | topic_gate.py — 八个核心主题的准入门（2026-11-03）。 |
| `theme_filter.py` | theme_filter.py — 知识库主题相关性校验（防污染防线） |
| `purity_gate.py` | purity_gate.py — 领域纯度闸门（研究对象判定，非关键词黑名单） |
| `purity_scan.py` | purity_scan.py — 全库领域纯度扫描与离线隔离（历史坏数据回抓） |
| `organism_scope.py` | organism_scope.py — 研究对象（植物 / 非植物）判定的唯一实现。 |
| `species_registry.py` | 物种权威注册表 — 植物单细胞/空间组学知识库 统一物种名单 |
| `species_patterns.py` | species_patterns.py — 物种识别的唯一权威表（规范名 + 同义写法）。 |
| `subtopic_vocab.py` | subtopic_vocab.py — 主题内的子主题词表（唯一来源，供 synthesis 正文重建使用）。 |
| `article_kind.py` | article_kind.py — 文献类型分层（不删除、不移动页面）。 |
| `jcr_whitelist.py` | JCR 2024 植物/农学/相关期刊权威白名单 (从 journal_rankings_2024_updated_deduplicated.csv 生成) |

### 全文获取（第五轮：统一定位器 + 投放目录 + 缺口报告 + 摘要级降级）

| 文件 | 说明 |
|---|---|
| `fulltext_locate.py` | fulltext_locate.py — 统一全文定位器（只走合法渠道） |
| `fulltext_inbox.py` | fulltext_inbox.py — 手动/机构下载的 PDF 投放目录 → 按 DOI 自动匹配入库 |
| `fulltext_gaps.py` | fulltext_gaps.py — 全文覆盖与缺口报告（只读） |
| `abstract_curate.py` | abstract_curate.py — 只有摘要的论文：摘要级提炼（优雅降级） |
| `download_epmc.py` | download_epmc.py — 用 Europe PMC 批量下载 PDF (稳定 OA 通道，成功率 ~70-90%) |
| `fetch_epmc_fulltext.py` | Europe PMC 全文（JATS XML）抓取 -> 纯文本。 |
| `oa_locate.py` | oa_locate.py — 非 PMC 论文的开放获取全文定位（Unpaywall + OpenAlex） |
| `check_pdf_coverage.py` | 全库 PDF 完整性检查脚本 |
| `pdf_concept_registry.py` | pdf_concept_registry.py — Unified PDF↔concept DOI-canonicalization registry |

### 深度提炼 / 证据 / 关系 / 综合 / 假说（默认冻结）

| 文件 | 说明 |
|---|---|
| `deep_curate_all.py` | 全量深度提炼：扫描 raw/ 所有 PDF → 匹配概念页 → 提取物种/方法/发现 → 更新概念页 |
| `llm_extract.py` | llm_extract.py — 用 Claude 从全文抽取结构化论断（claim），每条必须附原文引句。 |
| `batch_evidence_objects.py` | 生成 Evidence Objects + Entity 页面。 |
| `batch_relationships_v2.py` | Phase 6 v2: Extract relationships from evidence frontmatter genes/compounds fields |
| `batch_synthesis.py` | P4a: 跨论文 Synthesis 生成 — 自动主题发现 + 从 Evidence Objects 提炼共识/争议/空白 |
| `rebuild_synthesis_body.py` | rebuild_synthesis_body.py v2 — 用当前证据确定性重建 synthesis 正文（含结构化深度分析）。 |
| `batch_hypotheses.py` | Phase 8: 从证据簇生成"可证伪的假说"与"可执行的实践方案"。 |

### 统计与知识梳理（2026-12 新增）

| 文件 | 说明 |
|---|---|
| `literature_stats.py` | literature_stats.py — 知识库文献统计报表（按领域 / 期刊 / 年份 / 来源 / 物种）。 |
| `knowledge_digest.py` | knowledge_digest.py — 按研究领域梳理知识点（确定性汇总，不调用大模型）。 |
| `knowledge_synthesis.py` | knowledge_synthesis.py — 主题级知识综述：共识 / 冲突 / 开放问题，每条带出处。 |
| `theme_gaps.py` | theme_gaps.py — 未归属八主题的文献画像，并给出可加入 themes.py 的候选关键词。 |

### 隔离 / 修复 / 体检（流水线内）

| 文件 | 说明 |
|---|---|
| `quarantine_nonplant_pages.py` | quarantine_nonplant_pages.py — 导入层纯度闸门（2026-11-02 第 24 轮） |
| `quarantine_offtopic_pages.py` | quarantine_offtopic_pages.py - 主题越界页回抓（2026-11-03 第 9 轮） |
| `repair_nonplant_import.py` | repair_nonplant_import.py — 回抓导入层的非植物坏数据（2026-11-02） |
| `repair_page_titles.py` | repair_page_titles.py - 概念页标题修复（2026-11-03 第 9 轮） |
| `repair_theme_tags.py` | 主题标签回填：修 2026-11-03 体检发现的三个结构性问题。 |
| `repair_species_artifact.py` | repair_species_artifact.py — 清理 **物种** 行里的正则伪影物种（2026-11-03 第 17 轮）。 |
| `fix_dangling_links.py` | fix_dangling_links.py — 修复 [[wikilink]] 悬空引用（2026-11-02） |
| `validate_kb.py` | validate_kb.py — 知识库只读体检。 |
| `batch_translate_metabolism.py` | phase9: 为概念页补充中文标题别名（安全版，2026-11-02 重写）。 |

## tools/（手动维护工具）

| 文件 | 说明 |
|---|---|
| `audit_claim_role.py` | claim_role 判别力审计。 |
| `audit_evidence_discrimination.py` | 证据类型判别力审计（rule-v4+）。 |
| `backfill_metadata.py` | 回填论文页的期刊名与出版年份（缺失 / 不合理时），来源 PubMed（有 PMID）或 Crossref（只有 DOI）。 |
| `backfill_pdf_curation.py` | PDF 全文回灌：把"磁盘上有全文、页面却没提炼"的文献补进知识库。 |
| `cascade_clean_polluted.py` | cascade_clean_polluted.py — 级联清理已移入 .trash 的污染概念页的关联数据 |
| `compare_retrieval.py` | 检索口径对比（只读，不入库）：同一组主题检索式在不同日期口径下各返回多少、重叠多少。 |
| `compare_runs.py` | 运行结果对比：两个日期（或两个知识库）的统计快照与检索漏斗。 |
| `del_concept_cascade.py` | del_concept_cascade.py — 强制级联删除概念页及其 evidence (2026-08-25 审稿建议) |
| `eval_gates.py` | 入库闸门评测：用人工标注样本量化 scope_gate 的准确率，替代"出事故补规则"。 |
| `gen_manual_list.py` | 生成手动/VPN 下载清单: 从 missing 列表匹配概念页元数据, 输出可读 CSV/Markdown |
| `git_doctor.py` | git_doctor.py — 知识库版本化体检与安全恢复（第六轮，2026-12-14） |
| `merge_exact_duplicates.py` | merge_exact_duplicates.py — 合并"同一篇文献的两个概念页"（默认 dry-run）。 |
| `migrate_evidence_schema.py` | migrate_evidence_schema.py — 把历史 Evidence 对象迁移到诚实的 schema。 |
| `normalize_frontmatter_lists.py` | 规范化 frontmatter 的列表型键：合并重复键、清除翻译服务垃圾、保序去重。 |
| `pipeline_health_alert.py` | PlantSciKB 流水线存活告警。 |
| `probe_publisher.py` | 出版商文章页通道的本机诊断：逐步打印 DOI 解析 → robots → 文章页 → PDF 候选 → 结果。 |
| `quarantine_orphan_evidence.py` | quarantine_orphan_evidence.py — 把「不再被任何概念页引用」的 evidence 对象 |
| `repair_evidence_type.py` | repair_evidence_type.py — 证据语义类型回填与纠偏。 |
| `repair_frontmatter_yaml.py` | repair_frontmatter_yaml.py - 修复非法 frontmatter（孤儿列表项 + 控制字符）。 |
| `repair_metadata.py` | repair_metadata.py — 按 PMID 回抓 PubMed 元数据，修复历史页面里被截断的标题与摘要。 |
| `repair_nonresearch_curation.py` | 清洗非研究页上的错配"深度提炼"（2026-11-03）。 |
| `repair_pubmed_doi.py` | 用 PubMed 权威元数据修复被参考文献 DOI 覆盖的页面。 |
| `repair_species_list_pollution.py` | 清理证据页 species 列表中的“正则误标”残留（2026-11-02）。 |
| `repair_species_mislabel.py` | 修正物种别名的歧义命中 + 定向重算 primary_species。 |
| `repair_species_support.py` | 按“论文文本是否支持该物种”清理物种标注（2026-11-02）。 |
| `repair_tag_aliases.py` | 标签别名归一化：把历史遗留的主题 ID 收敛到规范 ID。 |
| `repair_themes_tail.py` | 修复 themes 里混入标题残段的页面（可证明，不猜）。 |
| `restore_h1.py` | 还原被旧 phase9 覆盖的一级标题。 |
| `sample_for_labeling.py` | 从真实知识库抽样，生成待人工标注的 CSV（供 tools/eval_gates.py 使用）。 |
| `triage_identifier_review.py` | triage_identifier_review.py — 把"标识符待人工复核清单"变成可执行的分类报告。 |
| `validate_journals.py` | 用 NLM Catalog 校验 config/search.yaml 的核心期刊名，解析 ISSN 与 MEDLINE 缩写。 |
| `verify_identifiers.py` | verify_identifiers.py — DOI/PMID 与页面标题的语义一致性核验（默认只读）。 |

## archive/（历史脚本，仅存档）

| 文件 | 说明 |
|---|---|
| `batch_create_concepts.py` | 从 metadata_batch.json 批量创建概念页 |
| `batch_metadata_fetch.py` | 批量获取 DOI 元数据：Crossref + PubMed E-utils |
| `batch_metadata_v2.py` | 批量获取DOI元数据 - 分批模式，每30篇保存 |
| `batch_p2_compact_spec.py` | P2: DOI-only 论文 → 5-section 精简 Paper Spec + Evidence (通过 Crossref API) |
| `batch_p3_enhance.py` | P3: 无PMID/DOI论文 → Enhanced Frontmatter + 结构化摘要 |
| `batch_paper_spec.py` | 批量 Paper Spec 生成 — 从 PubMed 元数据 + PMC 全文 → 9-section 格式 |
| `batch_relationships_synthesis.py` | Phase 6-7: Relationships + Synthesis for metabolism knowledge chain |
| `batch_translate.py` | 批量翻译英文标题为中文，并更新concept pages |
| `consolidate_pdfs.py` | 知识库 raw/papers/ PDF 结构整理 (2026-08-24) |
| `curate_new_pmc.py` | 对 103 篇新获 PMC 全文的论文跑全流程：深度提炼 + Evidence + 标签 |
| `daily_cron.sh` | 知识库完整更新流水线 |
| `debug_curate.py` | DEBUG: test extract_fulltext on first 10 matched PDFs |
| `dedup_kb.py` | 去重知识库：删除重复文献，保留最优版本 |
| `deep_curate.py` | 基于PubMed完整摘要的深度提炼 |
| `deep_curate_from_pdf.py` | 从 PDF 全文深度提炼 153 篇代谢论文 |
| `deep_curate_fulltext.py` | 下载PMC全文 + 基于完整正文的深度提炼 |
| `deep_curate_v2.py` | QUICK FIX: inline extraction, no import of deep_curate_all |
| `download_oa_fulltext.py` | 通过 Semantic Scholar + Europe PMC 检查 OA 状态并下载全文 |
| `epmc_download.py` | Europe PMC 批量下载 OA 全文 |
| `fill_epmc_pdfs.py` | 缺失 PDF 补充 — Europe PMC 全文批量下载 (2026-08-24) |
| `fill_oa_retry.py` | 增强 OA 重试: 对缺失文献中 OpenAlex 标记为 OA 的 DOI, |
| `fill_pmc_render.py` | 修复版 PMC 渲染 PDF 下载器 |
| `light_curate_metabolism.py` | 针对 153 篇代谢论文的轻量深度提炼 — 从已有摘要提取物种/方法/核心发现 |
| `pubmed_enrich.py` | PubMed 爬虫 — 知识库集成版 |
| `pubmed_fulltext.py` | PubMed 完整论文爬虫 — 下载PMC全文 + 期刊OA全文 |
| `recurate_pmc.py` | 重新提炼 103 篇 PMC 论文——加强文本清洗和信号句提取 |
| `run_baseline_abstract_vs_fulltext.py` | abstract vs full-text baseline 对比: 用真实PDF+概念页跑提取统计 |
| `run_baseline_unique.py` | Table V1 修订: unique entities vs raw mentions (回应审稿人口径追问) |
| `split_oa_missing.py` | 剩余缺失 PDF 的 OA 拆分 (2026-08-24) |
