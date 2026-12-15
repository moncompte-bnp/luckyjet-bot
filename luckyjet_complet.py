import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CommandHandler, ContextTypes


def log(msg: str) -> None:
    """Affiche immédiatement un log horodaté sans mise en mémoire tampon."""
    now = datetime.now().strftime("%H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


# ==========================================
# CONFIGURATION
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
MINI_APP_URL = os.getenv(
    "MINI_APP_URL", "https://moncompte-bnp.github.io/luckyjet-bot/"
).strip()
TARGET_URL = os.getenv(
    "TARGET_URL", "https://1wyvev.life/fr-CI/casino/play/v_1wingames:luckyjet"
).strip()

MIN_COTE = 1.00
MAX_COTE = 100.00

ORANGE_THRESHOLD = float(os.getenv("ORANGE_THRESHOLD", "2.00"))
BRUSQUE_CRASH_THRESHOLD = float(os.getenv("BRUSQUE_CRASH_THRESHOLD", "1.20"))
SAFE_TARGET_THRESHOLD = float(os.getenv("SAFE_TARGET_THRESHOLD", "1.50"))
MIN_SAMPLE_FOR_STATS = int(os.getenv("MIN_SAMPLE_FOR_STATS", "15"))

IS_CI = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
HEADLESS_ENV = os.getenv("HEADLESS", "").strip().lower()
if HEADLESS_ENV in {"false", "0", "no"} and not IS_CI:
    HEADLESS = False
elif HEADLESS_ENV in {"true", "1", "yes"}:
    HEADLESS = True
else:
    HEADLESS = True

FLUX_FILE = Path("flux_cotes.json")
MAX_HISTORY = 150
POLL_INTERVAL_SEC = float(os.getenv("POLL_INTERVAL_SEC", "1.2"))
MAX_CONSECUTIVE_ERRORS = 4
CRASH_BACKOFF_SEC = 3
MAX_RUNTIME_SEC = int(os.getenv("MAX_RUNTIME_SEC", "1500"))

MULTIPLIER_PATTERN = re.compile(r"\b(\d{1,3}\.\d{2})\s*[xX]?\b")
INTEREST_KEYWORDS = ("lucky", "jet", "crash", "1wingames", "game", "socket", "ws")


def clamp_cote(value: float) -> float:
    return round(max(MIN_COTE, min(MAX_COTE, value)), 2)


# ==========================================
# GESTION DU FLUX JSON & ANALYSE RÉELLE
# ==========================================
def load_flux() -> dict[str, Any]:
    if FLUX_FILE.exists():
        try:
            data = json.loads(FLUX_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("historique_cotes", list(data.get("derniers_tours") or []))
                data.setdefault("reprises_crash", 0)
                return data
        except Exception as exc:
            log(f"[FLUX] Lecture impossible ({FLUX_FILE}): {exc}")
    return {
        "statut": "EN ATTENTE DE DONNÉES RÉELLES",
        "derniere_cote": None,
        "plage_cotes": f"{MIN_COTE:.2f} - {MAX_COTE:.2f}",
        "seuil_orange": ORANGE_THRESHOLD,
        "taux_orange": "--%",
        "ecart_sans_orange": 0,
        "signal_orange": "EN ATTENTE",
        "estimation_cible": None,
        "indice_fenetre_pct": 0,
        "contexte_jeu": "EN ATTENTE DE DONNÉES",
        "taux_crash_rapide": "--%",
        "cible_prudente": f"{SAFE_TARGET_THRESHOLD:.2f}x",
        "fiabilite": "--%",
        "bilan": "0/0",
        "derniers_tours": [],
        "historique_cotes": [],
        "reprises_crash": 0,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def save_flux(state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    FLUX_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def compute_real_metrics(historique: list[float]) -> dict[str, Any]:
    total = len(historique)
    if total == 0:
        return {
            "taux_orange": "--%",
            "ecart_sans_orange": 0,
            "signal_orange": "EN ATTENTE",
            "estimation_cible": None,
            "indice_fenetre_pct": 0,
            "contexte_jeu": "EN ATTENTE DE DONNÉES",
            "taux_crash_rapide": "--%",
            "cible_prudente": f"{SAFE_TARGET_THRESHOLD:.2f}x",
            "fiabilite": "--%",
            "bilan": "0/0",
        }

    recent_20 = historique[-20:]
    n_recent = len(recent_20)
    fast_crashes = sum(1 for x in recent_20 if x < BRUSQUE_CRASH_THRESHOLD)
    taux_crash_rapide_pct = (fast_crashes / n_recent) * 100.0

    above_safe = sum(1 for x in recent_20 if x >= SAFE_TARGET_THRESHOLD)
    taux_safe_recent = above_safe / n_recent

    orange_count = sum(1 for x in historique if x >= ORANGE_THRESHOLD)
    taux_orange_pct = (orange_count / total) * 100.0

    ecart = 0
    for val in reversed(historique):
        if val < ORANGE_THRESHOLD:
            ecart += 1
        else:
            break

    calm_ratio = max(0.0, 1.0 - (fast_crashes / n_recent))
    sample_factor = min(1.0, total / max(1, MIN_SAMPLE_FOR_STATS))
    raw_score = (0.65 * calm_ratio + 0.35 * taux_safe_recent) * 100.0 * sample_factor
    indice_fenetre = max(0, min(100, round(raw_score)))

    if total < MIN_SAMPLE_FOR_STATS:
        signal = "ÉCHANTILLON COURT"
        estimation = None
        contexte = f"OBSERVATION ({total}/{MIN_SAMPLE_FOR_STATS} TOURS)"
    else:
        gaps: list[int] = []
        current_gap = 0
        for val in historique:
            if val >= ORANGE_THRESHOLD:
                gaps.append(current_gap)
                current_gap = 0
            else:
                current_gap += 1

        avg_gap = (
            (sum(gaps) / len(gaps))
            if gaps
            else max(2.0, 100.0 / max(taux_orange_pct, 1.0))
        )

        if ecart >= max(2, round(avg_gap)):
            signal = "ÉCART ÉLEVÉ (SURVEILLANCE)"
        elif ecart >= max(1, round(avg_gap * 0.6)):
            signal = "ÉCART MODÉRÉ"
        else:
            signal = "ÉCART FAIBLE"

        oranges_recent = sorted(x for x in historique[-50:] if x >= ORANGE_THRESHOLD)
        if oranges_recent:
            mid = oranges_recent[len(oranges_recent) // 2]
            estimation = clamp_cote(max(ORANGE_THRESHOLD, min(mid, MAX_COTE)))
        else:
            estimation = clamp_cote(ORANGE_THRESHOLD)

        if indice_fenetre >= 75:
            contexte = "FENÊTRE FAVORABLE OBSERVÉE (PEU DE COTES BASSES RÉCENTES)"
        elif indice_fenetre >= 45:
            contexte = "FENÊTRE MODÉRÉE (PRUDENCE RECOMMANDÉE)"
        else:
            contexte = "ZONE AGITÉE (FRÉQUENCE ÉLEVÉE DE COTES BASSES)"

    above_150 = sum(1 for x in historique[-30:] if x >= 1.50)
    denom = min(total, 30)
    fiabilite = f"{round((above_150 / denom) * 100)}%"

    return {
        "taux_orange": f"{taux_orange_pct:.1f}%",
        "ecart_sans_orange": ecart,
        "signal_orange": signal,
        "estimation_cible": estimation,
        "indice_fenetre_pct": indice_fenetre,
        "contexte_jeu": contexte,
        "taux_crash_rapide": f"{taux_crash_rapide_pct:.0f}% (<{BRUSQUE_CRASH_THRESHOLD:.2f}x)",
        "cible_prudente": f"{clamp_cote(SAFE_TARGET_THRESHOLD):.2f}x",
        "fiabilite": fiabilite,
        "bilan": f"{orange_count}/{total}",
    }


def sync_history(state: dict[str, Any], detected_cotes: list[float]) -> list[float]:
    if not detected_cotes:
        return []

    historique: list[float] = [
        clamp_cote(float(x)) for x in (state.get("historique_cotes") or [])
    ]
    nouvelles: list[float] = []

    if not historique:
        cleaned = [clamp_cote(c) for c in detected_cotes[-MAX_HISTORY:]]
        historique = cleaned
        nouvelles = cleaned.copy()
    else:
        overlap_len = 0
        max_check = min(len(historique), len(detected_cotes), 25)
        for k in range(max_check, 0, -1):
            if [clamp_cote(x) for x in historique[-k:]] == [
                clamp_cote(y) for y in detected_cotes[:k]
            ]:
                overlap_len = k
                break

        if overlap_len > 0:
            candidates = detected_cotes[overlap_len:]
        else:
            last_hist = clamp_cote(historique[-1])
            candidates = [c for c in detected_cotes if clamp_cote(c) != last_hist][-5:]

        for c in candidates:
            val = clamp_cote(c)
            if not historique or historique[-1] != val:
                historique.append(val)
                nouvelles.append(val)

    if not nouvelles:
        return []

    historique = historique[-MAX_HISTORY:]
    metrics = compute_real_metrics(historique)

    state["statut"] = "ACTIF (DONNÉES RÉELLES)"
    state["derniere_cote"] = historique[-1]
    state["plage_cotes"] = f"{MIN_COTE:.2f} - {MAX_COTE:.2f}"
    state["seuil_orange"] = ORANGE_THRESHOLD
    state["taux_orange"] = metrics["taux_orange"]
    state["ecart_sans_orange"] = metrics["ecart_sans_orange"]
    state["signal_orange"] = metrics["signal_orange"]
    state["estimation_cible"] = metrics["estimation_cible"]
    state["indice_fenetre_pct"] = metrics["indice_fenetre_pct"]
    state["contexte_jeu"] = metrics["contexte_jeu"]
    state["taux_crash_rapide"] = metrics["taux_crash_rapide"]
    state["cible_prudente"] = metrics["cible_prudente"]
    state["fiabilite"] = metrics["fiabilite"]
    state["bilan"] = metrics["bilan"]
    state["derniers_tours"] = historique[-30:]
    state["historique_cotes"] = historique
    save_flux(state)
    return nouvelles


def record_crash_recovery(state: dict[str, Any], reason: str) -> None:
    count = int(state.get("reprises_crash") or 0) + 1
    state["reprises_crash"] = count
    state["statut"] = f"REPRISE APRÈS CRASH (#{count})"
    save_flux(state)
    log(f"[RECOVERY] Actualisation après crash #{count} ({reason}).")


# ==========================================
# EXTRACTION & DIAGNOSTIC RÉSEAU / FRAMES
# ==========================================
JS_EXTRACT_CANDIDATES = """
() => {
    const out = [];
    const selectors = [
        '[class*="history"]', '[class*="coef"]', '[class*="multi"]',
        '[class*="odd"]', '[class*="payout"]', '[class*="crash"]',
        '[data-testid*="coef"]', '[data-testid*="history"]'
    ];
    const seenTexts = new Set();
    for (const sel of selectors) {
        const els = document.querySelectorAll(sel);
        for (let i = 0; i < els.length && i < 80; i++) {
            const t = (els[i].innerText || els[i].textContent || '').trim();
            if (t && t.length <= 24 && !seenTexts.has(t)) {
                seenTexts.add(t);
                out.push(t);
            }
        }
    }
    if (out.length === 0 && document.body) {
        out.push(document.body.innerText || '');
    }
    return out.join(' ');
}
"""


def parse_multipliers(blob: str) -> list[float]:
    values: list[float] = []
    for match in MULTIPLIER_PATTERN.findall(blob):
        try:
            num = float(match)
            if MIN_COTE <= num <= MAX_COTE:
                values.append(round(num, 2))
        except ValueError:
            continue
    return values


async def fast_collect_multipliers(page: Any) -> tuple[list[float], list[str]]:
    if page.is_closed():
        raise RuntimeError("La page du navigateur est fermée.")

    frames = list(page.frames)
    frame_urls = [
        f.url for f in frames[1:] if getattr(f, "url", None)
    ]

    async def read_one_frame(frame: Any) -> list[float]:
        try:
            raw = await asyncio.wait_for(
                frame.evaluate(JS_EXTRACT_CANDIDATES), timeout=2.5
            )
            if isinstance(raw, str) and raw:
                return parse_multipliers(raw)
        except Exception:
            pass
        return []

    results = await asyncio.gather(*(read_one_frame(f) for f in frames))
    merged: list[float] = []
    for chunk in results:
        merged.extend(chunk)
    return merged, frame_urls


def attach_page_diagnostics(page: Any, observed_urls: list[str]) -> None:
    """Enregistre les URLs intéressantes (iframes, requêtes, websockets) sans spammer."""

    def record_url(tag: str, url: str) -> None:
        if not url:
            return
        low = url.lower()
        if tag == "IFRAME" or any(k in low for k in INTEREST_KEYWORDS):
            entry = f"[{tag}] {url[:140]}"
            if entry not in observed_urls:
                observed_urls.append(entry)
                if len(observed_urls) > 25:
                    observed_urls.pop(0)
                log(f"[DIAG] {entry}")

    page.on("frameattached", lambda fr: record_url("IFRAME", fr.url or "about:blank"))
    page.on("request", lambda req: record_url("REQ", req.url))
    page.on("websocket", lambda ws: record_url("WS", ws.url))


# ==========================================
# REPRISE APRÈS CRASH NAVIGATEUR
# ==========================================
async def configure_page_speed(page: Any, observed_urls: list[str]) -> None:
    page.set_default_timeout(12000)

    async def handle_route(route: Any) -> None:
        req = route.request
        url = req.url.lower()
        rtype = req.resource_type
        if rtype in {"image", "media", "font"} or any(
            bad in url for bad in ("analytics", "sentry", "hotjar", "doubleclick")
        ):
            try:
                await route.abort()
            except Exception:
                pass
        else:
            try:
                await route.continue_()
            except Exception:
                pass

    try:
        await page.route("**/*", handle_route)
    except Exception:
        pass
    attach_page_diagnostics(page, observed_urls)


async def reload_or_reopen_page(
    playwright_instance: Any,
    browser: Any,
    context: Any,
    page: Any,
    state: dict[str, Any],
    observed_urls: list[str],
    reason: str,
) -> tuple[Any, Any, Any]:
    record_crash_recovery(state, reason)

    if (
        browser is not None
        and browser.is_connected()
        and page is not None
        and not page.is_closed()
    ):
        try:
            log("[RECOVERY] Reload de la page...")
            await asyncio.wait_for(
                page.reload(wait_until="domcontentloaded", timeout=15000),
                timeout=18,
            )
            await configure_page_speed(page, observed_urls)
            log("[RECOVERY] Page actualisée.")
            return browser, context, page
        except Exception as exc:
            log(f"[RECOVERY] Reload échoué ({exc}), recréation contexte...")

    if browser is not None and browser.is_connected():
        try:
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=4)
                except Exception:
                    pass
            context = await browser.new_context(
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()
            await configure_page_speed(page, observed_urls)
            await asyncio.wait_for(
                page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=15000),
                timeout=18,
            )
            log("[RECOVERY] Nouveau contexte et page ouverts.")
            return browser, context, page
        except Exception as exc:
            log(f"[RECOVERY] Recréation contexte échouée ({exc}), relance Chromium...")

    if context is not None:
        try:
            await asyncio.wait_for(context.close(), timeout=4)
        except Exception:
            pass
    if browser is not None:
        try:
            await asyncio.wait_for(browser.close(), timeout=4)
        except Exception:
            pass

    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
    ]
    if os.name != "nt":
        launch_args.append("--no-sandbox")

    browser = await asyncio.wait_for(
        playwright_instance.chromium.launch(headless=HEADLESS, args=launch_args),
        timeout=25,
    )
    context = await browser.new_context(
        viewport={"width": 1280, "height": 720},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    page = await context.new_page()
    await configure_page_speed(page, observed_urls)
    await asyncio.wait_for(
        page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=15000),
        timeout=18,
    )
    log("[RECOVERY] Chromium redémarré et page rechargée.")
    return browser, context, page


async def scrape_loop(state: dict[str, Any], stop_event: asyncio.Event) -> None:
    start_time = time.monotonic()
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
    ]
    if os.name != "nt":
        launch_args.append("--no-sandbox")

    log(f"[SCRAPER] Démarrage réel (headless={HEADLESS}, interval={POLL_INTERVAL_SEC}s)...")
    bot = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
    observed_urls: list[str] = []

    while not stop_event.is_set():
        if time.monotonic() - start_time > MAX_RUNTIME_SEC:
            log("[SCRAPER] Limite de temps atteinte, arrêt propre.")
            stop_event.set()
            break

        browser = None
        context = None
        page = None

        try:
            async with async_playwright() as p:
                browser = await asyncio.wait_for(
                    p.chromium.launch(headless=HEADLESS, args=launch_args),
                    timeout=25,
                )
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 720},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                )
                page = await context.new_page()
                await configure_page_speed(page, observed_urls)

                log(f"[SCRAPER] Ouverture {TARGET_URL}...")
                try:
                    await asyncio.wait_for(
                        page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=15000),
                        timeout=18,
                    )
                    await asyncio.sleep(2.0)
                    log(f"[SCRAPER] Chargé sur URL finale : {page.url}")
                except Exception as nav_exc:
                    log(f"[SCRAPER] Avertissement navigation: {nav_exc}")

                tick = 0
                consecutive_errors = 0

                while not stop_event.is_set():
                    elapsed = int(time.monotonic() - start_time)
                    if elapsed > MAX_RUNTIME_SEC:
                        log(f"[SCRAPER] Limite atteinte ({elapsed}s), arrêt.")
                        stop_event.set()
                        break

                    tick += 1
                    try:
                        if not browser.is_connected() or page.is_closed():
                            raise RuntimeError("Navigateur déconnecté ou page fermée.")

                        cotes, frame_urls = await asyncio.wait_for(
                            fast_collect_multipliers(page), timeout=5
                        )
                        consecutive_errors = 0

                        nouvelles = sync_history(state, cotes)
                        if nouvelles:
                            apercu_new = ", ".join(f"{x:.2f}x" for x in nouvelles[-5:])
                            log(
                                f"[SCRAPER] +{len(nouvelles)} cote(s) ({apercu_new}) | "
                                f"Fenêtre: {state['indice_fenetre_pct']}% | "
                                f"Crash rapides: {state['taux_crash_rapide']}"
                            )
                            if bot and CHAT_ID:
                                latest = nouvelles[-1]
                                msg = (
                                    f"🚀 *Cote réelle* : *{latest:.2f}x*\n"
                                    f"📈 *Indice fenêtre* : `{state['indice_fenetre_pct']}%` "
                                    f"({state['contexte_jeu']})\n"
                                    f"⚡ *Cotes < {BRUSQUE_CRASH_THRESHOLD:.2f}x (20 derniers)* : `{state['taux_crash_rapide']}`\n"
                                    f"🛡️ *Repère sortie prudente* : `{state['cible_prudente']}`"
                                )
                                try:
                                    await asyncio.wait_for(
                                        bot.send_message(
                                            chat_id=CHAT_ID,
                                            text=msg,
                                            parse_mode="Markdown",
                                        ),
                                        timeout=6,
                                    )
                                except Exception as tg_exc:
                                    log(f"[TELEGRAM] Envoi alerte impossible: {tg_exc}")
                        elif tick % 15 == 1:
                            title = await asyncio.wait_for(page.title(), timeout=3)
                            frames_info = ", ".join(frame_urls[:2]) if frame_urls else "aucune"
                            log(
                                f"[SCRAPER] Tick #{tick} ({elapsed}s) : hist={len(state['historique_cotes'])}, "
                                f"iframes={len(frame_urls)} ({frames_info}), url='{page.url}', titre='{title}'."
                            )
                    except Exception as loop_exc:
                        consecutive_errors += 1
                        log(
                            f"[SCRAPER] Erreur tick #{tick} "
                            f"({consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}): {loop_exc}"
                        )
                        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                            consecutive_errors = 0
                            browser, context, page = await reload_or_reopen_page(
                                p,
                                browser,
                                context,
                                page,
                                state,
                                observed_urls,
                                reason=str(loop_exc),
                            )

                    await asyncio.sleep(POLL_INTERVAL_SEC)
        except Exception as fatal_exc:
            log(f"[SCRAPER] Crash navigateur : {fatal_exc}")
            record_crash_recovery(state, reason=str(fatal_exc))
            if not stop_event.is_set():
                await asyncio.sleep(CRASH_BACKOFF_SEC)
        finally:
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=4)
                except Exception:
                    pass
            if browser is not None:
                try:
                    await asyncio.wait_for(browser.close(), timeout=4)
                except Exception:
                    pass
            log("[SCRAPER] Nettoyage terminé.")


