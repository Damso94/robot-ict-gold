# -*- coding: utf-8 -*-
"""
ROBOT TELEGRAM OPR EURUSD - copie des regles du robot MT5 OPR_EURUSD_V2.6 (alertes, aucun ordre)

Journee (heures de Paris) :
  1. 8h30 : la boite (8h00-8h30), le sens autorise par le Daily, ce que le robot attend
  2. cassure : une bougie M15 cloture hors de la boite -> il attend le retour sur le bord
  3. le signal : nouvelle cloture dehors apres le retour -> TRADE PRIS (entree, stop, objectif 3R)
     ou trade refuse (note du cerveau negative), ou journee annulee
  4. sortie : objectif, stop, ou fermeture du soir + bilan
Donnees gratuites, sans cle : Yahoo Finance (EURUSD=X, GBPUSD=X).
Cles : TELEGRAM_TOKEN et TELEGRAM_CHAT_ID viennent des secrets GitHub (jamais dans ce fichier).
"""
import datetime as dt
import json
import os
from zoneinfo import ZoneInfo

import requests

LABEL = "V1.0"
PARIS = ZoneInfo("Europe/Paris")
NY = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
STATE_FILE = "opr_state.json"
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# ---- reglages du robot MT5 OPR_EURUSD_V2.6 ----
RANGE0 = dt.time(8, 0)          # debut de la boite (Paris)
RANGE1 = dt.time(8, 30)         # fin de la boite
LAST_BAR = dt.time(11, 0)       # derniere bougie M15 de decision (elle cloture a 11h15 ; 11h30 = plus d'entree)
EXIT = dt.time(16, 30)          # fermeture de la position (mettre 17h00 si le test MT5 le valide)
TP_R = 3.0
MIN_ADR = 0.10                  # boite >= 10 % du mouvement moyen d'un jour (10 jours)
EMA_N = 20
RISK = 0.40                     # % du capital
PIP = 0.0001


# ====================================================
# DONNEES
# ====================================================
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


def yahoo(symbol, interval, rng):
    last = None
    for host in ("query1", "query2"):
        try:
            r = requests.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                             params={"interval": interval, "range": rng}, headers=UA, timeout=30)
            j = r.json()["chart"]["result"][0]
            q = j["indicators"]["quote"][0]
            out = []
            for i, ts in enumerate(j.get("timestamp") or []):
                o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                if None in (o, h, l, c):
                    continue
                t = dt.datetime.fromtimestamp(ts, PARIS).replace(tzinfo=None)
                if t.minute % 15 or t.second:
                    continue
                out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
            if out:
                return out
            last = "aucune bougie"
        except Exception as ex:
            last = ex
    raise RuntimeError(f"Yahoo {symbol} : {last}")


def server_day(t_paris):
    """jour du serveur MetaTrader (commence a 17h00 New York)"""
    ny = t_paris.replace(tzinfo=PARIS).astimezone(NY).replace(tzinfo=None)
    return (ny + dt.timedelta(hours=7)).date()


def dailies(m15):
    """bougies Daily 'serveur' construites a partir des M15"""
    D = {}
    for b in m15:
        k = server_day(b["t"])
        d = D.get(k)
        if d is None:
            D[k] = dict(o=b["o"], h=b["h"], l=b["l"], c=b["c"])
        else:
            d["h"] = max(d["h"], b["h"]); d["l"] = min(d["l"], b["l"]); d["c"] = b["c"]
    days = sorted(D)
    k = 2.0 / (EMA_N + 1)
    e = None
    for x in days:
        e = D[x]["c"] if e is None else D[x]["c"] * k + e * (1 - k)
        D[x]["ema"] = e
    return D


def load_data():
    e = yahoo("EURUSD%3DX", "15m", "60d")
    g = yahoo("GBPUSD%3DX", "15m", "5d")
    return e, g, dailies(e)


