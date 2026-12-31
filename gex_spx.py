#!/usr/bin/env python3
"""
GEX del SPX: Call Wall, Put Wall y Gamma Flip
---------------------------------------------
Uso (ejecutar cada día antes de las 15:30 hora de Madrid):
    python gex_spx.py
    python gex_spx.py --dias 45      # vencimientos incluidos (por defecto 45 días)

Datos: cadena de opciones gratuita de Yahoo Finance (^SPX). El interés abierto
(OI) se actualiza una vez al día, así que los niveles son del día.

Convención habitual: los market makers venden calls (gamma +) y compran puts
(gamma -). Es una ESTIMACIÓN; otras plataformas pueden dar niveles algo
distintos.

Solo usa la librería estándar de Python (no hace falta instalar nada).
"""
import argparse
import warnings
from zoneinfo import ZoneInfo
MADRID = ZoneInfo('Europe/Madrid')
warnings.filterwarnings("ignore")
import csv
import os
import platform
import subprocess
import json
import math
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

VIX = None
VOLUMEN = None
VOLUMEN_CERCA = None
OPS_0 = []            # opciones del vencimiento del día (0DTE)
FECHA_0 = None
RANGO_MUROS = 0.03      # buscar call/put wall a ±3 % del precio
RATE = 0.04            # tipo de interés aproximado (influye muy poco)
YEAR = 365.0 * 24 * 3600
SYM = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
NTFY_TOPIC = "gex-ericner-q7m4x2"   # canal de avisos en la app ntfy
NY_OFFSET_HOURS = -5   # ET en invierno; en verano el error de 1 h es irrelevante


def suavizar_iv(filas, spot, vix):
    """Fuera de horario Yahoo da IV rotas (casi 0). Las sustituimos por una
    curva de volatilidad ajustada con las IV buenas del mismo vencimiento
    o, si no hay suficientes, por una aproximación a partir del VIX."""
    import numpy as np
    buenas = [(K, iv) for _, K, iv, _ in filas if 0.03 < iv < 3 and abs(K / spot - 1) < 0.15]
    coef = None
    if len(buenas) >= 8:
        m = np.array([K / spot - 1 for K, _ in buenas])
        v = np.array([iv for _, iv in buenas])
        coef = np.polyfit(m, v, 2)
    out = []
    for tipo, K, iv, oi in filas:
        if not (0.03 < iv < 3):
            mny = K / spot - 1
            iv = float(np.polyval(coef, mny)) if coef is not None else vix * (1 - 2.0 * mny)
            iv = min(max(iv, 0.05), 1.5)
        out.append((tipo, K, iv, oi))
    return out


def descargar(dias_max, ahora):
    """Descarga la cadena de opciones del SPX desde Yahoo Finance."""
    import yfinance as yf
    t = yf.Ticker("^SPX")
    hist = t.history(period="5d")
    spot = float(hist["Close"].iloc[-1])
    try:   # precio más reciente (velas de 1 minuto) durante la sesión
        h1 = t.history(period="1d", interval="1m")
        if len(h1):
            spot = float(h1["Close"].iloc[-1])
    except Exception:
        pass
    try:
        vix = float(yf.Ticker("^VIX").history(period="5d")["Close"].iloc[-1]) / 100
    except Exception:
        vix = 0.17
    ops = []
    ops0, fecha0 = [], None
    vol = {"C": 0.0, "P": 0.0}        # volumen negociado (última sesión)
    vol_cerca = None                   # volumen del vencimiento más cercano
    for fecha in t.options:
        venc = datetime.strptime(fecha, "%Y-%m-%d").replace(
            hour=16 - NY_OFFSET_HOURS, tzinfo=timezone.utc)  # 16:00 Nueva York
        if venc < ahora:
            continue
        if venc > ahora + timedelta(days=dias_max):
            break
        T = max((venc - ahora).total_seconds() / YEAR, 1.0 / (365 * 24 * 4))
        cadena = t.option_chain(fecha)
        v_exp = {"C": 0.0, "P": 0.0}
        for tipo, df in (("C", cadena.calls), ("P", cadena.puts)):
            if "volume" in df:
                v = float(df["volume"].fillna(0).sum())
                vol[tipo] += v
                v_exp[tipo] += v
        if vol_cerca is None and (v_exp["C"] + v_exp["P"]) > 0:
            vol_cerca = v_exp
        if fecha0 is None:
            # Vencimiento del día (0DTE): interés abierto + volumen de hoy,
            # con la volatilidad del VIX (la IV de Yahoo a horas de vencer no sirve)
            fecha0 = fecha
            for tipo, df in (("C", cadena.calls), ("P", cadena.puts)):
                vols = df["volume"] if "volume" in df else [0] * len(df)
                for K, oi, vv in zip(df["strike"], df["openInterest"], vols):
                    try:
                        K = float(K)
                        oi = float(oi) if oi == oi else 0.0
                        vv = float(vv) if vv == vv else 0.0
                    except (TypeError, ValueError):
                        continue
                    if oi + vv > 0 and abs(K / spot - 1) < 0.08:
                        ops0.append((tipo, K, T, vix if 0.05 < vix < 1.5 else 0.17, oi + vv))
        filas = []
        for tipo, df in (("C", cadena.calls), ("P", cadena.puts)):
            for K, oi, iv in zip(df["strike"], df["openInterest"], df["impliedVolatility"]):
                try:
                    K, oi, iv = float(K), float(oi), float(iv)
                except (TypeError, ValueError):
                    continue
                if oi == oi and oi > 0 and abs(K / spot - 1) < 0.25:
                    filas.append((tipo, K, iv if iv == iv else 0.0, oi))
        for tipo, K, iv, oi in suavizar_iv(filas, spot, vix):
            ops.append((tipo, K, T, iv, oi))
    global VIX, VOLUMEN, VOLUMEN_CERCA, OPS_0, FECHA_0
    VIX = vix
    OPS_0, FECHA_0 = ops0, fecha0
    VOLUMEN, VOLUMEN_CERCA = vol, vol_cerca
    return spot, ops