# ==========================================
# BOT TELEGRAM + MINI APP (REPRISE AUTO)
# ==========================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="📡 Ouvrir LuckyJet Auto Radar",
                    url=MINI_APP_URL,
                )
            ]
        ]
    )
    text = (
        "👋 *LuckyJet Bot actif (données réelles uniquement)*\n\n"
        f"Cotes bornées entre `{MIN_COTE:.2f}` et `{MAX_COTE:.2f}`, avec un indice de fenêtre "
        "de `0%` à `100%` calculé uniquement sur l'historique observé. Tape /status."
    )
    if update.message:
        await update.message.reply_text(
            text, reply_markup=keyboard, parse_mode="Markdown"
        )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_flux()
    hist = state.get("historique_cotes") or []
    apercu = ", ".join(f"{x:.2f}x" for x in hist[-10:]) or "Aucune"

    text = (
        f"📡 *Statut* : `{state.get('statut')}`\n"
        f"🎯 *Dernière cote réelle* : `{state.get('derniere_cote') or '--.--'}x` "
        f"(plage `{MIN_COTE:.2f}`–`{MAX_COTE:.2f}`)\n"
        f"📈 *Indice fenêtre* : `{state.get('indice_fenetre_pct', 0)}%` — "
        f"`{state.get('contexte_jeu', 'EN ATTENTE')}`\n"
        f"⚡ *Cotes < {BRUSQUE_CRASH_THRESHOLD:.2f}x (20 derniers)* : `{state.get('taux_crash_rapide', '--%')}`\n"
        f"🛡️ *Repère sortie prudente* : `{state.get('cible_prudente', '1.50x')}`\n"
        f"📚 *Historique réel* : `{len(hist)}` cotes\n"
        f"🕒 *10 derniers tours* : `{apercu}`\n"
        f"🔗 *Mini App* : {MINI_APP_URL}"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="Markdown")


