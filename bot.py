# -*- coding: utf-8 -*-
"""
ROBOT ICT GOLD - alertes Telegram
Reprend la logique de l'indicateur TradingView "ICT GOLD SCANNER" (V7.0) :
tendances D/H4/H1/M15, FVG, Order Blocks, liquidites (BSL/SSL), prises de liquidite,
premium/discount, signaux M15 avec entree, SL, TP et explication.

Il tourne sur GitHub Actions toutes les 15 minutes et envoie un message Telegram
quand il se passe quelque chose d'important. Il ne passe AUCUN ordre.
"""

import datetime as dt
import json
import os
import subprocess
import sys

import requests

# ====================================================
# 1. REGLAGES (memes valeurs que l'indicateur)
# ====================================================
SYMBOL = "XAU/USD"
PIV = {"D": 5, "H4": 5, "H1": 4, "M15": 3}
RETRACE_MIN = 0.25
ATR_LEN = 14
IMPULSE_FACTOR = 0.8
FVG_MIN_ATR = 0.10
EQ_TOL = 0.10
MEMORY_BARS = 20
MIN_RR = 1.5
ENTRY_RR = 2.0
SL_BUFFER = 0.30
KILLZONES_ON = True           # V7.4 : alertes "setup" seulement pendant London et New York
KILLZONES = [("London", 8 * 60, 11 * 60), ("New York", 13 * 60, 16 * 60)]   # heures de Paris (or = horaires Forex)
MIN_SL_ATR = 1.0              # V7.3 : le SL n'est jamais a moins de 1 ATR (M15) du prix
ZONE_LOOKBACK = 8
RETEST_BARS = 16
SIG_EXPIRE_H = 24
MIN_TARGET_ATR = 0.5          # une liquidite plus proche que 0,5 ATR (M15) n'est pas une vraie cible
ALERT_LIQUIDITY = True        # message quand une liquidite H4 ou Daily est prise
TZ_OFFSET_H = 1               # heure de Paris en hiver (UTC+1)

TD_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MANUAL = os.environ.get("RUN_MODE", "") == "workflow_dispatch"
STATE_FILE = "state.json"

INTERVALS = {
    "M15": ("15min", 5000, 15 * 60),
    "H1": ("1h", 2600, 3600),
    "H4": ("4h", 600, 4 * 3600),
    "D": ("1day", 400, 86400),
}


# ====================================================
# 2. OUTILS
# ====================================================
def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def paris_minutes(t):
    try:
        from zoneinfo import ZoneInfo
        p = t.astimezone(ZoneInfo("Europe/Paris"))
    except Exception:
        p = t + dt.timedelta(hours=TZ_OFFSET_H)
    return p.hour * 60 + p.minute


def killzone_now(t):
    m = paris_minutes(t)
    for name, a, b in KILLZONES:
        if a <= m < b:
            return name
    return None


def paris(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("Europe/Paris")).strftime("%d/%m %H:%M")
    except Exception:
        return (t + dt.timedelta(hours=TZ_OFFSET_H)).strftime("%d/%m %H:%M")


def px(x):
    return "—" if x is None else f"{x:.2f}".replace(".", ",")


def send(text):
    if not TG_TOKEN or not TG_CHAT:
        print("Telegram non configure. Message :\n" + text)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": True},
        timeout=30,
    )
    if r.status_code != 200:
        print("Erreur Telegram :", r.status_code, r.text[:300])


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


M15_EXTRA = 2000   # bougies M15 en plus (2e requete) pour avoir la meme memoire que l'indicateur (~7000)


def fetch(tf, size=None, end=None):
    interval, default_size, _ = INTERVALS[tf]
    params = {"symbol": SYMBOL, "interval": interval, "outputsize": size or default_size,
              "timezone": "UTC", "order": "ASC", "apikey": TD_KEY}
    if end is not None:
        params["end_date"] = end.strftime("%Y-%m-%d %H:%M:%S")
    r = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=40)
    j = r.json()
    if j.get("status") != "ok":
        raise RuntimeError(f"Twelve Data ({interval}) : {j.get('message', j)}")
    bars = []
    for v in j["values"]:
        s = v["datetime"]
        fmt = "%Y-%m-%d %H:%M:%S" if len(s) > 10 else "%Y-%m-%d"
        t = dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        bars.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                     "l": float(v["low"]), "c": float(v["close"])})
    return bars


def split_live(bars, seconds):
    """Separe les bougies cloturees de la bougie en cours."""
    if bars and bars[-1]["t"] + dt.timedelta(seconds=seconds) > now_utc():
        return bars[:-1], bars[-1]
    return bars, None


def atr_series(bars, n=ATR_LEN):
    out, prev = [], None
    trs = []
    for k, b in enumerate(bars):
        pc = bars[k - 1]["c"] if k > 0 else b["c"]
        tr = max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc))
        trs.append(tr)
        if k < n:
            prev = sum(trs) / len(trs)
        else:
            prev = (prev * (n - 1) + tr) / n
        out.append(prev)
    return out


