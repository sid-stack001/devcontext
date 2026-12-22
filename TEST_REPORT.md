# DevContext Test Suite & Benchmark Report

**Date:** 2026-11-21  
**Target Environment:** Python 3.13 / Windows  
**Frameworks:** DevContext Native Test Harness, Model Context Protocol (MCP) SDK  

---

## 1. Executive Summary

This report documents the verification, unit testing, and empirical benchmarking of DevContext across:
1. **Core Unit & Architecture Tests** (Parser, Diagnostic Tools, Benchmark Engine, Investigator + Verifier Pipeline): **21 / 21 PASSED (`tests/run_all.py`)** and **26 / 26 PASSED (`pytest`)**
2. **Deterministic Multi-Format Parser**: Verified across JSON-lines, CSV, and Space/Bracketed logs.
3. **50-Scenario Benchmark (`eval.py`)**: Strict evaluation under synthetic production chaos (noisy logs, red-herring deploys, delayed regressions, connection pool saturation).

---

## 2. Unit & Integration Test Suite (`tests/run_all.py`)

Run via:
```bash
python tests/run_all.py
```

### Results Summary: 21 / 21 Passed (100.0%)

| Test Suite | Test Name | Assertion Target | Status |
|---|---|---|:---:|
| **Suite 1: Parser** (`test_parser.py`) | `test_parser_JSON-lines parsing` | Detects JSON-lines schema; extracts log levels | **PASS** |
| | `test_parser_CSV parsing` | Detects comma delimiter; indexes fields | **PASS** |
| | `test_parser_Bracketed ISO parsing` | Parses bracketed ISO 8601 timestamps without schema | **PASS** |
| **Suite 2: Tools** (`test_tools.py`) | `test_bad_deploy_blames_commit` | Identifies exact culprit commit `f8a1c92` | **PASS** |
| | `test_disk_full_is_not_blamed_on_old_deploy` | Attributes cause to disk exhaustion without falsely blaming old deploy | **PASS** |
| | `test_error_signatures_are_grouped` | Normalizes dynamic tokens (`#<N>`) into pattern clusters | **PASS** |
| **Suite 3: Benchmark** (`test_benchmark.py`) | `test_generator_is_deterministic` | Verifies reproducibility across identical generator seeds | **PASS** |
| | `test_handwritten_scenarios_all_pass` | 5/5 original handwritten scenarios pass | **PASS** |
| | `test_scoring_has_no_pass_by_default` | Strict scorer rejects ungrounded/default predictions | **PASS** |
| | `test_bad_deploy_requires_correct_commit` | Rejects diagnosis if commit SHA is incorrect | **PASS** |
| **Suite 4: Pipeline** (`test_agent.py`) | `test_agent_runs_tools_and_returns_submission` | Tool-calling loop executes and submits diagnosis | **PASS** |
| | `test_invalid_type_becomes_unclear` | Invalid taxonomy category falls back to `unclear` | **PASS** |
| | `test_agent_that_never_submits_is_unclear` | Agent loop halts and classifies incomplete runs | **PASS** |
| | `test_verifier_can_overturn_draft` | Skeptical verifier rejects ungrounded draft and overrides | **PASS** |
| | `test_verifier_garbage_keeps_draft` | Malformed verifier output preserves investigator draft | **PASS** |
| | `test_llm_raw_baseline_parses_json` | Single-shot raw baseline parsing works | **PASS** |
| | `test_responses_are_cached_per_run_index` | Response caching avoids redundant API calls per run | **PASS** |
| | `test_missing_env_vars_raises_clear_error` | Missing env vars raise clear ValueError naming vars | **PASS** |
| | `test_daily_limit_raises_immediately` | 429 daily/TPD limits raise `DailyLimitError` without sleeping | **PASS** |
| | `test_retry_after_header_honored` | `Retry-After` response header sets backoff wait | **PASS** |
| | `test_cache_key_includes_base_url_and_model` | Cache keys isolate responses by endpoint URL and model | **PASS** |

---

## 3. Format-Adaptive Parser Verification (`scripts/parser_demo.py`)

Tested against three real-world telemetry formats:

```text
Format 1: JSON-lines
  Detected Structure: {'format': 'json_lines', 'keys': {'ts': 'timestamp', 'level': 'level', 'msg': 'message'}}
  Parsed Events: 4/4 | Normalized Patterns: High CPU (<N>%), Pool Saturated (<N>/<N>), Failed tx (#<N>)

Format 2: CSV
  Detected Structure: {'format': 'csv', 'delimiter': ',', 'indices': {'ts': 0, 'level': 1, 'msg': 2}}
  Parsed Events: 4/4 | Normalized Patterns: Disk capacity (<N>%), HTTP <N> Gateway Timeout (<N>ms)

Format 3: Bracketed ISO 8601
  Detected Structure: {'format': 'space_delimited', 'timestamp': 'bracketed_iso'}
  Parsed Events: 4/4 | Normalized Patterns: Heap alert (<N>%), OOM killer (PID <N>)
```

