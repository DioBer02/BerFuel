"""BerFuel-API: holt den Kilometerstand des Renault (My Renault) für die BerFuel-App.

Zugangsdaten kommen nur aus Umgebungsvariablen bei Render:
  RENAULT_EMAIL, RENAULT_PASSWORD   (Pflicht)
  RENAULT_VIN                       (optional, falls mehrere Fahrzeuge)
  RENAULT_LOCALE                    (optional, Standard de_DE)
  ALLOWED_ORIGINS                   (optional, Standard https://berfuel.onrender.com)
  CACHE_SECONDS                     (optional, Standard 900 = 15 Minuten)

Schutz vor Kontosperre: Nach einer fehlgeschlagenen Anmeldung wird 6 Stunden lang
kein neuer Anmeldeversuch gemacht. Ergebnisse werden zwischengespeichert, damit
Renault nicht bei jedem Öffnen der App gefragt wird.
"""
import asyncio
import logging
import os
import time
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("berfuel")

def env(name: str, default: str = "") -> str:
    """Umgebungsvariable lesen – Groß-/Kleinschreibung des Namens egal (Renault_Email = RENAULT_EMAIL)."""
    if name in os.environ:
        return os.environ[name]
    for key, value in os.environ.items():
        if key.strip().upper() == name:
            return value
    return default


EMAIL = env("RENAULT_EMAIL").strip()
PASSWORD = env("RENAULT_PASSWORD").strip("\r\n")
VIN = env("RENAULT_VIN").strip().upper()
LOCALE = env("RENAULT_LOCALE", "de_DE").strip() or "de_DE"
ALLOWED = [o.strip().rstrip("/") for o in env(
    "ALLOWED_ORIGINS", "https://berfuel.onrender.com").split(",") if o.strip()]
CACHE_S = int(env("CACHE_SECONDS", "900") or 900)
LOGIN_BACKOFF_S = 6 * 3600   # nach falscher Anmeldung: 6 Stunden Pause
ERROR_BACKOFF_S = 5 * 60     # nach sonstigem Fehler: 5 Minuten Pause
TIMEOUT_S = 45


class LoginError(Exception):
    pass


state = {
    "km": None,          # letzter Kilometerstand
    "ts": None,          # Zeitpunkt der letzten erfolgreichen Abfrage (ISO)
    "fetched": 0.0,      # dito als Unix-Zeit
    "block_until": 0.0,  # vorher keine neue Abfrage bei Renault
    "error": None,       # letzter Fehlercode
    "data_ts": None,     # Zeitpunkt, zu dem das Auto die Daten an Renault gemeldet hat (falls bekannt)
}
lock = asyncio.Lock()
http: aiohttp.ClientSession | None = None
vehicle = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def get_vehicle():
    """Anmelden und das Fahrzeug suchen (einmal pro Programmstart)."""
    global vehicle
    if vehicle is not None:
        return vehicle
    from renault_api.renault_client import RenaultClient

    client = RenaultClient(websession=http, locale=LOCALE)
    try:
        await client.session.login(EMAIL, PASSWORD)
    except Exception as e:  # falsche Zugangsdaten o. ä.
        raise LoginError(type(e).__name__) from e

    person = await client.get_person()
    accounts = [a for a in (person.accounts or []) if a.accountId]
    accounts.sort(key=lambda a: 0 if (a.accountType or "").upper() == "MYRENAULT" else 1)
    for acc in accounts:
        account = await client.get_api_account(acc.accountId)
        try:
            vehicles = await account.get_api_vehicles()
        except Exception as e:
            log.info("Konto ohne Fahrzeugliste (%s)", type(e).__name__)
            continue
        for v in vehicles:
            if not VIN or (v.vin or "").upper() == VIN:
                vehicle = v
                log.info("Fahrzeug gefunden (VIN endet auf %s)", (v.vin or "")[-4:])
                return vehicle
    raise RuntimeError("no_vehicle")