def gamma_bs(S, K, T, iv):
    if S <= 0 or K <= 0 or T <= 0 or iv <= 0:
        return 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + (RATE + 0.5 * iv * iv) * T) / v
    return math.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * v)


def griegas(S, K, T, iv):
    """Delta de la call, gamma y charm (por día) con Black-Scholes."""
    if S <= 0 or K <= 0 or T <= 0 or iv <= 0:
        return 0.0, 0.0, 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + (RATE + 0.5 * iv * iv) * T) / v
    d2 = d1 - v
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    delta_c = 0.5 * math.erfc(-d1 / math.sqrt(2))
    gamma = pdf / (S * v)
    charm = -pdf * (2 * RATE * T - d2 * v) / (2 * T * v) / 365.0
    return delta_c, gamma, charm


def exposiciones(S, ops):
    """GEX, DEX y charm totales a un precio S (convención: calls +, puts −)."""
    gex = dex = cex = 0.0
    for tipo, K, T, iv, oi in ops:
        dc, g, ch = griegas(S, K, T, iv)
        gex += (g if tipo == "C" else -g) * oi * 100 * S * S * 0.01
        dex += (dc if tipo == "C" else dc - 1) * oi * 100 * S
        cex += (ch if tipo == "C" else -ch) * oi * 100 * S
    return gex, dex, cex


def gex_total(S, ops):
    """GEX en dólares por cada 1 % de movimiento."""
    tot = 0.0
    for tipo, K, T, iv, oi in ops:
        g = gamma_bs(S, K, T, iv) * oi * 100 * S * S * 0.01
        tot += g if tipo == "C" else -g
    return tot