---

## 4. Benchmark Evaluation: Rule Heuristic Baseline (`eval.py`)

### Overall Benchmark Score: 46.0% (23 / 50)

Evaluated against all 50 scenarios (handwritten + 45 generated test vectors):

```text
METHOD: rule   SET: all   SPLIT: all   SCENARIOS: 50   RUNS: 1
OVERALL ACCURACY: 46.0% (23/50)
```

### Breakdown by Incident Family
| Incident Family | Accuracy | Pass / Total | Failure Mode Analysis |
|---|---|---|---|
| `bad_deploy` | 45.5% | 5 / 11 | Fails on delayed regressions (>10m window) |
| `disk` | 70.0% | 7 / 10 | Misfires when decoy health metrics or red-herring deploys exist |
| `memory_leak` | 70.0% | 7 / 10 | Misfires when recent red-herring deploy steals attribution |
| `downstream_dependency` | 40.0% | 4 / 10 | Keyword heuristic misinterprets external 503s as internal disk/db issues |
| `db_pool` | 0.0% | 0 / 9 | **Zero rule coverage**; connection pool starvation always misdiagnosed |

### Breakdown by Scenario Variant
| Variant | Stress Characteristic | Rule Accuracy |
|---|---|---|
| `handwritten` | Clean baseline, 5 standard scenarios | **100.0% (5/5)** |
| `clean` | Single clear signal, sparse log trace | **80.0% (12/15)** |
| `noisy` | 300+ lines, benign warnings, decoy metrics | **40.0% (6/15)** |
| `red_herring_deploy` | Innocent deploy occurs 2-8 min before failure | **0.0% (0/12)** |
| `delayed` | Bug manifests 25-90 min after deploy | **0.0% (0/3)** |

### Top Failure Modes (Ground Truth $\rightarrow$ Predicted)
1. `bad_deploy` $\rightarrow$ `unclear` (6 occurrences): Eager window cutoff missed delayed impact.
2. `db_pool` $\rightarrow$ `unclear` / `disk` / `bad_deploy` (9 occurrences): Missing rule causes arbitrary misattribution.
3. `disk` $\rightarrow$ `bad_deploy` (3 occurrences): Red-herring deploy hijacked causality.
4. `downstream_dependency` $\rightarrow$ `disk` (3 occurrences): Decoy metric tripped false alarm.

---

## 5. Architectural Implications

The empirical evaluation proves why rule-based heuristics cannot scale to distributed production environments:
1. **Red-Herring Vulnerability**: A rule engine that correlates on temporal proximity alone suffers a 100% failure rate when innocent deployments precede unrelated outages.
2. **Noise Degradation**: Benign warnings degrade accuracy by 40%.
3. **Value of the Investigator + Verifier Pipeline (`agent_verified`)**: Separating investigation from skeptical verification can check draft evidence against tool outputs rather than assuming causality from deploy timestamps alone.

---

## 6. Empirical LLM Benchmark on Kaggle GPU (`Qwen2.5-7B-Instruct-AWQ`)

**Hardware & Engine:** `vLLM 0.34.0` (`--max-model-len 16384`, `--quantization awq`) on Kaggle Tesla T4 GPU  
**Model:** `Qwen/Qwen2.5-7B-Instruct-AWQ` (4-bit AWQ, native Hermes tool calling)  
**Dataset Split:** Seed-split `test` (`seeds 1-2`, 30 scenarios; 3 repeated greedy runs at `temperature=0` were 100% identical with `0/30` unstable scenarios, so effective `n = 30`)  
**Date:** 2026-12-04  

### Results Summary