# ====================================================
# 3. MOTEUR D'ANALYSE (portage du f_engine de l'indicateur)
# ====================================================
def engine(bars, p):
    n = len(bars)
    A = atr_series(bars)
    lastHigh = lastLow = oldHigh = oldLow = None
    lastHighT = lastLowT = None
    pH = pL = pHT = pLT = None
    exH = exL = exHT = exLT = None
    trend = 0
    highBroken = lowBroken = False
    bull = {"top": None, "bot": None, "t": None, "state": 0}
    bear = {"top": None, "bot": None, "t": None, "state": 0}
    bob = {"top": None, "bot": None, "t": None, "hit": False}
    sob = {"top": None, "bot": None, "t": None, "hit": False}
    aBSL = aSSL = aBSLT = aSSLT = None
    bullSweepK = bearSweepK = None
    takenB = takenS = None
    events, snaps = [], []

    for k in range(n):
        b = bars[k]
        atr = A[k]
        pc = bars[k - 1]["c"] if k > 0 else b["c"]

        ph = pl = None
        i = k - p
        if i - p >= 0:
            hi = bars[i]["h"]
            if hi > max(x["h"] for x in bars[i - p:i]) and hi >= max(x["h"] for x in bars[i + 1:k + 1]):
                ph = hi
            lo = bars[i]["l"]
            if lo < min(x["l"] for x in bars[i - p:i]) and lo <= min(x["l"] for x in bars[i + 1:k + 1]):
                pl = lo

        crossHigh = lastHigh is not None and b["c"] > lastHigh and pc <= lastHigh
        crossLow = lastLow is not None and b["c"] < lastLow and pc >= lastLow
        crossPH = pH is not None and b["c"] > pH and pc <= pH
        crossPL = pL is not None and b["c"] < pL and pc >= pL
        bullSweep = aSSL is not None and b["l"] < aSSL and b["c"] > aSSL
        bearSweep = aBSL is not None and b["h"] > aBSL and b["c"] < aBSL

        ev, evL, evT = 0, None, None

        if trend == -1 and (exL is None or b["l"] < exL):
            exL, exLT = b["l"], b["t"]
        elif trend == 1 and (exH is None or b["h"] > exH):
            exH, exHT = b["h"], b["t"]

        if aSSL is not None and b["l"] < aSSL:
            if bullSweep:
                bullSweepK = k
            takenS = {"level": aSSL, "pt": aSSLT, "at": b["t"], "swept": bullSweep}
            aSSL = aSSLT = None
        if aBSL is not None and b["h"] > aBSL:
            if bearSweep:
                bearSweepK = k
            takenB = {"level": aBSL, "pt": aBSLT, "at": b["t"], "swept": bearSweep}
            aBSL = aBSLT = None

        if ph is not None:
            oldHigh = lastHigh
            eq = lastHigh is not None and abs(ph - lastHigh) <= atr * EQ_TOL
            aBSL = max(ph, lastHigh) if eq else ph
            aBSLT = lastHighT if eq else bars[i]["t"]
            lastHigh, lastHighT, highBroken = ph, bars[i]["t"], False
        if pl is not None:
            oldLow = lastLow
            eq = lastLow is not None and abs(pl - lastLow) <= atr * EQ_TOL
            aSSL = min(pl, lastLow) if eq else pl
            aSSLT = lastLowT if eq else bars[i]["t"]
            lastLow, lastLowT, lowBroken = pl, bars[i]["t"], False

        enough = None not in (oldHigh, lastHigh, oldLow, lastLow)
        bullStruct = enough and lastHigh > oldHigh and lastLow > oldLow
        bearStruct = enough and lastHigh < oldHigh and lastLow < oldLow

        if trend == 0:
            if bullStruct:
                trend, pL, pLT, exH, exHT = 1, lastLow, lastLowT, b["h"], b["t"]
            elif bearStruct:
                trend, pH, pHT, exL, exLT = -1, lastHigh, lastHighT, b["l"], b["t"]

        if trend == -1 and crossPH:          # CHoCH haussier
            evL, evT = pH, pHT
            trend, ev = 1, 2
            pL, pLT = (exL, exLT) if exL is not None else (lastLow, lastLowT)
            pH = pHT = None
            exH, exHT = b["h"], b["t"]
            highBroken, lowBroken = False, True
        elif trend == 1 and crossPL:         # CHoCH baissier
            evL, evT = pL, pLT
            trend, ev = -1, -2
            pH, pHT = (exH, exHT) if exH is not None else (lastHigh, lastHighT)
            pL = pLT = None
            exL, exLT = b["l"], b["t"]
            lowBroken, highBroken = False, True
        else:
            if trend == 1 and not highBroken and crossHigh:      # BOS haussier
                evL, evT, ev, highBroken = lastHigh, lastHighT, 1, True
                if lastLow is not None:
                    pL, pLT = lastLow, lastLowT
            elif trend == -1 and not lowBroken and crossLow:     # BOS baissier
                evL, evT, ev, lowBroken = lastLow, lastLowT, -1, True
                if lastHigh is not None:
                    pH, pHT = lastHigh, lastHighT

        newBull = newBear = False
        if k >= 2:
            b2 = bars[k - 2]
            if b["l"] > b2["h"] and b["l"] - b2["h"] >= atr * FVG_MIN_ATR:
                bull = {"top": b["l"], "bot": b2["h"], "t": b2["t"], "state": 0}
                newBull = True
            if b["h"] < b2["l"] and b2["l"] - b["h"] >= atr * FVG_MIN_ATR:
                bear = {"top": b2["l"], "bot": b["h"], "t": b2["t"], "state": 0}
                newBear = True
        if not newBull and bull["top"] is not None and bull["state"] < 3:
            ns = 3 if b["c"] < bull["bot"] else 2 if b["l"] <= bull["bot"] else 1 if b["l"] <= bull["top"] else 0
            bull["state"] = max(bull["state"], ns)
        if not newBear and bear["bot"] is not None and bear["state"] < 3:
            ns = 3 if b["c"] > bear["top"] else 2 if b["h"] >= bear["top"] else 1 if b["h"] >= bear["bot"] else 0
            bear["state"] = max(bear["state"], ns)

        if bob["bot"] is not None and b["c"] < bob["bot"]:
            bob = {"top": None, "bot": None, "t": None, "hit": False}
        if sob["top"] is not None and b["c"] > sob["top"]:
            sob = {"top": None, "bot": None, "t": None, "hit": False}
        if bob["top"] is not None and b["l"] <= bob["top"]:
            bob["hit"] = True
        if sob["bot"] is not None and b["h"] >= sob["bot"]:
            sob["hit"] = True
        if k >= 1:
            b1 = bars[k - 1]
            if b["c"] > b["o"] and b["c"] - b["o"] >= atr * IMPULSE_FACTOR and b1["c"] < b1["o"]:
                bob = {"top": b1["o"], "bot": b1["c"], "t": b1["t"], "hit": False}
            if b["c"] < b["o"] and b["o"] - b["c"] >= atr * IMPULSE_FACTOR and b1["c"] > b1["o"]:
                sob = {"top": b1["c"], "bot": b1["o"], "t": b1["t"], "hit": False}

        if ev:
            events.append({"k": k, "ev": ev, "level": evL, "t": b["t"]})
        snaps.append({"trend": trend, "bull": dict(bull), "bear": dict(bear),
                      "bob": dict(bob), "sob": dict(sob)})

    last = bars[-1]
    ret, depth = 0, None
    if trend == -1 and pH is not None and exL is not None and pH > exL:
        depth = (last["c"] - exL) / (pH - exL)
        ret = 1 if depth >= RETRACE_MIN and last["c"] < pH else 0
    elif trend == 1 and pL is not None and exH is not None and exH > pL:
        depth = (exH - last["c"]) / (exH - pL)
        ret = 1 if depth >= RETRACE_MIN and last["c"] > pL else 0

    return {
        "trend": trend, "ret": ret, "depth": depth,
        "pH": pH, "pL": pL, "exH": exH, "exL": exL,
        "bull": bull, "bear": bear, "bob": bob, "sob": sob,
        "BSL": aBSL, "SSL": aSSL, "takenB": takenB, "takenS": takenS,
        "bullAge": (n - 1 - bullSweepK) if bullSweepK is not None else 10 ** 6,
        "bearAge": (n - 1 - bearSweepK) if bearSweepK is not None else 10 ** 6,
        "events": events, "snaps": snaps, "atr": A,
    }


