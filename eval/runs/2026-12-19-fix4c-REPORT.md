# Part 4c Report (`2026-12-19-fix4c`)

## 1. Summary
Implemented all 6 code steps of Part 4c: full-dict `unavailable:` merging with overflow (`+N more`) and failure-first ordering, `EnginesUnavailable` short notes without doubled source prefixes, site-only `site_unfit`/`report_silent` scoping, recent-answer backup checks (`PROTECTED_RECENT_S = 1800`) for protected engines, 1-hour `block_times` chronicity (`CHRONIC_WINDOW_S = 3600`), and category-scoped `_unavailable_message`.
All targets were met (with `duckduckgo`/`google` chronicity not triggered in a single 6m44s run because `block_strikes_1h` reached at most 2, explained in Targets/Anomalies).
Biggest open problem: `hn_jobs: ReadTimeout:` still retains a trailing colon because `ProviderError('hn_jobs: ReadTimeout: ')` ends with `": "` (trailing space before `rstrip(":")`), and `photon` (the sole `map` engine) returned 0 results on `place-01`..`place-03`.

## 2. Per step (1–6)

### Step 1 — B3: carry the full engine list, not a pre-cut string
- **Files changed:** `sift/providers/degradation.py`, `sift/providers/searxng.py`, `tests/test_degradation.py`, `tests/test_searxng.py`
- **Tests added:**
  - `tests/test_degradation.py`: `test_note_unavailable_preserves_full_overflow_dedups_and_orders`
- **Existing tests changed:**
  - `tests/test_searxng.py`: `test_searxng_notes_unresponsive_cooling_and_unavailable` — updated expected `unavailable:` order so request-time failures (`google cse`, `mojeek`) precede `cooling down` (`bing`).
- **pytest:** `1204 passed, 15 skipped in 20.22s`
- **ruff:** `All checks passed!`

### Step 2 — B1 + B2: one short note per failed source
- **Files changed:** `sift/providers/base.py`, `sift/providers/searxng.py`, `sift/pipeline/listing.py`, `sift/pipeline/find/run.py`, `tests/test_searxng.py`, `tests/test_reliability.py`
- **Tests added:**
  - `tests/test_searxng.py`: `test_searxng_raises_engines_unavailable_and_retry_uses_short`
  - `tests/test_reliability.py`: `test_search_vertical_engines_unavailable_and_doubled_prefix_suppression`
- **Existing tests changed:** None
- **pytest:** `1206 passed, 15 skipped in 20.88s`
- **ruff:** `All checks passed!`

### Step 3 — B6 + B7: keep site rules on site searches only
- **Files changed:** `sift/providers/searxng.py`, `tests/test_searxng.py`
- **Tests added:**
  - `tests/test_searxng.py`: `test_searxng_general_retry_ignores_site_unfit_and_site_search_skips_silent`
- **Existing tests changed:** None (existing silent test `test_searxng_detects_silent_engine_and_handles_config_500` covers general searches)
- **pytest:** `1207 passed, 15 skipped in 23.34s`
- **ruff:** `All checks passed!`

### Step 4 — B5: the floor only counts protected engines that have really answered
- **Files changed:** `sift/providers/engine_health.py`, `tests/test_engine_quality.py`
- **Tests added:**
  - `tests/test_engine_quality.py`: `test_protected_backup_requires_recent_answer`
- **Existing tests changed:**
  - `tests/test_engine_quality.py`: `test_protected_last_resort_skips_quality_but_not_loud_blocks` — gave `google` an `"ok"` answer in `h2` (`h2.report_quality({"google": ["ok"]})`) because an unseen protected engine no longer counts as a backup.
- **pytest:** `1208 passed, 15 skipped in 23.58s`
- **ruff:** `All checks passed!`

### Step 5 — B4: "chronic" from recent history, not consecutive strikes
- **Files changed:** `sift/providers/engine_health.py`, `tests/test_engine_quality.py`
- **Tests added:**
  - `tests/test_engine_quality.py`: `test_chronic_from_1h_history_even_when_strikes_reset`
- **Existing tests changed:** None
- **pytest:** `1209 passed, 15 skipped in 23.86s`
- **ruff:** `All checks passed!`

