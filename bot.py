# -*- coding: utf-8 -*-
"""
ROBOT ICT GOLD - alertes Telegram
Reprend la logique de l'indicateur TradingView "ICT GOLD SCANNER" (V7.0) - messages visuels V8 :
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
JOURNAL_ON = False            # V7.5 : journal de bord (BOS/CHoCH, FVG, OB) en messages silencieux
JOURNAL_TFS = ("H4", "H1")    # unites de temps suivies dans le journal
JOURNAL_M15_CHOCH = False     # pas de M15 dans le journal (trop de bruit)
JOURNAL_KZ_ONLY = True        # le journal n'envoie que pendant les killzones (il garde le reste pour la killzone suivante)
JOURNAL_SILENT = True         # le telephone ne sonne pas pour le journal (les alertes importantes, elles, sonnent)
NEWS_ON = True                # V7.5 : calendrier economique (annonces USD a fort impact)
NEWS_WINDOW_MIN = 30          # pas de trade 30 min avant et apres une annonce
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_NOW = None               # rempli a chaque passage : nom de l'annonce en cours, sinon None
OPR_ON = True                 # V7.5 : strategie OPR (1re bougie 30 min de l'ouverture de New York, 15h30 Paris)
OPR_RR = 2.0                  # TP fixe a 2 fois le risque
OPR_LAST_ENTRY_NY = 11 * 60        # derniere entree OPR : 11h00 New York = 17h00 Paris (comme l indicateur)
ANTI_ON = True                # V7.5 : entree anticipee sur zone H4 (FVG/OB H4 + prise de liquidite)
ANTI_MIN_RR = 2.0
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
QUICK = os.environ.get("SCHEDULE", "").startswith("5,10")      # passage rapide toutes les 5 min (OPR seulement)
# Longue session pendant les killzones : le robot reste allume, verifie le marche souvent et repond aux boutons tout de suite.
SESSION_CRONS = ("40 5 * * 1-5", "40 10 * * 1-5")
SESSION = os.environ.get("SCHEDULE", "") in SESSION_CRONS
SESSION_MAX_MIN = 345          # GitHub coupe a 6 h : on s'arrete avant
SESSION_END_PARIS = (11 * 60 + 15, 17 * 60 + 45)   # fin de session : 11h15 (London) / 17h45 (New York)
POLL_TIMEOUT = 0               # attente Telegram (secondes) : 0 en passage normal, 25 en session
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
            plan[s] = {"kind": "ANTICIPÉ ZONE H4", "entry": c, "sl": sl, "tp": tp,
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
    # Meme regle que l'indicateur : si les DEUX cotes ont ete pris, ce n'est plus un indice -> regles suivantes.
    if sA is not None and bA is None:
        d, why = 1, "une SSL vient d'être prise (vendeurs piégés), le prix devrait aller chercher la liquidité du haut"
    elif bA is not None and sA is None:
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


def obstacle(a, d, tgt):
    """Zone H1 / H4 dans l'autre sens entre le prix et la cible : le prix peut rebondir dessus."""
    if tgt is None or d == 0:
        return None
    c = a["c"]
    best, txt = None, None
    for tf in ("H1", "H4"):
        e = a["E"][tf]
        if d == -1:
            for z, nm in ((e["bob"], "OB acheteur"), (e["bull"], "FVG acheteur")):
                if z["top"] is not None and z.get("state", 0) < 3 and tgt < z["top"] < c and (best is None or z["top"] > best):
                    best, txt = z["top"], f"{nm} {tf} ({px(z['bot'])} – {px(z['top'])})"
        else:
            for z, nm in ((e["sob"], "OB vendeur"), (e["bear"], "FVG vendeur")):
                if z["bot"] is not None and z.get("state", 0) < 3 and c < z["bot"] < tgt and (best is None or z["bot"] < best):
                    best, txt = z["bot"], f"{nm} {tf} ({px(z['bot'])} – {px(z['top'])})"
    return txt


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
        ob = obstacle(a, b["dir"], b["target"])
        if ob:
            lines.append(f"⚠️ Obstacle sur le chemin : {ob}. Le prix peut rebondir dessus avant d'atteindre la cible : "
                         f"c'est souvent là que ça se joue.")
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
    if a["plan"].get(s, {}).get("anti"):
        head += " (ANTICIPÉ, ZONE H4)"
    lines = [f"{head} sur l'OR (XAU/USD)",
             f"Le robot pense qu'{'un achat' if up else 'une vente'} se prépare en M15. Ouvre TradingView pour confirmer 👀",
             f"🕐 {paris(a['bar']['t'])} · prix ≈ {px(a['c'])}" + (f" · ⏰ killzone {killzone_now(a['bar']['t'])}" if killzone_now(a['bar']['t']) else ""), "",
             *([f"🎯 Entrée ≈ {px(a['plan'][s]['entry'])} · SL {px(a['plan'][s]['sl'])} · TP {px(a['plan'][s]['tp'])} · R/R {a['plan'][s]['rr']:.1f}",
                "🛡 Je te dirai quand mettre le SL au break-even (à +1 R) puis le monter.", ""] if a["plan"].get(s, {}).get("sl") else []),
             "💎 Pourquoi :", "- " + situation(a)]
    if (b["sweptS"] if up else b["sweptB"]):
        lines.append("- " + ("Une SSL vient d'être prise : vendeurs piégés" if up else "Une BSL vient d'être prise : acheteurs piégés"))
    tgt = a["nBSL"] if up else a["nSSL"]
    tsrc = a["nBSLs"] if up else a["nSSLs"]
    if tgt is not None:
        lines.append(f"- Liquidité à aller chercher {'en haut' if up else 'en bas'} : {'BSL' if up else 'SSL'} {tsrc} ≈ {px(tgt)}")
    lines += ["", *stars_txt(a, s), "",
              *(["⚡ Entrée ANTICIPÉE : le prix est dans un FVG/OB H4, en " + ("discount" if up else "premium") +
                 ", et une " + ("SSL" if up else "BSL") + " vient d'être prise. On n'attend pas le CHoCH M15 : meilleur prix, mais plus risqué.", ""]
                if a["plan"].get(s, {}).get("anti") else []),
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


def send_photo(path, caption, silent=False):
    if not TG_TOKEN or not TG_CHAT or not path:
        print("Image (non envoyee) :", path, "\n" + caption)
        return False
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                              data={"chat_id": TG_CHAT, "caption": caption[:1024], "disable_notification": silent,
                                    "reply_markup": json.dumps(KEYBOARD)}, files={"photo": f}, timeout=60)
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
    if NEWS_NOW:
        txt, _ = news_guard(setup_text(a, s))
        send(txt, silent=True)
        return
    st_ = a.get("_st") or {}
    stt = plan_state(a, s)
    stt.update(side=s, s1=True, s3=True)
    n, _ = stars(a, s)
    p = a["plan"][s]
    rr = f"{p['rr']:.1f}".replace(".", ",") if p.get("rr") else "?"
    pre = (f"🚨 SIGNAL {'ACHAT' if s == 1 else 'VENTE'} · {star_str(n)} {n}/5\n"
           f"Entrée {pxi(p['entry'])} · SL {pxi(p['sl'])} · TP {pxi(p['tp'])} · R/R {rr}\n"
           + sl_line({"entry": p["entry"], "sl": p["sl"]}) + "\n"
           "👉 Vérifie sur TradingView avant d'entrer. Break-even à +1R.\n")
    send_visual(a, st_, stt, "now", prefix=pre)



# ====================================================
# 7. ANALYSE DU TRADER (top-down : Daily -> H4 -> H1 -> plan)
# Raisonne comme un trader : contexte, aimant de liquidite, zones, score pondere,
# plan A / plan B avec declencheur et invalidation, gestion du risque, lecon du jour.
# ====================================================
def htf_zones(a, side):
    """Zones H1/H4 dans le sens 'side' (1 = acheteuses sous le prix, -1 = vendeuses au-dessus)."""
    c = a["c"]
    out = []
    for tf in ("H4", "H1"):
        e = a["E"][tf]
        if side == 1:
            cands = ((e["bob"], "OB acheteur"), (e["bull"], "FVG acheteur"), (e["ifvgBull"], "IFVG acheteur"), (e["brkBull"], "breaker acheteur"))
        else:
            cands = ((e["sob"], "OB vendeur"), (e["bear"], "FVG vendeur"), (e["ifvgBear"], "IFVG vendeur"), (e["brkBear"], "breaker vendeur"))
        atr_tf = e["atr"][-1] if e["atr"] else 0
        for z, nm in cands:
            if not z or z.get("top") is None or z.get("state", 0) >= 3:
                continue
            if tf == "H1" and nm.split()[0] in ("IFVG", "breaker"):
                continue                      # IFVG / breakers : seulement en H4 (en H1, trop de bruit)
            if z["top"] - z["bot"] < atr_tf * 0.15:
                continue                      # zone minuscule : pas une vraie zone
            if side == 1 and z["bot"] < c:
                out.append({"tf": tf, "nm": nm, "top": z["top"], "bot": z["bot"], "inside": z["top"] >= c})
            if side == -1 and z["top"] > c:
                out.append({"tf": tf, "nm": nm, "top": z["top"], "bot": z["bot"], "inside": z["bot"] <= c})
    out.sort(key=lambda z: -z["top"] if side == 1 else z["bot"])      # la plus proche du prix d'abord
    return out


def pd_of(e, c):
    hi, lo = leg(e)
    if hi is None or lo is None or hi - lo <= 0:
        return None
    return (c - lo) / (hi - lo)


def bias_score(a):
    E = a["E"]
    D, H4, H1 = E["D"], E["H4"], E["H1"]
    c = a["c"]
    pts = []

    def add(v, txt):
        if v:
            pts.append((v, txt))

    add(3 * D["trend"], f"Daily {'haussier' if D['trend'] == 1 else 'baissier'}" if D["trend"] else "")
    add(2 * H4["trend"], f"H4 {'haussier' if H4['trend'] == 1 else 'baissier'}" if H4["trend"] else "")
    add(1 * H1["trend"], f"H1 {'haussier' if H1['trend'] == 1 else 'baissier'}" if H1["trend"] else "")
    rs, rb = a["recentSsl"], a["recentBsl"]
    if rs and not rb:
        add(2, "SSL prise récemment (vendeurs piégés)")
    if rb and not rs:
        add(-2, "BSL prise récemment (acheteurs piégés)")
    if a.get("brkUp"):
        add(2, "BSL cassée, le prix tient au-dessus")
    if a.get("brkDn"):
        add(-2, "SSL cassée, le prix tient en dessous")
    ds, _ = day_sweeps(a)
    if ds["S"] and not ds["B"]:
        add(2, f"piège du jour : {ds['S'][-1][0]} pris puis rejeté")
    if ds["B"] and not ds["S"]:
        add(-2, f"piège du jour : {ds['B'][-1][0]} pris puis rejeté")
    q = pd_of(D, c)
    if q is not None:
        add(1 if q < 0.5 else -1, f"prix en {'discount' if q < 0.5 else 'premium'} du range Daily")
    zb, zs = htf_zones(a, 1), htf_zones(a, -1)
    if zb and zb[0]["inside"]:
        add(2, f"prix dans un {zb[0]['nm']} {zb[0]['tf']}")
    if zs and zs[0]["inside"]:
        add(-2, f"prix dans un {zs[0]['nm']} {zs[0]['tf']}")
    return sum(v for v, _ in pts), pts


def plan_short(a, sd):
    up = sd == 1
    zones = htf_zones(a, sd)
    H1 = a["E"]["H1"]
    good = [z for z in zones if ((pd_of(H1, (z["top"] + z["bot"]) / 2) or 0.5) <= 0.5) == up or
            (pd_of(H1, (z["top"] + z["bot"]) / 2) or 0.5) == 0.5]
    z = (good or zones or [None])[0]
    tgt, tsrc = (a["nBSL"], a["nBSLs"]) if up else (a["nSSL"], a["nSSLs"])
    where = (f"{z['nm']} {z['tf']} {px(z['bot'])}–{px(z['top'])}" + (" (le prix est dedans)" if z["inside"] else "")) if z \
        else f"pas encore de zone {'acheteuse' if up else 'vendeuse'} H1/H4"
    if z:
        txt = (f"{'🟢 Si ça monte : achat' if up else '🔴 Si ça baisse : vente'} dans {where} "
               f"({'SSL' if up else 'BSL'} prise + CHoCH {'▲' if up else '▼'} M15)")
    else:
        txt = f"{'🟢 Si ça monte' if up else '🔴 Si ça baisse'} : {where}, j'attends qu'une zone se forme"
    if tgt is not None:
        txt += f" → cible {'BSL' if up else 'SSL'} {tsrc} {px(tgt)}"
        ob = obstacle(a, sd, tgt)
        if ob:
            txt += f". ⚠️ Obstacle : {ob}"
    return txt


def trader_analysis_short(a, title="🧠 ANALYSE"):
    E = a["E"]
    D, H4, H1 = E["D"], E["H4"], E["H1"]
    score, _ = bias_score(a)
    side = 1 if score >= 4 else -1 if score <= -4 else 0
    ar = {1: "▲", -1: "▼", 0: "—"}
    ctx = (f"🌍 Daily {ar[D['trend']]}{' (pause)' if D['trend'] and D['ret'] else ''} · H4 {ar[H4['trend']]} · H1 {ar[H1['trend']]}"
           + (" → continuation" if D["trend"] and H4["trend"] == D["trend"] else " → correction" if D["trend"] and H4["trend"] else ""))
    mag = (f"🧲 Aimants : ▲ {('BSL ' + a['nBSLs'] + ' ' + px(a['nBSL'])) if a['nBSL'] is not None else 'aucun'}"
           f" · ▼ {('SSL ' + a['nSSLs'] + ' ' + px(a['nSSL'])) if a['nSSL'] is not None else 'aucun'}")
    bias = (f"⚖️ Biais : {'🟢 ACHETEUR' if side == 1 else '🔴 VENDEUR' if side == -1 else '⚪ NEUTRE'} ({score:+d})"
            + (" → je ne force rien" if side == 0 else ""))
    L = [f"{title} · {paris(a['bar']['t'])} · or ≈ {px(a['c'])}", "", ctx, mag, bias]
    nl = news_today_line(a.get("_st", {})) if a.get("_st") is not None else None
    if nl:
        L.append(nl)
    L.append("")
    order = [side] if side else [1, -1]
    if side:
        order.append(-side)
    for i, sd in enumerate(order):
        line = plan_short(a, sd)
        if side and i == 1:
            line = "Plan B · " + line
        L.append(line)
    full = trader_analysis(a)
    lesson = [x for x in full.splitlines() if x.startswith("🎓")]
    L += [""] + lesson + ["", "👉 Écris « analyse détail » au robot pour la version complète."]
    return "\n".join(L)


