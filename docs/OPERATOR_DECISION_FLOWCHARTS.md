# ChakraOps operator decision flowcharts

**Audience:** operators and checkoffs / handoff reviews.  
**Authority:** code + config in this checkout. Numbers below come from `backend/config/strategy_profiles.yaml`, `backend/config/scoring.yaml`, `backend/config/alerts.yaml`, Stage-1/Stage-2 evaluation, shares eligibility, and Slack signal formatting.  
**Standing rule:** recommendations are manual-only. No broker order is placed by these kits.

Zero eligible signals is a valid outcome. Zero visibility into *why* is a defect.

Related deep references:

- `backend/docs/STAGE1_STAGE2_TRUTH_TABLES.md`
- `backend/docs/REASON_CODES.md`
- `backend/docs/pipeline_bookmarks_stage2.md`
- `backend/config/strategy_profiles.yaml`

---

## 1. Big picture (all strategies)

```mermaid
flowchart TD
  U[Universe symbols] --> Q[Universe quality kit]
  Q -->|SKIP| X1[Excluded from eval]
  Q -->|PASS| S1[Stage 1 stock quality kit]
  S1 -->|BLOCKED / ERROR| X2[HOLD or BLOCKED + reason codes]
  S1 -->|QUALIFIED| REG[Regime kit]
  REG -->|RISK_OFF / excluded by profile| X3[Blocked by regime]
  REG -->|allowed| BRANCH{Strategy path}
  BRANCH -->|CSP / CC| S2[Stage 2 options kit]
  BRANCH -->|Shares| SH[Shares kit]
  S2 -->|no contract| X4[HOLD / CONTRACT_SELECTION_FAIL]
  S2 -->|contract selected| SC[Score + band kit]
  SH -->|not eligible| X5[No shares plan]
  SH -->|eligible| SP[Shares plan]
  SC --> OUT[Decision artifact + Opportunities UI]
  SP --> OUT
  OUT --> AL[Alert kit]
  AL -->|cooldown / disabled / no webhook| LOG[Log only]
  AL -->|allowed| SL[Slack channel by type]
```

**Verdict vocabulary**

| Verdict | Meaning |
|---------|---------|
| `ELIGIBLE` | Passed kits for that strategy; may appear as a candidate |
| `HOLD` | Evaluated; not actionable (near-miss, weak score, no contract) |
| `BLOCKED` | Hard fail (data, regime, safety, portfolio) |
| `NOT_EVALUATED` | Never reached the kits (skipped / missing) |
| `QUALIFIED` | Stage-1-only pass; ready for Stage-2 or shares checks |

---

## 2. Kit catalog (what each kit decides)

| Kit | Code home | Pass means | Fail / skip means |
|-----|-----------|------------|-------------------|
| **Universe quality** | `universe_quality_gates.py` | Symbol is tradeable enough to evaluate | `SKIP` — price too low, spread too wide, missing/stale required data |
| **Stage 1 — stock quality** | `staged_evaluator.evaluate_stage1` | Required equity fields present and not stale | `DATA_INCOMPLETE` / `DATA_STALE` → BLOCKED |
| **Regime** | IV-rank bands + `regime_gate` + volatility kill switch | Profile accepts the regime; not killed by VIX spike | `REGIME_EXCLUDED_*`, `RISK_OFF`, `volatility_spike` |
| **Stage 2 — options** | `evaluate_stage2` + wheel/CSP V2 rules | One OTM contract in DTE/delta/liquidity window | No suitable contract / liquidity / ITM / wrong type |
| **Decision-engine safety** | `decision_engine/gates.py` | Freshness, earnings, sector, cash, holdings, session, macro | Hard reason codes; no alternate data fallback |
| **Shares** | `shares/shares_plan.py` | Stage-1 pass + preferred regime + near support + RSI | `NOT_STOCK_QUALITY`, `REGIME_NOT_PREFERRED`, `NOT_NEAR_SUPPORT`, … |
| **Score + band** | `scoring.yaml` + confidence band | Composite score + gates → Band A/B/C | Band C / below actionable score |
| **Alert** | `alerts.yaml` + Slack dispatcher | Typed payload, cooldown, channel | Suppressed or log-only |

