# -*- coding: utf-8 -*-
"""离线测试夹具：临时知识库 + 回放 PubMed XML，不访问网络。"""
import atexit
import json
import os
import shutil
import sys
import tempfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO, 'scripts')
FIXTURES = os.path.join(REPO, 'tests', 'fixtures')

# kb_paths 在 import 时解析 KB_BASE，必须在导入任何脚本前设置
_KB = tempfile.mkdtemp(prefix='plantsci_kb_')
os.environ['KB_BASE'] = _KB
atexit.register(shutil.rmtree, _KB, True)
os.environ.pop('APP_DIR', None)
os.environ.pop('NCBI_API_KEY', None)
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

KB_DIRS = ('concepts/papers', 'evidence', 'entities', 'relationships', 'synthesis',
           'hypotheses', 'research-programs', 'raw/papers/all_pdfs', 'raw/papers/fulltext')


def _reset_kb():
    for name in os.listdir(_KB):
        p = os.path.join(_KB, name)
        shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    for d in KB_DIRS:
        os.makedirs(os.path.join(_KB, d), exist_ok=True)


@pytest.fixture
def kb():
    _reset_kb()
    return _KB


@pytest.fixture
def efetch_xml():
    with open(os.path.join(FIXTURES, 'efetch_batch.xml'), encoding='utf-8') as fh:
        return fh.read()


@pytest.fixture
def fake_eutils(monkeypatch, efetch_xml):
    """把 pubmed_client._post 换成离线回放；返回调用记录。"""
    import pubmed_client
    calls = []
    ids = ['40000001', '40000002', '40000003', '40000004']

    def _post(endpoint, params, timeout=30):
        calls.append((endpoint, dict(params)))
        if endpoint == 'esearch.fcgi':
            return json.dumps({'esearchresult': {'idlist': ids}})
        if endpoint == 'efetch.fcgi':
            return efetch_xml
        raise AssertionError(endpoint)

    monkeypatch.setattr(pubmed_client, '_post', _post)
    monkeypatch.setattr(pubmed_client, '_throttle', lambda: None)
    return calls


def write_page(kb, slug, doi='', pmid='', title='Existing page', created='2026-01-01',
               themes='[]', journal='New Phytologist', year='2025', extra=''):
    path = os.path.join(kb, 'concepts', 'papers', slug + '.md')
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write('---\ntitle: "%s"\ncreated: %s\ntype: concept\nthemes: %s\n' % (title, created, themes))
        if pmid:
            fh.write('pmid: %s\n' % pmid)
        fh.write('doi: %s\n---\n\n# %s\n\n## 论文信息\n- **期刊**: %s (%s)\n\n%s'
                 % (doi, title, journal, year, extra))
    return path
