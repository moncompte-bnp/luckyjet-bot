import asyncio
import json
import os
import re
import statistics
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

# =====================================================================
# CONFIGURATION
# =====================================================================
TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise ValueError("La variable d'environnement BOT_TOKEN est manquante.")

URL_LUCKYJET = "https://1win.io/casino/play/v_1wingames:luckyjet"
FICHIER_FLUX = Path("flux_cotes.json")

INTERVALLE_SCRAPE_SEC = 1.0
INTERVALLE_SURVEILLANCE_SEC = 1.0
SEUIL_PROCHE_HEURE_SEC = 20
MIN_TOURS_MARCHE = 6

CLAVIER_BAS = ReplyKeyboardMarkup(
    [
        ["🚀 START", "⏹ STOP"],
        ["🔮 BOULE SIGNAL"],
        ["📈 PETIT SIGNAL", "📈 GRAND SIGNAL"],
        ["📊 MONTANTE"],
    ],
    resize_keyboard=True,
)

# =====================================================================
# ÉTAT PARTAGÉ (FLUX WEB SCRAPING + SCAN + BILAN + NOTIF MISE)
# =====================================================================
etat_lock = threading.Lock()

etat = {
    "chat_id": None,
    "actif": True,
    "valides": 0,
    "non_valides": 0,
    "serie": 0,
    "historique": [],
    "signal_actif": None,
    "scan_en_cours": False,
    "dernieres_cotes": [],
    "dernier_crash": None,
    "horodatages_cotes": [],
    "total_tours_session": 0,
    "derniere_signature_histo": [],
    "message_bilan_id": None,
    "dernier_message_bot_id": None,
}

_dernier_diag_ts = 0.0


def log_diag(msg: str) -> None:
    global _dernier_diag_ts
    now = time.time()
    if now - _dernier_diag_ts >= 5.0:
        _dernier_diag_ts = now
        print(f"[DIAG] {msg}")


def reinitialiser_au_demarrage() -> None:
    """Écrase les anciens historiques au démarrage pour repartir à zéro sans mélange."""
    with etat_lock:
        etat["valides"] = 0
        etat["non_valides"] = 0
        etat["serie"] = 0
        etat["historique"] = []
        etat["signal_actif"] = None
        etat["scan_en_cours"] = False
        etat["dernieres_cotes"] = []
        etat["dernier_crash"] = None
        etat["horodatages_cotes"] = []
        etat["total_tours_session"] = 0
        etat["derniere_signature_histo"] = []
        etat["message_bilan_id"] = None
        etat["dernier_message_bot_id"] = None

    tmp = FICHIER_FLUX.with_suffix(".tmp")
    tmp.write_text(json.dumps({"cotes": []}, indent=2), encoding="utf-8")
    tmp.replace(FICHIER_FLUX)


# =====================================================================
# LECTURE & CONNEXION AU FLUX LUCKY JET (CAPTURE 1.00 INCLUS, SANS 1 AFFICHÉ)
# =====================================================================
def lire_flux_cotes() -> list[float]:
    if not FICHIER_FLUX.exists():
        return []
    try:
        contenu = FICHIER_FLUX.read_text(encoding="utf-8").strip()
        if not contenu:
            return []
        data = json.loads(contenu)
        brut = data.get("cotes", []) if isinstance(data, dict) else data
        cotes = []
        for x in brut:
            if x is None:
                continue
            val = round(float(x), 2)
            if 1.0 <= val <= 5000.0:
                cotes.append(val)
        return cotes
    except Exception:
        return []


def sauvegarder_flux_cotes(cotes: list[float]) -> None:
    filtrees = [c for c in cotes if 1.0 <= c <= 5000.0]
    tronquees = filtrees[-50:]
    tmp = FICHIER_FLUX.with_suffix(".tmp")
    tmp.write_text(json.dumps({"cotes": tronquees}, indent=2), encoding="utf-8")
    tmp.replace(FICHIER_FLUX)


def obtenir_dernier_crash(cotes: list[float]) -> float | None:
    for c in reversed(cotes):
        if c > 1.0:
            return c
    if etat["dernier_crash"] is not None and etat["dernier_crash"] > 1.0:
        return etat["dernier_crash"]
    for item in reversed(etat["historique"]):
        if item["cote"] > 1.0:
            return item["cote"]
    return None


