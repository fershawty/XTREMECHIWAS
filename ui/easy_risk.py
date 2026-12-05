"""
ui/easy_risk.py
===============
Las tres tarjetas del Modo fácil que faltaban: PRESUPUESTO, APALANCAMIENTO SEGURO y RIESGO DE SQUEEZE.

La idea: si vas a operar con apalancamiento alto, lo único que importa es que la liquidación quede fuera del
alcance de lo peor que ese mercado ya hizo. Aquí se ve de un vistazo: cuánto puedes arriesgar, hasta cuántas
veces puedes apalancar sin que un squeeze te saque, y qué tan cargado está el terreno ahora mismo.
"""

from __future__ import annotations

from html import escape

import streamlit as st

from engine.position_simulator import MAINTENANCE_MARGIN, fmt_usd

PRES_COL = {"bajo": "#3DDC97", "medio": "#F5A623", "alto": "#FF8A3D", "extremo": "#FF4D6D"}


def _liq_pct(lev: int) -> float:
    """A qué distancia del precio te liquidan con margen aislado, en %."""
    return max(0.0, (1.0 / lev - MAINTENANCE_MARGIN) * 100.0)


def _risk_data(services, r):
    """Perfil de movimientos en contra, supervivencia y presión de squeeze de la operación recomendada."""
    from engine.fgview.cascade import adverse_profile, liquidation_clusters_of, squeeze_pressure, survival

    snap, plan = r.snapshot, r.plan
    direction = plan.direction
    coin = plan.coin
    df_hist = snap.df5
    try:  # 90 días para que el peor caso sea de verdad el peor caso
        df_hist, _src = services.history.get(r.symbol, "demo" if snap.source == "demo" else "crypto", "5m", 90)
    except Exception:  # noqa: BLE001 - sin historial largo se usa lo que haya
        pass
    prof = adverse_profile(df_hist, direction, horizon_bars=6, atr_now=getattr(snap, "atr5", None))
    surv = survival(plan.sl_pct, prof, liq_safety=services.config.liq_safety)
    flow = pos = None
    try:
        if snap.source != "demo":
            flow = services.desk.flow.get(coin) if services.desk.flow else None
            pos = services.recommender.positioning.get(coin) if services.recommender.positioning else None
    except Exception:  # noqa: BLE001
        pass
    clusters = liquidation_clusters_of(snap.df5)
    pres = squeeze_pressure(
        snap.df5, direction, funding=snap.funding, funding_trend=getattr(flow, "funding_trend", None),
        crowd_pct=(getattr(pos, "short_pct", None) if direction == "SHORT" else getattr(pos, "long_pct", None)),
        oi_change_pct=getattr(flow, "oi_change_pct", None), order_book=snap.order_book, clusters=clusters,
        atr=getattr(snap, "atr5", None))
    return prof, surv, pres, clusters


# =============================================================================
# 1. Presupuesto
# =============================================================================
def render_budget(services, r, capital: float) -> None:
    plan = r.plan
    st.markdown("#### 💰 Tu presupuesto en esta operación")
    k = st.columns(4)
    k[0].metric("Tu capital", fmt_usd(capital))
    k[1].metric("Arriesgas si toca el SL", fmt_usd(plan.risk_usd), f"{plan.risk_pct:.2f}% de tu capital",
                delta_color="off")
    k[2].metric("Margen que usas", fmt_usd(plan.margin), f"máx. {plan.max_margin_pct:g}% del capital",
                delta_color="off")
    k[3].metric("Tamaño de la posición", fmt_usd(plan.notional), f"{plan.leverage}x", delta_color="off")
    coach = getattr(getattr(services, "copilot", None), "coach", None)
    if coach is not None:
        try:
            cs = coach.status()
            if cs["blocked"]:
                st.error("PAUSADO POR TUS REGLAS · " + str(cs["blocked"]))
            else:
                st.caption(f"Hoy llevas {cs['trades_today']}/{cs['max_trades']} operaciones · "
                           f"{cs['open']}/{cs['max_open']} abiertas · P&L {cs['pnl_today']:+.2f} USDT "
                           f"({cs['pnl_pct']:+.2f}%) · sin bloqueos.")
        except Exception:  # noqa: BLE001
            pass
    st.caption(f"Si esta operación sale mal pierdes {fmt_usd(plan.risk_usd)} y te quedan "
               f"{fmt_usd(capital - plan.risk_usd)}. Las comisiones ({fmt_usd(plan.fees)}) ya están descontadas.")