def trader_analysis(a, title="🧠 ANALYSE DU TRADER"):
    E = a["E"]
    D, H4, H1 = E["D"], E["H4"], E["H1"]
    c = a["c"]
    score, pts = bias_score(a)
    side = 1 if score >= 4 else -1 if score <= -4 else 0
    strength = "FORT" if abs(score) >= 7 else "MODÉRÉ"
    conf = min(85, 50 + abs(score) * 4)
    L = [f"{title} · {paris(a['bar']['t'])} · or ≈ {px(c)}", ""]

    # 1. Contexte Daily
    qD = pd_of(D, c)
    dtxt = {1: "HAUSSIER", -1: "BAISSIER"}.get(D["trend"], "SANS DIRECTION")
    L.append("1️⃣ LE CONTEXTE (Daily)")
    line = f"Le Daily est {dtxt}"
    if D["trend"] and D["ret"]:
        line += f", mais il fait une pause ({'il remonte' if D['trend'] == -1 else 'il redescend'})"
    if qD is not None:
        line += f". Le prix est en {'DISCOUNT' if qD < 0.5 else 'PREMIUM'} du range Daily ({round(min(max(qD, 0), 1) * 100)} %)"
    L.append(line + ".")
    dol_up, dol_dn = a["nBSL"], a["nSSL"]
    up_t = f"BSL {a['nBSLs']} ≈ {px(dol_up)}" if dol_up is not None else "aucune BSL proche"
    dn_t = f"SSL {a['nSSLs']} ≈ {px(dol_dn)}" if dol_dn is not None else "aucune SSL proche"
    L.append(f"Aimants à liquidité (là où le prix aime aller) : en haut {up_t} · en bas {dn_t}")
    L.append("")

    # 2. H4 / H1
    L.append("2️⃣ LA STRUCTURE (H4 et H1)")
    if H4["trend"] and H4["trend"] == D["trend"]:
        L.append(f"H4 dans le même sens que le Daily → CONTINUATION. C'est le cas le plus simple.")
    elif H4["trend"] and D["trend"]:
        L.append(f"H4 {'monte' if H4['trend'] == 1 else 'baisse'} contre le Daily → CORRECTION. Trades plus courts, cibles plus proches.")
    else:
        L.append("H4 sans direction claire → patience.")
    L.append(f"H1 {'haussier' if H1['trend'] == 1 else 'baissier' if H1['trend'] == -1 else 'sans direction'}"
             + (" (en repli)" if H1["trend"] and H1["ret"] else "") + ".")
    ds, se = day_sweeps(a)
    if se["asiaH"] is not None:
        L.append(f"Range d'Asie : {px(se['asiaL'])} – {px(se['asiaH'])}" + (f" · PDH {px(se['pdh'])} · PDL {px(se['pdl'])}" if se["pdh"] else ""))
    L.append("")

    # 3. Score
    L.append(f"3️⃣ MON BIAIS : {'🟢 ACHETEUR' if side == 1 else '🔴 VENDEUR' if side == -1 else '⚪ NEUTRE'}"
             + (f" ({strength}, confiance ≈ {conf} %)" if side else f" (score {score:+d})"))
    for v, txt in sorted(pts, key=lambda x: -abs(x[0]))[:6]:
        L.append(f"{'▲' if v > 0 else '▼'} {txt} ({v:+d})")
    L.append("")

    # 4. Plan A / Plan B
    def plan(sd, label):
        up = sd == 1
        zones = htf_zones(a, sd)
        tgt, tsrc = (dol_up, a["nBSLs"]) if up else (dol_dn, a["nSSLs"])
        out = [f"{label} : {'ACHAT ▲' if up else 'VENTE ▼'}"]
        good = [z for z in zones if (pd_of(H1, (z['top'] + z['bot']) / 2) or 0.5) <= 0.5] if up else \
               [z for z in zones if (pd_of(H1, (z['top'] + z['bot']) / 2) or 0.5) >= 0.5]
        z = (good or zones or [None])[0]
        if z:
            out.append(f"• Où : {z['nm']} {z['tf']} ({px(z['bot'])} – {px(z['top'])})" + (" ← le prix est dedans" if z["inside"] else ""))
        else:
            out.append(f"• Où : pas de zone H1/H4 nette → j'attends qu'un OB/FVG {'acheteur' if up else 'vendeur'} se forme.")
        out.append(f"• Déclencheur : {'SSL' if up else 'BSL'} prise dans la zone + CHoCH {'▲' if up else '▼'} en M15, en killzone.")
        if tgt is not None:
            out.append(f"• Cible : {'BSL' if up else 'SSL'} {tsrc} ≈ {px(tgt)}")
            ob = obstacle(a, sd, tgt)
            if ob:
                out.append(f"• ⚠️ Obstacle : {ob} → prendre une partie des gains avant.")
        if z:
            out.append(f"• Invalidation : clôture H1 {'sous' if up else 'au-dessus de'} {px(z['bot'] if up else z['top'])}")
        return out

    L.append("4️⃣ MON PLAN")
    if side:
        L += plan(side, "PLAN A (avec le biais)")
        L.append("")
        L += plan(-side, "PLAN B (seulement si le plan A est invalidé)")
    else:
        L.append("Biais neutre : je ne force rien. Je regarde les deux côtés et je ne trade que si un setup ⭐ 4/5 se présente.")
        L += plan(1, "SI ÇA MONTE")
        L += plan(-1, "SI ÇA BAISSE")
    L.append("")

    # 5. Discipline
    L.append("5️⃣ MES RÈGLES (un trader rentable s'y tient)")
    L.append("• 1 % de risque maximum par trade · 2 trades maximum par jour · après 2 pertes, j'arrête.")
    L.append("• Pas d'entrée hors killzone, pas d'entrée sans CHoCH M15, pas de trade 30 min autour d'une annonce USD.")
    L.append("")

    # 6. Lecon du jour
    tips = []
    if a["recentSsl"] and a["recentBsl"]:
        tips.append("Les deux côtés ont été pris : le marché hésite. Un pro attend que le prix choisisse son camp.")
    if D["trend"] and H4["trend"] and D["trend"] != H4["trend"]:
        tips.append("Daily et H4 se contredisent : on vise des cibles plus proches et on sécurise vite.")
    if side == 1 and a["pdPos"] is not None and a["pdPos"] > 0.6:
        tips.append("Biais acheteur mais prix en premium : on n'achète pas cher, on attend un repli en discount.")
    if side == -1 and a["pdPos"] is not None and a["pdPos"] < 0.4:
        tips.append("Biais vendeur mais prix en discount : on ne vend pas au plus bas, on attend un rebond en premium.")
    if obstacle(a, side or 1, dol_up if (side or 1) == 1 else dol_dn):
        tips.append("Une zone H1/H4 sur le chemin peut faire rebondir le prix : c'est là qu'on prend une partie des gains.")
    tips.append("Le plan se fait AVANT la killzone. Pendant la killzone, on exécute, on n'improvise pas.")
    L.append("🎓 LEÇON DU JOUR : " + tips[0])
    L.append("")
    L.append("ℹ️ Analyse automatique à partir de règles ICT (pas une certitude, le trading reste des probabilités). "
             "C'est ton graphique TradingView qui fait foi.")
    return "\n".join(L)



# ====================================================
# HISTOIRE : le topo de chaque timeframe, de haut en bas (Daily -> H4 -> H1 -> M15)
# Meme raisonnement que la ligne HISTOIRE de l'indicateur TradingView.
# ====================================================
STORY_TFS = ("D", "H4", "H1", "M15")
STORY_NAME = {"D": "DAILY", "H4": "H4", "H1": "H1", "M15": "M15"}
STORY_PARENTS = {"D": [], "H4": ["D"], "H1": ["H4", "D"], "M15": ["H1", "H4"]}
STORY_BEFORE_KZ_MIN = 20      # le topo complet part ~20 min avant chaque killzone


def _parent_txt(tr, ptr, pname):
    up, dn = "▲", "▼"
    if tr and ptr == -tr:
        return (f"🧩 {pname} {up if ptr == 1 else dn} : ce mouvement {up if tr == 1 else dn} est sans doute un simple "
                f"RETRACEMENT du {pname}. On cherche plutôt à {'ACHETER dans une zone acheteuse' if ptr == 1 else 'VENDRE dans une zone vendeuse'} {pname}.")
    if tr and ptr == tr:
        return f"🧩 {pname} aussi {up if tr == 1 else dn} : même sens, mouvement solide."
    return f"🧩 {pname} pas clair : prudence."


def story_tf(a, tf):
    """Histoire d'une timeframe : passe, maintenant, ensuite, avis des timeframes au-dessus."""
    E = a["E"]
    e = E[tf]
    c = a["c"]
    tr, ret = e["trend"], e["ret"]
    up, dn = "▲", "▼"
    nm = "D" if tf == "D" else tf
    L = [f"📖 {STORY_NAME[tf]}"]
    # 1. Passe
    trt = f"haussière {up}" if tr == 1 else f"baissière {dn}" if tr == -1 else "pas claire"
    line = f"📜 Passé : tendance {trt}"
    if e["events"]:
        ev = e["events"][-1]
        evn = {2: f"CHoCH {up} (retournement à la hausse)", -2: f"CHoCH {dn} (retournement à la baisse)",
               1: f"BOS {up} (la hausse continue)", -1: f"BOS {dn} (la baisse continue)"}[ev["ev"]]
        line += f", dernier {evn} le {paris(ev['t'])} à {px(ev['level'])}"
    L.append(line)
    sAge, bAge = e["bullAge"], e["bearAge"]
    if sAge < 30 and sAge <= bAge:
        L.append(f"   SSL prise il y a {sAge} bougie(s) {nm} : vendeurs piégés, carburant pour monter")
    elif bAge < 30:
        L.append(f"   BSL prise il y a {bAge} bougie(s) {nm} : acheteurs piégés, carburant pour descendre")
    # 2. Maintenant
    pos = pd_of(e, c)
    phase = ("le prix hésite" if not tr else
             ("le prix fait un REPLI dans la hausse" if tr == 1 else "le prix fait un REBOND dans la baisse") if ret else
             ("le prix est en IMPULSION haussière" if tr == 1 else "le prix est en IMPULSION baissière"))
    if pos is not None and 0 <= pos <= 1:
        phase += f", en {'PREMIUM (cher' if pos > 0.5 else 'DISCOUNT (pas cher'}, {round(pos * 100)} %)"
    elif pos is not None:
        phase += ", sorti du dernier mouvement (" + ("au-dessus" if pos > 1 else "en dessous") + ")"
    inside = ""
    for z, zn in ((e["bull"], "FVG acheteur"), (e["bob"], "OB acheteur"), (e["bear"], "FVG vendeur"), (e["sob"], "OB vendeur")):
        if z and z.get("top") is not None and z.get("state", 0) < 3 and z["bot"] <= c <= z["top"]:
            inside = f", DANS un {zn} {nm} ({px(z['bot'])}–{px(z['top'])})"
            break
    L.append(f"📍 Maintenant : {phase}{inside}")
    # 3. Ensuite
    def zone_dir(side):
        best = None
        for z in ((e["bull"], e["bob"]) if side == 1 else (e["bear"], e["sob"])):
            if not z or z.get("top") is None or z.get("state", 0) >= 3:
                continue
            lvl = z["top"] if side == 1 else z["bot"]
            if (side == 1 and lvl < c) or (side == -1 and lvl > c):
                if best is None or abs(lvl - c) < abs(best - c):
                    best = lvl
        return best
    if tr == 1:
        zb = zone_dir(1)
        nxt = (f"le repli peut finir vers {px(zb)} (zone acheteuse {nm}), puis {up} vers " + (f"la BSL {px(e['BSL'])}" if e['BSL'] is not None else "plus haut (aucune BSL repérée)")
               if ret and zb is not None else f"{up} vers " + (f"la BSL {nm} {px(e['BSL'])}" if e['BSL'] is not None else "plus haut (aucune BSL repérée)"))
        nxt += f"\n   ❌ annulé si clôture {nm} sous {px(e['pL'])} (CHoCH {dn})"
    elif tr == -1:
        zs = zone_dir(-1)
        nxt = (f"le rebond peut finir vers {px(zs)} (zone vendeuse {nm}), puis {dn} vers " + (f"la SSL {px(e['SSL'])}" if e['SSL'] is not None else "plus bas (aucune SSL repérée)")
               if ret and zs is not None else f"{dn} vers " + (f"la SSL {nm} {px(e['SSL'])}" if e['SSL'] is not None else "plus bas (aucune SSL repérée)"))
        nxt += f"\n   ❌ annulé si clôture {nm} au-dessus de {px(e['pH'])} (CHoCH {up})"
    else:
        nxt = f"attendre une cassure : au-dessus de {px(e['BSL'])} ou sous {px(e['SSL'])}"
    L.append(f"🔮 Ensuite (le + probable) : {nxt}")
    # 4. Timeframes au-dessus
    if not STORY_PARENTS[tf]:
        L.append("🧩 C'est la plus grande timeframe : c'est elle qui donne la direction de fond.")
    for ptf in STORY_PARENTS[tf]:
        L.append(_parent_txt(tr, E[ptf]["trend"], "Daily" if ptf == "D" else ptf))
    return "\n".join(L)


def story_all(a, title="📚 HISTOIRE DE L'OR"):
    """Le topo complet de haut en bas, puis le plan (conclusion)."""
    L = [f"{title} · {paris(a['bar']['t'])} · or ≈ {px(a['c'])}", ""]
    for tf in STORY_TFS:
        L.append(story_tf(a, tf))
        L.append("")
    score, _ = bias_score(a)
    side = 1 if score >= 4 else -1 if score <= -4 else 0
    L.append(f"🧠 CONCLUSION : biais {'🟢 ACHETEUR' if side == 1 else '🔴 VENDEUR' if side == -1 else '⚪ NEUTRE (je ne force rien)'} ({score:+d})")
    order = [side, -side] if side else [1, -1]
    for i, sd in enumerate(order):
        L.append(("Plan B · " if side and i == 1 else "") + plan_short(a, sd))
    nl = news_today_line(a.get("_st", {})) if a.get("_st") is not None else None
    if nl:
        L.append(nl)
    L.append("⏰ Entrées seulement en killzone (London 8h-11h, New York 13h-16h).")
    L.append("")
    L.append(ASK_LINE)
    return "\n".join(L)


def kz_soon(t):
    """Nom de la killzone qui commence dans les STORY_BEFORE_KZ_MIN prochaines minutes, sinon None."""
    m = paris_minutes(t)
    for name, a0, _ in KILLZONES:
        if a0 - STORY_BEFORE_KZ_MIN <= m < a0:
            return name
    return None

