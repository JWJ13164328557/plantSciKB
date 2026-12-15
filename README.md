# PlantSciKB · Automated Literature Curation Pipeline for Plant Science

> Every day, automatically retrieve new papers for a chosen set of **research topics ×
> journals** → deduplicate and ingest → obtain full texts → extract key findings and
> evidence → generate **literature statistics reports** and **per-topic knowledge digests**,
> while keeping a traceable record of every step.
>
> This repository contains only code, configuration, and specification documents. The
> knowledge-base data (`concepts/`, `evidence/`, `raw/` …) live in the directory pointed to
> by `KB_BASE`.

```text
Retrieval (PubMed topic x species / core journal x topic / Crossref)
  → Dedup (DOI/PID/title) → Gates (journal / plant / topic / study organism) → paper pages
  → Full text (Europe PMC / Unpaywall / OpenAlex / preprints / Crossref TDM / publisher
    article pages / institutional subscription / drop folder; daily backfill of backlog)
  → Deep curation (LLM structured claims + verbatim quotes; regex fallback when no evidence;
    abstract-level curation with a flag when no full text)
  → Evidence objects (distinguish "demonstrated here / author speculation / cited prior work")
    → entities / relationships → topic synthesis
  → Statistics report + knowledge digest + knowledge synthesis (consensus / conflict / open
    questions) → self-check → git
```

## Contents

```text
plantSCI/
├── config/search.yaml   ★ Research topics (search terms), tracked journals, retrieval
│                          parameters — usually the only file you need to edit day to day
├── scripts/             All code used by the daily pipeline (all reachable from the entry point)
├── tools/               Manual maintenance & validation tools; gate evaluation, journal
│                          validation, run comparison, batch repair, auditing
├── archive/             Historical one-off batch scripts, kept for reference only
├── tests/               Offline tests (no network; replays PubMed XML fixtures)
├── docs/                Layer data specifications + optimisation notes
├── cron/                Scheduled-job examples
└── MANIFEST.md          One-line description of every script
```

## Quick start

```bash
pip install -r requirements.txt            # requests / PyYAML / PyMuPDF / anthropic (optional)
ant auth login                             # optional: enable LLM extraction & synthesis
                                           # (or export ANTHROPIC_API_KEY=...)

export KB_BASE=/path/to/your/kb            # knowledge-base root (required; otherwise it
                                           #   writes into the code directory)
export KB_CONTACT_EMAIL=you@example.org    # recommended: polite access for NCBI/Crossref;
                                           #   required by Unpaywall
export NCBI_API_KEY=xxxx                   # optional: PubMed rate limit from 3 to 10 req/s

bash scripts/daily_pipeline.sh --check     # preflight (deps, directories, config)
bash scripts/daily_pipeline.sh --dry-run   # show only the stage plan
bash scripts/daily_pipeline.sh             # run for real
```

Common variants:

```bash
bash scripts/daily_pipeline.sh --backfill --no-git          # 3-year backfill
bash scripts/daily_pipeline.sh --lookback-days 7            # 7-day lookback
bash scripts/daily_pipeline.sh --only phase8_9_stats        # regenerate stats & digests only
bash scripts/daily_pipeline.sh --from phase5_deep_curate    # resume a day from a given stage
bash scripts/daily_pipeline.sh --resume                     # resume from checkpoint
python3 scripts/literature_stats.py --since 2026-01-01      # stats for papers ingested after date
python3 scripts/knowledge_digest.py --theme stress-immunity # digest for a single topic
python3 scripts/knowledge_synthesis.py --theme hormone-signaling --no-llm  # consensus/conflict/open
python3 scripts/kb_index.py --sql "SELECT journal, COUNT(*) n FROM papers GROUP BY 1 ORDER BY n DESC LIMIT 10"
```

## How knowledge digests are produced