def enregistrer_crash_reel(val: float) -> None:
    """Enregistre immédiatement le crash final d'un tour terminé et marque l'éligibilité au signal de mise."""
    if not (1.0 <= val <= 5000.0):
        return
    val = round(val, 2)
    now_ts = time.time()
    with etat_lock:
        courantes = lire_flux_cotes()
        courantes.append(val)
        sauvegarder_flux_cotes(courantes)
        etat["total_tours_session"] += 1
        total = etat["total_tours_session"]
        if val > 1.0:
            etat["dernier_crash"] = val
        etat["horodatages_cotes"].append(now_ts)
        etat["horodatages_cotes"] = etat["horodatages_cotes"][-50:]

        actif = etat["signal_actif"]
        if actif is not None and now_ts >= actif["debut_ts"] and val > 1.0:
            actif["crash_apres_heure_vu"] = True
            actif["dernier_crash_declencheur"] = val

    if val > 1.0:
        print(f"[FLUX JEU] Crash enregistré : {val:.2f}x (tours session: {total})")


def _extraire_nombres_depuis_objet(obj, profondeur: int = 0) -> list[float]:
    if profondeur > 4 or obj is None:
        return []
    trouves: list[float] = []
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        val = round(float(obj), 2)
        if 1.0 <= val <= 1000.0:
            trouves.append(val)
    elif isinstance(obj, list):
        for el in obj[:25]:
            trouves.extend(_extraire_nombres_depuis_objet(el, profondeur + 1))
    elif isinstance(obj, dict):
        cles_cibles = {
            "coef", "coefficient", "multiplier", "crash", "crashpoint",
            "stopcoefficient", "finalcoefficient", "odds", "value", "mult",
        }
        for k, v in obj.items():
            k_low = str(k).lower()
            if any(c in k_low for c in ("coef", "mult", "crash", "odds", "stop", "final", "history", "round")):
                trouves.extend(_extraire_nombres_depuis_objet(v, profondeur + 1))
            elif k_low in cles_cibles:
                trouves.extend(_extraire_nombres_depuis_objet(v, profondeur + 1))
    return trouves


def analyser_payload_gamedev(texte: str) -> None:
    """Analyse les messages du serveur Lucky Jet et capture les crashs/historiques."""
    if not texte:
        return

    idx_obj = texte.find("{")
    idx_arr = texte.find("[")
    starts = [i for i in (idx_obj, idx_arr) if i != -1]
    if not starts:
        return

    brut = texte[min(starts):]
    try:
        data = json.loads(brut)
    except Exception:
        return

    if isinstance(data, dict):
        histo = data.get("history") or data.get("rounds") or data.get("lastRounds") or data.get("items")
        if isinstance(histo, list) and len(histo) >= 3:
            extraits = _extraire_nombres_depuis_objet(histo)
            if extraits:
                with etat_lock:
                    if not etat["derniere_signature_histo"]:
                        etat["derniere_signature_histo"] = extraits[-15:]
                        for v in extraits[-12:]:
                            courantes = lire_flux_cotes()
                            courantes.append(v)
                            sauvegarder_flux_cotes(courantes)
                            etat["total_tours_session"] += 1
                            if v > 1.0:
                                etat["dernier_crash"] = v
                        print(f"[FLUX JEU] Historique initial chargé ({len(extraits[-12:])} tours).")
                return

        statut = str(data.get("state") or data.get("status") or data.get("event") or data.get("type") or "").lower()
        stop_val = (
            data.get("stopCoefficient")
            or data.get("finalCoefficient")
            or data.get("crashPoint")
            or data.get("crashMultiplier")
        )
        if isinstance(stop_val, (int, float)) and not isinstance(stop_val, bool):
            if 1.0 <= float(stop_val) <= 5000.0:
                enregistrer_crash_reel(float(stop_val))
                return

        if any(mot in statut for mot in ("end", "crash", "finish", "stop", "result", "crashed", "round_end")):
            candidats = _extraire_nombres_depuis_objet(data)
            if candidats:
                enregistrer_crash_reel(candidats[-1])
                return


def extraire_historique_dom(html: str) -> list[float]:
    soup = BeautifulSoup(html, "html.parser")
    trouves: list[float] = []
    for el in soup.find_all(["span", "div", "p", "li", "button"]):
        txt = el.get_text(strip=True).replace(",", ".")
        if re.fullmatch(r"\d{1,3}\.\d{2}x?", txt, flags=re.IGNORECASE):
            val = round(float(txt.rstrip("xX")), 2)
            if 1.0 <= val <= 5000.0:
                trouves.append(val)
    return trouves


