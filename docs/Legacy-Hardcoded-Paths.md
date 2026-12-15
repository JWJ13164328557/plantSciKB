# 遗留硬编码路径清单（Legacy Hardcoded Paths）

> 状态（2026-12）：**已清零**。

此前 41 个文件、47 处写死 `/mnt/g/hermes_obsidian/hermes`。现已全部改为：

- Python：文件头部的路径自举段把 `scripts/` 加入 `sys.path`，并 `from kb_paths import BASE as _KB_BASE`；
  原来的常量改为 `_KB_BASE` 或 `os.path.join(_KB_BASE, ...)`。
- Shell（`archive/*.sh`）：改为 `${KB_BASE:?请先 export KB_BASE=<知识库根目录>}`，未设置时直接报错退出。

根目录解析优先级：`KB_BASE` > `APP_DIR` > 代码仓库根目录（会在预检中警告）。

检查命令：

```bash
grep -rn "/mnt/g/hermes_obsidian" scripts tools archive   # 应无输出
```
