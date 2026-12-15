"""Suivi quotidien des stratégies (PEA : LQQ ; CTO de la société : QQQ3 + managed futures, même signal) : calcule la composition visée, écrit etat.json et
historique.json pour le site, et envoie une notification ntfy quand un ordre est à passer.

À lancer chaque jour de bourse après la clôture américaine (le workflow GitHub s'en charge).
    python suivi.py                    # données Yahoo Finance
    python suivi.py --test donnees.json  # données de test, sans notification
Variable d'environnement : NTFY_TOPIC (nom secret du canal de notification), SITE_URL (facultatif).
"""
import json
import os
import sys
import urllib.request
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from regles import CTO, PEA, signaux_pea

NY, PARIS = ZoneInfo("America/New_York"), ZoneInfo("Europe/Paris")
ICI = os.path.dirname(os.path.abspath(__file__))
ETAT = os.path.join(ICI, "etat.json")
HISTO = os.path.join(ICI, "historique.json")
PORTEF = os.path.join(ICI, "portefeuille.json")
# Coupe-circuit du PEA : dans le simulateur Nasdaq, il ne sert que s'il est exécuté au cours de clôture du jour
# de la baisse. La notification arrivant après la fermeture d'Euronext, il ne pourrait être appliqué que le
# lendemain, et rejoué ainsi il n'apporte rien (1986-2026 : 26,4 % par an et −60 % de pire baisse, comme sans
# coupe-circuit). Il reste donc affiché à titre d'information, sans changer la part de LQQ.
COUPE_CIRCUIT_PEA = False
TICKERS = {"ndx": "^NDX", "eurusd": "EURUSD=X"}
# tout l'historique pour l'indice (graphiques du site, règle calculée comme dans les simulateurs), un mois pour l'euro-dollar
PERIODES = {"ndx": "max", "eurusd": "1mo"}


# ---------------------------------------------------------------- données
def charger_yahoo():
    import yfinance as yf
    series = {}
    for cle, tk in TICKERS.items():
        df = None
        for _ in range(3):
            try:
                df = yf.Ticker(tk).history(period=PERIODES[cle], interval="1d", auto_adjust=False)
                if len(df):
                    break
            except Exception as e:  # coupure réseau passagère : on réessaie
                print("Yahoo", tk, e)
        if df is None or not len(df):
            raise SystemExit(f"Pas de données pour {tk}")
        series[cle] = [dict(d=ix.date().isoformat(), o=float(r.Open), h=float(r.High), l=float(r.Low), c=float(r.Close))
                       for ix, r in df.iterrows() if r.Close == r.Close]
    return series


def sans_seance_en_cours(barres, maintenant):
    """Retire la barre du jour si la séance américaine n'est pas encore close (clôture partielle)."""
    ny = maintenant.astimezone(NY)
    if barres and barres[-1]["d"] == ny.date().isoformat() and ny.time() < time(16, 20):
        return barres[:-1]
    return barres


# ---------------------------------------------------------------- portefeuille simulé (site : comptes fictifs depuis une date de départ)
DEBUT_PF = "2025-01-01"
# taux de la facilité de dépôt de la BCE (date d'effet, %), pour les liquidités et l'ETF monétaire (€STR ≈ taux − 0,10)
TAUX_BCE = [["2024-12-18", 3.00], ["2025-02-05", 2.75], ["2025-03-12", 2.50], ["2025-04-23", 2.25], ["2025-06-11", 2.00],
            ["2026-06-17", 2.25], ["2026-09-16", 2.50]]
# ETF managed futures retenu : iMGP DBi Managed Futures, part couverte en euros (MFEH, LU3359622902) ; DBMF à défaut
# QQQ3 : WisdomTree NASDAQ-100 3x Daily Leveraged, cotation en euros à Milan ; Londres (en dollars) à défaut,
# et à défaut de tout cours, reconstitution à partir du Nasdaq-100 (×3 par jour, moins le coût du levier et les frais)
TICKERS_PF = {"lqq": ["LQQ.PA"], "qqq3": ["QQQ3.MI", "QQQ3.L"], "mf": ["MFEH.PA", "MFEH.DE", "DBMF"], "irx": ["^IRX"], "fx": ["EURUSD=X"]}
EUROPE = (".PA", ".DE", ".MI", ".L")