def leg(e):
    if e["trend"] == 1:
        return e["exH"], e["pL"]
    if e["trend"] == -1:
        return e["pH"], e["exL"]
    return None, None


def trend_txt(e):
    if e["trend"] == 1:
        return "▲ repli" if e["ret"] else "▲"
    if e["trend"] == -1:
        return "▼ rebond" if e["ret"] else "▼"
    return "—"


EV_NAMES = {2: "CHoCH ▲ (retournement haussier)", -2: "CHoCH ▼ (retournement baissier)",
            1: "BOS ▲ (hausse confirmee)", -1: "BOS ▼ (baisse confirmee)"}


def break_info(E, hits, c, t_now, side):
    """Liquidite CASSEE : le prix a depasse le niveau ET il reste au-dela (pas un piege).
    Renvoie (age en heures, timeframe, niveau) de la cassure la plus recente, ou None."""
    best = None
    for tf in ("D", "H4", "H1"):
        e = E[tf]
        lvl = e["BSL"] if side == "B" else e["SSL"]
        if lvl is not None and hits[(tf, side)] and (c > lvl if side == "B" else c < lvl):
            cand = (0.0, tf, lvl)
        else:
            tk = e["takenB"] if side == "B" else e["takenS"]
            if not tk or tk["swept"] or not (c > tk["level"] if side == "B" else c < tk["level"]):
                continue
            age = (t_now - tk["at"]).total_seconds() / 3600
            if age > 24:
                continue
            cand = (max(age, 0.0), tf, tk["level"])
        if best is None or cand[0] < best[0]:
            best = cand
    return best