def synchroniser_nouveau_tour_dom(liste_dom: list[float]) -> None:
    if len(liste_dom) < 3:
        return
    signature = liste_dom[:10]
    with etat_lock:
        precedente = etat["derniere_signature_histo"]
        if not precedente:
            etat["derniere_signature_histo"] = signature
            for v in signature[:6]:
                courantes = lire_flux_cotes()
                courantes.append(v)
                sauvegarder_flux_cotes(courantes)
                etat["total_tours_session"] += 1
                if v > 1.0:
                    etat["dernier_crash"] = v
            print(f"[FLUX JEU] Historique DOM initial chargé ({min(6, len(signature))} tours).")
            return
        if signature == precedente:
            return
        nouveau = signature[0]
        etat["derniere_signature_histo"] = signature

    enregistrer_crash_reel(nouveau)


def fermer_modale_demo(page) -> None:
    """Clique automatiquement sur 'Rester en mode démo' ou ferme la fenêtre modale si présente."""
    cibles = [page] + list(page.frames)
    selecteurs = [
        "button:has-text('Rester en mode démo')",
        "text='Rester en mode démo'",
        "[class*='demo'] button",
    ]
    for cible in cibles:
        for sel in selecteurs:
            try:
                loc = cible.locator(sel).first
                if loc.is_visible(timeout=250):
                    loc.click(timeout=1000)
                    print("[FLUX JEU] Mode démo validé automatiquement.")
                    return
            except Exception:
                pass


def boucle_web_scraping() -> None:
    """Ouvre la page Lucky Jet dans Chromium, valide le mode démo et écoute le flux."""
    while True:
        with etat_lock:
            actif = etat["actif"]

        if not actif:
            time.sleep(INTERVALLE_SCRAPE_SEC)
            continue

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                page = context.new_page()

                def attacher_ecoutes_page(target_page):
                    def on_websocket(ws):
                        url_low = ws.url.lower()
                        if any(skip in url_low for skip in ("analytics", "sentry", "metrics", "segment", "google")):
                            return
                        print(f"[FLUX JEU] WebSocket connecté : {ws.url}")

                        def on_frame(payload):
                            try:
                                texte = payload if isinstance(payload, str) else payload.decode("utf-8", errors="ignore")
                                analyser_payload_gamedev(texte)
                            except Exception:
                                pass

                        ws.on("framereceived", on_frame)

                    def on_response(resp):
                        try:
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if "json" in ctype or "text" in ctype:
                                url_low = resp.url.lower()
                                if any(k in url_low for k in ("lucky", "crash", "gamedev", "history", "round")):
                                    txt = resp.text(timeout=1000)
                                    analyser_payload_gamedev(txt)
                        except Exception:
                            pass

                    target_page.on("websocket", on_websocket)
                    target_page.on("response", on_response)

                attacher_ecoutes_page(page)
                context.on("page", attacher_ecoutes_page)

                print(f"[FLUX JEU] Ouverture de {URL_LUCKYJET} ...")
                page.goto(URL_LUCKYJET, wait_until="domcontentloaded", timeout=45000)

                while True:
                    with etat_lock:
                        if not etat["actif"]:
                            break

                    try:
                        fermer_modale_demo(page)
                        for fr in [page] + list(page.frames):
                            try:
                                html = fr.content()
                                cotes_dom = extraire_historique_dom(html)
                                if len(cotes_dom) >= 4:
                                    synchroniser_nouveau_tour_dom(cotes_dom)
                                    break
                            except Exception:
                                continue
                    except Exception:
                        pass

                    time.sleep(INTERVALLE_SCRAPE_SEC)

                browser.close()
        except Exception as exc:
            print(f"[FLUX JEU] Reconnexion dans 4s : {exc}")
            time.sleep(4.0)


# =====================================================================
# ANALYSE EN TEMPS RÉEL DES HISTORIQUES & PRÉDICTION PRO PRUDENTE
# =====================================================================
def formater_bilan() -> str:
    val = etat["valides"]
    ko = etat["non_valides"]
    total = val + ko
    taux = (val / total * 100.0) if total > 0 else 0.0
    return f"📊 {val}✅/{ko}❌ ({taux:.0f}%) | Série {etat['serie']}"


