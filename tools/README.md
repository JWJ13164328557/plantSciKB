# tools/ — 手动维护工具

不在每日流水线中，按需手动运行。多数默认 dry-run，加 `--apply` 才写盘。运行前先 `export KB_BASE=<知识库根>`。

常用：
- `merge_exact_duplicates.py` — 合并同一文献的两个概念页（配合 `reports/stats/duplicates.csv`）
- `verify_identifiers.py` / `triage_identifier_review.py` — DOI/PMID 与标题一致性核验
- `repair_*.py` — 历史坏数据的定向修复
- `audit_*.py` — 证据类型 / claim_role 判别力审计
- `pipeline_health_alert.py` — 流水线存活告警（可单独挂 cron）

验证与调参（2026-12 第二轮新增，详见根目录 README「验证与调参工具」）：
- `eval_gates.py` / `sample_for_labeling.py` — 闸门的标注样本评测与抽样
- `validate_journals.py` — NLM Catalog 期刊名/ISSN 校验
- `compare_retrieval.py` / `compare_runs.py` — 检索口径对比、两次运行/两个库的结果对比
- `probe_publisher.py` — 出版商文章页通道本机诊断：逐步打印 DOI 解析、robots、文章页状态、PDF 候选和失败原因（默认不写文件，`--save DIR` 保存拿到的 PDF）
- `git_doctor.py` — 知识库版本化体检（遗留锁、被杀运行、推送失败类型、积压分布）与安全恢复（`--clear-lock` / `--commit` 分批本地提交）
- `backfill_metadata.py` — 期刊名/出版年份回填（PubMed/Crossref，默认预演，--apply 写入并备份）