# ====================================================
# REGLES (copie du robot MT5)
# ====================================================
def asia(bars, day):
    a = [b for b in bars if b["t"].date() == day and dt.time(1, 0) <= b["t"].time() < dt.time(7, 0)]
    if not a:
        return None
    return max(b["h"] for b in a), min(b["l"] for b in a)


def brain(e15, g15, day, side, t_close, pdh, pdl):
    """note du cerveau : +1 Judas deja fait en face, -1 Judas SMT (euro oui, livre non), -1 plus haut/bas d'hier deja pris"""
    pts = []
    sc = 0
    since = [b for b in e15 if b["t"].date() == day and b["t"].time() >= dt.time(7, 0) and b["t"] < t_close]
    if not since:
        return 0, pts
    hi, lo = max(b["h"] for b in since), min(b["l"] for b in since)
    A = asia(e15, day)
    if A:
        aH, aL = A
        other = lo < aL if side == 1 else hi > aH
        same = hi > aH if side == 1 else lo < aL
        if other:
            sc += 1; pts.append("judas")
        GA = asia(g15, day) if g15 else None
        gs = [b for b in (g15 or []) if b["t"].date() == day and b["t"].time() >= dt.time(7, 0) and b["t"] < t_close]
        if GA and gs:
            gsame = max(b["h"] for b in gs) > GA[0] if side == 1 else min(b["l"] for b in gs) < GA[1]
            if same and not gsame:
                sc -= 1; pts.append("smt")
    if (side == 1 and hi > pdh) or (side == -1 and lo < pdl):
        sc -= 1; pts.append("veille")
    return sc, pts


def run_day(day, e15, g15, D, now):
    """rejoue la journee sur les bougies M15 fermees avant 'now'"""
    R = {"day": day, "status": "attente"}
    done = lambda b: b["t"] + dt.timedelta(minutes=15) <= now
    bars = [b for b in e15 if b["t"].date() == day and done(b)]
    past = [k for k in sorted(D) if k < server_day(dt.datetime.combine(day, dt.time(12, 0)))]
    if len(past) < 11:
        R["status"] = "donnees"; return R
    y = D[past[-1]]
    adr = sum(D[k]["h"] - D[k]["l"] for k in past[-10:]) / 10
    box = [b for b in bars if RANGE0 <= b["t"].time() < RANGE1]
    if len(box) < 2:
        return R
    hi, lo = max(b["h"] for b in box), min(b["l"] for b in box)
    ddir = 1 if y["c"] > y["ema"] else -1
    R.update(hi=hi, lo=lo, rng=hi - lo, adr=adr, ddir=ddir, pdh=y["h"], pdl=y["l"])
    if hi - lo < MIN_ADR * adr:
        R["status"] = "petite"; return R
    R["status"] = "boite"
    st, side = 1, ddir
    for b in bars:
        t = b["t"].time()
        if t < RANGE1:
            continue
        if t > LAST_BAR:
            R["status"] = "pas_entree"; return R
        if (side == 1 and b["l"] < lo) or (side == -1 and b["h"] > hi):
            R["status"] = "autre_cote"; R["t_cancel"] = b["t"]; return R
        if st == 2 and ((side == 1 and b["l"] <= hi) or (side == -1 and b["h"] >= lo)):
            st = 3; R["t_retest"] = b["t"]; R["status"] = "retest"
        tc = b["t"] + dt.timedelta(minutes=15)
        if st == 1 and ((side == 1 and b["c"] > hi) or (side == -1 and b["c"] < lo)):
            st = 2; R["t_break"] = tc; R["status"] = "cassure"
        elif st == 3 and ((side == 1 and b["c"] > hi) or (side == -1 and b["c"] < lo)):
            sc, pts = brain(e15, g15, day, side, tc, y["h"], y["l"])
            R["score"], R["pts"], R["t_sig"], R["c_sig"] = sc, pts, tc, b["c"]
            if sc < 0:
                R["status"] = "refus"; return R
            e = b["c"]; sl = lo if side == 1 else hi; dist = abs(e - sl)
            T = dict(side=side, e=e, sl=sl, tp=e + side * TP_R * dist, dist=dist, t_in=tc, open=True, best=0.0)
            R["trade"] = T; R["status"] = "en_cours"
            for x in [x for x in bars if x["t"] >= tc]:
                if x["t"].time() >= EXIT:
                    T.update(x=x["o"], why="soir", t_out=x["t"]); break
                if (side == 1 and x["l"] <= sl) or (side == -1 and x["h"] >= sl):
                    T.update(x=sl, why="stop", t_out=x["t"] + dt.timedelta(minutes=15)); break
                if (side == 1 and x["h"] >= T["tp"]) or (side == -1 and x["l"] <= T["tp"]):
                    T.update(x=T["tp"], why="tp", t_out=x["t"] + dt.timedelta(minutes=15)); break
                T["best"] = max(T["best"], side * ((x["h"] if side == 1 else x["l"]) - e) / dist)
            if "x" not in T and now.time() >= EXIT and now.date() == day:
                last = [x for x in bars if x["t"] >= tc]
                if last:
                    T.update(x=last[-1]["c"], why="soir", t_out=now)
            if "x" in T:
                T["open"] = False; T["R"] = side * (T["x"] - e) / dist; R["status"] = "fini"
            return R
    return R