def enregistrer_resultat(valide: bool, cote_observee: float) -> None:
    if valide:
        etat["valides"] += 1
        etat["serie"] = etat["serie"] + 1 if etat["serie"] > 0 else 1
    else:
        etat["non_valides"] += 1
        etat["serie"] = etat["serie"] - 1 if etat["serie"] < 0 else -1

    etat["historique"].append({
        "heure": datetime.now().strftime("%H:%M:%S"),
        "valide": valide,
        "cote": cote_observee,
    })


def analyser_historique_reel(cotes: list[float]) -> dict:
    """Analyse toutes les cotes capturées sans en écarter aucune (1.00x inclus)."""
    fenetre = [c for c in cotes if c >= 1.0][-15:]
    nb = len(fenetre)
    if nb == 0:
        return {
            "pret": False,
            "nb_tours": 0,
            "moyenne": 0.0,
            "mediane": 0.0,
            "volatilite": 0.0,
            "max_recent": 0.0,
            "nb_courts": 0,
            "tours_sans_10x": 0,
            "tours_sans_3x": 0,
            "instable": True,
            "zone_piege": True,
        }

    moyenne = round(sum(fenetre) / nb, 2)
    mediane = round(statistics.median(fenetre), 2)
    volatilite = round(statistics.pstdev(fenetre), 2) if nb >= 2 else 0.0
    max_recent = round(max(fenetre), 2)
    nb_courts = sum(1 for c in fenetre[-6:] if c <= 1.30)
    dernier_tour = fenetre[-1]
    avant_dernier = fenetre[-2] if nb >= 2 else 999.0

    zone_piege = (
        dernier_tour <= 1.10
        or (dernier_tour <= 1.30 and avant_dernier <= 1.30)
        or nb_courts >= 2
        or mediane < 1.35
    )
    instable = zone_piege or volatilite > 5.0

    tours_sans_10x = 0
    for c in reversed(fenetre):
        if c >= 10.0:
            break
        tours_sans_10x += 1

    tours_sans_3x = 0
    for c in reversed(fenetre):
        if c >= 3.0:
            break
        tours_sans_3x += 1

    return {
        "pret": nb >= MIN_TOURS_MARCHE,
        "nb_tours": nb,
        "moyenne": moyenne,
        "mediane": mediane,
        "volatilite": volatilite,
        "max_recent": max_recent,
        "nb_courts": nb_courts,
        "tours_sans_10x": tours_sans_10x,
        "tours_sans_3x": tours_sans_3x,
        "instable": instable,
        "zone_piege": zone_piege,
    }


def predire_depuis_historique(cotes: list[float], mode_force: str | None = None) -> dict | None:
    stats = analyser_historique_reel(cotes)
    if not stats["pret"]:
        return None

    if stats["zone_piege"]:
        return {
            "zone_piege": True,
            "raison": f"courts:{stats['nb_courts']} | méd:{stats['mediane']:.2f}x",
        }

    instable = stats["instable"]
    moyenne = stats["moyenne"]
    mediane = stats["mediane"]
    tours_sans_10x = stats["tours_sans_10x"]
    tours_sans_3x = stats["tours_sans_3x"]
    nb_tours = stats["nb_tours"]

    ts_list = etat["horodatages_cotes"]
    if len(ts_list) >= 2:
        ecarts = [
            ts_list[i] - ts_list[i - 1]
            for i in range(1, len(ts_list))
            if 3.0 <= (ts_list[i] - ts_list[i - 1]) <= 60.0
        ]
        cadence_tour_sec = (sum(ecarts) / len(ecarts)) if ecarts else 13.0
    else:
        cadence_tour_sec = 13.0

    if mode_force == "grand" or (mode_force is None and not instable and tours_sans_10x >= 8 and moyenne >= 2.80):
        type_signal = "grand"
        cote_cible = round(max(6.50, min(25.00, mediane * 3.4 + tours_sans_10x * 0.90)), 2)
        assurance = round(max(1.70, min(3.50, mediane * 1.25)), 2)
        tours_estimes = max(8, 17 - tours_sans_10x)
        base_conf = 62 + tours_sans_10x * 2 - (10 if instable else 0)
        confiance = int(max(55, min(82, base_conf)))
        raison = f"marché {nb_tours}t | sans10x:{tours_sans_10x}"
    elif mode_force == "montante":
        type_signal = "montante"
        cote_cible = round(max(1.45, min(1.95, mediane * 0.95 if mediane >= 1.35 else 1.65)), 2)
        assurance = round(max(1.15, min(1.35, mediane * 0.72 if mediane >= 1.35 else 1.20)), 2)
        tours_estimes = 9 if instable else 6
        base_conf = 86 - stats["nb_courts"] * 6 - (8 if instable else 0)
        confiance = int(max(65, min(88, base_conf)))
        raison = f"marché {nb_tours}t | méd:{mediane:.2f}x"
    else:
        type_signal = "petit"
        ancre = (mediane * 0.65) + (moyenne * 0.35) + (tours_sans_3x * 0.14)
        plafond = 2.05 if instable else 3.10
        cote_cible = round(max(1.65, min(plafond, ancre)), 2)
        assurance = round(max(1.20, min(1.65, cote_cible * 0.48)), 2)
        tours_estimes = (10 if instable else 7) - min(2, tours_sans_3x)
        base_conf = 84 - stats["nb_courts"] * 6 - (10 if instable else 0)
        confiance = int(max(60, min(86, base_conf)))
        raison = f"marché {nb_tours}t | sans3x:{tours_sans_3x}"

    delai_brut_sec = tours_estimes * cadence_tour_sec + (25.0 if instable else 0.0)
    delai_sec = int(max(90, min(330, round(delai_brut_sec))))
    duree_scan_sec = 16 if instable else 10

    return {
        "zone_piege": False,
        "type_signal": type_signal,
        "cote_cible": cote_cible,
        "assurance": assurance,
        "confiance": confiance,
        "duree_scan_sec": duree_scan_sec,
        "delai_sec": delai_sec,
        "duree_min": 1,
        "raison": raison,
    }