# ====================================================
# 4. ANALYSE COMPLETE
# ====================================================
def analyse():
    raw = {tf: fetch(tf) for tf in INTERVALS}

    # Memoire M15 allongee (comme l'indicateur) : une 2e requete pour les bougies plus anciennes.
    try:
        older = fetch("M15", size=M15_EXTRA, end=raw["M15"][0]["t"] - dt.timedelta(minutes=15))
        first = raw["M15"][0]["t"]
        raw["M15"] = [b for b in older if b["t"] < first] + raw["M15"]
    except Exception as ex:
        print("Historique M15 supplementaire indisponible :", ex)

    # Meme point de depart pour tous les timeframes que l'historique M15 (comme sur TradingView).
    start = raw["M15"][0]["t"]
    for tf in ("H1", "H4", "D"):
        _, _, sec = INTERVALS[tf]
        raw[tf] = [b for b in raw[tf] if b["t"] + dt.timedelta(seconds=sec) > start]

    done, live = {}, {}
    for tf, (_, _, sec) in INTERVALS.items():
        done[tf], live[tf] = split_live(raw[tf], sec)

    m15 = done["M15"]
    if len(m15) < 100:
        raise RuntimeError("Pas assez de bougies M15 recues.")

    E = {tf: engine(done[tf], PIV[tf]) for tf in INTERVALS}
    D, H4, H1, M = E["D"], E["H4"], E["H1"], E["M15"]

    bar = m15[-1]
    c, h, l, o = bar["c"], bar["h"], bar["l"], bar["o"]
    k = len(m15) - 1
    atr = M["atr"][-1]
    market_open = now_utc() - bar["t"] < dt.timedelta(hours=1)

    # --- Liquidites touchees pendant la bougie H1/H4/D en cours ---
    def hit(e, tf, side):
        lv = live[tf]
        lvl = e["BSL"] if side == "B" else e["SSL"]
        if lvl is None or lv is None:
            return False
        return lv["h"] > lvl if side == "B" else lv["l"] < lvl

    hits = {(tf, s): hit(E[tf], tf, s) for tf in ("D", "H4", "H1") for s in ("B", "S")}
    liveSsl = any(hits[(tf, "S")] and c > E[tf]["SSL"] for tf in ("D", "H4", "H1"))
    liveBsl = any(hits[(tf, "B")] and c < E[tf]["BSL"] for tf in ("D", "H4", "H1"))

    def nearest(side, tfs):
        best, src = None, ""
        for tf in tfs:
            lvl = E[tf]["BSL"] if side == "B" else E[tf]["SSL"]
            if lvl is None or (tf != "M15" and hits.get((tf, side))):
                continue
            if abs(lvl - c) < atr * MIN_TARGET_ATR:      # trop proche du prix : on l'ignore
                continue
            if side == "B" and lvl > c and (tf != "M15" or lvl > h) and (best is None or lvl < best):
                best, src = lvl, tf
            if side == "S" and lvl < c and (tf != "M15" or lvl < l) and (best is None or lvl > best):
                best, src = lvl, tf
        return best, src

    nBSL, nBSLs = nearest("B", ("D", "H4", "H1"))
    nSSL, nSSLs = nearest("S", ("D", "H4", "H1"))
    xBSL, xBSLs = nearest("B", ("D", "H4", "H1", "M15"))
    xSSL, xSSLs = nearest("S", ("D", "H4", "H1", "M15"))

    continuation = D["trend"] != 0 and H4["trend"] == D["trend"]
    correction = D["trend"] != 0 and H4["trend"] != 0 and H4["trend"] != D["trend"]
    tgtDir = H4["trend"] if correction else D["trend"]
    tgt, tgtS = (nBSL, nBSLs) if tgtDir == 1 else (nSSL, nSSLs) if tgtDir == -1 else (None, "")

    # --- Rejets de zones M15 ---
    bear, sob, bull, bob = M["bear"], M["sob"], M["bull"], M["bob"]
    bearRej = (bear["top"] is not None and 1 <= bear["state"] < 3 and c < bear["bot"]) or \
              (sob["top"] is not None and sob["hit"] and c < sob["bot"])
    bullRej = (bull["top"] is not None and 1 <= bull["state"] < 3 and c > bull["top"]) or \
              (bob["top"] is not None and bob["hit"] and c > bob["top"])

    recentSsl = M["bullAge"] <= MEMORY_BARS or H1["bullAge"] <= MEMORY_BARS or liveSsl
    recentBsl = M["bearAge"] <= MEMORY_BARS or H1["bearAge"] <= MEMORY_BARS or liveBsl
    brkUp = break_info(E, hits, c, bar["t"], "B")
    brkDn = break_info(E, hits, c, bar["t"], "S")

    def sweep_hours(m15age, h1age, live):
        ages = [0.0] if live else []
        if m15age <= MEMORY_BARS:
            ages.append(m15age / 4)
        if h1age <= MEMORY_BARS:
            ages.append(float(h1age))
        return min(ages) if ages else None

    bslSwH = sweep_hours(M["bearAge"], H1["bearAge"], liveBsl)
    sslSwH = sweep_hours(M["bullAge"], H1["bullAge"], liveSsl)
    bslBroken = brkUp is not None and (bslSwH is None or brkUp[0] <= bslSwH)
    sslBroken = brkDn is not None and (sslSwH is None or brkDn[0] <= sslSwH)
    recentBsl = recentBsl and not bslBroken
    recentSsl = recentSsl and not sslBroken

    # Prix DANS une zone M15 juste apres une cassure dans le meme sens.
    zPrev = M["snaps"][-2] if len(M["snaps"]) >= 2 else M["snaps"][-1]
    fB, oB = zPrev["bear"], zPrev["sob"]
    fU, oU = zPrev["bull"], zPrev["bob"]
    bearIn = (fB["top"] is not None and fB["state"] < 3 and h >= fB["bot"] and c <= fB["top"]) or \
             (oB["top"] is not None and h >= oB["bot"] and c <= oB["top"])
    bullIn = (fU["top"] is not None and fU["state"] < 3 and l <= fU["top"] and c >= fU["bot"]) or \
             (oU["top"] is not None and l <= oU["top"] and c >= oU["bot"])
    lastEv = M["events"][-1] if M["events"] else None
    evAge = (k - lastEv["k"]) if lastEv else 10 ** 6
    bearAfterBreak = bool(lastEv) and lastEv["ev"] < 0 and evAge <= RETEST_BARS and bearIn
    bullAfterBreak = bool(lastEv) and lastEv["ev"] > 0 and evAge <= RETEST_BARS and bullIn

    if bearAfterBreak:
        pDir, pWhy = -1, "prix dans une zone vendeuse juste apres une cassure ▼"
    elif bullAfterBreak:
        pDir, pWhy = 1, "prix dans une zone acheteuse juste apres une cassure ▲"
    elif bearRej and not bullRej:
        pDir, pWhy = -1, "rejet d'une zone vendeuse M15"
    elif bullRej and not bearRej:
        pDir, pWhy = 1, "rejet d'une zone acheteuse M15"
    elif recentSsl and not recentBsl:
        pDir, pWhy = 1, "SSL prise puis rebond"
    elif recentBsl and not recentSsl:
        pDir, pWhy = -1, "BSL prise puis rejet"
    elif H4["ret"] and H4["trend"]:
        pDir, pWhy = -H4["trend"], "repli H4 en cours"
    elif H1["ret"] and H1["trend"]:
        pDir, pWhy = -H1["trend"], "repli H1 en cours"
    elif H4["trend"]:
        pDir, pWhy = H4["trend"], "sens de la tendance H4"
    else:
        pDir, pWhy = D["trend"], "sens de la tendance Daily"
    pLiq, pSrc = (xBSL, xBSLs) if pDir == 1 else (xSSL, xSSLs) if pDir == -1 else (None, "")

    # --- Premium / discount (jambe H1) ---
    hiL, loL = leg(H1)
    pdPos = (c - loL) / (hiL - loL) if hiL is not None and loL is not None and hiL - loL > 0 else None
    pdEq = (hiL + loL) / 2 if pdPos is not None else None

    def poi(ob, fvg, tested_state):
        if ob["top"] is not None and ob["hit"]:
            return ob
        if fvg["top"] is not None and 1 <= fvg["state"] < 3:
            return fvg
        if ob["top"] is not None:
            return ob
        if fvg["top"] is not None and fvg["state"] < 3:
            return fvg
        return None

    bearPoi = poi(sob, bear, True)
    bullPoi = poi(bob, bull, True)
    bearMid = (bearPoi["top"] + bearPoi["bot"]) / 2 if bearPoi else None
    bullMid = (bullPoi["top"] + bullPoi["bot"]) / 2 if bullPoi else None
    pdOkS = pdEq is not None and bearMid is not None and bearMid >= pdEq and pdPos >= 0.4
    pdOkL = pdEq is not None and bullMid is not None and bullMid <= pdEq and pdPos <= 0.6

    # --- Declencheurs M15 (zone vue AVANT la bougie, comme l'indicateur) ---
    S = M["snaps"]

    def touch(j, side):
        z = S[j - 1]
        b = m15[j]
        if side == 1:
            f, ob = z["bull"], z["bob"]
            return (f["top"] is not None and f["state"] < 3 and b["l"] <= f["top"] and b["h"] >= f["bot"]) or \
                   (ob["top"] is not None and b["l"] <= ob["top"] and b["h"] >= ob["bot"])
        f, ob = z["bear"], z["sob"]
        return (f["top"] is not None and f["state"] < 3 and b["h"] >= f["bot"] and b["l"] <= f["top"]) or \
               (ob["top"] is not None and b["h"] >= ob["bot"] and b["l"] <= ob["top"])

    def retest_now(side):
        z = S[k - 1]
        if side == 1:
            f, ob = z["bull"], z["bob"]
            return (f["top"] is not None and f["state"] < 3 and l <= f["top"] and c >= f["bot"]) or \
                   (ob["top"] is not None and l <= ob["top"] and c >= ob["bot"])
        f, ob = z["bear"], z["sob"]
        return (f["top"] is not None and f["state"] < 3 and h >= f["bot"] and c <= f["top"]) or \
               (ob["top"] is not None and h >= ob["bot"] and c <= ob["top"])

    zoneRecent = {s: any(touch(j, s) for j in range(max(1, k - ZONE_LOOKBACK), k + 1)) for s in (1, -1)}
    lastEvK = {1: None, -1: None}
    for e in M["events"]:
        lastEvK[1 if e["ev"] > 0 else -1] = e["k"]
    evNow = {s: bool(M["events"]) and M["events"][-1]["k"] == k and (M["events"][-1]["ev"] > 0) == (s == 1) for s in (1, -1)}
    sinceEv = {s: (k - lastEvK[s]) if lastEvK[s] is not None else 10 ** 6 for s in (1, -1)}
    retest = {
        1: M["trend"] == 1 and 1 <= sinceEv[1] <= RETEST_BARS and retest_now(1) and c > o,
        -1: M["trend"] == -1 and 1 <= sinceEv[-1] <= RETEST_BARS and retest_now(-1) and c < o,
    }
    base = {
        1: ((zoneRecent[1] and evNow[1]) or retest[1]) and pdOkL,
        -1: ((zoneRecent[-1] and evNow[-1]) or retest[-1]) and pdOkS,
    }
    d4, t4, r4 = D["trend"], H4["trend"], H4["ret"]
    kind = {1: None, -1: None}
    if base[1]:
        kind[1] = "CONTINUATION" if d4 == 1 and t4 == 1 else "CORRECTION" if d4 == -1 and t4 == 1 else \
            "RETRACEMENT H4" if d4 == 1 and t4 == -1 and r4 and recentSsl else None
    if base[-1]:
        kind[-1] = "CONTINUATION" if d4 == -1 and t4 == -1 else "CORRECTION" if d4 == 1 and t4 == -1 else \
            "RETRACEMENT H4" if d4 == -1 and t4 == 1 and r4 and recentBsl else None

    # --- SL / TP / R:R / obstacle ---
    plan = {}
    for s in (1, -1):
        if not kind[s]:
            continue
        if s == 1:
            zb = bullPoi["bot"] if bullPoi and bullPoi["bot"] < c and c - bullPoi["bot"] <= atr * 3 else None
            sl = min((min(l, zb) if zb is not None else l) - atr * SL_BUFFER, c - atr * MIN_SL_ATR)
            risk = c - sl
            tp = xBSL if xBSL is not None and xBSL > c else c + risk * ENTRY_RR
            tp_src = f"BSL {xBSLs}" if xBSL is not None and xBSL > c else f"{ENTRY_RR:g}R, pas de liquidite proche"
            rr = (tp - c) / risk if risk > 0 else 0
            obst = None
            for z in (bear["bot"] if bear["top"] is not None and bear["state"] < 3 else None, sob["bot"]):
                if z is not None and z > c and (obst is None or z < obst):
                    obst = z
            blocked = obst is not None and obst < tp and risk > 0 and (obst - c) / risk < 1
        else:
            zt = bearPoi["top"] if bearPoi and bearPoi["top"] > c and bearPoi["top"] - c <= atr * 3 else None
            sl = max((max(h, zt) if zt is not None else h) + atr * SL_BUFFER, c + atr * MIN_SL_ATR)
            risk = sl - c
            tp = xSSL if xSSL is not None and xSSL < c else c - risk * ENTRY_RR
            tp_src = f"SSL {xSSLs}" if xSSL is not None and xSSL < c else f"{ENTRY_RR:g}R, pas de liquidite proche"
            rr = (c - tp) / risk if risk > 0 else 0
            obst = None
            for z in (bull["top"] if bull["top"] is not None and bull["state"] < 3 else None, bob["top"]):
                if z is not None and z < c and (obst is None or z > obst):
                    obst = z
            blocked = obst is not None and obst > tp and risk > 0 and (c - obst) / risk < 1
        plan[s] = {"kind": kind[s], "entry": c, "sl": sl, "tp": tp, "tp_src": tp_src, "rr": rr,
                   "ok": risk > 0 and rr >= MIN_RR and not blocked, "blocked": blocked, "obst": obst,
                   "retest": retest[s]}

    # --- Arguments de chaque cote ---
    up, down = [], []
    for name, e in (("Le fond (Daily)", D), ("Le H4", H4), ("Le M15", M)):
        if e["trend"] == 1:
            up.append(f"{name} monte")
        elif e["trend"] == -1:
            down.append(f"{name} baisse")
    if recentSsl:
        up.append("Une SSL vient d'être prise (vendeurs piégés)")
    if recentBsl:
        down.append("Une BSL vient d'être prise (acheteurs piégés)")
    if bullRej:
        up.append("Le prix a rejeté une zone acheteuse (FVG/OB)")
    if bearRej:
        down.append("Le prix a rejeté une zone vendeuse (FVG/OB)")
    if pdPos is not None:
        pct = "sous le range" if pdPos < 0 else "au-dessus du range" if pdPos > 1 else f"{round(pdPos * 100)} %"
        if pdPos < 0.5:
            up.append(f"Le prix est en bas (discount, {pct}) : pas cher pour acheter")
        else:
            down.append(f"Le prix est en haut (premium, {pct}) : cher pour acheter")
    if M["events"]:
        evl = M["events"][-1]["ev"]
        nm = {2: "CHoCH ▲", 1: "BOS ▲", -2: "CHoCH ▼", -1: "BOS ▼"}[evl]
        (up if evl > 0 else down).append(f"La dernière cassure M15 est vers le {'haut' if evl > 0 else 'bas'} ({nm})")

    return {
        "E": E, "live": live, "bar": bar, "c": c, "market_open": market_open,
        "hits": hits, "pDir": pDir, "pWhy": pWhy, "pLiq": pLiq, "pSrc": pSrc,
        "tgt": tgt, "tgtS": tgtS, "tgtDir": tgtDir, "correction": correction, "continuation": continuation,
        "pdPos": pdPos, "bullRej": bullRej, "bearRej": bearRej,
        "xBSL": xBSL, "xBSLs": xBSLs, "xSSL": xSSL, "xSSLs": xSSLs,
        "bullPoi": bullPoi, "bearPoi": bearPoi, "plan": plan, "up": up, "down": down, "m15": m15,
        "recentSsl": recentSsl, "recentBsl": recentBsl, "zoneRecent": zoneRecent,
        "inZone": {1: retest_now(1), -1: retest_now(-1)}, "pdOk": {1: pdOkL, -1: pdOkS},
        "pdEq": pdEq, "nBSL": nBSL, "nSSL": nSSL, "nBSLs": nBSLs, "nSSLs": nSSLs,
        "afterBreak": {1: bullAfterBreak, -1: bearAfterBreak},
        "h1bars": done["H1"],
        "brkUp": brkUp if bslBroken else None, "brkDn": brkDn if sslBroken else None,
    }