---

## 3. Options flowchart (CSP primary; CC notes)

CSP is the fully bookmarked Stage-2 path. Covered Call mirrors liquidity/delta/DTE but adds a **holdings kit** (≥100 shares).

### 3.1 Options yes/no ladder

```mermaid
flowchart TD
  A[Symbol in universe] --> B{Universe quality}
  B -->|price below min / missing data / stale| FAIL1[SKIP]
  B -->|PASS| C{Stage 1 required fields}
  C -->|price bid ask volume quote_date iv_rank missing| FAIL2[BLOCKED DATA_INCOMPLETE]
  C -->|quote older than 1 trading day| FAIL3[BLOCKED DATA_STALE]
  C -->|complete and fresh| D[IV-rank regime band]
  D --> E{Profile accepts regime?}
  E -->|no or RISK_OFF / volatility_spike| FAIL4[BLOCKED regime]
  E -->|yes| F{Top-K Stage-1 survivor?}
  F -->|no| FAIL5[Stage-1 only / not advanced]
  F -->|yes| G[Fetch option chain]
  G --> H{CSP: PUT only?}
  H -->|CALL present in CSP path| FAIL6[CSP_REQUEST_BUILT_CALLS]
  H -->|PUT| I{Strike OTM vs spot?}
  I -->|strike >= spot| FAIL7[ITM / CSP_REQUEST_INCLUDED_ITM]
  I -->|OTM| J{DTE in profile window?}
  J -->|no| FAIL8[No contracts in DTE range]
  J -->|yes| K{Delta in profile range?}
  K -->|no| FAIL9[rejected_due_to_delta]
  K -->|yes| L{OI / volume / spread OK?}
  L -->|no| FAIL10[liquidity fail]
  L -->|yes| M{Earnings / sector / cash / session / macro}
  M -->|any hard fail| FAIL11[safety gate BLOCKED]
  M -->|all pass| N[Select best contract]
  N --> O[Composite score + band]
  O --> P{ELIGIBLE + actionable?}
  P -->|no| HOLD[HOLD / Band C]
  P -->|yes| Q[Candidate + optional SIGNAL]
```

### 3.2 Options kit thresholds (profile-dependent)

From `strategy_profiles.yaml` (runtime source of truth; threshold registry marks these as **inherited**, not calibrated):

| Check | Conservative | Balanced | Aggressive |
|-------|--------------|----------|------------|
| Acceptable regimes | BULL, NEUTRAL | + VOLATILE | + BEAR |
| CSP / CC delta | 0.10–0.20 | 0.15–0.30 | 0.25–0.45 |
| DTE days | 30–45 | 21–45 | 7–45 |
| Min return % | 1.5 | 1.0 | 0.5 |
| Earnings blackout days | 7 | 3 | 0 |
| Min open interest | 500 | 250 | 100 |
| Min option volume | 50 | 25 | 10 |
| Max bid–ask spread % | 5.0 | 8.0 | 12.0 |
| Cash buffer % | 30 | 20 | 10 |
| Actionable min score | 55 | 50 | 45 |

**Stage-1 required equity fields:** `price`, `bid`, `ask`, `volume`, `quote_date`, `iv_rank` (ETF/index may drop bid/ask). Stale if quote is older than **1 trading day**.

**IV-rank regime labeling (Stage 1):** LOW → `LOW_VOL`, MID → `NEUTRAL`, HIGH → `HIGH_VOL`. Volatility kill switch can force `RISK_OFF` with reason `volatility_spike`.

**CSP hard bookmarks (V2):** PUT-only; OTM-only (`strike < spot`); fail fast if those invariants break.

**CC-only kit:** `holdings_gate` — needs ≥ **100** shares; otherwise `INSUFFICIENT_SHARES` / `FAIL_NO_HOLDINGS`.

### 3.3 What options generate after a full pass

