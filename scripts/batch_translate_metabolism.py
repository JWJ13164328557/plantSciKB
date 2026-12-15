#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phase9: 为概念页补充中文标题别名（安全版，2026-11-02 重写）。

旧实现（被替换）有三个会造成不可逆损坏的缺陷，均已线上复现：

1. 覆盖 H1。旧代码 `re.sub(r"^# .+$\n\n", f"# {zh}\n\n> {en}\n\n", content)`
   把页面一级标题换成中文；而 zh 来自 simple_translate —— 一个逐词替换的
   词语沙拉生成器，于是 H1 变成
     "A 全面 分析 of transcriptome and phenolic compound profiles …"
   原文英文标题从 H1 消失。实测 335 页 H1 含中文，其中 144 页是这类沙拉。
2. 盲字符串替换。`content.replace("aliases:", f'aliases: ["{zh}"]\naliases_extra:')`
   会在正文里替换所有出现处，并且每跑一次就多造一个 aliases_extra 键
   （PyYAML 重复键静默覆盖，校验查不出）。实测 84 页因此带两个 aliases_extra。
3. 不校验译文。MyMemory 配额耗尽时把错误说明放进 translatedText 且
   responseStatus=200，旧代码只判 len>5，于是
     "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS FOR TODAY…"
   被当成中文别名写入。实测 711 条。

本版行为：
- 只往 frontmatter 的 aliases 里追加中文标题，绝不改动正文与 H1；
- 译文必须通过 text_utils.looks_translated()（含 CJK、非报错串、非原文回显）；
- 失败则跳过并计入 failed，不再用词语沙拉兜底；
- 写入走 text_utils.add_alias_to_frontmatter()，YAML 双引号转义、不重复建键。
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

from kb_paths import BASE
from text_utils import add_alias_to_frontmatter, looks_translated, is_translation_noise

CONCEPTS_DIR = os.path.join(BASE, "concepts", "papers")

CJK = re.compile(r"[\u4e00-\u9fff]")


def translate_mymemory(text, timeout=15):
    """调 MyMemory。返回 None 表示失败或结果不可信。"""
    try:
        import urllib.parse
        encoded = urllib.parse.quote(text[:500])
        url = ("https://api.mymemory.translated.net/get?q=%s&langpair=en|zh" % encoded)
        r = subprocess.run(["curl", "-sL", "--connect-timeout", "10", url],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout)
        status = data.get("responseStatus")
        result = (data.get("responseData") or {}).get("translatedText", "") or ""
        if status not in (200, "200", None):
            return None
        if not looks_translated(result, source=text):
            return None
        return result.strip()
    except Exception:
        return None


def page_created(path):
    """读取概念页 frontmatter 中的 created 日期（YYYY-MM-DD），缺失返回空串。"""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            head = f.read(1500)
    except Exception:
        return ""
    m = re.search(r"^created:\s*(\d{4}-\d{2}-\d{2})", head, re.M)
    return m.group(1) if m else ""


def parse_date_filter(argv):
    if "--today" in argv:
        return datetime.now().strftime("%Y-%m-%d")
    for i, a in enumerate(argv):
        if a == "--date" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--date="):
            return a.split("=", 1)[1]
    return None


def frontmatter_and_body(text):
    if not text.startswith("---"):
        return None, None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, None
    return parts[1], parts[2]


def title_of(fm):
    m = re.search(r"^title:\s*(.+)$", fm, re.M)
    if not m:
        return ""
    return m.group(1).strip().strip("\"\'")


BREAKER = int(os.environ.get("KB_TRANSLATE_BREAKER", "5") or 5)
EXIT_ALL_FAILED = 3   # 有待译标题但 0 成功：流水线据此记降级（2026-12-14：0/28 曾被当成成功）


