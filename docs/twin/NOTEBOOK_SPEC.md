# ENTWINE Research Notebook Specification (`cafa-kct-powerhouse.ipynb` & `grcf-kct-powerhouse.ipynb`)

Extracted directly via Python `json` inspection from [cafa-kct-powerhouse.ipynb](file:///c:/Users/Vijey/Documents/ENTWINE/cafa-kct-powerhouse.ipynb) (18 cells) and [grcf-kct-powerhouse.ipynb](file:///c:/Users/Vijey/Documents/ENTWINE/grcf-kct-powerhouse.ipynb) (41 cells), cross-referenced against [kct_digital_twin_poc.html](file:///c:/Users/Vijey/Documents/ENTWINE/Documents/kct_digital_twin_poc.html).

---

## (a) Separability Ratio (`sep` vs `rho`) and Applicability Rule

- **Notebook definition (`cafa-kct-powerhouse.ipynb` Cell 01 L284–289; Cell 02 L310–315):**
  ```python
  r_n = df.loc[df.anomaly == 0, "residual_kw"]
  r_a = df.loc[df.anomaly == 1, "residual_kw"]
  sep = r_a.std() / r_n.std()
  ```
  Printed verbatim as `Residual separability (anomaly σ / normal σ): 7.88×` (`A_BLOCK`, Cell 01/02), `2.09×` (`B_BLOCK`, Cell 04), `5.29×` (`B_BLOCK_UPS`, Cell 06), `4.13×` (`C_BLOCK`, Cell 08), `7.97×` (`D_BLOCK`, Cell 10), `0.95×` (`E_BLOCK`, Cell 12), `3.17×` (`LIGHTING`, Cell 14), `3.68×` (`TO_POWERHOUSE_2`, Cell 16).
- **Important discrepancy with `Documents/kct_digital_twin_poc.html`:**
  - The symbol `ρ` (`rho = 1.34 · AUDIT APPLICABLE`) and the explicit statement `"Separability ratio exceeds the ρ>1 applicability threshold"` appear **only** in [kct_digital_twin_poc.html](file:///c:/Users/Vijey/Documents/ENTWINE/Documents/kct_digital_twin_poc.html#L241-L243).
  - Neither `cafa-kct-powerhouse.ipynb` nor `grcf-kct-powerhouse.ipynb` defines the symbol `rho`, implements a programmatic `if rho > 1` gate, or prints `1.34`. Both `sep` in CAFA (`anomaly σ / normal σ`, where `E_BLOCK` has `0.95× < 1.0`) and `r_a.std() / r_n.std()` **require ground-truth `df.anomaly` labels (`0`/`1`)**.

---

## (b) `Fault A` / `Fault B`, `anomaly_source`, and Fairness / Disparity Audit

- **`Fault A` / `Fault B` origin:**
  - The literal labels `"Fault A"` (`95%`) and `"Fault B"` (`4%`) appear **only** in [kct_digital_twin_poc.html](file:///c:/Users/Vijey/Documents/ENTWINE/Documents/kct_digital_twin_poc.html#L247-L256).
  - In `cafa-kct-powerhouse.ipynb` (Cell 01 L384–391; Cell 02 L426–446), recall is broken down by ground-truth `df["anomaly_source"]`. On `A_BLOCK` (Cell 01 & Cell 02 saved outputs):
    - `power_zscore`: `154 / 162` → `recall=0.95` (~95% = "Fault A" conceptually)
    - `freq_deviation`: `2 / 57` → `recall=0.04` (~4% = "Fault B" conceptually)
    - `poor_pf`: `2 / 59` → `recall=0.03`
    - `freq_deviation|poor_pf`: `2 / 4` → `recall=0.50`
    - `data_gap_nan`: `1 / 12` → `recall=0.08`; `data_gap_nan|gap_warning`: `0 / 3` (`0.00`); `gap_warning`: `0 / 1` (`0.00`)
- **Fairness metric in `cafa-kct-powerhouse.ipynb` (Cell 01 L403–439):**
  - Groups evaluated: `tod_group` (`night`: 0–6, `morning`: 6–12, `afternoon`: 12–18, `evening`: 18–24; Cell 01 L73–74, L130–134), `season_group` (`winter`: [12,1,2], `spring`: [3,4,5], `summer`: [6,7,8], `autumn`: [9,10,11]; Cell 01 L75–76, L136–140), and `is_holiday`.
  - Per-group stats: `flag_rate = flagged / n`, `TPR_recall = TP / n_true`, `FPR = (flagged - TP) / (n - n_true)`.
  - Hypothesis test: Pearson `scipy.stats.chi2_contingency` on `[[flagged, n - flagged], ...]` across groups (`Naive IF χ²=1326.76, p=2.3019e-287`, `CAFA IF χ²=535.95, p=7.7238e-116` on `A_BLOCK` `tod_group`, Cell 01 output).

---

## (c) Investigation of the `F1 = 0.9524` Benchmark Claim

- **`0.9524` does NOT exist in either notebook:**
  - Exact text search across both notebooks shows **0 occurrences** of `0.9524` or `9524`.
  - **`0.9524` appears only** in [kct_digital_twin_poc.html](file:///c:/Users/Vijey/Documents/ENTWINE/Documents/kct_digital_twin_poc.html#L210-L220) under `"Model layer · GridReason"`: `"Two-stage LLM reasoning framework validated on this exact campus dataset"`, `VALIDATED F1 (KCT CAMPUS): 0.9524`. No GridReason classification notebook exists in the repo.
- **Actual saved F1 / AUC outputs in the two notebooks:**
  - **`cafa-kct-powerhouse.ipynb` Cell 01 (`A_BLOCK`):**
    - Dataset: `/kaggle/input/datasets/preethig90/kct-annotated-powerhouse/POWERHOUSE_1.A_BLOCK_2025_ENERGY REPORT_annotated.csv` (post-drop shape `(32175, 45)`, 298 labelled anomalies = `0.93%`).
    - Contextual model: `XGBRegressor` (Optuna 20 trials with `TPESampler(seed=42)`, `Best Optuna R² = 0.9914`) fit on `80%` temporal split of `df[df["anomaly"] == 0]` (`df_normal`), validated on remaining `20%`. Note: Cell 01 L192 calls `df[f].fillna(df[f].median())` on full `df` before filtering `df_normal`.
    - Detector: `IsolationForest(n_estimators=200, contamination=0.033, random_state=42)` and `LocalOutlierFactor(n_neighbors=20, contamination=0.033)` fitted on `StandardScaler().fit_transform(df[CAFA_FEATS])` (whole dataset, threshold = `CONT_FRAC = 0.033`).
    - Saved Cell 01 output:
      ```
                                     Naive-IF  Naive-LOF   CAFA-IF   CAFA-LOF
      AUC                                0.9280     0.6761     0.7851     0.6977
      F1                                 0.2662     0.1000     0.2368     0.0750
      PREC                               0.1704     0.0640     0.1516     0.0480
      REC                                0.6074     0.2282     0.5403     0.1711
      ```
    - Across all 8 sources in `cafa-kct-powerhouse.ipynb`, highest `CAFA-IF` F1 is `0.3776` (`TO_POWERHOUSE_2`, Cell 16) and highest `Naive-IF` F1 is `0.4855`.
  - **`grcf-kct-powerhouse.ipynb` (`A_BLOCK` Cell 01/03 & `TO_POWERHOUSE_2` Cell 38):**
    - Dataset: `/kaggle/input/datasets/preethignanaprakasam/kct-annotated-powerhouse/POWERHOUSE_1.*_2025_ENERGY REPORT_annotated.csv`.
    - Best detector in `grcf-kct-powerhouse.ipynb`: `RuleGap+AE`: `AUC=0.9112, F1=0.6144` (`A_BLOCK`, `n_anom=1094`) and `AUC=0.9511, F1=0.6219` (`TO_POWERHOUSE_2`, `n_anom=1212`); 5-fold CV `IsoForest` mean `AUC=0.7569±0.1202, F1=0.2488±0.1971` (`A_BLOCK`).

---

## (d) Component Mapping & Notebook-vs-Repo Differences

1. **Terminology mapping:**
   - **Docs (`kct_digital_twin_poc.html`)** call anomaly detection `"GridReason"` and fairness auditing `"CAFA"`.
   - **`cafa-kct-powerhouse.ipynb`** implements BOTH the contextual XGBoost+IsolationForest/LOF anomaly detector (`Stages 1–4`) AND the temporal/source fairness audit (`Stage 5`). In this repo, [models/cafa_detector.py](file:///c:/Users/Vijey/Documents/ENTWINE/models/cafa_detector.py) corresponds to `cafa-kct-powerhouse.ipynb` Stages 1–4, while [models/gridreason_llm.py](file:///c:/Users/Vijey/Documents/ENTWINE/models/gridreason_llm.py) is the text alert formatter (with no classifier/0.9524 model).
   - **`grcf-kct-powerhouse.ipynb`** implements detection baselines + GrCF DDPM/Adam counterfactual generation (`Stage 4–6` + operator CF narrative). In this repo, [models/grcf_explainer.py](file:///c:/Users/Vijey/Documents/ENTWINE/models/grcf_explainer.py) corresponds to GrCF `generate_cf` + `LSTMDenoiser` + `granger_causal_graph`.

2. **CAFA differences (`cafa-kct-powerhouse.ipynb` Cell 01/02 vs `models/cafa_detector.py`):**
   - Notebook drops `apparent_power_kva` when `std() == 0` and all-NaN columns; uses Optuna (20 trials, falls back to `n_estimators=700, lr=0.03, max_depth=7, subsample=0.85, colsample_bytree=0.85`); adds `is_holiday` to `CONTEXT_FEATURES`; computes `df["weekday"] >= 6` (note: bug/quirk in Kaggle CSV if Sunday=6 vs pandas `weekday >= 5`, repo correctly uses `>= 5`); uses `SEED=42`, `CONT_FRAC=0.033`, `LAGS=[1,2,4,8,16,96]`, `ROLL=[16,96,672]`, and identical `DETECTOR_COLUMNS`.

3. **GrCF differences (`grcf-kct-powerhouse.ipynb` Cell 40 v5.7 vs `models/grcf_explainer.py`):**
   - `FEATURE_COLS`: Notebook v5.7 uses **16** features (`real_power_kw`, `is_gap`, `is_holiday`, `is_weekend`, `is_workhour`, `hour_sin/cos`, `weekday_sin/cos`, `month_sin/cos`, `power_lag4/8/16`, `power_roll_mean`, `power_roll_std`) and `CAUSAL_COLS = ["real_power_kw", "power_lag4", "power_roll_mean", "is_workhour", "is_holiday", "is_weekend"]`. Repo uses **10** electrical+temporal features (`real_power_kw`, `is_gap`, `is_holiday`, `is_weekend`, `is_workhour`, `apparent_power_kva`, `current_avg_a`, `frequency_hz`, `power_factor_pct`, `voltage_ll_avg_v`) and `CAUSAL_COLUMNS` = 5 electrical variables.
   - `SEQ_LEN = 16`, `BATCH = 64`, `DIFF_STEPS = 100`, `CF_ITER = 150`, `CF_LR = 0.05`, `ENERGY_TOL = 0.15`, `LAMBDA_PHYSICS = 0.2`, `LAMBDA_CAUSAL = 0.2`, `LAMBDA_SMOOTH = 0.1` match.
   - Differing weights/terms: Notebook v5.7 sets `EPOCHS_DIFF = 40` (repo `30`), `LAMBDA_RECON = 0.5` (repo `0.2`), and adds `[R7] LAMBDA_VALID = 0.5` (with trained `LSTMAutoEncoder` + `95th` percentile `ae_threshold`), `[v5.7] LAMBDA_SPARSE = 0.1` (L1 penalty), and `[R8] GRANGER_LOSS_CLAMP = 0.05`. Repo skips AE validity & L1 sparsity losses.

---

## (e) Unresolved / Missing Inputs Blocking Reproduction

1. **Annotated ground-truth Kaggle CSVs are absent from the repo:** Both notebooks read `/kaggle/input/datasets/.../kct-annotated-powerhouse/POWERHOUSE_1.*_2025_ENERGY REPORT_annotated.csv` (CAFA Cell 00–16; GrCF Cell 00–40). The repo has raw unlabelled XLS/CSV files only (`real time energy data/`) and `interval_telemetry` without `anomaly` or `anomaly_source` columns.
2. **GridReason `F1 = 0.9524` source is absent from both notebooks and the repo:** Only cited in `Documents/kct_digital_twin_poc.html` line 219.
3. **`ρ = 1.34` and programmatic `ρ > 1` gate are absent from both notebooks:** Only cited in `Documents/kct_digital_twin_poc.html` lines 241–243 (`cafa-kct-powerhouse.ipynb` computes ground-truth `sep = r_a.std() / r_n.std()` without a `> 1` threshold check).