| Artifact | Contents |
|----------|----------|
| Decision / evaluation store | Symbol verdict `ELIGIBLE`, selected contract (strike, expiry, delta, OI, credit estimate, max loss), score, band, reason codes |
| Opportunities UI | CSP / CC buckets; stay-in-cash when none |
| Trade ticket (manual) | Copy-order stub / readiness pack — **no broker submit** |
| Optional Slack `SIGNAL` | Symbol, mode, tier, severity, score, strike, DTE, delta, capital required, exit plan |

---

## 4. Stocks / shares flowchart

Shares are a **separate** recommendation path (`BUY SHARES` / Shares Plan). They reuse Stage-1 quality, then apply shares-specific kits. Still recommendation-only.

```mermaid
flowchart TD
  A[Symbol] --> B{Stage 1 stock quality PASS?}
  B -->|no| F1[NOT_STOCK_QUALITY]
  B -->|yes| C{Provider / required data OK?}
  C -->|stale or missing| F2[DATA_STALE]
  C -->|OK| D{Regime preferred?}
  D -->|not UP / NEUTRAL-SIDEWAYS rules| F3[REGIME_NOT_PREFERRED]
  D -->|yes| E{Spot and support present?}
  E -->|no| F4[NO_SUPPORT_OR_SPOT]
  E -->|yes| F{Distance to support <= near-support %?}
  F -->|too far| F5[NOT_NEAR_SUPPORT]
  F -->|near| G{RSI in preferred band if present?}
  G -->|out of range| F6[RSI_OUT_OF_RANGE]
  G -->|ok or RSI missing| H[SHARES_ELIGIBLE]
  H --> I[Build Shares Plan]
  I --> J[entry_zone / stop / targets / hold_time / sizing / why code]
  J --> K[Shares Candidates UI]
  K --> L[Optional alert surface — still manual]
```

### 4.1 Shares kit details

| Kit | Pass | Fail code |
|-----|------|-----------|
| Stock quality | `stage1_status == PASS` | `NOT_STOCK_QUALITY` |
| Regime | Prefer `UP`; `NEUTRAL`/`SIDEWAYS` only if config allows | `REGIME_NOT_PREFERRED` |
| Support | Spot + support known; distance ≤ near-support tolerance | `NO_SUPPORT_OR_SPOT`, `NOT_NEAR_SUPPORT` |
| RSI | If RSI present, inside preferred range (defaults aligned with CSP RSI band ~40–60 unless config overrides) | `RSI_OUT_OF_RANGE` |
| Data | Provider OK; no required missing | `DATA_STALE` |

### 4.2 Shares Plan output (standard shape)

| Field | Role |
|-------|------|
| `entry_zone` | Support band |
| `stop` / `invalidation` | Thesis break |
| `targets` | T1 / T2 / T3 |
| `hold_time_estimate` | Sessions + basis key |
| `confidence_score` | Optional 0–100 |
| `why_recommended` | **Code/key only** — UI maps to labels; never raw `FAIL_` in UI |

---

## 5. Score and band kit (after strategy selection)

Weights (`scoring.yaml`):

| Component | Weight |
|-----------|--------|
| Data quality | 0.25 |
| Regime | 0.20 |
| Options liquidity | 0.20 |
| Strategy fit | 0.20 |
| Capital efficiency | 0.15 |

Band rules (summary):

| Band | Typical conditions |
|------|--------------------|
| **A** | `ELIGIBLE`, composite ≥ **78**, strong completeness/liquidity, regime favorable |
| **B** | `ELIGIBLE`, composite ≥ **60**, not all A conditions |
| **C** | Not eligible, or score &lt; 60, or weak completeness |

Capital-efficiency notional penalties kick in when CSP notional / account equity crosses warn **5%**, heavy **10%**, cap **20%**.

Do **not** retune thresholds merely to produce signals. Threshold registry marks current profile values as inherited until calibration evidence exists.

---

## 6. Alert kit — how alerts are created and the standard

### 6.1 Generation path