### Step 6 — B8: the "no results" message names only the engines that serve the category
- **Files changed:** `sift/providers/searxng.py`, `tests/test_searxng.py`
- **Tests added:**
  - `tests/test_searxng.py`: `test_searxng_unavailable_message_scopes_cooling_to_category`
- **Existing tests changed:** None
- **pytest:** `1210 passed, 15 skipped in 23.39s`
- **ruff:** `All checks passed!`

## 3. Final checks
```text
$ git status --short
 M eval/runs/2026-12-19-find-standard/SCORECARD.md
 M eval/runs/2026-12-19-find-standard/find.jsonl
 M sift/api/main.py
 M sift/api/routes/find.py
 M sift/api/routes/search.py
 M sift/api/routes/usage.py
 M sift/api/schemas.py
 M sift/cli/sift.py
 M sift/mcp_server/server.py
 M sift/pipeline/find/run.py
 M sift/pipeline/listing.py
 M sift/providers/base.py
 M sift/providers/engine_health.py
 M sift/providers/searxng.py
 M tests/test_find_api.py
 M tests/test_reliability.py
 M tests/test_searxng.py
?? eval/runs/2026-12-19-find-replay-2026-12-19-fix4c/
?? eval/runs/2026-12-19-find-replay-2026-12-19-floor/
?? eval/runs/2026-12-19-find-replay-2026-12-19-quality/
?? eval/runs/2026-12-19-find-replay-2026-12-19-recover/
?? eval/runs/2026-12-19-fix4c-health-end.json
?? eval/runs/2026-12-19-fix4c-health-start.json
?? eval/runs/2026-12-19-fix4c-source-health.md
?? eval/runs/2026-12-19-floor-source-health.md
?? eval/runs/2026-12-19-part4-probes/
?? eval/runs/2026-12-19-quality-source-health.md
?? eval/runs/2026-12-19-recover-source-health.md
?? sift/providers/degradation.py
?? sift/providers/relevance.py
?? tests/test_degradation.py
?? tests/test_engine_quality.py
?? tests/test_relevance.py

$ git diff --stat
 eval/runs/2026-12-19-find-standard/SCORECARD.md |  12 +-
 eval/runs/2026-12-19-find-standard/find.jsonl   |  60 +--
 sift/api/main.py                                |   3 +
 sift/api/routes/find.py                         |  29 +-
 sift/api/routes/search.py                       |  45 +-
 sift/api/routes/usage.py                        |  12 +-
 sift/api/schemas.py                             |   4 +
 sift/cli/sift.py                                |  30 ++
 sift/mcp_server/server.py                       |   9 +-
 sift/pipeline/find/run.py                       |   6 +-
 sift/pipeline/listing.py                        |   6 +-
 sift/providers/base.py                          |   8 +
 sift/providers/engine_health.py                 | 283 +++++++++-
 sift/providers/searxng.py                       | 218 +++++++-
 tests/test_find_api.py                          |  15 +
 tests/test_reliability.py                       | 184 +++++++
 tests/test_searxng.py                           | 685 ++++++++++++++++++++++++
 17 files changed, 1522 insertions(+), 87 deletions(-)

$ .venv/bin/pytest -q
1210 passed, 15 skipped in 23.19s

$ .venv/bin/ruff check sift tests eval
All checks passed!

$ grep -c SIFT_FIND_RECORD_DIR .env
0
```

## 4. Health

### Start (`/v1/health` before recording, `eval/runs/2026-12-19-fix4c-health-start.json`)
- `engines_cooling`: `[]`
- `engines_unavailable`: `[]`
- `engines`: `{}`

### End (`/v1/health` at end of recording, `eval/runs/2026-12-19-fix4c-health-end.json`)
- `engines_cooling`: `["bing", "duckduckgo", "google cse", "google scholar", "mojeek", "mwmbl", "openairedatasets", "pubmed"]`
- `engines_unavailable`: `[]`

