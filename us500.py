# -*- coding: utf-8 -*-
"""
ROBOT TELEGRAM S&P 500 - OPR US500 V7.1 (alertes, aucun ordre)

Il suit EXACTEMENT les regles du robot MT5 OPR_US500_V7.1 et te raconte sa journee :
  1. 15h00 (Paris) : preparation (contexte Asie / Londres / minuit, filtres, biais du jour)
  2. 15h45 : la boite (1re bougie M15 de New York) et ce que le robot attend
  3. le signal : trade pris (entree, stop, risque, pourquoi) ou cassure ignoree (raison)
  4. pendant le trade : +2R, fausse cassure, stop touche
  5. 21h45 : le bilan
Les jours sans trade : un seul message court.

Donnees gratuites, sans cle : Yahoo Finance
  - indice S&P 500 (^GSPC) : boite, cassure, stop, suivi du trade, zone de valeur
  - contrat futures (ES=F, 24h/24) : Asie, Londres, ouverture de minuit, RSI H1, EMA 200 H1,
    mouvement moyen d'un jour
Les prix peuvent differer de quelques points de l'US500 de MetaTrader.

Cles : TELEGRAM_TOKEN et TELEGRAM_CHAT_ID viennent des secrets GitHub (jamais dans ce fichier).
"""
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

import requests

LABEL = "V1.0"
NY = ZoneInfo("America/New_York")
PARIS = ZoneInfo("Europe/Paris")
STATE_FILE = "us500_state.json"
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

OPEN_MIN = 9 * 60 + 30
BOX_MIN = 15
LAST_SIG = 12 * 60
EXIT_MIN = 15 * 60 + 45
CLOSE_MIN = 16 * 60
STOP_PCT = 0.50
MIN_BOX_ATR, MAX_BOX_ATR = 0.10, 0.35
RSI_N, RSI_LO, RSI_HI = 14, 51.0, 62.0
EMA_N, EMA_MAX_AGAINST = 200, 0.45
BRAIN_MULT = {0: 0.0, 1: 1.0, 2: 1.25, 3: 1.5}
VOL_FAST, VOL_SLOW, VOL_RATIO, VOL_MULT = 5, 50, 1.2, 1.5
VA_PCT, VA_STEP = 0.60, 1.0
RISK_PCT = 0.25
NO_WEDNESDAY = True


def mins(t):
    return t.hour * 60 + t.minute


def sday(t):
    """Jour 'serveur' : commence a 17h00 New York la veille."""
    return (t + dt.timedelta(hours=7)).date()


def value_area(m15c, day):
    prev = sorted({b["t"].date() for b in m15c if b["t"].date() < day
                   and OPEN_MIN <= mins(b["t"]) < CLOSE_MIN})
    if not prev:
        return None
    d0 = prev[-1]
    bars = [b for b in m15c if b["t"].date() == d0 and OPEN_MIN <= mins(b["t"]) < CLOSE_MIN]
    if len(bars) < 9:
        return None
    import math
    lo = math.floor(min(b["l"] for b in bars) / VA_STEP) * VA_STEP
    hi = math.ceil(max(b["h"] for b in bars) / VA_STEP) * VA_STEP
    nb = int(round((hi - lo) / VA_STEP)) + 1
    if nb < 2 or nb > 20000:
        return None
    vol = [0.0] * nb
    tot = 0.0
    novol = all((b.get("v") or 0) <= 0 for b in bars)
    for b in bars:
        v = 1.0 if novol else float(b.get("v") or 0)
        a = max(0, min(nb - 1, int((b["l"] - lo) / VA_STEP)))
        c = max(0, min(nb - 1, int((b["h"] - lo) / VA_STEP)))
        for k in range(a, c + 1):
            vol[k] += v / (c - a + 1)
        tot += v
    poc = max(range(nb), key=lambda k: vol[k])
    a = c = poc
    acc = vol[poc]
    while acc < VA_PCT * tot:
        up = vol[c + 1] if c + 1 < nb else -1
        dn = vol[a - 1] if a > 0 else -1
        if up < 0 and dn < 0:
            break
        if up >= dn:
            c += 1; acc += up
        else:
            a -= 1; acc += dn
    return lo + a * VA_STEP, lo + c * VA_STEP, d0


def day_ranges(d1f, day, n):
    past = [b for b in d1f if b["t"].date() < day]
    return [b["h"] - b["l"] for b in past[-n:]][::-1]   # le plus recent d'abord


def day_atr(d1f, day):
    r = day_ranges(d1f, day, 14)
    return sum(r) / len(r) if r else 0.0


def vol_boost(d1f, day):
    r = day_ranges(d1f, day, VOL_SLOW)
    if len(r) < VOL_SLOW:
        return 1.0, 0.0
    f = sum(r[:VOL_FAST]) / VOL_FAST
    s = sum(r) / VOL_SLOW
    ratio = f / s if s > 0 else 0
    return (VOL_MULT if ratio > VOL_RATIO else 1.0), ratio