```mermaid
flowchart TD
  E[Evaluation / position / health event] --> T{Alert type enabled in alerts.yaml?}
  T -->|no| D1[Skip — alert_type_disabled]
  T -->|yes| F[Build typed payload]
  F --> C{Cooldownupe / cooldown OK?}
  C -->|same fingerprint inside window| D2[Suppress]
  C -->|ok| W{Webhook configured?}
  W -->|no| D3[Log only — UI shows suppressed]
  W -->|yes| R[Route by channel]
  R --> S1[signals]
  R --> S2[daily]
  R --> S3[data_health]
  R --> S4[critical]
```

### 6.2 Enabled types (config default)

From `alerts.yaml`: `DATA_HEALTH`, `REGIME_CHANGE`, `SIGNAL`, `SYSTEM`, lifecycle position alerts, `PORTFOLIO_RISK_WARN`, `PORTFOLIO_RISK_BLOCK`.

Cooldowns (defaults): signal fingerprint **6h**; lifecycle **4h**; portfolio risk **12h**. Actionable Slack dedupe also keys on symbol/strategy/action/contract/size (severity change can re-send).

### 6.3 SIGNAL payload standard

Phone-first structured text (see `_fmt_signal`):

1. Header `TRADE SIGNAL`
2. Symbol, Mode (CSP/CC/…), Tier, Severity, Score
3. Strike, DTE, Delta, Capital required
4. Optional guardrail-adjusted size line
5. Exit plan: base target %, extension %, T1, T2

**Standards that must hold**

- Manual review only — language must not claim an order was submitted.
- No secrets, tokens, paths, or raw `FAIL_` / `WARN_` codes in Slack/UI copy.
- Decision artifacts stay **code-only** (reason codes / keys, not prose essays).
- Stay-in-cash / empty Opportunities is valid when kits reject everything.

### 6.4 Channel routing

| Channel key | Typical content |
|-------------|-----------------|
| `signals` | `SIGNAL`, many position advisories |
| `daily` | Eval summary / owner brief |
| `data_health` | Freshness / provider health |
| `critical` | Panic / expiry-critical exits when live-confirmed |

---

## 7. Operator checkoff checklist

Use this when reviewing a run or a release that touches eligibility:

1. **Data:** ORATS token present; freshness UNKNOWN/DELAYED/ERROR is explained, never falsely greened.
2. **Universe kit:** Skips have reasons (`price_below_min`, `stale_data`, …).
3. **Stage 1:** Missing/stale required fields block; IV-rank regime labeled.
4. **Regime kit:** Profile acceptable list + kill switch behavior recorded.
5. **Options kit:** CSP PUT+OTM+DTE+delta+liquidity; CC holdings if applicable; safety gates checked.
6. **Shares kit:** Separate path; Shares Plan shape complete; why is a code.
7. **Score/band:** Composite and band match scoring.yaml; no threshold retune without evidence.
8. **Outputs:** Opportunities / Action Needed / diagnostics show mapped English, not raw fail codes.
9. **Alerts:** Type enabled, cooldown respected, channel correct, payload fields present.
10. **Safety:** Broker writes remain off; zero signals allowed.

---

## 8. Worked micro-examples

**Options ELIGIBLE (illustrative):** Stage-1 fields complete and same-session quote → QUALIFIED → regime allowed by balanced profile → OTM put 21–45 DTE, delta 0.22, OI ≥ 250, spread ≤ 8% → earnings outside blackout → cash after buffer covers one contract → score ≥ actionable → Band A/B → optional SIGNAL.

**Options FAIL:** Quote three trading days old → Stage-1 `DATA_STALE` → never fetches chain.

**Shares ELIGIBLE:** Stage-1 PASS → regime UP → price near daily support → RSI in band → Shares Plan with entry/stop/targets.

**Shares FAIL:** Stage-1 PASS but price far from support → `NOT_NEAR_SUPPORT` → no Shares Candidates row.

---

*Document generated for ChakraOps checkoffs. Update when Stage-1/Stage-2 contracts or `strategy_profiles.yaml` change.*