# ====================================================
# 5. MESSAGES - MODE "SONNETTE D'ALARME"
# Le robot ne parle que de ce qui est fiable malgre les petits ecarts de prix
# entre Twelve Data et ton courtier : Daily, H4, H1 et liquidites.
# Le M15 et l'entree exacte se lisent sur TradingView (ligne ETAPES et SIGNAL).
# ====================================================
SETUP_COOLDOWN_H = 2          # pas deux alertes "setup possible" dans le meme sens en moins de 2 h


def big_view(a):
    E = a["E"]
    D, H4, H1 = E["D"], E["H4"], E["H1"]
    hits, c = a["hits"], a["c"]

    def sweep_age(side):
        ages = []
        lv_tfs = ("D", "H4", "H1")
        if side == "S":
            if any(hits[(tf, "S")] and E[tf]["SSL"] is not None and c > E[tf]["SSL"] for tf in lv_tfs):
                ages.append(0)
            if H1["bullAge"] <= MEMORY_BARS:
                ages.append(H1["bullAge"])
            if H4["bullAge"] <= 6:
                ages.append(H4["bullAge"] * 4)
        else:
            if any(hits[(tf, "B")] and E[tf]["BSL"] is not None and c < E[tf]["BSL"] for tf in lv_tfs):
                ages.append(0)
            if H1["bearAge"] <= MEMORY_BARS:
                ages.append(H1["bearAge"])
            if H4["bearAge"] <= 6:
                ages.append(H4["bearAge"] * 4)
        return min(ages) if ages else None

    sA, bA = sweep_age("S"), sweep_age("B")
    bU, bD = a.get("brkUp"), a.get("brkDn")
    if bU is not None and (bA is None or bU[0] <= bA):
        bA = None          # la BSL a ete CASSEE apres : les acheteurs ne sont pas pieges
    if bD is not None and (sA is None or bD[0] <= sA):
        sA = None          # la SSL a ete CASSEE apres : les vendeurs ne sont pas pieges
    if sA is not None and (bA is None or sA < bA):
        d, why = 1, "une SSL vient d'être prise (vendeurs piégés), le prix devrait aller chercher la liquidité du haut"
    elif bA is not None and (sA is None or bA < sA):
        d, why = -1, "une BSL vient d'être prise (acheteurs piégés), le prix devrait aller chercher la liquidité du bas"
    elif bU is not None and bD is None:
        d, why = 1, f"la BSL {bU[1]} a été CASSÉE et le prix reste au-dessus : les acheteurs ont la force"
    elif bD is not None and bU is None:
        d, why = -1, f"la SSL {bD[1]} a été CASSÉE et le prix reste en dessous : les vendeurs ont la force"
    elif H4["ret"] and H4["trend"]:
        d, why = -H4["trend"], "le H4 fait une pause dans l'autre sens"
    elif H1["ret"] and H1["trend"]:
        d, why = -H1["trend"], "le H1 fait une pause dans l'autre sens"
    elif H4["trend"]:
        d, why = H4["trend"], "c'est le sens du H4"
    else:
        d, why = D["trend"], "c'est le sens du fond (Daily)"
    target, src = (a["nBSL"], a["nBSLs"]) if d == 1 else (a["nSSL"], a["nSSLs"]) if d == -1 else (None, "")

    up, down = [], []
    for name, e in (("Le fond (Daily)", D), ("Le H4", H4), ("Le H1", H1)):
        if e["trend"] == 1:
            up.append(f"{name} monte")
        elif e["trend"] == -1:
            down.append(f"{name} baisse")
    if sA is not None:
        up.append("Une SSL vient d'être prise (vendeurs piégés)")
    if bA is not None:
        down.append("Une BSL vient d'être prise (acheteurs piégés)")
    if bU is not None:
        up.append(f"La BSL {bU[1]} {px(bU[2])} a été CASSÉE : le prix reste au-dessus (pas un piège, c'est de la force)")
    if bD is not None:
        down.append(f"La SSL {bD[1]} {px(bD[2])} a été CASSÉE : le prix reste en dessous (pas un piège, c'est de la force)")
    q = a["pdPos"]
    if q is not None and q > 1 and bU is not None:
        up.append("Le prix est sorti AU-DESSUS du range H1 : la hausse a de l'élan")
    elif q is not None and q < 0 and bD is not None:
        down.append("Le prix est sorti EN DESSOUS du range H1 : la baisse a de l'élan")
    elif q is not None:
        pct = "sous le range" if q < 0 else "au-dessus du range" if q > 1 else f"{round(q * 100)} %"
        if q < 0.5:
            up.append(f"Le prix est en bas (discount, {pct}) : pas cher pour acheter")
        else:
            down.append(f"Le prix est en haut (premium, {pct}) : cher pour acheter")
    return {"dir": d, "why": why, "target": target, "src": src, "up": up, "down": down,
            "sweptS": sA is not None, "sweptB": bA is not None}