# ---------- VEILLEUR (Cloudflare) : reponses instantanees aux boutons ----------
# Le robot ecrit ses dernieres histoires / analyses dans cache.json (sur ton depot GitHub).
# Le veilleur Cloudflare lit ce fichier et repond a tes boutons en 1-2 secondes.
_VEILLEUR = None


def veilleur_active():
    """Vrai si Telegram envoie les messages au veilleur (webhook branche)."""
    global _VEILLEUR
    if _VEILLEUR is None:
        _VEILLEUR = False
        if TG_TOKEN:
            try:
                info = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getWebhookInfo", timeout=20).json()
                _VEILLEUR = bool((info.get("result") or {}).get("url"))
            except Exception:
                pass
        print("Veilleur Cloudflare :", "branche" if _VEILLEUR else "non branche")
    return _VEILLEUR


def write_cache(st, a):
    """Prepare toutes les reponses aux boutons et les range dans cache.json."""
    try:
        head = f"⚡ réponse instantanée · analyse de {paris(a['bar']['t'])} · or ≈ {px(a['c'])}"
        old = (st.get("suivi") or {}).get("side") or 0
        stt_ = plan_state(a, old)
        cap_now, cap_plan = caption_now(a, st, stt_), caption_plan(a, st, stt_)
        img_now = make_chart_v8(a, stt_, "now")
        img_plan = make_chart_v8(a, stt_, "plan")
        cache = {
            "t": now_utc().isoformat(),
            "maintenant": cap_now,
            "plan": cap_plan,
            "img_maintenant": img_now or "",
            "img_plan": img_plan or "",
            "histoire": cap_plan,
            "analyse": cap_now,
            "detail": cap_plan,
            "tableau": dashboard_text(st, a, plan_state(a, old)),
            "aide": HELP_TEXT,
            "ask": ASK_LINE,
        }
        for tf in STORY_TFS:
            cache[tf] = cap_plan
        with open("cache.json", "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception as ex:
        print("cache.json impossible :", ex)


def push_files():
    """Pendant une longue session : envoie tout de suite cache.json et state.json sur GitHub."""
    import subprocess
    cmds = [["git", "config", "user.name", "robot-ict-gold"],
            ["git", "config", "user.email", "robot-ict-gold@users.noreply.github.com"],
            ["git", "add", "cache.json", "state.json"],
            ["git", "add", CHART_NOW, CHART_PLAN]]
    try:
        for c in cmds:
            subprocess.run(c, check=False, capture_output=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode != 0:
            subprocess.run(["git", "commit", "-m", "Memoire du robot"], check=False, capture_output=True)
            subprocess.run(["git", "push"], check=False, capture_output=True, timeout=60)
    except Exception as ex:
        print("Envoi sur GitHub impossible :", ex)


def command_waiting(st):
    """Regarde (sans le consommer) si tu as ecrit ou touche un bouton depuis le dernier passage."""
    if not TG_TOKEN or veilleur_active():
        return False
    try:
        r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                         params={"offset": st.get("tg_offset", 0), "timeout": POLL_TIMEOUT}, timeout=POLL_TIMEOUT + 20).json()
    except Exception:
        return False
    return any(str((u.get("message") or {}).get("chat", {}).get("id")) == str(TG_CHAT) for u in r.get("result", []))


def trader_briefing(st, a):
    """Envoie l'analyse au debut de chaque killzone (London, New York) et quand tu ecris /analyse sur Telegram."""
    # Le topo complet (HISTOIRE + PLAN) part juste AVANT la killzone, pour preparer le trade.
    t_now = now_utc()
    kz = kz_soon(t_now) or killzone_now(t_now)
    key = f"{paris_dt(t_now).date().isoformat()}|{kz}"
    if kz and st.get("briefing") != key:
        st["briefing"] = key
        stt = plan_state(a, (st.get("suivi") or {}).get("side") or 0)
        send_visual(a, st, stt, "plan", prefix=f"☀️ AVANT LA KILLZONE {kz.upper()} : voici le plan")
    # Demande a la main : ecris /analyse (ou "analyse") au robot sur Telegram
    if not TG_TOKEN or veilleur_active():
        return                                   # le veilleur Cloudflare repond aux boutons a notre place
    try:
        r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                         params={"offset": st.get("tg_offset", 0), "timeout": POLL_TIMEOUT}, timeout=POLL_TIMEOUT + 20).json()
    except Exception as ex:
        print("Lecture Telegram impossible :", ex)
        return
    asked = None
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        txt = (m.get("text") or "").lower().replace("/", " ").strip()
        if str(m.get("chat", {}).get("id")) != str(TG_CHAT):
            continue
        if "aide" in txt or "help" in txt or txt in ("start", "menu"):
            asked = "help"
        elif "tableau" in txt:
            asked = "tableau"
        elif "maintenant" in txt:
            asked = "now"
        elif "plan" in txt:
            asked = "plan"
        elif "histoire" in txt and False:
            one = None
            for w, tf in (("daily", "D"), ("h4", "H4"), ("h1", "H1"), ("m15", "M15"), (" d", "D")):
                if w in " " + txt:
                    one = tf
                    break
            asked = ("story", one)
        elif "histoire" in txt:
            asked = "plan"
        elif "analyse" in txt:
            asked = "full" if ("détail" in txt or "detail" in txt or "complet" in txt) else "short"
        elif txt:
            asked = "help"
    if asked == "help":
        send(HELP_TEXT)
        return
    if asked in ("now", "plan", "short", "full") or isinstance(asked, tuple):
        stt = plan_state(a, (st.get("suivi") or {}).get("side") or 0)
        send_visual(a, st, stt, "now" if asked in ("now", "short") else "plan")
        return
    if asked == "tableau":
        send(dashboard_text(st, a, plan_state(a, (st.get("suivi") or {}).get("side") or 0)))
        return
    if isinstance(asked, tuple):
        if asked[1]:
            send(f"📚 HISTOIRE {STORY_NAME[asked[1]]} · {paris(a['bar']['t'])} · or ≈ {px(a['c'])}\n\n" + story_tf(a, asked[1]) + "\n\n" + ASK_LINE)
        else:
            send(story_all(a))
    elif asked == "full":
        send(trader_analysis(a, "🧠 ANALYSE DU TRADER (version complète)"))
    elif asked == "short":
        send(trader_analysis_short(a, "🧠 ANALYSE (à ta demande)"))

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


# ---------- Range Asie et plus haut / plus bas d'hier ----------
def paris_dt(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("Europe/Paris"))
    except Exception:
        return t + dt.timedelta(hours=TZ_OFFSET_H)


def ny_day(t):
    """Jour de trading (le jour change a 17h New York, comme chez les courtiers)."""
    try:
        from zoneinfo import ZoneInfo
        x = t.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        x = t - dt.timedelta(hours=5)
    return (x + dt.timedelta(hours=7)).date()


def sessions(a):
    m15 = a["m15"]
    today = paris_dt(m15[-1]["t"]).date()
    asia = [b for b in m15 if paris_dt(b["t"]).date() == today and 120 <= paris_dt(b["t"]).hour * 60 + paris_dt(b["t"]).minute < 360]
    asiaH = max(b["h"] for b in asia) if len(asia) >= 8 else None
    asiaL = min(b["l"] for b in asia) if len(asia) >= 8 else None
    h1 = a["h1bars"]
    cur = ny_day(m15[-1]["t"])
    days = sorted({ny_day(b["t"]) for b in h1 if ny_day(b["t"]) < cur})
    pdh = pdl = None
    if days:
        prev = [b for b in h1 if ny_day(b["t"]) == days[-1]]
        if len(prev) >= 10:
            pdh, pdl = max(b["h"] for b in prev), min(b["l"] for b in prev)
    after = [b for b in m15 if paris_dt(b["t"]).date() == today and paris_dt(b["t"]).hour >= 7]
    return {"asiaH": asiaH, "asiaL": asiaL, "pdh": pdh, "pdl": pdl, "after": after, "today": today.isoformat()}


def day_sweeps(a):
    """Prises de liquidite 'classiques' de l'or aujourd'hui : range Asie et plus haut / plus bas d'hier."""
    se = sessions(a)
    out = {"S": [], "B": []}
    for lvl, nm, side in ((se["asiaL"], "le bas de la session d'Asie", "S"), (se["pdl"], "le plus bas d'hier (PDL)", "S"),
                          (se["asiaH"], "le haut de la session d'Asie", "B"), (se["pdh"], "le plus haut d'hier (PDH)", "B")):
        if lvl is None:
            continue
        for b in se["after"]:
            if side == "S" and b["l"] < lvl and b["c"] > lvl:
                out["S"].append((nm, lvl, b["t"]))
                break
            if side == "B" and b["h"] > lvl and b["c"] < lvl:
                out["B"].append((nm, lvl, b["t"]))
                break
    return out, se


# ---------- Note du setup : etoiles sur 5 (points de confluence) ----------
def zone_here(e, side, c, l, h):
    """Le prix est-il dans un FVG / OB de ce timeframe, dans le sens 'side' ?"""
    if side == 1:
        f, ob = e["bull"], e["bob"]
        inF = f["top"] is not None and f["state"] < 3 and l <= f["top"] and c >= f["bot"]
        inO = ob["top"] is not None and l <= ob["top"] and c >= ob["bot"]
    else:
        f, ob = e["bear"], e["sob"]
        inF = f["top"] is not None and f["state"] < 3 and h >= f["bot"] and c <= f["top"]
        inO = ob["top"] is not None and h >= ob["bot"] and c <= ob["top"]
    return inF, inO


def stars(a, s):
    E = a["E"]
    D, H4, M = E["D"], E["H4"], E["M15"]
    bar = a["m15"][-1]
    c, l, h = a["c"], bar["l"], bar["h"]
    up = s == 1
    crit = []
    crit.append((H4["trend"] == s and D["trend"] == s,
                 f"Daily et H4 vont dans le même sens ({'▲' if up else '▼'})"))
    ds, _ = day_sweeps(a)
    extra = ds["S" if up else "B"]
    liq = (a["recentSsl"] if up else a["recentBsl"]) or bool(extra)
    liq_txt = ("Une SSL a été prise (vendeurs piégés)" if up else "Une BSL a été prise (acheteurs piégés)")
    if extra:
        liq_txt = f"Liquidité prise : {extra[-1][0]} ({px(extra[-1][1])})"
    crit.append((liq, liq_txt))
    zname = ""
    for tf in ("H4", "H1"):
        inF, inO = zone_here(E[tf], s, c, l, h)
        if inF or inO:
            zname = ("OB + FVG" if inF and inO else "FVG" if inF else "OB") + f" {tf}"
            break
        for key, nm in ((("ifvgBull" if up else "ifvgBear"), "IFVG"), (("brkBull" if up else "brkBear"), "breaker")):
            z = E[tf][key]
            if z and ((l <= z["top"] and c >= z["bot"]) if up else (h >= z["bot"] and c <= z["top"])):
                zname = f"{nm} {tf}"
                break
        if zname:
            break
    crit.append((zname != "", f"Prix dans une zone {zname}" if zname else "Prix dans un FVG/OB H1 ou H4"))
    q = a["pdPos"]
    crit.append((q is not None and (q <= 0.5 if up else q >= 0.5),
                 "Prix en discount (pas cher)" if up else "Prix en premium (cher)"))
    evs = M["events"]
    k = len(a["m15"]) - 1
    conf = bool(evs) and (evs[-1]["ev"] > 0) == up and k - evs[-1]["k"] <= RETEST_BARS
    crit.append((conf, f"Confirmation M15 : cassure {'▲' if up else '▼'} (CHoCH/BOS) récente"))
    n = sum(1 for ok, _ in crit if ok)
    return n, crit


def stars_txt(a, s):
    n, crit = stars(a, s)
    lines = [f"⭐ NOTE : {'⭐' * n}{'☆' * (5 - n)} {n}/5"]
    lines += [("✓ " if ok else "✗ ") + txt for ok, txt in crit]
    if n >= 4:
        lines.append("👉 MON AVIS : ✅ setup solide. Je le prendrais si TradingView confirme l'entrée.")
    elif n == 3:
        lines.append("👉 MON AVIS : 🟠 setup moyen. Seulement avec une petite taille, ou je passe mon tour.")
    else:
        lines.append("👉 MON AVIS : 🔴 setup faible. Je ne le prendrais pas : trop d'éléments manquent.")
    return lines


# ---------- Scenarios suivis : OB + FVG formes dans la meme impulsion (H4 / H1) ----------
TF_SEC = {"H4": 4 * 3600, "H1": 3600}


ZONE_INFO = {
    "combo": ("OB + FVG", "Un OB et un FVG {sens} se sont formés dans la même impulsion. C'est une zone forte."),
    "ifvg": ("IFVG", "Un FVG {inverse} vient d'être traversé en clôture : il change de camp (IFVG). "
                     "Quand le prix y revient, il sert souvent de {role}."),
    "brk": ("BREAKER", "Un OB {inverse} vient d'être cassé : il devient un breaker block. "
                       "Les traders piégés dedans vont vouloir sortir quand le prix y revient : il sert souvent de {role}."),
}


def combos(a):
    out = []
    for tf in ("H4", "H1"):
        e = a["E"][tf]
        for side, key, kind in ((1, "ifvgBull", "ifvg"), (-1, "ifvgBear", "ifvg"), (1, "brkBull", "brk"), (-1, "brkBear", "brk")):
            if tf != "H4":
                continue                      # IFVG et breakers : seulement en H4 (en H1, trop de bruit)
            z = e[key]
            if z and z.get("t") and z["top"] is not None and now_utc() - z["t"] < dt.timedelta(days=5):
                out.append({"key": f"{kind}|{tf}|{side}|{z['t'].isoformat()}", "tf": tf, "side": side,
                            "top": z["top"], "bot": z["bot"], "kind": kind})
        for side, f, ob in ((1, e["bull"], e["bob"]), (-1, e["bear"], e["sob"])):
            if f["top"] is None or ob["top"] is None or f["state"] >= 3 or not f.get("t") or not ob.get("t"):
                continue
            if abs((f["t"] - ob["t"]).total_seconds()) > 2 * TF_SEC[tf]:
                continue                      # pas la meme impulsion
            top, bot = max(f["top"], ob["top"]), min(f["bot"], ob["bot"])
            out.append({"key": f"combo|{tf}|{side}|{f['t'].isoformat()}", "tf": tf, "side": side, "top": top, "bot": bot,
                        "kind": "combo"})
    return out


