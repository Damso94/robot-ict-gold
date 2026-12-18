# -*- coding: utf-8 -*-
"""
ROBOT ICT EUR/USD - V12 (journal d'analyse + TP suivant, regles = robot MT5 V9.2)

V12 :
  - "📊 Maintenant", ouverture de Londres et de New York : vrai journal d'analyse
    (structure D/H4/H1/M15, liquidite prise, niveaux au-dessus / en dessous, obstacles,
     points de bascule CHoCH, scenario principal et scenario si ca casse)
  - TP suivant : quand le prix arrive au TP et qu'une autre liquidite H1 est devant,
    il te dit de NE PAS fermer, de garder le SL au prix d'entree et de viser la cible suivante
    (robot MT5 V9.2 : +17 % de profit en ticks reels, drawdown plus faible)

Il applique les MEMES regles que le robot MT5 valide en backtest sur l'EUR/USD (2024-2026) :
  - on suit la tendance (Daily et H4 dans le meme sens), pas de "corrections"
  - entree au 1er retour du prix dans un FVG / Order Block M15, apres une prise de liquidite
  - R/R minimum 1,5 ; SL = zone + 0,2 ATR (au moins 1 ATR) ; TP = liquidite la plus proche
  - pas d'entree a 10h (Paris) ; seulement pendant London (8h-11h) et New York (13h-16h)
  - SMT avec le GBP/USD : risque 1,5 % au lieu de 0,5 %
  - break-even a +1R (il te previent pour que tu deplaces ton SL)
  - pas d'entree de 14h15 a 15h00 (annonces US, 8h15-9h00 New York) ni le mercredi pendant la Fed
  - stop pour la journee apres 2 pertes
  - taille de position : levier maximum 30 (regle europeenne sur le forex)

Suivi de la journee :
  - en silence : plan du jour, ouverture / fin de Londres, ouverture de New York, annonce US,
    setup en preparation, liquidite prise, bilan du jour (16h), bilan de la semaine
  - avec sonnerie : SIGNAL, +1R (deplace ton SL), TP / SL / break-even, stop apres 2 pertes
Il tient un journal de chaque signal : c'est ta demo, sans ordinateur.
Il ne passe AUCUN ordre.
"""

import datetime as dt
import json
import os
import subprocess
import sys

import requests

# ====================================================
# 1. REGLAGES
# ====================================================
VERSION = 10                  # garde 10 : le journal des signaux est conserve
LABEL = "V12.1"
SYMBOL = "EUR/USD"
SMT_SYMBOL = "GBP/USD"        # SMT : on compare l'EUR/USD au GBP/USD (comme le robot MT5)
MARKET = "EUR/USD"
PIP = 0.0001
CAPITAL_EUR = 300             # pour calculer la taille de position conseillee
RISK_BASE = 0.5               # % du capital risque par trade
RISK_SMT = 1.5                # % du capital si le SMT confirme (valide en backtest)

PIV = {"D": 5, "H4": 5, "H1": 4, "M15": 3}
RETRACE_MIN = 0.25
ATR_LEN = 14
IMPULSE_FACTOR = 0.8
FVG_MIN_ATR = 0.10
EQ_TOL = 0.10
MEMORY_BARS = 20
MIN_RR = 1.5                  # backtest EUR/USD : 1,5
ENTRY_RR = 2.0
SL_BUFFER = 0.20              # backtest EUR/USD : 0,2 ATR (au lieu de 0,3)
MIN_SL_ATR = 1.0
ALLOW_CORR = False            # backtest : les corrections perdent sur l'EUR/USD
ALLOW_RETR = False
ANTI_ON = True
ANTI_MIN_RR = 2.0
FIRST_TOUCH = True            # backtest : seulement le 1er retour dans la zone
FMAX = 1 if FIRST_TOUCH else 3


def OBOK(ob):
    return (not ob["hit"]) if FIRST_TOUCH else True


ZONE_LOOKBACK = 8
RETEST_BARS = 16
MIN_TARGET_ATR = 0.5
SKIP_HOURS = (10,)            # backtest : les entrees de 10h perdent chaque annee
KILLZONES = [("London", 8 * 60, 11 * 60), ("New York", 13 * 60, 16 * 60)]   # heures de Paris
BE_R = 1.0
MAX_LOSS_DAY = 2              # robot MT5 : plus d'entree apres 2 pertes dans la journee
LEV_MAX = 30                  # robot MT5 V8.6 : levier maximum par position (forex, regle europeenne)
NEWS_NY = (8 * 60 + 15, 9 * 60)          # robot MT5 : pas d'entree 8h15-9h00 New York (14h15-15h00 Paris)
FOMC_NY = (13 * 60 + 45, 14 * 60 + 30)   # robot MT5 : le mercredi, pas d'entree 13h45-14h30 New York
SMT_LOOK = 40
SMT_RECENT = 8
NEWS_ON = True
NEWS_WINDOW_MIN = 30
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
BRIEF_AT = 7 * 60 + 30        # plan du jour : au 1er passage apres 7h30 (Paris)
SETUP_MAX_PER_DAY = 2
TZ_OFFSET_H = 1

TD_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MANUAL = os.environ.get("RUN_MODE", "") == "workflow_dispatch"
STATE_FILE = "state.json"
CHART_NOW = "chart_now.png"
CHART_PLAN = "chart_plan.png"

KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Maintenant"}, {"text": "🧭 Plan"}],
        [{"text": "📋 Tableau"}, {"text": "❓ Aide"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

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
    return "—" if x is None else f"{x:.5f}".replace(".", ",")


# Boutons toujours visibles en bas de Telegram : tu touches, le robot repond (au passage suivant).
KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Maintenant"}, {"text": "🧭 Plan"}],
        [{"text": "📋 Tableau"}, {"text": "❓ Aide"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}
HELP_TEXT = ("👋 3 boutons :\n"
             "📊 Maintenant : le graphique annoté + où on en est (étape, zone, aimants, annonces)\n"
             "🧭 Plan : les scénarios A et B avec probabilité, entrée, SL, TP et R/R\n"
             "📋 Tableau : le résumé épinglé en haut du chat\n\n"
             "🔔 Je te préviens tout seul AVANT le trade : zone atteinte, liquidité prise, CHoCH… "
             "puis le SIGNAL avec la note sur 5 ⭐.\n"
             "🛌 Le week-end, je me tais : le marché est fermé.")
ASK_LINE = "👇 Touche un bouton en bas pour que je te raconte la suite."


def send(text, silent=False):
    if not TG_TOKEN or not TG_CHAT:
        print("Telegram non configure. Message :\n" + text)
        return
    # Telegram refuse les messages de plus de 4096 caracteres : on coupe entre deux paragraphes.
    parts, cur = [], ""
    for block in text.split("\n\n"):
        add = (("\n\n" if cur else "") + block)
        if len(cur) + len(add) > 3900 and cur:
            parts.append(cur)
            cur = block
        else:
            cur += add
    parts.append(cur)
    for part in parts:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": part[:4096], "disable_web_page_preview": True, "disable_notification": silent,
                  "reply_markup": KEYBOARD},
            timeout=30,
        )
        if r.status_code != 200:
            print("Erreur Telegram :", r.status_code, r.text[:300])


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("symbol") != SYMBOL:
        # V9 : changement de marche (or -> EUR/USD) : on repart d'une memoire propre
        keep = {k: st[k] for k in ("dash_id", "tg_offset") if k in st}
        st = dict(keep, symbol=SYMBOL)
    return st


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


M15_EXTRA = 2000   # bougies M15 en plus (2e requete) pour avoir la meme memoire que l'indicateur (~7000)


def fetch(tf, size=None, end=None, symbol=None):
    interval, default_size, _ = INTERVALS[tf]
    params = {"symbol": symbol or SYMBOL, "interval": interval, "outputsize": size or default_size,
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
    ifvgBull = ifvgBear = brkBull = brkBear = None     # zones inversees (IFVG) et breaker blocks
    eqH = eqL = None                                   # derniers doubles sommets / doubles creux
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

        brkH, brkHT, brkHDone = lastHigh, lastHighT, highBroken     # niveaux casses = ceux d'AVANT le nouveau pivot
        brkL, brkLT, brkLDone = lastLow, lastLowT, lowBroken
        if ph is not None:
            oldHigh = lastHigh
            eq = lastHigh is not None and abs(ph - lastHigh) <= atr * EQ_TOL
            aBSL = max(ph, lastHigh) if eq else ph
            aBSLT = lastHighT if eq else bars[i]["t"]
            if eq:
                eqH = {"level": aBSL, "t": b["t"]}
            lastHigh, lastHighT, highBroken = ph, bars[i]["t"], False
        if pl is not None:
            oldLow = lastLow
            eq = lastLow is not None and abs(pl - lastLow) <= atr * EQ_TOL
            aSSL = min(pl, lastLow) if eq else pl
            aSSLT = lastLowT if eq else bars[i]["t"]
            if eq:
                eqL = {"level": aSSL, "t": b["t"]}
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
            if trend == 1 and not brkHDone and crossHigh:      # BOS haussier
                evL, evT, ev, highBroken = brkH, brkHT, 1, ph is None
                if lastLow is not None:
                    pL, pLT = lastLow, lastLowT
            elif trend == -1 and not brkLDone and crossLow:     # BOS baissier
                evL, evT, ev, lowBroken = brkL, brkLT, -1, pl is None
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
            if ns == 3:                       # FVG acheteur traverse en cloture -> IFVG vendeur
                ifvgBear = {"top": bull["top"], "bot": bull["bot"], "t": b["t"]}
            bull["state"] = max(bull["state"], ns)
        if not newBear and bear["bot"] is not None and bear["state"] < 3:
            ns = 3 if b["c"] > bear["top"] else 2 if b["h"] >= bear["top"] else 1 if b["h"] >= bear["bot"] else 0
            if ns == 3:                       # FVG vendeur traverse en cloture -> IFVG acheteur
                ifvgBull = {"top": bear["top"], "bot": bear["bot"], "t": b["t"]}
            bear["state"] = max(bear["state"], ns)

        if bob["bot"] is not None and b["c"] < bob["bot"]:      # OB acheteur casse -> breaker vendeur
            brkBear = {"top": bob["top"], "bot": bob["bot"], "t": b["t"]}
            bob = {"top": None, "bot": None, "t": None, "hit": False}
        if sob["top"] is not None and b["c"] > sob["top"]:      # OB vendeur casse -> breaker acheteur
            brkBull = {"top": sob["top"], "bot": sob["bot"], "t": b["t"]}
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
        "ifvgBull": ifvgBull, "ifvgBear": ifvgBear, "brkBull": brkBull, "brkBear": brkBear,
        "eqH": eqH, "eqL": eqL,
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
    for tf in ():                         # V10 : Daily/H4/H1 gardent tout leur historique (comme le robot MT5)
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
    bearIn = (fB["top"] is not None and fB["state"] < FMAX and h >= fB["bot"] and c <= fB["top"]) or \
             (oB["top"] is not None and OBOK(oB) and h >= oB["bot"] and c <= oB["top"])
    bullIn = (fU["top"] is not None and fU["state"] < FMAX and l <= fU["top"] and c >= fU["bot"]) or \
             (oU["top"] is not None and OBOK(oU) and l <= oU["top"] and c >= oU["bot"])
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
            return (f["top"] is not None and f["state"] < FMAX and b["l"] <= f["top"] and b["h"] >= f["bot"]) or \
                   (ob["top"] is not None and OBOK(ob) and b["l"] <= ob["top"] and b["h"] >= ob["bot"])
        f, ob = z["bear"], z["sob"]
        return (f["top"] is not None and f["state"] < FMAX and b["h"] >= f["bot"] and b["l"] <= f["top"]) or \
               (ob["top"] is not None and OBOK(ob) and b["h"] >= ob["bot"] and b["l"] <= ob["top"])

    def retest_now(side):
        z = S[k - 1]
        if side == 1:
            f, ob = z["bull"], z["bob"]
            return (f["top"] is not None and f["state"] < FMAX and l <= f["top"] and c >= f["bot"]) or \
                   (ob["top"] is not None and OBOK(ob) and l <= ob["top"] and c >= ob["bot"])
        f, ob = z["bear"], z["sob"]
        return (f["top"] is not None and f["state"] < FMAX and h >= f["bot"] and c <= f["top"]) or \
               (ob["top"] is not None and OBOK(ob) and h >= ob["bot"] and c <= ob["top"])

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
        if kind[s] == "CORRECTION" and not ALLOW_CORR:
            kind[s] = None
        if kind[s] == "RETRACEMENT H4" and not ALLOW_RETR:
            kind[s] = None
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
        plan[s] = {"zone": bullPoi if s == 1 else bearPoi, "kind": kind[s], "entry": c, "sl": sl, "tp": tp, "tp_src": tp_src, "rr": rr,
                   "ok": risk > 0 and rr >= MIN_RR and not blocked, "blocked": blocked, "obst": obst,
                   "retest": retest[s]}

    # --- Modele 2 (V7.5) : entree anticipee dans un FVG/OB H4, juste apres une prise de liquidite ---
    hi4, lo4 = leg(H4)
    pd4 = (c - lo4) / (hi4 - lo4) if hi4 is not None and lo4 is not None and hi4 - lo4 > 0 else None

    def in_h4(side):
        if side == 1:
            f, ob = H4["bull"], H4["bob"]
            return (f["top"] is not None and f["state"] < 3 and l <= f["top"] and c >= f["bot"]) or \
                   (ob["top"] is not None and l <= ob["top"] and c >= ob["bot"])
        f, ob = H4["bear"], H4["sob"]
        return (f["top"] is not None and f["state"] < 3 and h >= f["bot"] and c <= f["top"]) or \
               (ob["top"] is not None and h >= ob["bot"] and c <= ob["top"])

    def lvl_ok(x):
        return x is not None

    sslNow = M["bullAge"] <= 1 or any(hits[(tf, "S")] and lvl_ok(E[tf]["SSL"]) and c > E[tf]["SSL"] for tf in ("H1", "H4"))
    bslNow = M["bearAge"] <= 1 or any(hits[(tf, "B")] and lvl_ok(E[tf]["BSL"]) and c < E[tf]["BSL"] for tf in ("H1", "H4"))
    for s in (1, -1):
        if not ANTI_ON or (s in plan and plan[s]["ok"]) or H4["trend"] != s or D["trend"] == 0 or (pd4 is None and pdPos is None):
            continue
        if not in_h4(s) or not (sslNow if s == 1 else bslNow) or not ((c > o) if s == 1 else (c < o)):
            continue
        okH4 = pd4 is not None and ((pd4 <= 0.5) if s == 1 else (pd4 >= 0.5))
        okH1 = pdPos is not None and ((pdPos <= 0.5) if s == 1 else (pdPos >= 0.5))
        if not (okH4 or okH1):          # discount / premium du range H4 OU du range H1
            continue
        if s == 1:
            sl = min(min(b["l"] for b in m15[-3:]) - atr * SL_BUFFER, c - atr * MIN_SL_ATR)
            risk, tp = c - sl, nBSL
            if tp is None or tp <= c:
                continue
            rr = (tp - c) / risk
            obst = None
            for z in (bear["bot"] if bear["top"] is not None and bear["state"] < 3 else None, sob["bot"]):
                if z is not None and z > c and (obst is None or z < obst):
                    obst = z
            blocked = obst is not None and obst < tp and (obst - c) / risk < 1
        else:
            sl = max(max(b["h"] for b in m15[-3:]) + atr * SL_BUFFER, c + atr * MIN_SL_ATR)
            risk, tp = sl - c, nSSL
            if tp is None or tp >= c:
                continue
            rr = (c - tp) / risk
            obst = None
            for z in (bull["top"] if bull["top"] is not None and bull["state"] < 3 else None, bob["top"]):
                if z is not None and z < c and (obst is None or z > obst):
                    obst = z
            blocked = obst is not None and obst > tp and (c - obst) / risk < 1
        if rr >= ANTI_MIN_RR and not blocked:
            plan[s] = {"zone": (H4["bob"] if H4["bob"]["top"] is not None else H4["bull"]) if s == 1 else (H4["sob"] if H4["sob"]["top"] is not None else H4["bear"]), "kind": "ANTICIPÉ ZONE H4", "entry": c, "sl": sl, "tp": tp,
                       "tp_src": f"{'BSL' if s == 1 else 'SSL'} {nBSLs if s == 1 else nSSLs}", "rr": rr,
                       "ok": True, "blocked": False, "obst": obst, "retest": False, "anti": True}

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
        "h1bars": done["H1"], "atr": atr, "k": k,
        "brkUp": brkUp if bslBroken else None, "brkDn": brkDn if sslBroken else None,
    }



# ====================================================
# 5. OUTILS V10
# ====================================================
def paris_dt(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("Europe/Paris"))
    except Exception:
        return t + dt.timedelta(hours=TZ_OFFSET_H)


def hm(t):
    return paris_dt(t).strftime("%H:%M")


def ny_dt(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return t - dt.timedelta(hours=5)


def news_window(t):
    """Fenetres d'annonces du robot MT5 (heure de New York). Renvoie le texte ou None."""
    n = ny_dt(t)
    m = n.hour * 60 + n.minute
    if NEWS_NY[0] <= m < NEWS_NY[1]:
        return "annonces US : pas d'entrée de 14h15 à 15h00"
    if n.weekday() == 2 and FOMC_NY[0] <= m < FOMC_NY[1]:
        return "Fed (mercredi soir) : pas d'entrée"
    return None


def eur(x):
    return f"{x:.2f}".replace(".", ",") + " €"


def eur_s(x):
    return ("+" if x >= 0 else "−") + eur(abs(x))


def today_hist(st, t=None):
    d = paris_dt(t or now_utc()).date().isoformat()
    return [x for x in st.get("history", []) if x.get("dc") == d]


def losses_today(st):
    return sum(1 for x in today_hist(st) if x["why"] == "sl")


def fr(x, d=5):
    return "—" if x is None else f"{x:.{d}f}".replace(".", ",")


def frr(x):
    s = f"{x:+.1f}".replace(".", ",")
    return s.replace("-", "−")


def pips(d):
    return round(abs(d) / PIP)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("v") != VERSION or st.get("symbol") != SYMBOL:
        keep = {k: st[k] for k in ("tg_offset",) if k in st}
        st = dict(keep, v=VERSION, symbol=SYMBOL)
    return st


def _post(method, data=None, files=None, js=None):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data, files=files, json=js, timeout=60)
        if r.status_code != 200:
            print("Erreur Telegram :", r.status_code, r.text[:300])
        return r
    except Exception as ex:
        print("Telegram injoignable :", ex)


def send(text, silent=False):
    if not TG_TOKEN or not TG_CHAT:
        print("----- MESSAGE -----\n" + text + "\n-------------------")
        return
    _post("sendMessage", js={"chat_id": TG_CHAT, "text": text[:4096], "parse_mode": "HTML",
                             "disable_web_page_preview": True, "disable_notification": silent,
                             "reply_markup": KEYBOARD})


def send_photo(path, caption, silent=False):
    if not path or not os.path.exists(path):
        send(caption, silent)
        return
    if not TG_TOKEN or not TG_CHAT:
        print(f"----- PHOTO {path} -----\n" + caption + "\n-------------------")
        return
    cap, rest = caption, None
    if len(caption) > 1000:                       # Telegram : 1024 caracteres max sous une photo
        cut = caption.rfind("\n\n", 0, 1000)
        cap, rest = caption[:cut], caption[cut + 2:]
    with open(path, "rb") as f:
        _post("sendPhoto", data={"chat_id": TG_CHAT, "caption": cap, "parse_mode": "HTML",
                                 "disable_notification": silent, "reply_markup": json.dumps(KEYBOARD)},
              files={"photo": f})
    if rest:
        send(rest, True)


# ====================================================
# 6. CONTEXTE : SMT, range asiatique, annonces
# ====================================================
def smt_dir(m15, gbp):
    """Meme calcul que le robot MT5 : l'EUR/USD fait un nouveau plus bas (ou plus haut) recent,
    le GBP/USD non -> divergence SMT (1 = haussiere, -1 = baissiere, 0 = rien)."""
    if not gbp or len(m15) < SMT_LOOK:
        return 0
    g = {b["t"]: b for b in gbp}
    seg = m15[-SMT_LOOK:]
    eR, eP, gR, gP = [], [], [], []
    for j, b in enumerate(seg):
        o = g.get(b["t"])
        if o is None:
            continue
        rec = j >= SMT_LOOK - SMT_RECENT
        (eR if rec else eP).append(b)
        (gR if rec else gP).append(o)
    if len(eR) + len(eP) < SMT_LOOK // 2 or not eR or not eP:
        return 0
    bull = min(x["l"] for x in eR) < min(x["l"] for x in eP) and min(x["l"] for x in gR) >= min(x["l"] for x in gP)
    bear = max(x["h"] for x in eR) > max(x["h"] for x in eP) and max(x["h"] for x in gR) <= max(x["h"] for x in gP)
    return 1 if bull and not bear else -1 if bear and not bull else 0


def asia_range(m15, now):
    """Range asiatique du jour (1h-7h Paris) et s'il a ete pris depuis 7h."""
    day = paris_dt(now).date()
    asia, after = [], []
    for b in m15:
        p = paris_dt(b["t"])
        if p.date() != day:
            continue
        m = p.hour * 60 + p.minute
        if 60 <= m < 7 * 60:
            asia.append(b)
        elif m >= 7 * 60:
            after.append(b)
    if len(asia) < 12:
        return None
    hi, lo = max(b["h"] for b in asia), min(b["l"] for b in asia)
    return {"hi": hi, "lo": lo, "t0": asia[0]["t"], "t1": asia[-1]["t"],
            "sweptLo": any(b["l"] < lo for b in after), "sweptHi": any(b["h"] > hi for b in after)}


def news_events(st):
    cal = st.get("cal") or {}
    fresh = cal.get("at") and dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(cal["at"]) < dt.timedelta(hours=6)
    if NEWS_ON and not fresh:
        try:
            r = requests.get(NEWS_URL, timeout=20, headers={"User-Agent": "robot-ict"})
            evs = []
            for e in r.json():
                if e.get("country") not in ("USD", "EUR") or e.get("impact") != "High":
                    continue
                t = dt.datetime.fromisoformat(e["date"]).astimezone(dt.timezone.utc)
                evs.append({"t": t.isoformat(), "title": f"{e.get('country')} · {e.get('title', 'Annonce')}"})
            cal = {"at": now_utc().isoformat(), "events": evs}
            st["cal"] = cal
        except Exception as ex:
            print("Calendrier indisponible :", ex)
    return [{"t": dt.datetime.fromisoformat(e["t"]), "title": e["title"]} for e in cal.get("events", [])]


def news_now(st, t):
    for e in news_events(st):
        if abs((e["t"] - t).total_seconds()) <= NEWS_WINDOW_MIN * 60:
            return e
    return None


def news_today(st, t):
    d = paris_dt(t).date()
    return [e for e in news_events(st) if paris_dt(e["t"]).date() == d]


# ====================================================
# 7. LES 4 ETAPES
# ====================================================
ARROW = {1: "▲", -1: "▼", 0: "—"}
SENS = {1: "achat", -1: "vente"}


def bias(a):
    """1 = on cherche des achats, -1 = des ventes, 0 = pas de tendance claire."""
    D, H4 = a["E"]["D"]["trend"], a["E"]["H4"]["trend"]
    return D if D != 0 and D == H4 else 0


def fresh_zone(a, s):
    """Zone M15 encore vierge dans le bon sens (FVG ou OB), ou None."""
    M = a["E"]["M15"]
    f, ob = (M["bull"], M["bob"]) if s == 1 else (M["bear"], M["sob"])
    cands = []
    if f["top"] is not None and f["state"] < FMAX:
        cands.append(dict(f, name="FVG"))
    if ob["top"] is not None and OBOK(ob):
        cands.append(dict(ob, name="OB"))
    if not cands:
        return None
    c = a["c"]
    return min(cands, key=lambda z: abs((z["top"] + z["bot"]) / 2 - c))


def liq_taken(a, s, ar):
    """Liquidite prise du bon cote : (vrai/faux, niveau, texte)."""
    M, H1 = a["E"]["M15"], a["E"]["H1"]
    if s == 1:
        if ar and ar["sweptLo"]:
            return True, ar["lo"], "sous le range asiatique"
        tk = M["takenS"] if a["recentSsl"] else None
        if tk is None and H1["bullAge"] <= MEMORY_BARS:
            tk = H1["takenS"]
        if a["recentSsl"] and tk:
            return True, tk["level"], "sous un ancien creux"
        return False, (ar["lo"] if ar else a["E"]["M15"]["SSL"]), None
    if ar and ar["sweptHi"]:
        return True, ar["hi"], "au-dessus du range asiatique"
    tk = M["takenB"] if a["recentBsl"] else None
    if tk is None and H1["bearAge"] <= MEMORY_BARS:
        tk = H1["takenB"]
    if a["recentBsl"] and tk:
        return True, tk["level"], "au-dessus d'un ancien sommet"
    return False, (ar["hi"] if ar else a["E"]["M15"]["BSL"]), None


def blockers(st, a, t):
    """Raisons d'attendre meme si tout est pret (heure, annonce, trade deja en cours)."""
    out = []
    m = paris_minutes(t)
    if not killzone_now(t):
        out.append("hors des heures de trading (8h–11h, 13h–16h)")
    elif m // 60 in SKIP_HOURS:
        out.append("pas d'entrée à 10h (trop de pièges à cette heure)")
    nw = news_window(t)
    if nw:
        out.append(nw)
    if losses_today(st) >= MAX_LOSS_DAY:
        out.append(f"{MAX_LOSS_DAY} pertes aujourd'hui : stop jusqu'à demain")
    if st.get("trade"):
        out.append("un trade est déjà en cours")
    return out


def steps(st, a, ctx):
    """Renvoie la liste des 4 etapes pour le sens recherche : (etat, titre, detail).
    etat : 'ok', 'wait', 'todo', 'no'."""
    s = ctx["side"]
    E = a["E"]
    out = []
    if s == 0:
        D, H4 = E["D"]["trend"], E["H4"]["trend"]
        if D == 0:
            why = "le Daily n'a pas de tendance claire"
        elif H4 == 0:
            why = "le H4 n'a pas de tendance claire"
        else:
            why = f"Daily {ARROW[D]} mais H4 {ARROW[H4]} : sens opposés"
        out.append(("no", "Tendance", why))
        out += [("todo", "Liquidité", ""), ("todo", "Zone", ""), ("todo", "Signal", "")]
        return out
    out.append(("ok", "Tendance", f"Daily et H4 {'montent' if s == 1 else 'baissent'}"))
    pd = a["pdPos"]
    pct = "" if pd is None else f" ({max(0, min(100, round(pd * 100)))} %)"
    if a["pdOk"][s]:
        out.append(("ok", "Bon prix", ("en bas du mouvement" if s == 1 else "en haut du mouvement") + pct))
    else:
        out.append(("wait", "Bon prix", ("on attend que le prix redescende" if s == 1 else "on attend que le prix remonte") + pct))
    z = ctx["zone"]
    if a["inZone"][s] or a["zoneRecent"][s]:
        out.append(("ok", "Zone", "le prix est revenu dans la zone M15"))
    elif z is not None:
        dist = abs(((z["top"] + z["bot"]) / 2) - a["c"]) / a["atr"]
        state = "wait" if dist <= 3 else "todo"
        out.append((state, "Zone", f"{z['name']} M15 vierge {fr(z['bot'])} – {fr(z['top'])}"))
    else:
        out.append(("todo", "Zone", "pas encore de zone M15 propre"))
    p = a["plan"].get(s)
    blk = blockers(st, a, a["bar"]["t"] + dt.timedelta(minutes=15))
    if p and p["ok"] and not blk and out[1][0] == "ok":
        out.append(("ok", "Signal", "toutes les conditions sont réunies"))
    elif p and p["ok"]:
        out.append(("wait", "Signal", blk[0] if blk else "prix pas encore bien placé"))
    else:
        out.append(("todo", "Signal", "attend une cassure M15 dans le bon sens"))
    return out


def context(st, a, gbp):
    t = a["bar"]["t"]
    s = bias(a)
    ctx = {"side": s, "asia": asia_range(a["m15"], now_utc()), "smt": smt_dir(a["m15"], gbp)}
    ctx["zone"] = fresh_zone(a, s) if s else None
    ctx["steps"] = steps(st, a, ctx)
    ctx["n_ok"] = sum(1 for x in ctx["steps"] if x[0] == "ok")
    return ctx


def quality(a, s, ctx, p):
    n = 1                                         # tendance alignee (deja exige)
    n += 1 if liq_taken(a, s, ctx["asia"])[0] else 0
    n += 1 if ctx["smt"] == s else 0
    pd = a["pdPos"]
    n += 1 if pd is not None and ((s == 1 and pd <= 0.35) or (s == -1 and pd >= 0.65)) else 0
    n += 1 if p["rr"] >= 2.0 else 0
    return max(1, min(5, n))


def lots(risk_pct, sl_dist):
    eur = CAPITAL_EUR * risk_pct / 100
    per_lot = pips(sl_dist) * 10 / 1.08              # 1 lot EUR/USD = 10 $ par pip ≈ 9,3 €
    lot = eur / per_lot if per_lot > 0 else 0
    lot = min(lot, CAPITAL_EUR * LEV_MAX / 100000)   # levier max 30 : 1 lot = 100 000 €
    lot = max(0.01, int(lot * 100) / 100)
    return lot, lot * per_lot


def eur_of(lot, dist):
    return lot * pips(dist) * 10 / 1.08


# ====================================================
# 8. GRAPHIQUE
# ====================================================
BG, PANEL, GRID = "#0f141a", "#161c24", "#1c232d"
UP, DN, TXT, SUB, MUTED = "#26a69a", "#ef5350", "#e6e8eb", "#9aa3ad", "#5d6570"
GOLD, BLUE = "#ffb74d", "#7986cb"


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def make_chart(a, ctx, sig=None, path=CHART_NOW):
    plt = _plt()
    from matplotlib.patches import Rectangle, FancyBboxPatch
    m15 = a["m15"]
    atr = a["atr"]
    ar = ctx["asia"]
    N = 44
    if ar:
        k0 = next((i for i, b in enumerate(m15) if b["t"] >= ar["t0"]), len(m15) - N)
        N = max(N, min(72, len(m15) - k0 + 2))
    bars = m15[-N:]
    t0 = bars[0]["t"]
    # filtre des pics aberrants (mauvaise donnee) : la bougie est ramenee a une taille normale
    clean = []
    for b in bars:
        b = dict(b)
        lim = 6 * atr
        if b["h"] - max(b["o"], b["c"]) > lim:
            b["h"] = max(b["o"], b["c"]) + atr
        if min(b["o"], b["c"]) - b["l"] > lim:
            b["l"] = min(b["o"], b["c"]) - atr
        clean.append(b)
    bars = clean
    n = len(bars)
    X = {b["t"]: i for i, b in enumerate(bars)}

    def xi(t):
        if t in X:
            return X[t]
        if t < t0:
            return 0
        return min(range(n), key=lambda i: abs((bars[i]["t"] - t).total_seconds()))

    fig = plt.figure(figsize=(12, 7.2), dpi=110)
    fig.patch.set_facecolor(BG)
    ax = fig.add_axes([0.02, 0.17, 0.80, 0.70])
    ax.set_facecolor(BG)
    lo = min(b["l"] for b in bars)
    hi = max(b["h"] for b in bars)
    levels = []
    s = ctx["side"]
    for i, b in enumerate(bars):
        col = UP if b["c"] >= b["o"] else DN
        ax.vlines(i, b["l"], b["h"], color=col, lw=1)
        ax.add_patch(Rectangle((i - 0.32, min(b["o"], b["c"])), 0.64, max(abs(b["c"] - b["o"]), atr * 0.02), color=col, lw=0))
    xr = n + 1.5
    # range asiatique
    if ar and ar["t1"] >= t0:
        x0, x1 = xi(ar["t0"]), xi(ar["t1"])
        ax.add_patch(Rectangle((x0 - 0.5, ar["lo"]), x1 - x0 + 1, ar["hi"] - ar["lo"], color=BLUE, alpha=0.12, lw=0))
        ax.text(x0, ar["hi"] + atr * 0.12, "Range Asie", color="#9fa8da", fontsize=9)
        ax.hlines([ar["lo"], ar["hi"]], x1 + 0.5, xr, color="#9fa8da", lw=0.7, ls=":", alpha=0.6)
    num = 1

    def badge(x, y, k, col):
        ax.text(x, y, str(k), color=BG, fontsize=8.5, fontweight="bold", ha="center", va="center",
                bbox=dict(boxstyle="circle,pad=0.25", fc=col, ec="none"), zorder=6)

    # liquidite prise
    if s:
        ok, lvl, where = liq_taken(a, s, ar)
        if ok and lvl is not None and lo - 4 * atr < lvl < hi + 4 * atr:
            ext = [i for i, b in enumerate(bars) if (b["l"] < lvl if s == 1 else b["h"] > lvl)]
            xs = ext[0] if ext else n - 1
            ys = bars[xs]["l"] if s == 1 else bars[xs]["h"]
            ax.hlines(lvl, max(0, xs - 10), xr, color=GOLD, lw=0.9, ls="--", alpha=0.8)
            badge(xs, ys - atr * 0.45 * s, num, GOLD)
            ax.text(xs + 0.8, ys - atr * 0.45 * s, "liquidité prise", color=GOLD, fontsize=9, va="center")
            levels.append(lvl)
            num += 1
    # zone M15
    z = (sig or {}).get("zone") or ctx["zone"]
    if z and z.get("top") is not None and lo - 4 * atr < z["top"] and z["bot"] < hi + 4 * atr:
        col = UP if s >= 0 else DN
        xz = xi(z["t"]) if z.get("t") else n - 8
        ax.add_patch(Rectangle((xz - 0.5, z["bot"]), xr - xz, z["top"] - z["bot"], color=col, alpha=0.22, lw=0))
        badge(xz + 0.3, z["top"] + atr * 0.35 if s == 1 else z["bot"] - atr * 0.35, num, col)
        ax.text(xz + 1.1, z["top"] + atr * 0.35 if s == 1 else z["bot"] - atr * 0.35,
                f"{z.get('name', 'zone')} M15 {'acheteur' if s == 1 else 'vendeur'}", color=col, fontsize=9, va="center")
        levels += [z["top"], z["bot"]]
    # niveaux du trade ou prix actuel
    tags = []
    if sig:
        e, sl, tp = sig["entry"], sig["sl"], sig["tp"]
        ax.add_patch(Rectangle((n - 0.5, min(e, tp)), xr - n + 0.5, abs(tp - e), color=UP, alpha=0.10, lw=0))
        ax.add_patch(Rectangle((n - 0.5, min(e, sl)), xr - n + 0.5, abs(e - sl), color=DN, alpha=0.10, lw=0))
        for y, lab, col, ls in ((tp, f"TP  {fr(tp)}", UP, "--"), (e, f"ENTRÉE  {fr(e)}", "#e6e6e6", "-"), (sl, f"SL  {fr(sl)}", DN, "--")):
            ax.hlines(y, 0, xr, color=col, lw=1.1, ls=ls, alpha=0.9)
            tags.append((y, lab, col))
        levels += [e, sl, tp]
    else:
        tags.append((a["c"], f"prix  {fr(a['c'])}", "#cfd8dc"))
        ax.hlines(a["c"], 0, xr, color="#cfd8dc", lw=0.7, ls=":", alpha=0.6)
    # etiquettes a droite (jamais l'une sur l'autre)
    ys = sorted(levels + [lo, hi])
    ymin, ymax = min(ys), max(ys)
    pad = (ymax - ymin) * 0.08 + atr * 0.3
    ax.set_ylim(ymin - pad, ymax + pad)
    gap = (ymax - ymin + 2 * pad) * 0.055
    placed = []
    for y, lab, col in sorted(tags, key=lambda x: -x[0]):
        yy = y
        for p in placed:
            if abs(yy - p) < gap:
                yy = p - gap
        placed.append(yy)
        ax.annotate(lab, xy=(xr, y), xytext=(xr + 0.8, yy), color=BG, fontsize=10, fontweight="bold", va="center",
                    bbox=dict(boxstyle="round,pad=0.35", fc=col, ec="none"), annotation_clip=False,
                    arrowprops=dict(arrowstyle="-", color=col, lw=0.8) if yy != y else None)
    ax.set_xlim(-1, xr)
    ticks = [i for i, b in enumerate(bars) if paris_dt(b["t"]).minute == 0 and paris_dt(b["t"]).hour % 2 == 0]
    ax.set_xticks(ticks)
    ax.set_xticklabels([paris_dt(bars[i]["t"]).strftime("%Hh") for i in ticks], color=MUTED, fontsize=8)
    ax.set_yticks([])
    ax.tick_params(length=0)
    ax.grid(axis="x", color=GRID, lw=0.6)
    for sp in ax.spines.values():
        sp.set_visible(False)
    # en-tete
    stamp = paris_dt(a["bar"]["t"] + dt.timedelta(minutes=15)).strftime("%d/%m · %H:%M")
    fig.text(0.02, 0.945, f"EUR/USD  ·  M15", color=TXT, fontsize=17, fontweight="bold")
    fig.text(0.98, 0.945, stamp, color=SUB, fontsize=10, ha="right")
    if sig:
        sub = f"{'ACHAT' if sig['side'] == 1 else 'VENTE'}  ·  {'★' * sig['stars']}{'☆' * (5 - sig['stars'])}  ·  R/R {frr(sig['rr'])[1:]}"
        col = UP if sig["side"] == 1 else DN
    elif s:
        sub, col = f"On cherche des {SENS[s]}s  ·  étape {min(ctx['n_ok'] + 1, 4)}/4", UP if s == 1 else DN
    else:
        sub, col = "Pas de tendance claire  ·  on observe", SUB
    fig.text(0.02, 0.905, sub, color=col, fontsize=11.5, fontweight="bold")
    # les 4 etiquettes
    colors = {"ok": ("#1f4d45", "#7fe0cf", "✓"), "wait": ("#4d3d1f", GOLD, "…"), "todo": ("#232a33", MUTED, "·"),
              "no": ("#4d2326", "#ff8a80", "✗")}
    w, gapx, x = 0.225, 0.017, 0.02
    for k, (state, title, detail) in enumerate(ctx["steps"], 1):
        fc, tc, ic = colors[state]
        fig.patches.append(FancyBboxPatch((x, 0.035), w, 0.085, boxstyle="round,pad=0.004,rounding_size=0.012",
                                          transform=fig.transFigure, fc=fc, ec="none"))
        fig.text(x + 0.012, 0.093, f"{k}. {title}  {ic}", color=tc, fontsize=10.5, fontweight="bold")
        d = detail if len(detail) <= 34 else detail[:33] + "…"
        fig.text(x + 0.012, 0.055, d, color=SUB if state != "todo" else MUTED, fontsize=8.2)
        x += w + gapx
    fig.savefig(path, facecolor=BG)
    plt.close(fig)
    return path


# ====================================================
# 9. MESSAGES
# ====================================================
ICON = {"ok": "✅", "wait": "⏳", "todo": "⬜", "no": "⛔"}


def steps_lines(ctx):
    return "\n".join(f"{ICON[stt]} <b>{t}</b> · {esc(d)}" if d else f"{ICON[stt]} <b>{t}</b>"
                     for stt, t, d in ctx["steps"])


def trend_line(a):
    E = a["E"]
    w = lambda x: {1: "▲", -1: "▼", 0: "sans tendance"}[x]
    return f"Daily {w(E['D']['trend'])} · H4 {w(E['H4']['trend'])} · H1 {w(E['H1']['trend'])}"


def target_of(a, s):
    if s == 1:
        return a["nBSL"], a["nBSLs"]
    if s == -1:
        return a["nSSL"], a["nSSLs"]
    return None, ""


def brief_text(st, a, ctx):
    s = ctx["side"]
    L = ["☀️ <b>EUR/USD · plan du jour</b>", "", f"Tendance : {trend_line(a)}"]
    if s:
        L.append(f"👉 On cherche des <b>{SENS[s]}s</b> : on suit le Daily et le H4.")
        tg, src = target_of(a, s)
        if tg:
            L.append(f"🎯 Cible probable : {fr(tg)} (liquidité {src} {'au-dessus' if s == 1 else 'en dessous'})")
    else:
        L.append(f"👉 {esc(ctx['steps'][0][2]).capitalize()} : <b>journée d'observation</b>, je ne chercherai pas de trade.")
    ar = ctx["asia"]
    if ar:
        L.append(f"🌙 Range asiatique : {fr(ar['lo'], 4)} – {fr(ar['hi'], 4)}")
        if s:
            L.append(f"   Idéal : que Londres aille d'abord piéger {'sous' if s == 1 else 'au-dessus de'} "
                     f"{fr(ar['lo'] if s == 1 else ar['hi'], 4)}, puis reparte dans notre sens.")
    ev = news_today(st, now_utc())
    if ev:
        L.append("📅 " + " · ".join(f"{hm(e['t'])} {esc(e['title'])}" for e in ev))
    L += ["", "⏰ Je cherche entre 8h et 11h, puis 13h et 16h.",
          "Pas d'entrée à 10h, ni de 14h15 à 15h00 (annonces US)."]
    return "\n".join(L)


def status_text(st, a, ctx, title="📊 <b>EUR/USD · où on en est</b>"):
    s = ctx["side"]
    L = [title, f"{trend_line(a)} · prix {fr(a['c'])}", ""]
    L.append(steps_lines(ctx))
    tr = st.get("trade")
    if tr:
        L += ["", f"📌 Trade en cours : {SENS[tr['side']]} à {fr(tr['entry'])} · SL {fr(tr['sl_cur'])} · TP {fr(tr['tp'])}"]
    elif s and ctx["n_ok"] < 4:
        nxt = next((x for x in ctx["steps"] if x[0] != "ok"), None)
        if nxt:
            L += ["", f"👉 Prochaine étape : <b>{nxt[1].lower()}</b>"]
    return "\n".join(L)


def setup_text(a, ctx):
    s = ctx["side"]
    miss = [x for x in ctx["steps"] if x[0] != "ok"]
    L = [f"👀 <b>EUR/USD · {SENS[s]} en préparation</b> (pas encore d'entrée)", "", steps_lines(ctx)]
    ok, lvl, where = liq_taken(a, s, ctx["asia"])
    if ok:
        L.append(f"✅ Liquidité prise {where} ({fr(lvl)})")
    if miss:
        L += ["", f"⏳ Il manque : {esc(miss[0][2] or miss[0][1].lower())}"]
    L.append("❌ N'entre pas avant le signal")
    return "\n".join(L)


def eur_(x):
    return eur(x)


def signal_text(a, ctx, sig):
    s = sig["side"]
    e, sl, tp = sig["entry"], sig["sl"], sig["tp"]
    risk = abs(e - sl)
    lot, eur = lots(sig["risk_pct"], risk)
    why = []
    E = a["E"]
    why.append(f"Daily et H4 {'montent' if s == 1 else 'baissent'} : on suit la tendance")
    ok, lvl, where = liq_taken(a, s, ctx["asia"])
    if ok:
        why.append(f"Liquidité prise {where} ({fr(lvl)}) : {'vendeurs' if s == 1 else 'acheteurs'} piégés")
    why.append(f"Le prix est {'en bas' if s == 1 else 'en haut'} du mouvement H1 : {'pas cher pour acheter' if s == 1 else 'cher pour vendre'}")
    z = sig.get("zone") or {}
    if sig["kind"].startswith("ANTICIP"):
        why.append("Le prix est dans une grosse zone H4 et réagit")
    else:
        why.append(f"Le prix revient dans un {z.get('name', 'FVG/OB')} M15 jamais touché")
    if ctx["smt"] == s:
        why.append(f"SMT : l'EUR/USD fait un {'plus bas' if s == 1 else 'plus haut'}, le GBP/USD non")
    nums = "①②③④⑤"
    L = [f"{'🟢' if s == 1 else '🔴'} <b>{'ACHAT' if s == 1 else 'VENTE'} EUR/USD</b> · {'★' * sig['stars']}{'☆' * (5 - sig['stars'])}",
         "",
         f"<b>Entrée</b>  {fr(e)}",
         f"<b>SL</b>  {fr(sl)} · {pips(risk)} pips",
         f"<b>TP</b>  {fr(tp)} · {frr(sig['rr'])}R",
         f"<b>Taille</b>  {str(lot).replace('.', ',')} lot · risque {eur_(eur)} · gain visé {eur_(eur_of(lot, abs(tp - e)))}",
         f"<b>Risque</b>  {str(sig['risk_pct']).replace('.', ',')} % du capital" + (" (SMT confirmé)" if sig["risk_pct"] == RISK_SMT else ""),
         "", "<b>Pourquoi</b>"]
    L += [f"{nums[i]} {esc(w)}" for i, w in enumerate(why)]
    be = e + risk * BE_R * s
    L += ["", "<b>Gestion</b>", f"À +1R ({fr(be)}), je te dis de passer le SL au prix d'entrée.",
          "Au TP, s'il reste une liquidité H1 devant, je te dirai de ne pas fermer et de viser la suivante.",
          "", "<i>Vérifie le prix chez ton courtier avant d'entrer.</i>"]
    return "\n".join(L)


HELP_TEXT = ("❓ <b>Comment je marche</b>\n\n"
             "Je suis les règles du robot testé sur 3 ans d'EUR/USD. Un trade se construit en 4 étapes :\n"
             "1️⃣ <b>Tendance</b> : Daily et H4 dans le même sens\n"
             "2️⃣ <b>Bon prix</b> : on achète en bas du mouvement, on vend en haut\n"
             "3️⃣ <b>Zone</b> : il revient dans une zone M15 jamais touchée (FVG ou OB)\n"
             "4️⃣ <b>Signal</b> : il casse dans notre sens → entrée, SL, TP\n"
             "⭐ Bonus : une liquidité prise juste avant (les traders piégés) et un SMT avec le GBP/USD.\n\n"
             "🔕 En silence : plan du jour, ouvertures et fins de session, annonce US, setup en préparation, "
             "liquidité prise, bilan du jour (16h) et de la semaine.\n"
             "🔔 Avec sonnerie : le signal, +1R (déplace ton SL), TP / SL / break-even, stop après 2 pertes.\n\n"
             "🚀 TP suivant : au TP, s'il reste une liquidité H1 devant, je te dis de ne pas fermer, "
             "SL au prix d'entrée, nouvelle cible.\n\n"
             "📊 Maintenant : l'analyse complète (structure, niveaux, obstacles, bascules, scénarios) · "
             "🧭 Plan : le plan du jour · 📋 Tableau : mes résultats")


def table_text(st):
    H = st.get("history", [])
    L = ["📋 <b>Mes résultats (journal)</b>", ""]
    if not H:
        L.append("Pas encore de signal terminé (1 à 3 signaux par semaine en moyenne).")
    else:
        w = sum(1 for x in H if x["r"] > 0.05)
        lo = sum(1 for x in H if x["r"] < -0.05)
        tot = sum(x["r"] for x in H)
        pct = sum(x["r"] * x.get("risk", RISK_BASE) for x in H)
        L.append(f"Signaux : {len(H)} · ✅ {w} · ❌ {lo} · ➖ {len(H) - w - lo}")
        L.append(f"Total : <b>{frr(tot)}R</b> (≈ {frr(pct)} % du capital)")
        L.append("")
        for x in H[-5:][::-1]:
            ic = "✅" if x["r"] > 0.05 else "❌" if x["r"] < -0.05 else "➖"
            L.append(f"{ic} {x['day']} · {SENS[x['side']]} · {frr(x['r'])}R")
    tr = st.get("trade")
    if tr:
        L += ["", f"📌 En cours : {SENS[tr['side']]} à {fr(tr['entry'])} · SL {fr(tr['sl_cur'])} · TP {fr(tr['tp'])}"]
    return "\n".join(L)


# ====================================================
# 10. JOURNAL (suivi des signaux comme un vrai trade)
# ====================================================
def open_trade(st, sig, t):
    lot, _ = lots(sig["risk_pct"], abs(sig["entry"] - sig["sl"]))
    st["trade"] = {"side": sig["side"], "entry": sig["entry"], "sl": sig["sl"], "sl_cur": sig["sl"], "tp": sig["tp"],
                   "risk": sig["risk_pct"], "t": t.isoformat(), "be": False, "kind": sig["kind"], "lot": lot}


def close_trade(st, exitp, why):
    tr = st.pop("trade")
    r = round((exitp - tr["entry"]) * tr["side"] / abs(tr["entry"] - tr["sl"]), 2)
    t = dt.datetime.fromisoformat(tr["t"])
    lot = tr.get("lot") or lots(tr["risk"], abs(tr["entry"] - tr["sl"]))[0]
    money = lot * (exitp - tr["entry"]) * tr["side"] / PIP * 10 / 1.08
    st.setdefault("history", []).append({"t": tr["t"], "day": f"{JOURS[paris_dt(t).weekday()]} {paris_dt(t).strftime('%d/%m')}",
                                         "side": tr["side"], "r": round(r, 2), "risk": tr["risk"], "why": why,
                                         "eur": round(money, 2), "dc": paris_dt(now_utc()).date().isoformat()})
    st["history"] = st["history"][-200:]
    head = {"tp": "✅ <b>TP TOUCHÉ</b>", "sl": "❌ <b>SL TOUCHÉ</b>", "be": "➖ <b>SORTI AU BREAK-EVEN</b>",
            "ven": "⏹ <b>FERMÉ AVANT LE WEEK-END</b>"}[why]
    L = [f"{head} · {eur_s(money)}  ({frr(r)} R)",
         f"{'Achat' if tr['side'] == 1 else 'Vente'} {fr(tr['entry'])} → {fr(exitp)}"]
    if why == "ven":
        L.append("👉 Ferme ta position maintenant si elle est encore ouverte.")
    if why == "be" and tr.get("next_n"):
        L.append("Le premier TP avait été atteint, mais le prix n'est pas allé jusqu'à la liquidité suivante. "
                 "Ça arrive : sur 3 ans de backtest, cette règle rapporte quand même plus (+17 %).")
    if why == "sl" and losses_today(st) >= MAX_LOSS_DAY:
        L += ["", f"🛑 <b>STOP POUR AUJOURD'HUI</b> · {MAX_LOSS_DAY}e perte",
              "Je ne cherche plus rien jusqu'à demain (même règle que le robot MT5)."]
    elif why in ("tp", "be", "sl"):
        L.append("Le trade est fini. Prochain trade seulement sur un nouveau signal.")
    log_event(st, f"trade fermé : {head.split('<b>')[1].split('</b>')[0].lower()} {eur_s(money)}")
    send("\n".join(L), silent=False)


def track_trade(st, a):
    tr = st.get("trade")
    if not tr:
        return
    t0 = dt.datetime.fromisoformat(tr["t"])
    last = dt.datetime.fromisoformat(tr.get("seen", tr["t"]))
    s, e = tr["side"], tr["entry"]
    risk = abs(e - tr["sl"])
    for b in a["m15"]:
        if b["t"] < t0 or b["t"] < last:
            continue
        tr["seen"] = (b["t"] + dt.timedelta(minutes=15)).isoformat()
        hit_sl = b["l"] <= tr["sl_cur"] if s == 1 else b["h"] >= tr["sl_cur"]
        hit_tp = b["h"] >= tr["tp"] if s == 1 else b["l"] <= tr["tp"]
        if hit_sl:                                 # prudent : si les deux dans la meme bougie, on compte le SL
            close_trade(st, tr["sl_cur"], "be" if tr["be"] else "sl")
            return
        # V12 : TP suivant (robot MT5 V9.2) : a 95 % du chemin, s'il y a une autre liquidite H1 devant, on continue
        tp_dist = (tr["tp"] - e) * s
        far = b["h"] if s == 1 else b["l"]
        if tp_dist > 0 and (far - e) * s >= NEXT_TRIG * tp_dist:
            nxt = next_liq(a["h1bars"], s, tr["tp"] + s * 0.3 * risk, NEXT_MAX_R * risk, upto=b["t"] + dt.timedelta(minutes=15))
            if nxt is not None:
                old = tr["tp"]
                tr["tp"] = nxt
                if (e - tr["sl_cur"]) * s > 0:
                    tr["sl_cur"] = e
                tr["be"] = True
                tr["next_n"] = tr.get("next_n", 0) + 1
                log_event(st, f"TP {fr(old)} atteint, on continue vers {fr(nxt)}")
                send(f"🚀 <b>TP ATTEINT · ON CONTINUE</b>\n"
                     f"Le prix arrive à {fr(old)}, mais une autre liquidité H1 est devant : <b>{fr(nxt)}</b> "
                     f"(+{pips(nxt - old)} pips).\n"
                     f"👉 <b>Ne ferme pas.</b> Déplace ton TP à <b>{fr(nxt)}</b>\n"
                     f"👉 SL au prix d'entrée <b>{fr(e)}</b> (si ce n'est pas déjà fait)\n"
                     f"Au pire tu sors à zéro, au mieux tu prends la liquidité suivante (règle validée en backtest).",
                     silent=False)
                continue
        if hit_tp:
            close_trade(st, tr["tp"], "tp")
            return
        if not tr["be"] and (b["h"] >= e + risk * BE_R if s == 1 else b["l"] <= e - risk * BE_R):
            tr["be"], tr["sl_cur"] = True, e
            gain = (tr.get("lot") or 0.01) * pips(risk * BE_R) * 10 / 1.08
            send(f"🛡️ <b>+1R ATTEINT · déplace ton SL</b>\n"
                 f"Prix : {fr(a['c'])} · gain en cours ≈ {eur_s(gain)}\n"
                 f"👉 Mets ton SL à <b>{fr(e)}</b> (ton prix d'entrée)\n"
                 f"Le trade ne peut plus perdre.", silent=False)
    p = paris_dt(now_utc())
    if p.weekday() == 4 and p.hour >= 21:
        close_trade(st, a["c"], "ven")


def weekly_report(st):
    now = now_utc()
    p = paris_dt(now)
    key = p.strftime("%G-W%V")
    if p.weekday() != 6 or p.hour < 17 or st.get("report") == key:
        return
    st["report"] = key
    H = st.get("history", [])
    since = now - dt.timedelta(days=7)
    W = [x for x in H if dt.datetime.fromisoformat(x["t"]) > since]
    L = ["📊 <b>Bilan de la semaine · EUR/USD</b>", ""]
    if not W:
        L.append("Aucun signal cette semaine.")
    else:
        w = sum(1 for x in W if x["r"] > 0.05)
        lo = sum(1 for x in W if x["r"] < -0.05)
        tot = sum(x["r"] for x in W)
        pct = sum(x["r"] * x.get("risk", RISK_BASE) for x in W)
        L.append(f"Signaux : {len(W)} · ✅ {w} · ❌ {lo} · ➖ {len(W) - w - lo}")
        L.append(f"Résultat : <b>{frr(tot)}R</b> (≈ {frr(pct)} % du capital)")
        best = max(W, key=lambda x: x["r"])
        L.append(f"Meilleur trade : {frr(best['r'])}R ({best['day']})")
    if H:
        L += ["", f"Depuis le début : {len(H)} signaux · {frr(sum(x['r'] for x in H))}R"]
    send("\n".join(L), silent=True)


# ====================================================
# 10b. CIBLE ATTEINTE
# ====================================================
def wait_text(s):
    if s == 1:
        return ("que le prix redescende dans le bas du mouvement, dans une zone acheteuse M15, "
                "puis une cassure M15 vers le haut (8h–11h ou 13h–16h).")
    return ("que le prix remonte dans le haut du mouvement, dans une zone vendeuse M15, "
            "puis une cassure M15 vers le bas (8h–11h ou 13h–16h).")


def log_event(st, text):
    today = paris_dt(now_utc()).date().isoformat()
    ev = [x for x in st.get("events", []) if x["d"] == today]
    ev.append({"d": today, "t": hm(now_utc()), "m": paris_minutes(now_utc()), "x": text})
    st["events"] = ev[-30:]


def check_target(st, a, ctx):
    """Previent quand la liquidite visee est prise, et dit ce qu'on attend ensuite."""
    s = ctx["side"]
    prev = st.get("target")
    today = paris_dt(now_utc()).date().isoformat()
    if prev and prev.get("lvl"):
        ps, lvl = prev["side"], prev["lvl"]
        since = dt.datetime.fromisoformat(prev["t"])
        hit = any((b["l"] <= lvl if ps == -1 else b["h"] >= lvl) for b in a["m15"] if b["t"] >= since)
        done = st.get("hits", [])
        key = f"{ps}|{round(lvl, 5)}"
        n_today = sum(1 for x in done if x.startswith(today))
        if hit and not any(x.endswith(key) for x in done) and n_today < 4:
            st["hits"] = (done + [f"{today}|{key}"])[-30:]
            name = f"{'SSL' if ps == -1 else 'BSL'} {prev.get('src', '')}".strip()
            log_event(st, f"liquidité {name} prise à {fr(lvl)}")
            L = [f"🎯 <b>LIQUIDITÉ PRISE</b> · {name} {fr(lvl)}", ""]
            L.append("Les vendeurs encaissent leurs gains : le prix rebondit souvent un peu ici."
                     if ps == -1 else "Les acheteurs encaissent leurs gains : le prix recule souvent un peu ici.")
            if st.get("trade"):
                L += ["", "📌 Ton trade en cours continue, je te préviens dès qu'il se termine."]
            elif s == ps:
                tg, src = target_of(a, s)
                if tg is not None and abs(tg - lvl) > a["atr"] * 0.1:
                    L += ["", f"👉 Prochaine cible : {'SSL' if s == -1 else 'BSL'} {src} {fr(tg)}"]
                L += [f"⏳ Ce qu'on attend : {wait_text(s)}",
                      f"⛔ {'On n’achète pas ce rebond' if s == -1 else 'On ne vend pas ce recul'} : "
                      "on reste dans le sens du Daily et du H4."]
            elif s == 0:
                L += ["", f"⏸ {esc(ctx['steps'][0][2]).capitalize()} : on observe, pas de trade pour l'instant."]
            else:
                L += ["", f"🔄 La tendance a changé : on cherche maintenant des {SENS[s]}s.",
                      f"⏳ Ce qu'on attend : {wait_text(s)}"]
            send("\n".join(L), silent=True)
    tg, src = target_of(a, s)
    st["target"] = {"side": s, "lvl": tg, "src": src, "t": (a["bar"]["t"] + dt.timedelta(minutes=15)).isoformat()} \
        if s and tg is not None else None


# ====================================================
# 10c. SUIVI DE LA JOURNEE
# ====================================================
def trade_line(st, a):
    tr = st.get("trade")
    if not tr:
        return None
    s, e = tr["side"], tr["entry"]
    lot = tr.get("lot") or 0.01
    now_eur = lot * (a["c"] - e) * s / PIP * 10 / 1.08
    left = pips(tr["tp"] - a["c"])
    sl = f"SL {fr(tr['sl_cur'])}" + (" (au break-even)" if tr["be"] else "")
    return (f"📌 Trade en cours : {SENS[s]} à {fr(e)} · {sl} · TP {fr(tr['tp'])}\n"
            f"Prix {fr(a['c'])} · {eur_s(now_eur)} · il reste {left} pips jusqu'au TP")


def sens_line(a, ctx):
    s = ctx["side"]
    if s:
        return f"Tendance : {trend_line(a)} → on cherche à <b>{'ACHETER' if s == 1 else 'VENDRE'}</b>"
    return (f"Tendance : {trend_line(a)}\n"
            f"⏸ {esc(ctx['steps'][0][2]).capitalize()} : pas de trade tant que le Daily et le H4 ne sont pas d'accord.")


def events_since(st, m0):
    today = paris_dt(now_utc()).date().isoformat()
    return [x for x in st.get("events", []) if x["d"] == today and x["m"] >= m0]


def london_open_text(st, a, ctx):
    return journal_text(st, a, ctx, title=f"🇬🇧 <b>LONDRES OUVRE · analyse</b> · prix {fr(a['c'])}")


def london_open_text_v11(st, a, ctx):
    s = ctx["side"]
    L = ["🇬🇧 <b>LONDRES OUVRE</b>", "", sens_line(a, ctx)]
    ar = ctx["asia"]
    if ar:
        L.append(f"🌙 Cette nuit (Asie) : range {fr(ar['lo'], 4)} – {fr(ar['hi'], 4)}")
        if ar["sweptHi"] or ar["sweptLo"]:
            L.append("Déjà pris : " + " et ".join(x for x, ok in (("le haut", ar["sweptHi"]), ("le bas", ar["sweptLo"])) if ok)
                     + " du range.")
        elif s:
            L.append(f"Rien n'a été pris pour l'instant. On surveille {fr(ar['lo'] if s == 1 else ar['hi'], 4)}.")
    if s:
        tg, src = target_of(a, s)
        if tg:
            L.append(f"🎯 Cible : {fr(tg)} (liquidité {src})")
    tl = trade_line(st, a)
    if tl:
        L += ["", tl]
    return "\n".join(L)


def london_end_text(st, a, ctx):
    L = ["🕐 <b>FIN DE LONDRES</b>", ""]
    done = today_hist(st)
    for x in done:
        L.append(f"{'✅' if x['r'] > 0.05 else '❌' if x['r'] < -0.05 else '➖'} {SENS[x['side']]} · {eur_s(x.get('eur', 0))} ({frr(x['r'])} R)")
    tl = trade_line(st, a)
    if tl:
        L += [tl, "On laisse courir."]
    elif not done:
        L.append("Pas de trade ce matin.")
    for e in events_since(st, 8 * 60):
        L.append(f"• {e['t']} {esc(e['x'])}")
    L += ["", "Prochaine session : New York à 13h."]
    return "\n".join(L)


def ny_open_text(st, a, ctx):
    txt = journal_text(st, a, ctx, title=f"🇺🇸 <b>NEW YORK OUVRE · analyse</b> · prix {fr(a['c'])}")
    ev = events_since(st, 11 * 60)
    if ev:
        txt += "\n\n<b>Depuis 11h</b>\n" + "\n".join(f"• {e['t']} {esc(e['x'])}" for e in ev[-4:])
    return txt


def ny_open_text_v11(st, a, ctx):
    L = ["🇺🇸 <b>NEW YORK OUVRE</b>", "", sens_line(a, ctx)]
    ev = events_since(st, 11 * 60)
    if ev:
        L.append("Ce qui a bougé depuis 11h :")
        L += [f"• {e['t']} {esc(e['x'])}" for e in ev]
    else:
        L.append("Rien de nouveau depuis 11h.")
    tl = trade_line(st, a)
    if tl:
        L += ["", tl]
    return "\n".join(L)


def news_warn_text(st, a, e):
    L = [f"⚠️ <b>ANNONCE US À {hm(e['t'])}</b> · {esc(e['title'])}", "Pas de nouvelle entrée de 14h15 à 15h00."]
    tr = st.get("trade")
    if tr:
        L.append("Ton trade : on le garde" + (", le SL est au break-even, tu ne risques rien." if tr["be"]
                                               else f" (SL {fr(tr['sl_cur'])}), comme le robot MT5."))
    return "\n".join(L)


def day_report_text(st, a, ctx):
    L = ["📋 <b>BILAN DU JOUR</b>", ""]
    done = today_hist(st)
    if done:
        tot_e, tot_r = sum(x.get("eur", 0) for x in done), sum(x["r"] for x in done)
        L.append(f"{len(done)} trade{'s' if len(done) > 1 else ''} : {eur_s(tot_e)} ({frr(tot_r)} R)")
        for x in done:
            L.append(f"{'✅' if x['r'] > 0.05 else '❌' if x['r'] < -0.05 else '➖'} {SENS[x['side']]} · {eur_s(x.get('eur', 0))} ({frr(x['r'])} R)")
    else:
        L.append("Aucun trade aujourd'hui.")
    tl = trade_line(st, a)
    if tl:
        L += ["", tl]
    since = now_utc() - dt.timedelta(days=paris_dt(now_utc()).weekday() + 1)
    W = [x for x in st.get("history", []) if dt.datetime.fromisoformat(x["t"]) > since]
    if W:
        L.append(f"Semaine : {len(W)} trade{'s' if len(W) > 1 else ''} · {frr(sum(x['r'] for x in W))} R · {eur_s(sum(x.get('eur', 0) for x in W))}")
    s = ctx["side"]
    H4 = a["E"]["H4"]
    lvl = H4["pH"] if s == -1 else H4["pL"] if s == 1 else None
    if s and lvl is not None:
        L += ["", f"Demain : on garde le sens {'vendeur' if s == -1 else 'acheteur'} tant que le H4 ne casse pas {fr(lvl)}."]
    elif not s:
        L += ["", "Demain : pas de sens tant que le Daily et le H4 ne sont pas d'accord."]
    return "\n".join(L)


def day_messages(st, a, ctx, m, today):
    """Messages de suivi (sans sonnerie), une seule fois par jour chacun."""
    sent = [x for x in st.get("day_msgs", []) if x.startswith(today)]

    def once(name, ok, make):
        key = f"{today}|{name}"
        if ok and key not in sent:
            sent.append(key)
            send(make(), silent=True)

    once("london", 8 * 60 <= m < 8 * 60 + 45, lambda: london_open_text(st, a, ctx))
    once("london_end", 11 * 60 <= m < 11 * 60 + 45, lambda: london_end_text(st, a, ctx))
    once("ny", 13 * 60 <= m < 13 * 60 + 45, lambda: ny_open_text(st, a, ctx))
    now = now_utc()
    soon = news_window(now) or news_window(now + dt.timedelta(minutes=20))
    if soon:
        ev = [e for e in news_today(st, now) if e["title"].startswith("USD") and news_window(e["t"])]
        if ev:
            once("news", True, lambda: news_warn_text(st, a, ev[0]))
    once("bilan", 16 * 60 <= m < 22 * 60, lambda: day_report_text(st, a, ctx))
    st["day_msgs"] = sent[-10:]


# ====================================================
# 10d. V12 : JOURNAL D'ANALYSE (structure, niveaux, obstacles, bascules, scenarios)
# ====================================================
TFN = {"D": "Daily", "H4": "H4", "H1": "H1", "M15": "M15"}
TF_RANK = {"D": 4, "H4": 3, "H1": 2, "M15": 1}
NEXT_PIV = 3          # TP suivant : pivots H1 (comme le robot MT5 V9.2)
NEXT_MAX_R = 4.0      # TP suivant : liquidite suivante a moins de 4 R au-dela du TP
NEXT_TRIG = 0.95      # TP suivant : declenche a 95 % du chemin vers le TP


def _zones(a):
    """Toutes les zones actives D/H4/H1/M15 : (bas, haut, sens, nom, tf). sens 1 = acheteuse, -1 = vendeuse."""
    out = []
    for tf in ("D", "H4", "H1", "M15"):
        e = a["E"][tf]
        f = e["bull"]
        if f["top"] is not None and f["state"] < 3:
            out.append((f["bot"], f["top"], 1, "FVG", tf))
        f = e["bear"]
        if f["top"] is not None and f["state"] < 3:
            out.append((f["bot"], f["top"], -1, "FVG", tf))
        ob = e["bob"]
        if ob["top"] is not None:
            out.append((min(ob["top"], ob["bot"]), max(ob["top"], ob["bot"]), 1, "OB", tf))
        ob = e["sob"]
        if ob["top"] is not None:
            out.append((min(ob["top"], ob["bot"]), max(ob["top"], ob["bot"]), -1, "OB", tf))
    return out


def _liqs(a):
    """Liquidites encore en place : (niveau, 'BSL'/'SSL', tf)."""
    out = []
    for tf in ("D", "H4", "H1", "M15"):
        e = a["E"][tf]
        if e["BSL"] is not None and not (tf != "M15" and a["hits"].get((tf, "B"))):
            out.append((e["BSL"], "BSL", tf))
        if e["SSL"] is not None and not (tf != "M15" and a["hits"].get((tf, "S"))):
            out.append((e["SSL"], "SSL", tf))
    return out


def level_map(a, n=3):
    """Les n niveaux les plus proches au-dessus et en dessous du prix (zones et liquidites)."""
    c = a["c"]
    tol = a["atr"] * 0.3
    up, dn = [], []
    for lv, kind, tf in _liqs(a):
        item = {"p": lv, "lo": lv, "hi": lv, "kind": kind, "tf": tf, "zone": False}
        (up if lv > c else dn).append(item)
    for lo, hi, side, name, tf in _zones(a):
        item = {"p": lo if lo > c else hi if hi < c else c, "lo": lo, "hi": hi, "zone": True, "side": side,
                "kind": f"{name} {'acheteur' if side == 1 else 'vendeur'}", "tf": tf, "inside": lo <= c <= hi}
        if item["inside"]:
            (up if side == -1 else dn).append(item)
        elif lo > c:
            up.append(item)
        else:
            dn.append(item)

    def dedupe(lst, rev):
        lst.sort(key=lambda x: x["p"], reverse=rev)
        keep = []
        for x in lst:
            twin = next((y for y in keep if abs(y["p"] - x["p"]) <= tol and y["zone"] == x["zone"]), None)
            if twin is None:
                keep.append(x)
            elif TF_RANK[x["tf"]] > TF_RANK[twin["tf"]]:
                keep[keep.index(twin)] = x
        return keep[:n]
    return dedupe(up, False), dedupe(dn, True)


def _lvl_line(x, c):
    d = pips(x["p"] - c)
    where = "on est dedans" if x.get("inside") else "collé au prix" if d == 0 else f"{'+' if x['p'] > c else '−'}{d} p"
    if x["zone"]:
        return f"{fr(x['lo'])}–{fr(x['hi'])} · {x['kind']} {TFN[x['tf']]} ({where})"
    return f"{fr(x['p'])} · {x['kind']} {TFN[x['tf']]} ({where})"


def flip_levels(a):
    """Niveau qui ferait basculer chaque timeframe (CHoCH) : (tf, tendance, niveau)."""
    out = []
    for tf in ("M15", "H1", "H4", "D"):
        e = a["E"][tf]
        if e["trend"] == 1 and e["pL"] is not None:
            out.append((tf, 1, e["pL"]))
        elif e["trend"] == -1 and e["pH"] is not None:
            out.append((tf, -1, e["pH"]))
    return out


def obstacles(a, s, target):
    """Zones contraires entre le prix et la cible (la plus proche d'abord)."""
    c = a["c"]
    if not s or target is None:
        return []
    res = []
    for lo, hi, side, name, tf in _zones(a):
        if side != -s:
            continue
        if s == 1 and lo > c and lo < target:
            res.append((lo, hi, name, tf, lo - c))
        if s == -1 and hi < c and hi > target:
            res.append((lo, hi, name, tf, c - hi))
    res.sort(key=lambda x: x[4])
    return res


def _struct_lines(a):
    E = a["E"]
    w = {1: "▲", -1: "▼", 0: "—"}
    parts = []
    for tf in ("D", "H4", "H1", "M15"):
        e = E[tf]
        x = f"{TFN[tf]} {w[e['trend']]}"
        if e["trend"] and e["ret"] and e["depth"] is not None:
            x += f" ({'repli' if e['trend'] == 1 else 'rebond'} {round(min(e['depth'], 1.5) * 100)} %)"
        parts.append(x)
    D, H4, H1, M = (E[k]["trend"] for k in ("D", "H4", "H1", "M15"))
    if D and D == H4 == H1 == M:
        read = f"Tout est {'acheteur' if D == 1 else 'vendeur'}, du Daily au M15 : le mouvement est propre."
    elif D and D == H4 and H1 == D and M == -D:
        read = f"Le fond est {'acheteur' if D == 1 else 'vendeur'} ; le M15 fait une petite pause {'vers le bas' if D == 1 else 'vers le haut'}."
    elif D and D == H4 and H1 == -D:
        read = (f"Le fond est {'acheteur' if D == 1 else 'vendeur'}, mais le H1 corrige "
                f"{'vers le bas' if D == 1 else 'vers le haut'} : on attend la fin de la correction.")
    elif D and H4 == -D:
        read = (f"Le Daily est {'acheteur' if D == 1 else 'vendeur'} mais le H4 part dans l'autre sens : "
                "conflit, pas de sens clair.")
    elif not D:
        read = "Le Daily n'a pas de tendance claire : le marché hésite."
    else:
        read = "Les timeframes ne sont pas alignés."
    return " · ".join(parts), read


JOURS_C = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def week_lines(a):
    """V12.1 : reperes de la semaine (etude 2024-2026) : extremes de lundi/mardi et gap du lundi."""
    srv = lambda t: paris_dt(t) + dt.timedelta(hours=1)          # jour de trading du courtier (commence a 23h Paris)
    h1 = a["h1bars"]
    if not h1:
        return []
    now = srv(a["bar"]["t"] + dt.timedelta(minutes=15))
    wk = now.isocalendar()[:2]
    cur = [b for b in h1 if srv(b["t"]).isocalendar()[:2] == wk and srv(b["t"]).weekday() < 5]
    prev = [b for b in h1 if srv(b["t"]) < srv(cur[0]["t"])] if cur else []
    if not cur:
        return []
    c = a["c"]
    hi = max(cur, key=lambda b: b["h"])
    lo = min(cur, key=lambda b: b["l"])
    hi = max(hi["h"], max(b["h"] for b in a["m15"][-4:]) if a["m15"] else hi["h"]), JOURS_C[srv(hi["t"]).weekday()]
    lo = min(lo["l"], min(b["l"] for b in a["m15"][-4:]) if a["m15"] else lo["l"]), JOURS_C[srv(lo["t"]).weekday()]
    L = [f"• Semaine : haut {fr(hi[0])} ({hi[1]}) · bas {fr(lo[0])} ({lo[1]})"]
    wd = now.weekday()
    if wd <= 1:
        L.append("• On est en début de semaine : dans 8 semaines sur 10, un des deux extrêmes de la semaine "
                 "se fait lundi ou mardi. Le faux mouvement du jour peut poser le haut ou le bas de la semaine.")
    elif hi[1] in ("lundi", "mardi") or lo[1] in ("lundi", "mardi"):
        which = [x for x, d in (("le haut", hi[1]), ("le bas", lo[1])) if d in ("lundi", "mardi")]
        L.append(f"• {' et '.join(which).capitalize()} de la semaine {'ont été posés' if len(which) > 1 else 'a été posé'} "
                 "lundi/mardi, comme dans 8 semaines sur 10.")
    if prev and wd <= 1:
        fri = prev[-1]["c"]
        mon = cur[0]["o"]
        g = mon - fri
        if abs(g) >= 3 * PIP:
            filled = any((b["l"] <= fri if g > 0 else b["h"] >= fri) for b in cur) or \
                (min(b["l"] for b in a["m15"][-4:]) <= fri if g > 0 else max(b["h"] for b in a["m15"][-4:]) >= fri)
            L.append(f"• Gap du lundi : {pips(g)} pips ({'vers le haut' if g > 0 else 'vers le bas'}, vendredi {fr(fri)}) · "
                     + ("déjà comblé." if filled else f"pas encore comblé : le prix revient à {fr(fri)} dans la semaine 94 % du temps."))
    return L


def journal_text(st, a, ctx, title=None):
    E = a["E"]
    c, s = a["c"], ctx["side"]
    t = a["bar"]["t"] + dt.timedelta(minutes=15)
    L = [title or f"📓 <b>EUR/USD · analyse {hm(t)}</b> · prix {fr(c)}", ""]

    # 1. Structure
    sline, read = _struct_lines(a)
    L += ["<b>Structure</b>", sline, f"→ {read}"]
    pd = a["pdPos"]
    if pd is not None:
        if pd < 0:
            L.append("Prix sous le range H1 : très bas (discount profond).")
        elif pd > 1:
            L.append("Prix au-dessus du range H1 : très haut (premium fort).")
        else:
            pct = round(pd * 100)
            if s == 1:
                L.append(f"Prix à {pct} % du range H1 : " + ("discount, bon prix pour acheter." if pd < 0.5
                         else "premium, trop haut pour acheter (on attend qu'il redescende sous 50 %)."))
            elif s == -1:
                L.append(f"Prix à {pct} % du range H1 : " + ("premium, bon prix pour vendre." if pd >= 0.5
                         else "discount, trop bas pour vendre (on attend qu'il remonte au-dessus de 50 %)."))
            else:
                L.append(f"Prix à {pct} % du range H1 : {'discount (bas)' if pd < 0.5 else 'premium (haut)'}.")

    # 2. Liquidite recente
    M, H1 = E["M15"], E["H1"]
    liq = []
    for e, tf in ((H1, "H1"), (M, "M15")):
        tk = e["takenS"]
        if tk and (t - tk["at"]).total_seconds() < 12 * 3600:
            liq.append(f"SSL {tf} {fr(tk['level'])} prise à {hm(tk['at'])}" + (" puis rejet (piège vendeur)" if tk["swept"] else ", le prix est passé dessous"))
        tk = e["takenB"]
        if tk and (t - tk["at"]).total_seconds() < 12 * 3600:
            liq.append(f"BSL {tf} {fr(tk['level'])} prise à {hm(tk['at'])}" + (" puis rejet (piège acheteur)" if tk["swept"] else ", le prix est passé dessus"))
    ar = ctx.get("asia")
    if ar and (ar["sweptHi"] or ar["sweptLo"]):
        liq.append(f"Range d'Asie {fr(ar['lo'], 4)}–{fr(ar['hi'], 4)} : " + " et ".join(x for x, ok in (("haut pris", ar["sweptHi"]), ("bas pris", ar["sweptLo"])) if ok))
    elif ar and paris_minutes(t) < 11 * 60:
        liq.append(f"Range d'Asie {fr(ar['lo'], 4)}–{fr(ar['hi'], 4)} : rien de pris pour l'instant")
    if liq:
        L += ["", "<b>Liquidité</b>"] + [f"• {x}" for x in liq[:3]]
    try:
        wl = week_lines(a)
    except Exception as ex:
        print("Reperes de la semaine indisponibles :", ex)
        wl = []
    if wl:
        L += ["", "<b>La semaine</b>"] + wl

    # 3. Carte des niveaux
    up, dn = level_map(a)
    L += ["", "<b>Carte des niveaux</b> (⬆ résistances et BSL · ⬇ supports et SSL)"]
    L += [f"⬆ {_lvl_line(x, c)}" for x in reversed(up)] or ["⬆ rien de proche"]
    L.append(f"▶ prix {fr(c)}")
    L += [f"⬇ {_lvl_line(x, c)}" for x in dn] or ["⬇ rien de proche"]

    # 4. Points de bascule
    fl = flip_levels(a)
    if fl:
        L += ["", "<b>Points de bascule</b>"]
        grp = []
        for tf, tr, lvl in fl:
            g = next((x for x in grp if x[1] == tr and abs(x[2] - lvl) < PIP), None)
            if g:
                g[0].append(TFN[tf])
            elif len(grp) < 3:
                grp.append([[TFN[tf]], tr, lvl, tf])
        for names, tr, lvl, tf in grp:
            d = pips(lvl - c)
            close = " ⚠️ proche" if abs(lvl - c) <= a["atr"] * 1.5 and tf in ("M15", "H1") else ""
            L.append(f"• {' et '.join(names)} {'▲' if tr == 1 else '▼'} : CHoCH {'▼' if tr == 1 else '▲'} si clôture "
                     f"{'sous' if tr == 1 else 'au-dessus de'} {fr(lvl)} ({d} p){close}")

    # 5. Scenarios
    L += ["", "<b>Scénarios</b>"]
    flip = {tf: lvl for tf, tr, lvl in fl}
    if s:
        tg, src = target_of(a, s)
        if tg is None:
            tg, src = (a["xBSL"], a["xBSLs"]) if s == 1 else (a["xSSL"], a["xSSLs"])
        side_w = "acheteur" if s == 1 else "vendeur"
        h1, m = E["H1"]["trend"], E["M15"]["trend"]
        if h1 == s and m == s:
            z = ctx.get("zone")
            how = (f"un repli dans la zone {z['name']} M15 {fr(z['bot'])}–{fr(z['top'])}" if z else "un repli dans une zone M15 propre")
            L.append(f"{ARROW[s]} <b>Principal ({side_w})</b> : le mouvement est en cours. On attend {how}, "
                     f"puis une cassure M15 pour entrer.")
        else:
            trig = flip.get("M15") if m == -s else None
            side_lst = dn if s == 1 else up
            inside = next((x for x in side_lst if x.get("inside")), None)
            a1 = E["H1"]["atr"][-1] if E["H1"]["atr"] else a["atr"] * 2
            cand = [x for x in side_lst if not x.get("inside") and (x["kind"] in ("SSL", "BSL") or x["tf"] != "M15")
                    and a["atr"] * 0.5 <= abs(x["p"] - c) <= a1 * 2]
            if inside:
                pre = (f"Le prix est déjà dans {inside['kind'].split(' ')[0]} {inside['kind'].split(' ')[1]} {TFN[inside['tf']]} "
                       f"{fr(inside['lo'])}–{fr(inside['hi'])} : c'est là que {'l’achat' if s == 1 else 'la vente'} peut partir. ")
            elif cand:
                x = cand[0]
                what = f"la {x['kind']} {TFN[x['tf']]} {fr(x['p'])}" if not x["zone"] else \
                    f"le {x['kind']} {TFN[x['tf']]} {fr(x['lo'])}–{fr(x['hi'])}"
                pre = f"Il peut d'abord descendre chercher {what}. " if s == 1 else f"Il peut d'abord monter chercher {what}. "
            else:
                pre = ""
            if h1 == s:
                head = f"le M15 fait une pause {'vers le bas' if s == 1 else 'vers le haut'} dans un H1 {side_w}."
            else:
                head = f"le H1 corrige contre le Daily et le H4."
            sig = (f"Le signal viendra d'un CHoCH M15 {ARROW[s]} {'au-dessus de' if s == 1 else 'sous'} {fr(trig)}."
                   if trig else f"Le signal viendra d'une cassure M15 {'vers le haut' if s == 1 else 'vers le bas'}.")
            L.append(f"{ARROW[s]} <b>Principal ({side_w})</b> : {head} {pre}{sig}")
        if tg is not None:
            L.append(f"🎯 Cible : {'BSL' if s == 1 else 'SSL'} {TFN.get(src, src)} {fr(tg)} ({pips(tg - c)} p)")
            ob = obstacles(a, s, tg)
            big = [x for x in ob if x[3] != "M15"]
            ob = big or ob
            if ob:
                lo, hi, name, tf, _ = ob[0]
                L.append(f"⚠️ Sur la route : {name} {'vendeur' if s == 1 else 'acheteur'} {TFN[tf]} {fr(lo)}–{fr(hi)} "
                         f"({pips((lo if s == 1 else hi) - c)} p) : le prix peut y réagir avant la cible.")
            else:
                L.append("✅ Pas de zone contraire sur la route.")
        h4lvl = flip.get("H4")
        if h4lvl is not None:
            opp = [(lv, tf) for lv, kind, tf in _liqs(a) if kind == ("SSL" if s == 1 else "BSL") and (lv - h4lvl) * s < 0]
            opp.sort(key=lambda x: abs(x[0] - h4lvl))
            opp_tg, opp_src = opp[0] if opp else (None, "")
            L.append(f"{ARROW[-s]} <b>Si ça casse {fr(h4lvl)}</b> (clôture H4 {'dessous' if s == 1 else 'au-dessus'}) : "
                     f"le H4 se retourne, le sens {side_w} tombe" +
                     (f" et la cible devient {'SSL' if s == 1 else 'BSL'} {TFN.get(opp_src, opp_src)} {fr(opp_tg)}." if opp_tg else "."))
    else:
        D, H4 = E["D"]["trend"], E["H4"]["trend"]
        h4lvl = flip.get("H4")
        if D and H4 == -D and h4lvl is not None:
            tg, src = target_of(a, H4)
            L.append(f"{ARROW[H4]} Tant que le H4 reste {'sous' if H4 == -1 else 'au-dessus de'} {fr(h4lvl)} : pression "
                     f"{'vendeuse' if H4 == -1 else 'acheteuse'}" + (f" vers {'SSL' if H4 == -1 else 'BSL'} {TFN.get(src, src)} {fr(tg)}." if tg else "."))
            L.append(f"{ARROW[D]} S'il repasse {'au-dessus' if H4 == -1 else 'dessous'} : Daily et H4 se réalignent, "
                     f"on cherchera des {SENS[D]}s.")
        else:
            L.append("Pas de sens clair : on laisse le marché choisir, pas de trade.")

    # 6. Le robot
    icons = " ".join(f"{ICON[x[0]]}{x[1]}" for x in ctx["steps"])
    L += ["", f"🤖 {icons}"]
    miss = next((x for x in ctx["steps"] if x[0] != "ok"), None)
    if st.get("trade"):
        L.append(trade_line(st, a))
    elif miss and s:
        L.append(f"Il manque : {esc(miss[2] or miss[1].lower())}")
    return "\n".join(x for x in L if x is not None)


# ====================================================
# 10e. V12 : TP SUIVANT (regle du robot MT5 V9.2, validee en backtest)
# ====================================================
def next_liq(h1bars, s, beyond, max_dist, upto=None):
    """Sommet (achat) ou creux (vente) H1 confirme, jamais repris depuis, au-dela de 'beyond'."""
    N = NEXT_PIV
    bars = [b for b in h1bars if upto is None or b["t"] < upto][-300:]
    n = len(bars)
    best = None
    for i in range(N, n - N):
        v = bars[i]["h"] if s == 1 else bars[i]["l"]
        nb = [bars[j]["h"] if s == 1 else bars[j]["l"] for j in range(i - N, i + N + 1) if j != i]
        if s == 1 and not (v >= max(nb[:N]) and v > max(nb[N:])):
            continue
        if s == -1 and not (v <= min(nb[:N]) and v < min(nb[N:])):
            continue
        if (v - beyond) * s <= 0 or abs(v - beyond) > max_dist:
            continue
        after = [bars[j]["h"] if s == 1 else bars[j]["l"] for j in range(i + 1, n)]
        if after and ((max(after) >= v) if s == 1 else (min(after) <= v)):
            continue
        if best is None or abs(v - beyond) < abs(best - beyond):
            best = v
    return best


# ====================================================
# 11. DECISIONS
# ====================================================
def build_signal(st, a, ctx):
    s = ctx["side"]
    if not s or ctx["n_ok"] < 4:
        return None
    p = a["plan"].get(s)
    if not p or not p["ok"]:
        return None
    sig = dict(p, side=s)
    sig["risk_pct"] = RISK_SMT if ctx["smt"] == s else RISK_BASE
    sig["stars"] = quality(a, s, ctx, p)
    if not sig.get("zone") or sig["zone"].get("top") is None:
        sig["zone"] = ctx["zone"]
    elif "name" not in sig["zone"]:
        sig["zone"] = dict(sig["zone"], name="FVG" if "state" in sig["zone"] else "OB")
    return sig


def decide(st, a, ctx):
    t_close = a["bar"]["t"]
    now = now_utc()
    p = paris_dt(now)
    today = p.date().isoformat()
    m = p.hour * 60 + p.minute
    # 1) plan du jour (sans sonnerie)
    if m >= BRIEF_AT and st.get("brief") != today and p.weekday() < 5:
        st["brief"] = today
        path = make_chart(a, ctx, path=CHART_PLAN)
        send_photo(path, brief_text(st, a, ctx), silent=True)
    # 1b) suivi de la journee (sans sonnerie)
    if p.weekday() < 5:
        day_messages(st, a, ctx, m, today)
    # 2) signal (avec sonnerie)
    sig = build_signal(st, a, ctx)
    key = t_close.isoformat()
    if sig and st.get("last_sig") != key and not st.get("trade"):
        st["last_sig"] = key
        path = make_chart(a, ctx, sig, CHART_NOW)
        send_photo(path, signal_text(a, ctx, sig))
        open_trade(st, sig, t_close + dt.timedelta(minutes=15))
        log_event(st, f"signal {SENS[sig['side']]} à {fr(sig['entry'])}")
        return
    # 3) setup en preparation (sans sonnerie, 2 max par jour, une fois par killzone)
    s = ctx["side"]
    kz = killzone_now(now)
    if s and kz and not st.get("trade") and ctx["steps"][0][0] == "ok" and ctx["steps"][2][0] in ("ok", "wait") \
            and ctx["steps"][1][0] == "ok" and ctx["steps"][3][0] != "ok":
        skey = f"{today}|{kz}|{s}"
        done = [x for x in st.get("setups", []) if x.startswith(today)]
        if skey not in done and len(done) < SETUP_MAX_PER_DAY:
            st.setdefault("setups", []).append(skey)
            st["setups"] = st["setups"][-20:]
            path = make_chart(a, ctx, path=CHART_NOW)
            send_photo(path, setup_text(a, ctx), silent=True)


# ====================================================
# 12. BOUTONS
# ====================================================
_VEILLEUR = None


def veilleur_active():
    global _VEILLEUR
    if _VEILLEUR is None:
        _VEILLEUR = False
        if TG_TOKEN:
            try:
                info = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getWebhookInfo", timeout=20).json()
                _VEILLEUR = bool((info.get("result") or {}).get("url"))
            except Exception:
                pass
    return _VEILLEUR


def write_cache(st, a, ctx):
    """Reponses toutes pretes pour le veilleur Cloudflare (boutons instantanes)."""
    try:
        img_now = make_chart(a, ctx, path=CHART_NOW)
        img_plan = make_chart(a, ctx, path=CHART_PLAN)
    except Exception as ex:
        print("Graphique impossible :", ex)
        img_now = img_plan = ""
    plain = lambda x: x.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "") \
        .replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    now_txt, plan_txt = plain(journal_text(st, a, ctx)), plain(brief_text(st, a, ctx))
    cache = {"t": now_utc().isoformat(), "maintenant": now_txt, "plan": plan_txt,
             "img_maintenant": img_now, "img_plan": img_plan, "tableau": plain(table_text(st)),
             "aide": plain(HELP_TEXT), "ask": "👇 Touche un bouton en bas.",
             "analyse": now_txt, "detail": plan_txt, "histoire": plan_txt}
    for tf in ("D", "H4", "H1", "M15"):
        cache[tf] = plan_txt
    with open("cache.json", "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


def answer_buttons(st, a, ctx):
    if not TG_TOKEN or veilleur_active():
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                         params={"offset": st.get("tg_offset", 0), "timeout": 0}, timeout=30).json()
    except Exception:
        return
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
            continue
        t = (msg.get("text") or "").lower()
        if "tableau" in t:
            send(table_text(st), True)
        elif "plan" in t:
            send_photo(make_chart(a, ctx, path=CHART_PLAN), brief_text(st, a, ctx), True)
        elif "aide" in t or "start" in t:
            send(HELP_TEXT, True)
        else:
            send_photo(make_chart(a, ctx, path=CHART_NOW), journal_text(st, a, ctx), True)