def detecter_retournement_et_ajuster(actif: dict, cotes: list[float], maintenant_ts: float) -> str | None:
    """
    Si un retournement de situation se produit après l'émission d'un signal (avant la fin de fenêtre),
    recalcule automatiquement le signal et retourne une ligne unique d'alerte, sinon None.
    """
    if maintenant_ts >= actif["fin_ts"] or len(cotes) <= actif["nb_cotes_depart"]:
        return None

    nouvelles = [x for x in cotes[actif["nb_cotes_depart"]:] if x >= 1.0]
    if not nouvelles:
        return None

    actif["nb_cotes_depart"] = len(cotes)
    valides_pic = [x for x in nouvelles if x > 1.0]
    if valides_pic:
        actif["max_cote_vue"] = max(actif["max_cote_vue"], max(valides_pic))
        if maintenant_ts >= actif["debut_ts"]:
            actif["crash_apres_heure_vu"] = True
            actif["dernier_crash_declencheur"] = valides_pic[-1]

    chute_detectee = (
        sum(1 for x in nouvelles if x <= 1.30) >= 2
        or any(x <= 1.10 for x in nouvelles)
        or (actif["cible"] >= 5.0 and any(x <= 1.50 for x in nouvelles))
    )
    hausse_detectee = any(x >= 8.0 for x in nouvelles) and actif["cible"] <= 2.50

    if not (chute_detectee or hausse_detectee):
        return None

    nouvelle_pred = predire_depuis_historique(cotes, mode_force=actif.get("mode_force"))
    if not nouvelle_pred or nouvelle_pred.get("zone_piege"):
        return None

    ancienne_cible = actif["cible"]
    if abs(nouvelle_pred["cote_cible"] - ancienne_cible) < 0.15 and nouvelle_pred["type_signal"] == actif.get("type_signal"):
        return None

    actif["cible"] = nouvelle_pred["cote_cible"]
    actif["assurance"] = nouvelle_pred["assurance"]
    actif["type_signal"] = nouvelle_pred["type_signal"]
    actif["notif_proche_envoyee"] = False
    actif["notif_mise_envoyee"] = False

    debut = datetime.fromtimestamp(actif["debut_ts"])
    fin = datetime.fromtimestamp(actif["fin_ts"])
    fenetre_txt = f"{debut.strftime('%H:%M:%S')}-{fin.strftime('%H:%M:%S')}"
    motif = "Chute marché" if chute_detectee else "Poussée marché"

    return (
        f"🔄 {motif} -> 🎯 **{actif['cible']:.2f}x** "
        f"| ⚡ `{actif['assurance']:.2f}x` "
        f"| 💡 **{nouvelle_pred['confiance']}%** "
        f"| ⏰ `{fenetre_txt}`"
    )


def barre_scan_animee(pct: int) -> str:
    pleins = max(0, min(10, round((pct / 100.0) * 10)))
    return "[" + ("█" * pleins) + ("░" * (10 - pleins)) + "]"