def scenarios(st, a):
    """Suit chaque OB + FVG H1/H4 : formation -> retour du prix dedans -> zone cassee."""
    first = "scen" not in st
    sc = st.setdefault("scen", {})
    bar = a["m15"][-1]
    c, l, h = a["c"], bar["l"], bar["h"]
    kz = killzone_now(bar["t"])
    alive = set()
    for z in combos(a):
        alive.add(z["key"])
        mem = sc.get(z["key"])
        up = z["side"] == 1
        short, expl = ZONE_INFO[z["kind"]]
        nm = f"{short} {'acheteur' if up else 'vendeur'} {z['tf']}"
        expl = expl.format(sens="haussiers" if up else "baissiers", inverse="vendeur" if up else "acheteur",
                           role="support (rebond vers le haut)" if up else "résistance (rejet vers le bas)")
        rng = f"{px(z['bot'])} – {px(z['top'])}"
        if mem is not None and mem["stage"] == "dead":
            continue
        if mem is None:
            if not first and not kz:
                continue                  # annonce gardee pour la prochaine killzone
            sc[z["key"]] = {"stage": "new", "top": z["top"], "bot": z["bot"], "side": z["side"], "tf": z["tf"],
                            "name": nm, "at": now_utc().isoformat()}
            if first:
                continue                  # premier passage : on memorise sans envoyer
            sc[z["key"]]["announced"] = True
            log_event(st, f"🧭 Nouvelle zone : {nm} {rng}")
            continue
        inside = (l <= z["top"] and c >= z["bot"]) if up else (h >= z["bot"] and c <= z["top"])
        if mem["stage"] == "new" and inside and kz:
            mem["stage"] = "inzone"
            n_, _ = stars(a, z["side"])
            send(f"🎯 Prix dans la zone {nm} ({rng}) · {star_str(n_)} {n_}/5\n"
                 f"➡️ Prochaine étape : CHoCH M15 {'▲' if up else '▼'} = signal possible."
                 + (f"\n📰 Annonce en cours ({NEWS_NOW}) : on n'entre pas." if NEWS_NOW else ""), silent=True)
    for key, mem in list(sc.items()):
        if mem["stage"] == "dead":
            if now_utc() - dt.datetime.fromisoformat(mem.get("at", now_utc().isoformat())) > dt.timedelta(days=6):
                del sc[key]
            continue
        up = mem["side"] == 1
        broken = (c < mem["bot"]) if up else (c > mem["top"])
        if broken:
            if not first and mem.get("announced"):
                log_event(st, f"❌ Zone cassée : {mem.get('name', 'zone')}")
            mem["stage"] = "dead"
            mem["at"] = now_utc().isoformat()
        elif key not in alive and now_utc() - dt.datetime.fromisoformat(mem.get("at", now_utc().isoformat())) > dt.timedelta(days=5):
            del sc[key]



# ---------- Calendrier economique : annonces USD a fort impact ----------
def news_events(st):
    """Annonces USD 'High' de la semaine (mises en cache 6 h dans state.json)."""
    cal = st.get("cal") or {}
    fresh = cal.get("at") and now_utc() - dt.datetime.fromisoformat(cal["at"]) < dt.timedelta(hours=6)
    if not fresh:
        try:
            r = requests.get(NEWS_URL, timeout=20, headers={"User-Agent": "robot-ict-gold"})
            evs = []
            for e in r.json():
                if e.get("country") != "USD" or e.get("impact") != "High":
                    continue
                t = dt.datetime.fromisoformat(e["date"]).astimezone(dt.timezone.utc)
                evs.append({"t": t.isoformat(), "title": e.get("title", "Annonce USD")})
            cal = {"at": now_utc().isoformat(), "events": evs}
            st["cal"] = cal
        except Exception as ex:
            print("Calendrier economique indisponible :", ex)
    return [{"t": dt.datetime.fromisoformat(e["t"]), "title": e["title"]} for e in cal.get("events", [])]


def news_check(st):
    """Met a jour NEWS_NOW, previent 30 min avant une annonce."""
    global NEWS_NOW
    NEWS_NOW = None
    if not NEWS_ON:
        return
    now = now_utc()
    warned = st.setdefault("news_warned", [])
    for e in news_events(st):
        dmin = (e["t"] - now).total_seconds() / 60
        if -NEWS_WINDOW_MIN <= dmin <= NEWS_WINDOW_MIN:
            NEWS_NOW = f"{e['title']} à {paris(e['t'])[-5:]}"
        key = e["t"].isoformat() + e["title"]
        if 0 < dmin <= 45 and key not in warned:
            warned.append(key)
            a_ = paris(e["t"] - dt.timedelta(minutes=NEWS_WINDOW_MIN))[-5:]
            b_ = paris(e["t"] + dt.timedelta(minutes=NEWS_WINDOW_MIN))[-5:]
            send(f"📰 ANNONCE IMPORTANTE à {paris(e['t'])[-5:]} : {e['title']} (USD, impact fort)\n"
                 f"⛔ Pas de trade de {a_} à {b_}. Le prix peut bouger de plusieurs dizaines de dollars en une bougie, "
                 f"les zones ne tiennent plus et les SL peuvent glisser. On regarde, on n'agit pas.")
    del warned[:-50]


def news_today_line(st):
    if not NEWS_ON:
        return None
    today = paris_dt(now_utc()).date()
    evs = [e for e in news_events(st) if paris_dt(e["t"]).date() == today]
    if not evs:
        return "📰 Annonces USD importantes aujourd'hui : aucune"
    return "📰 Annonces USD importantes aujourd'hui : " + " · ".join(f"{paris(e['t'])[-5:]} {e['title']}" for e in evs) + \
           " → pas de trade 30 min avant et après"


def news_guard(text):
    """Pendant une annonce : l'alerte devient silencieuse et previent de ne pas entrer."""
    if NEWS_NOW:
        return f"📰 ANNONCE EN COURS ({NEWS_NOW}) : NE PAS ENTRER MAINTENANT, attends que ça se calme.\n\n" + text, True
    return text, False

# ---------- OPR : Open Price Range (ouverture de New York) ----------
def ny_dt(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return t - dt.timedelta(hours=5)


def fetch_m5(size=150):
    params = {"symbol": SYMBOL, "interval": "5min", "outputsize": size, "timezone": "UTC", "order": "ASC", "apikey": TD_KEY}
    j = requests.get("https://api.twelvedata.com/time_series", params=params, timeout=40).json()
    if j.get("status") != "ok":
        raise RuntimeError(f"Twelve Data (5min) : {j.get('message', j)}")
    out = []
    for v in j["values"]:
        t = dt.datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
        out.append({"t": t, "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"])})
    return [b for b in out if b["t"] + dt.timedelta(minutes=5) <= now_utc()]     # bougies cloturees seulement


def opr_scan(bars, day):
    """Regles de la video : OPR = plus haut / plus bas de 9h30-10h00 New York (15h30-16h00 Paris).
    En M5 : le prix prend un cote de l'OPR, REVIENT a l'interieur, puis forme un FVG dans l'autre sens
    -> entree a la cloture de la 3e bougie du FVG, SL sous / sur le CORPS des bougies, TP a 2R.
    Pas de trade si l'autre cote de l'OPR a deja ete pris."""
    today = [b for b in bars if ny_dt(b["t"]).date() == day]
    box = [b for b in today if 570 <= ny_dt(b["t"]).hour * 60 + ny_dt(b["t"]).minute < 600]
    if len(box) < 6:
        return None
    hi, lo = max(b["h"] for b in box), min(b["l"] for b in box)
    res = {"hi": hi, "lo": lo, "trade": None, "taken": None, "both": False}
    after = [b for b in today if ny_dt(b["t"]).hour * 60 + ny_dt(b["t"]).minute >= 600]
    side, k0, back = None, None, False
    for k, b in enumerate(after):
        if side is None:
            if b["l"] < lo:
                side, k0 = 1, k           # bas pris -> on cherche un ACHAT
            elif b["h"] > hi:
                side, k0 = -1, k          # haut pris -> on cherche une VENTE
            if side is None:
                continue
            res["taken"] = "bas" if side == 1 else "haut"
        if (side == 1 and b["h"] > hi) or (side == -1 and b["l"] < lo):
            res["both"] = True            # l'autre cote est pris : journee terminee
            return res
        if lo < b["c"] < hi:
            back = True
        if not back or k - k0 < 2:
            continue
        b2, b1 = after[k - 2], after[k - 1]
        mins = ny_dt(b["t"]).hour * 60 + ny_dt(b["t"]).minute
        inside = lo < b["c"] < hi
        if side == 1 and b["l"] > b2["h"] and inside and mins <= OPR_LAST_ENTRY_NY:
            sl = min(min(x["o"], x["c"]) for x in after[k0:k + 1])
            if sl < b["c"]:
                res["trade"] = {"dir": 1, "t": b["t"], "entry": b["c"], "sl": sl, "tp": b["c"] + OPR_RR * (b["c"] - sl), "k": k}
                break
        if side == -1 and b["h"] < b2["l"] and inside and mins <= OPR_LAST_ENTRY_NY:
            sl = max(max(x["o"], x["c"]) for x in after[k0:k + 1])
            if sl > b["c"]:
                res["trade"] = {"dir": -1, "t": b["t"], "entry": b["c"], "sl": sl, "tp": b["c"] - OPR_RR * (sl - b["c"]), "k": k}
                break
    tr = res["trade"]
    if tr:                                 # suivi : TP ou SL touche ensuite ?
        tr["result"] = None
        tr["last"] = after[-1]["c"] if after else tr["entry"]
        for b in after[tr["k"] + 1:]:
            if (b["l"] <= tr["sl"]) if tr["dir"] == 1 else (b["h"] >= tr["sl"]):
                tr["result"] = "SL"
                break
            if (b["h"] >= tr["tp"]) if tr["dir"] == 1 else (b["l"] <= tr["tp"]):
                tr["result"] = "TP"
                break
    return res


def opr(st, a):
    if not OPR_ON:
        return
    nyn = ny_dt(now_utc())
    mins = nyn.hour * 60 + nyn.minute
    if nyn.weekday() >= 5 or not (600 <= mins <= 16 * 60 + 30):     # de 10h00 a 16h30 New York
        return
    try:
        bars = fetch_m5()
    except Exception as ex:
        print("OPR : bougies 5 min indisponibles :", ex)
        return
    day = nyn.date()
    cur = bars[-1]["c"] if bars else a.get("c")
    res = opr_scan(bars, day)
    if not res:
        return
    o = st.setdefault("opr", {})
    if o.get("day") != day.isoformat():
        o.clear()
        o["day"] = day.isoformat()
    hi, lo = res["hi"], res["lo"]
    if not o.get("box"):
        o["box"] = True
        send("\n".join([
            f"📦 OPR DU JOUR (ouverture de New York, bougie 15h30-16h00 Paris)",
            f"Haut ≈ {px(hi)} · Bas ≈ {px(lo)} · hauteur ≈ {px(hi - lo)}",
            "",
            "👉 Le plan (en M5) : attendre que le prix prenne le HAUT ou le BAS de la boîte, qu'il REVIENNE dedans, "
            "puis qu'il forme un FVG dans l'autre sens. Entrée à la clôture de la 3e bougie du FVG, "
            "SL sous le CORPS des bougies (pas la mèche), TP à 2 fois le risque.",
            "Si le prix prend les DEUX côtés avant ça : pas de trade aujourd'hui.",
        ]), silent=True)
    if res["taken"] and not o.get("taken"):
        o["taken"] = True
        up = res["taken"] == "bas"
        send(f"📦 OPR : le {res['taken'].upper()} de la boîte ({px(lo if up else hi)}) vient d'être pris. "
             f"J'attends maintenant le retour du prix DANS la boîte + un FVG {'acheteur' if up else 'vendeur'}.", silent=True)
    if res["both"] and not o.get("both") and not o.get("trade"):
        o["both"] = True
        send("📦 OPR : les deux côtés de la boîte ont été pris. Pas de trade OPR aujourd'hui, on n'insiste pas.", silent=True)
    tr = res["trade"]

    def status(tr):
        risk = abs(tr["entry"] - tr["sl"])
        if tr.get("result") == "TP":
            return "✅ RÉSULTAT : TP atteint (+2 R)"
        if tr.get("result") == "SL":
            return "❌ RÉSULTAT : SL touché (-1 R)"
        r = (tr["last"] - tr["entry"]) / risk * tr["dir"] if risk > 0 else 0
        return f"⏳ EN COURS : ni TP ni SL pour l'instant ({'+' if r >= 0 else ''}{r:.1f} R en ce moment)"

    if tr and not o.get("trade"):
        o["trade"] = True
        up = tr["dir"] == 1
        late = (now_utc() - (tr["t"] + dt.timedelta(minutes=5))).total_seconds() / 60
        if tr.get("result"):
            o["result"] = True
        if late > 12:
            send("\n".join([
                f"📦 OPR : un setup {'ACHAT' if up else 'VENTE'} est apparu à {paris(tr['t'] + dt.timedelta(minutes=5))}, "
                f"il y a {int(late)} min : trop tard pour entrer maintenant.",
                f"Entrée ≈ {px(tr['entry'])} · SL ≈ {px(tr['sl'])} · TP ≈ {px(tr['tp'])}",
                status(tr),
            ]), silent=True)
            return
        send("\n".join([
            *([f"📰 ANNONCE EN COURS ({NEWS_NOW}) : NE PAS ENTRER MAINTENANT."] if NEWS_NOW else []),
            f"🔔 SETUP OPR : {'ACHAT' if up else 'VENTE'} sur l'OR",
            f"🕐 signal à {paris(tr['t'] + dt.timedelta(minutes=5))} (il y a ≈ {int(late)} min) · prix actuel ≈ {px(cur)}",
            "",
            f"✓ Le {'bas' if up else 'haut'} de l'OPR a été pris ({px(lo if up else hi)})",
            "✓ Le prix est revenu DANS la boîte",
            f"✓ Un FVG {'acheteur' if up else 'vendeur'} s'est formé en M5",
            "",
            f"Entrée ≈ {px(tr['entry'])}",
            f"SL ≈ {px(tr['sl'])} ({'sous le' if up else 'au-dessus du'} corps des bougies)",
            f"TP ≈ {px(tr['tp'])} (2 fois le risque)",
            "",
            *(stars_txt(a, tr["dir"]) if "E" in a else
              st.get("stars_cache", {}).get(str(tr["dir"]), ["⭐ NOTE : calculée au prochain passage complet"])),
            "",
            "ℹ️ Selon les règles de la vidéo, ce setup est VALIDE. La note sur 5 ajoute l'avis ICT par-dessus.",
            "",
            "⚠️ Le robot regarde toutes les 15 min : si le prix est déjà loin de l'entrée, ne cours pas après. "
            "Vérifie sur TradingView en M5. Les prix (≈) peuvent varier de quelques dollars avec ton courtier.",
        ]), silent=bool(NEWS_NOW))
    if tr and tr.get("result") and not o.get("result"):
        o["result"] = True
        ok = tr["result"] == "TP"
        send(f"📦 OPR du jour ({'achat' if tr['dir'] == 1 else 'vente'} à {px(tr['entry'])}) : "
             f"{'✅ TP ATTEINT (+2 R)' if ok else '❌ SL touché (-1 R)'}. "
             f"{'Bien joué pour ceux qui l’ont pris.' if ok else 'Ça arrive : une perte de 1 R, le plan reste bon sur la durée.'}",
             silent=True)