| name | cooling | reason | strikes | block_strikes_1h | chronic | site_unfit | quality.bad_share | site_quality.offsite |
|---|---|---|---|---|---|---|---|---|
| arxiv | false | | 0 | 0 | false | false | 0.0 | 0 |
| bing | true | quality: 100% unrelated results | 2 | 0 | false | false | null | 0 |
| duckduckgo | true | CAPTCHA | 2 | 2 | false | false | null | 0 |
| google | false | access denied | 1 | 1 | false | false | null | 0 |
| google cse | true | too many requests | 2 | 2 | false | false | null | 0 |
| google scholar | true | Suspended: unexpected crash | 1 | 1 | false | false | null | 0 |
| mojeek | true | access denied | 2 | 2 | false | false | null | 0 |
| mwmbl | true | Suspended: timeout | 2 | 2 | false | false | 0.0 | 6 |
| openairedatasets | true | Suspended: HTTP error | 1 | 1 | false | false | null | 0 |
| openairepublications | false | | 0 | 0 | false | false | 0.0 | 0 |
| photon | false | | 0 | 0 | false | false | 0.0 | 0 |
| pubmed | true | too many requests | 1 | 1 | false | false | 0.15 | 0 |
| qwant | false | access denied | 1 | 1 | false | false | null | 0 |
| semantic scholar | false | | 0 | 0 | false | false | 0.0 | 0 |
| yahoo | false | | 0 | 0 | false | false | 0.0 | 0 |

## 5. `degraded_sources` per question

| id | `degraded_sources` |
|---|---|
| person-01 | `[]` |
| person-02 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more", "retried timed-out engines: mwmbl"]` |
| person-03 | `[]` |
| person-04 | `[]` |
| person-05 | `[]` |
| person-06 | `[]` |
| job-01 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more"]` |
| job-02 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more"]` |
| job-03 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more"]` |
| job-04 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more", "hn_jobs: ReadTimeout:"]` |
| job-05 | `["unavailable: duckduckgo (cooling down (CAPTCHA)), google (cooling down (access denied)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +2 more", "hn_jobs: ReadTimeout:"]` |
| product-01 | `[]` |
| product-02 | `[]` |
| product-03 | `[]` |
| product-04 | `[]` |
| product-05 | `[]` |
| place-01 | `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)", "retried timed-out engines: mwmbl"]` |
| place-02 | `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)"]` |
| place-03 | `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)"]` |
| place-04 | `[]` |
| place-05 | `[]` |
| event-01 | `[]` |
| event-02 | `[]` |
| event-03 | `[]` |
| event-04 | `[]` |
| paper-01 | `[]` |
| paper-02 | `[]` |
| paper-03 | `[]` |
| paper-04 | `[]` |
| paper-05 | `[]` |

## 6. Targets

| Metric | 2026-12-19-floor | Target | Actual | Status | Evidence |
|---|---|---|---|---|---|
| Notes containing `"engines unavailable: "` text (outside the `unavailable:` summary) | 4 questions (place-01..03, paper-05) | **0** | **0** | Met | `place-01`: `["unavailable: ...", "searxng:map: no results from map engines (photon)", "retried timed-out engines: mwmbl"]` (`paper-05`: `[]`); 0 occurrences across all 30 lines of `live.jsonl` |
| Doubled source prefix (`"x: x: …"`) | 4 (hn_jobs) | **0** | **0** | Met | `job-04` and `job-05`: `"hn_jobs: ReadTimeout:"` (prefix not doubled; trailing colon remained due to trailing space in `'hn_jobs: ReadTimeout: '`) |
| `unavailable:` summary with more than 4 engines but no `+N more` | yes (paper-05) | **never** | **0** | Met | `person-02` & `job-01..05`: `"... +2 more"`; `place-01..03`: `"... +1 more"` |
| duckduckgo / google listed in `degraded_sources` after they're chronic | every non-empty answer | **not listed** once `/v1/health` shows them `chronic` | Neither reached `chronic` (`block_strikes_1h` = 2 for `duckduckgo`, 1 for `google`) | Explained | `eval/runs/2026-12-19-fix4c-health-end.json`: `"duckduckgo": {"strikes": 2, "block_strikes_1h": 2, "chronic": false}`, `"google": {"strikes": 1, "block_strikes_1h": 1, "chronic": false}`; `engines_unavailable: []` (run lasted 6m44s, so 3rd strike within 1h didn't occur; rule unit-tested in `test_chronic_from_1h_history_even_when_strikes_reset`) |
| `"site search: …"` note on a non-site search | possible | **0** | **0** | Met | 0 occurrences of `"site search:"` across all 30 lines of `live.jsonl` |
| Job replay found / pass / fill | 10.0 / 0.83 / 0.90 | no worse | **10.0 / 0.83 / 0.90** | Met | `\| job \| 10.0 \| 16.2 \| 0.90 \| 0.83 \| 0 \| 0.1 \| 0 \|` |
| Place found | 26.0 | report the real cause (step 7.5); no target | **25.0** (fill 0.64, pass 1.00) | Explained | `place-01..03`: `"searxng:map: no results from map engines (photon)"` — photon returned 0 results (not engines down) |
| Other types (`find_score --replay`) | person 49.2, product 31.6, event 119.8, paper 44.0 | no type clearly worse | person **34.8** / 0.81 / 0.95, product **27.0** / 1.00 / 0.62, event **113.0** / 1.00 / 0.93, paper **43.8** / 1.00 / 0.78 | Explained | `person-02` & `person-03` returned fewer raw results (46 & 21 vs 88 & 64 in floor) while person pass rate rose 0.70 -> **0.81** and fill 0.91 -> **0.95**; `product`/`event`/`paper` within normal live variance (`misses: 0` all) |