def ema_rsi_upto(h1f, t_end):
    """EMA 200 et RSI 14 (Wilder) sur les bougies H1 qui commencent avant t_end."""
    cl = [b["c"] for b in h1f if b["t"] < t_end]
    if len(cl) < RSI_N + 2:
        return None, None, None
    k = 2.0 / (EMA_N + 1)
    e = cl[0]
    for x in cl[1:]:
        e = x * k + e * (1 - k)
    g = l = 0.0
    for i in range(1, RSI_N + 1):
        d = cl[i] - cl[i - 1]
        g += max(d, 0); l += max(-d, 0)
    g /= RSI_N; l /= RSI_N
    for i in range(RSI_N + 1, len(cl)):
        d = cl[i] - cl[i - 1]
        g = (g * (RSI_N - 1) + max(d, 0)) / RSI_N
        l = (l * (RSI_N - 1) + max(-d, 0)) / RSI_N
    rsi = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return e, rsi, cl[-1]


def brain(m15f, side, ref_t, price):
    """Note 0-3. Sessions en heure NY : Asie 18h00-02h00, Londres 02h00-08h30, minuit = 00h00."""
    sd = sday(ref_t)
    bars = [b for b in m15f if sday(b["t"]) == sd and b["t"] <= ref_t]
    asia = [b for b in bars if (mins(b["t"]) >= 18 * 60) or (mins(b["t"]) < 2 * 60)]
    lon = [b for b in bars if 2 * 60 <= mins(b["t"]) < 8 * 60 + 30]
    mo = [b for b in bars if mins(b["t"]) == 0]
    d = {"asia": None, "lon": None, "mo": None, "pts": []}
    sc = 0
    if lon:
        lO, lC = lon[0]["o"], lon[-1]["c"]
        d["lon"] = (lO, lC, max(b["h"] for b in lon), min(b["l"] for b in lon))
        if side * (lC - lO) > 0:
            sc += 1; d["pts"].append("lon_dir")
    if asia and lon:
        aH, aL = max(b["h"] for b in asia), min(b["l"] for b in asia)
        lH, lL = d["lon"][2], d["lon"][3]
        d["asia"] = (aH, aL)
        same = lH > aH if side == 1 else lL < aL
        opp = lL < aL if side == 1 else lH > aH
        if same and not opp:
            sc += 1; d["pts"].append("asia_liq")
    if mo:
        d["mo"] = mo[0]["o"]
        if side * (price - mo[0]["o"]) > 0:
            sc += 1; d["pts"].append("midnight")
    return sc, d