async def run_telegram_with_recovery(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        app = Application.builder().token(BOT_TOKEN).build()
        app.add_handler(CommandHandler("start", cmd_start))
        app.add_handler(CommandHandler("status", cmd_status))

        try:
            log("[BOT] Initialisation Telegram...")
            await asyncio.wait_for(app.initialize(), timeout=15)
            await asyncio.wait_for(app.start(), timeout=15)
            await asyncio.wait_for(
                app.updater.start_polling(drop_pending_updates=True), timeout=15
            )
            log("[BOT] Bot Telegram en écoute.")

            while not stop_event.is_set():
                if not app.updater.running:
                    raise RuntimeError("Polling Telegram interrompu.")
                await asyncio.sleep(1.5)
        except Exception as tg_exc:
            if stop_event.is_set():
                break
            log(f"[BOT] Coupure Telegram ({tg_exc}), reprise dans {CRASH_BACKOFF_SEC}s...")
            await asyncio.sleep(CRASH_BACKOFF_SEC)
        finally:
            try:
                if app.updater and app.updater.running:
                    await asyncio.wait_for(app.updater.stop(), timeout=8)
            except Exception:
                pass
            try:
                await asyncio.wait_for(app.stop(), timeout=8)
            except Exception:
                pass
            try:
                await asyncio.wait_for(app.shutdown(), timeout=8)
            except Exception:
                pass


async def main() -> None:
    log("[BOT] Démarrage de luckyjet_complet.py...")
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN manquant dans l'environnement.")

    state = load_flux()
    save_flux(state)

    stop_event = asyncio.Event()
    scraper_task = asyncio.create_task(scrape_loop(state, stop_event))
    telegram_task = asyncio.create_task(run_telegram_with_recovery(stop_event))

    log(
        f"[BOT] Actif (HEADLESS={HEADLESS}, IS_CI={IS_CI}, "
        f"PLAGE={MIN_COTE:.2f}-{MAX_COTE:.2f}, CRASH<{BRUSQUE_CRASH_THRESHOLD:.2f}x)."
    )

    try:
        while not stop_event.is_set():
            await asyncio.sleep(2)
    finally:
        log("[BOT] Arrêt global...")
        stop_event.set()
        await asyncio.gather(scraper_task, telegram_task, return_exceptions=True)
        log("[BOT] Arrêt propre effectué.")


if __name__ == "__main__":
    asyncio.run(main())