def situation(a):
    E = a["E"]
    D, H4 = E["D"], E["H4"]
    fond = {1: "HAUSSIER", -1: "BAISSIER"}.get(D["trend"], "NEUTRE")
    txt = f"Le fond est {fond} (Daily)"
    if D["trend"] == -1 and D["ret"]:
        txt += ", mais le prix remonte en ce moment"
    elif D["trend"] == 1 and D["ret"]:
        txt += ", mais le prix redescend en ce moment"
    txt += "."
    if a["correction"]:
        txt += f" Le H4 {'monte' if H4['trend'] == 1 else 'baisse'} : c'est une correction."
    elif a["continuation"]:
        txt += " Le H4 va dans le même sens : continuation."
    return txt


def verdict(b):
    nU, nD = len(b["up"]), len(b["down"])
    if nU == nD:
        return f"⚖️ VERDICT : égalité ({nU} contre {nD}) → marché indécis, patience."
    best = 1 if nU > nD else -1
    side = "la hausse" if best == 1 else "la baisse"
    hi_, lo_ = max(nU, nD), min(nU, nD)
    if b["dir"] != 0 and b["dir"] != best:
        return (f"⚖️ VERDICT : les arguments penchent pour {side} ({hi_} contre {lo_}), "
                f"mais le mouvement probable va dans l'autre sens → signaux contradictoires, prudence.")
    if hi_ - lo_ >= 3:
        return f"⚖️ VERDICT : avantage net pour {side} ({hi_} contre {lo_})."
    return f"⚖️ VERDICT : léger avantage pour {side} ({hi_} contre {lo_}) → pas assez net, prudence."


def big_steps(a, b):
    E = a["E"]
    D, H4 = E["D"], E["H4"]
    d = b["dir"] if b["dir"] != 0 else H4["trend"]
    if d == 0:
        return []
    up = d == 1
    s1 = (H4["trend"] == 1 and D["trend"] != 0) or (D["trend"] == 1 and H4["trend"] == -1 and bool(H4["ret"])) if up else \
         (H4["trend"] == -1 and D["trend"] != 0) or (D["trend"] == -1 and H4["trend"] == 1 and bool(H4["ret"]))
    s2 = b["sweptS"] if up else b["sweptB"]
    m1 = "✓" if s1 else "⏳"
    m2 = "✓" if s2 else ("⏳" if s1 else "·")
    arrow = "▲" if up else "▼"
    return [
        f"📋 LES ÉTAPES ({'achat' if up else 'vente'})",
        f"{m1} 1. Le Daily et le H4 permettent {'un achat' if up else 'une vente'} {arrow}",
        f"{m2} 2. Liquidité prise ({'SSL, sous les bas' if up else 'BSL, au-dessus des hauts'})",
        "👉 3 à 6 : regarde ta ligne ÉTAPES sur TradingView en M15 (cassure, zone OB/FVG, retour dans la zone, entrée)",
    ]


