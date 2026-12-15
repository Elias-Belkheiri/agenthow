# Model Benchmark Report (V.7)

## 1. Setup

- **Tasks (3):** `sympy__sympy-14711`, `sympy__sympy-13480`, `pydata__xarray-4629`
- **Selection rationale:** Selected 3 <15 min fix SWE-bench Verified tasks across two repositories (sympy/sympy and pydata/xarray) to test both SymPy bin/test and pytest evaluation pipelines.
- **Models benchmarked (2):**
  - **Gemini 3.5 Flash (32k)** (`gemini-3.5-flash` via `https://generativelanguage.googleapis.com/v1beta/openai`, `max_steps=30`, `max_context_tokens=32000`)
  - **Gemini 3.5 Flash (16k ablation)** (`gemini-3.5-flash` via `https://generativelanguage.googleapis.com/v1beta/openai`, `max_steps=30`, `max_context_tokens=16000`)
- *Note: Currently includes 2 model configuration(s); add remaining models to `benchmark_config.json` and re-run `swe-agent benchmark` to reach >= 5 models.*

## 2. Results Table

| Model | Task | Pass/Fail | Stop Reason | Steps | Input Tokens | Output Tokens | Wall-Clock (s) |
| :--- | :--- | :---: | :--- | ---: | ---: | ---: | ---: |
| Gemini 3.5 Flash (32k) | `sympy__sympy-14711` | FAIL | `BUDGET_TOKENS` | 24 | 254,806 | 945 | 106.6 |
| Gemini 3.5 Flash (32k) | `sympy__sympy-13480` | PASS | `FINISHED` | 29 | 218,626 | 1,577 | 115.6 |
| Gemini 3.5 Flash (32k) | `pydata__xarray-4629` | FAIL | `BUDGET_TOKENS` | 24 | 254,732 | 1,220 | 158.3 |
| Gemini 3.5 Flash (16k ablation) | `sympy__sympy-14711` | FAIL | `BUDGET_STEPS` | 30 | 226,493 | 1,239 | 97.8 |
| Gemini 3.5 Flash (16k ablation) | `sympy__sympy-13480` | PASS | `FINISHED` | 25 | 151,827 | 1,427 | 76.4 |
| Gemini 3.5 Flash (16k ablation) | `pydata__xarray-4629` | PASS | `FINISHED` | 29 | 250,619 | 1,223 | 104.0 |

## 3. Provider Reliability

| Model | Solve Rate | Avg Latency / Req | Total Retries | Availability |
| :--- | :---: | ---: | ---: | ---: |
| Gemini 3.5 Flash (32k) | 1/3 | 2.41s | 0 | 100% |
| Gemini 3.5 Flash (16k ablation) | 2/3 | 2.00s | 0 | 100% |

## 4. Intermediary Metrics

| Model | Task | First Patch-File Step | First Edit Step | First Passing Test Step | Submission Lag (steps) |
| :--- | :--- | ---: | ---: | ---: | ---: |
| Gemini 3.5 Flash (32k) | `sympy__sympy-14711` | N/A | N/A | 21 | 3 |
| Gemini 3.5 Flash (32k) | `sympy__sympy-13480` | 1 | 13 | 11 | 18 |
| Gemini 3.5 Flash (32k) | `pydata__xarray-4629` | N/A | N/A | 6 | 18 |
| Gemini 3.5 Flash (16k ablation) | `sympy__sympy-14711` | N/A | N/A | 28 | 2 |
| Gemini 3.5 Flash (16k ablation) | `sympy__sympy-13480` | 1 | 14 | 5 | 20 |
| Gemini 3.5 Flash (16k ablation) | `pydata__xarray-4629` | 1 | 21 | 3 | 26 |

## 5. Ablation Study

### Context window compaction threshold: 32k (baseline) vs 16k (tighter masking)

| Metric | Baseline (`Gemini 3.5 Flash (32k)`) | Variant (`Gemini 3.5 Flash (16k ablation)`) |
| :--- | ---: | ---: |
| Resolved | 1/3 | 2/3 |
| Total Input Tokens | 728,164 | 628,939 |
| Total Output Tokens | 3,742 | 3,889 |
| Avg Wall-Clock / Task | 126.8s | 92.7s |


## 6. Conclusions

- **Current top performer:** **Gemini 3.5 Flash (16k ablation)** (2/3 resolved, avg latency 2.00s/req, 100% availability).
- **Next step:** Enable additional models in `benchmark_config.json` and re-run `swe-agent benchmark` (already-completed runs like Gemini will be skipped automatically).
