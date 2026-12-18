# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Signal calibration — 0-100 texture scoring, A/B/C sizing tiers & top-3/day ranking.

Implements Ren REN-6 (06-signal-calibration-proposal-ren.md):
- Keeps EVERY hard risk gate intact: RISK_OFF hard block, $0 margin hard,
  structural floor (weeklyUp + close > EMA200 for CSP/XSP BPCS), disorderly tape
  ceiling (ATR% >= 8.0), CC coverage (>= 100 shares & strike >= cost basis),
  and XSP Iron Condor RISK_ON-only floor.
- Converts entry-timing / texture filters into a deterministic 0-100 composite score:
  - Grade A: score >= 80 (and premium_richness > 0) -> 1.00x sizing (actionable)
  - Grade B: score >= 65 -> 0.60x sizing (actionable at reduced size)
  - Grade C: score >= 50 -> 0.00x sizing (PAPER / WATCHLIST only)
  - Below 50 or floor fail -> HOLD (0.00x)
- CAUTION regime applies an additional 0.50x multiplier (A -> 0.50, B -> 0.30).
- Portfolio display ranking: top 3 A/B candidates per day, 1 entry per symbol,
  suppressing repeats within 5 sessions unless grade improves.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional

GRADE_A_MIN = 80.0
GRADE_B_MIN = 65.0
GRADE_C_MIN = 50.0

SIZE_MULT_A = 1.00
SIZE_MULT_B = 0.60
SIZE_MULT_C = 0.00
CAUTION_REGIME_MULT = 0.50
DISORDERLY_TAPE_ATR_PCT_MAX = 8.0

CODE_FLOOR_WEEKLY_TREND = "FLOOR_WEEKLY_TREND_DOWN"
CODE_FLOOR_BELOW_EMA200 = "FLOOR_CLOSE_BELOW_EMA200"
CODE_FLOOR_RISK_OFF = "FLOOR_REGIME_RISK_OFF"
CODE_FLOOR_DISORDERLY_TAPE = "FLOOR_DISORDERLY_TAPE_ATR_GE_8"
CODE_FLOOR_XSP_IC_REGIME = "XSP_IC_REQUIRES_RISK_ON"
CODE_FLOOR_CC_SHARES = "CC_REQUIRES_100_SHARES"
CODE_FLOOR_CC_UNCOVERED = "CC_INSUFFICIENT_UNCOVERED_SHARES"
CODE_FLOOR_CC_BASIS_UNKNOWN = "CC_COST_BASIS_UNKNOWN"
CODE_FLOOR_CC_BASIS = "CC_STRIKE_BELOW_COST_BASIS"
CODE_GRADE_C_PAPER_ONLY = "GRADE_C_PAPER_ONLY"
CODE_SCORE_BELOW_MIN = "TEXTURE_SCORE_BELOW_50"

_GRADE_ORDER = {"": 0, "C": 1, "B": 2, "A": 3}


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


@dataclass(frozen=True)
class TextureScoreResult:
    strategy_id: str
    score: float
    grade: str  # "A" | "B" | "C" | ""
    base_size_multiplier: float
    effective_size_multiplier: float
    actionable: bool  # True for Grade A/B when floor passes; False for C or fail
    paper_only: bool  # True for Grade C or non-actionable
    floor_passed: bool
    floor_reasons: List[str] = field(default_factory=list)
    components: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _assign_grade(
    score: float,
    *,
    floor_passed: bool,
    premium_pts: float,
    regime: str,
) -> tuple[str, float, float, bool, bool]:
    if not floor_passed:
        return "", 0.0, 0.0, False, True
    if score >= GRADE_A_MIN and premium_pts > 0:
        grade, base_mult, actionable, paper_only = "A", SIZE_MULT_A, True, False
    elif score >= GRADE_B_MIN:
        grade, base_mult, actionable, paper_only = "B", SIZE_MULT_B, True, False
    elif score >= GRADE_C_MIN:
        grade, base_mult, actionable, paper_only = "C", SIZE_MULT_C, False, True
    else:
        return "", 0.0, 0.0, False, True
    eff_mult = round(base_mult * (CAUTION_REGIME_MULT if regime == "CAUTION" else 1.0), 4)
    return grade, base_mult, eff_mult, actionable, paper_only