def report_text(a, title):
    b = big_view(a)
    lines = [title, f"🟡 OR · XAU/USD · {paris(a['bar']['t'])} · ≈ {px(a['c'])}", ""]
    lines += ["📊 LA SITUATION", situation(a), ""]
    if b["dir"] != 0 and b["target"] is not None:
        sens = "🔺 HAUSSE" if b["dir"] == 1 else "🔻 BAISSE"
        lines.append(f"🎯 LE PLUS PROBABLE : {sens} vers ≈ {px(b['target'])} ({'BSL' if b['dir'] == 1 else 'SSL'} {b['src']})")
        lines.append("Raison principale : " + b["why"] + ".")
    else:
        lines.append("🎯 LE PLUS PROBABLE : pas de direction claire.")
    lines.append("")
    lines.append(f"✅ Pour la hausse ({len(b['up'])})")
    lines += [f"- {x}" for x in b["up"]] or ["- aucun"]
    lines.append(f"❌ Pour la baisse ({len(b['down'])})")
    lines += [f"- {x}" for x in b["down"]] or ["- aucun"]
    lines += ["", verdict(b), ""]
    st = big_steps(a, b)
    if st:
        lines += st + [""]
    lines.append("ℹ️ Les prix du robot (≈) peuvent varier de quelques dollars avec ton graphique : c'est TradingView qui fait foi.")
    return "\n".join(lines)


def setup_text(a, s):
    b = big_view(a)
    up = s == 1
    head = "🔔 SETUP POSSIBLE À L'ACHAT" if up else "🔔 SETUP POSSIBLE À LA VENTE"
    lines = [f"{head} sur l'OR (XAU/USD)",
             f"Le robot pense qu'{'un achat' if up else 'une vente'} se prépare en M15. Ouvre TradingView pour confirmer 👀",
             f"🕐 {paris(a['bar']['t'])} · prix ≈ {px(a['c'])}" + (f" · ⏰ killzone {killzone_now(a['bar']['t'])}" if killzone_now(a['bar']['t']) else ""), "",
             "💎 Pourquoi :", "- " + situation(a)]
    if (b["sweptS"] if up else b["sweptB"]):
        lines.append("- " + ("Une SSL vient d'être prise : vendeurs piégés" if up else "Une BSL vient d'être prise : acheteurs piégés"))
    tgt = a["nBSL"] if up else a["nSSL"]
    tsrc = a["nBSLs"] if up else a["nSSLs"]
    if tgt is not None:
        lines.append(f"- Liquidité à aller chercher {'en haut' if up else 'en bas'} : {'BSL' if up else 'SSL'} {tsrc} ≈ {px(tgt)}")
    lines += ["",
              "👉 Sur ton graphique M15, vérifie :",
              "1. La ligne ÉTAPES : les coches ✓ jusqu'à l'étape 5",
              "2. La ligne SIGNAL : elle te donne l'entrée, le SL et le TP",
              "Si TradingView ne confirme pas : on ne prend pas la position.", "",
              verdict(b), "",
              "⚠️ Analyse automatique, pas un conseil financier."]
    return "\n".join(lines)


# ---------- Image du graphique (H1, 3 jours) ----------
def get_plt():
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "matplotlib"], check=False)
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        return plt
    except Exception as ex:
        print("Image indisponible :", ex)
        return None


def plain(t):
    """Enleve les emojis (la police de l'image ne sait pas les dessiner)."""
    return "".join(ch for ch in t if ord(ch) < 0x2190 or ch in "▲▼").strip()


def make_chart(a, title, path="chart.png", force_dir=None):
    plt = get_plt()
    if plt is None:
        return None
    from matplotlib.patches import Rectangle
    bars = list(a["h1bars"][-72:])
    if a["live"].get("H1"):
        bars.append(a["live"]["H1"])
    n = len(bars)
    b = big_view(a)
    lo = min(x["l"] for x in bars)
    hi = max(x["h"] for x in bars)
    span = max(hi - lo, 1e-6)
    for y in (a["nBSL"], a["nSSL"], a.get("pdEq")):
        if y is not None and lo - span * 0.8 <= y <= hi + span * 0.8:
            lo, hi = min(lo, y), max(hi, y)
    span = hi - lo
    ylo, yhi = lo - span * 0.08, hi + span * 0.08

    fig, ax = plt.subplots(figsize=(10, 6.2), dpi=110)
    fig.patch.set_facecolor("white")
    for i, x in enumerate(bars):
        col = "#26a69a" if x["c"] >= x["o"] else "#222222"
        ax.plot([i, i], [x["l"], x["h"]], color=col, lw=0.8, zorder=2)
        o_, c_ = sorted((x["o"], x["c"]))
        ax.add_patch(Rectangle((i - 0.35, o_), 0.7, max(c_ - o_, span * 0.002), color=col, zorder=3))
    right = n + 8
    labels = []

    def hline(y, label, col, style="--", lw=1.2):
        if y is None:
            return
        if y > yhi or y < ylo:
            edge = yhi - (yhi - ylo) * 0.03 if y > yhi else ylo + (yhi - ylo) * 0.03
            labels.append((edge, f"{'↑' if y > yhi else '↓'} {label} {px(y)} (plus loin)", col))
            return
        ax.plot([0, right], [y, y], color=col, ls=style, lw=lw, zorder=4)
        labels.append((y, f"{label} {px(y)}", col))

    hline(a["nBSL"], f"BSL {a['nBSLs']}", "#d62728")
    hline(a["nSSL"], f"SSL {a['nSSLs']}", "#2ca02c")
    if a.get("pdEq") is not None:
        hline(a["pdEq"], "50% H1", "#ff8c00", ":", 1)
    adir, atgt = b["dir"], b["target"]
    if force_dir is not None:
        adir, atgt = force_dir, (a["nBSL"] if force_dir == 1 else a["nSSL"])
    if adir != 0 and atgt is not None:
        yt = min(max(atgt, ylo), yhi)
        ax.annotate("", xy=(n + 6, yt), xytext=(n - 1, bars[-1]["c"]),
                    arrowprops=dict(arrowstyle="->", color="#1f77b4", lw=2), zorder=5)
    gap = (yhi - ylo) * 0.035
    labels.sort(key=lambda x: x[0])
    placed = []
    for y, txt, col in labels:
        yy = max(y, placed[-1] + gap) if placed else y
        placed.append(yy)
        ax.text(right + 0.5, yy, txt, color=col, fontsize=8, va="center")
    ticks = list(range(0, n, 12))
    ax.set_xticks(ticks)
    ax.set_xticklabels([paris(bars[i]["t"]) for i in ticks], fontsize=8)
    ax.set_xlim(-1, right + 16)
    ax.set_ylim(ylo, yhi)
    ax.yaxis.tick_right()
    ax.grid(alpha=0.2)
    ax.set_title(plain(title), fontsize=11, loc="left")
    fig.text(0.01, 0.01, "OR · XAU/USD · H1 · heure de Paris · prix approximatifs (Twelve Data) · pas un conseil financier",
             fontsize=7, color="gray")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def send_photo(path, caption):
    if not TG_TOKEN or not TG_CHAT or not path:
        return False
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                              data={"chat_id": TG_CHAT, "caption": caption}, files={"photo": f}, timeout=60)
        return r.status_code == 200
    except Exception as ex:
        print("Erreur envoi image :", ex)
        return False