def charger_portefeuille(maintenant):
    """Cours quotidiens depuis DEBUT_PF des titres de la simulation. Rend {clé: (ticker, [(date, clôture)])}."""
    import yfinance as yf
    out = {}
    for cle, liste in TICKERS_PF.items():
        out[cle] = (None, [])
        for tk in liste:
            serie = []
            for _ in range(3):
                try:
                    df = yf.Ticker(tk).history(start=DEBUT_PF, interval="1d", auto_adjust=False)
                    serie = [(ix.date().isoformat(), float(r.Close)) for ix, r in df.iterrows() if r.Close == r.Close and r.Close > 0]
                    break
                except Exception as e:
                    print("Yahoo", tk, e)
            if len(serie) > 5:
                out[cle] = (tk, serie)
                break
            print("Pas de cours pour", tk)
    # Euronext : la séance du jour n'est retenue qu'une fois close
    p = maintenant.astimezone(PARIS)
    for cle in ("lqq", "mf", "qqq3"):
        tk, serie = out[cle]
        if serie and tk and tk.endswith(EUROPE) and serie[-1][0] == p.date().isoformat() and p.time() < time(17, 40):
            out[cle] = (tk, serie[:-1])
    return out


def fusionner_portefeuille(pf, ancien):
    """Garde les cours déjà enregistrés que Yahoo ne renvoie plus (il lui arrive d'omettre la dernière séance) :
    on part de l'ancien fichier, et les nouveaux cours remplacent ou complètent."""
    if not ancien or ancien.get("erreur"):
        return pf
    sources = ancien.get("sources", {})
    old = {k: ancien.get(k) for k in ("lqq", "mf", "qqq3")}
    us = ancien.get("us", {})
    for cle in ("irx", "fx"):
        if us.get(cle):
            old[cle] = dict(d=us["d"], c=us[cle])
    out = {}
    for cle, (tk, serie) in pf.items():
        o = old.get(cle)
        if o and tk and sources.get(cle) == tk:
            fus = dict(zip(o["d"], o["c"]))
            fus.update(dict(serie))
            perdus = sorted(set(fus) - set(d for d, _ in serie))
            if perdus and perdus[-1] >= (serie[-1][0] if serie else ""):
                print(f"{tk} : cours repris de l'enregistrement précédent pour", perdus[-3:])
            serie = sorted(fus.items())
        out[cle] = (tk, serie)
    return out


def construire_portefeuille(series, pf, sp):
    """Données compactes pour la simulation faite par le site (date de départ et montants modifiables)."""
    ndx = series["ndx"]

    def suivre(serie, dates, defaut=None):
        """Dernière valeur connue à chaque date (les jours fériés d'un marché reprennent la veille)."""
        out, j, der = [], 0, defaut
        for d in dates:
            while j < len(serie) and serie[j][0] <= d:
                der = serie[j][1]
                j += 1
            out.append(der)
        return out

    idx = [k for k, b in enumerate(ndx) if b["d"] >= DEBUT_PF]
    d = [ndx[k]["d"] for k in idx]
    if not d or not pf["lqq"][1] or not pf["mf"][1]:
        return dict(erreur="cours indisponibles")
    fx = suivre(pf["fx"][1], d, series["eurusd"][-1]["c"])
    irx = suivre(pf["irx"][1], d, 4.0)
    tk, q = pf["qqq3"]
    if q and tk and tk.endswith(".L"):            # cotation en dollars : passage en euros
        fxd = dict(zip(d, fx))
        q = [(x, c / fxd.get(x, fx[-1])) for x, c in q]
    if not q:                                     # aucun cours : QQQ3 reconstitué à partir du Nasdaq-100
        tk, q, v = "reconstitué", [], 100.0
        for k, i in enumerate(idx):
            if k:
                r = ndx[i]["c"] / ndx[i - 1]["c"] - 1
                v *= max(0.0, 1 + 3 * r - 2 * irx[k - 1] / 100 / 252 - (0.0075 + 0.006) / 252) * fx[k - 1] / fx[k]
            q.append((d[k], v))
    part = {b["d"]: s["part"] for b, s in zip(ndx, sp)}
    us = dict(d=d, c=[round(ndx[k]["c"], 2) for k in idx], fx=[round(x, 5) for x in fx], irx=[round(x, 3) for x in irx],
              pea=suivre(sorted(part.items()), d))
    sources = {k: v[0] for k, v in pf.items()}
    sources["qqq3"] = tk
    col = lambda s: dict(d=[x[0] for x in s], c=[round(x[1], 4) for x in s])
    return dict(debut=d[0], taux_bce=TAUX_BCE, sources=sources, us=us, lqq=col(pf["lqq"][1]), mf=col(pf["mf"][1]), qqq3=col(q))