def run_day(day, m15c, m15f, h1f, d1f, now=None):
    """Rejoue la journee 'day' (date NY) sur les bougies fermees avant 'now'.
    Renvoie un dict avec toutes les etapes (pour fabriquer les messages)."""
    R = {"day": day, "steps": [], "box": None, "trade": None, "status": "attente"}
    if now is None:
        now = dt.datetime.combine(day, dt.time(23, 59))
    closed = lambda b: b["t"] + dt.timedelta(minutes=15) <= now
    cb = [b for b in m15c if b["t"].date() == day and closed(b)]
    fb = [b for b in m15f if closed(b)]
    if day.weekday() >= 5:
        R["status"] = "weekend"; return R
    if NO_WEDNESDAY and day.weekday() == 2:
        R["status"] = "mercredi"; return R
    R["atr"] = day_atr(d1f, day)
    R["vm"], R["vratio"] = vol_boost(d1f, day)
    R["va"] = value_area(m15c, day)
    boxb = [b for b in cb if OPEN_MIN <= mins(b["t"]) < OPEN_MIN + BOX_MIN]
    if len(boxb) < BOX_MIN // 15:
        if now.time() >= dt.time(10, 30) and not cb:
            R["status"] = "ferme"
        return R
    hi, lo = max(b["h"] for b in boxb), min(b["l"] for b in boxb)
    op = boxb[0]["o"]
    sz = hi - lo
    R["box"] = {"hi": hi, "lo": lo, "sz": sz, "op": op, "t": boxb[-1]["t"] + dt.timedelta(minutes=15)}
    atr = R["atr"]
    if sz <= 0 or (atr > 0 and (sz < MIN_BOX_ATR * atr or sz > MAX_BOX_ATR * atr)):
        R["status"] = "boite_taille"; return R
    va = R["va"]
    if va is None:
        R["status"] = "pas_va"; return R
    if va[0] <= op <= va[1]:
        R["status"] = "dans_va"; return R
    R["status"] = "boite_ok"
    # signal
    for b in cb:
        m = mins(b["t"])
        if m < OPEN_MIN + BOX_MIN:
            continue
        if m > LAST_SIG:
            R["status"] = "pas_cassure"; return R
        side = 1 if b["c"] > hi else (-1 if b["c"] < lo else 0)
        if side == 0:
            continue
        t1 = b["t"]; c1 = b["c"]
        sig = {"t": t1, "side": side, "c": c1}
        R["sig"] = sig
        hstart = t1.replace(minute=0)
        e, rsi, hc = ema_rsi_upto(h1f, hstart)
        sig["rsi"], sig["ema"] = rsi, e
        fut = [x for x in fb if x["t"] == t1]
        fprice = fut[0]["c"] if fut else None
        if rsi is not None:
            r = rsi if side == 1 else 100 - rsi
            if RSI_LO <= r <= RSI_HI:
                R["status"] = "refus_rsi"; return R
        if e is not None and atr > 0 and fprice is not None:
            rel = side * (fprice - e) / atr
            sig["ema_rel"] = rel
            if rel < -EMA_MAX_AGAINST:
                R["status"] = "refus_ema"; return R
        sc, bd = brain(fb, side, t1, fprice if fprice is not None else c1)
        sig["score"], sig["brain"] = sc, bd
        mult = BRAIN_MULT[sc]
        if mult <= 0:
            R["status"] = "refus_note"; return R
        mult *= R["vm"]
        dist = ((c1 - lo) if side == 1 else (hi - c1)) * STOP_PCT
        if dist <= 0:
            R["status"] = "refus_stop"; return R
        sl = c1 - side * dist
        T = {"side": side, "entry": c1, "sl": sl, "dist": dist, "t_in": t1 + dt.timedelta(minutes=15),
             "mult": mult, "risk": RISK_PCT * mult, "mfe": 0.0, "mfe_t": None, "r2": None, "open": True}
        R["trade"] = T; R["status"] = "en_cours"
        for x in cb:
            if x["t"] < T["t_in"]:
                continue
            if mins(x["t"]) >= EXIT_MIN:
                break
            adv = (x["l"] if side == 1 else x["h"])
            fav = (x["h"] if side == 1 else x["l"])
            if side * (adv - sl) <= 0:
                T.update(exit=sl, why="stop", t_out=x["t"]); break
            fr = side * (fav - c1) / dist
            if fr > T["mfe"]:
                T["mfe"], T["mfe_t"] = fr, x["t"]
            if T["r2"] is None and fr >= 2:
                T["r2"] = (x["t"] + dt.timedelta(minutes=15), c1 + side * 2 * dist)
            if (side == 1 and x["c"] < hi) or (side == -1 and x["c"] > lo):
                T.update(exit=x["c"], why="fausse", t_out=x["t"] + dt.timedelta(minutes=15)); break
            if mins(x["t"]) == EXIT_MIN - 15:
                T.update(exit=x["c"], why="soir", t_out=x["t"] + dt.timedelta(minutes=15)); break
        if "exit" not in T and now.time() >= dt.time(15, 45):
            last = [x for x in cb if x["t"] >= T["t_in"]]
            if last:   # journee courte (jour ferie a moitie) : sortie a la derniere bougie
                T.update(exit=last[-1]["c"], why="soir", t_out=last[-1]["t"] + dt.timedelta(minutes=15))
        if "exit" in T:
            T["open"] = False
            T["R"] = side * (T["exit"] - c1) / dist
            R["status"] = "fini"
        return R
    if now.time() > dt.time(12, 15):
        R["status"] = "pas_cassure"
    return R


# ====================================================
# DONNEES (Yahoo Finance, gratuit)
# ====================================================
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


def yahoo(symbol, interval, rng):
    last = None
    for host in ("query1", "query2"):
        try:
            r = requests.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                             params={"interval": interval, "range": rng, "includePrePost": "false"},
                             headers=UA, timeout=30)
            j = r.json()["chart"]["result"][0]
            q = j["indicators"]["quote"][0]
            out = []
            for i, ts in enumerate(j.get("timestamp") or []):
                o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                if None in (o, h, l, c):
                    continue
                t = dt.datetime.fromtimestamp(ts, NY).replace(tzinfo=None)
                out.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": (q.get("volume") or [0] * (i + 1))[i] or 0})
            if out:
                return out
            last = "aucune bougie"
        except Exception as ex:
            last = ex
    raise RuntimeError(f"Yahoo {symbol} {interval} : {last}")


def aligned(bars, step):
    return [b for b in bars if b["t"].minute % step == 0 and b["t"].second == 0]


def daily(bars):
    out = []
    for b in bars:
        t = b["t"]
        d = t.date() + dt.timedelta(days=1) if t.hour >= 17 else t.date()
        out.append(dict(b, t=dt.datetime.combine(d, dt.time(0, 0))))
    return out


def load_data():
    m15c = aligned(yahoo("%5EGSPC", "15m", "5d"), 15)
    m15f = aligned(yahoo("ES%3DF", "15m", "5d"), 15)
    h1f = aligned(yahoo("ES%3DF", "60m", "60d"), 60)
    d1f = daily(yahoo("ES%3DF", "1d", "6mo"))
    return m15c, m15f, h1f, d1f