def score_texture_0_100(
    inp: Any,
    *,
    strategy_id: Optional[str] = None,
    vrp_ratio: Optional[float] = None,
    vix: Optional[float] = None,
    held_shares: Optional[int] = None,
    existing_short_calls: Optional[int] = None,
    proposed_strike: Optional[float] = None,
    cost_basis: Optional[float] = None,
) -> TextureScoreResult:
    """Compute Ren 0-100 texture score and A/B/C sizing tier for a Track 05 strategy."""
    sid_raw = str(strategy_id or getattr(inp, "strategy_id", "wheel_csp") or "wheel_csp").strip().lower()
    if sid_raw in {"xsp_bpcs", "xsp_vertical_credit_spread"}:
        sid = "xsp_bpcs"
    elif sid_raw == "xsp_iron_condor":
        sid = "xsp_iron_condor"
    elif sid_raw in {"cc_overlay", "covered_call_overlay", "cc", "covered_call", "cc_repair"}:
        sid = "cc_overlay"
    else:
        sid = "wheel_csp"

    regime = str(getattr(inp, "regime", "") or "").strip().upper()
    close = float(getattr(inp, "close"))
    ema_fast = float(getattr(inp, "ema_fast"))
    ema_mid = float(getattr(inp, "ema_mid"))
    ema_slow = float(getattr(inp, "ema_slow"))
    ema_mid_prev = float(getattr(inp, "ema_mid_prev"))
    weekly_close = float(getattr(inp, "weekly_close"))
    weekly_ema = float(getattr(inp, "weekly_ema"))
    rsi = float(getattr(inp, "rsi"))
    adx = float(getattr(inp, "adx"))
    atr = float(getattr(inp, "atr"))
    atr_pct = float(getattr(inp, "atr_pct"))
    hv_ratio = float(getattr(inp, "hv_ratio"))
    rs_up = getattr(inp, "rs_up", None)
    ivr = _num(getattr(inp, "iv_rank", None))
    support = _num(getattr(inp, "support", None))
    resistance = _num(getattr(inp, "resistance", None))
    vrp = _num(vrp_ratio if vrp_ratio is not None else getattr(inp, "vrp_ratio", None))
    vix_val = _num(vix if vix is not None else getattr(inp, "vix", None))

    weekly_up = weekly_close > weekly_ema
    daily_stack = ema_fast > ema_mid > ema_slow and (ema_mid - ema_mid_prev) > 0
    floor_reasons: List[str] = []
    comps: Dict[str, float] = {}

    if sid == "wheel_csp":
        if regime == "RISK_OFF":
            floor_reasons.append(CODE_FLOOR_RISK_OFF)
        if not weekly_up:
            floor_reasons.append(CODE_FLOOR_WEEKLY_TREND)
        if close <= ema_slow:
            floor_reasons.append(CODE_FLOOR_BELOW_EMA200)
        if atr_pct >= DISORDERLY_TAPE_ATR_PCT_MAX:
            floor_reasons.append(CODE_FLOOR_DISORDERLY_TAPE)

        comps["weekly_trend"] = 20.0 if weekly_up else 0.0
        if daily_stack:
            comps["daily_structure"] = 20.0
        elif close > ema_slow:
            comps["daily_structure"] = 10.0
        else:
            comps["daily_structure"] = 0.0
        comps["regime"] = 10.0 if regime == "RISK_ON" else (5.0 if regime == "CAUTION" else 0.0)
        if 40.0 <= rsi <= 60.0:
            comps["rsi"] = 10.0
        elif (35.0 <= rsi < 40.0) or (60.0 < rsi <= 70.0):
            comps["rsi"] = 5.0
        else:
            comps["rsi"] = 0.0
        comps["adx"] = 5.0 if adx >= 18.0 else (2.5 if adx >= 14.0 else 0.0)
        comps["relative_strength"] = 10.0 if rs_up is True else 0.0
        if atr_pct < 5.0 and hv_ratio <= 1.25:
            comps["vol_texture"] = 5.0
        elif (atr_pct < 5.0) or (hv_ratio <= 1.25):
            comps["vol_texture"] = 2.5
        else:
            comps["vol_texture"] = 0.0
        if support is not None and atr > 0:
            dist_atr = (close - support) / atr
            if 0.0 <= dist_atr <= 1.5:
                comps["support"] = 5.0
            elif 1.5 < dist_atr <= 3.0:
                comps["support"] = 2.5
            else:
                comps["support"] = 0.0
        else:
            comps["support"] = 0.0
        ivr_ok = ivr is not None and ivr >= 30.0
        vrp_full = vrp is not None and vrp >= 1.00
        vrp_half = vrp is not None and vrp >= 0.90
        if ivr_ok and (vrp_full or vrp is None):
            comps["premium_richness"] = 15.0
        elif ivr_ok or vrp_full or vrp_half or (ivr is not None and ivr >= 20.0):
            comps["premium_richness"] = 7.5
        else:
            comps["premium_richness"] = 0.0

    elif sid == "cc_overlay":
        # P2-6: H10 strictly blocks new entries in RISK_OFF (management SELL/TRIM still allowed)
        if regime == "RISK_OFF":
            floor_reasons.append(CODE_FLOOR_RISK_OFF)
        # P1-5: Fail closed when held_shares is None/invalid/<100 or uncovered shares < 100
        hs_num = _num(held_shares)
        # N2: omitted/unknown existing short calls are NEVER assumed to be 0 (no naked calls)
        esc_num = _num(existing_short_calls) if existing_short_calls is not None else None
        if hs_num is None or hs_num < 100 or hs_num != int(hs_num):
            floor_reasons.append(CODE_FLOOR_CC_SHARES)
        elif esc_num is None or esc_num < 0 or esc_num != int(esc_num):
            floor_reasons.append(CODE_FLOOR_CC_UNCOVERED)
        elif (int(hs_num) - int(esc_num) * 100) < 100:
            floor_reasons.append(CODE_FLOOR_CC_UNCOVERED)
        # P1-5: Require verified positive cost_basis and strike >= cost_basis
        basis_num = _num(cost_basis)
        strike_num = _num(proposed_strike)
        if basis_num is None or basis_num <= 0:
            floor_reasons.append(CODE_FLOOR_CC_BASIS_UNKNOWN)
        elif strike_num is not None and strike_num < basis_num:
            floor_reasons.append(CODE_FLOOR_CC_BASIS)
        if atr_pct >= DISORDERLY_TAPE_ATR_PCT_MAX:
            floor_reasons.append(CODE_FLOOR_DISORDERLY_TAPE)

        # Defensive CC allowed across regimes (including RISK_OFF)
        comps["trend_context"] = 20.0 if (close >= ema_slow or weekly_up) else 10.0
        comps["regime"] = 15.0 if regime in {"RISK_ON", "CAUTION"} else 10.0
        if 50.0 <= rsi <= 65.0:
            comps["rsi"] = 20.0
        elif (45.0 <= rsi < 50.0) or (65.0 < rsi <= 75.0):
            comps["rsi"] = 10.0
        else:
            comps["rsi"] = 0.0
        if resistance is not None and atr > 0:
            dist_res = (resistance - close) / atr
            comps["resistance"] = 20.0 if 0.0 <= dist_res <= 1.5 else (10.0 if 1.5 < dist_res <= 3.0 else 5.0)
        else:
            comps["resistance"] = 10.0
        comps["vol_texture"] = 10.0 if (atr_pct < 5.0 and hv_ratio <= 1.25) else 5.0
        if ivr is not None and ivr >= 30.0:
            comps["premium_richness"] = 15.0
        elif (ivr is not None and ivr >= 20.0) or (vrp is not None and vrp >= 0.90):
            comps["premium_richness"] = 7.5
        else:
            comps["premium_richness"] = 0.0

    elif sid == "xsp_bpcs":
        if regime == "RISK_OFF":
            floor_reasons.append(CODE_FLOOR_RISK_OFF)
        if not weekly_up:
            floor_reasons.append(CODE_FLOOR_WEEKLY_TREND)
        if close <= ema_slow:
            floor_reasons.append(CODE_FLOOR_BELOW_EMA200)
        if atr_pct >= DISORDERLY_TAPE_ATR_PCT_MAX:
            floor_reasons.append(CODE_FLOOR_DISORDERLY_TAPE)

        # XSP BPCS rubric: no single-stock RS or dailyStack hard requirement
        comps["weekly_trend"] = 25.0 if weekly_up else 0.0
        comps["daily_structure"] = 20.0 if daily_stack else (15.0 if close > ema_slow else 0.0)
        comps["regime"] = 15.0 if regime == "RISK_ON" else (10.0 if regime == "CAUTION" else 0.0)
        comps["vol_texture"] = 10.0 if (atr_pct < 5.0 and hv_ratio <= 1.25) else 5.0
        vix_sweet = vix_val is not None and 18.0 <= vix_val <= 28.0
        ivr_ok = ivr is not None and ivr >= 30.0
        if vix_sweet or (ivr_ok and (vrp is None or vrp >= 1.0)):
            comps["premium_richness"] = 30.0
        elif ivr_ok or (ivr is not None and ivr >= 20.0) or (vix_val is not None and 14.0 <= vix_val < 18.0):
            comps["premium_richness"] = 15.0
        else:
            comps["premium_richness"] = 0.0

    else:  # xsp_iron_condor (range strategy: NO daily_stack or weekly_up requirement)
        if regime != "RISK_ON":
            floor_reasons.append(CODE_FLOOR_XSP_IC_REGIME)
        if atr_pct >= DISORDERLY_TAPE_ATR_PCT_MAX:
            floor_reasons.append(CODE_FLOOR_DISORDERLY_TAPE)

        # Range quality: low ADX, price near/between EMA20 & EMA50, neutral RSI, rich IVR
        comps["regime"] = 20.0 if regime == "RISK_ON" else 0.0
        if adx < 20.0:
            comps["range_adx"] = 25.0
        elif adx < 25.0:
            comps["range_adx"] = 15.0
        else:
            comps["range_adx"] = 0.0
        lo_ema, hi_ema = min(ema_fast, ema_mid), max(ema_fast, ema_mid)
        if lo_ema <= close <= hi_ema:
            comps["price_in_band"] = 20.0
        elif atr > 0 and min(abs(close - ema_fast), abs(close - ema_mid)) <= 1.0 * atr:
            comps["price_in_band"] = 12.0
        else:
            comps["price_in_band"] = 5.0
        comps["rsi_neutral"] = 10.0 if 40.0 <= rsi <= 60.0 else (5.0 if 35.0 <= rsi <= 65.0 else 0.0)
        if (ivr is not None and ivr >= 30.0) or (vix_val is not None and 16.0 <= vix_val <= 24.0):
            comps["premium_richness"] = 25.0
        elif ivr is not None and ivr >= 20.0:
            comps["premium_richness"] = 12.5
        else:
            comps["premium_richness"] = 0.0

    total = round(min(100.0, max(0.0, sum(comps.values()))), 2)
    floor_passed = len(floor_reasons) == 0
    prem = float(comps.get("premium_richness", 0.0))
    grade, base_mult, eff_mult, actionable, paper_only = _assign_grade(
        total, floor_passed=floor_passed, premium_pts=prem, regime=regime
    )
    return TextureScoreResult(
        strategy_id=sid,
        score=total,
        grade=grade,
        base_size_multiplier=base_mult,
        effective_size_multiplier=eff_mult,
        actionable=actionable,
        paper_only=paper_only,
        floor_passed=floor_passed,
        floor_reasons=floor_reasons,
        components=comps,
    )