async def supprimer_message_precedent(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg_id = etat["dernier_message_bot_id"]
    etat["dernier_message_bot_id"] = None
    if msg_id is not None:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


async def envoyer_ou_editer_ligne_unique(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    texte_ligne: str,
    msg_courant=None,
    garder_precedent: bool = False,
):
    """Affiche ou met à jour un message strictement sur une seule ligne avec reprise réseau."""
    ligne = " ".join(texte_ligne.splitlines()).strip()
    if msg_courant is not None:
        for _ in range(2):
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_courant.message_id,
                    text=ligne,
                    parse_mode="Markdown",
                )
                etat["dernier_message_bot_id"] = msg_courant.message_id
                return msg_courant
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return msg_courant
                if "message can't be edited" in str(exc).lower() or "message to edit not found" in str(exc).lower():
                    break
                await asyncio.sleep(0.5)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_courant.message_id)
        except Exception:
            pass

    for tentative in range(3):
        try:
            nouveau = await context.bot.send_message(
                chat_id=chat_id,
                text=ligne,
                parse_mode="Markdown",
                reply_markup=CLAVIER_BAS,
            )
            if not garder_precedent:
                etat["dernier_message_bot_id"] = nouveau.message_id
            return nouveau
        except Exception as exc:
            print(f"[TELEGRAM RESEAU] Tentative {tentative + 1}/3 : {exc}")
            await asyncio.sleep(1.0)

    return msg_courant


def signal_encore_en_cours() -> bool:
    """Retourne True tant qu'un signal existe et que son heure de fin n'est pas encore passée."""
    actif = etat["signal_actif"]
    if not actif:
        return False
    return datetime.now().timestamp() < actif["fin_ts"]


async def notifier_verrou_heure_active(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    actif = etat["signal_actif"]
    if not actif:
        return
    reste_sec = max(1, int(round(actif["fin_ts"] - datetime.now().timestamp())))
    heure_debut = datetime.fromtimestamp(actif["debut_ts"]).strftime("%H:%M:%S")
    heure_fin = datetime.fromtimestamp(actif["fin_ts"]).strftime("%H:%M:%S")
    ligne = (
        f"🔒 Attends {heure_debut}-{heure_fin} ({reste_sec}s) | 🎯 **{actif['cible']:.2f}x** | ⚡ `{actif['assurance']:.2f}x`"
    )
    await supprimer_message_precedent(chat_id, context)
    await envoyer_ou_editer_ligne_unique(chat_id, context, ligne, None)


async def executer_scan(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, mode_force: str | None = None
) -> None:
    if not etat["actif"] or etat["scan_en_cours"]:
        return

    if signal_encore_en_cours():
        await notifier_verrou_heure_active(chat_id, context)
        return

    with etat_lock:
        cotes_init = lire_flux_cotes()

    stats_init = analyser_historique_reel(cotes_init)
    if not stats_init["pret"]:
        await supprimer_message_precedent(chat_id, context)
        await envoyer_ou_editer_ligne_unique(
            chat_id,
            context,
            f"⏳ Marché incomplet ({stats_init['nb_tours']}/{MIN_TOURS_MARCHE} tours) — attends le flux du jeu",
            None,
        )
        return

    etat["scan_en_cours"] = True

    try:
        await supprimer_message_precedent(chat_id, context)

        apercu = predire_depuis_historique(cotes_init, mode_force=mode_force)
        duree_scan = apercu["duree_scan_sec"] if apercu and not apercu.get("zone_piege") else 10

        paliers = [15, 45, 75, 100]
        lunes = ["🌑", "🌓", "🌕", "🌗"]

        ligne_init = f"🛸 Scan `{barre_scan_animee(5)}` **5%**"
        msg = await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_init, None)

        pas = max(1.0, duree_scan / len(paliers))

        for idx, pct in enumerate(paliers):
            await asyncio.sleep(pas)
            icone = lunes[idx % len(lunes)]
            ligne_pct = f"{icone} Scan `{barre_scan_animee(pct)}` **{pct}%**"
            msg = await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_pct, msg)

        with etat_lock:
            cotes_finales = lire_flux_cotes()

        prediction = predire_depuis_historique(cotes_finales, mode_force=mode_force)
        if not prediction:
            await envoyer_ou_editer_ligne_unique(
                chat_id,
                context,
                "⏳ Marché insuffisant — aucun signal envoyé",
                msg,
            )
            return

        if prediction.get("zone_piege"):
            await envoyer_ou_editer_ligne_unique(
                chat_id,
                context,
                f"🛡️ Zone piège détectée — prudence, aucun signal ({prediction['raison']})",
                msg,
            )
            return

        crash_final = obtenir_dernier_crash(cotes_finales)
        crash_part = f" | 📉 `{crash_final:.2f}x`" if crash_final is not None else ""

        maintenant = datetime.now()
        debut = maintenant + timedelta(seconds=prediction["delai_sec"])
        fin = debut + timedelta(minutes=prediction["duree_min"])
        fenetre_txt = f"{debut.strftime('%H:%M:%S')}-{fin.strftime('%H:%M:%S')}"

        if prediction["type_signal"] == "grand":
            tag = "GRAND"
        elif prediction["type_signal"] == "montante":
            tag = "MONTANTE"
        else:
            tag = "PETIT"

        ligne_signal = (
            f"🛸 {tag} 🎯 **{prediction['cote_cible']:.2f}x** "
            f"| ⚡ `{prediction['assurance']:.2f}x` "
            f"| 💡 **{prediction['confiance']}%** "
            f"| ⏰ `{fenetre_txt}`"
            f"{crash_part}"
        )

        with etat_lock:
            etat["signal_actif"] = {
                "cible": prediction["cote_cible"],
                "assurance": prediction["assurance"],
                "type_signal": prediction["type_signal"],
                "mode_force": mode_force,
                "debut_ts": debut.timestamp(),
                "fin_ts": fin.timestamp(),
                "notif_proche_envoyee": False,
                "notif_mise_envoyee": False,
                "crash_apres_heure_vu": False,
                "dernier_crash_declencheur": None,
                "max_cote_vue": 0.0,
                "nb_cotes_depart": len(cotes_finales),
            }

        await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_signal, msg)
    finally:
        etat["scan_en_cours"] = False