# ====================================================
# TELEGRAM
# ====================================================
def send(text, silent=False):
    if not TG_TOKEN or not TG_CHAT:
        print("----- MESSAGE" + (" (silencieux)" if silent else "") + " -----\n" + text + "\n")
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text[:4096], "parse_mode": "HTML",
                                "disable_web_page_preview": True, "disable_notification": silent},
                          timeout=40)
        if r.status_code != 200:
            print("Erreur Telegram :", r.status_code, r.text[:200])
        return r.status_code == 200
    except Exception as ex:
        print("Telegram injoignable :", ex)
        return False


# ====================================================
# MISE EN FORME
# ====================================================
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
SENS = {1: "ACHAT", -1: "VENTE"}
FL = {1: "🔺", -1: "🔻"}


def f1(x):
    return f"{x:,.1f}".replace(",", " ").replace(".", ",")


def f0(x):
    return f"{x:,.0f}".replace(",", " ")


def fr(x, d=2):
    return f"{x:.{d}f}".replace(".", ",").replace("-", "−")


def sR(x):
    return ("+" if x >= 0 else "−") + fr(abs(x), 1) + "R"


def hp(t_ny):
    """heure de Paris d'une heure de New York (naive)"""
    return t_ny.replace(tzinfo=NY).astimezone(PARIS).strftime("%Hh%M")


def ny_at(day, h, m):
    return dt.datetime.combine(day, dt.time(h, m))


def title(day):
    return f"🇺🇸 <b>S&amp;P 500</b> · {JOURS[day.weekday()]} {day.strftime('%d/%m')}"


def stars(n):
    return "⭐" * n


# ====================================================
# MESSAGES
# ====================================================
def basis_of(m15c, m15f):
    """ecart futures - indice sur la derniere bougie commune (pour traduire les niveaux)"""
    fc = {b["t"]: b["c"] for b in m15f}
    for b in reversed(m15c):
        if b["t"] in fc:
            return fc[b["t"]] - b["c"]
    return 0.0


def prep_text(day, now, m15c, m15f, h1f, d1f):
    L = [title(day) + " · <b>PRÉPARATION</b>", ""]
    if day.weekday() == 2 and NO_WEDNESDAY:
        L += ["⛔ <b>Mercredi : pas de trade.</b>",
              "Le robot ne trade jamais le mercredi (jour de la Fed, perdant chaque année 2022-2026)."]
        return "\n".join(L)
    fb = [b for b in m15f if b["t"] + dt.timedelta(minutes=15) <= now]
    bas = basis_of(m15c, fb)
    price = fb[-1]["c"] if fb else None
    L += ["🎯 <b>Ce que le robot cherche aujourd'hui</b>",
          f"La 1re bougie M15 de New York ({hp(ny_at(day, 9, 30))}-{hp(ny_at(day, 9, 45))}) forme une « boîte ».",
          "Si une bougie M15 clôture au-dessus → achat.",
          "En dessous → vente. Un seul trade par jour.", ""]
    s_b, d_b = brain(fb, 1, now, price) if price else (0, {})
    s_s, d_s = brain(fb, -1, now, price) if price else (0, {})
    L.append("🧠 <b>Contexte de la journée</b>")
    d = d_b or {}
    if d.get("asia"):
        aH, aL = d["asia"]
        L.append(f"• Asie (0h-8h) : {f0(aL - bas)} – {f0(aH - bas)}")
    if d.get("lon"):
        lO, lC, lH, lL = d["lon"]
        sens = "haussière" if lC > lO else "baissière"
        took = []
        if d.get("asia"):
            if lH > d["asia"][0]: took.append("le haut")
            if lL < d["asia"][1]: took.append("le bas")
        prise = (", a pris " + " et ".join(took) + " de l'Asie") if took else ", n'a pris ni le haut ni le bas de l'Asie"
        L.append(f"• Londres (8h-14h30) : {sens}{prise}")
    if d.get("mo") is not None and price:
        cote = "au-dessus de" if price > d["mo"] else "sous"
        L.append(f"• Prix {cote} l'ouverture de minuit ({f0(d['mo'] - bas)})")
    L.append(f"→ Note achat {s_b}/3 {stars(s_b)} · Note vente {s_s}/3 {stars(s_s)}")
    L.append("")
    L.append("📊 <b>Filtres</b>")
    L.append("• Mercredi ? non ✅")
    va = value_area(m15c, day)
    if va:
        L.append(f"• Zone de valeur d'hier : {f0(va[0])} – {f0(va[1])} (l'ouverture de 15h30 doit être en dehors)")
    e, rsi, _ = ema_rsi_upto(h1f, now.replace(minute=0, second=0, microsecond=0))
    if rsi is not None:
        tb = "achat dans la zone tiède ❌" if RSI_LO <= rsi <= RSI_HI else "achat OK ✅"
        ts = "vente dans la zone tiède ❌" if RSI_LO <= 100 - rsi <= RSI_HI else "vente OK ✅"
        L.append(f"• RSI H1 = {f0(rsi)} → {tb} · {ts}")
    atr = day_atr(d1f, day)
    if e is not None and price and atr > 0:
        rel = (price - e) / atr
        if rel < -EMA_MAX_AGAINST:
            L.append("• Moyenne 200 H1 : prix trop loin dessous → achat interdit ❌")
        elif rel > EMA_MAX_AGAINST:
            L.append("• Moyenne 200 H1 : prix trop loin dessus → vente interdite ❌")
        else:
            L.append("• Moyenne 200 H1 : OK dans les 2 sens ✅")
    vm, vr = vol_boost(d1f, day)
    if vm > 1:
        L.append(f"• Marché agité ({fr(vr, 1)}× la normale) → mise ×{fr(VOL_MULT, 1)} ✅")
    L.append("")
    ban_b = ban_s = False
    if e is not None and price and atr > 0:
        ban_b, ban_s = rel < -EMA_MAX_AGAINST, rel > EMA_MAX_AGAINST
    ok_b, ok_s = s_b > 0 and not ban_b, s_s > 0 and not ban_s
    if ok_b and not ok_s:
        L.append("👉 Biais du jour : <b>ACHAT</b> seulement")
    elif ok_s and not ok_b:
        L.append("👉 Biais du jour : <b>VENTE</b> seulement")
    elif ok_b and ok_s:
        L.append("👉 Biais du jour : les 2 sens possibles")
    else:
        L.append("👉 Aucun sens favorable pour l'instant : trade peu probable")
    L.append("<i>Le RSI et les notes sont recalculés au moment de la cassure.</i>")
    return "\n".join(L)


