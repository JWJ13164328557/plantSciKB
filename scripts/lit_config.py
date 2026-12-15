#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lit_config.py — 检索配置（领域 / 期刊 / 检索参数）的唯一读取入口。

为什么需要它
------------
优化前，主题检索式与期刊名单分散在 3 个脚本里各写一份：
  * daily_update.py         SEARCH_QUERIES(10 组) + JOURNAL_EXACT + JOURNAL_KEYWORDS
  * multi_source_search.py  SEARCH_QUERIES(10 组，另一种语法)
  * journal_focus_search.py TOPICS(14 组) + CORE_JOURNALS
三份已经出现漂移（同一主题关键词不一致、"spatial transcriptom" 少了截词符
导致匹配不到 transcriptomics）。现在全部收敛到 config/search.yaml。

查找顺序：环境变量 KB_SEARCH_CONFIG > <仓库>/config/search.yaml > $KB_BASE/config/search.yaml
"""
import os
import re
from functools import lru_cache

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)


def _candidates():
    env = os.environ.get('KB_SEARCH_CONFIG', '').strip()
    if env:
        yield os.path.abspath(os.path.expanduser(env))
    yield os.path.join(REPO_ROOT, 'config', 'search.yaml')
    kb = os.environ.get('KB_BASE', '').strip()
    if kb:
        yield os.path.join(kb, 'config', 'search.yaml')


def config_path():
    for path in _candidates():
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(
        '找不到检索配置 config/search.yaml（可用 KB_SEARCH_CONFIG 指定路径）')


@lru_cache(maxsize=1)
def load():
    import yaml
    path = config_path()
    with open(path, encoding='utf-8') as fh:
        cfg = yaml.safe_load(fh) or {}
    cfg.setdefault('retrieval', {})
    cfg.setdefault('topics', [])
    cfg.setdefault('journals', {})
    cfg.setdefault('llm', {})
    cfg.setdefault('knowledge', {})
    cfg.setdefault('fulltext', {})
    _validate(cfg, path)
    cfg['_path'] = path
    return cfg


def _validate(cfg, path):
    problems = []
    seen = set()
    for i, t in enumerate(cfg['topics']):
        tid = t.get('id')
        if not tid:
            problems.append('topics[%d] 缺少 id' % i)
        elif tid in seen:
            problems.append('topics 中 id 重复: %s' % tid)
        seen.add(tid)
        if not t.get('terms'):
            problems.append('topic %s 没有 terms' % tid)
        for ch in t.get('channels') or []:
            if ch not in ('pubmed', 'multisource', 'journal'):
                problems.append('topic %s 的 channel 非法: %s' % (tid, ch))
    mode = (cfg['journals'].get('filter_mode') or 'lenient')
    if mode not in ('lenient', 'strict'):
        problems.append('journals.filter_mode 只能是 lenient/strict，当前 %s' % mode)
    df = cfg['retrieval'].get('date_field', 'edat')
    if df not in ('edat', 'pdat', 'mdat'):
        problems.append('retrieval.date_field 只能是 edat/pdat/mdat，当前 %s' % df)
    hyp = (cfg['knowledge'].get('hypotheses') or 'frozen')
    if hyp not in ('frozen', 'enabled'):
        problems.append('knowledge.hypotheses 只能是 frozen/enabled，当前 %s' % hyp)
    ft_ok = ('epmc', 'unpaywall', 'openalex', 'biorxiv', 'crossref', 'publisher', 'institution')
    for ch in (cfg['fulltext'].get('channels') or []):
        if ch not in ft_ok:
            problems.append('fulltext.channels 含未知通道 %s（可选 %s）' % (ch, ', '.join(ft_ok)))
    if problems:
        raise ValueError('检索配置 %s 有误:\n  - %s' % (path, '\n  - '.join(problems)))


def reload():
    load.cache_clear()
    for f in ('_journal_sets', '_issn_map'):
        fn = globals().get(f)
        if fn is not None:
            fn.cache_clear()
    return load()


# ─────────────────────────── 便捷访问 ───────────────────────────
def retrieval(key, default=None):
    return load()['retrieval'].get(key, default)


LLM_DEFAULTS = {
    'enabled': 'auto',          # auto = 有 API 凭据就用；true = 必须用；false = 只用正则
    'model': 'claude-opus-5-5',
    'effort': 'medium',
    'max_papers_per_run': 40,   # 每次运行最多送 LLM 的论文数（成本上限）
    'max_input_chars': 60000,   # 单篇送入的全文字符上限
    'synthesis': 'auto',        # 主题综述（共识/冲突/开放问题）是否用 LLM
    'synthesis_max_claims': 120,
}


def llm(key):
    v = load()['llm'].get(key)
    return LLM_DEFAULTS.get(key) if v is None else v


def hypotheses_mode():
    """frozen（默认）= 不再生成共现假说；enabled = 恢复旧假说层。"""
    return (load()['knowledge'].get('hypotheses') or 'frozen')


def contact_email():
    return (os.environ.get('KB_CONTACT_EMAIL') or load().get('contact_email') or '').strip()


def ncbi_api_key():
    return (os.environ.get('NCBI_API_KEY') or load().get('ncbi_api_key') or '').strip()


def user_agent(prefix='PlantSciKB/3.0'):
    try:
        mail = contact_email()
    except Exception:
        mail = ''
    return prefix + (' (mailto:%s)' % mail if mail else '')


def topics(channel=None):
    out = []
    for t in load()['topics']:
        chans = t.get('channels') or ['pubmed', 'multisource', 'journal']
        if channel is None or channel in chans:
            out.append(t)
    return out


def topic_terms(topic, channel=None):
    terms = list(topic.get('terms') or [])
    if channel == 'journal':
        terms += list(topic.get('journal_only_terms') or [])
    return list(dict.fromkeys(terms))


def _quote(term):
    return '"%s"' % term.replace('"', '')


def pubmed_topic_clause(topic, channel='pubmed'):
    """主题词 → PubMed 子句：每个词都加引号并限定 [Title/Abstract]。

    旧版期刊通道写成 `single nucleus OR blue light ...`（不加引号、不限字段），
    PubMed 会把多词拆成 AND，并在全部字段（含作者单位）里匹配，噪声很大。
    """
    return '(' + ' OR '.join('%s[Title/Abstract]' % _quote(t)
                             for t in topic_terms(topic, channel)) + ')'


def plain_topic_query(topic, channel='multisource'):
    """主题词 → 非 PubMed 引擎用的关键词串（Crossref/OpenAlex 为相关度检索）。"""
    return ' '.join(t.rstrip('*') for t in topic_terms(topic, channel))


def _entry_name(x):
    return x.get('name', '') if isinstance(x, dict) else x


def _dedup_ci(items):
    seen, out = set(), []
    for x in items or []:
        k = re.sub(r'\s+', ' ', str(_entry_name(x))).strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def core_journals():
    return _dedup_ci(load()['journals'].get('core'))


ISSN_CACHE_NAME = 'journal_issn.json'   # tools/validate_journals.py --write 生成


@lru_cache(maxsize=1)
def _issn_map():
    """期刊名(规范化) → ISSN：config 里显式写的 issn 优先，其次 NLM 校验缓存。"""
    import json
    out = {}
    path = os.path.join(os.path.dirname(config_path()), ISSN_CACHE_NAME)
    try:
        with open(path, encoding='utf-8') as fh:
            for name, rec in (json.load(fh).get('journals') or {}).items():
                if rec.get('status') == 'ok' and rec.get('issn'):
                    out[_norm_journal(name)] = rec['issn']
    except (OSError, ValueError):
        pass
    for x in load()['journals'].get('core') or []:
        if isinstance(x, dict) and x.get('issn'):
            out[_norm_journal(x.get('name'))] = x['issn']
    return out


def journal_issn(name):
    return _issn_map().get(_norm_journal(name), '')


def allow_journals():
    return _dedup_ci(load()['journals'].get('allow'))


def journal_keywords():
    return [k.lower() for k in _dedup_ci(load()['journals'].get('keywords'))]


def journal_filter_mode():
    return load()['journals'].get('filter_mode') or 'lenient'


def _norm_journal(name):
    s = (name or '').lower()
    s = re.sub(r'\(.*?\)', ' ', s)        # "Plant phenomics (Washington, D.C.)"
    s = s.replace('&', 'and')
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    s = re.sub(r'^the ', '', s.strip())
    return s.strip()


@lru_cache(maxsize=1)
def _journal_sets():
    try:
        from jcr_whitelist import JOURNAL_JCR_PLANT
    except Exception:
        JOURNAL_JCR_PLANT = []
    jcr = {_norm_journal(j) for j in JOURNAL_JCR_PLANT}
    allow = {_norm_journal(j) for j in allow_journals()}
    core = {_norm_journal(j) for j in core_journals()}
    return jcr, allow, core


def is_core_journal(name):
    return _norm_journal(name) in _journal_sets()[2]


def journal_verdict(name):
    """返回 (是否放行, 命中层)。命中层: jcr / allow / core / keyword / ''。"""
    n = _norm_journal(name)
    if not n:
        return False, ''
    jcr, allow, core = _journal_sets()
    if n in jcr:
        return True, 'jcr'
    if n in allow:
        return True, 'allow'
    if n in core:
        return True, 'core'
    if journal_filter_mode() == 'lenient':
        low = (name or '').lower()
        for kw in journal_keywords():
            if kw in low:
                return True, 'keyword'
    return False, ''
