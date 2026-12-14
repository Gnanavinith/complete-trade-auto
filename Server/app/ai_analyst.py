"""
Google Gemini AI Market Analyst & Notification Dispatcher.
Integrates Google AI Studio / Gemini API to analyze market metrics,
generate institutional-grade commentary, and dispatch alerts to Telegram.
"""

import os
import time
import logging
import requests
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("ai_analyst")

AI_DISCLAIMER = "AI commentary - not a signal"


class GeminiMarketAnalyst:
    def __init__(self):
        self.api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
        self.fallback_model = "gemini-3.5-flash-lite"
        self.latest_analysis: Optional[Dict[str, Any]] = None

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _call_gemini(self, prompt: str) -> Optional[str]:
        if not self.is_configured():
            log.warning("GEMINI_API_KEY is not configured.")
            return None

        models_to_try = [self.model, self.fallback_model]
        payload = {
            "systemInstruction": {
                "parts": [{
                    "text": (
                        "You are a risk and market-regime observer. Describe current volatility, "
                        "regime conditions, and scheduled macro event risks ONLY. "
                        "Do NOT forecast price direction, do NOT give price targets, and do NOT give "
                        "any trade instructions (no buy/sell/long/short/entry/stop/TP recommendations)."
                    )
                }]
            },
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 600,
            },
        }

        for model_name in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={self.api_key}"
            try:
                res = requests.post(url, json=payload, timeout=12)
                if res.status_code == 200:
                    data = res.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts:
                            return parts[0].get("text", "").strip()
                log.warning("Gemini model %s returned status %d: %s", model_name, res.status_code, res.text[:200])
            except Exception as e:
                log.warning("Gemini model %s failed: %s", model_name, e)

        return None

    def analyze_market(
        self,
        symbol: str = "BTCUSD",
        price: Optional[float] = None,
        regime: str = "TREND",
        rsi: float = 50.0,
        adx: float = 25.0,
        ema_fast: float = 0.0,
        ema_slow: float = 0.0,
        trend_1h: str = "NEUTRAL",
        score: float = 0.0,
        orderbook: Optional[Dict[str, Any]] = None,
        atr_val: float = 0.0,
        upcoming_events: Optional[List[Dict[str, Any]]] = None,
        event_state: Optional[Dict[str, Any]] = None,
        shock_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Runs advisory-only AI commentary over regime, volatility, shock state, and upcoming macro events.
        Never produces trading signals, forecasts, targets, or instructions.
        """
        if price is None or price <= 0:
            raise ValueError("Live price is required for AI market analysis (no hardcoded fallback)")

        ev_list = upcoming_events or []
        if ev_list:
            ev_lines = "\n".join(
                f"  - {e.get('iso_utc', '')} | {e.get('type', 'OTHER')} ({e.get('action', 'WARN')}): {e.get('label', '')}"
                for e in ev_list[:8]
            )
        else:
            ev_lines = "  - None scheduled in upcoming window"

        active_ev = (event_state or {}).get("primary_event")
        active_ev_str = (
            f"{(event_state or {}).get('action', 'NONE')} ({active_ev.get('label', '')})"
            if active_ev
            else (event_state or {}).get("action", "NONE")
        )
        shock_active = bool((shock_state or {}).get("active"))
        shock_triggers = (shock_state or {}).get("triggers") or []
        shock_str = f"ACTIVE ({', '.join(shock_triggers)})" if shock_active else "NORMAL (inactive)"

        prompt = (
            f"Analyze current market-risk conditions for {symbol} (commentary only; NO forecasts, NO price targets, NO trade instructions):\n"
            f"- Spot/Mark Reference: ${price:,.2f}\n"
            f"- Market Regime: {regime}\n"
            f"- 15m ATR(14): ${atr_val:,.2f} | ADX(14): {adx:.1f} | RSI(14): {rsi:.1f}\n"
            f"- Active Event Window State: {active_ev_str}\n"
            f"- Volatility-Shock Guard State: {shock_str}\n"
            f"- Upcoming Macro Events (next 7d):\n{ev_lines}\n\n"
            f"Respond in exactly this format (strictly observational, zero directional forecasts or trade targets):\n"
            f"REGIME_STATE: [CONSOLIDATION | TRENDING | VOLATILE | QUIET]\n"
            f"EVENT_RISK_NOTES: [One concise paragraph describing the active event/shock state, upcoming macro calendar risks, and current volatility/regime conditions. Do NOT predict direction, give targets, or give trade advice.]\n"
            f"SUMMARY: [One neutral sentence summarizing volatility and event-risk posture.]\n"
            f"INSIGHTS:\n"
            f"- [Bullet 1: Volatility & ATR/ADX condition observation]\n"
            f"- [Bullet 2: Macro event calendar timing observation]\n"
            f"- [Bullet 3: Shock-guard / liquidity-risk posture]\n"
        )

        raw_text = self._call_gemini(prompt)

        regime_state = regime
        event_risk_notes = ""
        summary = f"{symbol} at ${price:,.2f} in {regime} regime (ATR ${atr_val:,.2f}, ADX {adx:.1f})."
        insights: List[str] = []

        if raw_text:
            for line in raw_text.splitlines():
                l = line.strip()
                if l.startswith("REGIME_STATE:"):
                    regime_state = l.replace("REGIME_STATE:", "").strip().upper()
                elif l.startswith("EVENT_RISK_NOTES:"):
                    event_risk_notes = l.replace("EVENT_RISK_NOTES:", "").strip()
                elif l.startswith("SUMMARY:"):
                    summary = l.replace("SUMMARY:", "").strip()
                elif l.startswith("- ") or l.startswith("• "):
                    insights.append(l[2:].strip())

        if not event_risk_notes:
            next_ev_txt = (
                f"Next scheduled event: {ev_list[0].get('label')} at {ev_list[0].get('iso_utc')} ({ev_list[0].get('action')})."
                if ev_list
                else "No upcoming macro events loaded in the next 7 days."
            )
            event_risk_notes = (
                f"Current regime is {regime} with 15m ATR(14) at ${atr_val:,.2f} and ADX(14) at {adx:.1f}. "
                f"Event window state: {active_ev_str}; volatility-shock guard: {shock_str}. {next_ev_txt}"
            )

        if not insights:
            insights = [
                f"Regime classified as {regime} with ADX(14)={adx:.1f} and ATR(14)=${atr_val:,.2f}.",
                f"Event-risk window status: {active_ev_str} ({len(ev_list)} upcoming event(s) in 7d).",
                f"Volatility-shock guard is {shock_str}.",
            ]

        analysis = {
            "disclaimer": AI_DISCLAIMER,
            "symbol": symbol,
            "price": price,
            "regime": regime,
            "regime_state": regime_state,
            "event_risk_notes": event_risk_notes,
            "summary": summary,
            "insights": insights,
            "event_state": active_ev_str,
            "shock_active": shock_active,
            "upcoming_events_count": len(ev_list),
            "raw_text": raw_text or event_risk_notes,
            "timestamp": int(time.time()),
            "iso_time": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            "model": self.model,
        }

        self.latest_analysis = analysis
        log.info("Gemini AI Risk Commentary completed (advisory only): %s", summary)
        return analysis

    def format_for_messenger(self, analysis: Dict[str, Any]) -> str:
        """Formats risk-only commentary for Telegram Bot messaging."""
        insights_str = "\n".join([f"• {i}" for i in analysis.get("insights", [])])
        return (
            f"🤖 {analysis.get('disclaimer', AI_DISCLAIMER).upper()}\n\n"
            f"Asset: {analysis.get('symbol')} (${analysis.get('price', 0):,.2f})\n"
            f"Regime: {analysis.get('regime')} | Shock: {'ACTIVE' if analysis.get('shock_active') else 'NORMAL'}\n"
            f"Event Window: {analysis.get('event_state', 'NONE')}\n\n"
            f"Event Risk Notes: {analysis.get('event_risk_notes', analysis.get('summary', ''))}\n\n"
            f"Observations:\n{insights_str}\n\n"
            f"{analysis.get('iso_time')}"
        )

    def dispatch_notifications(self, analysis: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatches formatted message solely to Telegram."""
        msg = self.format_for_messenger(analysis)
        results: Dict[str, Any] = {"telegram": False, "details": {}}

        try:
            from app.telegram import telegram_notifier
            tg_ok, tg_detail = telegram_notifier.send_message(msg)
            results["telegram"] = tg_ok
            results["details"]["telegram"] = tg_detail
        except Exception as e:
            results["details"]["telegram"] = str(e)

        return results


ai_analyst = GeminiMarketAnalyst()