def rank_daily_candidates(
    candidates: Iterable[Any],
    *,
    max_per_day: int = 3,
    recent_symbol_grades: Optional[Mapping[str, str]] = None,
) -> List[Any]:
    """Rank actionable Grade A/B candidates down to top-N/day (default 3).

    - Keeps only Grade A or B candidates.
    - At most 1 entry per symbol (highest score wins).
    - Suppresses symbols already surfaced within the last 5 sessions unless grade improved.
    """
    recent = {str(k).strip().upper(): str(v).strip().upper() for k, v in (recent_symbol_grades or {}).items()}
    best_by_symbol: Dict[str, Any] = {}
    for cand in candidates:
        sym = str(getattr(cand, "symbol", "") or (cand.get("symbol") if isinstance(cand, Mapping) else "")).strip().upper()
        grade = str(getattr(cand, "grade", "") or (cand.get("grade") if isinstance(cand, Mapping) else "")).strip().upper()
        score = _num(getattr(cand, "score", None) if not isinstance(cand, Mapping) else cand.get("score")) or 0.0
        if not sym or grade not in {"A", "B"}:
            continue
        prev_grade = recent.get(sym)
        if prev_grade is not None and _GRADE_ORDER.get(grade, 0) <= _GRADE_ORDER.get(prev_grade, 0):
            continue
        existing = best_by_symbol.get(sym)
        if existing is None:
            best_by_symbol[sym] = (score, _GRADE_ORDER[grade], cand)
        else:
            if (score, _GRADE_ORDER[grade]) > (existing[0], existing[1]):
                best_by_symbol[sym] = (score, _GRADE_ORDER[grade], cand)
    ranked = sorted(best_by_symbol.values(), key=lambda x: (x[0], x[1]), reverse=True)
    return [item[2] for item in ranked[: max(0, int(max_per_day))]]