def translate_batch_llm(titles):
    """MyMemory 不可用时的后备：一次请求翻译一批标题（需 LLM 凭据；不可用返回 {}）。"""
    try:
        import llm_extract
        if not titles or not llm_extract.available():
            return {}
        schema = {"type": "object", "additionalProperties": False, "required": ["items"],
                  "properties": {"items": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False, "required": ["i", "zh"],
                      "properties": {"i": {"type": "integer"}, "zh": {"type": "string"}}}}}}
        user = "\n".join("%d\t%s" % (i, t) for i, t in enumerate(titles))
        data, _ = llm_extract.call_json(
            "Translate each plant-science paper title into concise, accurate Simplified Chinese. "
            "Keep gene, protein, compound and Latin species names as written. Return one item per input line, "
            "using the given index.", user, schema, max_tokens=8000)
        out = {}
        for it in data.get("items") or []:
            i, zh = it.get("i"), (it.get("zh") or "").strip()
            if isinstance(i, int) and 0 <= i < len(titles) and looks_translated(zh, source=titles[i]):
                out[titles[i]] = zh
        return out
    except Exception as exc:
        print("  ⚠ LLM 翻译后备失败: %s: %s" % (type(exc).__name__, str(exc)[:120]))
        return {}


def main():
    date_filter = parse_date_filter(sys.argv[1:])
    dry = "--dry-run" in sys.argv[1:]
    if date_filter:
        print("仅处理 created=%s 的概念页" % date_filter)

    todo = []
    for fname in sorted(os.listdir(CONCEPTS_DIR)):
        if not fname.endswith(".md"):
            continue
        path = os.path.join(CONCEPTS_DIR, fname)
        if date_filter and page_created(path) != date_filter:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except Exception:
            continue
        fm, _ = frontmatter_and_body(text)
        if fm is None:
            continue
        title = title_of(fm)
        # 只处理英文学术标题；已有 CJK 标题说明是中文来源页，跳过
        if not title or CJK.search(title) or len(title) < 15:
            continue
        # 已在 aliases/aliases_extra 里出现过中文的，跳过，避免重复翻译
        if re.search(r"[\u4e00-\u9fff]", fm):
            continue
        todo.append((fname, title))

    print("Files to translate: %d" % len(todo))
    if dry:
        for fname, title in todo[:20]:
            print("  would translate:", fname, "|", title[:80])
        return 0

    translated = failed = 0
    consecutive = 0
    pending = []          # MyMemory 熔断后未尝试/失败的标题，交给 LLM 后备
    for idx, (fname, en_title) in enumerate(todo):
        if consecutive >= BREAKER:
            print("  ✗ MyMemory 连续 %d 次失败，判定不可用（配额/网络），剩余 %d 条不再请求"
                  % (consecutive, len(todo) - idx))
            pending.extend(todo[idx:])
            break
        zh = translate_mymemory(en_title)
        if not zh:
            failed += 1
            consecutive += 1
            pending.append((fname, en_title))
            time.sleep(0.3)
            continue
        consecutive = 0
        if _write_alias(fname, zh):
            translated += 1
            if translated % 20 == 0:
                print("  Translated %d..." % translated)
        time.sleep(0.3)
    if pending:
        llm = translate_batch_llm([t for _, t in pending][:200])
        if llm:
            print("  LLM 后备翻译 %d/%d 条" % (len(llm), len(pending)))
        for fname, en_title in pending:
            if en_title in llm and _write_alias(fname, llm[en_title]):
                translated += 1
    failed = len(todo) - translated

    print("\nTranslated: %d/%d (failed %d)" % (translated, len(todo), failed))
    print("SUMMARY translated=%d todo=%d" % (translated, len(todo)))
    if todo and translated == 0:
        print("✗ 翻译全部失败（MyMemory 不可用且无 LLM 后备）")
        return EXIT_ALL_FAILED
    return 0


def _write_alias(fname, zh):
    path = os.path.join(CONCEPTS_DIR, fname)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    fm, body = frontmatter_and_body(text)
    if fm is None:
        return False
    new_fm = add_alias_to_frontmatter(fm, zh, key="aliases")
    if new_fm == fm:
        return False
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("---\n" + new_fm + "\n---" + body)
    return True



if __name__ == "__main__":
    sys.exit(main())