# ====================================================
# TELEGRAM ET MESSAGES
# ====================================================
def send(text, silent=False):
    if not TG_TOKEN or not TG_CHAT:
        print("----- MESSAGE" + (" (silencieux)" if silent else "") + " -----\n" + text + "\n")
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text[:4096], "parse_mode": "HTML",
                                "disable_web_page_preview": True, "disable_notification": silent}, timeout=40)
        if r.status_code != 200:
            print("Erreur Telegram :", r.status_code, r.text[:200])
        return r.status_code == 200
    except Exception as ex:
        print("Telegram injoignable :", ex)
        return False


JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
SENS = {1: "ACHAT", -1: "VENTE"}
FL = {1: "🔺", -1: "🔻"}


def p5(x):
    return f"{x:.5f}".replace(".", ",")


def pips(x):
    return f"{x / PIP:.1f}".replace(".", ",")


def fr(x, d=2):
    return f"{x:.{d}f}".replace(".", ",").replace("-", "−")


def hm(t):
    return t.strftime("%Hh%M")


def title(day):
    return f"🇪🇺 <b>OPR EUR/USD</b> · {JOURS[day.weekday()]} {day.strftime('%d/%m')}"


def box_text(R):
    day, hi, lo, s = R["day"], R["hi"], R["lo"], R["ddir"]
    L = [title(day) + " · <b>BOÎTE POSÉE</b> 📦", "",
         f"Boîte 8h00-8h30 : haut {p5(hi)} · bas {p5(lo)} · {pips(hi - lo)} pips"]
    k = (hi - lo) / R["adr"] if R["adr"] else 0
    if R["status"] == "petite":
        L += [f"Boîte trop petite ({fr(k * 100, 0)} % du mouvement moyen d'un jour, il faut 10 %) ❌", "",
              "⛔ <b>Pas de trade aujourd'hui.</b>"]
        return "\n".join(L)
    L.append(f"Taille OK ({fr(k * 100, 0)} % du mouvement moyen d'un jour) ✅")
    L.append(f"Daily : clôture d'hier {'au-dessus' if s == 1 else 'en dessous'} de la moyenne 20 → "
             f"<b>{'ACHATS' if s == 1 else 'VENTES'} seulement</b>")
    edge, other = (hi, lo) if s == 1 else (lo, hi)
    L += ["", "⏳ <b>Ce que le robot attend (jusqu'à 11h30)</b>",
          f"1. une bougie M15 qui clôture {'au-dessus de ' if s == 1 else 'sous '}{p5(edge)}",
          f"2. le retour du prix sur ce bord ({p5(edge)})",
          f"3. une nouvelle clôture M15 {'au-dessus' if s == 1 else 'en dessous'} → entrée",
          f"Stop : {p5(other)} (l'autre côté de la boîte) · objectif : 3 fois la distance du stop",
          f"⚠️ Si le prix touche {p5(other)} avant l'entrée : journée annulée."]
    return "\n".join(L)


