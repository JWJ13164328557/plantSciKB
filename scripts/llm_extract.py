#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""llm_extract.py — 用 Claude 从全文抽取结构化论断（claim），每条必须附原文引句。

为什么
------
旧的"核心发现"是正则打分挑句子（we found / plays a key role ...），问题：
  * 分不清"本文证明了"与"本文推测/引用前人"——讨论段的 may/might 与引言里的
    教科书背景同样会命中信号词，然后被当成发现进入证据层；
  * 证据类型（遗传扰动 / 蛋白互作 / ...）只能再用关键词猜一次。
本模块让模型一次给出：论断、status（demonstrated / speculated / cited）、证据类型、
方法、物种、基因、化合物，以及**逐字引句**。引句会在本地校验必须是原文子串，
校验不过的论断直接丢弃——模型可以概括，但不能编造出处。

安全阀
------
  * 没有 API 凭据（ant auth login 或 ANTHROPIC_API_KEY）或 llm.enabled=false：
    available() 返回 False，调用方退回正则抽取，流水线行为与以前一致；
  * 每次运行最多 llm.max_papers_per_run 篇（成本上限），超出的退回正则；
  * 结果按 DOI + 全文哈希 + 模型 + 提示词版本缓存，重复运行不重复付费；
  * 已开启服务端 fallbacks：被安全分类器拒答时由服务端换模型重试；仍拒答则退回正则。

输出
----
  * 返回 Extraction(claims=[...], dropped=n, model=...)；
  * write_sidecar() 写 raw/papers/extractions/<slug>.json，供证据层/综述层读取。
"""
import hashlib
import json
import os
import re
import sys
from datetime import datetime

from kb_paths import RAW_DIR, STATE_DIR

PROMPT_VERSION = 'claims-v1'
EXTRACTIONS_DIR = os.path.join(RAW_DIR, 'papers', 'extractions')
CACHE_DIR = os.path.join(STATE_DIR, 'llm_cache')

ETYPES = ['genetic perturbation', 'protein interaction', 'DNA binding/regulation',
          'expression/regulation', 'phenotypic/association', 'omics/co-occurrence',
          'descriptive/observational']
STATUSES = ['demonstrated', 'speculated', 'cited']
SECTIONS = ['abstract', 'introduction', 'results', 'discussion', 'methods', 'other']

CLAIM_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['article_kind', 'claims'],
    'properties': {
        'article_kind': {'type': 'string', 'enum': ['research', 'review', 'other']},
        'claims': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['claim', 'status', 'evidence_type', 'quote', 'section',
                             'methods', 'species', 'genes', 'compounds'],
                'properties': {
                    'claim': {'type': 'string'},
                    'status': {'type': 'string', 'enum': STATUSES},
                    'evidence_type': {'type': 'string', 'enum': ETYPES},
                    'quote': {'type': 'string'},
                    'section': {'type': 'string', 'enum': SECTIONS},
                    'methods': {'type': 'array', 'items': {'type': 'string'}},
                    'species': {'type': 'array', 'items': {'type': 'string'}},
                    'genes': {'type': 'array', 'items': {'type': 'string'}},
                    'compounds': {'type': 'array', 'items': {'type': 'string'}},
                },
            },
        },
    },
}

INSTRUCTIONS = """You extract the scientific claims of one plant-science paper for a curated knowledge base.

Return 3-12 claims that matter for the paper's conclusions. For each claim:
- claim: one self-contained English sentence (who/what, the relation, the condition, the species). Name genes and compounds explicitly; do not write "this gene".
- status:
  - "demonstrated" = shown by THIS paper's own data (results, or conclusions directly drawn from its experiments).
  - "speculated" = the authors' hypothesis, model, interpretation beyond their data, or future direction ("may", "might", "we propose", "remains unclear").
  - "cited" = background attributed to earlier work or textbook knowledge.
  When unsure between demonstrated and speculated, choose speculated.
- evidence_type: the strongest inference the paper's own evidence supports for this claim:
  genetic perturbation (mutant/knockout/overexpression/CRISPR with phenotype), protein interaction (Y2H, Co-IP, BiFC, pull-down), DNA binding/regulation (ChIP, EMSA, promoter assays), expression/regulation (qPCR, RNA-seq, reporter expression changes), phenotypic/association (GWAS, QTL, correlation with traits), omics/co-occurrence (atlas, clustering, network, co-expression), descriptive/observational (anatomy, imaging, descriptions). For speculated/cited claims pick the type the statement would need.