def daily_playbook(st, a):
    """Les classiques de l'or en intraday : range Asie, Judas swing de Londres, plus haut / plus bas d'hier."""
    bar = a["m15"][-1]
    kz = killzone_now(bar["t"])
    if not kz:
        return
    ds, se = day_sweeps(a)
    pb = st.setdefault("playbook", {})
    if pb.get("day") != se["today"]:
        pb.clear()
        pb["day"] = se["today"]
        if se["asiaH"] is not None:
            log_event(st, f"🌏 Range Asie {pxi(se['asiaL'])}–{pxi(se['asiaH'])}")
    for side in ("S", "B"):
        for nm, lvl, t in ds[side]:
            key = f"{side}|{nm}"
            if key in pb or now_utc() - t > dt.timedelta(hours=3):
                continue
            pb[key] = True
            up = side == "S"
            n_, _ = stars(a, 1 if up else -1)
            send(f"🪤 Piège possible : {nm} ({pxi(lvl)}) pris puis rejeté · {star_str(n_)} {n_}/5\n"
                 f"➡️ {'Hausse' if up else 'Baisse'} possible si CHoCH M15 {'▲' if up else '▼'}."
                 + (f"\n📰 Annonce en cours ({NEWS_NOW}) : on n'entre pas." if NEWS_NOW else ""), silent=True)


def journal(st, a):
    """Journal de bord : ce qui vient d'apparaitre en H4 / H1 (et CHoCH M15 en killzone).
    Un seul message silencieux par passage, seulement s'il y a du nouveau."""
    if not JOURNAL_ON:
        return
    if JOURNAL_KZ_ONLY and st.get("journal") and killzone_now(a["bar"]["t"]) is None:
        return                            # hors killzone : on garde tout pour la prochaine killzone
    jr = st.setdefault("journal", {})
    lines = []
    ev_txt = {2: ("🔄", "CHoCH ▲", "retournement à la HAUSSE"), -2: ("🔄", "CHoCH ▼", "retournement à la BAISSE"),
              1: ("📈", "BOS ▲", "la hausse continue"), -1: ("📉", "BOS ▼", "la baisse continue")}
    tfs = list(JOURNAL_TFS) + (["M15"] if JOURNAL_M15_CHOCH else [])
    for tf in tfs:
        e = a["E"][tf]
        mem = jr.get(tf)
        evs = e["events"]
        last_ev = evs[-1]["t"].isoformat() if evs else ""
        zones = {z: (e[z]["t"].isoformat() if e[z].get("t") else "") for z in ("bull", "bear", "bob", "sob")}
        jr[tf] = {"ev": last_ev, **zones,
                  "eqH": e["eqH"]["t"].isoformat() if e.get("eqH") else "",
                  "eqL": e["eqL"]["t"].isoformat() if e.get("eqL") else ""}
        if mem is None:
            continue                      # premiere fois : on memorise sans envoyer (pas d'avalanche)
        for ev in evs:
            if ev["t"].isoformat() <= mem.get("ev", "") or now_utc() - ev["t"] > dt.timedelta(hours=16):
                continue
            if tf == "M15" and (abs(ev["ev"]) != 2 or killzone_now(ev["t"]) is None):
                continue
            ic, nm, sens = ev_txt[ev["ev"]]
            lines.append(f"{ic} {nm} en {tf} (cassure de ≈ {px(ev['level'])}) : {sens}")
        if tf == "M15":
            continue
        for key, nm, expl in (("eqH", "DOUBLE SOMMET (EQH)", "deux sommets à la même hauteur : plein d'ordres stop au-dessus, le prix aime aller les chercher"),
                              ("eqL", "DOUBLE CREUX (EQL)", "deux creux à la même hauteur : plein d'ordres stop en dessous, le prix aime aller les chercher")):
            zq = e.get(key)
            stamp = zq["t"].isoformat() if zq else ""
            if stamp and stamp > mem.get(key, "") and now_utc() - zq["t"] < dt.timedelta(hours=16):
                lines.append(f"〰️ {nm} {tf} ≈ {px(zq['level'])} : {expl}")
            jr[tf][key] = stamp or mem.get(key, "")
        for z, ic, nm, expl in (("bull", "🟩", "FVG acheteur", "zone où le prix peut revenir avant de monter"),
                                ("bob", "🟩", "OB acheteur", "zone où des acheteurs ont lancé la hausse"),
                                ("bear", "🟥", "FVG vendeur", "zone où le prix peut revenir avant de baisser"),
                                ("sob", "🟥", "OB vendeur", "zone où des vendeurs ont lancé la baisse")):
            zz = e[z]
            if zones[z] and zones[z] != mem.get(z, "") and zz.get("top") is not None:
                lines.append(f"{ic} {'Nouvel' if nm.startswith('OB') else 'Nouveau'} {nm} {tf} : {px(zz['bot'])} – {px(zz['top'])} ({expl})")
    if not lines:
        return
    if len(lines) > 10:
        lines = lines[-10:]
    head = f"📓 JOURNAL · {paris(a['bar']['t'])} · or ≈ {px(a['c'])}"
    foot = "ℹ️ Juste pour suivre le marché, ce n'est pas un signal de trade. Les niveaux exacts : sur TradingView."
    send("\n".join([head, ""] + lines + ["", foot]), silent=JOURNAL_SILENT)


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
            short = ((("Vendeurs piégés → hausse possible." if side == "S" else "Acheteurs piégés → baisse possible."))
                     if swept else ("Pas un piège : la baisse peut continuer." if side == "S" else "Pas un piège : la hausse peut continuer."))
            log_event(st, f"⚡ {name} {'prise' if swept else 'cassée'}")
            if killzone_now(now_utc()) or tf in ("D", "H4"):
                stt = plan_state(a, (st.get("suivi") or {}).get("side") or 0)
                send_visual(a, st, stt, "now", prefix=f"⚡ LIQUIDITÉ {name} {'PRISE ✓' if swept else 'CASSÉE'}\n{short}",
                            silent=killzone_now(now_utc()) is None)
    del sent[:-200]



# ====================================================
# SUIVI EN DIRECT
# - un TABLEAU DE BORD epingle en haut de Telegram, mis a jour a chaque passage (sans sonnerie)
# - une alerte claire a chaque CHANGEMENT IMPORTANT (biais, zone atteinte, liquidite prise, CHoCH, plan annule)
# - le suivi du trade : break-even, SL qui monte, TP / SL touche
# ====================================================
SUIVI_ON = True
DASHBOARD_ON = True


def _tg(method, payload):
    if not TG_TOKEN:
        return {}
    try:
        return requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=payload, timeout=30).json()
    except Exception as ex:
        print("Telegram", method, ex)
        return {}


def log_event(st, txt):
    ev = st.setdefault("events", [])
    ev.append([now_utc().isoformat(), txt])
    del ev[:-8]


def _bars_recent(a, n=16):
    bars = list(a["m15"][-n:])
    if a["live"].get("M15"):
        bars.append(a["live"]["M15"])
    return bars


def _choch_level(a, side, ext_t):
    """Niveau a casser pour le CHoCH M15 : le dernier petit sommet (achat) / petit creux (vente) avant l'extreme."""
    bars = [b for b in a["m15"] if b["t"] < ext_t][-40:]
    for j in range(len(bars) - 3, 1, -1):
        b = bars[j]
        if side == 1 and b["h"] > bars[j - 1]["h"] and b["h"] > bars[j - 2]["h"] and b["h"] >= bars[j + 1]["h"] and b["h"] >= bars[j + 2]["h"]:
            return b["h"]
        if side == -1 and b["l"] < bars[j - 1]["l"] and b["l"] < bars[j - 2]["l"] and b["l"] <= bars[j + 1]["l"] and b["l"] <= bars[j + 2]["l"]:
            return b["l"]
    if bars:
        return max(b["h"] for b in bars[-3:]) if side == 1 else min(b["l"] for b in bars[-3:])
    return None


def plan_state(a, prev_side=0):
    """Le plan du moment, comme la ligne PLAN de l'indicateur : biais, zone, liquidite, CHoCH, cible, invalidation."""
    score, _ = bias_score(a)
    side = 1 if score >= 4 else -1 if score <= -4 else 0
    if side == 0 and prev_side and score * prev_side >= 2:
        side = prev_side                       # anti-yoyo : on garde le biais tant qu'il reste nettement de ce cote
    stt = {"side": side, "score": score, "s1": False, "s2": False, "s3": False, "zone": None, "zkey": None}
    if not side:
        return stt
    atr4 = a["E"]["H4"]["atr"][-1] if a["E"]["H4"]["atr"] else 0
    zones = [z for z in htf_zones(a, side) if not atr4 or abs((z["top"] + z["bot"]) / 2 - a["c"]) <= 4 * atr4]   # zones pas trop loin
    H1 = a["E"]["H1"]
    good = [z for z in zones if ((pd_of(H1, (z["top"] + z["bot"]) / 2) or 0.5) <= 0.5) == (side == 1)]
    z = (good or zones or [None])[0]
    bars = _bars_recent(a)
    c = a["c"]
    if side == 1:
        ext = min(bars, key=lambda b: b["l"])
    else:
        ext = max(bars, key=lambda b: b["h"])
    if z:
        stt["zone"] = f"{z['nm']} {z['tf']} {px(z['bot'])}–{px(z['top'])}"
        stt["zkey"] = f"{z['nm']}|{z['tf']}|{round(z['bot'], 1)}"
        stt["s1"] = (ext["l"] <= z["top"] and c >= z["bot"]) if side == 1 else (ext["h"] >= z["bot"] and c <= z["top"])
        stt["inv"] = z["bot"] if side == 1 else z["top"]
        stt["inside"] = z["bot"] <= c <= z["top"]
    stt["s2"] = bool(a["recentSsl"] if side == 1 else a["recentBsl"])
    evs = [e for e in a["E"]["M15"]["events"] if e["t"] > ext["t"] and ((e["ev"] > 0) if side == 1 else (e["ev"] < 0))]
    stt["s3"] = stt["s1"] and bool(evs)
    stt["chLvl"] = _choch_level(a, side, ext["t"])
    stt["tgt"] = a["nBSL"] if side == 1 else a["nSSL"]
    stt["tgtS"] = a["nBSLs"] if side == 1 else a["nSSLs"]
    return stt


def plan_lines(stt, a):
    """Le plan en 4 cases : ✅ fait, ⏳ on attend ca, ⬜ plus tard."""
    side = stt["side"]
    if not side:
        return ["⚪ Biais NEUTRE : les indices sont partagés, je ne force rien.",
                "👉 Maintenant : rien à faire, j'attends que le marché choisisse un camp."]
    up = side == 1
    d1 = stt["zone"] is None or stt["s1"]
    d3 = d1 and stt["s3"]
    i1 = "✅" if d1 else "⏳"
    i2 = "✅" if stt["s2"] else "☆"
    i3 = "✅" if d3 else ("⏳" if d1 else "⬜")
    i4 = "⏳" if d3 else "⬜"
    ch = stt.get("chLvl")
    L = [f"{'🟢 ACHAT' if up else '🔴 VENTE'} en préparation (biais {stt['score']:+d})"]
    if stt["zone"]:
        L.append(f"{i1} 1. le prix va dans la zone {stt['zone']}" + (" (il y est)" if stt.get("inside") else ""))
    L.append(f"{i2} 2. {'SSL' if up else 'BSL'} prise (bonus, rend le setup plus fort)")
    L.append(f"{i3} 3. CHoCH M15 {'▲' if up else '▼'}" + (f" : une bougie M15 clôture {'au-dessus de' if up else 'en dessous de'} {px(ch)}" if ch else ""))
    L.append(f"{i4} 4. {'ACHAT' if up else 'VENTE'}" + (f" vers {'BSL' if up else 'SSL'} {stt['tgtS']} {px(stt['tgt'])}" if stt.get("tgt") is not None else ""))
    if not d1:
        now = f"rien à faire : j'attends que le prix aille dans la zone ({stt['zone']})."
    elif not d3:
        now = (f"PRÉPARE-TOI : j'attends une clôture M15 {'au-dessus de' if up else 'en dessous de'} {px(ch)}." if ch
               else "PRÉPARE-TOI : j'attends le CHoCH M15.")
        if killzone_now(a["bar"]["t"]) is None and KILLZONES_ON:
            now += " (hors killzone : on attend 8h ou 13h)"
    else:
        now = "le setup est complet : regarde l'alerte d'entrée et TradingView."
    L.append(f"👉 Maintenant : {now}")
    if stt.get("inv") is not None:
        L.append(f"❌ Annulé si une bougie H1 clôture {'sous' if up else 'au-dessus de'} {px(stt['inv'])}")
    return L


def dashboard_text(st, a, stt):
    L = [f"📋 TABLEAU DE BORD · mis à jour {paris(now_utc())} · or ≈ {px(a['c'])}",
         "(ce message se met à jour tout seul, il reste épinglé en haut)", ""]
    L += plan_lines(stt, a)
    tr = st.get("trade")
    if tr and tr.get("status") == "EN COURS":
        L += ["", f"📌 TRADE EN COURS : {'ACHAT' if tr['dir'] == 1 else 'VENTE'} à {px(tr['entry'])} · SL actuel {px(tr['sl'])} · TP {px(tr['tp'])}"]
    kz = killzone_now(now_utc())
    L += ["", f"⏰ {'Killzone ' + kz + ' en cours' if kz else 'Hors killzone'}"]
    ev = st.get("events", [])
    if ev:
        L += ["", "📜 Derniers événements :"]
        for t, txt in ev[-6:][::-1]:
            L.append(f"• {paris(dt.datetime.fromisoformat(t))} : {txt}")
    return "\n".join(L)


def update_dashboard(st, text):
    if not DASHBOARD_ON or not TG_TOKEN:
        return
    mid = st.get("dash_id")
    if mid:
        r = _tg("editMessageText", {"chat_id": TG_CHAT, "message_id": mid, "text": text[:4096], "disable_web_page_preview": True})
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    r = _tg("sendMessage", {"chat_id": TG_CHAT, "text": text[:4096], "disable_notification": True, "reply_markup": KEYBOARD})
    mid = (r.get("result") or {}).get("message_id")
    if mid:
        st["dash_id"] = mid
        _tg("pinChatMessage", {"chat_id": TG_CHAT, "message_id": mid, "disable_notification": True})