def break_text(R):
    s = R["ddir"]
    edge = R["hi"] if s == 1 else R["lo"]
    return (f"{title(R['day'])} · <b>CASSURE</b> ✅\n"
            f"Clôture M15 {'au-dessus' if s == 1 else 'en dessous'} de la boîte à {hm(R['t_break'])}.\n"
            f"Étape 2 : j'attends que le prix revienne toucher {p5(edge)}.")


PTS = {"judas": "✅ l'Asie a déjà été prise de l'autre côté (piège fait, le vrai mouvement peut partir)",
       "smt": "❌ l'euro a pris l'Asie dans ce sens mais pas la livre (divergence SMT)",
       "veille": "❌ le {x} d'hier est déjà pris depuis 7h (le mouvement a déjà fait son chemin)"}


def sig_text(R):
    day = R["day"]
    if R["status"] == "refus":
        L = [title(day) + " · <b>TRADE REFUSÉ</b> ⛔", "",
             f"Recloture {'au-dessus' if R['ddir'] == 1 else 'en dessous'} de la boîte à {hm(R['t_sig'])} ({p5(R['c_sig'])}),",
             f"mais la note du cerveau est négative ({R['score']}) :"]
        for p in R["pts"]:
            L.append("• " + PTS[p].format(x="plus haut" if R["ddir"] == 1 else "plus bas"))
        L += ["", "Le robot ne prend pas ce trade. Fini pour aujourd'hui."]
        return "\n".join(L), True
    T = R["trade"]; s = T["side"]
    L = [f"{FL[s]} {title(day)} · <b>TRADE PRIS : {SENS[s]}</b>", "",
         f"Entrée : <b>{p5(T['e'])}</b> (clôture M15 de {hm(T['t_in'])} après le retour sur le bord)",
         f"Stop : <b>{p5(T['sl'])}</b> ({pips(T['dist'])} pips)",
         f"Objectif : <b>{p5(T['tp'])}</b> (3R)",
         f"Sortie au plus tard : {hm(EXIT)}",
         f"Risque : {fr(RISK)} % du capital", "",
         "✅ <b>Pourquoi</b>",
         f"• Daily {'haussier' if s == 1 else 'baissier'} (clôture d'hier vs moyenne 20)",
         f"• Cassure de la boîte 8h00-8h30, retour sur le bord, puis recloture dehors",
         f"• Note du cerveau : {R['score']}"]
    for p in R["pts"]:
        L.append("• " + PTS[p].format(x="plus haut" if s == 1 else "plus bas"))
    return "\n".join(L), False


def cancel_text(R):
    why = {"autre_cote": f"le prix a touché l'autre côté de la boîte à {hm(R.get('t_cancel', dt.datetime.now()))} avant l'entrée",
           "pas_entree": "pas d'entrée valide avant 11h30"}[R["status"]]
    return f"💤 {title(R['day'])}\nPas de trade aujourd'hui : {why}."


def exit_text(R):
    T = R["trade"]
    w = {"tp": "🎯 <b>OBJECTIF ATTEINT</b>", "stop": "🛑 <b>STOP TOUCHÉ</b>", "soir": f"🏁 <b>SORTIE DE {hm(EXIT)}</b>"}[T["why"]]
    L = [f"{w} · OPR EUR/USD {R['day'].strftime('%d/%m')}",
         f"{SENS[T['side']].capitalize()} {p5(T['e'])} → sortie {p5(T['x'])} · <b>{'+' if T['R'] >= 0 else ''}{fr(T['R'], 1)}R</b>",
         f"Soit {'+' if T['R'] >= 0 else ''}{fr(T['R'] * RISK)} % du capital"]
    if T["why"] != "tp" and T["best"] > 0.3:
        L.append(f"Meilleur moment du trade : +{fr(T['best'], 1)}R")
    return "\n".join(L)