async def boucle_flux_auto(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = etat["chat_id"]
    if not chat_id or not etat["actif"]:
        return

    with etat_lock:
        cotes = lire_flux_cotes()
        actif = etat["signal_actif"]
        if not actif:
            return

        maintenant_ts = datetime.now().timestamp()

        if len(cotes) > actif["nb_cotes_depart"]:
            nouvelles = cotes[actif["nb_cotes_depart"]:]
            valides_pic = [x for x in nouvelles if x > 1.0]
            if valides_pic:
                actif["max_cote_vue"] = max(actif["max_cote_vue"], max(valides_pic))
                if maintenant_ts >= actif["debut_ts"]:
                    actif["crash_apres_heure_vu"] = True
                    actif["dernier_crash_declencheur"] = valides_pic[-1]

        ligne_retournement = detecter_retournement_et_ajuster(actif, cotes, maintenant_ts)
        crash_declencheur = actif.get("dernier_crash_declencheur") or obtenir_dernier_crash(cotes)
        crash_txt = f"{crash_declencheur:.2f}x" if crash_declencheur is not None else None
        sec_avant_debut = actif["debut_ts"] - maintenant_ts
        doit_noter_proche = (
            not actif.get("notif_proche_envoyee") and 0 < sec_avant_debut <= SEUIL_PROCHE_HEURE_SEC
        )
        if doit_noter_proche:
            actif["notif_proche_envoyee"] = True
            heure_jeu = datetime.fromtimestamp(actif["debut_ts"]).strftime("%H:%M:%S")
            ligne_proche = (
                f"⏳ Proche `{heure_jeu}` ({int(sec_avant_debut)}s) | 🎯 **{actif['cible']:.2f}x** | ⚡ `{actif['assurance']:.2f}x`"
            )
        else:
            ligne_proche = None

        doit_miser = (
            not actif["notif_mise_envoyee"]
            and maintenant_ts >= actif["debut_ts"]
            and actif.get("crash_apres_heure_vu")
            and crash_txt is not None
        )
        if doit_miser:
            actif["notif_mise_envoyee"] = True
            ligne_mise = (
                f"🚨 MISER après 📉 `{crash_txt}` | 🎯 **{actif['cible']:.2f}x** | ⚡ `{actif['assurance']:.2f}x`"
            )
        else:
            ligne_mise = None

        doit_cloturer = maintenant_ts >= actif["fin_ts"]
        pic = actif["max_cote_vue"] if doit_cloturer else 0.0
        cible_cloture = actif["cible"] if doit_cloturer else 0.0
        if doit_cloturer:
            etat["signal_actif"] = None

    if cotes:
        etat["dernieres_cotes"] = cotes
        valides_crash = [x for x in cotes if x > 1.0]
        if valides_crash:
            etat["dernier_crash"] = valides_crash[-1]

    if ligne_retournement:
        await supprimer_message_precedent(chat_id, context)
        await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_retournement, None)
        return

    if ligne_proche:
        await envoyer_ou_editer_ligne_unique(
            chat_id, context, ligne_proche, None, garder_precedent=True
        )

    if ligne_mise:
        await supprimer_message_precedent(chat_id, context)
        await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_mise, None)
        return

    if doit_cloturer and pic > 1.0:
        valide = pic >= cible_cloture
        enregistrer_resultat(valide, pic)
        icone_res = "✅" if valide else "❌"
        ligne_res = f"{icone_res} `{pic:.2f}x` | {formater_bilan()}"
        await supprimer_message_precedent(chat_id, context)
        await envoyer_ou_editer_ligne_unique(chat_id, context, ligne_res, None)