def calcular(spot, ops):
    por_strike = {}
    for tipo, K, T, iv, oi in ops:
        g = gamma_bs(spot, K, T, iv) * oi * 100 * spot * spot * 0.01
        c, p = por_strike.get(K, (0.0, 0.0))
        por_strike[K] = (c + g, p) if tipo == "C" else (c, p + g)

    # Los muros se buscan cerca del precio (±RANGO_MUROS), para que un strike
    # redondo muy lejano (p. ej. 7.000) con mucho interés abierto no tape
    # los niveles que de verdad importan en el día.
    cerca = {k: v for k, v in por_strike.items() if abs(k - spot) <= spot * RANGO_MUROS} or por_strike
    call_wall = max((k for k in cerca if k >= spot), key=lambda k: cerca[k][0], default=None) \
        or max(cerca, key=lambda k: cerca[k][0])
    put_wall = max((k for k in cerca if k <= spot), key=lambda k: cerca[k][1], default=None) \
        or max(cerca, key=lambda k: cerca[k][1])
    net = gex_total(spot, ops)

    # Giros: precio donde GEX (gamma flip), DEX (giro de delta) y charm cambian de signo (±6 % del spot)
    pasos = 241
    lo, hi = spot * 0.94, spot * 1.06
    prev = None
    cruces = {"gex": [], "dex": [], "cex": []}
    for i in range(pasos):
        x = lo + (hi - lo) * i / (pasos - 1)
        vals = dict(zip(("gex", "dex", "cex"), exposiciones(x, ops)))
        if prev is not None:
            for k in cruces:
                a, b = prev[1][k], vals[k]
                if (a < 0) != (b < 0) and b != a:
                    cruces[k].append(prev[0] + (x - prev[0]) * (-a) / (b - a))
        prev = (x, vals)

    def cercano(lista):
        return min(lista, key=lambda v: abs(v - spot)) if lista else None

    flip = cercano(cruces["gex"])
    dex_flip = cercano(cruces["dex"])
    charm_flip = cercano(cruces["cex"])
    net_dex = exposiciones(spot, ops)[1]

    arriba = {k: v for k, v in cerca.items() if k > spot}
    abajo = {k: v for k, v in cerca.items() if k < spot}
    techos = [k for k, _ in sorted(arriba.items(), key=lambda kv: kv[1][0], reverse=True)[:5]]
    pisos = [k for k, _ in sorted(abajo.items(), key=lambda kv: kv[1][1], reverse=True)[:5]]

    # Volatilidad implícita ATM (vencimiento más cercano) y movimiento esperado del día
    # Se usa el VIX (volatilidad a 30 días del S&P 500). La IV del vencimiento
    # del mismo día no sirve: a pocas horas de vencer, Yahoo la da muy baja.
    t_min = min(T for _, _, T, _, _ in ops)
    cercanos = [o for o in ops if o[2] == t_min]
    if VIX and 0.05 < VIX < 1.5:
        iv_atm = VIX
    else:
        t30 = min({o[2] for o in ops}, key=lambda t: abs(t - 30 / 365))
        exp30 = [o for o in ops if o[2] == t30]
        atm = min(exp30, key=lambda o: abs(o[1] - spot))
        iv_atm = atm[3]
    mov = spot * iv_atm * math.sqrt(1 / 252)

    # Pin del cierre: strike del vencimiento más cercano con más gamma total
    pin_g = {}
    for tipo, K, T, iv, oi in cercanos:
        pin_g[K] = pin_g.get(K, 0) + gamma_bs(spot, K, T, iv) * oi
    pin = max(pin_g, key=pin_g.get) if pin_g else None

    # Put/Call Ratio: por interés abierto (posicionamiento) y por volumen (actividad)
    oi_c = sum(o[4] for o in ops if o[0] == "C")
    oi_p = sum(o[4] for o in ops if o[0] == "P")
    pcr_oi = oi_p / oi_c if oi_c else None
    pcr_vol = (VOLUMEN["P"] / VOLUMEN["C"]) if VOLUMEN and VOLUMEN["C"] else None
    pcr_0dte = (VOLUMEN_CERCA["P"] / VOLUMEN_CERCA["C"]) if VOLUMEN_CERCA and VOLUMEN_CERCA["C"] else None

    return dict(spot=spot, call_wall=call_wall, put_wall=put_wall, flip=flip, net=net,
                pcr_oi=pcr_oi, pcr_vol=pcr_vol, pcr_0dte=pcr_0dte,
                dex_flip=dex_flip, charm_flip=charm_flip, net_dex=net_dex,
                techos=techos, pisos=pisos, por_strike=por_strike,
                iv_atm=iv_atm, mov=mov, pin=pin)


def prob_toque(spot, K, iv, dias=1):
    """Probabilidad aproximada de que el precio toque K en la próxima sesión."""
    if iv <= 0 or K <= 0:
        return 0.0
    z = abs(math.log(K / spot)) / (iv * math.sqrt(dias / 252))
    return min(1.0, 2 * 0.5 * math.erfc(z / math.sqrt(2)))


def tipo_dia(r, r0, spot, pcr):
    """Resumen en una línea: rango o tendencia y qué operar. Usa el GEX 0DTE si lo hay."""
    b = r0 or r
    cw, pw, fl = b["call_wall"], b["put_wall"], b["flip"]
    n0 = lambda x: f"{x:,.0f}".replace(",", ".")
    if b["net"] > 0:
        icono, titulo = "🟢", "Rango · operar de muro a muro"
        detalle = (f"Compras en OB del put wall ({n0(pw)} · CFD ~{n0(pw + 7)}), ventas en OB del call wall "
                   f"({n0(cw)} · CFD ~{n0(cw + 7)}). TP: el muro contrario.")
    elif fl and spot < fl:
        icono, titulo = "🔴", "Tendencia bajista · solo ventas"
        detalle = (f"Precio por debajo del flip ({n0(fl)}). Ventas en OB a favor del movimiento. "
                   f"TP: siguiente nivel por debajo (put wall {n0(pw)} · CFD ~{n0(pw + 7)}).")
    else:
        icono, titulo = "🟢⬆", "Tendencia alcista · solo compras"
        detalle = (f"Precio por encima del flip ({n0(fl or 0)}). Compras en OB a favor del movimiento. "
                   f"TP: siguiente nivel por encima (call wall {n0(cw)} · CFD ~{n0(cw + 7)}).")
    if pcr is not None:
        if b["net"] <= 0 and ((spot < (fl or spot) and pcr > 1) or (spot >= (fl or spot) and pcr < 1)):
            detalle += f" El PCR ({pcr:.2f}) lo confirma."
        elif b["net"] <= 0:
            detalle += f" Ojo: el PCR ({pcr:.2f}) no lo confirma."
    return icono, titulo, detalle