# ====================================================
# FICHES POUR LES BOUTONS (lues par le veilleur Cloudflare)
# ====================================================
CACHE_FILE = "cache_opr.json"
AIDE = ("❓ OPR EUR/USD : comment il marche\n\n"
        "1. De 8h00 à 8h30, il mesure le plus haut et le plus bas : la boîte.\n"
        "2. Le Daily choisit le sens : clôture d'hier au-dessus de la moyenne 20 = achats seulement, sinon ventes seulement.\n"
        "3. Il attend une clôture M15 hors de la boîte, puis le retour du prix sur le bord, puis une nouvelle clôture dehors : entrée.\n"
        "4. Stop de l'autre côté de la boîte, objectif 3 fois la distance du stop, sortie au plus tard à 16h30.\n"
        "5. Le cerveau refuse le trade si l'euro a pris l'Asie sans la livre, ou si le plus haut/bas d'hier est déjà pris.\n"
        "Plus d'entrée après 11h30. Un seul trade par jour. Risque 0,4 % par trade.")


def plain(x):
    return x.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "").replace("&amp;", "&")


def now_text(R, last):
    day = R["day"]
    h = f"📊 OPR EUR/USD · {JOURS[day.weekday()]} {day.strftime('%d/%m')} · prix {p5(last)}\n\n" if last else "📊 OPR EUR/USD\n\n"
    st = R["status"]
    if day.weekday() >= 5:
        return h + "Marché fermé le week-end."
    if "hi" not in R:
        return h + "La boîte 8h00-8h30 n'est pas encore terminée. Premier message à 8h30."
    s = R["ddir"]; edge, other = (R["hi"], R["lo"]) if s == 1 else (R["lo"], R["hi"])
    box = f"Boîte {p5(R['lo'])} – {p5(R['hi'])} · {'ACHATS' if s == 1 else 'VENTES'} seulement\n"
    if st == "petite":
        return h + box + "Boîte trop petite : pas de trade aujourd'hui."
    if st == "boite":
        return h + box + f"Étape 1/3 : j'attends une clôture M15 {'au-dessus de' if s == 1 else 'sous'} {p5(edge)} (jusqu'à 11h30)."
    if st == "cassure":
        return h + box + f"Étape 2/3 : cassure faite à {hm(R['t_break'])}, j'attends le retour du prix sur {p5(edge)}."
    if st == "retest":
        return h + box + f"Étape 3/3 : retour fait, j'attends une nouvelle clôture M15 {'au-dessus de' if s == 1 else 'sous'} {p5(edge)} → entrée."
    if st in ("autre_cote", "pas_entree"):
        return h + box + plain(cancel_text(R)).split("\n", 1)[1]
    if st == "refus":
        return h + box + plain(sig_text(R)[0]).split("\n", 1)[1].strip()
    T = R.get("trade")
    if T and T["open"]:
        lat = T["side"] * (last - T["e"]) / T["dist"] if last else 0
        return (h + box + f"{'🔺' if T['side'] == 1 else '🔻'} Trade en cours : {SENS[T['side']]} à {p5(T['e'])}\n"
                f"Stop {p5(T['sl'])} · objectif {p5(T['tp'])} · sortie au plus tard {hm(EXIT)}\n"
                f"En ce moment : {'+' if lat >= 0 else ''}{fr(lat, 1)}R")
    if T:
        return h + box + plain(exit_text(R))
    return h + box


def plan_text(R):
    if "hi" not in R:
        return "🧭 OPR EUR/USD · plan du jour\n\nLa boîte 8h00-8h30 n'est pas encore posée."
    return "🧭 " + plain(box_text(R)).replace("📦", "").strip()


