# -*- coding: utf-8 -*-
"""知识层离线测试：LLM 抽取（假客户端）、引句校验、证据层对接、主题综述（规则法 + LLM 校验）。"""
import json
import os
import subprocess
import sys

import pytest

from conftest import REPO, write_page

FULLTEXT = (
    "Abstract. Brassinosteroids regulate plant growth. "
    "Here we show that BZR1 directly binds the promoter of PIF4 and activates its expression in Arabidopsis seedlings. "
    "The bzr1-1D mutant displayed elongated hypocotyls under warm temperature. "
    "It remains unclear whether BZR1 also controls PIF4 protein stability in roots. "
    "Previous work showed that BIN2 phosphorylates BZR1 (Smith et al., 2010)."
)


class _Block:
    type = 'text'

    def __init__(self, text):
        self.text = text


class _Resp:
    def __init__(self, payload, stop='end_turn'):
        self.content = [_Block(json.dumps(payload))]
        self.stop_reason = stop
        self.model = 'claude-opus-5-5'


class FakeClient:
    def __init__(self, payloads, stop='end_turn'):
        self.payloads = list(payloads)
        self.calls = []
        self.stop = stop
        self.beta = self
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        return _Resp(self.payloads.pop(0), self.stop)


def _claim(text, status, etype, quote, genes=()):
    return {'claim': text, 'status': status, 'evidence_type': etype, 'quote': quote,
            'section': 'results', 'methods': [], 'species': ['Arabidopsis thaliana'],
            'genes': list(genes), 'compounds': []}


EXTRACTION = {'article_kind': 'research', 'claims': [
    _claim('BZR1 binds the PIF4 promoter and activates PIF4 expression.', 'demonstrated',
           'DNA binding/regulation',
           'BZR1 directly binds the promoter of PIF4 and activates its expression in Arabidopsis seedlings',
           ['BZR1', 'PIF4']),
    _claim('BZR1 may control PIF4 protein stability in roots.', 'speculated', 'expression/regulation',
           'It remains unclear whether BZR1 also controls PIF4 protein stability in roots', ['BZR1', 'PIF4']),
    _claim('BZR1 is degraded by light.', 'demonstrated', 'genetic perturbation',
           'BZR1 is rapidly degraded by blue light in all tissues we examined', ['BZR1']),   # 编造引句
]}


@pytest.fixture
def llm(monkeypatch):
    import llm_extract
    monkeypatch.delenv('KB_LLM', raising=False)
    yield llm_extract
    llm_extract.set_client(None)


def test_quote_validation_drops_fabricated(kb, llm):
    fake = FakeClient([EXTRACTION])
    llm.set_client(fake)
    ex = llm.extract_claims(FULLTEXT, 'T', '10.1/x')
    assert ex is not None and ex.dropped == 1
    assert [c['status'] for c in ex.claims] == ['demonstrated', 'speculated']
    kw = fake.calls[0]
    assert kw['model'] == 'claude-opus-5-5' and kw['fallbacks'] == 'default'
    assert kw['output_config']['format']['type'] == 'json_schema'
    # 缓存：第二次不再调用
    ex2 = llm.extract_claims(FULLTEXT, 'T', '10.1/x')
    assert ex2.cached and len(fake.calls) == 1


def test_refusal_falls_back_to_regex(kb, llm):
    llm.set_client(FakeClient([EXTRACTION], stop='refusal'))
    assert llm.extract_claims(FULLTEXT + ' x', 'T', '10.1/y', log=lambda m: None) is None


def test_no_credentials_means_unavailable(kb, llm, monkeypatch):
    llm.set_client(None)
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    monkeypatch.delenv('ANTHROPIC_AUTH_TOKEN', raising=False)
    monkeypatch.setenv('HOME', str(kb))
    assert llm.available() is False
    assert llm.extract_claims(FULLTEXT, 'T', '10.1/z') is None


def test_evidence_uses_llm_type_and_status(kb, llm):
    import batch_evidence_objects as beo
    llm.set_client(FakeClient([EXTRACTION]))
    ex = llm.extract_claims(FULLTEXT, 'T', '10.1/x')
    llm.write_sidecar('ms-10-1-x', '10.1/x', ex)
    beo._SIDECARS.clear()
    paper = {'slug': 'ms-10-1-x', 'doi': '10.1/x', 'tags': ['papers'], 'species': ['Arabidopsis thaliana'],
             'themes': ['hormone-signaling'], 'title': 'T', 'abstract': ''}
    finding = 'BZR1 directly binds the promoter of PIF4 and activates its expression in Arabidopsis seedlings.'
    page = beo.render_evidence('ms-10-1-x-f1', paper, finding, ['BZR1'], [], '2026-12-13', 'Arabidopsis thaliana')
    assert 'evidence_type: "DNA binding/regulation"' in page
    assert 'claim_status: "demonstrated"' in page and 'extraction: "llm"' in page
    assert '原文引句' in page and 'PIF4' in page


