"""
engine/fgview/cascade.py
========================
🛟 ANTI-LIQUIDACIÓN: los algoritmos que evitan que un squeeze te saque de la cuenta.

El problema real: en un squeeze el precio se mueve mucho más de lo normal en pocos minutos. Si la liquidación
queda dentro de ese movimiento, te liquidan ANTES de que el stop te salve. Que te liquiden casi nunca es mala
suerte: es apalancamiento de más para la violencia que ese mercado ya tuvo antes.

Cuatro piezas, todas con datos reales:

1. PERFIL DE MOVIMIENTOS EN CONTRA (`adverse_profile`)
   Mira 90 días de velas y mide, solo en los ratos con volatilidad parecida a la de ahora, cuánto se movió el
   precio EN CONTRA en los próximos 30 min. Devuelve la mediana, el 95%, el 99% y el peor caso. Es la memoria
   de qué tan bruto se pone ese mercado.

2. SUPERVIVENCIA (`survival`)
   Calcula el apalancamiento máximo para que la liquidación quede más lejos que el peor escenario razonable.
   Pide las tres cosas a la vez y se queda con la más exigente:
     · 3 veces la distancia del stop (regla de siempre),
     · 1.5 veces el movimiento en contra del percentil 99,
     · 1.1 veces el PEOR movimiento visto en 90 días.
   Si ni con 1x alcanza, dice que no se opera. Esto es lo que impide que te vuelvan a liquidar.

3. PRESIÓN DE SQUEEZE (`squeeze_pressure`, 0-100)
   Junta el combustible real de un squeeze: gente amontonada de un lado, funding extremo y hacia dónde va,
   open interest subiendo mientras el precio no acompaña, racimos de liquidaciones cerca, libro delgado del
   lado del peligro y mechas de caza de stops. Cada parte explica su número.

4. CASCADA EN CURSO (`cascade_now`)
   Si el precio pega un salto fuerte MIENTRAS el open interest se desploma, no es compra ni venta normal: son
   liquidaciones en cadena. Ahí no se entra, se espera.

Y una ayuda extra: `stop_min_pct` aleja el stop de los racimos de liquidación, porque un stop puesto justo
dentro de un racimo es exactamente donde el mercado va a cazar.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from engine.position_simulator import MAINTENANCE_MARGIN

SHOCK_P99 = 1.5  # La liquidación debe quedar 1.5× más lejos que el movimiento en contra del 99%
SHOCK_WORST = 1.1  # …y 1.1× más lejos que el peor movimiento visto en 90 días
MIN_SAMPLES = 200  # Menos casos parecidos que esto: se usa todo el historial y se avisa


# =============================================================================
# 1. Perfil de movimientos en contra
# =============================================================================
@dataclass
class AdverseProfile:
    """Cuánto se mueve el precio EN CONTRA en el horizonte, en %. Memoria de la violencia del mercado."""

    p50: float
    p95: float
    p99: float
    worst: float
    samples: int
    horizon_min: int
    regime: bool  # True = solo ratos con volatilidad parecida a la de ahora
    source: str = ""

    @property
    def text(self) -> str:
        base = (f"En {self.horizon_min} min el precio se ha ido en contra {self.p50:.2f}% la mitad de las veces, "
                f"{self.p95:.2f}% en el 5% peor y {self.p99:.2f}% en el 1% peor; lo peor visto: {self.worst:.2f}%")
        return base + (f" ({self.samples:,} casos parecidos)" if self.regime else f" ({self.samples:,} casos, sin filtrar por volatilidad)")


def adverse_profile(df: pd.DataFrame, direction: str, horizon_bars: int = 6, atr_now: float | None = None,
                    band: float = 0.25) -> AdverseProfile | None:
    """
    Movimientos en contra de `direction` en los próximos `horizon_bars`, con todo el historial que haya.
    `atr_now` + `band`: se usan solo los ratos con volatilidad parecida (±25%), que es lo que importa ahora.
    """
    if df is None or len(df) < horizon_bars + 50:
        return None
    high = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    close = df["close"].to_numpy(float)
    n = len(close) - horizon_bars
    if n <= 0:
        return None
    # Peor precio en contra dentro del horizonte, mirando hacia adelante desde cada vela
    if direction == "SHORT":  # En un SHORT duele que suba
        fwd = pd.Series(high).rolling(horizon_bars, min_periods=1).max().shift(-horizon_bars).to_numpy()[:n]
        move = (fwd / close[:n] - 1.0) * 100.0
    else:
        fwd = pd.Series(low).rolling(horizon_bars, min_periods=1).min().shift(-horizon_bars).to_numpy()[:n]
        move = (1.0 - fwd / close[:n]) * 100.0
    move = np.where(np.isfinite(move), move, np.nan)
    move = np.clip(move, 0.0, None)  # A favor no cuenta: aquí solo medimos el daño
    regime = False
    sel = move
    minutes = horizon_bars * _bar_minutes(df)
    if atr_now and atr_now > 0 and "atr" in df.columns:
        atr = df["atr"].to_numpy(float)[:n]
        rel = np.abs(atr / atr_now - 1.0)
        mask = np.isfinite(rel) & (rel <= band)
        if int(mask.sum()) >= MIN_SAMPLES:
            sel, regime = move[mask], True
    sel = sel[np.isfinite(sel)]
    if len(sel) < 30:
        return None
    return AdverseProfile(p50=float(np.percentile(sel, 50)), p95=float(np.percentile(sel, 95)),
                          p99=float(np.percentile(sel, 99)), worst=float(np.nanmax(sel)), samples=int(len(sel)),
                          horizon_min=int(minutes), regime=regime,
                          source=f"{len(df):,} velas de {_bar_minutes(df)} min")


def _bar_minutes(df: pd.DataFrame) -> int:
    try:
        delta = df.index[-1] - df.index[-2]
        return max(1, int(round(delta.total_seconds() / 60)))
    except Exception:  # noqa: BLE001 - índice raro: se asume 5 min
        return 5


# =============================================================================
# 2. Supervivencia: el apalancamiento que NO te liquida
# =============================================================================
@dataclass
class Survival:
    max_leverage: int
    need_pct: float  # Distancia mínima que debe tener la liquidación (%)
    binding: str  # Qué regla mandó: "stop", "p99" o "peor caso"
    ok: bool  # False = ni con 1x aguanta: no se opera
    reason: str = ""

    @property
    def text(self) -> str:
        return (f"Liquidación a {self.need_pct:.2f}% o más ({self.binding}) → máximo {self.max_leverage}x"
                if self.ok else f"Ni con 1x la liquidación queda a salvo ({self.need_pct:.2f}% necesario): no se opera")


def survival(sl_pct: float, profile: AdverseProfile | None, liq_safety: float = 3.0,
             shock_p99: float = SHOCK_P99, shock_worst: float = SHOCK_WORST, hard_cap: int = 125) -> Survival:
    """
    Apalancamiento máximo para que la liquidación quede fuera del alcance de un squeeze.
    Se piden las tres condiciones a la vez y manda la más exigente.
    """
    need_stop = max(0.0, liq_safety * float(sl_pct))
    need_p99 = shock_p99 * profile.p99 if profile else 0.0
    need_worst = shock_worst * profile.worst if profile else 0.0
    need, binding = max((need_stop, "3× el stop"), (need_p99, "1.5× el 99% peor"), (need_worst, "1.1× el peor caso"),
                        key=lambda q: q[0])
    if need <= 0:
        return Survival(hard_cap, 0.0, binding, True, "sin datos para exigir distancia")
    lev = math.floor(1.0 / (need / 100.0 + MAINTENANCE_MARGIN))
    if lev < 1:
        return Survival(1, need, binding, False,
                        f"para aguantar {need:.2f}% haría falta menos de 1x: el mercado está demasiado violento")
    return Survival(min(hard_cap, lev), need, binding, True)


# =============================================================================
# 3. Presión de squeeze: 0-100 con sus partes
# =============================================================================
@dataclass
class SqueezePressure:
    score: int
    level: str  # bajo | medio | alto | extremo
    parts: list[tuple[str, int, str]] = field(default_factory=list)  # (qué, puntos, explicación)
    cascade: bool = False
    advice: str = ""

    @property
    def danger(self) -> bool:
        return self.score >= 50

    @property
    def text(self) -> str:
        return f"Presión de squeeze {self.score}/100 ({self.level})" + (" · CASCADA EN CURSO" if self.cascade else "")


def _book_thinness(order_book: dict | None, direction: str) -> tuple[float | None, str]:
    """Cuánto dinero hay en el libro del lado por el que vendría el squeeze. Poco = se mueve con nada."""
    if not order_book:
        return None, "sin libro"
    side = "asks" if direction == "SHORT" else "bids"  # En un SHORT el peligro es que suba: come los asks
    levels = order_book.get(side) or []
    if not levels:
        return None, "sin libro"
    usd = 0.0
    for lvl in levels:
        try:
            usd += float(lvl[0]) * float(lvl[1])
        except (TypeError, ValueError, IndexError):
            continue
    return usd, f"${usd / 1e6:.1f}M en el libro {'de venta' if side == 'asks' else 'de compra'}"


def _wick_hunt(df: pd.DataFrame, direction: str, bars: int = 24) -> tuple[float, str]:
    """Mechas largas del lado del peligro = ya están cazando stops por ahí."""
    d = df.iloc[-bars:]
    if len(d) < 5:
        return 0.0, "sin datos"
    body = (d["close"] - d["open"]).abs()
    wick = (d["high"] - d[["close", "open"]].max(axis=1)) if direction == "SHORT" else (d[["close", "open"]].min(axis=1) - d["low"])
    rng = (d["high"] - d["low"]).replace(0, np.nan)
    share = float((wick / rng).mean(skipna=True) or 0)
    big = int(((wick > 2 * body) & (body > 0)).sum())
    return share, f"{big} velas con mecha larga {'arriba' if direction == 'SHORT' else 'abajo'} en {len(d)} velas"


def squeeze_pressure(df5: pd.DataFrame, direction: str, *, funding: float | None = None,
                     funding_trend: float | None = None, crowd_pct: float | None = None,
                     oi_change_pct: float | None = None, order_book: dict | None = None,
                     clusters: list[tuple[str, int, float]] | None = None, atr: float | None = None,
                     market_move_pct: float | None = None) -> SqueezePressure:
    """
    Qué tan cargado está el terreno para un squeeze CONTRA `direction`, de 0 a 100.
    `crowd_pct`: % de cuentas del lado contrario al tuyo (el que puede ser liquidado en cadena).
    `funding_trend`: cambio del funding entre cobros (positivo = cada vez más largos pagando).
    `market_move_pct`: cuánto se movió el mercado grande (BTC) en la última hora.
    """
    up = direction == "SHORT"  # El peligro es que suba
    price = float(df5["close"].iloc[-1])
    atr = atr or float((df5["high"] - df5["low"]).iloc[-14:].mean() or 0)
    parts: list[tuple[str, int, str]] = []

    # a) Gente amontonada del lado contrario: el combustible
    if crowd_pct is not None:
        hi, md = (58, 52) if up else (80, 74)
        pts = 25 if crowd_pct >= hi + 6 else 18 if crowd_pct >= hi else 10 if crowd_pct >= md else 0
        parts.append(("Gente amontonada", pts,
                      f"{crowd_pct:.0f}% de las cuentas en {'corto' if up else 'largo'}"
                      f"{' · muchísimas' if pts >= 18 else ''}"))
    else:
        parts.append(("Gente amontonada", 0, "n/a"))

    # b) Funding: nivel y hacia dónde va
    if funding is not None:
        f_pct = funding * 100
        extreme = (funding < -0.0004) if up else (funding > 0.0006)
        soft = (funding < -0.0001) if up else (funding > 0.0003)
        pts = 15 if extreme else 8 if soft else 0
        det = f"funding {f_pct:+.4f}%"
        if funding_trend is not None:
            worse = (funding_trend < 0) if up else (funding_trend > 0)
            if worse and abs(funding_trend) > 0.00005:
                pts += 5
                det += f" y empeorando ({funding_trend * 100:+.4f}% entre cobros)"
        parts.append(("Funding", min(20, pts), det))
    else:
        parts.append(("Funding", 0, "n/a"))

    # c) Open interest subiendo sin que el precio acompañe: posiciones nuevas atrapadas
    if oi_change_pct is not None and len(df5) > 13:
        chg_1h = (price / float(df5["close"].iloc[-13]) - 1) * 100
        against = -chg_1h if up else chg_1h  # Cuánto se movió a favor del lado amontonado
        pts = 0
        det = f"open interest {oi_change_pct:+.2f}% en 1 h · precio {chg_1h:+.2f}%"
        if oi_change_pct > 2 and against > -0.5:
            pts = 15
            det += " · entran posiciones y el precio no acompaña: quedan atrapadas"
        elif oi_change_pct > 1:
            pts = 8
            det += " · entra dinero nuevo"
        parts.append(("Dinero atrapado", pts, det))
    else:
        parts.append(("Dinero atrapado", 0, "n/a"))

    # d) Racimos de liquidaciones cerca, del lado del peligro
    if clusters:
        side = "cortos" if up else "largos"
        near = [abs(liq / price - 1) * 100 for s, _lev, liq in clusters
                if s == side and ((liq > price) if up else (liq < price))]
        if near:
            d_min = min(near)
            pts = 20 if d_min <= 1.5 else 12 if d_min <= 3 else 5 if d_min <= 5 else 0
            parts.append(("Liquidaciones cerca", pts,
                          f"racimo de {side} a {d_min:.2f}% ({len(near)} niveles): si lo tocan, se acelera"))
        else:
            parts.append(("Liquidaciones cerca", 0, f"sin racimos de {side} cerca"))
    else:
        parts.append(("Liquidaciones cerca", 0, "n/a"))

    # e) Libro delgado del lado del peligro: poco dinero para frenarlo
    usd, det = _book_thinness(order_book, direction)
    if usd is not None:
        pts = 10 if usd < 300_000 else 6 if usd < 1_000_000 else 0
        parts.append(("Libro delgado", pts, det + (" · casi nada que lo frene" if pts >= 10 else "")))
    else:
        parts.append(("Libro delgado", 0, det))

    # f) Mechas: ya están cazando stops por ahí
    share, det = _wick_hunt(df5, direction)
    pts = 10 if share > 0.45 else 5 if share > 0.33 else 0
    parts.append(("Caza de stops", pts, det))

    # g) El mercado grande arrastrando
    if market_move_pct is not None:
        against = market_move_pct if up else -market_move_pct
        pts = 10 if against > 1.5 else 5 if against > 0.8 else 0
        parts.append(("Mercado general", pts, f"BTC {market_move_pct:+.2f}% en 1 h"))
    else:
        parts.append(("Mercado general", 0, "n/a"))

    casc, casc_txt = cascade_now(df5, oi_change_pct, atr)
    score = min(100, sum(p for _n, p, _d in parts) + (15 if casc else 0))
    level = "extremo" if score >= 70 else "alto" if score >= 50 else "medio" if score >= 30 else "bajo"
    advice = {
        "extremo": f"NO abras {direction} aquí: el terreno está listo para un squeeze en tu contra.",
        "alto": f"Riesgo alto de squeeze contra tu {direction}: si entras, apalancamiento bajo y tamaño pequeño.",
        "medio": "Hay algo de presión: no subas el apalancamiento.",
        "bajo": "Sin señales claras de squeeze ahora.",
    }[level]
    if casc:
        advice = f"CASCADA DE LIQUIDACIONES EN CURSO ({casc_txt}): espera a que pase, no te metas en medio."
    return SqueezePressure(int(score), level, parts, casc, advice)


# =============================================================================
# 4. Cascada en curso
# =============================================================================
def cascade_now(df5: pd.DataFrame, oi_change_pct: float | None, atr: float | None,
                k_atr: float = 2.0) -> tuple[bool, str]:
    """
    Liquidaciones en cadena AHORA (estimado): salto fuerte de precio mientras el open interest se desploma.
    Que el OI caiga mientras el precio vuela significa que se están cerrando posiciones a la fuerza.
    """
    if len(df5) < 4 or not atr or atr <= 0:
        return False, ""
    last3 = df5.iloc[-3:]
    move = float(last3["close"].iloc[-1] - last3["open"].iloc[0])
    move_atr = abs(move) / atr
    if move_atr < k_atr:
        return False, ""
    vol = float(last3["volume"].mean())
    vol_ref = float(df5["volume"].iloc[-30:-3].mean() or 0)
    volume_spike = vol_ref > 0 and vol > 2.5 * vol_ref
    oi_drop = oi_change_pct is not None and oi_change_pct < -1.0
    if oi_drop and move_atr >= k_atr:
        return True, f"precio {move_atr:.1f}× ATR en 15 min con el open interest {oi_change_pct:+.1f}%"
    if volume_spike and move_atr >= k_atr + 1:
        return True, f"precio {move_atr:.1f}× ATR en 15 min con volumen {vol / vol_ref:.1f}× lo normal"
    return False, ""


# =============================================================================
# Ayuda: alejar el stop de los racimos de liquidación
# =============================================================================
def stop_min_pct(price: float, direction: str, clusters: list[tuple[str, int, float]] | None,
                 base_sl_pct: float, margin_pct: float = 0.25, max_sl_pct: float = 4.0) -> tuple[float, str]:
    """
    Si entre el precio y tu stop hay un racimo de liquidaciones, el stop se empuja justo más allá.
    Motivo: cuando el precio toca ese racimo se disparan cierres forzados y la mecha se lleva por delante
    cualquier stop que esté pegado detrás. Devuelve (% de stop a usar, por qué). Nunca pasa de `max_sl_pct`.
    """
    if not clusters or price <= 0 or base_sl_pct <= 0:
        return base_sl_pct, ""
    d = 1 if direction == "LONG" else -1
    stop_px = price * (1 - d * base_sl_pct / 100.0)
    side = "largos" if direction == "LONG" else "cortos"  # Los de tu lado: sus liquidaciones te barren
    entre = [liq for s_, _lev, liq in clusters
             if s_ == side and ((stop_px <= liq <= price) if d > 0 else (price <= liq <= stop_px))]
    if not entre:
        return base_sl_pct, ""
    # El más lejos de los que estorban: el stop tiene que quedar pasándolo
    far = min(entre) if d > 0 else max(entre)
    need = abs(price - far) / price * 100.0 + margin_pct
    if need <= base_sl_pct:
        return base_sl_pct, ""
    if need > max_sl_pct:
        return base_sl_pct, (f"hay un racimo de liquidaciones dentro del stop y alejarlo pediría {need:.2f}%: "
                             "demasiado para estas reglas, mejor no operar esto")
    return need, (f"stop alejado a {need:.2f}% para quedar más allá del racimo de liquidaciones de {side} "
                  f"({far:,.6g}): justo ahí es donde cazan stops")


def liquidation_clusters_of(df5: pd.DataFrame) -> list[tuple[str, int, float]]:
    """Atajo: racimos de liquidación estimados de las últimas 24 h (ver squeeze.liquidation_zones)."""
    from engine.fgview.squeeze import liquidation_zones

    try:
        return liquidation_zones(df5)
    except Exception:  # noqa: BLE001 - sin velas suficientes
        return []