- quote: copy ONE sentence (or a contiguous part of one, at least 8 words) from the text VERBATIM that supports the claim. Do not fix typos, do not merge sentences, do not paraphrase. Claims whose quote is not an exact substring of the text are discarded.
- section: where the quote comes from.
- methods, species (Latin binomials where possible), genes (official symbols as written), compounds: only items mentioned for this claim; empty lists are fine.

Set article_kind to "review" for reviews/perspectives, "other" for editorials, corrections, protocols without findings.
Do not invent claims that the text does not make."""


class Extraction:
    __slots__ = ('claims', 'dropped', 'model', 'article_kind', 'cached')

    def __init__(self, claims, dropped=0, model='', article_kind='research', cached=False):
        self.claims, self.dropped, self.model = claims, dropped, model
        self.article_kind, self.cached = article_kind, cached

    def demonstrated(self):
        return [c for c in self.claims if c['status'] == 'demonstrated']

    def to_json(self):
        return {'claims': self.claims, 'dropped': self.dropped, 'model': self.model,
                'article_kind': self.article_kind}


# ─────────────────────────── 客户端与可用性 ───────────────────────────
_CLIENT = None
_USED = 0


def set_client(client):
    """测试注入：client 需实现 client.beta.messages.create(**kw)。"""
    global _CLIENT, _USED
    _CLIENT, _USED = client, 0


def _cfg(key):
    import lit_config
    return lit_config.llm(key)


def _has_credentials():
    if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
        return True
    cfg_dir = os.path.join(os.path.expanduser('~'), '.config', 'anthropic')
    return os.path.isdir(cfg_dir) and bool(os.listdir(cfg_dir))


def _mode(key='enabled'):
    env = os.environ.get('KB_LLM', '').strip().lower()
    if env in ('0', 'off', 'false', 'no'):
        return 'false'
    if env in ('1', 'on', 'true', 'yes'):
        return 'true'
    return str(_cfg(key)).lower()


def available(key='enabled'):
    m = _mode(key)
    if m == 'false':
        return False
    if _CLIENT is not None:
        return True
    if not _has_credentials():
        if m == 'true':
            raise RuntimeError('llm.%s=true 但没有 Anthropic 凭据（ant auth login 或 ANTHROPIC_API_KEY）' % key)
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        if m == 'true':
            raise
        return False
    return True


def client():
    global _CLIENT
    if _CLIENT is None:
        import anthropic
        _CLIENT = anthropic.Anthropic(max_retries=3)
    return _CLIENT


def budget_left():
    return max(0, int(_cfg('max_papers_per_run')) - _USED)


def call_json(system, user, schema, max_tokens=16000):
    """一次结构化输出调用；返回 (dict, model_used)。拒答/截断抛 RuntimeError。"""
    resp = client().beta.messages.create(
        model=_cfg('model'),
        max_tokens=max_tokens,
        betas=['server-side-fallback-2026-07-01'],
        fallbacks='default',
        system=system,
        output_config={'effort': _cfg('effort'),
                       'format': {'type': 'json_schema', 'schema': schema}},
        messages=[{'role': 'user', 'content': user}],
    )
    stop = getattr(resp, 'stop_reason', None)
    if stop == 'refusal':
        raise RuntimeError('模型拒答（stop_reason=refusal）')
    if stop == 'max_tokens':
        raise RuntimeError('输出被截断（max_tokens）')
    text = next((b.text for b in resp.content if getattr(b, 'type', '') == 'text'), '')
    return json.loads(text), getattr(resp, 'model', _cfg('model'))


# ─────────────────────────── 引句校验 ───────────────────────────
_DASHES = dict.fromkeys(map(ord, '‐‑‒–—−'), '-')
_QUOTES = {ord('‘'): "'", ord('’'): "'", ord('“'): '"', ord('”'): '"',
           ord(' '): ' '}


def norm_text(s):
    s = (s or '').translate(_DASHES).translate(_QUOTES)
    s = re.sub(r'(\w)-\s*\n\s*(\w)', r'\1\2', s)       # PDF 断词连字符
    return re.sub(r'\s+', ' ', s).strip().lower()


def quote_ok(quote, normalized_source):
    q = norm_text(quote).strip(' .;,')
    return len(q.split()) >= 6 and q in normalized_source


def _clean_list(v, limit=8):
    out = []
    for x in v or []:
        x = re.sub(r'\s+', ' ', str(x)).strip()
        if x and x not in out and len(x) <= 80:
            out.append(x)
    return out[:limit]


def validate(data, source_text):
    """丢弃引句不是原文子串、枚举值非法的论断；返回 (claims, dropped)。"""
    src = norm_text(source_text)
    keep, dropped = [], 0
    for c in (data or {}).get('claims') or []:
        if (c.get('status') not in STATUSES or c.get('evidence_type') not in ETYPES
                or not (c.get('claim') or '').strip() or not quote_ok(c.get('quote'), src)):
            dropped += 1
            continue
        keep.append({
            'claim': re.sub(r'\s+', ' ', c['claim']).strip(),
            'status': c['status'],
            'evidence_type': c['evidence_type'],
            'quote': re.sub(r'\s+', ' ', c['quote']).strip(),
            'section': c.get('section') if c.get('section') in SECTIONS else 'other',
            'methods': _clean_list(c.get('methods')),
            'species': _clean_list(c.get('species'), 4),
            'genes': _clean_list(c.get('genes'), 12),
            'compounds': _clean_list(c.get('compounds'), 8),
        })
    return keep, dropped


# ─────────────────────────── 主入口 ───────────────────────────
def _cache_path(doi, text):
    h = hashlib.sha1(('%s|%s|%s|%s' % (PROMPT_VERSION, _cfg('model'), (doi or '').lower(),
                                        hashlib.sha1(text.encode('utf-8', 'ignore')).hexdigest())
                      ).encode()).hexdigest()
    return os.path.join(CACHE_DIR, h + '.json')


def extract_claims(fulltext, title='', doi='', log=None):
    """返回 Extraction；LLM 不可用/预算用尽/调用失败时返回 None（调用方退回正则）。"""
    global _USED
    log = log or (lambda m: print(m, file=sys.stderr))
    if not fulltext or not available():
        return None
    text = fulltext[:int(_cfg('max_input_chars'))]
    cp = _cache_path(doi, text)
    if os.path.exists(cp):
        try:
            with open(cp, encoding='utf-8') as fh:
                j = json.load(fh)
            claims, dropped = validate(j['raw'], text)
            return Extraction(claims, dropped, j.get('model', ''), j['raw'].get('article_kind', 'research'),
                              cached=True)
        except (OSError, ValueError, KeyError):
            pass
    if budget_left() <= 0:
        return None
    _USED += 1
    user = 'Title: %s\nDOI: %s\n\n<paper_text>\n%s\n</paper_text>' % (title, doi, text)
    try:
        data, model = call_json(INSTRUCTIONS, user, CLAIM_SCHEMA)
    except Exception as exc:   # 网络/拒答/解析失败都退回正则，不让单篇拖垮整批
        log('  ⚠ LLM 抽取失败，退回正则: %s: %s' % (type(exc).__name__, str(exc)[:120]))
        return None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cp, 'w', encoding='utf-8') as fh:
            json.dump({'raw': data, 'model': model, 'doi': doi}, fh, ensure_ascii=False)
    except OSError:
        pass
    claims, dropped = validate(data, text)
    if dropped:
        log('  · LLM 抽取丢弃 %d 条（引句非原文/字段非法）: %s' % (dropped, (title or doi)[:50]))
    return Extraction(claims, dropped, model, data.get('article_kind', 'research'))


def sidecar_path(slug):
    return os.path.join(EXTRACTIONS_DIR, slug + '.json')


def write_sidecar(slug, doi, ex, level='fulltext'):
    """level: fulltext | abstract（摘要级抽取，下游引用时标注）。"""
    os.makedirs(EXTRACTIONS_DIR, exist_ok=True)
    rec = dict(ex.to_json(), slug=slug, doi=doi, prompt_version=PROMPT_VERSION, level=level,
               created=datetime.now().strftime('%Y-%m-%d'))
    tmp = sidecar_path(slug) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(rec, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, sidecar_path(slug))


def drop_sidecar(slug, level=None):
    """删除 sidecar（level 给定时只删该层级的）。全文提炼覆盖摘要级时用，避免旧论断残留。"""
    sc = load_sidecar(slug)
    if sc is None or (level and sc.get('level', 'fulltext') != level):
        return False
    try:
        os.remove(sidecar_path(slug))
        return True
    except OSError:
        return False


def load_sidecar(slug):
    try:
        with open(sidecar_path(slug), encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def finding_line(c):
    """写进"核心发现"的一行：优先原文引句（≥60 字符，证据层质量闸门的下限），否则用归纳句；补句末标点。"""
    t = c['quote'] if len(c['quote']) >= 60 else c['claim']
    t = t.strip()
    return t if t[-1:] in '.!?' else t + '.'


def match_claim(sidecar, finding):
    """按引句把"核心发现"里的一句话对回 sidecar 里的论断。"""
    if not sidecar:
        return None
    f = norm_text(finding).strip(' .;,')
    if len(f) < 20:
        return None
    for c in sidecar.get('claims') or []:
        for k in ('quote', 'claim'):
            q = norm_text(c.get(k)).strip(' .;,')
            if q and (q in f or f in q):
                return c
    return None