def send_with_chart(text, title, a, force_dir=None):
    path = make_chart(a, title, force_dir=force_dir)
    if path and len(text) <= 1000 and send_photo(path, text):
        return
    if path:
        send_photo(path, title)
    send(text)


def send_report(a, title):
    send_with_chart(report_text(a, title), title, a)


def send_setup(a, s):
    title = ("🔔 Setup possible à l'ACHAT" if s == 1 else "🔔 Setup possible à la VENTE") + " · OR"
    send_with_chart(setup_text(a, s), title, a, force_dir=s)


# ====================================================
# 6. PROGRAMME PRINCIPAL
# ====================================================
def follow_signal(st, a):
    sig = st.get("signal")
    if not sig or sig.get("status") != "EN COURS":
        return
    t0 = dt.datetime.fromisoformat(sig["time"])
    bars = [b for b in a["m15"] if b["t"] > t0]
    if a["live"]["M15"]:
        bars.append(a["live"]["M15"])
    new = None
    for b in bars:
        if sig["dir"] == 1:
            if b["l"] <= sig["sl"]:
                new = "STOPPE"
            elif b["h"] >= sig["tp"]:
                new = "TP ATTEINT"
        else:
            if b["h"] >= sig["sl"]:
                new = "STOPPE"
            elif b["l"] <= sig["tp"]:
                new = "TP ATTEINT"
        if new:
            break
    if not new and now_utc() - t0 > dt.timedelta(hours=SIG_EXPIRE_H):
        new = "EXPIRE"
    if new:
        sig["status"] = new
        icon = {"STOPPE": "❌", "TP ATTEINT": "✅", "EXPIRE": "⌛"}[new]
        word = {"STOPPE": "STOPPÉ (SL touché)", "TP ATTEINT": "TP ATTEINT", "EXPIRE": "EXPIRÉ (ni TP ni SL en 24 h)"}[new]
        send(f"{icon} Signal {'ACHAT' if sig['dir'] == 1 else 'VENTE'} du {paris(t0)} : {word}\n"
             f"Entrée {px(sig['entry'])} · SL {px(sig['sl'])} · TP {px(sig['tp'])}")


def liquidity_alerts(st, a):
    if not ALERT_LIQUIDITY:
        return
    sent = st.setdefault("sent", [])
    for tf in ("D", "H4", "H1"):
        e = a["E"][tf]
        found = []
        for side, lvl in (("S", e["SSL"]), ("B", e["BSL"])):
            if a["hits"][(tf, side)]:
                found.append((side, lvl, (a["c"] > lvl) if side == "S" else (a["c"] < lvl)))
        for side, tk in (("S", e["takenS"]), ("B", e["takenB"])):
            if tk and now_utc() - tk["at"] < dt.timedelta(hours=12):
                found.append((side, tk["level"], tk["swept"]))
        for side, lvl, swept in found:
            key = f"{tf}-{side}-{lvl:.2f}"
            if key in sent:
                continue
            sent.append(key)
            name = ("SSL" if side == "S" else "BSL") + f" {tf} {px(lvl)}"
            if swept:
                what = "PRISE ✓ : mèche " + ("en dessous" if side == "S" else "au-dessus") + " puis retour"
                expl = ("👉 PRISE (sweep) = le prix a juste piqué " + ("sous les bas" if side == "S" else "au-dessus des hauts") +
                        " puis il est revenu. " + ("Les vendeurs sont piégés → une hausse est possible."
                                                   if side == "S" else "Les acheteurs sont piégés → une baisse est possible."))
            else:
                what = "CASSÉE : le prix reste " + ("en dessous" if side == "S" else "au-dessus")
                expl = ("👉 CASSÉE ≠ prise : le prix a dépassé le niveau ET il reste " + ("en dessous" if side == "S" else "au-dessus") +
                        ". Ce n'est PAS un piège : " + ("les vendeurs ont la force, la baisse peut continuer."
                                                         if side == "S" else "les acheteurs ont la force, la hausse peut continuer."))
            send_report(a, f"⚡ LIQUIDITÉ {name} {what}\n{expl}")
    del sent[:-200]


def main():
    if not TD_KEY:
        sys.exit("Cle TWELVEDATA_API_KEY manquante dans les secrets GitHub.")
    st = load_state()
    try:
        a = analyse()
    except Exception as ex:
        msg = f"⚠ Robot ICT Gold : impossible de recuperer les prix.\n{ex}"
        print(msg)
        today = now_utc().strftime("%Y-%m-%d")
        if MANUAL or st.get("last_error_day") != today:
            send(msg)
            st["last_error_day"] = today
            save_state(st)
        return

    st["week"] = now_utc().strftime("%G-%V")   # garde le robot actif aux yeux de GitHub

    if MANUAL:
        send_report(a, "✅ Test réussi : je surveille l'or")

    if not a["market_open"]:
        print("Marche ferme, rien a faire.")
        save_state(st)
        return

    liquidity_alerts(st, a)

    last_bar = a["bar"]["t"].isoformat()
    if st.get("last_bar") != last_bar:          # une seule analyse par bougie M15
        st["last_bar"] = last_bar
        setups = st.setdefault("setup", {})
        kz = killzone_now(a["bar"]["t"])
        for s, p in a["plan"].items():
            if not p["ok"]:
                continue
            if KILLZONES_ON and kz is None:
                print("Setup ignore : hors killzone")
                continue
            prev = setups.get(str(s))
            if prev and now_utc() - dt.datetime.fromisoformat(prev) < dt.timedelta(hours=SETUP_COOLDOWN_H):
                continue
            send_setup(a, s)
            setups[str(s)] = now_utc().isoformat()
            break

    save_state(st)
    print("Analyse terminee :", a["pDir"], a["pWhy"], "| plans :", {k: v["ok"] for k, v in a["plan"].items()})


if __name__ == "__main__":
    main()