# ---------------------------------------------------------------- calendrier
def prochaine_seance(d):
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def heure_paris(jour, h, m):  # (plus utilisé depuis l'abandon des futures, gardé pour d'éventuels ordres à New York)
    """Heure de Paris correspondant à h:m à New York ce jour-là (gère les décalages d'heure d'été)."""
    t = datetime.combine(jour, time(h, m), NY).astimezone(PARIS)
    return f"{t.hour} h {t.minute:02d}"


JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]


def jour_fr(d):
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"


def pct(x, signe=False):
    s = f"{x * 100:+.1f}" if signe else f"{x * 100:.1f}"
    return s.replace(".", ",").replace("-", "−") + " %"


def lev(x):
    return f"{x:.1f}".replace(".", ",") + "×"


# ---------------------------------------------------------------- calcul
def calculer(series):
    ndx = series["ndx"]
    sp = signaux_pea([b["c"] for b in ndx])
    # coupe-circuit (information seulement) : plus bas de la séance à 5 % ou plus sous la clôture de la veille
    cc_ndx = [i > 0 and b["l"] > 0 and b["l"] / ndx[i - 1]["c"] - 1 <= -PEA["coupe_circuit"] for i, b in enumerate(ndx)]
    # part de LQQ (PEA) et de QQQ3 (CTO) à détenir après l'ordre du lendemain
    part = [min(s["part"], 0.5) if COUPE_CIRCUIT_PEA and cc_ndx[i] else s["part"] for i, s in enumerate(sp)]
    return sp, part, cc_ndx


def raison_signal(s, part, cc_hier=False):
    if s["frein_krach"]:
        return "frein de krach (plus de 20 % sous le plus haut sur 12 mois et sous la MM200)"
    if s["frein_rapide"] and s["palier_vol"] > part:
        return "frein rapide, le Nasdaq-100 est " + pct(s["ecart_haut20"], True) + " sous son plus haut des 20 séances"
    if COUPE_CIRCUIT_PEA and cc_hier:
        return "fin du coupe-circuit d'hier"
    return "volatilité du Nasdaq-100 sur 7 séances à " + pct(s["vol7"])


def construire_etat(series, maintenant, ancien):
    ndx = series["ndx"]
    sp, part, cc_ndx = calculer(series)
    i = len(ndx) - 1
    seance = date.fromisoformat(ndx[i]["d"])
    demain = prochaine_seance(seance)
    s = sp[i]
    commun = dict(
        seance=ndx[i]["d"], cloture=ndx[i]["c"], variation=ndx[i]["c"] / ndx[i - 1]["c"] - 1,
        plus_bas=ndx[i]["l"] / ndx[i - 1]["c"] - 1,
        part=part[i], part_veille=part[i - 1], palier_vol=s["palier_vol"], vol7=s["vol7"],
        ecart_haut20=s["ecart_haut20"], frein_rapide=s["frein_rapide"], frein_krach=s["frein_krach"])
    pea = dict(commun, coupe_circuit=cc_ndx[i], coupe_circuit_applique=COUPE_CIRCUIT_PEA, seuils=PEA)
    cto = dict(commun, produit=CTO["produit"], reste=CTO["reste"], seuils=CTO)

    actions, alertes = [], []
    if part[i] != part[i - 1]:
        baisse = part[i] < part[i - 1]
        if COUPE_CIRCUIT_PEA and pea["coupe_circuit"] and baisse:
            raison = "coupe-circuit, le Nasdaq-100 a touché " + pct(pea["plus_bas"], True) + " en séance aujourd'hui (pour une séance)"
        else:
            raison = raison_signal(s, part[i], cc_ndx[i - 1])
        avant, apres = int(round(part[i - 1] * 100)), int(round(part[i] * 100))
        verbe = "Baisser" if baisse else "Remonter"
        actions.append(dict(compte="PEA", titre=f"PEA : LQQ de {avant} % à {apres} %",
                            texte=f"{verbe} la part de LQQ de {avant} % à {apres} % du PEA "
                                  f"(le reste en ETF monétaire), {jour_fr(demain)} sur Euronext, de préférence entre 17 h et 17 h 25. "
                                  f"Raison : {raison}."))
        actions.append(dict(compte="CTO", titre=f"CTO : QQQ3 de {avant} % à {apres} %",
                            texte=f"{verbe} la part de QQQ3 de {avant} % à {apres} % du CTO "
                                  f"(le reste en ETF managed futures), {jour_fr(demain)} chez IBKR (QQQ3 à Milan en euros), "
                                  f"de préférence entre 17 h et 17 h 25. Raison : {raison}."))

    etat = dict(
        maj=maintenant.astimezone(PARIS).isoformat(timespec="minutes"), seance=seance.isoformat(), prochaine=demain.isoformat(),
        pea=pea, cto=cto, actions=actions, alertes=alertes,
        journal=(ancien or {}).get("journal", []))
    deja = (ancien or {}).get("seance") == etat["seance"]
    if not deja:
        for a in actions + alertes:
            etat["journal"].insert(0, dict(seance=etat["seance"], **a))
        etat["journal"] = etat["journal"][:60]
    # historique complet pour le graphique, en colonnes pour rester léger :
    # d = date, c = clôture, p = part de LQQ et de QQQ3, f = frein rapide actif
    def r(x, n):
        x = round(x, n)
        return int(x) if x == int(x) else x
    histo = dict(d=[b["d"] for b in ndx], c=[r(b["c"], 2) for b in ndx], p=[r(x, 2) for x in part],
                 f=[1 if x["frein_rapide"] else 0 for x in sp])
    return etat, dict(pea=histo), deja, sp