| Layer | Approach | Safeguards |
|---|---|---|
| Claim extraction (phase5) | When full text is available, ask Claude (`claude-opus-5-5`) for structured claims: the claim, `status` (demonstrated here / speculated by author / cited prior work), evidence type, method, species, gene, compound, and a **verbatim quote** | Quote must be a literal substring of the source, otherwise the claim is dropped; per-run paper cap; cache keyed by DOI + full-text hash; server-side fallbacks on refusal; regex signal-sentence fallback when no evidence or on failure |
| Evidence objects (phase6) | Only "demonstrated" claims enter `### Key findings` and generate evidence; speculation / background are listed separately under `### Speculation and background` | Evidence pages record `claim_status`, `extraction: llm/regex`, verbatim quote; old keyword-based verdicts kept as `evidence_type_prior` |
| Knowledge digest | `reports/knowledge_digest.md`: representative conclusions use only "demonstrated" claims; speculation listed separately as "to be validated" | — |
| Knowledge synthesis | `reports/synthesis/<topic>.md`: **consensus** (>=2 papers independently demonstrated), **conflict** (papers reach opposite conclusions), **open questions** (author-stated speculation / unresolved problems), each with `[[paper]]` links and quotes | LLM may only cite claim IDs; local validation that IDs exist, consensus has >=2 papers all "demonstrated", conflict sides come from different sources, else discarded; rule-based method (molecule pair + verb polarity) when no evidence |
| Co-occurrence hypotheses (old phase8) | **Frozen by default** (`knowledge.hypotheses: frozen`), replaced by "open questions" from synthesis | Set to `enabled` or run `--only phase8_hypotheses` if needed |

## Validation & tuning tools (`tools/`)

| Tool | Purpose |
|---|---|
| `eval_gates.py labels.csv` | Evaluate the ingestion gates on a manually-labeled sample: P/R/F1, per-layer false kills / blocks, misclassification list. Run before and after changing rules |
| `sample_for_labeling.py --n 100` | Sample "ingested / quarantined / rejected" entries (`.pipeline_state/rejects-*.jsonl`) from the real KB and produce a CSV to label |
| `validate_journals.py [--write]` | Validate core journal names against the NLM Catalog, resolving ISSN and MEDLINE abbreviations; with `--write`, journal channels switch to exact ISSN retrieval |
| `compare_retrieval.py --days 7` | Hit count and overlap between the same query run with `edat` vs `pdat` (read-only) |
| `compare_runs.py --dates D1 D2` / `--bases A B` | Compare statistics snapshots and retrieval funnels between two dates or two KBs |
| `backfill_metadata.py [--apply]` | Backfill paper pages missing journal/year or with implausible years (e.g. 2031) via PubMed (by PMID) and Crossref (by DOI); dry-run by default, auto-backup before writing |

## Configuring topics & journals: `config/search.yaml`

| Option | Effect |
|---|---|
| `topics[*].terms` | Search terms per research topic (matched as `"phrase"[Title/Abstract]` on PubMed; `*` is truncation) |
| `topics[*].channels` | Which channels it applies to: `pubmed` (daily primary search, auto-AND species filter), `multisource`, `journal` |
| `topics[*].theme` | Corresponding one of the eight themes (used for statistics grouping) |
| `journals.core` | Core journals: the scope of the journal-targeted channel; flagged ★ in stats; can be written as `{name: ..., issn: "xxxx-xxxx"}` for exact ISSN retrieval |
| `journals.allow` | Additional journals to allow; the JCR plant/agronomy list (`jcr_whitelist.py`) is merged in automatically |
| `journals.filter_mode` | `lenient` (default, keeps the older loose keyword allow-list) / `strict` (only journals in the list) |
| `retrieval.date_field` | `edat` (default, Entrez date, so nothing is missed daily) / `pdat` (legacy, publication date) |
| `retrieval.*` | Per-query counts, batch size, multisource lookback days, etc. |
| `llm.*` | LLM extraction/synthesis switch (`auto`/`true`/`false`), model, per-run paper cap, input-length cap |
| `knowledge.hypotheses` | `frozen` (default, freezes the co-occurrence hypothesis layer) / `enabled` |