NO_TRADE = {
    "boite_taille": "boîte {why}",
    "dans_va": "l'ouverture ({op}) est DANS la zone de valeur d'hier ({va0} – {va1})",
    "pas_va": "zone de valeur d'hier introuvable",
}


def box_text(R):
    b = R["box"]
    day = R["day"]
    L = [title(day) + " · <b>BOÎTE POSÉE</b> 📦", "",
         f"Haut {f1(b['hi'])} · Bas {f1(b['lo'])} · Taille {f1(b['sz'])} pts"]
    atr = R["atr"]
    k = b["sz"] / atr if atr > 0 else 0
    st = R["status"]
    if st == "boite_taille":
        why = "trop petite" if k < MIN_BOX_ATR else "trop grande"
        L += [f"Boîte {why} ({fr(k)} × le mouvement moyen d'un jour, il faut 0,10 à 0,35) ❌", "",
              "⛔ <b>Pas de trade aujourd'hui.</b>"]
        return "\n".join(L)
    L.append(f"Taille normale ({fr(k)} × le mouvement moyen d'un jour) ✅")
    va = R["va"]
    if st == "pas_va" or va is None:
        L += ["Zone de valeur d'hier introuvable ❌", "", "⛔ <b>Pas de trade aujourd'hui.</b>"]
        return "\n".join(L)
    if st == "dans_va":
        L += [f"Ouverture {f1(b['op'])} DANS la zone de valeur d'hier ({f0(va[0])} – {f0(va[1])}) ❌",
              "→ Le marché reste dans la zone d'hier : les cassures marchent mal.", "",
              "⛔ <b>Pas de trade aujourd'hui.</b>"]
        return "\n".join(L)
    L.append(f"Ouverture {f1(b['op'])} hors de la zone de valeur d'hier ({f0(va[0])} – {f0(va[1])}) ✅")
    L += ["", f"⏳ Le robot attend jusqu'à {hp(ny_at(day, 12, 15))} :"]
    up_sl = b["hi"] - (b["hi"] - b["lo"]) * STOP_PCT
    L.append(f"🔺 ACHAT si une bougie M15 clôture au-dessus de {f1(b['hi'])}")
    L.append(f"🔻 VENTE si une bougie M15 clôture sous {f1(b['lo'])}")
    L.append(f"Stop prévu ≈ milieu de la boîte ({f1(up_sl)}), à mi-chemin entre l'entrée et l'autre côté")
    pn = R.get("prenotes")
    if pn:
        L.append(f"Notes actuelles : achat {pn[0]}/3 · vente {pn[1]}/3 (0 = sens interdit)")
    return "\n".join(L)


BRAIN_TXT = {"lon_dir": {1: "Londres haussière", -1: "Londres baissière"},
             "asia_liq": {1: "Londres a pris le haut de l'Asie", -1: "Londres a pris le bas de l'Asie"},
             "midnight": {1: "prix au-dessus de l'ouverture de minuit", -1: "prix sous l'ouverture de minuit"}}