# ---------------------------------------------------------------- notification
def notifier(etat, topic, site):
    msgs = etat["actions"] + etat["alertes"]
    for m in msgs:
        corps = json.dumps(dict(topic=topic, title=m["titre"], message=m["texte"], priority=4 if m in etat["actions"] else 5,
                                tags=["chart_with_upwards_trend"], click=site or None)).encode()
        req = urllib.request.Request("https://ntfy.sh/", data=corps, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            print("Notification envoyée :", m["titre"], r.status)
    if not msgs:
        print("Rien à faire aujourd'hui, pas de notification.")


def notifier_test(topic, site):
    corps = json.dumps(dict(topic=topic, title="Suivi des stratégies : test", message="Les notifications fonctionnent. "
                            "Tu recevras un message le soir après la clôture américaine quand un ordre sera à passer le lendemain.",
                            tags=["white_check_mark"], click=site or None)).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=corps, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        print("Notification de test envoyée", r.status)


def main():
    if "--test-notification" in sys.argv:
        topic = os.environ.get("NTFY_TOPIC", "").strip()
        if not topic:
            raise SystemExit("NTFY_TOPIC absent : ajoute le secret dans GitHub (voir LISEZMOI).")
        notifier_test(topic, os.environ.get("SITE_URL", "").strip())
    test = "--test" in sys.argv
    maintenant = datetime.now(tz=PARIS)
    if test:
        series = json.load(open(sys.argv[sys.argv.index("--test") + 1]))
    else:
        series = {k: sans_seance_en_cours(v, maintenant) for k, v in charger_yahoo().items()}
    ancien = json.load(open(ETAT)) if os.path.exists(ETAT) else None
    etat, histo, deja, sp = construire_etat(series, maintenant, ancien)
    os.makedirs(os.path.dirname(ETAT), exist_ok=True)
    json.dump(etat, open(ETAT, "w"), ensure_ascii=False, indent=1)
    json.dump(histo, open(HISTO, "w"), ensure_ascii=False, separators=(",", ":"))
    if not test:
        try:
            try:
                ancien_pf = json.load(open(PORTEF))
            except (OSError, ValueError):
                ancien_pf = None
            pf = construire_portefeuille(series, fusionner_portefeuille(charger_portefeuille(maintenant), ancien_pf), sp)
            json.dump(pf, open(PORTEF, "w"), ensure_ascii=False, separators=(",", ":"))
            print("Portefeuille :", pf.get("erreur") or f"{len(pf['us']['d'])} séances, sources {pf['sources']}")
        except Exception as e:  # la simulation du site ne doit jamais bloquer les signaux
            print("Portefeuille non mis à jour :", e)
    print("Séance du", etat["seance"], "| part LQQ / QQQ3", etat["pea"]["part"], "|", len(etat["actions"]), "action(s)")
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if deja:
        print("Séance déjà traitée : pas de nouvelle notification.")
    elif test or not topic:
        print("Pas de notification (mode test ou NTFY_TOPIC absent).")
    else:
        notifier(etat, topic, os.environ.get("SITE_URL", "").strip())


if __name__ == "__main__":
    main()