# ====================================================
# 13. PROGRAMME
# ====================================================
def market_closed(t):
    p = paris_dt(t)
    return p.weekday() == 5 or (p.weekday() == 6 and p.hour < 23) or (p.weekday() == 4 and p.hour >= 23)


def main():
    st = load_state()
    now = now_utc()
    try:
        weekly_report(st)
        if market_closed(now) and not MANUAL:
            print("Marché fermé.")
            return
        a = analyse()
        try:
            gbp = fetch("M15", size=120, symbol=SMT_SYMBOL)
        except Exception as ex:
            print("GBP/USD indisponible (pas de SMT) :", ex)
            gbp = []
        ctx = context(st, a, gbp)
        track_trade(st, a)
        ctx = context(st, a, gbp)              # le trade a pu se fermer : on recalcule les etapes
        if MANUAL:
            send_photo(make_chart(a, ctx, path=CHART_NOW), journal_text(st, a, ctx), True)
        else:
            check_target(st, a, ctx)
            decide(st, a, ctx)
        answer_buttons(st, a, ctx)
        write_cache(st, a, ctx)
        print("OK", paris(a["bar"]["t"]), "sens", ctx["side"], "etapes", [x[0] for x in ctx["steps"]], "smt", ctx["smt"])
    except Exception as ex:
        print("ERREUR :", repr(ex))
        import traceback
        traceback.print_exc()
        last = st.get("err_at")
        if not last or now - dt.datetime.fromisoformat(last) > dt.timedelta(hours=6):
            st["err_at"] = now.isoformat()
            send(f"⚠️ Petit souci technique : {esc(str(ex))[:200]}\nJe réessaie dans 15 minutes.", True)
    finally:
        save_state(st)


if __name__ == "__main__":
    main()