def sig_text(R):
    s = R["sig"]
    side = s["side"]
    day = R["day"]
    b = R["box"]
    t_close = hp(s["t"] + dt.timedelta(minutes=15))
    st = R["status"]
    where = "au-dessus de la boîte" if side == 1 else "sous la boîte"
    if st.startswith("refus"):
        L = [title(day) + " · <b>CASSURE IGNORÉE</b> ⛔", "",
             f"Clôture {where} à {t_close} ({f1(s['c'])}), mais :"]
        if st == "refus_rsi":
            r = s["rsi"] if side == 1 else 100 - s["rsi"]
            zt = f"{f0(RSI_LO)}-{f0(RSI_HI)}" if side == 1 else f"{f0(100 - RSI_HI)}-{f0(100 - RSI_LO)}"
            L.append(f"RSI H1 = {f0(s['rsi'])} : zone tiède pour un{'' if side == 1 else 'e'} {SENS[side].lower()} ({zt})")
            L.append("→ ni élan franc, ni excès : ces cassures perdent en backtest.")
        elif st == "refus_ema":
            L.append("le prix est trop loin du mauvais côté de la moyenne 200 H1")
            L.append("→ cassure contre la tendance de fond.")
        elif st == "refus_note":
            L.append("note 0/3 : ni Londres, ni la liquidité de l'Asie, ni l'ouverture de minuit ne vont dans ce sens.")
        else:
            L.append("stop impossible à calculer.")
        L += ["", "Le robot ne prend pas ce trade. Fini pour aujourd'hui (1 seule cassure par jour)."]
        return "\n".join(L), False
    T = R["trade"]
    L = [f"{FL[side]} {title(day)} · <b>TRADE PRIS : {SENS[side]}</b>", "",
         f"Entrée : <b>{f1(T['entry'])}</b> (clôture M15 de {t_close} {where})",
         f"Stop : <b>{f1(T['sl'])}</b> ({'+' if side == -1 else '−'}{f1(T['dist'])} pts)",
         f"Objectif : pas d'objectif fixe → sortie à {hp(ny_at(day, 15, 45))}",
         f"Risque : {fr(RISK_PCT)} % × {fr(T['mult'])} = <b>{fr(T['risk'])} % du capital</b>", "",
         "✅ <b>Pourquoi</b>",
         f"• Cassure de la boîte par le {'haut' if side == 1 else 'bas'}"]
    for k in s["brain"]["pts"]:
        L.append("• " + BRAIN_TXT[k][side])
    L.append(f"• Note {s['score']}/3 {stars(s['score'])} → mise ×{fr(BRAIN_MULT[s['score']])}")
    if R["vm"] > 1:
        L.append(f"• Marché agité ({fr(R['vratio'], 1)}× la normale) → mise ×{fr(VOL_MULT, 1)}")
    L.append(f"• RSI H1 {f0(s['rsi'])} et moyenne 200 H1 : OK")
    L += ["", f"⚠️ Sortie anticipée si une bougie M15 reclôture dans la boîte ({'sous ' + f1(b['hi']) if side == 1 else 'au-dessus de ' + f1(b['lo'])})"]
    return "\n".join(L), True


def exit_text(R):
    T = R["trade"]; day = R["day"]
    if T["why"] == "stop":
        return f"🛑 <b>S&amp;P 500 · STOP TOUCHÉ</b> à {f1(T['exit'])} (bougie de {hp(T['t_out'])}) · <b>−1R</b> ({fr(-T['risk'])} %)"
    if T["why"] == "fausse":
        return (f"↩️ <b>S&amp;P 500 · FAUSSE CASSURE</b>\n"
                f"La bougie de {hp(T['t_out'] - dt.timedelta(minutes=15))} a reclôturé dans la boîte → sortie {f1(T['exit'])}\n"
                f"Résultat : <b>{sR(T['R'])}</b> ({fr(T['R'] * T['risk'])} % du capital)")
    return None


def bilan_text(R):
    day = R["day"]; T = R.get("trade")
    L = [f"🏁 <b>S&amp;P 500 · BILAN DU {day.strftime('%d/%m')}</b>"]
    if not T:
        return None
    why = {"stop": "stop", "fausse": "fausse cassure", "soir": f"sortie du soir {hp(ny_at(day, 15, 45))}"}[T["why"]]
    L.append(f"{SENS[T['side']].capitalize()} {f1(T['entry'])} → sortie {f1(T['exit'])} ({why}) · <b>{sR(T['R'])}</b>")
    L.append(f"Soit {'+' if T['R'] >= 0 else ''}{fr(T['R'] * T['risk'])} % du capital (risque {fr(T['risk'])} %)")
    if T["mfe_t"] is not None and T["mfe"] > 0.3:
        L.append(f"Plus haut gain atteint pendant le trade : {sR(T['mfe'])} vers {hp(T['mfe_t'] + dt.timedelta(minutes=15))}")
    return "\n".join(L)


def none_text(R):
    day = R["day"]
    return (f"💤 <b>S&amp;P 500 · {JOURS[day.weekday()]} {day.strftime('%d/%m')}</b>\n"
            f"Pas de trade aujourd'hui : aucune bougie M15 n'a clôturé hors de la boîte avant {hp(ny_at(day, 12, 15))}.")


# ====================================================
# PROGRAMME
# ====================================================
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