| Evaluation Method | Test Accuracy (`n = 30`) | 95% Wilson CI | Crashes | Avg Tokens | Latency | Key Characteristics |
|---|---|---|---|---|---|---|
| **`rule`** (Baseline) | **40.0%** (`12/30`) | 24.6%–57.7% | 0 | 0 | <0.1s | 46.0% (`23/50`) across all 50 scenarios; 0% on red herrings & DB-pool |
| **`llm_raw`** (Single-shot, 16k ctx) | **83.3%** (`25/30`) | 66.4%–92.7% | **0** | 4,210 | 4.0s | 6/6 on `db_pool`, `disk`, `downstream_dependency`, `memory_leak`; weak on `bad_deploy` **16.7%** (`1/6`) |
| **`agent`** (Investigator, tool layer) | **90.0%** (`27/30`) | 74.4%–96.5% | **0** | 3,304 | 13.7s | Invokes `tools.py` directly (same layer the MCP server exposes); weak spot: `bad_deploy` **66.7%** (`4/6`) |
| **`agent_verified`** (Investigator + Verifier pipeline) | **93.3%** (`28/30`) | **78.7%–98.2%** | **0** | 5,029 | 2.2s* | +1 scenario over `agent` (`db_pool__noisy__2`), **within noise at `n = 30`**; weak spot: `bad_deploy` **66.7%** (`4/6`) |

*\*Cached warm-run API latency on investigator pass; all 30 scenarios across all methods completed with 0 crashes.*

### Empirical Observations & Limitations
1. **Unhandicapped Baseline (`llm_raw` 83.3% vs `agent` 90.0%)**: With `--max-model-len 16384`, all 30 `llm_raw` scenarios ran without context-limit crashes (peaking at `8,472` tokens on `db_pool__noisy__2`), and `llm_raw` achieved **6/6** on `db_pool`, `disk`, `downstream_dependency`, and `memory_leak`. Using `get_recent_errors` reduces average prompt size from `4,210` to `3,304` tokens (`~3,581–3,658` on `noisy__2`).
2. **`bad_deploy` Attribution & Weak Spot**: `llm_raw` scored **16.7% (1/6)** on `bad_deploy`. Using `get_recent_deploys` improved `bad_deploy` to **66.7% (4/6)** for both `agent` and `agent_verified`, though `bad_deploy` (`bad_deploy__delayed__1`, `bad_deploy__noisy__1`) remains the primary weak spot.
3. **Verifier Lead Within Noise**: The verifier overturned 1 false `disk` diagnosis (`db_pool__noisy__2`), moving `agent_verified` from `27/30` to `28/30` (overlapping 95% Wilson CIs `74.4%–96.5%` vs `78.7%–98.2%`).
4. **Seed-Split & Synthetic Scope**: `test` (seeds 1–2) is held out by generator seed only; `dev` and `test` share generator templates and failure classes, and agent prompts were written knowing those failure modes. During evaluation (`eval.py`), tools are called directly via `tools.py` rather than over MCP stdio JSON-RPC.

---

## 7. Expanded `test2` Benchmark (`n = 105`, Seeds 3–9, Fresh Cache)

Evaluated with an isolated fresh `DEVCONTEXT_CACHE` per method (so cached investigator calls are never counted as `0s` latency) on `--split test2` (`n = 105`, `--max-model-len 16384`, 0 crashes across all runs):

| Method | `rule` (`n = 105`) | `Qwen2.5-7B-Instruct-AWQ` | `Qwen2.5-14B-Instruct-AWQ` (`tool_choice="required"`) |
|---|---:|---:|---:|
| **`rule`** (Heuristic) | **41.0%** (`43/105`, CI 32.0%–50.5%) | — | — |
| **`llm_raw`** (Single-shot, 16k ctx) | — | **86.7%** (`91/105`, CI 78.9%–91.9%) · `9.6s` | **98.1%** (`103/105`, CI 93.3%–99.5%) · `11.2s` |
| **`agent`** (Investigator, tool layer) | — | **76.2%** (`80/105`, CI 67.2%–83.3%) · `16.7s` | **91.4%** (`96/105`, CI 84.5%–95.4%) · `7.9s` |
| **`agent_verified`** (Investigator + Verifier) | — | **87.6%** (`92/105`, CI 80.0%–92.6%) · `20.2s` | **93.3%** (`98/105`, CI 86.9%–96.7%) · `11.4s` |

1. **Tool-Calling Fix (`tool_choice="required"`)**: Under `tool_choice="auto"`, `14B` exited on turn 1 with plain text (`unclear`) in 57/105 runs (`44.8%` overall; `47/48` when tool calls fired). Enforcing `tool_choice="required"` in `investigate()` raised `14B agent` to `91.4% (96/105)` and `agent_verified` to `93.3% (98/105)`.
2. **Scale & Single-Shot vs Tool Loop**: `14B llm_raw` achieved `98.1% (103/105)` (`19/21` on `bad_deploy`, `21/21` on all four non-deploy classes) with `3,871` avg tokens, outperforming `14B agent` (`91.4%`, `6,189` tokens) and `agent_verified` (`93.3%`, `7,922` tokens) when logs fit inside the 16K context window.