def suivi(st, a):
    """Compare le plan avec celui du passage precedent et previent a chaque changement important."""
    if not SUIVI_ON:
        return
    old = st.get("suivi") or {}
    stt = plan_state(a, old.get("side") or 0)
    news = []
    loud = False
    side, oside = stt["side"], old.get("side")
    nm = {1: "🟢 ACHETEUR", -1: "🔴 VENDEUR", 0: "⚪ NEUTRE"}
    if oside is not None and side != oside:
        why = (a["up"] if side == 1 else a["down"] if side == -1 else [])[:2]
        news.append(f"🔄 Le biais change : {nm[oside]} → {nm[side]}" + ("\nPourquoi : " + " · ".join(why) if why else ""))
        loud = side != 0
    elif side and oside == side:
        if old.get("zkey") and stt["zkey"] != old.get("zkey"):
            if old.get("s1"):
                news.append(f"❌ La zone {old.get('zone')} n'a pas tenu : ce plan est annulé." + (f"\nNouvelle zone à surveiller : {stt['zone']}" if stt["zone"] else ""))
                loud = True
            elif stt["zone"]:
                news.append(f"🔁 Nouvelle zone à surveiller : {stt['zone']}")
        if stt["s1"] and not old.get("s1") and stt["zone"]:
            news.append(f"📍 Le prix est arrivé dans la zone {stt['zone']}. C'est là que {'les acheteurs' if side == 1 else 'les vendeurs'} doivent se montrer.")
            loud = True
        if stt["s2"] and not old.get("s2"):
            news.append(f"💧 {'SSL' if side == 1 else 'BSL'} prise : {'les vendeurs' if side == 1 else 'les acheteurs'} sont piégés, le setup devient plus fort.")
        if stt["s3"] and not old.get("s3"):
            news.append(f"✅ CHoCH M15 {'▲' if side == 1 else '▼'} : {'les acheteurs' if side == 1 else 'les vendeurs'} reprennent la main. Le setup est presque complet.")
            loud = True
    st["suivi"] = {k: stt.get(k) for k in ("side", "zkey", "zone", "s1", "s2", "s3")}
    for n in news:
        log_event(st, n.split("\n")[0])
    if news:
        kz = killzone_now(now_utc())
        quiet = not kz and not (7 * 60 <= paris_minutes(now_utc()) <= 22 * 60)
        k, _, _ = step_now(a, stt)
        tag = f"🔔 PRÉ-ALERTE {'ACHAT' if stt['side'] == 1 else 'VENTE' if stt['side'] == -1 else ''} · étape {k}/4" if stt["side"] else "🔔 SUIVI"
        pre = tag + "\n" + "\n".join(x.split("\n")[0] for x in news)
        send_visual(a, st, stt, "now", prefix=pre[:400],
                    silent=(not loud) or quiet or (KILLZONES_ON and not kz and "biais" not in news[0]))
    update_dashboard(st, dashboard_text(st, a, stt))


def start_trade(st, a, s):
    p = a["plan"].get(s) or {}
    if not p.get("entry") or not p.get("sl") or not p.get("tp"):
        return
    st["trade"] = {"dir": s, "entry": p["entry"], "sl": p["sl"], "sl0": p["sl"], "tp": p["tp"],
                   "risk": abs(p["entry"] - p["sl"]), "t": a["bar"]["t"].isoformat(), "step": -1, "status": "EN COURS"}
    log_event(st, f"🔔 Signal {'ACHAT' if s == 1 else 'VENTE'} à {px(p['entry'])}")


def track_trade(st, a):
    """Suit le dernier signal : SL dynamique (break-even a 1R, puis +1R a 2R...) et resultat."""
    tr = st.get("trade")
    if not tr or tr.get("status") != "EN COURS":
        return
    t0 = dt.datetime.fromisoformat(tr["t"])
    tdone = dt.datetime.fromisoformat(tr["done"]) if tr.get("done") else t0
    bars = [b for b in a["m15"] if b["t"] > tdone]          # seulement les bougies pas encore regardees
    if bars:
        tr["done"] = bars[-1]["t"].isoformat()
    if a["live"].get("M15") and a["live"]["M15"]["t"] > tdone:
        bars.append(a["live"]["M15"])
    d, e, R = tr["dir"], tr["entry"], tr["risk"]
    msgs = []
    for b in bars:
        hitSL = b["l"] <= tr["sl"] if d == 1 else b["h"] >= tr["sl"]
        hitTP = b["h"] >= tr["tp"] if d == 1 else b["l"] <= tr["tp"]
        if hitSL or hitTP:
            if hitSL:
                r = (tr["sl"] - e) / R * d if R else -1
                tr["status"] = "SORTI"
                if r > 0.05:
                    msgs.append(f"✅ Trade sorti EN GAIN par le SL dynamique : +{r:.1f} R")
                elif r > -0.05:
                    msgs.append("➖ Trade sorti au BREAK-EVEN : 0 R, rien perdu")
                else:
                    msgs.append("❌ Trade STOPPÉ : -1 R. Ça fait partie du jeu, on respecte le plan.")
            else:
                tr["status"] = "TP"
                msgs.append(f"🏆 TP ATTEINT : +{abs(tr['tp'] - e) / R:.1f} R")
            break
        best = (b["h"] - e) / R if d == 1 else (e - b["l"]) / R
        step = int(best) - 1 if best >= 1 else -1      # 0 = break-even, 1 = +1R...
        if step > tr["step"]:
            tr["step"] = step
            tr["sl"] = e + d * step * R
            msgs.append("🛡 Le trade gagne 1 R : mets ton SL au PRIX D'ENTRÉE (" + px(tr["sl"]) + "). Tu ne peux plus perdre." if step == 0
                        else f"🛡 Le trade gagne {step + 1} R : monte ton SL à +{step} R ({px(tr['sl'])}).")
    if not msgs and now_utc() - t0 > dt.timedelta(hours=SIG_EXPIRE_H):
        tr["status"] = "EXPIRE"
        msgs.append("⌛ Trade expiré (ni TP ni SL en 24 h) : à fermer à la main si tu l'as pris.")
    if msgs:
        head = f"📌 SUIVI DU TRADE {'ACHAT' if d == 1 else 'VENTE'} (entrée {px(e)}, TP {px(tr['tp'])})"
        send(head + "\n" + "\n".join(msgs))
        for m in msgs:
            log_event(st, m)


# ====================================================
# 8. V8 : MESSAGES VISUELS
# Un graphique annote (zones, liquidites, entree, SL, TP, scenarios A/B)
# + un texte court. Boutons : Maintenant / Plan / Tableau / Aide.
# ====================================================
CHART_NOW = "chart_now.png"
CHART_PLAN = "chart_plan.png"
ARW = {1: "▲", -1: "▼", 0: "—"}


def pxi(x):
    """Prix arrondi, facile a lire : 4 312"""
    if x is None:
        return "?"
    return f"{x:,.0f}".replace(",", " ")


def star_str(n):
    return "⭐" * n + "☆" * (5 - n)


def mtf_line(a):
    E = a["E"]
    out = []
    for tf in ("D", "H4", "H1", "M15"):
        e = E[tf]
        s = ARW[e["trend"]]
        if e["trend"] and e["ret"]:
            s += " repli" if e["trend"] == 1 else " rebond"
        out.append(f"{'Daily' if tf == 'D' else tf} {s}")
    return " · ".join(out)


def mtf_read(a, side):
    """La lecture multi-timeframes en une phrase."""
    E = a["E"]
    D, H4, H1 = E["D"]["trend"], E["H4"]["trend"], E["H1"]["trend"]
    if D and H4 == D:
        base = f"Daily et H4 {'montent' if D == 1 else 'baissent'}"
        if H1 == -D or E["H1"]["ret"]:
            base += f", H1 en {'repli' if D == 1 else 'rebond'} → on {'achète le repli' if D == 1 else 'vend le rebond'}"
        else:
            base += f", H1 suit → tendance propre, on attend un {'repli' if D == 1 else 'rebond'} pour entrer"
    elif D and H4 and H4 != D:
        base = f"H4 va contre le Daily → correction, prudence (cibles plus proches)"
    else:
        base = "pas de direction claire en haut → patience"
    return base


# ---------- Moyennes mobiles (50/100/200) et RSI : informations en plus, jamais un blocage ----------
MA_LENS = (50, 100, 200)
MA_COLORS = {50: "#fb8c00", 100: "#1e88e5", 200: "#8e24aa"}
RSI_LEN = 14


def sma_series(closes, n):
    out, s_ = [], 0.0
    for i, x in enumerate(closes):
        s_ += x
        if i >= n:
            s_ -= closes[i - n]
        out.append(s_ / n if i >= n - 1 else None)
    return out


def rsi_series(closes, n=RSI_LEN):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    g = l_ = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        g += max(d, 0)
        l_ += max(-d, 0)
    g, l_ = g / n, l_ / n
    out[n] = 100 - 100 / (1 + g / l_) if l_ else 100.0
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l_ = (l_ * (n - 1) + max(-d, 0)) / n
        out[i] = 100 - 100 / (1 + g / l_) if l_ else 100.0
    return out


def ma_info(a, tf="H1"):
    """Position du prix face aux moyennes 50/100/200, dernier croisement 50/100, RSI 14."""
    bars = a["h1bars"] if tf == "H1" else a["m15"]
    closes = [b["c"] for b in bars]
    c = a["c"]
    mas = {n: sma_series(closes, n) for n in MA_LENS}
    last = {n: (mas[n][-1] if mas[n] and mas[n][-1] is not None else None) for n in MA_LENS}
    above = [n for n in MA_LENS if last[n] is not None and c > last[n]]
    below = [n for n in MA_LENS if last[n] is not None and c < last[n]]
    known = [n for n in MA_LENS if last[n] is not None]
    trend = 1 if known and len(above) == len(known) else -1 if known and len(below) == len(known) else 0
    cross = None
    m50, m100 = mas[50], mas[100]
    for k in range(len(closes) - 1, max(len(closes) - 25, 1), -1):
        if None in (m50[k], m100[k], m50[k - 1], m100[k - 1]):
            break
        if (m50[k] - m100[k]) * (m50[k - 1] - m100[k - 1]) < 0:
            cross = (1 if m50[k] > m100[k] else -1, len(closes) - 1 - k)
            break
    r = rsi_series(closes)
    rv = r[-1]
    rexit = None
    for k in range(len(r) - 1, max(len(r) - 4, 1), -1):
        if r[k] is None or r[k - 1] is None:
            break
        if r[k - 1] >= 70 > r[k]:
            rexit = -1
            break
        if r[k - 1] <= 30 < r[k]:
            rexit = 1
            break
    return {"tf": tf, "last": last, "trend": trend, "above": above, "below": below, "cross": cross,
            "rsi": rv, "rexit": rexit, "series": mas}


def ma_line(a, side):
    mi = ma_info(a, "H1")
    if mi["trend"] == 1:
        t = "prix au-dessus des MM 50/100/200 → haussier"
    elif mi["trend"] == -1:
        t = "prix sous les MM 50/100/200 → baissier"
    else:
        t = f"prix entre les moyennes (au-dessus de {'/'.join(map(str, mi['above'])) or 'aucune'}) → pas de tendance nette"
    agree = "" if not side or not mi["trend"] else (" ✓ d'accord avec le plan" if mi["trend"] == side else " ✗ contre le plan")
    rv = mi["rsi"]
    rtxt = "" if rv is None else f" · RSI {rv:.0f}" + (" surachat" if rv >= 70 else " survente" if rv <= 30 else "")
    return f"📈 H1 : {t}{agree}{rtxt}"


def ma_warn(a, side):
    """Avertissements utiles (jamais bloquants)."""
    mi = ma_info(a, "H1")
    out = []
    rv = mi["rsi"]
    if side == 1 and rv is not None and rv >= 70:
        out.append("⚠️ RSI H1 en surachat : l'achat arrive peut-être tard")
    if side == -1 and rv is not None and rv <= 30:
        out.append("⚠️ RSI H1 en survente : la vente arrive peut-être tard")
    if mi["cross"] and mi["cross"][1] <= 6:
        out.append(f"✳️ Croisement MM 50/100 {'haussier' if mi['cross'][0] == 1 else 'baissier'} récent (momentum)")
    m200 = mi["last"][200]
    atr = a["E"]["H1"]["atr"][-1] if a["E"]["H1"]["atr"] else 0
    if m200 is not None and atr and abs(a["c"] - m200) <= atr:
        out.append(f"🟣 MM200 H1 tout près ({pxi(m200)}) : support/résistance surveillé")
    return out



def proba(a, side):
    """Estimation simple a partir du score de biais (ce n'est pas une certitude)."""
    score, _ = bias_score(a)
    if not side:
        return 50
    p = 50 + abs(score) * 4
    if score * side < 0:
        p = 100 - p
    try:
        mt = ma_info(a, "H1")["trend"]
        p += 5 if mt == side else -5 if mt == -side else 0
    except Exception:
        pass
    return max(20, min(80, p))


def _zone_for(a, side):
    c = a["c"]
    atr4 = a["E"]["H4"]["atr"][-1] if a["E"]["H4"]["atr"] else 0
    zones = [z for z in htf_zones(a, side) if not atr4 or abs((z["top"] + z["bot"]) / 2 - c) <= 4 * atr4]
    H1 = a["E"]["H1"]
    good = [z for z in zones if ((pd_of(H1, (z["top"] + z["bot"]) / 2) or 0.5) <= 0.5) == (side == 1)]
    return (good or zones or [None])[0]


def scenario(a, side):
    """Entree / SL / TP d'un scenario (signal en cours si le robot en a un, sinon a partir de la zone)."""
    if not side:
        return None
    c = a["c"]
    atrH1 = a["E"]["H1"]["atr"][-1] if a["E"]["H1"]["atr"] else 0
    atrM = a["E"]["M15"]["atr"][-1] if a["E"]["M15"]["atr"] else 0
    z = _zone_for(a, side)
    tgt = a["nBSL"] if side == 1 else a["nSSL"]
    tgtS = a["nBSLs"] if side == 1 else a["nSSLs"]
    p = a["plan"].get(side)
    sc = {"side": side, "z": z, "tgtS": tgtS, "signal": False, "entry": None, "sl": None, "tp": None, "rr": None}
    if p and p.get("ok"):
        sc.update(entry=p["entry"], sl=p["sl"], tp=p["tp"], rr=p.get("rr"), signal=True)
    elif z:
        entry = (z["top"] + z["bot"]) / 2
        sl = z["bot"] - 0.3 * atrH1 if side == 1 else z["top"] + 0.3 * atrH1
        if abs(entry - sl) < atrM * MIN_SL_ATR:
            sl = entry - side * atrM * MIN_SL_ATR
        sc.update(entry=entry, sl=sl)
        if tgt is not None and (tgt - entry) * side > 0:
            sc.update(tp=tgt, rr=(tgt - entry) * side / abs(entry - sl))
        else:
            hi_, lo_ = leg(a["E"]["H1"])
            ext = hi_ if side == 1 else lo_
            if ext is not None and (ext - entry) * side > abs(entry - sl):
                sc.update(tp=ext, rr=(ext - entry) * side / abs(entry - sl),
                          tgtS="le plus haut H1" if side == 1 else "le plus bas H1")
            else:
                sc.update(tp=entry + side * 2 * abs(entry - sl), rr=2.0, tgtS="2R")
    elif tgt is not None:
        sc.update(tp=tgt)
    sc["inv"] = (z["bot"] if side == 1 else z["top"]) if z else None
    sc["dist"] = None if not z else (0 if z["bot"] <= c <= z["top"] else min(abs(c - z["top"]), abs(c - z["bot"])))
    return sc