async def read_km():
    """Kilometerstand und – falls Renault ihn mitliefert – den Zeitpunkt der Fahrzeugmeldung."""
    v = await get_vehicle()
    cockpit = await v.get_cockpit()
    km = getattr(cockpit, "totalMileage", None)
    if km is None:
        raise RuntimeError("no_mileage")
    raw = getattr(cockpit, "raw_data", None) or {}
    data_ts = raw.get("timestamp") or raw.get("lastUpdateTime")
    if not data_ts:
        # Nur die Uhrzeit der letzten Fahrzeugmeldung, niemals die Position
        try:
            loc = await v.get_location()
            data_ts = getattr(loc, "lastUpdateTime", None)
        except Exception:
            data_ts = None
    return float(km), data_ts


def cors(request: web.Request, resp: web.StreamResponse) -> web.StreamResponse:
    origin = (request.headers.get("Origin") or "").rstrip("/")
    if origin and (origin in ALLOWED or "*" in ALLOWED):
        resp.headers["Access-Control-Allow-Origin"] = origin
    resp.headers["Vary"] = "Origin"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def answer(request, status=200, **data):
    return cors(request, web.json_response(data, status=status))


async def mileage(request: web.Request):
    global vehicle
    if not EMAIL or not PASSWORD:
        return answer(request, 503, error="not_configured",
                      message="Renault-Zugangsdaten fehlen bei Render.")

    # ?fresh=1 (Button "Ich tanke"): höchstens 1 Minute alter Stand
    max_age = 60 if request.query.get("fresh") == "1" else CACHE_S

    def cached_ok():
        return state["km"] is not None and time.time() - state["fetched"] < max_age

    if cached_ok():
        return answer(request, km=state["km"], ts=state["ts"], data_ts=state["data_ts"], cached=True)

    if time.time() < state["block_until"]:
        if state["km"] is not None:
            return answer(request, km=state["km"], ts=state["ts"], data_ts=state["data_ts"], cached=True, stale=True,
                          error=state["error"])
        return answer(request, 503, error=state["error"] or "paused",
                      message="Renault gerade nicht erreichbar, später erneut versuchen.")

    async with lock:
        if cached_ok():
            return answer(request, km=state["km"], ts=state["ts"], data_ts=state["data_ts"], cached=True)
        try:
            km, data_ts = await asyncio.wait_for(read_km(), TIMEOUT_S)
            state.update(km=km, ts=now_iso(), fetched=time.time(), error=None, block_until=0.0,
                         data_ts=data_ts)
            log.info("Kilometerstand geholt: %s km (Fahrzeugmeldung: %s)", km, data_ts or "unbekannt")
            return answer(request, km=km, ts=state["ts"], data_ts=data_ts, cached=False)
        except LoginError as e:
            vehicle = None
            state.update(error="login_failed", block_until=time.time() + LOGIN_BACKOFF_S)
            log.warning("Anmeldung bei Renault fehlgeschlagen (%s) – 6 Stunden Pause", e)
        except Exception as e:
            vehicle = None
            code = str(e) if str(e) in ("no_vehicle", "no_mileage") else "renault_error"
            state.update(error=code, block_until=time.time() + ERROR_BACKOFF_S)
            log.warning("Abfrage fehlgeschlagen: %s", type(e).__name__)

    if state["km"] is not None:
        return answer(request, km=state["km"], ts=state["ts"], data_ts=state["data_ts"], cached=True, stale=True,
                      error=state["error"])
    return answer(request, 502, error=state["error"],
                  message="Kilometerstand konnte nicht geholt werden.")


async def health(request):
    return cors(request, web.Response(text="BerFuel-API läuft.\n"))


async def on_startup(app):
    global http
    http = aiohttp.ClientSession()


async def on_cleanup(app):
    if http is not None:
        await http.close()


def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/api/mileage", mileage)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))


if __name__ == "__main__":
    main()