To add a topic: append an `id / name / theme / channels / terms` block under `topics`. To add a tracked
journal: add it to `journals.core`. After editing, run `python3 -m pytest tests -q` to validate the config
(invalid channel / filter_mode raises an error).

## Outputs (all under `$KB_BASE`)

| Location | Contents |
|---|---|
| `concepts/papers/*.md` | One page per paper: metadata (incl. `journal`/`year`/`themes`), abstract, deep curation |
| `evidence/`, `entities/`, `relationships/` | Evidence objects, gene/compound entities, co-occurrence relationships |
| `synthesis/`, `hypotheses/` | Eight-topic synthesis pages; hypothesis pages (frozen by default, no longer updated) |
| `raw/papers/extractions/<slug>.json` | Structured claims from LLM extraction (with quote, status, evidence type) |
| **`reports/synthesis/<topic>.md`** | **Knowledge synthesis**: consensus / conflict / open questions, each with source and quote; `index.md` is the overview table |
| **`reports/literature_stats.md`** | **Literature statistics**: overview, by topic, top-40 journals, by year, monthly ingest, sources, species, suspected duplicates |
| **`reports/fulltext_gaps.md`** | **Full-text coverage & gaps**: contribution per channel, reason per missing paper, publishers with the largest gaps, prioritized manual-download list (`stats/fulltext_todo.csv`) |
| `raw/papers/maps/fulltext_ledger.json` / `fulltext_sources.tsv` | Full-text ledger (each DOI x channel: reason and next retry date) / full-text source register |
| `raw/papers/inbox/` | Drop folder: drop manually or institutionally downloaded PDFs here, auto-matched into the KB |
| `reports/theme_gaps.md` | Profile of papers not assigned to the eight themes: reasons, journals, enriched terms, and candidate suggestions ("add a keyword to a theme" / "new theme beyond the eight") |
| `reports/stats/*.csv` | Detail tables: `papers.csv`, `journals.csv`, `themes.csv`, `journal_theme_matrix.csv`, `duplicates.csv` … |
| **`reports/knowledge_digest.md`** | **Knowledge digest**: study species, high-frequency genes/compounds, evidence-strength structure, representative conclusions (with sources) and recent new papers per topic |
| `reports/digest/<topic>.md` | Per-topic digest pages |
| `daily_report.md` | Daily run report (retrieval-funnel reconciliation, reject details, quarantine records, self-check result) |
| `logs/pipeline/<run_id>/` | Per-run `pipeline.log`, `summary.json`, and per-stage outputs |

## Pipeline stages

Run `bash scripts/daily_pipeline.sh --list-stages` to see all stages and whether each is required.

| Stage | Contents |
|---|---|
| phase3_pubmed | PubMed topic x species retrieval and ingestion (required) |
| phase3b_multisource | Crossref supplemental retrieval (`KB_MULTISOURCE=crossref,openalex,s2` adds sources) |
| phase3c_journal | Core-journal x topic double-qualified retrieval |
| phase4_fulltext / 4c | New papers of the day: unified full-text locator (see "Full-text acquisition" below); merge |
| **phase4d_backlog** | **Backlog full-text fill**: match drop-folder PDFs to the KB by DOI/title and retry gaps by priority (max 200/day, 6 threads, 20-min total budget, early stop at zero yield, per-channel circuit breaker); new full texts are curated immediately |
| phase5_deep_curate | For papers with full text, curate species, methods, and key findings (LLM structured extraction, regex fallback) |
| **phase5b_abstract_curate** | **Abstract-level curation for papers without full text** (backfill abstract by PMID if missing); evidence/synthesis marked "abstract-level", later overwritten once full text arrives; also re-identifies species for pages whose species is a placeholder |
| phase5_5 / 5_6 | Quarantine of non-plant study objects and non-eight-topic papers (reversible) |
| phase6 / 6a / 6b | Evidence objects & entities; reclaim leftover non-plant; relationship layer |
| phase7 / phase8 | Synthesis-page refresh & body rebuild; hypothesis generation frozen by default |
| phase8_5 ~ 8_8 | Pollution self-check, PDF provenance register, KB health check, title repair |
| **phase8_9_stats** | **Statistics report + knowledge digest + knowledge synthesis + theme-gap profile** (new) |
| phase9 / 9_5 | Chinese titles, post-run closed-loop self-check |
| git_commit / git_push | Commit and push (disable with `--no-git` / `--no-push`) |