def sl_line(sc):
    if sc.get("entry") is None or sc.get("sl") is None:
        return ""
    d = abs(sc["entry"] - sc["sl"])
    pts = round(d * 100)
    pts_s = f"{pts:,}".replace(",", " ")
    txt = f"SL ≈ {d:.0f} $ ({pts_s} pts, ≈ {d:.0f} € en 0,01)"
    return txt


def steps_of(a, stt):
    """Les 4 etapes avant l'entree : (nom, etat) avec etat = 'ok' | 'wait' | 'todo' | 'bonus'."""
    side = stt["side"]
    if not side:
        return []
    up = side == 1
    d1 = stt["zone"] is None or stt["s1"]
    d3 = d1 and stt["s3"]
    sig = bool((a["plan"].get(side) or {}).get("ok"))
    return [("Zone", "ok" if d1 else "wait"),
            ("SSL prise" if up else "BSL prise", "ok" if stt["s2"] else "bonus"),
            ("CHoCH M15", "ok" if d3 else ("wait" if d1 else "todo")),
            ("Entrée", "ok" if sig else ("wait" if d3 else "todo"))]


def step_now(a, stt):
    """(numero de l'etape, ce qu'on attend, ce qui se passe ensuite)"""
    side = stt["side"]
    if not side:
        return 0, "j'attends que le marché choisisse un camp", ""
    up = side == 1
    ch = stt.get("chLvl")
    d1 = stt["zone"] is None or stt["s1"]
    if not d1:
        return 1, f"j'attends que le prix {'descende' if up else 'monte'} dans la zone", \
            f"{'SSL' if up else 'BSL'} prise puis clôture M15 {'au-dessus de' if up else 'sous'} {pxi(ch)} = SIGNAL" if ch else "CHoCH M15 = SIGNAL"
    if not stt["s3"]:
        return 3, (f"clôture M15 {'au-dessus de' if up else 'sous'} {pxi(ch)}" if ch else "le CHoCH M15"), \
            "dès que c'est fait, je t'envoie le SIGNAL avec entrée, SL et TP"
    return 4, "setup complet : regarde le signal", "gère le trade : break-even à +1R"


def news_short(st):
    try:
        evs = news_events(st) if NEWS_ON else []
    except Exception:
        evs = []
    today = paris_dt(now_utc()).date()
    evs = [e for e in evs if paris_dt(e["t"]).date() == today and e["t"] > now_utc() - dt.timedelta(minutes=NEWS_WINDOW_MIN)]
    if not evs:
        return "📰 Pas d'annonce USD forte aujourd'hui"
    out = []
    for e in evs[:2]:
        a_ = paris(e["t"] - dt.timedelta(minutes=NEWS_WINDOW_MIN))[-5:]
        b_ = paris(e["t"] + dt.timedelta(minutes=NEWS_WINDOW_MIN))[-5:]
        out.append(f"{paris(e['t'])[-5:]} {e['title']} (pas de trade {a_}-{b_})")
    return "📰 " + " · ".join(out)


def head_line(a):
    kz = killzone_now(now_utc())
    return f"OR {pxi(a['c'])} · {paris(a['bar']['t'])[-5:]} · {'⏰ killzone ' + kz if kz else 'hors killzone'}"


def side_txt(side):
    return {1: "🟢 ACHAT", -1: "🔴 VENTE", 0: "⚪ NEUTRE"}[side]


def why_text(a, stt):
    """Pourquoi ce plan, en clair."""
    side = stt["side"]
    if not side:
        return "💡 Pourquoi : les unités de temps ne sont pas d'accord, donc pas de plan. J'attends."
    up = side == 1
    sc = scenario(a, side)
    q = a.get("pdPos")
    t = [f"💡 Pourquoi : le fond est {'haussier' if up else 'baissier'}, donc je cherche seulement des {'ACHATS' if up else 'VENTES'}."]
    if sc and sc["z"] and sc["dist"]:
        t.append(f"Le prix est trop {'haut (cher)' if up else 'bas (pas cher)'} pour {'acheter' if up else 'vendre'} maintenant : "
                 f"j'attends qu'il {'redescende' if up else 'remonte'} dans la zone {pxi(sc['z']['bot'])}–{pxi(sc['z']['top'])}. "
                 f"Ce n'est pas une prévision : SI il y revient, alors je cherche l'entrée.")
    elif sc and sc["z"]:
        t.append(f"Le prix est dans la zone {'acheteuse' if up else 'vendeuse'} : j'attends la confirmation (CHoCH M15).")
    if q is not None and not (sc and sc["z"] and sc["dist"]):
        t.append(f"Prix en {'discount (pas cher)' if q < 0.5 else 'premium (cher)'} du range H1.")
    if sc and sc.get("tp") is not None:
        t.append(f"Cible : {sc['tgtS']} {pxi(sc['tp'])}.")
    t.append(f"Je ne {'vends' if up else 'achète'} pas le mouvement d'avant : ce serait contre la tendance, trop risqué.")
    return " ".join(t)


def caption_now(a, st, stt):
    side = stt["side"]
    L = [f"📊 {head_line(a)}"]
    if side:
        n, _ = stars(a, side)
        sig = bool((a["plan"].get(side) or {}).get("ok"))
        L.append(f"{side_txt(side)} {'SIGNAL' if sig else 'en préparation'} · {star_str(n)} · ≈ {proba(a, side)} %")
    else:
        L.append("⚪ NEUTRE : pas de camp clair, je ne force rien")
    L.append(f"🧭 {mtf_line(a)}")
    L.append(f"→ {mtf_read(a, side)}")
    L.append(ma_line(a, side))
    L += ma_warn(a, side)
    sc = scenario(a, side) if side else None
    if sc and sc["z"]:
        z = sc["z"]
        where = "le prix est dedans" if sc["dist"] == 0 else f"à {sc['dist']:.0f} $"
        L.append(f"🎯 Zone : {z['nm']} {z['tf']} {pxi(z['bot'])}–{pxi(z['top'])} ({where})")
    L.append(f"💧 Aimants : ▲ {('BSL ' + pxi(a['nBSL'])) if a['nBSL'] is not None else '—'} · ▼ {('SSL ' + pxi(a['nSSL'])) if a['nSSL'] is not None else '—'}")
    k, wait, nxt = step_now(a, stt)
    if side:
        L.append(f"⏳ Étape {k}/4 : {wait}")
        if nxt:
            L.append(f"➡️ Ensuite : {nxt}")
    L.append(news_short(st))
    L.append(why_text(a, stt))
    return "\n".join(L)[:1020]


def caption_plan(a, st, stt):
    side = stt["side"]
    main = side or (1 if bias_score(a)[0] >= 0 else -1)
    pA = proba(a, main) if side else 50
    L = [f"🧭 PLAN · {head_line(a)}", f"🧭 {mtf_line(a)}", ""]
    A = scenario(a, main)
    B = scenario(a, -main)
    n, crit = stars(a, main)
    L.append(f"A · {pA} % · {side_txt(main)} {star_str(n)}")
    if A["z"]:
        L.append(f"   Zone {A['z']['nm']} {A['z']['tf']} {pxi(A['z']['bot'])}–{pxi(A['z']['top'])}")
    ch = stt.get("chLvl") if side == main else None
    L.append(f"   Déclencheur : {'SSL' if main == 1 else 'BSL'} prise + clôture M15 {('au-dessus de ' if ch else 'au-dessus ') if main == 1 else ('sous ' if ch else 'en dessous ')}"
             + (pxi(ch) if ch else "du dernier petit sommet" if main == 1 else "du dernier petit creux"))
    if A["entry"] is not None:
        rr = f" · R/R {A['rr']:.1f}".replace(".", ",") if A["rr"] else ""
        L.append(f"   Entrée ≈ {pxi(A['entry'])} · SL {pxi(A['sl'])} · TP {pxi(A['tp'])}{rr}")
        L.append("   " + sl_line(A))
    elif A["tp"] is not None:
        L.append(f"   Cible {'BSL' if main == 1 else 'SSL'} {A['tgtS']} {pxi(A['tp'])} (pas encore de zone d'entrée)")
    if A.get("inv") is not None:
        L.append(f"   ❌ Annulé si clôture H1 {'sous' if main == 1 else 'au-dessus de'} {pxi(A['inv'])}")
    L.append("")
    L.append(f"B · {100 - pA} % · {side_txt(-main)}" + (f" si clôture H1 {'sous' if main == 1 else 'au-dessus de'} {pxi(A['inv'])}" if A.get("inv") is not None else ""))
    inv = A.get("inv")
    if B and B["tp"] is not None and (inv is None or (B["tp"] - inv) * main < 0):
        L.append(f"   Cible {'BSL' if main == -1 else 'SSL'} {B['tgtS']} {pxi(B['tp'])}")
    elif inv is not None:
        L.append(f"   Cible : la prochaine liquidité {'sous' if main == 1 else 'au-dessus de'} {pxi(inv)}")
    L.append("")
    short = ["Daily+H4", "Liquidité prise", "Dans une zone", "Discount" if main == 1 else "Premium", "CHoCH M15"]
    L.append("⭐ " + " · ".join(("✓ " if ok else "✗ ") + short[i] for i, (ok, _) in enumerate(crit)))
    L.append(ma_line(a, main))
    L += ma_warn(a, main)
    L.append(news_short(st))
    return "\n".join(L)[:1020]