def generar_panel(r, ahora, ruta, historial, r0=None, fecha0=None, evol=None):
    """Crea una página HTML con el panel del día y la abre en el navegador."""
    spot, ps, iv = r["spot"], r["por_strike"], r["iv_atm"]
    positivo = r["net"] > 0
    maxc = max([ps[k][0] for k in r["techos"]] or [1]) or 1
    maxp = max([ps[k][1] for k in r["pisos"]] or [1]) or 1

    filas = []
    for k in r["techos"]:
        nombre = "Techo principal · Call wall" if k == r["call_wall"] else "Techo"
        filas.append((k, nombre, "techo", 100 * ps[k][0] / maxc))
    for k in r["pisos"]:
        nombre = "Piso principal · Put wall" if k == r["put_wall"] else "Piso"
        filas.append((k, nombre, "piso", 100 * ps[k][1] / maxp))
    if r["flip"]:
        filas.append((r["flip"], "Gamma flip · cambio de comportamiento", "flip", None))
    if r["dex_flip"]:
        filas.append((r["dex_flip"], "Giro de delta · DEX flip", "flip", None))
    if r["charm_flip"]:
        filas.append((r["charm_flip"], "Giro de charm", "flip", None))
    if r["pin"] and r["pin"] not in r["techos"] + r["pisos"]:
        filas.append((r["pin"], "Pin del cierre", "pin", None))
    filas.append((spot, "Precio actual", "precio", None))
    filas.sort(key=lambda f: -f[0])

    def fpcr(x):
        return "—" if x is None else f"{x:.2f}".replace(".", ",")

    def tpcr(x):
        if x is None:
            return ""
        if x < 0.8:
            return '<span class="reg" style="background:#2bb67322;color:#2bb673">más calls · sesgo alcista</span>'
        if x > 1.2:
            return '<span class="reg" style="background:#f0616d22;color:#f0616d">más puts · sesgo bajista</span>'
        return '<span class="reg" style="background:#8a93a622;color:#aeb6c7">equilibrado</span>'

    def n(x, d=2):
        return f"{x:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")

    html_filas = ""
    for k, nombre, tipo, fuerza in filas:
        if tipo == "precio":
            html_filas += f'<tr class="precio"><td>{n(k)}</td><td colspan="4">▶ {nombre}</td></tr>'
            continue
        pin = " 📌" if r["pin"] == k and tipo != "pin" else ""
        barra = f'<div class="barra"><span style="width:{fuerza:.0f}%"></span></div><small>{fuerza:.0f}</small>' if fuerza is not None else "—"
        dist = k - spot
        pt = prob_toque(spot, k, iv) * 100
        html_filas += (f'<tr class="{tipo}"><td>{n(k)}</td><td>{nombre}{pin}</td><td>{barra}</td>'
                       f'<td>{"+" if dist > 0 else ""}{n(dist)}</td><td>{pt:.0f} %</td></tr>')

    lado = "por encima" if r["flip"] and spot > r["flip"] else "por debajo"
    if r["put_wall"] <= spot <= r["call_wall"]:
        l1 = (f"El precio ({n(spot)}) está entre el piso <b>{n(r['put_wall'], 0)}</b> y el techo "
              f"<b>{n(r['call_wall'], 0)}</b>: {n(r['call_wall'] - r['put_wall'], 0)} puntos de rango.")
    elif spot > r["call_wall"]:
        l1 = f"El precio ({n(spot)}) está <b>por encima del techo</b> {n(r['call_wall'], 0)}: ha roto el call wall."
    else:
        l1 = f"El precio ({n(spot)}) está <b>por debajo del piso</b> {n(r['put_wall'], 0)}: ha roto el put wall."
    lectura = [
        l1,
        f"Está <b>{lado}</b> del gamma flip ({n(r['flip'] or 0)}), a {n(abs(spot - (r['flip'] or spot)))} puntos.",
        ("GEX <b>positivo</b>: los movimientos tienden a frenarse y a rebotar (día de rango)." if positivo else
         "GEX <b>negativo</b>: los movimientos tienden a acelerarse (día de tendencia)."),
        f"Movimiento esperado en la sesión: <b>±{n(r['mov'], 0)} puntos</b> "
        f"({n(spot - r['mov'], 0)} – {n(spot + r['mov'], 0)}).",
    ]
    if r["pcr_0dte"] is not None:
        sesgo = "más calls que puts (sesgo alcista)" if r["pcr_0dte"] < 1 else "más puts que calls (sesgo bajista o de protección)"
        lectura.append(f"Put/Call del vencimiento más cercano: <b>{fpcr(r['pcr_0dte'])}</b> → {sesgo}. "
                       "Es posicionamiento, no una señal de entrada.")
    giros = [(nom, v) for nom, v in (("gamma flip", r["flip"]), ("giro de delta", r["dex_flip"]),
                                      ("giro de charm", r["charm_flip"])) if v]
    if len(giros) >= 2:
        vals = [v for _, v in giros]
        if max(vals) - min(vals) <= 15:
            lectura.append(f"<b>Zona de giro</b> {n(min(vals), 0)}–{n(max(vals), 0)}: los giros están juntos, "
                           "zona fuerte donde el precio puede frenar o girar.")
        else:
            lectura.append("Giros: " + " · ".join(f"{nom} <b>{n(v, 0)}</b>" for nom, v in giros) + ".")
    combo = None
    pos_dia = (r0["net"] > 0) if r0 else positivo   # el sesgo del día usa el GEX 0DTE
    if r["pcr_0dte"] is not None:
        alcista = r["pcr_0dte"] < 1
        if alcista and not pos_dia:
            combo = ("🟢", "Más calls + GEX negativo", "más probable que <b>suba con fuerza</b> hacia el siguiente techo.")
        elif alcista and pos_dia:
            combo = ("🟢", "Más calls + GEX positivo", "sesgo alcista, pero con <b>subidas frenadas</b> por los muros (rango).")
        elif not alcista and not pos_dia:
            combo = ("🔴", "Más puts + GEX negativo", "más probable que <b>baje con fuerza</b> hacia el siguiente piso.")
        else:
            combo = ("🟠", "Más puts + GEX positivo", "sesgo bajista o de protección, pero <b>en rango</b>.")
    if r["pin"]:
        lectura.append(f"Strike con más gamma en el vencimiento más cercano (posible pin): <b>{n(r['pin'], 0)}</b>.")

    html_hist = ""
    for h in historial[-10:][::-1]:
        html_hist += "<tr>" + "".join(f"<td>{c}</td>" for c in h) + "</tr>"

    ic, tit, det = tipo_dia(r, r0, spot, r["pcr_0dte"])
    html_tipo = (f'<div class="box" style="border:2px solid #5b8def"><h2>Tipo de día</h2>'
                 f'<div style="font-size:19px;font-weight:700">{ic} {tit}</div>'
                 f'<div style="margin-top:6px">{det}</div>'
                 '<small>Reglas: máx. 3 operaciones al día · 2 pérdidas = se acabó el día · '
                 'solo OB fuertes (mejor 5 min + 1 min dentro) cerca de un nivel.</small></div>')
    html0 = ""
    html_evol = ""
    if evol:
        fil = ""
        prev = None
        for e in evol[::-1][:40]:
            signo = "+" if float(e[8]) > 0 else "−"
            col = "#2bb673" if signo == "+" else "#f08c2e"
            cambio = ""
            if prev is not None and prev != signo:
                cambio = ' style="outline:1px solid ' + col + '"'
            fil += (f'<tr{cambio}><td>{e[1]}</td><td>{n(float(e[2]))}</td><td>{n(float(e[3]), 0)}</td>'
                    f'<td>{n(float(e[4]), 0)}</td><td>{n(float(e[5]))}</td>'
                    f'<td style="color:{col};font-weight:600">{signo} {"rango" if signo == "+" else "tendencia"}</td></tr>')
            prev = signo
        partes, prev_k = [], None
        for e in evol:
            k = (e[3], e[4], f"{float(e[5]):.1f}")
            if k != prev_k:
                partes.append(f"{e[1].replace(':', '')}:{float(e[3]):g},{float(e[4]):g},{float(e[5]):.1f}")
                prev_k = k
        lin_hist = f"{evol[0][0]}|" + ";".join(partes)
        html_evol = ('<div style="margin-top:12px"><small>Línea de historial para el indicador OB+GEX (cada vela usa los niveles de su hora):</small><br>'
                     f'<code style="font-size:12px;word-break:break-all">{lin_hist}</code></div>'
                     '<h2 style="margin-top:16px">Evolución de hoy (0DTE)</h2>'
                     '<table><tr><th>Hora</th><th>Precio</th><th>Call wall</th><th>Put wall</th><th>Flip</th><th>GEX</th></tr>'
                     + fil + '</table>')
    if r0:
        pos0 = r0["net"] > 0
        c0 = "#2bb673" if pos0 else "#f08c2e"
        lado0 = "encima" if r0["flip"] and spot > r0["flip"] else "debajo"
        f0 = []
        for k in r0["techos"][:3]:
            f0.append((k, "Call wall" if k == r0["call_wall"] else "Techo", "techo"))
        for k in r0["pisos"][:3]:
            f0.append((k, "Put wall" if k == r0["put_wall"] else "Piso", "piso"))
        for v, nom in ((r0["flip"], "Gamma flip"), (r0["dex_flip"], "Giro de delta"), (r0["charm_flip"], "Giro de charm")):
            if v and abs(v - spot) < spot * 0.03:
                f0.append((v, nom, "flip"))
        f0.append((spot, "Precio actual", "precio"))
        f0.sort(key=lambda f: -f[0])
        filas0 = ""
        for k, nom, tipo in f0:
            if tipo == "precio":
                filas0 += f'<tr class="precio"><td>{n(k)}</td><td colspan="2">▶ {nom}</td></tr>'
            else:
                d = k - spot
                filas0 += f'<tr class="{tipo}"><td>{n(k)}</td><td>{nom}</td><td>{"+" if d > 0 else ""}{n(d)}</td></tr>'
        lin0 = (f"{r0['call_wall']:.2f},{r0['put_wall']:.2f},{(r0['flip'] or 0):.2f},"
                f"{(r0['dex_flip'] or 0):.2f},{(r0['charm_flip'] or 0):.2f}")
        fv = datetime.strptime(fecha0, "%Y-%m-%d").strftime("%d/%m") if fecha0 else ""
        html0 = f"""<div class="box" style="border:1px solid #5b8def55"><h2>Niveles del día (0DTE · vencen el {fv})</h2>
<div class="sub" style="margin-bottom:10px">Solo las opciones que vencen hoy, con el volumen del día. Se mueven durante la sesión: sirven para operar intradía.</div>
<div class="cards" style="margin:8px 0">
<div class="card"><div class="t">Call wall 0DTE</div><div class="v" style="color:#f0616d">{n(r0['call_wall'], 0)}</div></div>
<div class="card"><div class="t">Put wall 0DTE</div><div class="v" style="color:#2bb673">{n(r0['put_wall'], 0)}</div></div>
<div class="card"><div class="t">Gamma flip 0DTE</div><div class="v" style="color:#b07cf2">{n(r0['flip'] or 0)}</div><small>precio {lado0} del flip</small></div>
<div class="card"><div class="t">Giro de delta 0DTE</div><div class="v" style="color:#f08c2e">{n(r0['dex_flip'] or 0)}</div></div>
<div class="card"><div class="t">Giro de charm 0DTE</div><div class="v" style="color:#f08c2e">{n(r0['charm_flip'] or 0)}</div></div>
<div class="card"><div class="t">Net GEX 0DTE</div><div class="v">{(f"{r0['net']/1e9:+.1f} B" if abs(r0['net']) >= 1e9 else f"{r0['net']/1e6:+.0f} M").replace(".", ",")}</div><span class="reg" style="background:{c0}22;color:{c0}">{'Positivo · rango' if pos0 else 'Negativo · tendencia'}</span></div>
</div>
<table><tr><th>Nivel</th><th>Qué es</th><th>Distancia</th></tr>{filas0}</table>
<div style="margin-top:12px"><small>Para TradingView (0DTE):</small><br><code>{lin0}</code></div>{html_evol}</div>"""

    linea = (f"{r['call_wall']:.2f},{r['put_wall']:.2f},{(r['flip'] or 0):.2f},"
             f"{(r['dex_flip'] or 0):.2f},{(r['charm_flip'] or 0):.2f}")
    color = "#2bb673" if positivo else "#f08c2e"
    pagina = f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>Panel GEX SPX</title><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="300"><meta name="theme-color" content="#0f1420"><link rel="manifest" href="manifest.json"><style>