Subprocess output of long stages is streamed live to `logs/pipeline/<run_id>/<stage>.out` (can be
`tail -f`-ed) and rate-limited to `pipeline.log` (lines prefixed with `│`); when silent, a heartbeat
line every 2 minutes.

Exit codes: `0` success; `1` a required stage failed (or a degradation with `--strict`); `2`
argument/preflight failure; `3` another instance already running; `5` knowledge work finished but
git push failed (auto-retried twice). The last log line "conclusion: … (exit=N)" gives the reason.
When retrieval scripts run standalone, `4` means all queries failed (network or NCBI unreachable is no
longer treated as "0 papers today").

## Full-text acquisition (round-5 focus)

Without full text, downstream curation, evidence, and synthesis all degrade. Current approach:

1. **Unified locator** `scripts/fulltext_locate.py`, trying in order and stopping at the first valid
   full text: Europe PMC XML → Unpaywall → OpenAlex (incl. repository/preprint locations) →
   bioRxiv/medRxiv preprints (reverse-lookup by formal DOI) → Crossref TDM links →
   **publisher article pages** (round 7) → institutional subscription (optional). PDFs must pass a
   consistency check (the DOI or most content words of the title appear in the first 3 pages).
2. **Ledger & recheck**: per DOI x channel, record the reason and next re-check date. No OA version:
   re-check after 45 days; not in PMC: 60 days (embargo); network/rate-limit: 2 days; missing config
   (e.g. no email): no date recorded, re-check immediately once configured.
3. **Backlog fill** (`phase4d_backlog`): each day pick the "due" papers from the gap list (core
   journals, new papers first).
4. **Use your institutional access** (all read from env vars; respect your institution's subscription
   licence):
   - Easiest: drop library-downloaded PDFs into `$KB_BASE/raw/papers/inbox/`, or
     `export KB_FULLTEXT_INBOX=~/Zotero/storage` (copies only); filenames are arbitrary and matched by
     filename DOI → in-PDF DOI → title. See section 6 of `reports/fulltext_gaps.md`.
   - Automatic: `KB_EZPROXY_PREFIX="https://login.ezproxy.<school>.edu/login?url="`,
     `KB_FULLTEXT_COOKIES=~/cookies.txt` (Netscape format exported from the browser), or
     `KB_FULLTEXT_PROXY=http://...`; default interval >=5 s per request, daily cap <=60 papers
     (`KB_INSTITUTION_GAP` / `KB_INSTITUTION_DAILY_MAX`).
   - Publisher TDM tokens: `KB_ELSEVIER_API_KEY`, `KB_WILEY_TDM_TOKEN`, or `KB_TDM_HEADERS_FILE`
     (`{"host": {"Header": "value"}}`).
