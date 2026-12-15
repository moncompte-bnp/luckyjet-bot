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
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://moncompte-bnp.github.io/luckyjet-bot/").strip()
TARGET_URL = os.getenv(
    "TARGET_URL", "https://1win.io/casino/play/v_1wingames:luckyjet"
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
    frame_urls = [f.url for f in frames[1:] if getattr(f, "url", None)]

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

    browser = await asyncio.wait_