# jours feries de la Bourse de New York (pas de seance)
HOLIDAYS = {dt.date(*x) for x in [
    (2026, 12, 25), (2027, 1, 1), (2027, 1, 18), (2027, 2, 15), (2027, 3, 26), (2027, 5, 31),
    (2027, 6, 18), (2027, 7, 5), (2027, 9, 6), (2027, 11, 25), (2027, 12, 24),
    (2028, 1, 17), (2028, 2, 21), (2028, 4, 14), (2028, 5, 29), (2028, 6, 19), (2028, 7, 4),
    (2028, 9, 4), (2028, 11, 23), (2028, 12, 25)]}


def step(now, data, st):
    """Une passe : calcule la journee et envoie les messages pas encore envoyes."""
    m15c, m15f, h1f, d1f = data
    day = now.date()
    key = day.isoformat()
    if st.get("day") != key:
        hist = st.get("hist", [])
        st.clear(); st.update(day=key, sent=[], hist=hist)
    sent = st["sent"]

    def once(k, text, silent):
        if k in sent or not text:
            return
        if send(text, silent):
            sent.append(k)

    if day.weekday() >= 5 or day in HOLIDAYS or now.time() < dt.time(9, 0) or now.time() > dt.time(16, 30):
        return
    today_cash = [b for b in m15c if b["t"].date() == day]
    if not today_cash and now.time() >= dt.time(10, 0):
        return                                   # jour ferie a New York
    once("prep", prep_text(day, now, m15c, m15f, h1f, d1f), True)
    if day.weekday() == 2 and NO_WEDNESDAY:
        return
    R = run_day(day, m15c, m15f, h1f, d1f, now)
    if R["box"] is None:
        return
    if "box" not in sent:
        fb = [b for b in m15f if b["t"] + dt.timedelta(minutes=15) <= R["box"]["t"]]
        if fb:
            p = fb[-1]["c"]
            R["prenotes"] = (brain(fb, 1, R["box"]["t"], p)[0], brain(fb, -1, R["box"]["t"], p)[0])
    once("box", box_text(R), True)
    if R["status"] in ("boite_taille", "dans_va", "pas_va", "boite_ok", "attente"):
        return
    if R["status"] == "pas_cassure":
        once("none", none_text(R), True)
        return
    if "sig" in R:
        txt, loud = sig_text(R)
        once("sig", txt, not loud)
    T = R.get("trade")
    if not T:
        return
    if T["r2"] is not None and (T["open"] or T["t_out"] >= T["r2"][0]):
        once("r2", f"🟢 <b>S&amp;P 500 · +2R</b> atteint ({f1(T['r2'][1])} vers {hp(T['r2'][0])}) · "
                   f"sortie prévue {hp(ny_at(day, 15, 45))}", False)
    if not T["open"]:
        if "bilan" not in sent:
            st.setdefault("hist", []).append({"d": key, "s": T["side"], "R": round(T["R"], 2),
                                              "risk": round(T["risk"], 3), "why": T["why"]})
            st["hist"] = st["hist"][-60:]
        once("exit", exit_text(R), False)
        once("bilan", bilan_text(R), True)


# ====================================================
# FICHES POUR LES BOUTONS (lues par le veilleur Cloudflare)
# ====================================================
CACHE_FILE = "cache_us500.json"
AIDE = ("❓ S&P 500 (OPR US500) : comment il marche\n\n"
        "1. La 1re bougie M15 de New York (15h30-15h45) forme la boîte.\n"
        "2. Filtres : pas le mercredi, boîte de taille normale, ouverture hors de la zone de valeur d'hier.\n"
        "3. Une bougie M15 qui clôture hors de la boîte avant 18h15 = signal (un seul par jour).\n"
        "4. Le RSI H1 ne doit pas être dans la zone tiède, le prix pas trop loin du mauvais côté de la moyenne 200 H1.\n"
        "5. Le cerveau note le trade de 0 à 3 (Londres, liquidité de l'Asie, ouverture de minuit) : 0 = pas de trade, 3 = mise x1,5.\n"
        "6. Stop à mi-chemin vers l'autre côté de la boîte, pas d'objectif : sortie à 21h45, ou avant si une bougie reclôture dans la boîte.\n"
        "Risque de base 0,25 % par trade.")


def plain(x):
    return x.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "").replace("&amp;", "&")