# =============================================================================
# 2. Apalancamiento seguro
# =============================================================================
def render_leverage(services, r, prof, surv) -> None:
    plan = r.plan
    st.markdown("#### ⚡ Hasta cuánto apalancamiento aguanta ESTE mercado")
    if not surv.ok:
        st.error(f"⛔ {surv.reason or 'Ni con 1x la liquidación queda a salvo'}. Con este nivel de violencia no hay "
                 "apalancamiento que sobreviva: esta operación no se hace.")
        return
    peor = prof.worst if prof else None
    k = st.columns(3)
    k[0].metric("Recomendado", f"{plan.leverage}x", f"liquidación a {_liq_pct(plan.leverage):.2f}%", delta_color="off")
    k[1].metric("Máximo que aguanta", f"{surv.max_leverage}x", f"liquidación a {_liq_pct(surv.max_leverage):.2f}%",
                delta_color="off")
    k[2].metric("Peor movimiento en 90 días", f"{peor:.2f}%" if peor else "n/a",
                "en 30 min, en contra" if peor else "sin historial", delta_color="off")
    st.caption(f"El tope lo pone: **{surv.binding}** → la liquidación tiene que quedar a {surv.need_pct:.2f}% o más. "
               + (prof.text if prof else "Sin historial largo: manda la regla del stop."))
    filas = []
    for lev in sorted({3, 5, 10, 15, 20, 25, 50, 75, 100, plan.leverage, surv.max_leverage}):
        if lev < 1:
            continue
        liq = _liq_pct(lev)
        aguanta = peor is None or liq >= peor
        margen = plan.notional / lev
        roi_tp1 = (plan.notional * plan.tps[0][1] / 100 - plan.fees) / margen * 100
        roi_sl = plan.sl_pnl / margen * 100
        filas.append({
            "Apalanc.": f"{lev}x",
            "Margen": fmt_usd(margen),
            "Te liquidan a": f"{liq:.2f}%",
            "¿Aguanta el peor caso?": ("✅ sí" if aguanta else "💀 NO · te liquida"),
            "Ganas si TP1": f"{roi_tp1:+.0f}% del margen",
            "Pierdes si SL": f"{roi_sl:+.0f}% del margen",
            "": ("⭐ recomendado" if lev == plan.leverage else "🔝 máximo seguro" if lev == surv.max_leverage else ""),
        })
    st.dataframe(filas, hide_index=True, width="stretch")
    if peor:
        st.caption(f"«Aguanta» significa que la liquidación queda más lejos que el peor movimiento en contra de los "
                   f"últimos 90 días ({peor:.2f}% en 30 min). Las marcadas 💀 son las que te habrían liquidado si ese "
                   "movimiento se repite. Más apalancamiento no te hace ganar más por operación: tu ganancia la "
                   "pone el movimiento del precio y tu tamaño, no el multiplicador.")


# =============================================================================
# 3. Riesgo de squeeze, con sus números
# =============================================================================
def render_squeeze(r, pres, prof, clusters) -> None:
    col = PRES_COL.get(pres.level, "#8C95A8")
    st.markdown("#### 🛟 Riesgo de squeeze AHORA")
    st.markdown(
        f'<div style="border:1px solid {col}66;background:{col}14;border-radius:12px;padding:.9rem 1.1rem">'
        f'<div style="font-size:1.5rem;font-weight:800;color:{col}">{pres.score}/100 · {pres.level.upper()}</div>'
        f'<div style="margin-top:.35rem;font-size:1rem">{escape(pres.advice)}</div></div>',
        unsafe_allow_html=True)
    if pres.cascade:
        st.error("🚨 Hay una cascada de liquidaciones en curso: el precio está saltando mientras se cierran "
                 "posiciones a la fuerza. No te metas en medio; espera a que termine.")
    filas = [{"Qué se mide": n, "Puntos": p, "Qué dicen los datos": d} for n, p, d in pres.parts]
    st.dataframe(filas, hide_index=True, width="stretch")
    price = float(r.snapshot.price)
    side = "cortos" if r.plan.direction == "SHORT" else "largos"
    near = sorted(((abs(liq / price - 1) * 100, lev, liq) for s, lev, liq in (clusters or []) if s == side),
                  key=lambda q: q[0])[:3]
    if near:
        txt = " · ".join(f"{lev}x a {d:.2f}% ({liq:,.6g})" for d, lev, liq in near)
        st.caption(f"Racimos de liquidación de {side} cerca: {txt}. Si el precio los toca, el movimiento se acelera "
                   "en tu contra.")
    if prof:
        st.caption(f"Memoria de este mercado: {prof.text}.")
    st.caption("Esto mide el terreno para un squeeze contra tu operación: cuánta gente está amontonada del lado "
               "contrario, si el funding los está exprimiendo, si entra dinero que queda atrapado, qué tan cerca "
               "están las liquidaciones y si el libro está delgado. No predice el precio.")


def render_risk_block(services, r, capital: float) -> None:
    """Las tres tarjetas juntas, debajo de la operación recomendada."""
    try:
        prof, surv, pres, clusters = _risk_data(services, r)
    except Exception as exc:  # noqa: BLE001 - nunca romper el Modo fácil por esto
        st.caption(f"No se pudo calcular el riesgo fino: {str(exc)[:120]}")
        return
    render_budget(services, r, capital)
    render_leverage(services, r, prof, surv)
    render_squeeze(r, pres, prof, clusters)