5. **Publisher article-page channel** (`publisher`, round 7): resolve the DOI to the publisher article
   page, read the `citation_pdf_url` metadata (present on almost all publishers); if absent, use the
   publisher's PDF URL rules (Wiley `/doi/pdfdirect/`, Springer `/content/pdf/`, Nature `.pdf`, BMC,
   Frontiers, MDPI, ScienceDirect, Atypon platform `/doi/pdf/`, etc.) and download with **your own
   access rights** (campus IP / VPN direct; also use `KB_FULLTEXT_COOKIES` / `KB_FULLTEXT_PROXY` /
   `KB_EZPROXY_PREFIX` when set).
   Rules: >=5 s between requests to the same domain (`KB_PUBLISHER_GAP`); <=40 requests per domain per
   run (`KB_PUBLISHER_DOMAIN_MAX`); respect robots.txt; on captcha / bot challenge **only back off**
   (disable that domain for this run, retry in 14 days); after 3 consecutive 403s, also disable the
   domain; never impersonate or bypass. Failure reasons (paywall / 403 / captcha / robots / no PDF link
   on page) go into the ledger and the "by domain" table of the gap report.
   Local diagnosis: `python3 tools/probe_publisher.py <DOI> ...` prints each step.
6. **Abstract-level fallback**: for papers still without full text, extract conclusion sentences and
   species from the abstract (`**Source type**: Abstract`); evidence is tagged `evidence_level:
   "abstract"`, and synthesis/digest mark "abstract-level" sources; consensus supported only at
   abstract level is noted separately.

Manual commands:

```bash
export KB_CONTACT_EMAIL=you@your-institution.edu          # step one, cheapest
python3 scripts/fulltext_locate.py --backlog --budget 100  # trial 100 papers; prints per-channel
                                                            #  gains and not-obtained reasons at the end
python3 tools/probe_publisher.py 10.1111/nph.18000         # can the publisher channel download on
                                                            #  your network? (writes nothing)
python3 scripts/fulltext_locate.py --backlog --channels publisher --budget 30 --workers 2
python3 scripts/fulltext_inbox.py --dry-run                # how many papers the drop folder matches
python3 scripts/fulltext_gaps.py                           # generate reports/fulltext_gaps.md
```

## When versioning goes wrong

`python tools/git_doctor.py` (read-only) detects: stale `.git/index.lock`, runs that never reached the
git stage (killed / `--no-git`), the type of the last failed push (remote ahead / auth / network), and
the distribution of pending changes by top-level directory, then gives recovery steps that do not lose
data; `--clear-lock` removes a stale lock; `--commit` commits the pending changes in batches by
top-level directory.

## Tests

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests -q
```

All tests are offline: they replay PubMed / NLM Catalog responses and use a fake Claude client. They
cover parsing, DOI normalisation, deduplication, gates and gate evaluation, page-YAML validity,
funnel reconciliation, LLM quote validation and refusal fallback, evidence-layer integration,
consensus/conflict/open-question validation, SQLite incremental caching, journal ISSN clauses, run
comparison, and the pipeline CLI.

## Scheduling

See `cron/install.md` (system crontab or Hermes cron, daily at 08:00).

## What this round of optimisation changed

See [`docs/optimisation-notes.md`](docs/optimisation-notes.md): the list of fixed issues, structural
reorganisation, behaviour changes, and migration notes.

## Known limitations

- Full text of subscription journals requires institutional access (drop folder / institutional proxy /
  TDM token); without any of these only abstract-level curation is possible, and reports report the
  full-text and curation level honestly.
- The full-text channels are only tested against offline fake HTTP (the build environment cannot reach
  these APIs); real hit rates must be measured on your machine with
  `fulltext_locate.py --backlog --budget 100`.
- Without LLM credentials, evidence types, genes/compounds/species are auto-tagged by rules, and the
  rule-based synthesis is only a hint; please check against the original before citing.
- The LLM path is only tested against an offline fake client; real-call quality and cost should be
  spot-checked on your KB (see round 2 in `docs/optimisation-notes.md`).
- The journal-targeted channel matches by journal name `[Journal]` by default; after running
  `tools/validate_journals.py --write` it switches to ISSN.
- Full text only uses legal channels (open access, preprints, publisher TDM, your own institutional
  subscription); the Sci-Hub channel has been removed.

## Licence

Code is MIT (see `LICENSE`). Knowledge content is suggested under CC BY 4.0; original paper text,
figures, and abstracts remain the copyright of their authors and publishers.