def now_text(R, last, now):
    day = R["day"]
    h = f"📊 S&P 500 · {JOURS[day.weekday()]} {day.strftime('%d/%m')}" + (f" · prix {f1(last)}" if last else "") + "\n\n"
    st = R["status"]
    if day.weekday() >= 5 or day in HOLIDAYS:
        return h + "Bourse de New York fermée aujourd'hui."
    if st == "mercredi":
        return h + "Mercredi : le robot ne trade pas."
    if R.get("box") is None:
        return h + f"La boîte n'est pas encore posée (1re bougie M15 de New York, {hp(ny_at(day, 9, 30))}-{hp(ny_at(day, 9, 45))}). Touche 🧭 Plan pour la préparation."
    b = R["box"]
    box = f"Boîte {f1(b['lo'])} – {f1(b['hi'])}\n"
    if st in ("boite_taille", "dans_va", "pas_va"):
        return h + plain(box_text(R)).split("\n", 2)[2].strip()
    if st == "boite_ok":
        return h + box + f"J'attends une clôture M15 au-dessus de {f1(b['hi'])} (achat) ou sous {f1(b['lo'])} (vente), jusqu'à {hp(ny_at(day, 12, 15))}."
    if st == "pas_cassure":
        return h + box + "Pas de cassure avant la limite : pas de trade aujourd'hui."
    if st.startswith("refus"):
        return h + box + plain(sig_text(R)[0]).split("\n", 1)[1].strip()
    T = R.get("trade")
    if T and T["open"]:
        lat = T["side"] * (last - T["entry"]) / T["dist"] if last else 0
        return (h + box + f"{FL[T['side']]} Trade en cours : {SENS[T['side']]} à {f1(T['entry'])}\n"
                f"Stop {f1(T['sl'])} · sortie à {hp(ny_at(day, 15, 45))} · risque {fr(T['risk'])} %\n"
                f"En ce moment : {sR(lat)}")
    if T:
        return h + box + plain(bilan_text(R))
    return h + box


def table_text(st):
    H = st.get("hist", [])
    if not H:
        return "📋 S&P 500 · mes résultats\n\nPas encore de trade terminé depuis l'installation."
    w = sum(1 for x in H if x["R"] > 0)
    tot = sum(x["R"] for x in H)
    pct = sum(x["R"] * x["risk"] for x in H)
    L = ["📋 S&P 500 · mes résultats", "", f"Trades : {len(H)} · gagnants {w} · perdants {len(H) - w}",
         f"Total : {sR(tot)} (≈ {'+' if pct >= 0 else ''}{fr(pct, 1)} % du capital)", ""]
    for x in H[-10:][::-1]:
        d = dt.date.fromisoformat(x["d"])
        L.append(f"{d.strftime('%d/%m')} {'achat' if x['s'] == 1 else 'vente'} : {sR(x['R'])} ({x['why']})")
    return "\n".join(L)


def write_cache(now, data, st):
    m15c, m15f, h1f, d1f = data
    day = now.date()
    R = run_day(day, m15c, m15f, h1f, d1f, now)
    last = m15c[-1]["c"] if m15c and m15c[-1]["t"].date() == day else None
    plan = plain(prep_text(day, now, m15c, m15f, h1f, d1f)) if day.weekday() < 5 else "🧭 S&P 500 : marché fermé le week-end."
    if R.get("box"):
        plan += "\n\n" + plain(box_text(R))
    c = {"t": dt.datetime.now(dt.timezone.utc).isoformat(), "maintenant": now_text(R, last, now),
         "plan": "🧭 " + plan, "tableau": table_text(st), "aide": AIDE}
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


def replay_last_day(data):
    """Bouton 'Run workflow' : rejoue la derniere seance terminee pour verifier que tout marche."""
    global send
    m15c, m15f, h1f, d1f = data
    now = dt.datetime.now(NY).replace(tzinfo=None)
    days = sorted({b["t"].date() for b in m15c if b["t"].date() < now.date() or now.time() > dt.time(16, 30)})
    if not days:
        return
    day = days[-1]
    msgs = []
    real_send = send
    send = lambda text, silent=False: msgs.append(text) or True
    st = {}
    t = dt.datetime.combine(day, dt.time(9, 2))
    while t.time() < dt.time(16, 40):
        cut = lambda L: [b for b in L if b["t"] < t]
        step(t, (cut(m15c), cut(m15f), cut(h1f), [b for b in d1f if b["t"].date() <= day]), st)
        t += dt.timedelta(minutes=15)
    send = real_send
    send(f"🧪 <b>TEST S&amp;P 500 {LABEL}</b> : rejeu de la séance du {JOURS[day.weekday()]} "
         f"{day.strftime('%d/%m')} ({len(msgs)} messages). Les données et Telegram marchent ✅", True)
    for m in msgs:
        send("🧪 " + m, True)


def main():
    now = dt.datetime.now(NY).replace(tzinfo=None, second=0, microsecond=0)
    if os.environ.get("RUN_MODE", "") == "workflow_dispatch":
        replay_last_day(load_data())
        return
    st = load_state()
    try:
        data = load_data()
    except Exception as ex:
        print("Donnees indisponibles :", ex)
        day = now.date().isoformat()
        if st.get("day") == day and dt.time(9, 50) <= now.time() <= dt.time(16, 0) and "err" not in st.get("sent", []):
            if send("⚠️ <b>S&amp;P 500</b> : données Yahoo indisponibles pour l'instant, je réessaie dans 15 min.", True):
                st["sent"].append("err")
                save_state(st)
        return
    step(now, data, st)
    try:
        write_cache(now, data, st)
    except Exception as ex:
        print("Fiches impossibles :", ex)
    save_state(st)


if __name__ == "__main__":
    main()
