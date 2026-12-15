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
TARGET_URL = os.getenv("TARGET_URL", "https://1win.com").strip()

IS_CI = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
HEADLESS_ENV = os.getenv("HEADLESS", "").strip().lower()
if HEADLESS_ENV in {"false", "0", "no"} and not IS_CI:
    HEADLESS = False
elif HEADLESS_ENV in {"true", "1", "yes"}:
    HEADLESS = True
else:
    HEADLESS = True

FLUX_FILE = Path("flux_cotes.json")
MAX_HISTORY = 30
POLL_INTERVAL_SEC = 5
MAX_RUNTIME_SEC = int(os.getenv("MAX_RUNTIME_SEC", "1500"))  # 25 min max par run CI


# ==========================================
# GESTION DU FLUX JSON (POUR LA MINI APP)
# ==========================================
def load_flux() -> dict[str, Any]:
    if FLUX_FILE.exists():
        try:
            data = json.loads(FLUX_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception as exc:
            log(f"[FLUX] Lecture impossible ({FLUX_FILE}): {exc}")
    return {
        "statut": "EN ATTENTE DE FLUX",
        "derniere_cote": None,
        "assurance": "--.--X",
        "fenetre": "--:--:-- à --:--:--",
        "fiabilite": "--%",
        "bilan": "0/0",
        "derniers_tours": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def save_flux(state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    FLUX_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def register_multiplier(state: dict[str, Any], value: float) -> bool:
    tours: list[float] = list(state.get("derniers_tours") or [])
    if tours and tours[-1] == value:
        return False

    tours.append(round(value, 2))
    tours = tours[-MAX_HISTORY:]

    above_150 = sum(1 for x in tours if x >= 1.50)
    fiabilite = f"{round((above_150 / len(tours)) * 100)}%" if tours else "--%"
    assurance = f"{min(1.50, max(1.10, round(value * 0.75, 2))):.2f}X"

    state["statut"] = "ACTIF"
    state["derniere_cote"] = round(value, 2)
    state["assurance"] = assurance
    state["fiabilite"] = fiabilite
    state["bilan"] = f"{above_150}/{len(tours)}"
    state["derniers_tours"] = tours
    save_flux(state)
    return True


# ==========================================
# SCRAPER PLAYWRIGHT (TIMEOUTS COURTS)
# ==========================================
def extract_multipliers_from_text(raw_text: str) -> list[float]:
    matches = re.findall(r"\b(\d{1,4}\.\d{2})\s*[xX]\b", raw_text)
    values: list[float] = []
    for m in matches:
        try:
            num = float(m)
            if 1.00 <= num <= 1000.0:
                values.append(num)
        except ValueError:
            continue
    return values


async def scrape_loop(state: dict[str, Any], stop_event: asyncio.Event) -> None:
    start_time = time.monotonic()
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
    ]
    if os.name != "nt":
        launch_args.append("--no-sandbox")

    log(f"[SCRAPER] Initialisation Playwright (headless={HEADLESS})...")
    browser = None
    context = None

    try:
        async with async_playwright() as p:
            log("[SCRAPER] Lancement de Chromium...")
            browser = await asyncio.wait_for(
                p.chromium.launch(headless=HEADLESS, args=launch_args),
                timeout=30,
            )
            log("[SCRAPER] Chromium lancé avec succès.")

            context = await browser.new_context(
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()
            page.set_default_timeout(15000)

            log(f"[SCRAPER] Navigation vers {TARGET_URL}...")
            try:
                await asyncio.wait_for(
                    page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=20000),
                    timeout=25,
                )
                log("[SCRAPER] Page chargée.")
            except Exception as exc:
                log(f"[SCRAPER] Avertissement chargement {TARGET_URL}: {exc}")

            bot = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
            tick = 0

            while not stop_event.is_set():
                elapsed = int(time.monotonic() - start_time)
                if elapsed > MAX_RUNTIME_SEC:
                    log(f"[SCRAPER] Limite de temps atteinte ({elapsed}s), arrêt propre.")
                    stop_event.set()
                    break

                tick += 1
                try:
                    body_text = await asyncio.wait_for(
                        page.inner_text("body"), timeout=10
                    )
                    found = extract_multipliers_from_text(body_text)
                    if found:
                        latest = found[-1]
                        changed = register_multiplier(state, latest)
                        if changed:
                            log(f"[SCRAPER] Nouvelle cote détectée : {latest:.2f}x")
                            if bot and CHAT_ID:
                                msg = (
                                    f"🚀 *Nouvelle cote détectée* : *{latest:.2f}x*\n"
                                    f"🛡️ Assurance : `{state['assurance']}`\n"
                                    f"📊 Bilan : `{state['bilan']}` ({state['fiabilite']})"
                                )
                                try:
                                    await asyncio.wait_for(
                                        bot.send_message(
                                            chat_id=CHAT_ID,
                                            text=msg,
                                            parse_mode="Markdown",
                                        ),
                                        timeout=10,
                                    )
                                except Exception as tg_exc:
                                    log(f"[TELEGRAM] Envoi alerte impossible: {tg_exc}")
                    elif tick % 6 == 1:
                        log(f"[SCRAPER] Tick #{tick} ({elapsed}s) : aucune cote détectée.")
                except Exception as loop_exc:
                    log(f"[SCRAPER] Erreur tick #{tick}: {loop_exc}")

                await asyncio.sleep(POLL_INTERVAL_SEC)
    except Exception as fatal_exc:
        log(f"[SCRAPER] Erreur critique : {fatal_exc}")
    finally:
        if context is not None:
            try:
                await asyncio.wait_for(context.close(), timeout=5)
            except Exception:
                pass
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=5)
            except Exception:
                pass
        log("[SCRAPER] Ressources navigateur fermées.")


# ==========================================
# BOT TELEGRAM + MINI APP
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
        "👋 *LuckyJet Bot actif !*\n\n"
        "Consulte le radar en temps réel via le bouton ci-dessous ou tape /status."
    )
    if update.message:
        await update.message.reply_text(
            text, reply_markup=keyboard, parse_mode="Markdown"
        )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = load_flux()
    derniers = state.get("derniers_tours") or []
    apercu = ", ".join(f"{x:.2f}x" for x in derniers[-5:]) or "Aucun"
    text = (
        f"📡 *Statut* : `{state.get('statut')}`\n"
        f"🎯 *Dernière cote* : `{state.get('derniere_cote') or '--.--'}x`\n"
        f"🕒 *5 derniers tours* : `{apercu}`\n"
        f"🔗 *Mini App* : {MINI_APP_URL}"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="Markdown")