def make_chart_v8(a, stt, mode="now", path=None):
    """Graphique annote pour telephone (format portrait)."""
    plt = get_plt()
    if plt is None:
        return None
    from matplotlib.patches import Rectangle, FancyBboxPatch
    path = path or (CHART_NOW if mode == "now" else CHART_PLAN)
    side = stt["side"]
    main = side or (1 if bias_score(a)[0] >= 0 else -1)
    if mode == "now":
        bars = list(a["m15"][-96:])
        if a["live"].get("M15"):
            bars.append(a["live"]["M15"])
        tfname, tick_every = "M15", 16
    else:
        bars = list(a["h1bars"][-90:])
        if a["live"].get("H1"):
            bars.append(a["live"]["H1"])
        tfname, tick_every = "H1", 18
    n = len(bars)
    c = a["c"]
    A = scenario(a, main)
    B = scenario(a, -main) if mode == "plan" else None

    lo = min(x["l"] for x in bars)
    hi = max(x["h"] for x in bars)
    span = max(hi - lo, 1e-6)
    keep = [a["nBSL"], a["nSSL"]]
    if A:
        keep += [A["entry"], A["sl"], A["tp"]]
        if A["z"]:
            keep += [A["z"]["top"], A["z"]["bot"]]
    for y in keep:
        if y is not None and lo - span * 0.9 <= y <= hi + span * 0.9:
            lo, hi = min(lo, y), max(hi, y)
    span = hi - lo
    ylo, yhi = lo - span * 0.06, hi + span * 0.06

    fig = plt.figure(figsize=(7.2, 9.0), dpi=150)
    fig.patch.set_facecolor("white")
    ax = fig.add_axes([0.04, 0.17, 0.74, 0.66])

    # --- bougies
    for i, x in enumerate(bars):
        up_ = x["c"] >= x["o"]
        col = "#26a69a" if up_ else "#ef5350"
        ax.plot([i, i], [x["l"], x["h"]], color=col, lw=0.7, zorder=3)
        o_, c_ = sorted((x["o"], x["c"]))
        ax.add_patch(Rectangle((i - 0.36, o_), 0.72, max(c_ - o_, span * 0.0015), color=col, zorder=4))
    right = n + 18
    labels = []

    def lbl(y, txt, col):
        labels.append((y, txt, col))

    # --- zones H1/H4 (les 2 plus proches de chaque cote)
    zl = []
    for sd, fc in ((1, "#26a69a"), (-1, "#ef5350")):
        for z in htf_zones(a, sd)[:2]:
            if z["top"] < ylo or z["bot"] > yhi:
                continue
            strong = A and A["z"] is z or (A and A["z"] and z["top"] == A["z"]["top"] and z["bot"] == A["z"]["bot"])
            ax.add_patch(Rectangle((0, z["bot"]), right, z["top"] - z["bot"], color=fc, alpha=0.22 if strong else 0.10,
                                   zorder=1, lw=0))
            ym = (z["top"] + z["bot"]) / 2
            xl = 1 + 26 * sum(1 for q in zl if abs(q - ym) < span * 0.035)
            zl.append(ym)
            ax.text(xl, ym, f"{z['nm']} {z['tf']}",
                    fontsize=7.5, color=fc, va="center", zorder=6, fontweight="bold" if strong else "normal",
                    bbox=dict(fc="white", ec="none", alpha=0.75, pad=1))

    # --- moyennes mobiles 50/100/200 (de l'unite du graphique)
    try:
        src = a["m15"] if mode == "now" else a["h1bars"]
        closes = [b["c"] for b in src] + ([bars[-1]["c"]] if len(bars) > 0 and bars[-1] is not (src[-1] if src else None) else [])
        for ln in MA_LENS:
            ser = sma_series(closes, ln)[-n:]
            pts_ = [(i, v) for i, v in enumerate(ser) if v is not None and ylo <= v <= yhi]
            if len(pts_) > 1:
                ax.plot([p_[0] for p_ in pts_], [p_[1] for p_ in pts_], color=MA_COLORS[ln], lw=1.0, alpha=0.85, zorder=2)
                ax.text(pts_[-1][0] + 0.5, pts_[-1][1], f"MM{ln}", color=MA_COLORS[ln], fontsize=6.5, va="center", zorder=6)
    except Exception as ex:
        print("Moyennes mobiles non dessinees :", ex)

    # --- liquidites
    def hline(y, txt, col, ls="--", lw=1.1, suffix=""):
        if y is None:
            return
        if y > yhi or y < ylo:
            lbl(yhi - span * 0.02 if y > yhi else ylo + span * 0.02, f"{'↑' if y > yhi else '↓'} {txt} {pxi(y)}", col)
            return
        ax.plot([0, right], [y, y], color=col, ls=ls, lw=lw, zorder=2)
        lbl(y, f"{txt} {pxi(y)}{suffix}", col)

    def on_way(lvl, sd):
        return (A and A["z"] and lvl is not None and main == sd and
                ((sd == 1 and A["z"]["top"] <= lvl < c) or (sd == -1 and c < lvl <= A["z"]["bot"])))
    hline(a["nBSL"], f"BSL {a['nBSLs']}", "#c62828", suffix="\n← à prendre (étape 2)" if on_way(a["nBSL"], -1) else "")
    hline(a["nSSL"], f"SSL {a['nSSLs']}", "#2e7d32", suffix="\n← à prendre (étape 2)" if on_way(a["nSSL"], 1) else "")
    try:
        _, se = day_sweeps(a)
        if mode == "now":
            hline(se.get("asiaH"), "Asie haut", "#8e8e8e", ":", 0.9)
            hline(se.get("asiaL"), "Asie bas", "#8e8e8e", ":", 0.9)
        hline(se.get("pdh"), "PDH", "#6d4c41", ":", 0.9)
        hline(se.get("pdl"), "PDL", "#6d4c41", ":", 0.9)
    except Exception:
        pass

    # --- niveau du CHoCH (le declencheur)
    ch = stt.get("chLvl") if side else None
    if ch is not None and ylo <= ch <= yhi and mode == "now":
        ax.plot([n - 30, right], [ch, ch], color="#ff9800", lw=1.4, zorder=5)
        lbl(ch, f"CHoCH {pxi(ch)}", "#ef6c00")
        ax.text(n - 30, ch, "clôture M15 " + ("au-dessus" if side == 1 else "en dessous") + " = SIGNAL",
                fontsize=7.5, color="#ef6c00", va="bottom" if side == 1 else "top", zorder=8, fontweight="bold",
                bbox=dict(fc="white", ec="#ef6c00", alpha=0.9, pad=1.5, lw=0.6))

    # --- outil position (entree / SL / TP), a droite de la derniere bougie
    x0, x1 = n + 1, n + 14
    if A and A["entry"] is not None and A["sl"] is not None:
        e, s_ = A["entry"], A["sl"]
        ax.add_patch(Rectangle((x0, min(e, s_)), x1 - x0, abs(e - s_), color="#ef5350", alpha=0.28, zorder=2, lw=0))
        lbl(s_, f"SL {pxi(s_)}", "#c62828")
        if A["tp"] is not None:
            t_ = A["tp"]
            ax.add_patch(Rectangle((x0, min(e, t_)), x1 - x0, abs(t_ - e), color="#26a69a", alpha=0.25, zorder=2, lw=0))
        ax.plot([x0, x1], [e, e], color="#1565c0", lw=1.5, zorder=5)
        lbl(e, f"Entrée {pxi(e)}", "#1565c0")

    # --- fleches des scenarios
    last = bars[-1]["c"]
    if A:
        col = "#2e7d32" if main == 1 else "#c62828"
        pts = [(n - 1, last)]
        if A["z"] and A["dist"]:
            pts.append((n + 4, (A["z"]["top"] + A["z"]["bot"]) / 2))
        if A["tp"] is not None:
            pts.append((n + 13, min(max(A["tp"], ylo), yhi)))
        for j_, ((xa, ya), (xb, yb)) in enumerate(zip(pts, pts[1:])):
            dashed = j_ == 0 and len(pts) == 3
            ax.annotate("", xy=(xb, yb), xytext=(xa, ya),
                        arrowprops=dict(arrowstyle="-|>", color=col, lw=2.0, ls="--" if dashed else "-"), zorder=7)
        if len(pts) == 3:
            ax.text(pts[1][0] - 1, pts[1][1], "SI le prix\nrevient ici\n→ achat" if main == 1 else "SI le prix\nremonte ici\n→ vente",
                    fontsize=7.5, color=col, ha="right", va="top" if main == 1 else "bottom", zorder=9, fontweight="bold",
                    bbox=dict(fc="white", ec=col, alpha=0.9, pad=1.5, lw=0.6))
        if len(pts) > 1:
            ax.text(pts[-1][0] + 0.5, pts[-1][1], "A", color=col, fontsize=11, fontweight="bold", zorder=8,
                    va="bottom" if main == 1 else "top")
    if B and B["tp"] is not None and A and A.get("inv") is not None and (B["tp"] - A["inv"]) * main < 0:
        ax.annotate("", xy=(n + 13, min(max(B["tp"], ylo), yhi)), xytext=(n - 1, last),
                    arrowprops=dict(arrowstyle="-|>", color="#9e9e9e", lw=1.6, ls="--"), zorder=6)
        ax.text(n + 13.5, min(max(B["tp"], ylo), yhi), "B", color="#757575", fontsize=10, fontweight="bold", zorder=8)

    # --- prix actuel
    ax.plot([n - 1, right], [c, c], color="#1565c0", lw=0.6, ls="-", alpha=0.5, zorder=2)
    lbl(c, f"Prix {pxi(c)}", "#0d47a1")

    # --- etiquettes a droite (sans chevauchement)
    gap = (yhi - ylo) * 0.032
    labels.sort(key=lambda x: x[0])
    placed = []
    for y, txt, col in labels:
        yy = max(y, placed[-1] + gap) if placed else y
        placed.append(yy)
        ax.text(right + 0.6, yy, txt, color=col, fontsize=7.5, va="center", clip_on=False)
    ticks = list(range(0, n, tick_every))
    ax.set_xticks(ticks)
    ax.set_xticklabels([paris(bars[i]["t"])[-5:] if mode == "now" else paris(bars[i]["t"])[:5] + " " + paris(bars[i]["t"])[6:8] + "h"
                        for i in ticks], fontsize=7)
    ax.set_xlim(-1, right)
    ax.set_ylim(ylo, yhi)
    ax.set_yticks([])
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.grid(alpha=0.15)

    # --- en-tete : titre + multi-timeframes
    n_st = stars(a, main)[0]
    sig = bool(side and (a["plan"].get(side) or {}).get("ok"))
    title = {1: "ACHAT", -1: "VENTE", 0: "NEUTRE : pas de camp clair"}[side] + \
        ((" : SIGNAL" if sig else " en préparation") if side else "")
    tcol = {1: "#2e7d32", -1: "#c62828", 0: "#616161"}[side]
    fig.text(0.04, 0.965, f"OR · {tfname} · {paris(a['bar']['t'])} · {pxi(c)}", fontsize=10, color="#424242")
    fig.text(0.04, 0.93, title, fontsize=16, fontweight="bold", color=tcol)
    if side:
        fig.text(0.04, 0.902, "★" * n_st + "☆" * (5 - n_st) + f"   ≈ {proba(a, side)} %", fontsize=13, color="#f9a825")
    xs = 0.04
    for tf in ("D", "H4", "H1", "M15"):
        tr = a["E"][tf]["trend"]
        bc = {1: "#c8e6c9", -1: "#ffcdd2", 0: "#eeeeee"}[tr]
        fig.patches.append(FancyBboxPatch((xs, 0.848), 0.17, 0.035, boxstyle="round,pad=0.004", transform=fig.transFigure,
                                          fc=bc, ec="none"))
        rp = a["E"][tf]["ret"] and tr
        fig.text(xs + 0.085, 0.865, f"{'Daily' if tf == 'D' else tf} {ARW[tr]}" + ((" repli" if tr == 1 else " rebond") if rp else ""),
                 ha="center", va="center", fontsize=10 if not rp else 9, fontweight="bold")
        xs += 0.19

    # --- pied : les etapes avant l'entree
    stp = steps_of(a, stt)
    if stp:
        xs = 0.04
        sym = {"ok": ("✓", "#c8e6c9"), "wait": ("…", "#fff3c4"), "todo": ("·", "#eeeeee"), "bonus": ("+", "#e3f2fd")}
        for i, (nm, stt_) in enumerate(stp):
            s_, bc = sym[stt_]
            fig.patches.append(FancyBboxPatch((xs, 0.085), 0.215, 0.045, boxstyle="round,pad=0.004",
                                              transform=fig.transFigure, fc=bc, ec="none"))
            fig.text(xs + 0.1075, 0.107, f"{i + 1}. {nm} {s_}", ha="center", va="center", fontsize=9)
            xs += 0.235
        k, wait, nxt = step_now(a, stt)
        if mode == "now":
            fig.text(0.04, 0.058, f"Étape {k}/4 : {wait}"[:95], fontsize=9.5, color="#212121")
    if mode == "plan" and A:
        pA = proba(a, main) if side else 50
        inv = A.get("inv")
        fig.text(0.04, 0.058, (f"A ≈ {pA} % : {'achat' if main == 1 else 'vente'} dans la zone"
                              + (f"   ·   B ≈ {100 - pA} % : {'vente' if main == 1 else 'achat'} si clôture H1 "
                                 f"{'sous' if main == 1 else 'au-dessus de'} {pxi(inv)}" if inv is not None else ""))[:110],
                 fontsize=9.5, color="#212121")
    fig.text(0.04, 0.03, "Vert = zone/flèche d'achat · Rouge = vente · Pointillés = SI le prix y va (pas une prévision) · "
             "MM50 orange, MM100 bleue, MM200 violette", fontsize=6.5, color="#616161")
    fig.text(0.04, 0.012, "XAU/USD · heure de Paris · prix Twelve Data (écart possible avec ton broker) · pas un conseil financier",
             fontsize=6.5, color="#9e9e9e")
    fig.savefig(path)
    plt.close(fig)
    return path


def send_visual(a, st, stt, mode="now", prefix="", silent=False):
    """Envoie le graphique annote + son texte (repli en texte si l'image echoue)."""
    cap = (prefix + "\n" if prefix else "") + (caption_now(a, st, stt) if mode == "now" else caption_plan(a, st, stt))
    cap = cap[:1020]
    path = make_chart_v8(a, stt, mode)
    if path and send_photo(path, cap, silent=silent):
        return
    send(cap, silent=silent)


def full_cycle(st, a=None):
    """Un passage complet : prix, analyse, alertes, setups. Renvoie l'analyse (ou None si erreur)."""
    try:
        a = analyse()
    except Exception as ex:
        msg = f"⚠ Robot ICT Gold : impossible de recuperer les prix.\n{ex}"
        print(msg)
        today = now_utc().strftime("%Y-%m-%d")
        if MANUAL or st.get("last_error_day") != today:
            send(msg)
            st["last_error_day"] = today
        return None

    st["week"] = now_utc().strftime("%G-%V")   # garde le robot actif aux yeux de GitHub

    a["_st"] = st
    news_check(st)
    if MANUAL:
        send_visual(a, st, plan_state(a, (st.get("suivi") or {}).get("side") or 0), "now",
                    prefix="✅ Test réussi : je surveille l'or")

    if not a["market_open"]:
        print("Marche ferme : pas d'alerte, mais les boutons gardent la derniere analyse.")
        write_cache(st, a)
        return a

    st["stars_cache"] = {"1": stars_txt(a, 1), "-1": stars_txt(a, -1)}
    trader_briefing(st, a)
    liquidity_alerts(st, a)
    journal(st, a)
    scenarios(st, a)
    daily_playbook(st, a)
    opr(st, a)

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
            start_trade(st, a, s)
            setups[str(s)] = now_utc().isoformat()
            break
    track_trade(st, a)
    suivi(st, a)
    write_cache(st, a)
    print("Analyse terminee :", a["pDir"], a["pWhy"], "| plans :", {k: v["ok"] for k, v in a["plan"].items()})
    return a


def run_session(st):
    """Reste allume pendant la killzone : analyse a chaque bougie M15, OPR toutes les 2 min, boutons en direct."""
    global POLL_TIMEOUT
    import time as _time
    start = now_utc()
    pm = paris_minutes(start)
    end_paris = next((e for e in SESSION_END_PARIS if pm < e), None)
    if end_paris is None:
        print("Session lancee trop tard : passage normal.")
        full_cycle(st)
        return
    stop = min(start + dt.timedelta(minutes=SESSION_MAX_MIN),
               start + dt.timedelta(minutes=end_paris - pm))
    print("Session jusqu'a", paris(stop))
    a = None
    last_slot = None
    last_opr = None
    while now_utc() < stop:
        t = now_utc()
        slot = (t.hour * 60 + t.minute) // 15          # nouvelle bougie M15 fermee
        if slot != last_slot and t.minute % 15 >= 1:    # 1 min apres la cloture, le temps que la bougie arrive
            last_slot = slot
            res = full_cycle(st)
            a = res or a
            save_state(st)
            push_files()
        elif last_opr is None or (t - last_opr).total_seconds() >= 120:
            last_opr = t
            opr(st, a or {})
        if a is not None and a.get("market_open") and not veilleur_active():
            POLL_TIMEOUT = 25                           # attend tes boutons jusqu'a 25 s : reponse quasi instantanee
            trader_briefing(st, a)
            POLL_TIMEOUT = 0
        else:
            _time.sleep(20)
        save_state(st)
    print("Fin de session.")


def market_closed(t):
    """Or ferme : du vendredi 17h New York (23h Paris) au dimanche 18h New York (minuit Paris)."""
    n = ny_dt(t)
    m = n.hour * 60 + n.minute
    wd = n.weekday()
    return wd == 5 or (wd == 4 and m >= 17 * 60) or (wd == 6 and m < 18 * 60)


WEEKEND_TEXT = ("🛌 Marché de l'or fermé (week-end).\n"
                "Réouverture dimanche vers minuit (heure de Paris). Je me tais jusque-là : "
                "rien ne bouge, donc rien à signaler.\n"
                "📋 Le Tableau de bord garde l'analyse de vendredi soir.")


def weekend_replies(st):
    """Week-end : on ne fait aucune analyse, on repond juste si tu ecris au robot."""
    if not TG_TOKEN or veilleur_active():
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                         params={"offset": st.get("tg_offset", 0), "timeout": 0}, timeout=30).json()
    except Exception:
        return
    asked = False
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        if str(((u.get("message") or {}).get("chat") or {}).get("id")) == str(TG_CHAT):
            asked = True
    if asked:
        send(WEEKEND_TEXT)


def main():
    if not TD_KEY:
        sys.exit("Cle TWELVEDATA_API_KEY manquante dans les secrets GitHub.")
    st = load_state()
    if market_closed(now_utc()) and not MANUAL:
        print("Week-end : marche ferme, aucune analyse.")
        weekend_replies(st)
        save_state(st)
        return
    if SESSION:
        try:
            run_session(st)
        finally:
            save_state(st)
        return
    if QUICK:                                   # entre deux passages complets : seulement l'OPR (1 demande de prix)
        news_check(st)
        opr(st, {})
        if command_waiting(st):                 # tu as touche un bouton : on repond sans attendre le passage complet
            try:
                a = analyse()
                a["_st"] = st
                trader_briefing(st, a)
            except Exception as ex:
                print("Reponse a la commande impossible :", ex)
        save_state(st)
        return
    full_cycle(st)
    save_state(st)


if __name__ == "__main__":
    main()