def _seed_theme(kb, llm):
    """两篇论文对 BZR1-PIF4 同向证明，第三篇相反；外加一条推测。"""
    t = '[hormone-signaling]'
    for slug in ('ms-a', 'ms-b', 'ms-c'):
        write_page(kb, slug, doi='10.1/' + slug, title=slug, themes=t)
    def side(slug, claims):
        llm.write_sidecar(slug, '10.1/' + slug, llm.Extraction(claims, model='fake'))
    side('ms-a', [_claim('BZR1 activates PIF4 expression in hypocotyls.', 'demonstrated',
                         'DNA binding/regulation', 'BZR1 activates PIF4 expression in hypocotyls of seedlings',
                         ['BZR1', 'PIF4']),
                  _claim('BZR1 may stabilize PIF4 protein.', 'speculated', 'expression/regulation',
                         'it remains unclear whether BZR1 stabilizes PIF4 protein', ['BZR1', 'PIF4'])])
    side('ms-b', [_claim('BZR1 promotes PIF4 transcription at warm temperature.', 'demonstrated',
                         'genetic perturbation', 'BZR1 promotes PIF4 transcription at warm temperature in mutants',
                         ['BZR1', 'PIF4'])])
    side('ms-c', [_claim('BZR1 represses PIF4 in roots.', 'demonstrated', 'expression/regulation',
                         'BZR1 represses PIF4 transcription in roots under phosphate starvation',
                         ['BZR1', 'PIF4'])])


def test_rule_synthesis_consensus_conflict_open(kb, llm):
    import kb_scan
    import knowledge_synthesis as ks
    _seed_theme(kb, llm)
    papers = kb_scan.scan_papers()
    pool = ks.build_pool('hormone-signaling', papers, [], kb_scan.scan_claims(papers))
    syn = ks.rule_synthesis(pool)
    assert any(c['n_papers'] == 2 for c in syn['consensus'])
    assert syn['conflicts'] and syn['open_questions']
    md = ks.render('hormone-signaling', '激素', pool, syn)
    assert '[[ms-a]]' in md and '[[ms-c]]' in md and '作者推测' in md


def test_llm_synthesis_is_validated(kb, llm):
    import kb_scan
    import knowledge_synthesis as ks
    _seed_theme(kb, llm)
    papers = kb_scan.scan_papers()
    pool = ks.build_pool('hormone-signaling', papers, [], kb_scan.scan_claims(papers))
    ids = {c['slug']: c['id'] for c in pool if c['status'] == 'demonstrated'}
    payload = {'summary': '概况',
               'consensus': [{'statement': 'BZR1 激活 PIF4', 'claim_ids': [ids['ms-a'], ids['ms-b']]},
                             {'statement': '单篇不算共识', 'claim_ids': [ids['ms-a']]},
                             {'statement': '编造编号', 'claim_ids': ['nope#1', 'nope#2']}],
               'conflicts': [{'statement': '方向相反', 'side_a_ids': [ids['ms-a']],
                              'side_b_ids': [ids['ms-c']], 'possible_reasons': '组织不同'}],
               'open_questions': [{'question': 'BZR1 是否稳定 PIF4 蛋白？', 'why': '作者推测',
                                   'claim_ids': ['ms-a#2']}]}
    llm.set_client(FakeClient([payload]))
    syn = ks.llm_synthesis('激素', pool, log=lambda m: None)
    assert syn['method'] == 'llm' and syn['dropped'] == 2
    assert len(syn['consensus']) == 1 and syn['consensus'][0]['n_papers'] == 2
    assert len(syn['conflicts']) == 1 and len(syn['open_questions']) == 1


def test_synthesis_cli_offline(kb, llm):
    _seed_theme(kb, llm)
    env = dict(os.environ, KB_BASE=kb, KB_LLM='off')
    r = subprocess.run([sys.executable, '-I', os.path.join(REPO, 'scripts', 'knowledge_synthesis.py'),
                        '--theme', 'hormone-signaling'], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    md = open(os.path.join(kb, 'reports', 'synthesis', 'hormone-signaling.md'), encoding='utf-8').read()
    assert '## 共识' in md and '## 冲突与不一致' in md and '## 开放问题' in md


def test_gate_eval_on_seed_labels(kb):
    sys.path.insert(0, os.path.join(REPO, 'tools'))
    import eval_gates
    rows = eval_gates.load_labels(os.path.join(REPO, 'tests', 'fixtures', 'gate_labels_seed.csv'))
    m, errors = eval_gates.run(rows)
    assert m['n'] == len(rows) >= 20
    assert m['recall'] >= 0.9 and m['precision'] >= 0.9, errors


def test_finding_line_passes_evidence_quality_gate(llm):
    import batch_evidence_objects as beo
    c = EXTRACTION['claims'][0]
    line = llm.finding_line(c)
    assert line.endswith('.') and beo.finding_quality_ok(line)
    assert llm.match_claim({'claims': [c]}, line) is c