# =====================================================================
# COMMANDES & BOUTONS TELEGRAM
# =====================================================================
async def demarrer_session(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    etat["chat_id"] = chat_id
    etat["actif"] = True

    if not context.job_queue.get_jobs_by_name("flux_auto"):
        context.job_queue.run_repeating(
            boucle_flux_auto,
            interval=INTERVALLE_SURVEILLANCE_SEC,
            first=1,
            name="flux_auto",
            job_kwargs={"max_instances": 2, "coalesce": True},
        )

    await executer_scan(chat_id, context)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await demarrer_session(update.effective_chat.id, context)


async def on_texte(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    etat["chat_id"] = chat_id
    brut_texte = (update.message.text or "").strip()
    upper = brut_texte.upper()

    if "START" in upper:
        await demarrer_session(chat_id, context)
        return

    if "STOP" in upper:
        etat["actif"] = False
        etat["signal_actif"] = None
        await supprimer_message_precedent(chat_id, context)
        await envoyer_ou_editer_ligne_unique(
            chat_id, context, f"⏹ Pause | {formater_bilan()}", None
        )
        return

    if "PETIT SIGNAL" in upper:
        etat["actif"] = True
        await executer_scan(chat_id, context, mode_force="petit")
        return

    if "GRAND SIGNAL" in upper:
        etat["actif"] = True
        await executer_scan(chat_id, context, mode_force="grand")
        return

    if "MONTANTE" in upper:
        etat["actif"] = True
        await executer_scan(chat_id, context, mode_force="montante")
        return

    if "BOULE SIGNAL" in upper:
        etat["actif"] = True
        await executer_scan(chat_id, context, mode_force=None)
        return

    morceaux = brut_texte.lower().replace(",", ".").split()
    cote_saisie = None
    if len(morceaux) > 1:
        try:
            cote_saisie = float(morceaux[1])
        except ValueError:
            cote_saisie = None

    if morceaux and morceaux[0] in ("ok", "valide", "validé", "validée", "validee"):
        enregistrer_resultat(True, cote_saisie if cote_saisie is not None else 2.00)
        tag_res = "✅ Validé"
    elif morceaux and morceaux[0] in ("ko", "non", "rate", "raté"):
        enregistrer_resultat(False, cote_saisie if cote_saisie is not None else 1.50)
        tag_res = "❌ Échec"
    else:
        tag_res = "📩 Bilan"

    await supprimer_message_precedent(chat_id, context)
    await envoyer_ou_editer_ligne_unique(
        chat_id, context, f"{tag_res} | {formater_bilan()}", None
    )


async def on_erreur_telegram(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print(f"[TELEGRAM INFO] {context.error}")


def main() -> None:
    reinitialiser_au_demarrage()

    thread_scrape = threading.Thread(target=boucle_web_scraping, daemon=True)
    thread_scrape.start()

    requete_ipv4 = HTTPXRequest(
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )
    requete_ipv4._client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=3),
    )

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .request(requete_ipv4)
        .get_updates_request(requete_ipv4)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_texte))
    app.add_error_handler(on_erreur_telegram)

    print("Bot Lucky Jet actif (auto-démo, capture flux élargie, mise instantanée 1s).")
    app.run_polling(bootstrap_retries=5)


if __name__ == "__main__":
    main()