body{{margin:0;background:#0f1420;color:#e6e9ef;font:15px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif}}
.wrap{{max-width:980px;margin:0 auto;padding:24px}}
h1{{font-size:22px;margin:0}} .sub{{color:#8a93a6;font-size:13px}}
.cards{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:18px 0}}
.card{{background:#182033;border-radius:12px;padding:14px}}
.card .t{{color:#8a93a6;font-size:12px;text-transform:uppercase;letter-spacing:.05em}}
.card .v{{font-size:22px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}}
.reg{{display:inline-block;padding:3px 10px;border-radius:20px;background:{color}22;color:{color};font-weight:600;font-size:13px}}
.box{{background:#182033;border-radius:12px;padding:16px 18px;margin:14px 0}}
.box h2{{font-size:15px;margin:0 0 10px;color:#aeb6c7}}
ol{{margin:0;padding-left:20px}} li{{margin:4px 0}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}
td{{padding:8px 6px;border-bottom:1px solid #222b40}} td:first-child{{font-weight:600;width:90px}}
tr.techo td:first-child{{color:#f0616d}} tr.piso td:first-child{{color:#2bb673}}
tr.flip td:first-child{{color:#b07cf2}} tr.pin td:first-child{{color:#f2c94c}}
tr.precio td{{background:#22304d;font-weight:700}}
.barra{{display:inline-block;width:110px;height:8px;background:#222b40;border-radius:4px;vertical-align:middle;margin-right:6px}}
.barra span{{display:block;height:100%;border-radius:4px;background:#5b8def}}
tr.techo .barra span{{background:#f0616d}} tr.piso .barra span{{background:#2bb673}}
small{{color:#8a93a6}} th{{text-align:left;color:#8a93a6;font-weight:500;font-size:12px;padding:6px}}
code{{background:#0f1420;padding:6px 10px;border-radius:6px;font-size:16px;user-select:all}}
.nota{{color:#8a93a6;font-size:12px;margin-top:18px}}
@media (max-width:640px){{.wrap{{padding:14px}}.cards{{grid-template-columns:repeat(2,1fr)}}.card .v{{font-size:19px}}.barra{{width:44px}}small{{display:none}}td,th{{padding:7px 3px;font-size:12px}}td:first-child{{width:auto}}td:nth-child(4),th:nth-child(4){{display:none}}.hist{{display:none}}code{{font-size:13px}}}}
</style></head><body><div class="wrap">
<h1>Panel GEX · SPX</h1>
<div class="sub">Calculado el {ahora.astimezone(MADRID).strftime('%d/%m/%Y a las %H:%M')} · datos de Yahoo Finance (~15 min de retraso) · se actualiza sola cada 10 min durante la sesión (15:15–22:15)</div>
{html_tipo}
{html0}
{f'<div class="box" style="border:1px solid #2f3b57"><h2>Sesgo del día (PCR + GEX 0DTE)</h2><div style="font-size:17px">{combo[0]} <b>{combo[1]}</b>: {combo[2]}</div><small>Es contexto, no una señal de entrada. Compruébalo con el precio.</small></div>' if combo else ''}
<h2 style="font-size:15px;color:#aeb6c7;margin:26px 0 0">Niveles de fondo (45 días) · contexto de la semana</h2>
<div class="cards">
<div class="card"><div class="t">Precio SPX</div><div class="v">{n(spot)}</div></div>
<div class="card"><div class="t">Call wall · techo</div><div class="v" style="color:#f0616d">{n(r['call_wall'], 0)}</div></div>
<div class="card"><div class="t">Put wall · piso</div><div class="v" style="color:#2bb673">{n(r['put_wall'], 0)}</div></div>
<div class="card"><div class="t">Gamma flip</div><div class="v" style="color:#b07cf2">{n(r['flip'] or 0)}</div></div>
<div class="card"><div class="t">Net GEX</div><div class="v">{r['net']/1e9:+.1f} B</div><span class="reg">{'Positivo · rango' if positivo else 'Negativo · tendencia'}</span></div>
<div class="card"><div class="t">PCR volumen (venc. cercano)</div><div class="v">{fpcr(r['pcr_0dte'])}</div>{tpcr(r['pcr_0dte'])}</div>
<div class="card"><div class="t">PCR interés abierto</div><div class="v">{fpcr(r['pcr_oi'])}</div>{tpcr(r['pcr_oi'])}</div>
<div class="card"><div class="t">Volatilidad (VIX)</div><div class="v">{iv*100:.1f} %</div><small>±{n(r['mov'],0)} pts en la sesión</small></div>
</div>
<div class="box"><h2>Lectura rápida (45 días)</h2><ol>{''.join(f'<li>{l}</li>' for l in lectura)}</ol></div>
<div class="box"><h2>Niveles de fondo (45 días) · escalera</h2><table>
<tr><th>Nivel</th><th>Qué es</th><th>Fuerza</th><th>Distancia</th><th>Prob. de toque*</th></tr>{html_filas}</table></div>
<div class="box"><h2>Para TradingView · niveles de fondo (45 días)</h2><code>{linea}</code> <small>&nbsp;mantén pulsado para copiar</small></div>
<div class="box hist"><h2>Historial (últimos días)</h2><table>
<tr><th>Fecha</th><th>Hora</th><th>Precio</th><th>Call wall</th><th>Put wall</th><th>Flip</th><th>Net GEX (B)</th><th>Lado</th><th>PCR venc.</th><th>PCR OI</th></tr>{html_hist}</table></div>
<div class="nota">* Probabilidad aproximada de que el precio toque el nivel en la próxima sesión, calculada con la volatilidad implícita. 📌 = posible pin del cierre.
Son estimaciones: los muros son zonas probables, no paredes. Fuerza = tamaño relativo del nivel frente al más fuerte de su lado (100).</div>
</div></body></html>"""
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(pagina)



def avisar(titulo, texto, prioridad="default", tags="chart_with_upwards_trend"):
    """Envía un aviso al móvil a través de ntfy.sh (gratis, sin cuenta)."""
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{NTFY_TOPIC}", data=texto.encode("utf-8"),
                                     headers={"Title": titulo, "Priority": prioridad, "Tags": tags})
        urllib.request.urlopen(req, timeout=10)
        print("Aviso enviado:", titulo)
    except Exception as e:
        print("No se pudo enviar el aviso:", e)


def fmt(x):
    return "—" if x is None else f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def main():
    ahora = datetime.now(timezone.utc)
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
    os.makedirs(base, exist_ok=True)
    spot, ops = descargar(45, ahora)
    if not ops or spot <= 0:
        sys.exit("No hay opciones válidas en los datos.")
    r = calcular(spot, ops)
    flip = r["flip"] or 0

    # Historial: una fila por día (la última actualización del día)
    hist = os.path.join(base, "historial.csv")
    cab = ["fecha", "hora", "precio", "call_wall", "put_wall", "gamma_flip", "net_gex_B", "lado_flip", "pcr_0dte", "pcr_oi"]
    filas = []
    if os.path.exists(hist):
        with open(hist, newline="") as f:
            filas = list(csv.reader(f, delimiter=";"))[1:]
    local = ahora.astimezone(MADRID)
    hoy = local.strftime("%Y-%m-%d")
    filas = [f for f in filas if f and f[0] != hoy]
    filas.append([hoy, local.strftime("%H:%M"), f"{spot:.2f}", f"{r['call_wall']:.2f}", f"{r['put_wall']:.2f}",
                  f"{flip:.2f}", f"{r['net']/1e9:.2f}", "encima" if r["flip"] and spot > r["flip"] else "debajo",
                  f"{r['pcr_0dte']:.2f}" if r["pcr_0dte"] is not None else "", f"{r['pcr_oi']:.2f}" if r["pcr_oi"] is not None else ""])
    with open(hist, "w", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(cab)
        w.writerows(filas)

    r0 = None
    if len(OPS_0) >= 10:
        try:
            r0 = calcular(spot, OPS_0)
        except Exception as e:
            print("0DTE no disponible:", e)
    evol = []
    h0 = os.path.join(base, "historial_0dte.csv")
    cab0 = ["fecha", "hora", "precio", "call_wall_0dte", "put_wall_0dte", "flip_0dte",
            "dex_flip_0dte", "charm_flip_0dte", "net_gex_0dte_B", "lado_flip", "pcr_0dte"]
    filas0 = []
    if os.path.exists(h0):
        with open(h0, newline="") as f:
            filas0 = list(csv.reader(f, delimiter=";"))[1:]
    # Solo durante la sesión de Nueva York (15:35–22:00 Madrid) y con el vencimiento del mismo día:
    # a partir de las 22:00 el «0DTE» pasa a ser el de mañana y no debe mezclarse ni avisar.
    en_sesion = (local.weekday() < 5 and "15:35" <= local.strftime("%H:%M") < "22:00"
                 and FECHA_0 == hoy)
    if r0 and en_sesion:
        previas = [f for f in filas0 if f and f[0] == hoy]
        linea0 = (f"{r0['call_wall']:.2f},{r0['put_wall']:.2f},{(r0['flip'] or 0):.2f},"
                  f"{(r0['dex_flip'] or 0):.2f},{(r0['charm_flip'] or 0):.2f}")
        signo = "positivo (rango)" if r0["net"] > 0 else "negativo (tendencia)"
        cw, pw = r0["call_wall"], r0["put_wall"]
        if not previas:
            ic, tit, det = tipo_dia(r, r0, spot, r["pcr_0dte"])
            avisar("GEX 0DTE: niveles de hoy",
                   f"{tit}\nCall wall {cw:.0f} · Put wall {pw:.0f} · Flip {(r0['flip'] or 0):.1f}\n"
                   f"GEX {signo}\nCFD (+7): CW {cw+7:.0f} · PW {pw+7:.0f}\n\nLinea TradingView:\n{linea0}")
        else:
            u = previas[-1]
            cambios = []
            if abs(float(u[3]) - cw) > 0.01:
                cambios.append(f"Call wall {float(u[3]):.0f} -> {cw:.0f}")
            if abs(float(u[4]) - pw) > 0.01:
                cambios.append(f"Put wall {float(u[4]):.0f} -> {pw:.0f}")
            giro = (float(u[8]) > 0) != (r0["net"] > 0)
            if giro:
                cambios.append(f"GEX ahora {signo}")
            if cambios:
                _, tit2, _ = tipo_dia(r, r0, spot, r["pcr_0dte"])
                avisar("GEX 0DTE: " + ("cambio de signo" if giro else "muro nuevo"),
                       (f"{tit2}\n" if giro else "") + " · ".join(cambios) + f"\nPrecio SPX {spot:.1f} (CFD ~{spot+7:.0f})"
                       f"\n\nLinea TradingView:\n{linea0}",
                       prioridad="high" if giro else "default",
                       tags="rotating_light" if giro else "bricks")
        filas0.append([hoy, local.strftime("%H:%M"), f"{spot:.2f}", f"{r0['call_wall']:.2f}",
                       f"{r0['put_wall']:.2f}", f"{(r0['flip'] or 0):.2f}", f"{(r0['dex_flip'] or 0):.2f}",
                       f"{(r0['charm_flip'] or 0):.2f}", f"{r0['net']/1e9:.2f}",
                       "encima" if r0["flip"] and spot > r0["flip"] else "debajo",
                       f"{r['pcr_0dte']:.2f}" if r["pcr_0dte"] is not None else ""])
        with open(h0, "w", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(cab0)
            w.writerows(filas0)
    evol = [f for f in filas0 if f and f[0] == hoy]
    generar_panel(r, ahora, os.path.join(base, "index.html"), filas, r0, FECHA_0, evol)
    if r0:
        print(f"0DTE {FECHA_0}: CW {r0['call_wall']} PW {r0['put_wall']} flip {(r0['flip'] or 0):.2f} "
              f"dex {(r0['dex_flip'] or 0):.2f} net {r0['net']/1e6:+.0f}M")
    print(f"OK {local:%d/%m %H:%M} precio {spot:.2f} CW {r['call_wall']} PW {r['put_wall']} flip {flip:.2f} net {r['net']/1e9:+.2f}B")


if __name__ == "__main__":
    main()
