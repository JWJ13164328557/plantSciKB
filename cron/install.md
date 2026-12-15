# 调度安装说明

## 方式一：系统 crontab（推荐）
```cron
# 每天 08:00 运行（时区以系统为准；需要上海时间可加 CRON_TZ=Asia/Shanghai）
CRON_TZ=Asia/Shanghai
0 8 * * *  KB_BASE=/path/to/your/kb KB_CONTACT_EMAIL=you@example.org /bin/bash /path/to/plantSCI/scripts/daily_pipeline.sh >> /path/to/your/kb/logs/cron.log 2>&1
```
可选环境变量：`NCBI_API_KEY`、`KB_MULTISOURCE`（如 `crossref,openalex`）、`KB_GIT_PROXY`、`KB_PDF_PYTHON`、`PYTHON_BIN`。

## 方式二：Hermes cron
1. 把 `jobs.snippet.json` 中的对象加入 `~/.hermes/cron/jobs.json`，改好 `KB_BASE` 与代码路径。
2. `systemctl --user reload hermes-gateway`，再用 `hermes cron list` 校验。

## 说明
- `daily_pipeline.sh` 透传真实退出码（0 成功 / 1 必需阶段失败或推送失败 / 2 预检失败 / 3 已在运行），cron 可据此告警。
- 日志写入 `$KB_BASE/logs/pipeline/cron_<时间戳>.log`，按 `KB_LOG_KEEP`（默认 30）轮转。
- 每周一可额外跑一次长回溯补漏：`daily_pipeline.sh --lookback-days 7 --no-push`。