async def main() -> None:
    log("[BOT] Démarrage de luckyjet_complet.py...")
    if not BOT_TOKEN:
        raise ValueError(
            "La variable d'environnement BOT_TOKEN est manquante. "
            "Définis BOT_TOKEN avant de lancer le script."
        )

    state = load_flux()
    save_flux(state)
    log("[BOT] Fichier flux_cotes.json initialisé.")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))

    stop_event = asyncio.Event()
    scraper_task = asyncio.create_task(scrape_loop(state, stop_event))

    log("[BOT] Initialisation du bot Telegram...")
    await asyncio.wait_for(app.initialize(), timeout=20)
    await asyncio.wait_for(app.start(), timeout=20)
    await asyncio.wait_for(
        app.updater.start_polling(drop_pending_updates=True), timeout=20
    )
    log(f"[BOT] Bot prêt et en écoute (HEADLESS={HEADLESS}, IS_CI={IS_CI}).")

    try:
        while not stop_event.is_set():
            await asyncio.sleep(2)
    finally:
        log("[BOT] Arrêt en cours...")
        stop_event.set()
        try:
            await asyncio.wait_for(scraper_task, timeout=15)
        except Exception as exc:
            log(f"[BOT] Fin tâche scraper: {exc}")
        try:
            await asyncio.wait_for(app.updater.stop(), timeout=10)
            await asyncio.wait_for(app.stop(), timeout=10)
            await asyncio.wait_for(app.shutdown(), timeout=10)
        except Exception as exc:
            log(f"[BOT] Avertissement arrêt Telegram: {exc}")
        log("[BOT] Arrêt propre effectué.")


if __name__ == "__main__":
    asyncio.run(main())