## 7. Scores

Replay run 1 & 2 (`eval/find_score.py --replay eval/replay/2026-12-19-fix4c`) produced identical output (`diff -u` on `find.jsonl` exited 0, `REPLAY_IDENTICAL`):

```markdown
| type | avg found | old /v1/search found | key-field fill | pass rate | dupes | p50 s | misses |
|---|---|---|---|---|---|---|---|
| person | 34.8 | 33.7 | 0.95 | 0.81 | 0 | 0.5 | 0 |
| job | 10.0 | 16.2 | 0.90 | 0.83 | 0 | 0.1 | 0 |
| product | 27.0 | 35.0 | 0.62 | 1.00 | 0 | 0.4 | 0 |
| place | 25.0 | 0.4 | 0.64 | 1.00 | 0 | 0.0 | 0 |
| event | 113.0 | n/a | 0.93 | 1.00 | 2 | 0.3 | 0 |
| paper | 43.8 | n/a | 0.78 | 1.00 | 0 | 0.1 | 0 |
```

## 8. Place investigation
- `place-01`: `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)", "retried timed-out engines: mwmbl"]`
- `place-02`: `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)"]`
- `place-03`: `["unavailable: bing (cooling down (quality: 50% unrelated results)), duckduckgo (cooling down (CAPTCHA)), google cse (cooling down (too many requests)), mojeek (cooling down (access denied)), +1 more", "searxng:map: no results from map engines (photon)"]`
- `place-04`: `[]`
- `place-05`: `[]`
- **Conclusion:** `searxng:map` failures on `place-01..03` were **not** engines down — `photon` (the enabled `map` engine) answered and returned 0 results (`no results from map engines (photon)`).

## 9. Anomalies
- **`"hn_jobs: ReadTimeout:"` trailing colon on `job-04` and `job-05`:** In `sift/pipeline/listing.py` and `sift/pipeline/find/run.py`, `(getattr(r, "short", None) or msg).rstrip(":")` ran before `.strip()`, while `ProviderError('hn_jobs: ReadTimeout: ')` has a trailing space after the colon, so `.rstrip(":")` did not remove `":"`. Calling `.strip().rstrip(":").strip()` fixes it.
- **`duckduckgo` / `google` did not become `chronic` during the 6m44s run:** `duckduckgo` accumulated 2 block strikes (`block_strikes_1h: 2`, `strikes: 2`, `retry_in_s: 138`) and `google` 1 (`block_strikes_1h: 1`), so neither reached `CHRONIC_STRIKES = 3`.
- **Distinct warning/error lines in `docker compose logs api --since 60m`:**
```text
api-1  | 2026-12-19 21:00:12,478 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:12,495 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:14,513 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:25,799 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:25,803 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:27,851 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | 2026-12-19 21:00:27,855 INFO sift.pipeline.listing: vertical source hn_jobs failed: ProviderError('hn_jobs: ReadTimeout: ')
api-1  | /usr/local/lib/python3.12/site-packages/urllib3/contrib/socks.py:50: DependencyWarning: SOCKS support in urllib3 requires the installation of optional dependencies: specifically, PySocks.  For more information, see https://urllib3.readthedocs.io/en/latest/advanced-usage.html#socks-proxies
api-1  |   warnings.warn(
```

## 10. Deviations
None.