def table_text(st):
    H = st.get("hist", [])
    if not H:
        return "📋 OPR EUR/USD · mes résultats\n\nPas encore de trade terminé depuis l'installation."
    w = sum(1 for x in H if x["R"] > 0)
    tot = sum(x["R"] for x in H)
    L = [f"📋 OPR EUR/USD · mes résultats", "",
         f"Trades : {len(H)} · gagnants {w} · perdants {len(H) - w}",
         f"Total : {'+' if tot >= 0 else ''}{fr(tot, 1)}R (≈ {'+' if tot >= 0 else ''}{fr(tot * RISK, 1)} % du capital)", ""]
    for x in H[-10:][::-1]:
        d = dt.date.fromisoformat(x["d"])
        L.append(f"{d.strftime('%d/%m')} {'achat' if x['s'] == 1 else 'vente'} : {'+' if x['R'] >= 0 else ''}{fr(x['R'], 1)}R ({x['why']})")
    return "\n".join(L)


def write_cache(now, data, st):
    e15 = data[0]
    R = run_day(now.date(), e15, data[1], data[2], now)
    last = e15[-1]["c"] if e15 else None
    c = {"t": dt.datetime.now(UTC).isoformat(), "maintenant": now_text(R, last), "plan": plan_text(R),
         "tableau": table_text(st), "aide": AIDE}
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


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


def step(now, data, st):
    e15, g15, D = data
    day = now.date()
    if st.get("day") != day.isoformat():
        hist = st.get("hist", [])
        st.clear(); st.update(day=day.isoformat(), sent=[], hist=hist)
    sent = st["sent"]

    def once(k, text, silent):
        if k not in sent and text and send(text, silent):
            sent.append(k)

    if day.weekday() >= 5 or now.time() < dt.time(8, 30) or now.time() > dt.time(18, 0):
        return
    R = run_day(day, e15, g15, D, now)
    if "hi" not in R:
        return
    once("box", box_text(R), True)
    if R["status"] == "petite":
        return
    if "t_break" in R:
        once("break", break_text(R), True)
    if R["status"] in ("autre_cote", "pas_entree"):
        once("cancel", cancel_text(R), True)
        return
    if R["status"] in ("refus", "en_cours", "fini"):
        txt, silent = sig_text(R)
        once("sig", txt, silent)
    T = R.get("trade")
    if T and not T["open"]:
        if "exit" not in sent:
            st.setdefault("hist", []).append({"d": day.isoformat(), "s": T["side"], "R": round(T["R"], 2), "why": T["why"]})
            st["hist"] = st["hist"][-60:]
        once("exit", exit_text(R), False)


def replay_last_day(data):
    """bouton 'Run workflow' : rejoue la derniere seance pour verifier que tout marche"""
    global send
    e15, g15, D = data
    now = dt.datetime.now(PARIS).replace(tzinfo=None)
    days = sorted({b["t"].date() for b in e15 if b["t"].weekday() < 5 and (b["t"].date() < now.date() or now.time() > dt.time(17, 0))})
    day = days[-1]
    msgs, real = [], send
    send = lambda text, silent=False: msgs.append(text) or True
    st = {}
    t = dt.datetime.combine(day, dt.time(8, 32))
    while t.time() < dt.time(17, 5):
        cut = [b for b in e15 if b["t"] < t]
        step(t, (cut, [b for b in g15 if b["t"] < t], D), st)
        t += dt.timedelta(minutes=15)
    send = real
    send(f"🧪 <b>TEST OPR EUR/USD {LABEL}</b> : rejeu de la séance du {JOURS[day.weekday()]} "
         f"{day.strftime('%d/%m')} ({len(msgs)} messages). Les données et Telegram marchent ✅", True)
    for m in msgs:
        send("🧪 " + m, True)


def main():
    if os.environ.get("RUN_MODE", "") == "workflow_dispatch":
        replay_last_day(load_data())
        return
    now = dt.datetime.now(PARIS).replace(tzinfo=None, second=0, microsecond=0)
    st = load_state()
    try:
        data = load_data()
    except Exception as ex:
        print("Donnees indisponibles :", ex)
        return
    step(now, data, st)
    try:
        write_cache(now, data, st)
    except Exception as ex:
        print("Fiches impossibles :", ex)
    save_state(st)


if __name__ == "__main__":
    main()
