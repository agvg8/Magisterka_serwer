"""
DEPRESS-SENSE — lokalny serwer testowy
====================================
Prosty serwer FastAPI + SQLite, który symuluje backend dla trzech aplikacji:
- Pacjent (wysyła dane behawioralne, odbiera info o kontakcie)
- Specjalista (loguje się, zarządza pacjentami, widzi dane)
- Opiekun (dołącza do pacjenta, inicjuje kontakt ze specjalistą)

Uruchomienie (patrz README.md):
    pip install -r requirements.txt
    uvicorn main:app --host 0.0.0.0 --port 8000
"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import socket
import sqlite3
import time
import uuid
import webbrowser
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi import Response

import auth
import push
import research_export
import trend_methods
from pydantic import BaseModel, Field

# Ścieżkę do pliku bazy można nadpisać zmienną środowiskową DEPRESS_SENSE_DB_PATH —
# przy wdrożeniu na serwerze zewnętrznym (np. Railway) wskazujemy nią ścieżkę
# na trwałym wolumenie (np. "/data/depress_sense.db"), żeby dane przeżyły restart
# kontenera. Lokalnie (bez tej zmiennej) zachowanie jest identyczne jak dotychczas.
#
# UWAGA PRZY REBRANDINGU (ChaD-Sence -> DEPRESS-SENSE): jeśli na Railway są już
# ustawione STARE zmienne (CHAD_SENCE_DB_PATH / CHAD_SENCE_PUBLIC_URL), czytamy je
# nadal jako fallback — inaczej serwer po redeployu cicho zgubiłby ścieżkę do
# trwałego wolumenu (DB_PATH wróciłby do domyślnej, czyli do pustej bazy w
# efemerycznym systemie plików kontenera = pozorna "utrata" wszystkich danych).
# Docelowo warto w Railway podmienić nazwy zmiennych na nowe (DEPRESS_SENSE_*),
# ale do tego czasu stare nazwy nadal działają.
DB_PATH = os.environ.get("DEPRESS_SENSE_DB_PATH") or os.environ.get("CHAD_SENCE_DB_PATH", "depress_sense.db")
_db_dir = os.path.dirname(DB_PATH)
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)

# Gdy serwer działa na zewnętrznym hoście (nie w lokalnej sieci WiFi), adres IP
# wykryty lokalnie nie ma sensu pokazywać w banerze — trzeba podać prawdziwy,
# publiczny adres (np. https://depresssense-production.up.railway.app) tą zmienną.
# Jej obecność jest też sygnałem "jesteśmy w chmurze", więc przy okazji wyłącza
# próbę otwarcia przeglądarki przy starcie (i tak by się nie udała bez GUI).
PUBLIC_URL = os.environ.get("DEPRESS_SENSE_PUBLIC_URL") or os.environ.get("CHAD_SENCE_PUBLIC_URL")

app = FastAPI(title="DEPRESS-SENSE Local Server", docs_url=None, redoc_url=None, openapi_url=None)  # bez publicznego opisu API
app.middleware("http")(auth.auth_middleware)  # Faza 12: kto pyta i czy wolno mu to zobaczyć

# Bufor logów żądań trzymany tylko w pamięci (nie w bazie) — to podgląd na żywo,
# nie trwały log. Po restarcie serwera zawartość się czyści, co jest tu w porządku.
LOG_BUFFER = deque(maxlen=300)

# Co ile sekund przeliczamy statystyki pacjentów w tle, niezależnie od tego, czy
# ktoś akurat patrzy na panel specjalisty (patrz sekcja "STATYSTYKI" niżej).
BACKGROUND_STATS_INTERVAL_SECONDS = 300  # 5 minut


# ---------------------------------------------------------------------------
# Baza danych (SQLite, plik lokalny — zero konfiguracji)
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Bezpieczeństwo: hasła, logowanie administratora, ograniczenie prób logowania
# ---------------------------------------------------------------------------

_PBKDF2_ITERATIONS = 200_000
_PASSWORD_PREFIX = "pbkdf2_sha256$"
MIN_PASSWORD_LENGTH = 8


def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 z losową solą (sama biblioteka standardowa — bez nowej
    zależności w requirements.txt). Format: pbkdf2_sha256$iteracje$sól$hash."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"{_PASSWORD_PREFIX}{_PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(stored: str, password: str) -> bool:
    """Porównuje hasło z zapisanym hashem. Wiersze sprzed wprowadzenia hashowania
    (hasło jawnym tekstem, bez prefiksu) też są akceptowane — i przy pierwszym
    udanym logowaniu zostają automatycznie przepisane na hash (patrz specialist_login),
    więc istniejące konta na Railway nie przestają działać po aktualizacji."""
    if stored.startswith(_PASSWORD_PREFIX):
        try:
            _, iters, salt_hex, hash_hex = stored.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        except Exception:
            return False
        return hmac.compare_digest(dk.hex(), hash_hex)
    return hmac.compare_digest(stored.encode("utf-8"), password.encode("utf-8"))


def is_hashed(stored: str) -> bool:
    return stored.startswith(_PASSWORD_PREFIX)


# Logowanie administratora (panel /admin, /dashboard i endpointy administracyjne):
# HTTP Basic, login z DEPRESS_SENSE_ADMIN_USER (domyślnie "admin"), hasło z
# DEPRESS_SENSE_ADMIN_PASSWORD. Bez tej zmiennej: lokalnie (brak PUBLIC_URL) panel
# działa otwarcie jak dotąd; na serwerze zewnętrznym jest ZABLOKOWANY, dopóki
# hasło nie zostanie ustawione — lepiej zablokować panel niż zostawić go otwartego
# dla każdego, kto zna adres serwera.
ADMIN_USER = os.environ.get("DEPRESS_SENSE_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("DEPRESS_SENSE_ADMIN_PASSWORD")
# Sesja administratora: formularz logowania + ciasteczko SESYJNE (znika po zamknięciu
# przeglądarki, nie jest "zapamiętywane" jak HTTP Basic), wygasa po 15 min bezczynności,
# jest unieważniane przyciskiem "Wyloguj". Hasło trzeba więc podać za każdym razem.
ADMIN_COOKIE = "ds_admin"
ADMIN_IDLE_SECONDS = 15 * 60
_ADMIN_SESSIONS: dict = {}  # token -> ostatnia aktywność (time.time())


def _is_local_direct_request(request: Request) -> bool:
    """True tylko dla żądania prosto z tego samego komputera (loopback), BEZ pośrednika.
    Na Railway ruch przychodzi przez proxy (adres klienta ≠ loopback, są nagłówki
    X-Forwarded-*), więc tam to nigdy nie jest prawdą."""
    host = request.client.host if request.client else ""
    proxied = "x-forwarded-for" in request.headers or "x-forwarded-proto" in request.headers
    return host in ("127.0.0.1", "::1", "localhost") and not proxied


def _admin_session_valid(request: Request) -> bool:
    token = request.cookies.get(ADMIN_COOKIE)
    last = _ADMIN_SESSIONS.get(token) if token else None
    if last is None:
        return False
    now = time.time()
    if now - last > ADMIN_IDLE_SECONDS:
        _ADMIN_SESSIONS.pop(token, None)
        return False
    _ADMIN_SESSIONS[token] = now
    return True


def require_admin(request: Request):
    if not ADMIN_PASSWORD:
        # Bez hasła panel jest otwarty WYŁĄCZNIE dla żądań z tego samego komputera
        # (lokalne uruchomienie "Run" w IDE). Każde inne jest odrzucane.
        if _is_local_direct_request(request):
            return
        raise HTTPException(
            503,
            "Panel administratora jest wyłączony: ustaw zmienną środowiskową "
            "DEPRESS_SENSE_ADMIN_PASSWORD na serwerze (Railway → Variables) i zrestartuj usługę.",
        )
    if _admin_session_valid(request):
        # Ochrona CSRF dla zmian: ciasteczko SameSite=Strict + wymagany własny nagłówek.
        if request.method not in ("GET", "HEAD") and request.headers.get("x-admin") != "1":
            raise HTTPException(403, "Brak nagłówka X-Admin")
        return
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        raise HTTPException(303, "Zaloguj się", headers={"Location": "/admin/login"})
    raise HTTPException(401, "Wymagane logowanie administratora")


# Ograniczenie prób zgadywania hasła specjalisty: po 5 nieudanych próbach w ciągu
# 5 minut dla danego loginu kolejne są odrzucane (429). Licznik w pamięci procesu —
# wystarcza na prototyp z jedną instancją serwera.
_LOGIN_FAILS: dict = {}
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SECONDS = 300


def _login_key(specialist_id: str) -> str:
    return specialist_id.strip().lower()


def _check_login_throttle(key: str):
    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILS[key] = fails
    if len(fails) >= LOGIN_MAX_FAILS:
        raise HTTPException(429, "Zbyt wiele nieudanych prób logowania. Spróbuj ponownie za kilka minut.")


def _register_login_failure(key: str):
    _LOGIN_FAILS.setdefault(key, []).append(time.time())


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS patients (
            id TEXT PRIMARY KEY,
            name TEXT,
            caregiver_slots INTEGER NOT NULL DEFAULT 0,
            specialist_id TEXT,
            last_sync TEXT,
            flag INTEGER NOT NULL DEFAULT 0,
            last_action_at TEXT,
            -- 'pending' = pacjent zarejestrował się w apce, ale żaden specjalista jeszcze
            -- go nie przypisał do siebie (kwestia podpisania zgód/umów i odpowiedzialności) —
            -- w tym stanie pacjent NIE MOŻE wysyłać danych (patrz send_behavior_data niżej).
            -- 'active' = przypisany, może korzystać z aplikacji normalnie.
            status TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS specialists (
            id TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            -- Konto założone przez panel admina (zakładka "Specjaliści") dostaje tu 1 —
            -- przy pierwszym logowaniu apka Specjalisty MUSI wymusić zmianę hasła, zanim
            -- pozwoli przejść dalej (patrz /specialists/login i /specialists/change-password).
            must_change_password INTEGER NOT NULL DEFAULT 1
        );

        -- Faza 15: ustawienia konta specjalisty (metoda liczenia % zmiany na kafelkach)
        CREATE TABLE IF NOT EXISTS specialist_settings (
            specialist_id TEXT PRIMARY KEY,
            trend_method TEXT NOT NULL DEFAULT 'own_norm',
            trend_params TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS caregivers (
            patient_id TEXT NOT NULL,
            caregiver_device_id TEXT NOT NULL,
            UNIQUE(patient_id, caregiver_device_id)
        );

        CREATE TABLE IF NOT EXISTS behavior_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            phone_activity REAL DEFAULT 0,
            app_usage REAL DEFAULT 0,
            movement REAL DEFAULT 0,
            -- Mobilność z GPS — NULL (nie 0!) oznacza "pacjent nie dał zgody na lokalizację
            -- w tym momencie", odróżnione celowo od "zmierzono 0% ruchu". Osobna kolumna od
            -- 'movement' (żyroskop), bo to dwa różne obszary z dokumentu wymagań
            -- ("Aktywność ruchowa" vs "Mobilność").
            mobility REAL,
            room_activity REAL DEFAULT 0,
            unlocks REAL DEFAULT 0,
            calls INTEGER DEFAULT 0,
            sms INTEGER DEFAULT 0,
            screen_time_minutes REAL DEFAULT 0,
            -- Faza 9: czas (minuty) w oknie synchronizacji spędzony w aplikacjach danej
            -- KATEGORII SYSTEMOWEJ Androida (ApplicationInfo.category, API 26+) — NIE
            -- identyfikujemy konkretnych aplikacji, tylko ich deklarowaną kategorię, co
            -- jest zgodne z zasadą "bez analizy treści". category_other_minutes to
            -- wszystko poza "społeczne"/"produktywność" (gry, multimedia, mapy, a przede
            -- wszystkim aplikacje, które NIE zadeklarowały żadnej kategorii — w praktyce
            -- większość, bo deklaracja jest opcjonalna po stronie twórcy aplikacji;
            -- to ograniczenie samego API Androida, patrz DataCollector.kt).
            category_social_minutes REAL DEFAULT 0,
            category_productivity_minutes REAL DEFAULT 0,
            category_other_minutes REAL DEFAULT 0,
            -- Faza 9: wzbogacenie metadanych komunikacyjnych o ŁĄCZNY CZAS TRWANIA
            -- połączeń w oknie (minuty) — wciąż metadane (długość), nie treść rozmowy.
            call_duration_minutes REAL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            direction TEXT NOT NULL,  -- 'to_patient' albo 'to_specialist'
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS devices (
            device_id TEXT PRIMARY KEY,
            role TEXT,
            model TEXT,
            mac_address TEXT,
            ip_address TEXT,
            last_endpoint TEXT,
            first_seen TEXT,
            last_seen TEXT
        );

        CREATE TABLE IF NOT EXISTS patient_stats_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            phone_activity_avg REAL,
            app_usage_avg REAL,
            movement_avg REAL,
            room_activity_avg REAL,
            unlocks_avg REAL,
            calls_avg REAL,
            sms_avg REAL,
            screen_time_minutes_avg REAL,
            mobility_avg REAL,
            category_social_minutes_avg REAL,
            category_productivity_minutes_avg REAL,
            category_other_minutes_avg REAL,
            call_duration_minutes_avg REAL,
            phone_activity_pct REAL,
            app_usage_pct REAL,
            movement_pct REAL,
            room_activity_pct REAL,
            unlocks_pct REAL,
            calls_pct REAL,
            sms_pct REAL,
            screen_time_minutes_pct REAL,
            mobility_pct REAL,
            category_social_minutes_pct REAL,
            category_productivity_minutes_pct REAL,
            category_other_minutes_pct REAL,
            call_duration_minutes_pct REAL
        );

        CREATE TABLE IF NOT EXISTS patient_circadian_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            hourly_profile TEXT NOT NULL,
            deviation_pct REAL,
            shifted INTEGER
        );

        -- Faza 3: krótka samoocena wypełniana przez pacjenta kilka razy w tygodniu
        -- (nastrój/energia/sen/anhedonia, skala 0-10, WYŻSZA wartość = lepiej —
        -- celowo jednolita skala dla wszystkich 4 pytań, patrz SelfAssessmentScreen.kt
        -- w apce Pacjenta po stronie Kotlin). To NIE jest kwestionariusz kliniczny
        -- (PHQ-9/MADRS to osobne, przyszłe fazy) — to szybki, nieformalny check-in.
        CREATE TABLE IF NOT EXISTS self_assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            mood INTEGER NOT NULL,
            energy INTEGER NOT NULL,
            sleep_quality INTEGER NOT NULL,
            anhedonia INTEGER NOT NULL
        );

        -- Faza 4: PHQ-9, kwestionariusz przesiewowy nasilenia objawów depresyjnych,
        -- wypełniany RAZ W TYGODNIU. 9 pytań, każde skalowane 0-3 (0=wcale,
        -- 3=niemal każdego dnia) — standardowa skala PHQ-9, NIE jest to to samo co
        -- samoocena (self_assessments, Faza 3), która jest nieformalnym check-inem.
        -- item9 dotyczy myśli o śmierci/samouszkodzeniu — jego wynik > 0 uruchamia
        -- MODUŁ BEZPIECZEŃSTWA (Faza 5, patrz 06_PROCEDURA_BEZPIECZENSTWA.docx):
        -- (1) komunikat bezpieczeństwa w apce, (2) numer 112, (3) oznaczenie wyniku
        -- do weryfikacji przez upoważnionego lekarza (safety_reviewed poniżej).
        -- Aplikacja CELOWO nie interpretuje samodzielnie stopnia ryzyka — tylko flaguje.
        CREATE TABLE IF NOT EXISTS phq9_responses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            item1 INTEGER NOT NULL,
            item2 INTEGER NOT NULL,
            item3 INTEGER NOT NULL,
            item4 INTEGER NOT NULL,
            item5 INTEGER NOT NULL,
            item6 INTEGER NOT NULL,
            item7 INTEGER NOT NULL,
            item8 INTEGER NOT NULL,
            item9 INTEGER NOT NULL,
            total_score INTEGER NOT NULL,
            severity TEXT NOT NULL,
            safety_flag INTEGER NOT NULL DEFAULT 0,
            safety_reviewed INTEGER NOT NULL DEFAULT 0,
            safety_reviewed_at TEXT,
            safety_reviewed_by TEXT
        );

        -- Faza 6: MADRS (Montgomery-Åsberg Depression Rating Scale) — ocena KLINICZNA,
        -- wprowadzana przez specjalistę/lekarza (NIE wypełniana samodzielnie przez
        -- pacjenta), w punktach T0 i ok. 4/8/12 tygodniu terapii. 10 pytań, każde
        -- skalowane 0-6 (standardowa skala MADRS). item10 dotyczy myśli samobójczych —
        -- tak jak w PHQ-9 (item9), wynik > 0 jest flagowany (safety_flag), ale TUTAJ
        -- specjalista jest już obecny w momencie wprowadzania wyniku, więc nie ma
        -- osobnego ekranu "komunikatu bezpieczeństwa" jak w apce Pacjenta — flaga
        -- służy dokumentacji/audytowi oraz przyszłym wykresom trendu (Faza 7).
        CREATE TABLE IF NOT EXISTS madrs_assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            specialist_id TEXT,
            timestamp TEXT NOT NULL,
            occasion TEXT,
            item1 INTEGER NOT NULL,
            item2 INTEGER NOT NULL,
            item3 INTEGER NOT NULL,
            item4 INTEGER NOT NULL,
            item5 INTEGER NOT NULL,
            item6 INTEGER NOT NULL,
            item7 INTEGER NOT NULL,
            item8 INTEGER NOT NULL,
            item9 INTEGER NOT NULL,
            item10 INTEGER NOT NULL,
            total_score INTEGER NOT NULL,
            severity TEXT NOT NULL,
            safety_flag INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    # Domyślne konto specjalisty do testów, żeby nie trzeba było nic rejestrować ręcznie —
    # must_change_password=0, bo to konto deweloperskie, a nie realne konto badacza.
    # Na serwerze zewnętrznym (PUBLIC_URL) konto z publicznie znanym hasłem NIE jest już
    # tworzone domyślnie — chyba że jawnie ustawiono DEPRESS_SENSE_SEED_TEST_ACCOUNT=1.
    if not (PUBLIC_URL or os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID")) \
            or os.environ.get("DEPRESS_SENSE_SEED_TEST_ACCOUNT") == "1":
        cur.execute(
            "INSERT OR IGNORE INTO specialists (id, password, must_change_password) VALUES (?, ?, 0)",
            ("spec001", hash_password("test1234")),
        )
    conn.commit()
    conn.close()
    _migrate_existing_columns()


def _migrate_existing_columns():
    """CREATE TABLE IF NOT EXISTS nie dodaje nowych kolumn do tabel, które już
    istnieją (np. baza utworzona przed dodaniem tej funkcji — zwłaszcza na
    serwerze wdrożonym na trwałym wolumenie, gdzie plik bazy przeżywa redeploy).
    Dlatego sprawdzamy brakujące kolumny ręcznie i dopisujemy je przez ALTER TABLE,
    zamiast kasować/odtwarzać tabelę — to jest właśnie ta "architektura append-only":
    nawet aktualizacja kodu serwera nie rusza już zapisanych danych."""
    conn = get_db()
    migrations = {
        "specialists": [("must_change_password", "INTEGER NOT NULL DEFAULT 1")],
        "behavior_data": [
            ("screen_time_minutes", "REAL DEFAULT 0"),
            ("mobility", "REAL"),
            ("category_social_minutes", "REAL DEFAULT 0"),
            ("category_productivity_minutes", "REAL DEFAULT 0"),
            ("category_other_minutes", "REAL DEFAULT 0"),
            ("call_duration_minutes", "REAL DEFAULT 0"),
            # Faza 13: długość okna pomiarowego (s), SMS-y odebrane osobno od wysłanych oraz
            # jakość/diagnostyka zbierania (JSON: co było dostępne na telefonie w tym oknie).
            ("window_seconds", "REAL"),
            ("sms_received", "REAL"),
            ("diag", "TEXT"),
            # Faza 14: rozmowy wg typu, 5 kategorii aplikacji, wariant apki (z/bez pomiaru ruchu)
            ("calls_in", "REAL"),
            ("calls_in_minutes", "REAL"),
            ("calls_out", "REAL"),
            ("calls_out_minutes", "REAL"),
            ("calls_missed", "REAL"),
            ("calls_rejected", "REAL"),
            ("category_shopping_minutes", "REAL"),
            ("category_system_minutes", "REAL"),
            ("app_variant", "TEXT"),
            # Faza 16: identyfikator okna (idempotencja), wersja apki, czujniki ruchu i dodatkowe kategorie
            ("window_id", "TEXT"), ("app_version", "TEXT"),
            ("steps", "REAL"),
            ("act_still_min", "REAL"),
            ("act_walking_min", "REAL"),
            ("act_running_min", "REAL"),
            ("act_vehicle_min", "REAL"),
            ("pressure_hpa", "REAL"),
            ("pressure_delta_hpa", "REAL"),
            ("accel_activity", "REAL"),
            ("category_messaging_minutes", "REAL"),
            ("category_entertainment_minutes", "REAL"),
            ("category_games_minutes", "REAL"),
            ("category_finance_minutes", "REAL"),
            ("category_health_minutes", "REAL"),
            ("category_navigation_minutes", "REAL"),
            ("category_browser_minutes", "REAL"),
            ("category_learning_minutes", "REAL"),
        ],
        "patients": [("last_action_at", "TEXT"), ("status", "TEXT NOT NULL DEFAULT 'pending'"),
                     ("app_version", "TEXT"), ("last_heartbeat", "TEXT")],
        # Faza 14: wersja skali ankiety (1 = stara skala 0-10 z błędem zaokrągleń, 2 = przyciski 1-10)
        "self_assessments": [("scale_version", "INTEGER NOT NULL DEFAULT 1")],
        "patient_stats_snapshots": [
            ("screen_time_minutes_avg", "REAL"),
            ("screen_time_minutes_pct", "REAL"),
            ("mobility_avg", "REAL"),
            ("mobility_pct", "REAL"),
            ("category_social_minutes_avg", "REAL"),
            ("category_social_minutes_pct", "REAL"),
            ("category_productivity_minutes_avg", "REAL"),
            ("category_productivity_minutes_pct", "REAL"),
            ("category_other_minutes_avg", "REAL"),
            ("category_other_minutes_pct", "REAL"),
            ("call_duration_minutes_avg", "REAL"),
            ("call_duration_minutes_pct", "REAL"),
            ("stats_json", "TEXT"),  # Faza 14: migawka jako JSON
        ],
    }
    for table, columns in migrations.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_type in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
    conn.execute("""CREATE TABLE IF NOT EXISTS patient_heartbeats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id TEXT NOT NULL, ts TEXT NOT NULL,
        app_version TEXT, info TEXT)""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_behavior_window_id ON behavior_data(patient_id, window_id) WHERE window_id IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_behavior_patient_ts ON behavior_data(patient_id, timestamp)")
    conn.commit()
    # Pacjenci sprzed tej zmiany: ci, których specjalista już przypisał (specialist_id
    # ustawione), traktujemy jako 'active' z mocy wstecznej — to nie są nowi, nieprzypisani
    # uczestnicy, więc nie ma sensu nagle blokować im wysyłania danych.
    conn.execute(
        "UPDATE patients SET status = 'active' WHERE specialist_id IS NOT NULL AND status = 'pending'"
    )
    conn.commit()
    conn.close()


init_db()
push.init(get_db)
auth.init(get_db)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Adres IP komputera w sieci lokalnej — pokazywany na górze strony logów,
# żeby nie trzeba było go szukać ręcznie przez ipconfig/ifconfig.
# ---------------------------------------------------------------------------

_cached_local_ip: Optional[str] = None


def get_local_ip() -> str:
    """Nie wysyła żadnych danych — otwarcie gniazda UDP do 8.8.8.8 tylko zmusza
    system operacyjny do wybrania, którym interfejsem sieciowym by wysłał pakiet,
    co ujawnia lokalny adres IP tego interfejsu. Działa nawet bez internetu."""
    global _cached_local_ip
    if _cached_local_ip:
        return _cached_local_ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        _cached_local_ip = s.getsockname()[0]
    except Exception:
        _cached_local_ip = "127.0.0.1"
    finally:
        s.close()
    return _cached_local_ip


# ---------------------------------------------------------------------------
# Śledzenie podpiętych urządzeń (dashboard w czasie rzeczywistym)
# ---------------------------------------------------------------------------
#
# Każda z 3 apek dokłada do swoich zapytań nagłówki:
#   X-Device-Id    - stały identyfikator instalacji (UUID wygenerowany lokalnie)
#   X-Device-Role  - "pacjent" / "specjalista" / "opiekun"
#   X-Device-Model - model telefonu (Build.MODEL), tylko do czytelności na liście
#   X-Device-Mac   - best-effort, PRAWIE ZAWSZE "niedostępny" (patrz niżej)
#
# WAŻNE o adresie MAC: od Androida 6.0 system celowo zwraca stałą, fałszywą
# wartość "02:00:00:00:00:00" zamiast prawdziwego MAC WiFi (ochrona prywatności),
# a od Androida 10 karta sieciowa dodatkowo losuje inny MAC dla każdej sieci.
# Żadna zwykła aplikacja (bez roota) nie ma sposobu, żeby to obejść — to nie jest
# błąd w tym kodzie, tylko świadome ograniczenie systemu Android. Dlatego jako
# realny identyfikator urządzenia w sieci używamy adresu IP (widzianego bezpośrednio
# przez serwer z połączenia TCP — to jest zawsze prawdziwe) oraz Device ID.

def mask_ip(ip: str) -> str:
    """Pseudonimizacja adresu IP w logach/urządzeniach: IPv4 → ostatni oktet zamazany
    (192.168.1.x), IPv6 → tylko pierwsze 3 grupy. Do diagnostyki sieci wystarcza, a pełny
    adres nie jest przechowywany."""
    if not ip or ip == "?":
        return ip
    if ":" in ip and not ip.replace(".", "").isdigit():
        parts = ip.split(":")
        return ":".join(parts[:3]) + "::x"
    parts = ip.split(".")
    return ".".join(parts[:3] + ["x"]) if len(parts) == 4 else ip


_PATIENT_PATH_RE = __import__("re").compile(r"(/patients/)([^/]+)")


def mask_path(path: str) -> str:
    """W logach ścieżki typu /patients/<UUID>/data skracamy do /patients/<6 znaków>…/data."""
    return _PATIENT_PATH_RE.sub(lambda m: m.group(1) + (m.group(2)[:6] + "…" if len(m.group(2)) > 6 else m.group(2)), path)


def track_device(request: Request):
    device_id = request.headers.get("X-Device-Id")
    if not device_id:
        return  # zwykłe zapytanie bez nagłówków (np. przeglądarka na /dashboard) — nic do zapisania

    role = request.headers.get("X-Device-Role", "?")
    model = request.headers.get("X-Device-Model", "?")
    mac = request.headers.get("X-Device-Mac") or "niedostępny (ograniczenie systemu Android)"
    ip = mask_ip(request.client.host if request.client else "?")
    ts = now_iso()

    conn = get_db()
    conn.execute(
        """INSERT INTO devices (device_id, role, model, mac_address, ip_address, last_endpoint, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(device_id) DO UPDATE SET
               role = excluded.role,
               model = excluded.model,
               mac_address = excluded.mac_address,
               ip_address = excluded.ip_address,
               last_endpoint = excluded.last_endpoint,
               last_seen = excluded.last_seen""",
        (device_id, role, model, mac, ip, f"{request.method} {mask_path(request.url.path)}", ts, ts),
    )
    conn.commit()
    conn.close()


@app.middleware("http")
async def device_tracking_middleware(request: Request, call_next):
    try:
        track_device(request)
    except Exception:
        pass  # śledzenie urządzeń nigdy nie może wywrócić prawdziwego zapytania
    return await call_next(request)


@app.middleware("http")
async def access_log_middleware(request: Request, call_next):
    """Zapisuje KAŻDE zapytanie do bufora w pamięci — to jest właśnie "strona z logami":
    prosty, czytelny dziennik tego, co dzieje się na serwerze w czasie rzeczywistym,
    bez potrzeby zaglądania w surowy output terminala."""
    start = time.perf_counter()
    status_code: Optional[int] = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration_ms = int((time.perf_counter() - start) * 1000)
        LOG_BUFFER.appendleft({
            "time": now_iso(),
            "method": request.method,
            "path": mask_path(request.url.path),
            "status": status_code,
            "ip": mask_ip(request.client.host if request.client else "?"),
            "duration_ms": duration_ms,
        })


# ---------------------------------------------------------------------------
# Modele (Pydantic) — muszą odpowiadać data class w Kotlinie
# ---------------------------------------------------------------------------

class RegisterPatientRequest(BaseModel):
    patient_id: str


class BehaviorDataRequest(BaseModel):
    """Jedno okno pomiarowe (ok. 15 min) z telefonu pacjenta.

    Faza 13: KAŻDA metryka może być None = "nie dało się zmierzyć" (brak uprawnienia, brak
    czujnika, serwis nie działał). None to co innego niż 0 ("zmierzono: nic się nie działo") —
    wcześniej oba przypadki zapisywały się jako 0 i nie dało się ich odróżnić.
    Procenty (phone_activity, app_usage, movement, mobility, room_activity) = udział okna 0-100.
    Minuty i liczniki (screen_time_minutes, category_*, call_duration_minutes, unlocks, calls,
    sms, sms_received) = wartości ADDYTYWNE dla tego okna — serwer sumuje je w dobie."""
    phone_activity: Optional[float] = Field(default=None, ge=0, le=100)
    app_usage: Optional[float] = Field(default=None, ge=0, le=100)
    movement: Optional[float] = Field(default=None, ge=0, le=100)
    mobility: Optional[float] = Field(default=None, ge=0, le=100)
    room_activity: Optional[float] = Field(default=None, ge=0, le=100)
    unlocks: Optional[float] = Field(default=None, ge=0, le=100000)
    calls: Optional[int] = Field(default=None, ge=0, le=100000)
    # sms = SMS WYSŁANE przez pacjenta w oknie; sms_received = odebrane.
    sms: Optional[int] = Field(default=None, ge=0, le=100000)
    sms_received: Optional[int] = Field(default=None, ge=0, le=100000)
    screen_time_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_social_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_productivity_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_other_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    call_duration_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    # Faza 14: rozmowy wg typu. Czas dotyczy tylko rozmów odebranych/wykonanych (nieodebrane i
    # odrzucone nie mają czasu). calls = suma wszystkich czterech liczników, call_duration_minutes
    # = czas przychodzących + wychodzących.
    calls_in: Optional[int] = Field(default=None, ge=0, le=100000)
    calls_in_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    calls_out: Optional[int] = Field(default=None, ge=0, le=100000)
    calls_out_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    calls_missed: Optional[int] = Field(default=None, ge=0, le=100000)
    calls_rejected: Optional[int] = Field(default=None, ge=0, le=100000)
    # Faza 14: 5 kategorii aplikacji (społeczności, zakupy, system, produktywność, inne).
    category_shopping_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_system_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    # Faza 16: idempotencja (to samo okno wysłane dwa razy = jeden zapis), wersja apki, czujniki ruchu.
    window_id: Optional[str] = Field(default=None, max_length=64)
    app_version: Optional[str] = Field(default=None, max_length=24)
    steps: Optional[float] = Field(default=None, ge=0, le=100000)
    act_still_min: Optional[float] = Field(default=None, ge=0, le=100000)
    act_walking_min: Optional[float] = Field(default=None, ge=0, le=100000)
    act_running_min: Optional[float] = Field(default=None, ge=0, le=100000)
    act_vehicle_min: Optional[float] = Field(default=None, ge=0, le=100000)
    pressure_hpa: Optional[float] = Field(default=None, ge=300, le=1100)
    pressure_delta_hpa: Optional[float] = Field(default=None, ge=0, le=200)
    accel_activity: Optional[float] = Field(default=None, ge=0, le=100)
    category_messaging_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_entertainment_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_games_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_finance_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_health_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_navigation_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_browser_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    category_learning_minutes: Optional[float] = Field(default=None, ge=0, le=100000)
    # Wariant apki: "motion" (żyroskop + GPS) albo "basic" (bez pomiaru ruchu) — do porównania w badaniu.
    app_variant: Optional[str] = Field(default=None, max_length=16)
    # Długość okna w sekundach (potrzebna do ważenia średnich i kontroli jakości).
    window_seconds: Optional[float] = Field(default=None, ge=0, le=7 * 86400)
    # Diagnostyka zbierania (krótki JSON, tylko flagi techniczne — bez treści i nazw aplikacji).
    diag: Optional[str] = Field(default=None, max_length=1000)
    # Koniec okna wg zegara telefonu (ISO-8601). Używany tylko przy dosyłaniu zaległych okien
    # po braku sieci; serwer przyjmuje go, jeśli mieści się w przedziale [teraz-7 dni, teraz+5 min].
    observed_at: Optional[str] = Field(default=None, max_length=40)


class SelfAssessmentRequest(BaseModel):
    # Skala 0-10, WYŻSZA wartość = lepiej, jednolicie dla wszystkich 4 pytań
    # (celowo, żeby UI w apce Pacjenta nie musiał tłumaczyć różnych kierunków skali —
    # patrz komentarz przy SelfAssessmentScreen.kt). To NIE jest PHQ-9/MADRS.
    mood: int = Field(ge=0, le=10)
    energy: int = Field(ge=0, le=10)
    sleep_quality: int = Field(ge=0, le=10)
    anhedonia: int = Field(ge=0, le=10)
    # Faza 14: 2 = nowa skala 1-10 (przyciski). Brak pola = stara apka (skala 0-10 z błędem zaokrągleń).
    scale: Optional[int] = Field(default=None, ge=1, le=2)


class Phq9Request(BaseModel):
    # Standardowa skala PHQ-9: każde pytanie 0-3 (0=wcale, 1=kilka dni,
    # 2=więcej niż połowa dni, 3=niemal każdego dnia). item9 = myśli o śmierci/
    # samouszkodzeniu — patrz komentarz przy tabeli phq9_responses w init_db().
    item1: int = Field(ge=0, le=3)
    item2: int = Field(ge=0, le=3)
    item3: int = Field(ge=0, le=3)
    item4: int = Field(ge=0, le=3)
    item5: int = Field(ge=0, le=3)
    item6: int = Field(ge=0, le=3)
    item7: int = Field(ge=0, le=3)
    item8: int = Field(ge=0, le=3)
    item9: int = Field(ge=0, le=3)


class MadrsRequest(BaseModel):
    # Standardowa skala MADRS: 10 pytań, każde 0-6 (patrz komentarz przy tabeli
    # madrs_assessments w init_db()). item10 = myśli samobójcze.
    item1: int = Field(ge=0, le=6)
    item2: int = Field(ge=0, le=6)
    item3: int = Field(ge=0, le=6)
    item4: int = Field(ge=0, le=6)
    item5: int = Field(ge=0, le=6)
    item6: int = Field(ge=0, le=6)
    item7: int = Field(ge=0, le=6)
    item8: int = Field(ge=0, le=6)
    item9: int = Field(ge=0, le=6)
    item10: int = Field(ge=0, le=6)
    # Etykieta punktu pomiaru wg protokołu (np. "T0", "Tydzień 4") — dowolny tekst,
    # wpisywany przez specjalistę; serwer niczego z niej nie wylicza automatycznie.
    occasion: Optional[str] = None
    specialist_id: Optional[str] = None


class LoginRequest(BaseModel):
    specialist_id: str
    password: str


class RegisterSpecialistRequest(BaseModel):
    specialist_id: str
    password: str


class ChangePasswordRequest(BaseModel):
    specialist_id: str
    old_password: str
    new_password: str


class AddPatientRequest(BaseModel):
    patient_id: str


class UpdatePatientRequest(BaseModel):
    name: Optional[str] = None
    caregiver_slots: Optional[int] = None


class CaregiverAddRequest(BaseModel):
    patient_id: str
    caregiver_device_id: str


# ---------------------------------------------------------------------------
# PACJENT
# ---------------------------------------------------------------------------

@app.post("/patients/register")
def register_patient(req: RegisterPatientRequest, request: Request):
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.subject != req.patient_id:
        raise HTTPException(403, "ID pacjenta nie zgadza się z urządzeniem")
    conn = get_db()
    conn.execute(
        "INSERT OR IGNORE INTO patients (id, name, last_sync) VALUES (?, ?, ?)",
        (req.patient_id, f"Pacjent {req.patient_id[:6]}", now_iso()),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "patient_id": req.patient_id}


def _observed_or_now(observed_at: Optional[str]) -> str:
    """Czas zapisu okna: zegar telefonu (gdy sensowny), inaczej czas serwera."""
    if observed_at:
        try:
            t = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if now - timedelta(days=7) <= t <= now + timedelta(minutes=5):
                return t.astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            pass
    return now_iso()


@app.post("/patients/{patient_id}/data")
def send_behavior_data(patient_id: str, data: BehaviorDataRequest):
    conn = get_db()
    row = conn.execute("SELECT id, status FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent — najpierw wywołaj /patients/register")
    if row["status"] != "active":
        conn.close()
        raise HTTPException(
            403,
            "Pacjent nie został jeszcze przypisany do specjalisty — dane nie są jeszcze zbierane.",
        )
    # Czas ekranu nie może przekraczać długości okna (ochrona przed błędnym licznikiem w telefonie).
    if data.window_seconds and data.screen_time_minutes is not None:
        cap = data.window_seconds / 60.0
        if data.screen_time_minutes > cap * 1.02:
            data.screen_time_minutes = cap
            if data.phone_activity is not None:
                data.phone_activity = min(data.phone_activity, 100.0)
    extra_cols = ['window_id', 'app_version', 'steps', 'act_still_min', 'act_walking_min', 'act_running_min', 'act_vehicle_min', 'pressure_hpa', 'pressure_delta_hpa', 'accel_activity', 'category_messaging_minutes', 'category_entertainment_minutes', 'category_games_minutes', 'category_finance_minutes', 'category_health_minutes', 'category_navigation_minutes', 'category_browser_minutes', 'category_learning_minutes']
    cols_sql = ", ".join(["patient_id", "timestamp", "phone_activity", "app_usage", "movement", "mobility", "room_activity",
        "unlocks", "calls", "sms", "screen_time_minutes", "category_social_minutes", "category_productivity_minutes",
        "category_other_minutes", "call_duration_minutes", "window_seconds", "sms_received", "diag",
        "calls_in", "calls_in_minutes", "calls_out", "calls_out_minutes", "calls_missed", "calls_rejected",
        "category_shopping_minutes", "category_system_minutes", "app_variant"] + extra_cols)
    values = [patient_id, _observed_or_now(data.observed_at), data.phone_activity, data.app_usage,
        data.movement, data.mobility, data.room_activity, data.unlocks, data.calls, data.sms,
        data.screen_time_minutes, data.category_social_minutes, data.category_productivity_minutes,
        data.category_other_minutes, data.call_duration_minutes, data.window_seconds, data.sms_received, data.diag,
        data.calls_in, data.calls_in_minutes, data.calls_out, data.calls_out_minutes, data.calls_missed,
        data.calls_rejected, data.category_shopping_minutes, data.category_system_minutes, data.app_variant] + \
        [getattr(data, c) for c in extra_cols]
    cur = conn.execute(
        f"INSERT OR IGNORE INTO behavior_data ({cols_sql}) VALUES ({', '.join('?' for _ in values)})", values)
    duplicate = cur.rowcount == 0
    conn.execute("UPDATE patients SET last_sync = ? WHERE id = ?", (now_iso(), patient_id))
    if data.app_version:
        conn.execute("UPDATE patients SET app_version = ? WHERE id = ?", (data.app_version, patient_id))
    conn.commit()
    conn.close()
    return {"status": "duplicate" if duplicate else "ok"}


class HeartbeatRequest(BaseModel):
    app_version: Optional[str] = Field(default=None, max_length=24)
    # krótki JSON z flagami technicznymi (uprawnienia, optymalizacja baterii, rozmiar kolejki) — bez treści
    info: Optional[str] = Field(default=None, max_length=600)


@app.post("/patients/{patient_id}/heartbeat")
def patient_heartbeat(patient_id: str, req: HeartbeatRequest):
    """Sygnał "żyję" z telefonu (nawet gdy brak nowych danych): pozwala odróżnić wyłączony telefon od zabitej usługi."""
    conn = get_db()
    if not conn.execute("SELECT 1 FROM patients WHERE id = ?", (patient_id,)).fetchone():
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    ts = now_iso()
    conn.execute("INSERT INTO patient_heartbeats (patient_id, ts, app_version, info) VALUES (?, ?, ?, ?)",
                 (patient_id, ts, req.app_version, req.info))
    conn.execute("UPDATE patients SET last_heartbeat = ?, app_version = COALESCE(?, app_version) WHERE id = ?",
                 (ts, req.app_version, patient_id))
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/patients/{patient_id}/status")
def patient_status(patient_id: str):
    """Pacjent odpytuje: czy specjalista zainicjował kontakt (do pokazania powiadomienia)
    oraz czy konto jest już aktywne (account_status) — dopóki 'pending', apka Pacjenta
    nie uruchamia zbierania/wysyłania danych (patrz procedura przypisania pacjenta)."""
    conn = get_db()
    row = conn.execute(
        "SELECT id, created_at FROM messages WHERE patient_id = ? AND direction = 'to_patient' AND status = 'pending' ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    patient = conn.execute("SELECT last_sync, status FROM patients WHERE id = ?", (patient_id,)).fetchone()
    # "Dzisiaj" liczone jako doba UTC (prosty, jednoznaczny podział na serwerze) —
    # wystarczające dla "czy pokazać dziś przypomnienie o samoocenie", nie wymaga
    # znajomości strefy czasowej pacjenta.
    today_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00")
    done_today_row = conn.execute(
        "SELECT 1 FROM self_assessments WHERE patient_id = ? AND timestamp >= ? LIMIT 1",
        (patient_id, today_start),
    ).fetchone()
    conn.close()
    if not patient:
        raise HTTPException(404, "Nieznany pacjent")
    phq9 = phq9_summary(patient_id)
    result = {
        "account_status": patient["status"],
        "self_assessment_done_today": done_today_row is not None,
        "phq9_due": phq9["phq9_due"],
    }
    if row:
        result.update({"pending_contact": True, "message_id": row["id"], "created_at": row["created_at"]})
    else:
        result["pending_contact"] = False
    return result


@app.post("/patients/{patient_id}/status/{message_id}/ack")
def ack_message(patient_id: str, message_id: int):
    """Pacjent potwierdza odebranie powiadomienia (żeby nie pokazywać go w kółko)."""
    conn = get_db()
    conn.execute("UPDATE messages SET status = 'seen' WHERE id = ? AND patient_id = ?", (message_id, patient_id))
    conn.commit()
    conn.close()
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# FAZA 3 — SAMOOCENA KRÓTKA (nastrój/energia/sen/anhedonia, 0-10, kilka razy w tygodniu)
# ---------------------------------------------------------------------------
#
# To NIE jest kwestionariusz kliniczny — PHQ-9 i MADRS to osobne, przyszłe fazy
# (Faza 4 i Faza 6), z OSOBNYMI tabelami/endpointami. Samoocena jest celowo prosta:
# 4 liczby 0-10 raz (lub kilka razy) dziennie, bez żadnej automatycznej interpretacji
# klinicznej tutaj — surowe wartości trafiają do panelu specjalisty jako trend.

def self_assessment_summary(patient_id: str) -> dict:
    """Najnowszy wpis samooceny + liczba DNI z co najmniej jednym wpisem w ostatnich
    7 dniach (prosty wskaźnik regularności wypełniania, nie wymagamy codziennie —
    dokument wymagań mówi 'kilka razy w tygodniu', nie 'codziennie')."""
    conn = get_db()
    latest = conn.execute(
        "SELECT timestamp, mood, energy, sleep_quality, anhedonia FROM self_assessments "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT timestamp FROM self_assessments WHERE patient_id = ? AND timestamp >= ?",
        (patient_id, cutoff),
    ).fetchall()
    conn.close()
    distinct_days = {r["timestamp"][:10] for r in rows}  # "YYYY-MM-DD" z ISO timestampu (UTC)
    result = {"self_assessment_count_7d": len(distinct_days)}
    if latest:
        result["self_assessment"] = {
            "timestamp": latest["timestamp"],
            "mood": latest["mood"],
            "energy": latest["energy"],
            "sleep_quality": latest["sleep_quality"],
            "anhedonia": latest["anhedonia"],
        }
    else:
        result["self_assessment"] = None
    return result


@app.post("/patients/{patient_id}/self-assessment")
def submit_self_assessment(patient_id: str, req: SelfAssessmentRequest):
    conn = get_db()
    row = conn.execute("SELECT id, status FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent — najpierw wywołaj /patients/register")
    if row["status"] != "active":
        conn.close()
        raise HTTPException(
            403,
            "Pacjent nie został jeszcze przypisany do specjalisty — dane nie są jeszcze zbierane.",
        )
    scale_version = 2 if req.scale == 2 else 1
    if scale_version == 2 and min(req.mood, req.energy, req.sleep_quality, req.anhedonia) < 1:
        conn.close()
        raise HTTPException(422, "Skala 2 to 1-10: wartość 0 jest niedozwolona.")
    conn.execute(
        """INSERT INTO self_assessments (patient_id, timestamp, mood, energy, sleep_quality, anhedonia, scale_version)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (patient_id, now_iso(), req.mood, req.energy, req.sleep_quality, req.anhedonia, scale_version),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/patients/{patient_id}/self-assessments")
def list_self_assessments(patient_id: str, limit: int = 30):
    """Historia samooceny (od najnowszej) — do przyszłych wykresów trendu
    (Faza 7, panel badacza) i ewentualnego widoku historii w apce Pacjenta."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    rows = conn.execute(
        "SELECT timestamp, mood, energy, sleep_quality, anhedonia FROM self_assessments "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT ?",
        (patient_id, max(1, min(limit, 365))),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# FAZA 4 — PHQ-9 (raz w tygodniu) + rdzeń MODUŁU BEZPIECZEŃSTWA (Faza 5)
# ---------------------------------------------------------------------------
#
# item9 (myśli o śmierci/samouszkodzeniu) > 0 uruchamia procedurę z
# 06_PROCEDURA_BEZPIECZENSTWA_DEPRESS-SENSE.docx: (1) komunikat bezpieczeństwa
# w apce Pacjenta zaraz po wysłaniu, (2) numer 112, (3) oznaczenie wyniku jako
# wymagającego weryfikacji przez upoważnionego lekarza — stąd safety_flag/
# safety_reviewed poniżej. Serwer NIE interpretuje samodzielnie stopnia ryzyka
# (zgodnie z procedurą, pkt 4: "Aplikacja nie interpretuje samodzielnie stopnia
# ryzyka i nie zmienia leczenia") — tylko flaguje i udostępnia specjaliście.

PHQ9_SEVERITY_BANDS = [
    (4, "minimalne"),
    (9, "łagodne"),
    (14, "umiarkowane"),
    (19, "umiarkowanie ciężkie"),
    (27, "ciężkie"),
]


def phq9_severity(total_score: int) -> str:
    for max_score, label in PHQ9_SEVERITY_BANDS:
        if total_score <= max_score:
            return label
    return "ciężkie"


@app.post("/patients/{patient_id}/phq9")
def submit_phq9(patient_id: str, req: Phq9Request):
    conn = get_db()
    row = conn.execute("SELECT id, status FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent — najpierw wywołaj /patients/register")
    if row["status"] != "active":
        conn.close()
        raise HTTPException(
            403,
            "Pacjent nie został jeszcze przypisany do specjalisty — dane nie są jeszcze zbierane.",
        )
    items = [req.item1, req.item2, req.item3, req.item4, req.item5, req.item6, req.item7, req.item8, req.item9]
    total_score = sum(items)
    severity = phq9_severity(total_score)
    safety_flag = req.item9 > 0
    ts = now_iso()
    cur = conn.execute(
        """INSERT INTO phq9_responses
           (patient_id, timestamp, item1, item2, item3, item4, item5, item6, item7, item8, item9,
            total_score, severity, safety_flag, safety_reviewed)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
        (patient_id, ts, *items, total_score, severity, int(safety_flag)),
    )
    entry_id = cur.lastrowid
    spec_row = conn.execute("SELECT specialist_id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    conn.commit()
    conn.close()
    if safety_flag:
        # NATYCHMIASTOWY push (apka nie musi być otwarta): specjalista + opiekunowie pacjenta.
        # W wiadomości tylko typ i identyfikatory — bez wyniku i bez nazwy pacjenta.
        if spec_row and spec_row["specialist_id"]:
            push.notify("specjalista", spec_row["specialist_id"],
                        {"type": "safety", "patient_id": patient_id, "entry_id": entry_id},
                        dedupe_key=f"safety:{entry_id}")
        push.notify("opiekun", patient_id, {"type": "safety_escalation", "patient_id": patient_id},
                    dedupe_key=f"safety-cg:{entry_id}")
    # safety_flag w odpowiedzi steruje tym, czy apka Pacjenta natychmiast pokaże
    # komunikat bezpieczeństwa + numer 112 (patrz SafetyMessageScreen.kt) — bez
    # czekania na żadną interpretację serwera, zgodnie z procedurą bezpieczeństwa.
    return {
        "status": "ok",
        "timestamp": ts,
        "total_score": total_score,
        "severity": severity,
        "safety_flag": safety_flag,
    }


@app.get("/patients/{patient_id}/phq9")
def list_phq9(patient_id: str, limit: int = 30):
    """Historia PHQ-9 (od najnowszej) — do przyszłych wykresów trendu (Faza 7)."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    rows = conn.execute(
        "SELECT id, timestamp, total_score, severity, safety_flag, safety_reviewed FROM phq9_responses "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT ?",
        (patient_id, max(1, min(limit, 365))),
    ).fetchall()
    conn.close()
    return [
        {**dict(r), "safety_flag": bool(r["safety_flag"]), "safety_reviewed": bool(r["safety_reviewed"])}
        for r in rows
    ]


def phq9_summary(patient_id: str) -> dict:
    """Najnowszy wynik PHQ-9 + czy minął już tydzień od ostatniego (phq9_due) —
    do przypomnienia w apce Pacjenta i karty w panelu specjalisty."""
    conn = get_db()
    latest = conn.execute(
        "SELECT id, timestamp, total_score, severity, safety_flag, safety_reviewed FROM phq9_responses "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    conn.close()
    if not latest:
        return {"last_phq9": None, "phq9_due": True}
    due = True
    try:
        last_ts = datetime.fromisoformat(latest["timestamp"])
        due = (datetime.now(timezone.utc) - last_ts) >= timedelta(days=7)
    except Exception:
        due = True
    return {
        "last_phq9": {
            "id": latest["id"],
            "timestamp": latest["timestamp"],
            "total_score": latest["total_score"],
            "severity": latest["severity"],
            "safety_flag": bool(latest["safety_flag"]),
            "safety_reviewed": bool(latest["safety_reviewed"]),
        },
        "phq9_due": due,
    }


@app.post("/patients/{patient_id}/phq9/{entry_id}/review")
def review_phq9_safety_flag(patient_id: str, entry_id: int, specialist_id: str = ""):
    """Specjalista/lekarz potwierdza, że dokonał oceny klinicznej po flagowanym
    wyniku (procedura bezpieczeństwa, pkt 5-6: ocena + odnotowanie w dokumentacji).
    To NIE jest interpretacja ryzyka przez aplikację — tylko odhaczenie, że
    upoważniona osoba już to przejrzała."""
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM phq9_responses WHERE id = ? AND patient_id = ?", (entry_id, patient_id)
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nie znaleziono tego wyniku PHQ-9 dla tego pacjenta")
    conn.execute(
        "UPDATE phq9_responses SET safety_reviewed = 1, safety_reviewed_at = ?, safety_reviewed_by = ? WHERE id = ?",
        (now_iso(), specialist_id or None, entry_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/specialists/{specialist_id}/safety-alerts")
def list_safety_alerts(specialist_id: str):
    """Lista NIEZWERYFIKOWANYCH flag bezpieczeństwa wśród pacjentów TEGO specjalisty —
    szybki widok "kto wymaga oceny klinicznej teraz", zamiast przeglądania po kolei
    każdego pacjenta (patrz procedura bezpieczeństwa, pkt 5: "ocena w możliwie
    najkrótszym czasie")."""
    conn = get_db()
    rows = conn.execute(
        """SELECT p.id as patient_id, p.name as patient_name, r.id as entry_id,
                  r.timestamp, r.total_score, r.severity
           FROM phq9_responses r
           JOIN patients p ON p.id = r.patient_id
           WHERE p.specialist_id = ? AND r.safety_flag = 1 AND r.safety_reviewed = 0
           ORDER BY r.id DESC""",
        (specialist_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/patients/{patient_id}/safety-status")
def get_safety_status(patient_id: str):
    """Faza 5 — eskalacja do opiekuna: czy jest AKTYWNA (jeszcze niezweryfikowana
    przez specjalistę) flaga bezpieczeństwa PHQ-9 dla tego pacjenta. Celowo NIE
    ujawnia opiekunowi surowego wyniku/odpowiedzi (to dane kliniczne widoczne tylko
    w apce Specjalisty) — tylko samą flagę + odkąd, żeby opiekun wiedział, że sprawa
    wymaga uwagi, bez przekazywania mu danych klinicznych, do których nie jest
    uprawniony. To wciąż NIE jest interpretacja ryzyka przez aplikację."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    row = conn.execute(
        "SELECT timestamp FROM phq9_responses WHERE patient_id = ? AND safety_flag = 1 AND safety_reviewed = 0 "
        "ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    conn.close()
    return {"safety_flag_active": row is not None, "since": row["timestamp"] if row else None}


# ---------------------------------------------------------------------------
# FAZA 6 — MADRS (ocena kliniczna wprowadzana przez specjalistę, T0/4/8/12 tyg.)
# ---------------------------------------------------------------------------
#
# W przeciwieństwie do samooceny (Faza 3) i PHQ-9 (Faza 4), które wypełnia PACJENT
# w swojej apce, MADRS wprowadza SPECJALISTA/lekarz w apce Specjalisty — podczas
# wizyty/rozmowy klinicznej. Dlatego gating jest taki sam (pacjent musi być
# 'active'), ale nie ma tu żadnego ekranu po stronie apki Pacjenta.

MADRS_SEVERITY_BANDS = [
    (6, "brak depresji"),
    (19, "łagodna"),
    (34, "umiarkowana"),
    (60, "ciężka"),
]


def madrs_severity(total_score: int) -> str:
    for max_score, label in MADRS_SEVERITY_BANDS:
        if total_score <= max_score:
            return label
    return "ciężka"


@app.post("/patients/{patient_id}/madrs")
def submit_madrs(patient_id: str, req: MadrsRequest):
    conn = get_db()
    row = conn.execute("SELECT id, status FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent — najpierw wywołaj /patients/register")
    if row["status"] != "active":
        conn.close()
        raise HTTPException(
            403,
            "Pacjent nie został jeszcze przypisany do specjalisty — oceny klinicznej nie można jeszcze wprowadzić.",
        )
    items = [
        req.item1, req.item2, req.item3, req.item4, req.item5,
        req.item6, req.item7, req.item8, req.item9, req.item10,
    ]
    total_score = sum(items)
    severity = madrs_severity(total_score)
    safety_flag = req.item10 > 0
    ts = now_iso()
    conn.execute(
        """INSERT INTO madrs_assessments
           (patient_id, specialist_id, timestamp, occasion, item1, item2, item3, item4, item5,
            item6, item7, item8, item9, item10, total_score, severity, safety_flag)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (patient_id, req.specialist_id, ts, req.occasion, *items, total_score, severity, int(safety_flag)),
    )
    conn.commit()
    conn.close()
    return {
        "status": "ok",
        "timestamp": ts,
        "total_score": total_score,
        "severity": severity,
        "safety_flag": safety_flag,
    }


@app.get("/patients/{patient_id}/madrs")
def list_madrs(patient_id: str, limit: int = 30):
    """Historia MADRS (od najnowszej) — do przyszłych wykresów trendu nałożonych
    na dane cyfrowe (Faza 7, panel badacza)."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    rows = conn.execute(
        "SELECT id, specialist_id, timestamp, occasion, total_score, severity, safety_flag FROM madrs_assessments "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT ?",
        (patient_id, max(1, min(limit, 365))),
    ).fetchall()
    conn.close()
    return [{**dict(r), "safety_flag": bool(r["safety_flag"])} for r in rows]


def madrs_summary(patient_id: str) -> dict:
    """Najnowszy wynik MADRS — do karty w panelu specjalisty. Brak koncepcji
    'due' jak w PHQ-9, bo terminy T0/4/8/12 tydz. ustala specjalista wg protokołu,
    nie prosty cykl czasowy."""
    conn = get_db()
    latest = conn.execute(
        "SELECT id, specialist_id, timestamp, occasion, total_score, severity, safety_flag FROM madrs_assessments "
        "WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    conn.close()
    if not latest:
        return {"last_madrs": None}
    return {
        "last_madrs": {**dict(latest), "safety_flag": bool(latest["safety_flag"])},
    }


# ---------------------------------------------------------------------------
# FAZA 7 — PANEL BADACZA: wykresy trendów dla apki Specjalisty
# ---------------------------------------------------------------------------
#
# Jeden endpoint zwraca WSZYSTKIE serie potrzebne do wykresów naraz (dane
# behawioralne dzień-po-dniu + samoocena + PHQ-9 + MADRS), żeby apka Specjalisty
# nie musiała robić 4 osobnych zapytań i ręcznie składać wspólną osi dni.
# Dni bez żadnych danych behawioralnych/samooceny dostają `null` w odpowiednich
# tablicach (NIE 0!) — apka rysuje to jako przerwę w linii wykresu, a nie
# fałszywe "zero", zgodnie z tą samą zasadą co `mobility` w Fazie 1.

def _trend_day_range(days: int) -> list:
    """Lista dni (YYYY-MM-DD, doba UTC) od najstarszego do dzisiejszego, włącznie —
    wspólna oś X dla wszystkich serii wykresu, nawet jeśli część dni nie ma danych."""
    today = datetime.now(LOCAL_TZ).date()   # doby liczymy wg czasu lokalnego (jak kafelki)
    return [(today - timedelta(days=offset)).isoformat() for offset in range(days - 1, -1, -1)]


@app.get("/patients/{patient_id}/trends")
def get_patient_trends(patient_id: str, days: int = 30):
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")

    days = max(7, min(days, 90))
    day_list = _trend_day_range(days)
    cutoff = (datetime.fromisoformat(day_list[0]).replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)
              - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    # przesunięcie doby lokalnej względem UTC (stałe z bieżącego momentu; ±1 h w okolicy zmiany czasu)
    off_s = int(datetime.now(LOCAL_TZ).utcoffset().total_seconds())

    # --- dane behawioralne, zagregowane dzień-po-dniu (SQL AVG ignoruje NULLe) ---
    # tylko okna z window_seconds (Faza 13+); starsze rekordy miały zera w miejscu braków
    behavior_rows = conn.execute(
        f"""SELECT date(timestamp, '{off_s:+d} seconds') as day,
                  AVG(movement) as movement_avg,
                  AVG(mobility) as mobility_avg,
                  AVG(room_activity) as room_activity_avg,
                  SUM(screen_time_minutes) as screen_time_minutes_avg,
                  SUM(calls) as calls_sum,
                  SUM(sms) as sms_sum
           FROM {_clean_behavior_sql()}
           WHERE patient_id = ? AND timestamp >= ?
           GROUP BY day""",
        (patient_id, cutoff),
    ).fetchall()
    behavior_by_day = {r["day"]: r for r in behavior_rows}

    # --- samoocena, zagregowana dzień-po-dniu (jeśli pacjent wypełnił kilka razy w ten sam dzień) ---
    sa_rows = conn.execute(
        """SELECT substr(timestamp, 1, 10) as day,
                  AVG(mood) as mood_avg, AVG(energy) as energy_avg,
                  AVG(sleep_quality) as sleep_quality_avg, AVG(anhedonia) as anhedonia_avg
           FROM self_assessments
           WHERE patient_id = ? AND timestamp >= ?
           GROUP BY day""",
        (patient_id, cutoff),
    ).fetchall()
    sa_by_day = {r["day"]: r for r in sa_rows}

    def col(rows_by_day: dict, day: str, field: str):
        row = rows_by_day.get(day)
        return row[field] if row is not None else None

    movement_avg, mobility_avg, room_activity_avg, screen_time_minutes_avg = [], [], [], []
    communication_count = []
    mood_avg, energy_avg, sleep_quality_avg, anhedonia_avg = [], [], [], []
    for day in day_list:
        movement_avg.append(col(behavior_by_day, day, "movement_avg"))
        mobility_avg.append(col(behavior_by_day, day, "mobility_avg"))
        room_activity_avg.append(col(behavior_by_day, day, "room_activity_avg"))
        screen_time_minutes_avg.append(col(behavior_by_day, day, "screen_time_minutes_avg"))
        row = behavior_by_day.get(day)
        communication_count.append(
            None if row is None else (row["calls_sum"] or 0) + (row["sms_sum"] or 0)
        )
        mood_avg.append(col(sa_by_day, day, "mood_avg"))
        energy_avg.append(col(sa_by_day, day, "energy_avg"))
        sleep_quality_avg.append(col(sa_by_day, day, "sleep_quality_avg"))
        anhedonia_avg.append(col(sa_by_day, day, "anhedonia_avg"))

    # --- PHQ-9 i MADRS: rzadkie, nieregularne wpisy (raz w tygodniu / na wizytę) —
    # zwracane jako osobna lista {date, total_score, ...}, a NIE jako tablica
    # wyrównana do day_list, bo próba "przypisania" do konkretnego dnia w tablicy
    # zgubiłaby dokładny znacznik czasu bez żadnej korzyści dla wykresu.
    phq9_rows = conn.execute(
        "SELECT timestamp, total_score, severity FROM phq9_responses "
        "WHERE patient_id = ? AND timestamp >= ? ORDER BY id",
        (patient_id, cutoff),
    ).fetchall()
    madrs_rows = conn.execute(
        "SELECT timestamp, total_score, severity, occasion FROM madrs_assessments "
        "WHERE patient_id = ? AND timestamp >= ? ORDER BY id",
        (patient_id, cutoff),
    ).fetchall()
    conn.close()

    return {
        "days": day_list,
        "movement_avg": movement_avg,
        "mobility_avg": mobility_avg,
        "room_activity_avg": room_activity_avg,
        "screen_time_minutes_avg": screen_time_minutes_avg,
        "communication_count": communication_count,
        "self_assessment_mood": mood_avg,
        "self_assessment_energy": energy_avg,
        "self_assessment_sleep_quality": sleep_quality_avg,
        "self_assessment_anhedonia": anhedonia_avg,
        "phq9": [
            {"date": r["timestamp"][:10], "total_score": r["total_score"], "severity": r["severity"]}
            for r in phq9_rows
        ],
        "madrs": [
            {
                "date": r["timestamp"][:10],
                "total_score": r["total_score"],
                "severity": r["severity"],
                "occasion": r["occasion"],
            }
            for r in madrs_rows
        ],
    }


# ---------------------------------------------------------------------------
# FAZA 8 — MODEL WYKRYWANIA ZMIAN (per pacjent, samokalibrujący się)
# ---------------------------------------------------------------------------
#
# Zamiast jednego globalnego progu "co jest normalne" dla wszystkich pacjentów
# (różne style życia, różne wyjściowe wartości metryk), każdy pacjent jest
# porównywany TYLKO Z WŁASNĄ historią: liczymy średnią i odchylenie standardowe
# każdej metryki z okresu "bazowego" (np. dni -30..-4), a bieżące dni (-3..0)
# wyrażamy jako znormalizowany wynik odchylenia (uproszczona wersja Mahalanobisa —
# standaryzowana odległość euklidesowa po metrykach, bez odwracania macierzy
# kowariancji, żeby nie wymagać numpy/scipy, których NIE ma w requirements.txt
# wdrożonego serwera). To jest właśnie "samokalibracja": próg w jednostkach
# odchylenia standardowego jest ten sam dla każdego pacjenta, ale baza odniesienia
# (średnia/std) jest przeliczana indywidualnie z historii TEGO pacjenta.
# Reguła TRWAŁOŚCI: flaga "wykryta zmiana" zapala się tylko, gdy ostatnie
# CHANGE_PERSISTENCE_DAYS dni pod rząd przekraczają próg — jeden odstający dzień
# (np. jeden nietypowy wieczór) nie uruchamia alertu.
# Osobna, niezależna reguła "pacjent zniknął": wiek `last_sync` > DISAPPEARED_HOURS.

CHANGE_THRESHOLD_Z = 1.5
CHANGE_PERSISTENCE_DAYS = 3
CHANGE_MIN_BASELINE_DAYS = 5
DISAPPEARED_HOURS = 48
CHANGE_METRIC_NAMES = [
    "movement_avg", "mobility_avg", "room_activity_avg",
    "screen_time_minutes_avg", "communication_count",
]


def _metric_daily_values(patient_id: str, day_list: list) -> dict:
    """Te same agregacje dzień-po-dniu co w /trends (Faza 7) — ta sama definicja
    metryk w obu miejscach, żeby liczby na wykresie i w modelu wykrywania zmian
    się zgadzały. `None` = brak danych tego dnia (nie 0)."""
    conn = get_db()
    cutoff = day_list[0] + "T00:00:00"
    rows = conn.execute(
        """SELECT substr(timestamp, 1, 10) as day,
                  AVG(movement) as movement_avg,
                  AVG(mobility) as mobility_avg,
                  AVG(room_activity) as room_activity_avg,
                  SUM(screen_time_minutes) as screen_time_minutes_avg,
                  SUM(calls) as calls_sum, SUM(sms) as sms_sum
           FROM behavior_data
           WHERE patient_id = ? AND timestamp >= ?
           GROUP BY day""",
        (patient_id, cutoff),
    ).fetchall()
    conn.close()
    by_day = {r["day"]: r for r in rows}
    metrics = {name: [] for name in CHANGE_METRIC_NAMES}
    for day in day_list:
        row = by_day.get(day)
        metrics["movement_avg"].append(row["movement_avg"] if row else None)
        metrics["mobility_avg"].append(row["mobility_avg"] if row else None)
        metrics["room_activity_avg"].append(row["room_activity_avg"] if row else None)
        metrics["screen_time_minutes_avg"].append(row["screen_time_minutes_avg"] if row else None)
        metrics["communication_count"].append(
            None if row is None else (row["calls_sum"] or 0) + (row["sms_sum"] or 0)
        )
    return metrics


def _mean_std(values: list):
    """Średnia i odchylenie standardowe (populacyjne) z nie-None wartości, albo
    (None, None), gdy brak jakichkolwiek danych — bez numpy, czysty Python."""
    known = [v for v in values if v is not None]
    if not known:
        return None, None
    mean = sum(known) / len(known)
    if len(known) < 2:
        return mean, 0.0
    variance = sum((v - mean) ** 2 for v in known) / len(known)
    return mean, variance ** 0.5


def _compute_change_detection(patient_id: str, lookback_days: int = 30, recent_days: int = 3) -> Optional[dict]:
    """Zwraca None, jeśli pacjent nie istnieje. Używane zarówno przez endpoint
    pojedynczego pacjenta, jak i listing alertów dla specjalisty."""
    conn = get_db()
    patient = conn.execute("SELECT id, last_sync FROM patients WHERE id = ?", (patient_id,)).fetchone()
    conn.close()
    if not patient:
        return None

    lookback_days = max(10, min(lookback_days, 180))
    recent_days = max(1, min(recent_days, 7))
    day_list = _trend_day_range(lookback_days)
    metrics = _metric_daily_values(patient_id, day_list)

    baseline_cutoff = len(day_list) - recent_days  # dni PRZED tym indeksem = baza odniesienia
    baseline_stats = {
        name: _mean_std(values[:baseline_cutoff]) for name, values in metrics.items()
    }
    baseline_days_with_data = len({
        day_list[i] for i in range(baseline_cutoff)
        if any(metrics[name][i] is not None for name in CHANGE_METRIC_NAMES)
    })
    insufficient_data = baseline_days_with_data < CHANGE_MIN_BASELINE_DAYS

    day_scores = []
    for i, day in enumerate(day_list):
        z_values = []
        for name in CHANGE_METRIC_NAMES:
            v = metrics[name][i]
            mean, std = baseline_stats[name]
            if v is None or mean is None or std is None or std < 1e-6:
                continue
            z_values.append(abs((v - mean) / std))
        score = round(sum(z_values) / len(z_values), 2) if z_values else None
        day_scores.append({"date": day, "score": score})

    flagged = False
    flagged_since = None
    if not insufficient_data:
        recent_scores = day_scores[-CHANGE_PERSISTENCE_DAYS:]
        if len(recent_scores) == CHANGE_PERSISTENCE_DAYS and all(
            d["score"] is not None and d["score"] > CHANGE_THRESHOLD_Z for d in recent_scores
        ):
            flagged = True
            flagged_since = recent_scores[0]["date"]

    hours_since_last_sync = None
    disappeared = False
    if patient["last_sync"]:
        try:
            last_sync_dt = datetime.fromisoformat(patient["last_sync"])
            hours_since_last_sync = round(
                (datetime.now(timezone.utc) - last_sync_dt).total_seconds() / 3600, 1
            )
            disappeared = hours_since_last_sync > DISAPPEARED_HOURS
        except Exception:
            disappeared = False
    else:
        # Pacjent aktywowany, ale jeszcze nigdy nic nie wysłał — w praktyce nie powinno
        # się zdarzyć (register_patient ustawia last_sync od razu), ale dla bezpieczeństwa
        # traktujemy to tak samo jak "zniknięcie".
        disappeared = True

    return {
        "days": day_scores,
        "threshold": CHANGE_THRESHOLD_Z,
        "persistence_days": CHANGE_PERSISTENCE_DAYS,
        "baseline_days_used": baseline_days_with_data,
        "insufficient_data": insufficient_data,
        "flagged": flagged,
        "flagged_since": flagged_since,
        "last_sync": patient["last_sync"],
        "hours_since_last_sync": hours_since_last_sync,
        "disappeared": disappeared,
    }


@app.get("/patients/{patient_id}/change-detection")
def get_change_detection(patient_id: str, lookback_days: int = 30, recent_days: int = 3):
    result = _compute_change_detection(patient_id, lookback_days, recent_days)
    if result is None:
        raise HTTPException(404, "Nieznany pacjent")
    return result


@app.get("/specialists/{specialist_id}/change-alerts")
def list_change_alerts(specialist_id: str):
    """Pacjenci TEGO specjalisty z wykrytą TRWAŁĄ zmianą zachowania (≥3 kolejne dni
    odchylenia od WŁASNEGO wzorca) albo zaginięciem kontaktu (> 48h bez synchronizacji) —
    szybki przegląd "kto wymaga uwagi" w panelu badacza, analogicznie do alertów
    bezpieczeństwa PHQ-9 (Faza 4/5), ale to NIE jest moduł bezpieczeństwa — to monitoring
    jakości danych/zachowania, bez implikacji klinicznych."""
    conn = get_db()
    patients = conn.execute(
        "SELECT id, name FROM patients WHERE specialist_id = ?", (specialist_id,)
    ).fetchall()
    conn.close()
    alerts = []
    for p in patients:
        result = _compute_change_detection(p["id"])
        if result and (result["flagged"] or result["disappeared"]):
            alerts.append({
                "patient_id": p["id"],
                "patient_name": p["name"],
                "flagged": result["flagged"],
                "flagged_since": result["flagged_since"],
                "disappeared": result["disappeared"],
                "hours_since_last_sync": result["hours_since_last_sync"],
            })
    return alerts


# ---------------------------------------------------------------------------
# STATYSTYKI — średnia z ostatnich 24h, przeliczana co najwyżej raz na godzinę
# ---------------------------------------------------------------------------
#
# Pacjent wysyła pojedyncze "pakiety" danych co 15 minut (SyncWorker w apce Pacjenta).
# Zamiast pokazywać specjaliście surowy ostatni odczyt (który mógł być przypadkowym
# wychyleniem), co godzinę liczymy średnią z ostatnich 24h i porównujemy ją z poprzednio
# policzoną średnią — różnica w % to właśnie strzałka "wzrost/spadek" widoczna w panelu
# specjalisty (dokładnie tak, jak na oryginalnych makietach z prezentacji).

STATS_METRICS = [
    "phone_activity", "app_usage", "movement", "room_activity",
    "unlocks", "calls", "sms", "screen_time_minutes",
    # mobility: GPS może być null (brak zgody) — null to "brak danych", nie zero.
    "mobility",
    "category_social_minutes", "category_productivity_minutes", "category_other_minutes",
    "call_duration_minutes",
    # Faza 14
    "sms_received", "category_shopping_minutes", "category_system_minutes",
    "calls_in", "calls_in_minutes", "calls_out", "calls_out_minutes", "calls_missed", "calls_rejected",
    # Faza 16: ruch (kroki, rozpoznana aktywność, ciśnienie, akcelerometr) i dodatkowe kategorie aplikacji
    "steps", "act_still_min", "act_walking_min", "act_running_min", "act_vehicle_min",
    "pressure_hpa", "pressure_delta_hpa", "accel_activity",
    "category_messaging_minutes", "category_entertainment_minutes", "category_games_minutes",
    "category_finance_minutes", "category_health_minutes", "category_navigation_minutes",
    "category_browser_minutes", "category_learning_minutes",
]
CATEGORY_COLS = [
    "category_social_minutes", "category_messaging_minutes", "category_entertainment_minutes",
    "category_games_minutes", "category_shopping_minutes", "category_productivity_minutes",
    "category_finance_minutes", "category_health_minutes", "category_navigation_minutes",
    "category_browser_minutes", "category_learning_minutes", "category_system_minutes", "category_other_minutes",
]
# Metryki pochodne: średni czas jednej rozmowy = suma minut / liczba rozmów (w danym okresie).
DERIVED_METRICS = {
    "calls_in_avg_minutes": ("calls_in_minutes", "calls_in"),
    "calls_out_avg_minutes": ("calls_out_minutes", "calls_out"),
}
# app_minutes = suma kategorii (czas W aplikacjach); screen_no_app_minutes = czas ekranu bez aplikacji (blokada itp.)
SUM_DERIVED = ["app_minutes", "screen_no_app_minutes"]
ALL_TILE_METRICS = STATS_METRICS + list(DERIVED_METRICS) + SUM_DERIVED
SNAPSHOT_MAX_AGE = timedelta(hours=1)

# Faza 14 — jak liczymy kafle (ustalone z użytkowniczką):
#  * wartość główna `{m}_avg` = TYPOWA wartość z ostatnich 7 dni:
#      - metryki addytywne (minuty, liczniki) → średnia NA DOBĘ = suma / (czas pokryty pomiarami / 24 h),
#        więc luki w danych (wyłączony telefon) nie zaniżają wyniku;
#      - udziały % → średnia ważona długością okna;
#      - średni czas rozmowy → łączne minuty / łączna liczba rozmów;
#  * `{m}_today` = wartość od północy czasu lokalnego (podgląd "na żywo", przeliczany co godzinę);
#  * `{m}_pct` = zmiana wartości głównej względem WŁASNEJ normy pacjenta (ta sama miara z 28 dni
#    poprzedzających ostatnie 7). Nie porównujemy z "wczoraj", bo jeden dzień zależy od zajęć.
#    Brak normy (mniej niż 3 doby danych w bazie) → None ("zbiera się wzorzec").
#  * używamy tylko okien z window_seconds (dane z Fazy 13+); starsze rekordy miały zera za braki.
ADDITIVE_METRICS = {
    "unlocks", "calls", "sms", "sms_received", "screen_time_minutes",
    "category_social_minutes", "category_productivity_minutes", "category_other_minutes",
    "category_shopping_minutes", "category_system_minutes", "call_duration_minutes",
    "calls_in", "calls_in_minutes", "calls_out", "calls_out_minutes", "calls_missed", "calls_rejected",
    "steps", "act_still_min", "act_walking_min", "act_running_min", "act_vehicle_min",
    "category_messaging_minutes", "category_entertainment_minutes", "category_games_minutes",
    "category_finance_minutes", "category_health_minutes", "category_navigation_minutes",
    "category_browser_minutes", "category_learning_minutes",
}
RECENT_DAYS = 7
DAILY_SERIES_DAYS = 35
BASELINE_DAYS = 28
MIN_RECENT_COVERAGE_H = 6.0
MIN_BASELINE_COVERAGE_H = 72.0

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ.get("DEPRESS_SENSE_TZ", "Europe/Warsaw"))
except Exception:  # brak bazy stref czasowych — spadamy do UTC
    LOCAL_TZ = timezone.utc


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


# Okno "po przerwie" (usługa na telefonie była martwa > 2 h) z czasem ekranu ≥ 90% całego okna to artefakt licznika
# (stwierdzony na danych: okno 6 h = 360 min ekranu przy 11 odblokowaniach). Taki odczyt czasu ekranu traktujemy
# jak brak pomiaru (NULL) w statystykach; surowy rekord zostaje w bazie.
SCREEN_SUSPECT_SQL = "(window_seconds > 7200 AND screen_time_minutes >= 0.9 * window_seconds / 60.0)"


def _clean_behavior_sql() -> str:
    """Podzapytanie z metrykami; podejrzany czas ekranu i % aktywności telefonu = NULL."""
    cols = []
    for m in STATS_METRICS:
        if m in ("screen_time_minutes", "phone_activity"):
            cols.append(f"CASE WHEN {SCREEN_SUSPECT_SQL} THEN NULL ELSE {m} END AS {m}")
        else:
            cols.append(m)
    return ("(SELECT patient_id, timestamp, window_seconds, " + ", ".join(cols) +
            " FROM behavior_data WHERE window_seconds IS NOT NULL)")


def _period_values(conn, patient_id: str, t0: datetime, t1: datetime, per_day: bool, min_cov_h: float = 0.0) -> tuple:
    """Wartości metryk z okien w [t0, t1). per_day=True: addytywne jako średnia na dobę (wg pokrycia),
    False: surowa suma. Metryka z pokryciem pomiarem < min_cov_h godzin = None (za mało danych na średnią).
    Zwraca (wartości, pokrycie_godzin)."""
    sel = []
    for m in STATS_METRICS:
        if m in ADDITIVE_METRICS:
            sel.append(f"SUM({m}) AS {m}_v")
        else:
            sel.append(f"SUM({m} * window_seconds) AS {m}_v")
        sel.append(f"SUM(CASE WHEN {m} IS NOT NULL THEN window_seconds END) AS {m}_c")
    row = conn.execute(
        f"""SELECT {', '.join(sel)}, SUM(window_seconds) AS cov FROM {_clean_behavior_sql()}
            WHERE patient_id = ? AND timestamp >= ? AND timestamp < ?""",
        (patient_id, _iso_utc(t0), _iso_utc(t1)),
    ).fetchone()
    vals = {}
    for m in STATS_METRICS:
        v, c = row[f"{m}_v"], row[f"{m}_c"]
        if v is None or not c or c < min_cov_h * 3600:
            vals[m] = None
        elif m in ADDITIVE_METRICS:
            vals[m] = (v / (c / 86400.0)) if per_day else v
        else:
            vals[m] = v / c
    for name, (num, den) in DERIVED_METRICS.items():
        n_, d_ = row[f"{num}_v"], row[f"{den}_v"]
        vals[name] = (n_ / d_) if (n_ is not None and d_ and vals.get(num) is not None) else None
    cats = [vals[c] for c in CATEGORY_COLS if vals.get(c) is not None]
    vals["app_minutes"] = sum(cats) if cats else None
    sc = vals.get("screen_time_minutes")
    vals["screen_no_app_minutes"] = max(0.0, sc - vals["app_minutes"]) if (sc is not None and vals["app_minutes"] is not None) else None
    return vals, (row["cov"] or 0.0) / 3600.0


def compute_patient_snapshot(patient_id: str) -> Optional[dict]:
    """Liczy migawkę: typowa wartość z 7 dni, wartość od północy i zmianę względem własnej normy.
    Zwraca None, jeśli pacjent nie ma jeszcze żadnych okien z Fazy 13+."""
    conn = get_db()
    now = datetime.now(timezone.utc)
    recent_start = now - timedelta(days=RECENT_DAYS)
    base_start = recent_start - timedelta(days=BASELINE_DAYS)
    midnight = datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    any_row = conn.execute(
        "SELECT 1 FROM behavior_data WHERE patient_id = ? AND window_seconds IS NOT NULL LIMIT 1", (patient_id,)
    ).fetchone()
    if not any_row:
        conn.close()
        return None

    recent, recent_cov = _period_values(conn, patient_id, recent_start, now + timedelta(minutes=5), True, MIN_RECENT_COVERAGE_H)
    base, base_cov = _period_values(conn, patient_id, base_start, recent_start, True, MIN_BASELINE_COVERAGE_H)
    today, _ = _period_values(conn, patient_id, midnight, now + timedelta(minutes=5), False)

    averages = {m: (recent[m] if recent_cov >= MIN_RECENT_COVERAGE_H else None) for m in ALL_TILE_METRICS}
    percents = {}
    for m in ALL_TILE_METRICS:
        cur, ref = averages[m], (base[m] if base_cov >= MIN_BASELINE_COVERAGE_H else None)
        if cur is None or ref is None:
            percents[m] = None
        elif ref == 0:
            percents[m] = None if cur == 0 else 100.0
        else:
            percents[m] = round((cur - ref) / ref * 100.0, 1)

    # Faza 15: szereg dobowy (ostatnie 35 ukończonych dób lokalnych) — wejście dla metod z trend_methods
    days = []
    for i in range(DAILY_SERIES_DAYS, 0, -1):
        d0 = midnight - timedelta(days=i)
        d1 = midnight - timedelta(days=i - 1)
        v, cov = _period_values(conn, patient_id, d0, d1, True)
        if cov > 0:
            days.append({"d": d0.date().isoformat(), "cov": round(cov, 2),
                         "v": {m: (None if v[m] is None else round(v[m], 3)) for m in ALL_TILE_METRICS}})
    baseline = {m: (base[m] if base_cov >= MIN_BASELINE_COVERAGE_H else None) for m in ALL_TILE_METRICS}

    computed_at = now_iso()
    payload = {"computed_at": computed_at, "averages": averages, "percents": percents,
               "daily": days, "baseline": baseline,
               "today": {m: today.get(m) for m in ALL_TILE_METRICS},
               "recent_coverage_h": round(recent_cov, 1), "baseline_coverage_h": round(base_cov, 1)}
    conn.execute(
        "INSERT INTO patient_stats_snapshots (patient_id, computed_at, stats_json) VALUES (?, ?, ?)",
        (patient_id, computed_at, json.dumps(payload)),
    )
    conn.commit()
    conn.close()
    return payload


def ensure_fresh_snapshot(patient_id: str) -> Optional[dict]:
    """Zwraca najświeższą migawkę, licząc nową najwyżej raz na godzinę."""
    conn = get_db()
    latest = conn.execute(
        "SELECT computed_at, stats_json FROM patient_stats_snapshots WHERE patient_id = ? AND stats_json IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (patient_id,),
    ).fetchone()
    conn.close()

    needs_refresh = True
    if latest:
        try:
            computed_at = datetime.fromisoformat(latest["computed_at"])
            needs_refresh = (datetime.now(timezone.utc) - computed_at) >= SNAPSHOT_MAX_AGE
            if '"daily"' not in latest["stats_json"]:   # migawka sprzed Fazy 15 — brak szeregu dobowego
                needs_refresh = True
        except Exception:
            needs_refresh = True

    if needs_refresh:
        fresh = compute_patient_snapshot(patient_id)
        if fresh is not None:
            return fresh
        if latest is None:
            return None
    try:
        return json.loads(latest["stats_json"])
    except Exception:
        return None


async def _background_stats_refresher():
    """Odświeża statystyki WSZYSTKICH pacjentów co kilka minut w tle — dzięki temu
    "co godzinę jest na nowo przeliczana średnia" dzieje się naprawdę co godzinę,
    a nie tylko w chwili, gdy akurat specjalista otworzy panel."""
    while True:
        try:
            conn = get_db()
            patient_ids = [r["id"] for r in conn.execute("SELECT id FROM patients").fetchall()]
            conn.close()
            for pid in patient_ids:
                ensure_fresh_snapshot(pid)
                ensure_fresh_circadian(pid)
        except Exception:
            pass
        await asyncio.sleep(BACKGROUND_STATS_INTERVAL_SECONDS)


PUSH_CHECK_INTERVAL_SECONDS = 300


def _check_change_alerts_and_push():
    """Co kilka minut sprawdza modele zmian zachowania i wysyła push do specjalisty, gdy
    pacjent NOWO przekroczył próg (trwała zmiana) albo zniknął (>48 h bez synchronizacji).
    Dedupikacja po kluczu (pacjent + od kiedy), więc ta sama sytuacja = jeden push."""
    if not push.configured():
        return
    conn = get_db()
    patients = conn.execute(
        "SELECT id, specialist_id FROM patients WHERE specialist_id IS NOT NULL AND specialist_id != '' AND status = 'active'"
    ).fetchall()
    conn.close()
    for p in patients:
        result = _compute_change_detection(p["id"])
        if not result:
            continue
        if result.get("flagged") and result.get("flagged_since"):
            push.notify("specjalista", p["specialist_id"], {"type": "change", "patient_id": p["id"]},
                        dedupe_key=f"change:{p['id']}:{result['flagged_since']}")
        if result.get("disappeared"):
            # klucz po dniu ostatniej synchronizacji: jedno powiadomienie na jedno "zniknięcie"
            last = (result.get("last_sync") or "")[:10]
            push.notify("specjalista", p["specialist_id"], {"type": "gone", "patient_id": p["id"]},
                        dedupe_key=f"gone:{p['id']}:{last}")


async def _background_push_checker():
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(_check_change_alerts_and_push)
        except Exception as e:
            print(f"[push] checker: {e}")
        await asyncio.sleep(PUSH_CHECK_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# RYTM DOBOWY — profil aktywności wg godziny doby, przeliczany najwyżej raz na
# dobę, z 15% tolerancją zmiany między kolejnymi dniami
# ---------------------------------------------------------------------------
#
# Pomysł: liczymy, jak wygląda "typowy dzień" pacjenta — średnią aktywność
# telefonu osobno dla każdej z 24 godzin doby, na podstawie ostatnich 24h
# danych (bucketing po godzinie zegarowej, nie po dacie kalendarzowej, więc
# działa od razu, a nie dopiero od północy). Porównujemy ten świeży profil do
# poprzedniego (sprzed ~doby) — jeśli uśredniona zmiana między godzinami
# przekracza 15%, oznaczamy to jako "zmianę rytmu dobowego" (np. przesunięcie
# pory aktywności, co bywa objawem klinicznie istotnym w monitoringu
# behawioralnym). 15% to świadomie przyjęty próg tolerancji — dzień w dzień
# rytm naturalnie trochę "pływa", więc mniejsze wahania nie powinny alarmować.

CIRCADIAN_MAX_AGE = timedelta(hours=24)
CIRCADIAN_TOLERANCE_PCT = 15.0


def compute_circadian_snapshot(patient_id: str) -> Optional[dict]:
    """Liczy nowy profil aktywności wg godziny doby (24 kubełki) z ostatnich 24h
    i porównuje go do poprzedniego profilu. Zwraca None, jeśli brak jakichkolwiek
    danych w tym oknie (nic do policzenia)."""
    conn = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = conn.execute(
        """SELECT CAST(strftime('%H', timestamp) AS INTEGER) AS hr,
                  AVG(phone_activity) AS avg_val, COUNT(*) AS n
           FROM behavior_data WHERE patient_id = ? AND timestamp >= ?
           GROUP BY hr""",
        (patient_id, cutoff),
    ).fetchall()

    if not rows or sum(r["n"] for r in rows) == 0:
        conn.close()
        return None

    profile = [None] * 24  # profile[h] = średnia phone_activity dla godziny h (0-23), None = brak danych
    for r in rows:
        profile[r["hr"]] = r["avg_val"]

    previous = conn.execute(
        "SELECT * FROM patient_circadian_snapshots WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()

    deviation_pct: Optional[float] = None
    shifted: Optional[bool] = None
    if previous:
        try:
            prev_profile = json.loads(previous["hourly_profile"])
        except Exception:
            prev_profile = [None] * 24
        diffs = []
        for cur_val, prev_val in zip(profile, prev_profile):
            if cur_val is None or prev_val is None:
                continue  # godzina bez danych w jednym z dwóch dni — pomijamy, nie zerujemy
            if prev_val == 0:
                diffs.append(0.0 if cur_val == 0 else 100.0)
            else:
                diffs.append(abs(cur_val - prev_val) / prev_val * 100.0)
        if diffs:
            deviation_pct = round(sum(diffs) / len(diffs), 1)
            shifted = deviation_pct > CIRCADIAN_TOLERANCE_PCT

    computed_at = now_iso()
    conn.execute(
        """INSERT INTO patient_circadian_snapshots
           (patient_id, computed_at, hourly_profile, deviation_pct, shifted)
           VALUES (?, ?, ?, ?, ?)""",
        (patient_id, computed_at, json.dumps(profile), deviation_pct,
         None if shifted is None else int(shifted)),
    )
    conn.commit()
    conn.close()

    return {"computed_at": computed_at, "deviation_pct": deviation_pct, "shifted": shifted}


def ensure_fresh_circadian(patient_id: str) -> Optional[dict]:
    """Jak ensure_fresh_snapshot, ale próg świeżości to 24h zamiast 1h —
    rytm dobowy z sensu rzeczy nie ma co przeliczać częściej niż raz na dzień."""
    conn = get_db()
    latest = conn.execute(
        "SELECT * FROM patient_circadian_snapshots WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    conn.close()

    needs_refresh = True
    if latest:
        try:
            computed_at = datetime.fromisoformat(latest["computed_at"])
            needs_refresh = (datetime.now(timezone.utc) - computed_at) >= CIRCADIAN_MAX_AGE
        except Exception:
            needs_refresh = True

    if needs_refresh:
        fresh = compute_circadian_snapshot(patient_id)
        if fresh is not None:
            return fresh
        if latest is None:
            return None

    return {
        "computed_at": latest["computed_at"],
        "deviation_pct": latest["deviation_pct"],
        "shifted": None if latest["shifted"] is None else bool(latest["shifted"]),
    }


def _maybe_open_dashboard_in_browser():
    """Otwiera stronę logów w domyślnej przeglądarce przy starcie serwera.
    Wyłączyć można zmienną środowiskową DEPRESS_SENSE_NO_BROWSER=1 (np. przy
    wielokrotnym restartowaniu serwera podczas pracy, żeby nie mnożyć zakładek).
    Na serwerze zewnętrznym (DEPRESS_SENSE_PUBLIC_URL ustawione) i tak nie ma GUI,
    więc pomijamy to automatycznie bez potrzeby osobnej flagi."""
    if os.environ.get("DEPRESS_SENSE_NO_BROWSER") or os.environ.get("CHAD_SENCE_NO_BROWSER") or PUBLIC_URL:
        return
    port = os.environ.get("PORT", "8000")
    url = f"http://{get_local_ip()}:{port}/dashboard"
    try:
        webbrowser.open(url)
    except Exception:
        pass  # środowisko bez przeglądarki (np. serwer bez GUI) — nic się nie dzieje, serwer działa dalej


@app.on_event("startup")
async def on_startup():
    gaps = auth.check_coverage(app)
    if gaps:
        print(f"[auth] UWAGA: trasy mobilne bez reguły dostępu: {gaps}")
    if not auth.ENFORCE:
        print("[auth] UWAGA: DEPRESS_SENSE_AUTH_ENFORCE=0 — uwierzytelnianie apek NIE jest wymuszane")
    _maybe_open_dashboard_in_browser()
    asyncio.create_task(_background_stats_refresher())
    asyncio.create_task(_background_push_checker())


# ---------------------------------------------------------------------------
# DANE WSPÓLNE (specjalista + opiekun czytają to samo)
# ---------------------------------------------------------------------------

@app.get("/patients/{patient_id}/data")
def get_latest_data_route(patient_id: str, request: Request):
    pr = getattr(request.state, "principal", None)
    return get_latest_data(patient_id, pr.subject if (pr is not None and pr.role == "specjalista") else None)


def get_latest_data(patient_id: str, specialist_id: Optional[str] = None):
    conn = get_db()
    patient = conn.execute("SELECT * FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    row = conn.execute(
        "SELECT * FROM behavior_data WHERE patient_id = ? ORDER BY id DESC LIMIT 1",
        (patient_id,),
    ).fetchone()
    conn.close()

    snapshot = ensure_fresh_snapshot(patient_id)
    averages = snapshot["averages"] if snapshot else {m: None for m in ALL_TILE_METRICS}
    percents = snapshot["percents"] if snapshot else {m: None for m in ALL_TILE_METRICS}
    # Faza 15: % zmiany liczy metoda wybrana w ustawieniach konta specjalisty, który pyta
    trend_method = trend_methods.DEFAULT_METHOD
    if snapshot and specialist_id:
        st = get_specialist_settings(specialist_id)
        trend_method = st["trend_method"]
        if trend_method != "own_norm" or "daily" in snapshot:
            ctx = trend_methods.TrendContext(
                patient_id=patient_id, days=snapshot.get("daily", []), today=snapshot.get("today", {}),
                recent=averages, baseline=snapshot.get("baseline", {}))
            percents = trend_methods.compute_percents(trend_method, ctx, ALL_TILE_METRICS, st["trend_params"])
    todays = snapshot.get("today", {}) if snapshot else {}
    stats_computed_at = snapshot["computed_at"] if snapshot else None

    circadian = ensure_fresh_circadian(patient_id)
    self_assessment = self_assessment_summary(patient_id)
    phq9 = phq9_summary(patient_id)
    madrs = madrs_summary(patient_id)

    base = {
        "patient_id": patient_id, "name": patient["name"], "last_sync": patient["last_sync"],
        "last_action_at": patient["last_action_at"],
        "stats_computed_at": stats_computed_at,
        "circadian_computed_at": circadian["computed_at"] if circadian else None,
        "circadian_deviation_pct": circadian["deviation_pct"] if circadian else None,
        "circadian_shifted": circadian["shifted"] if circadian else None,
        "self_assessment": self_assessment["self_assessment"],
        "self_assessment_count_7d": self_assessment["self_assessment_count_7d"],
        "last_phq9": phq9["last_phq9"],
        "phq9_due": phq9["phq9_due"],
        "last_madrs": madrs["last_madrs"],
    }
    if not row:
        # Brak danych jeszcze przesłanych przez pacjenta — zwracamy zera dla ostatniego odczytu.
        # Wyjątek: "mobility" to pole celowo nullable (brak zgody GPS != zmierzone zero ruchu),
        # więc dla niego fallback to None, a nie 0 — inaczej byśmy udawali pomiar, którego nie było.
        base.update({m: (None if m == "mobility" else 0) for m in STATS_METRICS})
    else:
        base.update({m: row[m] for m in STATS_METRICS})

    for m in ALL_TILE_METRICS:
        base[f"{m}_avg"] = averages.get(m)
        base[f"{m}_pct"] = percents.get(m)
        base[f"{m}_today"] = todays.get(m)
    base["trend_method"] = trend_method
    base["health"] = data_health(patient_id)
    base["stats_recent_coverage_h"] = snapshot.get("recent_coverage_h") if snapshot else None
    base["stats_baseline_coverage_h"] = snapshot.get("baseline_coverage_h") if snapshot else None

    return base



# ---------------------------------------------------------------------------
# FAZA 16 — ZDROWIE DANYCH, SZEREGI DOBOWE, RYTM DOBOWY, PRZEGLĄD TYGODNIOWY, PODGLĄD OPIEKUNA
# ---------------------------------------------------------------------------

def _parse_ts(ts: str) -> datetime:
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _local_midnight(days_back: int = 0) -> datetime:
    return datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_back)


def data_health(patient_id: str) -> dict:
    """Czy pakiety dochodzą: ostatni sygnał, pokrycie, brakujące godziny, wersja apki, heartbeat.
    `verdict`: ok | opoznione | usluga_nie_zbiera | brak_sygnalu | brak_danych."""
    conn = get_db()
    p = conn.execute("SELECT last_sync, last_heartbeat, app_version FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not p:
        conn.close()
        return {}
    now = datetime.now(timezone.utc)
    t24 = _iso_utc(now - timedelta(hours=24))
    rows = conn.execute(
        "SELECT timestamp, window_seconds FROM behavior_data WHERE patient_id = ? AND timestamp >= ? AND window_seconds IS NOT NULL",
        (patient_id, t24)).fetchall()
    hours_present = set()
    for r in rows:
        mid = _parse_ts(r["timestamp"]) - timedelta(seconds=(r["window_seconds"] or 0) / 2)
        hours_present.add(mid.astimezone(LOCAL_TZ).replace(minute=0, second=0, microsecond=0))
    local_now = now.astimezone(LOCAL_TZ).replace(minute=0, second=0, microsecond=0)
    missing = [(local_now - timedelta(hours=i)).strftime("%H:00") for i in range(23, -1, -1)
               if (local_now - timedelta(hours=i)) not in hours_present]
    cov_today = conn.execute(
        "SELECT COALESCE(SUM(window_seconds), 0) c FROM behavior_data WHERE patient_id = ? AND timestamp >= ? AND window_seconds IS NOT NULL",
        (patient_id, _iso_utc(_local_midnight()))).fetchone()["c"] / 3600.0
    cov_7d = conn.execute(
        "SELECT COALESCE(SUM(window_seconds), 0) c FROM behavior_data WHERE patient_id = ? AND timestamp >= ? AND window_seconds IS NOT NULL",
        (patient_id, _iso_utc(now - timedelta(days=7)))).fetchone()["c"] / 3600.0
    suspect_7d = conn.execute(
        f"SELECT COUNT(*) c FROM behavior_data WHERE patient_id = ? AND timestamp >= ? AND {SCREEN_SUSPECT_SQL}",
        (patient_id, _iso_utc(now - timedelta(days=7)))).fetchone()["c"]
    hb = conn.execute("SELECT ts, info FROM patient_heartbeats WHERE patient_id = ? ORDER BY id DESC LIMIT 1", (patient_id,)).fetchone()
    conn.close()

    def age_h(ts):
        try:
            return round((now - _parse_ts(ts)).total_seconds() / 3600.0, 1) if ts else None
        except Exception:
            return None
    sync_age, hb_age = age_h(p["last_sync"]), age_h(p["last_heartbeat"])
    info = {}
    if hb and hb["info"]:
        try:
            info = json.loads(hb["info"])
        except Exception:
            info = {}
    if sync_age is None:
        verdict = "brak_danych"
    elif sync_age <= 2:
        verdict = "ok"
    elif hb_age is not None and hb_age <= 2:
        verdict = "usluga_nie_zbiera"      # telefon żyje i się odzywa, ale nie przysyła okien pomiarowych
    elif sync_age <= 24:
        verdict = "opoznione"
    else:
        verdict = "brak_sygnalu"           # ani dane, ani heartbeat: telefon wyłączony albo apka zabita przez system
    return {"last_sync": p["last_sync"], "last_sync_age_h": sync_age, "last_heartbeat": p["last_heartbeat"],
            "last_heartbeat_age_h": hb_age, "app_version": p["app_version"],
            "coverage_today_h": round(cov_today, 1), "coverage_7d_pct": round(min(100.0, cov_7d / (7 * 24.0) * 100.0), 0),
            "missing_hours_24h": missing, "suspect_windows_7d": suspect_7d, "device": info, "verdict": verdict}


SERIES_METRICS = ["unlocks", "screen_time_minutes", "calls_in", "calls_out", "calls_missed", "calls_rejected",
                  "calls_in_minutes", "calls_out_minutes", "sms", "sms_received", "steps", "act_walking_min",
                  "act_running_min", "act_vehicle_min", "act_still_min"] + CATEGORY_COLS


def patient_series(patient_id: str, days: int = 14) -> dict:
    """Sumy dobowe (doby lokalne) do wykresów; `cov_h` = ile godzin doby pokryły pomiary (doba częściowa = niska)."""
    days = max(7, min(days, 90))
    day_list = _trend_day_range(days)
    cutoff = _iso_utc(datetime.fromisoformat(day_list[0]).replace(tzinfo=LOCAL_TZ) - timedelta(hours=1))
    off_s = int(datetime.now(LOCAL_TZ).utcoffset().total_seconds())
    sums = ", ".join(f"SUM({m}) AS {m}" for m in SERIES_METRICS)
    conn = get_db()
    rows = conn.execute(
        f"""SELECT date(timestamp, '{off_s:+d} seconds') AS day, SUM(window_seconds) / 3600.0 AS cov_h, {sums}
            FROM {_clean_behavior_sql()} WHERE patient_id = ? AND timestamp >= ? GROUP BY day""",
        (patient_id, cutoff)).fetchall()
    conn.close()
    by = {r["day"]: r for r in rows}
    out = {"days": day_list, "cov_h": [round(by[d]["cov_h"], 1) if d in by else None for d in day_list], "m": {}}
    for m in SERIES_METRICS:
        out["m"][m] = [None if (d not in by or by[d][m] is None) else round(by[d][m], 1) for d in day_list]
    n = len(day_list)
    app, noapp = [None] * n, [None] * n
    for i in range(n):
        cats = [out["m"][c][i] for c in CATEGORY_COLS if out["m"][c][i] is not None]
        if cats:
            app[i] = round(sum(cats), 1)
            sc = out["m"]["screen_time_minutes"][i]
            noapp[i] = round(max(0.0, sc - app[i]), 1) if sc is not None else None
    out["m"]["app_minutes"], out["m"]["screen_no_app_minutes"] = app, noapp
    return out


def self_assessment_week(patient_id: str) -> dict:
    """Ostatnie 7 dób lokalnych samooceny: wpisy dzień po dniu + średnie z tygodnia."""
    day_list = _trend_day_range(7)
    cutoff = _iso_utc(datetime.fromisoformat(day_list[0]).replace(tzinfo=LOCAL_TZ) - timedelta(hours=1))
    conn = get_db()
    rows = conn.execute("SELECT timestamp, mood, energy, sleep_quality, anhedonia FROM self_assessments "
                        "WHERE patient_id = ? AND timestamp >= ? ORDER BY id", (patient_id, cutoff)).fetchall()
    conn.close()
    per = {d: [] for d in day_list}
    for r in rows:
        d = _parse_ts(r["timestamp"]).astimezone(LOCAL_TZ).date().isoformat()
        if d in per:
            per[d].append(r)
    def mean(vals):
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 1) if vals else None
    days = []
    for d in day_list:
        rs = per[d]
        days.append({"d": d, "n": len(rs), "mood": mean([r["mood"] for r in rs]), "energy": mean([r["energy"] for r in rs]),
                     "sleep": mean([r["sleep_quality"] for r in rs]), "anhedonia": mean([r["anhedonia"] for r in rs])})
    return {"days": days, "filled": sum(1 for x in days if x["n"]),
            "mean": {k: mean([x[k] for x in days]) for k in ("mood", "energy", "sleep", "anhedonia")}}


def _hhmm(x):
    if x is None:
        return None
    m = int(round(x * 60)) % (24 * 60)
    return f"{m // 60}:{m % 60:02d}"


def patient_rhythm(patient_id: str) -> dict:
    """Profil aktywności wg godziny doby lokalnej: ostatnie 7 dni vs norma (28 dni wcześniej), mapa 14 dni x 24 h
    oraz wskaźniki (środek aktywności, pierwsza/ostatnia aktywność, aktywność nocna, okno nocnego spokoju).
    Miara = odblokowania na godzinę pokrytą pomiarem. Godzina z pokryciem < 10 min = null (brak danych, nie zero)."""
    now = datetime.now(timezone.utc)
    t_base = now - timedelta(days=35)
    conn = get_db()
    rows = conn.execute(
        f"SELECT timestamp, window_seconds, unlocks, screen_time_minutes FROM {_clean_behavior_sql()} "
        "WHERE patient_id = ? AND timestamp >= ?", (patient_id, _iso_utc(t_base))).fetchall()
    conn.close()
    recent_from = now - timedelta(days=7)
    heat_from = _local_midnight(13)
    acc = {"recent": [[0.0, 0.0] for _ in range(24)], "base": [[0.0, 0.0] for _ in range(24)]}
    heat, night = {}, {}
    for r in rows:
        w = r["window_seconds"] or 0
        if w <= 0 or w > 7200:        # okna po długiej przerwie nie mają sensownego przypisania do godziny
            continue
        end = _parse_ts(r["timestamp"])
        mid = (end - timedelta(seconds=w / 2)).astimezone(LOCAL_TZ)
        h = mid.hour
        un = r["unlocks"]
        key = "recent" if end >= recent_from else "base"
        if un is not None:
            acc[key][h][0] += un
            acc[key][h][1] += w
            dkey = mid.date().isoformat()
            if mid >= heat_from:
                cell = heat.setdefault(dkey, [[0.0, 0.0] for _ in range(24)])
                cell[h][0] += un
                cell[h][1] += w
        if r["screen_time_minutes"] is not None and h < 6:
            night.setdefault(mid.date().isoformat(), 0.0)
            night[mid.date().isoformat()] += r["screen_time_minutes"]
    def prof(a):
        return [round(u / (c / 3600.0), 2) if c >= 600 else None for u, c in a]
    recent, base = prof(acc["recent"]), prof(acc["base"])
    def kpis(p):
        vals = [(h, v) for h, v in enumerate(p) if v is not None]
        if not vals:
            return {"centre": None, "first": None, "last": None, "quiet": None}
        mx = max(v for _, v in vals) or 1.0
        import math
        sx = sum(v * math.cos(2 * math.pi * (h + 0.5) / 24) for h, v in vals)
        sy = sum(v * math.sin(2 * math.pi * (h + 0.5) / 24) for h, v in vals)
        # środek aktywności = średnia KOŁOWA (doba się zawija: aktywność 10:00-02:00 nie ma środka w 6:00)
        centre = (math.atan2(sy, sx) * 24 / (2 * math.pi)) % 24 if (sx or sy) else None
        quiet = None
        low = [(p[h] is not None and p[h] < 0.15 * mx) for h in range(24)]
        best, best_start = 0, None
        for st in range(24):
            if not low[st]:
                continue
            ln = 0
            while ln < 24 and low[(st + ln) % 24]:
                ln += 1
            if ln > best:
                best, best_start = ln, st
        if best_start is not None and best >= 3:
            quiet = {"start": best_start, "end": (best_start + best) % 24, "hours": best}
        # aktywność trwa od końca okna spokoju do jego początku
        return {"centre": centre, "first": quiet["end"] if quiet else None, "last": quiet["start"] if quiet else None, "quiet": quiet}
    kr, kb = kpis(recent), kpis(base)
    rn = [v for d, v in night.items() if d >= recent_from.astimezone(LOCAL_TZ).date().isoformat()]
    bn = [v for d, v in night.items() if d < recent_from.astimezone(LOCAL_TZ).date().isoformat()]
    night_recent = round(sum(rn) / len(rn), 0) if rn else None
    night_base = round(sum(bn) / len(bn), 0) if bn else None
    heat_rows = []
    for i in range(13, -1, -1):
        d = (_local_midnight(i)).date().isoformat()
        cells = heat.get(d)
        heat_rows.append({"d": d, "v": [None if (cells is None or cells[h][1] < 600) else round(cells[h][0] / (cells[h][1] / 3600.0), 2) for h in range(24)]})
    pairs = [(r_, b_) for r_, b_ in zip(recent, base) if r_ is not None and b_ is not None]
    dev = None
    if pairs and sum(b_ for _, b_ in pairs) > 0:
        # odchylenie profilu = suma |różnic| godzina po godzinie względem sumy normy (w %), na godzinach z danymi w obu okresach
        dev = round(min(999.0, sum(abs(r_ - b_) for r_, b_ in pairs) / sum(b_ for _, b_ in pairs) * 100.0), 0)
    circ = ensure_fresh_circadian(patient_id) or {}
    return {"recent": recent, "base": base, "heat": heat_rows, "profile_deviation_pct": dev,
            "profile_shifted": None if dev is None else dev > CIRCADIAN_TOLERANCE_PCT,
            "kpis": {"centre": {"recent": _hhmm(kr["centre"]), "base": _hhmm(kb["centre"]),
                                "shift_min": None if kr["centre"] is None or kb["centre"] is None else int(round((((kr["centre"] - kb["centre"]) + 12) % 24 - 12) * 60))},
                     "first": {"recent": kr["first"], "base": kb["first"]}, "last": {"recent": kr["last"], "base": kb["last"]},
                     "night_screen_min": {"recent": night_recent, "base": night_base},
                     "quiet": {"recent": kr["quiet"], "base": kb["quiet"]}},
            "deviation_pct": circ.get("deviation_pct"), "shifted": circ.get("shifted"),
            "enough_data": any(v is not None for v in recent) and any(v is not None for v in base)}


def specialist_weekly(specialist_id: str) -> dict:
    """Przegląd tygodniowy po wszystkich aktywnych pacjentach: 7 ostatnich dób + zmiana względem 7 poprzednich."""
    conn = get_db()
    pats = [r["id"] for r in conn.execute("SELECT id FROM patients WHERE specialist_id = ? AND status = 'active'", (specialist_id,)).fetchall()]
    day_list = _trend_day_range(14)
    off_s = int(datetime.now(LOCAL_TZ).utcoffset().total_seconds())
    cutoff = _iso_utc(datetime.fromisoformat(day_list[0]).replace(tzinfo=LOCAL_TZ) - timedelta(hours=1))
    with_data = {d: set() for d in day_list}
    screen = {d: [] for d in day_list}
    calls = {d: 0 for d in day_list}
    sms = {d: 0 for d in day_list}
    sa = {d: 0 for d in day_list}
    alerts = {d: 0 for d in day_list}
    for pid in pats:
        for r in conn.execute(
                f"""SELECT date(timestamp, '{off_s:+d} seconds') AS day, SUM(window_seconds) AS cov, SUM(screen_time_minutes) AS scr,
                           SUM(COALESCE(calls_in,0) + COALESCE(calls_out,0)) AS cl, SUM(sms) AS sm
                    FROM {_clean_behavior_sql()} WHERE patient_id = ? AND timestamp >= ? GROUP BY day""", (pid, cutoff)):
            if r["day"] in with_data:
                with_data[r["day"]].add(pid)
                calls[r["day"]] += r["cl"] or 0
                sms[r["day"]] += r["sm"] or 0
                if r["scr"] is not None and (r["cov"] or 0) >= 6 * 3600:
                    screen[r["day"]].append(r["scr"] * 86400.0 / r["cov"])
        for r in conn.execute("SELECT timestamp FROM self_assessments WHERE patient_id = ? AND timestamp >= ?", (pid, cutoff)):
            d = _parse_ts(r["timestamp"]).astimezone(LOCAL_TZ).date().isoformat()
            if d in sa:
                sa[d] += 1
        for r in conn.execute("SELECT timestamp FROM phq9_responses WHERE patient_id = ? AND safety_flag = 1 AND timestamp >= ?", (pid, cutoff)):
            d = _parse_ts(r["timestamp"]).astimezone(LOCAL_TZ).date().isoformat()
            if d in alerts:
                alerts[d] += 1
    conn.close()
    def rowdata(name, key, vals, mean=False, higher_bad=None):
        cur, prev = vals[7:], vals[:7]
        def agg(v):
            v = [x for x in v if x is not None]
            if not v:
                return None
            return sum(v) / len(v) if mean else sum(v)
        a, b = agg(cur), agg(prev)
        pct = None if a is None or b in (None, 0) else round((a - b) / b * 100.0, 0)
        return {"key": key, "name": name, "values": [None if x is None else round(x) for x in cur], "cur": None if a is None else round(a),
                "prev": None if b is None else round(b), "pct": pct}
    mean_screen = [round(sum(screen[d]) / len(screen[d])) if screen[d] else None for d in day_list]
    rows = [rowdata("Pacjenci z danymi", "patients", [len(with_data[d]) for d in day_list], mean=True),
            rowdata("Wpisy samooceny", "self", [sa[d] for d in day_list]),
            rowdata("Śr. czas ekranu (min)", "screen", mean_screen, mean=True),
            rowdata("Połączenia łącznie", "calls", [calls[d] for d in day_list]),
            rowdata("SMS wysłane", "sms", [sms[d] for d in day_list]),
            rowdata("Alerty bezpieczeństwa", "alerts", [alerts[d] for d in day_list])]
    return {"days": day_list[7:], "rows": rows, "patients": len(pats)}


@app.get("/patients/{patient_id}/rhythm")
def patient_rhythm_route(patient_id: str):
    return patient_rhythm(patient_id)


@app.get("/patients/{patient_id}/series")
def patient_series_route(patient_id: str, days: int = 14):
    return patient_series(patient_id, days)


@app.get("/patients/{patient_id}/my-week")
def patient_my_week(patient_id: str):
    """Ekran pacjenta „Mój tydzień”: własna samoocena z 7 ostatnich dób (dzień po dniu) + średnie. Tylko dane samego pacjenta."""
    return self_assessment_week(patient_id)


@app.get("/patients/{patient_id}/preview")
def patient_preview(patient_id: str):
    """Podgląd dla opiekuna (i specjalisty): kafelki + szeregi dobowe. BEZ rytmu dobowego i bez samooceny/kwestionariuszy."""
    d = get_latest_data(patient_id, None)
    tiles = {k: v for k, v in d.items() if k.endswith(("_avg", "_pct", "_today")) and k.rsplit("_", 1)[0] != "circadian_deviation"}
    return {"patient_id": patient_id, "name": d.get("name"), "last_sync": d.get("last_sync"),
            "stats_computed_at": d.get("stats_computed_at"), "tiles": tiles,
            "series": patient_series(patient_id, 14), "health": {k: v for k, v in data_health(patient_id).items() if k in ("verdict", "last_sync_age_h", "coverage_today_h")}}


# ---------------------------------------------------------------------------
# USTAWIENIA KONTA SPECJALISTY (Faza 15)
# ---------------------------------------------------------------------------
def get_specialist_settings(specialist_id: str) -> dict:
    conn = get_db()
    row = conn.execute("SELECT trend_method, trend_params FROM specialist_settings WHERE specialist_id = ?",
                       (specialist_id,)).fetchone()
    conn.close()
    method, params = trend_methods.DEFAULT_METHOD, {}
    if row:
        if row["trend_method"] in trend_methods.METHODS:
            method = row["trend_method"]
        try:
            params = json.loads(row["trend_params"] or "{}")
        except Exception:
            params = {}
    return {"trend_method": method, "trend_params": trend_methods.resolve_params(method, params)}


class SpecialistSettingsRequest(BaseModel):
    trend_method: str
    trend_params: Optional[dict] = None


@app.get("/specialists/{specialist_id}/settings")
def read_specialist_settings(specialist_id: str):
    return {**get_specialist_settings(specialist_id), "methods": trend_methods.describe()}


@app.put("/specialists/{specialist_id}/settings")
def write_specialist_settings(specialist_id: str, req: SpecialistSettingsRequest):
    if req.trend_method not in trend_methods.METHODS:
        raise HTTPException(422, "Nieznana metoda")
    params = trend_methods.resolve_params(req.trend_method, req.trend_params)
    conn = get_db()
    conn.execute(
        """INSERT INTO specialist_settings (specialist_id, trend_method, trend_params, updated_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(specialist_id) DO UPDATE SET trend_method = excluded.trend_method,
             trend_params = excluded.trend_params, updated_at = excluded.updated_at""",
        (specialist_id, req.trend_method, json.dumps(params), now_iso()),
    )
    conn.commit()
    conn.close()
    return {**get_specialist_settings(specialist_id), "methods": trend_methods.describe()}

# ---------------------------------------------------------------------------
# SPECJALISTA
# ---------------------------------------------------------------------------

@app.post("/specialists/login")
def specialist_login(req: LoginRequest):
    """Porównanie ID jest celowo NIEczułe na wielkość liter (LOWER(id) = LOWER(?)) —
    np. telefon z klawiaturą, która capitalizuje pierwszą literę, albo ktoś, kto po
    prostu inaczej zapamiętał wielkość liter w ID, i tak się zaloguje. Hasło zostaje
    porównywane dokładnie (z wielkością liter) — to jest normalne dla haseł."""
    key = _login_key(req.specialist_id)
    _check_login_throttle(key)
    conn = get_db()
    row = conn.execute(
        "SELECT id, password, must_change_password FROM specialists WHERE LOWER(id) = LOWER(?)",
        (req.specialist_id.strip(),),
    ).fetchone()
    if not row or not verify_password(row["password"], req.password):
        conn.close()
        _register_login_failure(key)
        raise HTTPException(401, "Błędny login lub hasło")
    _LOGIN_FAILS.pop(key, None)
    if not is_hashed(row["password"]):
        # Konto sprzed wprowadzenia hashowania — przepisujemy hasło na hash.
        conn.execute("UPDATE specialists SET password = ? WHERE id = ?", (hash_password(req.password), row["id"]))
        conn.commit()
    conn.close()
    # Zwracamy ID tak, jak jest zapisane w bazie (kanoniczna wielkość liter) — ważne,
    # bo apka zapamiętuje to ID i używa go dalej (lista pacjentów itd.), więc musi się
    # zgadzać dokładnie z tym, co ma specialist_id w tabeli patients.
    return {
        "status": "ok",
        "specialist_id": row["id"],
        "must_change_password": bool(row["must_change_password"]),
        # token sesji — apka wysyła go w nagłówku Authorization: Bearer przy każdym żądaniu
        "token": auth.create_session(row["id"]),
    }


@app.post("/specialists/logout")
def specialist_logout(request: Request):
    """Unieważnia token sesji tej apki (np. po 5 błędnych próbach PIN-u albo wylogowaniu)."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        auth.delete_session(header[7:].strip())
    return {"status": "ok"}


@app.post("/specialists/change-password")
def change_password(req: ChangePasswordRequest):
    """Wymuszona zmiana hasła przy pierwszym logowaniu (i dostępna też później).
    Wymaga podania starego hasła — to nie jest reset, tylko zwykła zmiana przez
    zalogowanego już (must_change_password=1) użytkownika."""
    key = _login_key(req.specialist_id)
    _check_login_throttle(key)
    conn = get_db()
    row = conn.execute(
        "SELECT id, password FROM specialists WHERE LOWER(id) = LOWER(?)",
        (req.specialist_id.strip(),),
    ).fetchone()
    if not row or not verify_password(row["password"], req.old_password):
        conn.close()
        _register_login_failure(key)
        raise HTTPException(401, "Błędne obecne hasło")
    if not req.new_password or len(req.new_password) < MIN_PASSWORD_LENGTH:
        conn.close()
        raise HTTPException(400, f"Nowe hasło jest za krótkie (minimum {MIN_PASSWORD_LENGTH} znaków)")
    conn.execute(
        "UPDATE specialists SET password = ?, must_change_password = 0 WHERE id = ?",
        (hash_password(req.new_password), row["id"]),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "specialist_id": row["id"]}


@app.post("/specialists/register", dependencies=[Depends(require_admin)])
def register_specialist(req: RegisterSpecialistRequest):
    """Dodaje nowe konto specjalisty. Używane przez panel użytkowników /admin;
    wymaga zalogowania administratora (patrz require_admin)."""
    specialist_id = req.specialist_id.strip()
    if not specialist_id or not req.password:
        raise HTTPException(400, "ID i hasło nie mogą być puste")
    if len(req.password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"Hasło jest za krótkie (minimum {MIN_PASSWORD_LENGTH} znaków)")
    conn = get_db()
    # Sprawdzamy duplikat też bez rozróżniania wielkości liter — inaczej dałoby się
    # przez przypadek stworzyć "spec001" i "Spec001" jako dwa różne konta, co tylko
    # pogłębiłoby zamieszanie z wielkością liter przy logowaniu.
    existing = conn.execute("SELECT id FROM specialists WHERE LOWER(id) = LOWER(?)", (specialist_id,)).fetchone()
    if existing:
        conn.close()
        raise HTTPException(409, f"Specjalista z tym ID już istnieje (jako \"{existing['id']}\")")
    conn.execute(
        "INSERT INTO specialists (id, password) VALUES (?, ?)",
        (specialist_id, hash_password(req.password)),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "specialist_id": specialist_id}


@app.get("/specialists", dependencies=[Depends(require_admin)])
def list_specialists():
    """Lista kont specjalistów (bez haseł) — do panelu użytkowników /admin."""
    conn = get_db()
    rows = conn.execute(
        """SELECT s.id, s.password, s.must_change_password,
                  (SELECT COUNT(*) FROM patients p WHERE p.specialist_id = s.id) AS patient_count
           FROM specialists s ORDER BY s.id"""
    ).fetchall()
    conn.close()
    return [
        {
            "id": r["id"],
            "must_change_password": bool(r["must_change_password"]),
            "patient_count": r["patient_count"],
            # Ostrzeżenie w panelu: konto testowe z domyślnym, publicznie znanym hasłem.
            "default_credentials": r["id"] == "spec001" and verify_password(r["password"], "test1234"),
        }
        for r in rows
    ]


@app.delete("/specialists/{specialist_id}", dependencies=[Depends(require_admin)])
def delete_specialist(specialist_id: str):
    """Usuwa konto specjalisty (panel admina na /dashboard). Pacjentów, którzy byli
    do niego przypisani, cofamy do stanu 'pending' (specialist_id = NULL) zamiast
    zostawiać martwe odwołanie — ktoś inny musi ich świadomie przejąć, zgodnie z
    tą samą zasadą co przy pierwszym przypisaniu."""
    conn = get_db()
    row = conn.execute("SELECT id FROM specialists WHERE LOWER(id) = LOWER(?)", (specialist_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nie znaleziono specjalisty o takim ID")
    conn.execute(
        "UPDATE patients SET specialist_id = NULL, status = 'pending' WHERE specialist_id = ?",
        (row["id"],),
    )
    conn.execute("DELETE FROM specialists WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    auth.delete_sessions_for(row["id"])
    return {"status": "ok"}


@app.post("/specialists/{specialist_id}/force-password-change", dependencies=[Depends(require_admin)])
def force_password_change(specialist_id: str):
    """Admin wymusza zmianę hasła przy NASTĘPNYM logowaniu tego specjalisty
    (np. podejrzenie przejęcia konta, odejście osoby z zespołu itp.) — niezależnie
    od tego, czy to konto miało to już kiedyś za sobą."""
    conn = get_db()
    row = conn.execute("SELECT id FROM specialists WHERE LOWER(id) = LOWER(?)", (specialist_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nie znaleziono specjalisty o takim ID")
    conn.execute("UPDATE specialists SET must_change_password = 1 WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    auth.delete_sessions_for(row["id"])  # wyloguj z apek — wrócą przez logowanie i zmianę hasła
    return {"status": "ok"}


@app.get("/admin/patients", dependencies=[Depends(require_admin)])
def admin_list_patients():
    """Pełny przegląd pacjentów do panelu admina na /dashboard — w odróżnieniu od
    /specialists/{id}/patients (które widzi tylko SWOICH pacjentów), to widzi
    WSZYSTKICH, łącznie z 'pending' (jeszcze nieprzypisanymi) — potrzebne, żeby
    dozorować, czy ktoś w ogóle zajął się nowo zarejestrowanym uczestnikiem."""
    conn = get_db()
    rows = conn.execute(
        """SELECT p.id, p.name, p.status, p.specialist_id, p.last_sync,
                  (SELECT COUNT(*) FROM caregivers c WHERE c.patient_id = p.id) AS caregiver_count
           FROM patients p ORDER BY p.status ASC, p.last_sync DESC"""
    ).fetchall()
    conn.close()
    return [
        {
            "id": r["id"], "name": r["name"], "status": r["status"],
            "specialist_id": r["specialist_id"], "last_sync": r["last_sync"],
            "caregiver_count": r["caregiver_count"],
        }
        for r in rows
    ]


@app.delete("/admin/patients/{patient_id}", dependencies=[Depends(require_admin)])
def admin_delete_patient(patient_id: str):
    """Kasuje pacjenta ORAZ wszystkie powiązane dane (opiekunowie, wiadomości, dane
    behawioralne, migawki statystyk/rytmu dobowego) — celowe odstępstwo od zasady
    "architektura append-only" wspomnianej przy innych tabelach: to jest narzędzie
    porządkowe admina (np. usunięcie konta testowego), a nie coś, co dzieje się
    w normalnym przepływie badania."""
    conn = get_db()
    row = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nie znaleziono pacjenta o takim ID")
    for table in (
        "caregivers", "messages", "behavior_data",
        "patient_stats_snapshots", "patient_circadian_snapshots",
        # Dane kliniczne — wcześniej pomijane, więc "usunięcie pacjenta" zostawiało
        # w bazie jego samooceny, PHQ-9 i oceny MADRS (osierocone rekordy).
        "self_assessments", "phq9_responses", "madrs_assessments",
    ):
        conn.execute(f"DELETE FROM {table} WHERE patient_id = ?", (patient_id,))
    conn.execute("DELETE FROM push_tokens WHERE user_id = ? AND role IN ('pacjent', 'opiekun')", (patient_id,))
    conn.execute("DELETE FROM patients WHERE id = ?", (patient_id,))
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.delete("/admin/patients/{patient_id}/caregivers/{caregiver_device_id}", dependencies=[Depends(require_admin)])
def admin_remove_caregiver(patient_id: str, caregiver_device_id: str):
    """Usuwa jedno powiązanie opiekun-pacjent (np. opiekun zgubił telefon, zmiana
    osoby sprawującej opiekę itp.) — zwalnia jedno miejsce z puli caregiver_slots."""
    conn = get_db()
    conn.execute(
        "DELETE FROM caregivers WHERE patient_id = ? AND caregiver_device_id = ?",
        (patient_id, caregiver_device_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/admin/patients/{patient_id}/raw-windows.csv", dependencies=[Depends(require_admin)])
def admin_raw_windows(patient_id: str):
    """Surowe okna pomiarowe jednego pacjenta (z kolumną diag) — do diagnozy błędów pomiaru.
    NIE jest pseudonimizowane (zawiera id pacjenta) — tylko dla administratora."""
    import csv, io
    conn = get_db()
    rows = conn.execute("SELECT * FROM behavior_data WHERE patient_id = ? ORDER BY id", (patient_id,)).fetchall()
    conn.close()
    buf = io.StringIO()
    if rows:
        w = csv.writer(buf)
        w.writerow(rows[0].keys())
        for r in rows:
            w.writerow([r[k] for k in r.keys()])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="raw-windows-{patient_id[:8]}.csv"'})


@app.get("/admin/patients/{patient_id}/caregivers", dependencies=[Depends(require_admin)])
def admin_list_caregivers(patient_id: str):
    """Lista device_id opiekunów podpiętych pod danego pacjenta — do rozwijanego
    widoku w panelu admina (przycisk 'usuń' przy każdym)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT caregiver_device_id FROM caregivers WHERE patient_id = ?", (patient_id,)
    ).fetchall()
    conn.close()
    return [{"caregiver_device_id": r["caregiver_device_id"]} for r in rows]


@app.get("/specialists/{specialist_id}/patients")
def list_patients(specialist_id: str):
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, flag, last_sync FROM patients WHERE specialist_id = ?",
        (specialist_id,),
    ).fetchall()
    conn.close()
    return [{"id": r["id"], "name": r["name"], "flag": bool(r["flag"]), "last_sync": r["last_sync"]} for r in rows]


class PushRegisterRequest(BaseModel):
    role: str
    user_id: str
    token: str


class PushUnregisterRequest(BaseModel):
    token: str


@app.post("/push/register")
def push_register(req: PushRegisterRequest, request: Request):
    """Apka zgłasza swój token FCM (po instalacji, po zmianie tokenu, po zalogowaniu).
    Rola: pacjent (user_id = id pacjenta), specjalista (id specjalisty), opiekun (id
    podopiecznego). Uwaga: jak pozostałe endpointy apek — bez uwierzytelnienia (Faza 12)."""
    p = getattr(request.state, "principal", None)
    if p is not None:
        # można zgłosić token tylko dla siebie (pacjent: własne id, specjalista: własne id,
        # opiekun: pacjent, z którym jest powiązany)
        ok = p.role == req.role and (
            p.subject == req.user_id if req.role in ("pacjent", "specjalista") else
            auth._caregiver_linked(get_db(), p.subject, req.user_id)
        )
        if not ok:
            raise HTTPException(403, "Nie można rejestrować push dla innego użytkownika")
    try:
        push.register_token(req.role, req.user_id.strip(), req.token.strip())
    except ValueError:
        raise HTTPException(400, "Nieprawidłowe dane rejestracji push")
    return {"status": "ok"}


@app.post("/push/unregister")
def push_unregister(req: PushUnregisterRequest):
    push.unregister_token(req.token.strip())
    return {"status": "ok"}


@app.get("/admin/push-status", dependencies=[Depends(require_admin)])
def admin_push_status():
    return {"configured": push.configured(), "tokens": push.token_counts()}


@app.get("/specialists/{specialist_id}/unassigned-patients")
def list_unassigned_patients(specialist_id: str):
    """Pacjenci, którzy uruchomili apkę, ale nie mają jeszcze specjalisty (status 'pending')
    — żeby specjalista mógł wybrać ID z listy zamiast je przepisywać. Zwraca tylko
    ID i czas rejestracji, żadnych danych."""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, last_sync FROM patients WHERE (specialist_id IS NULL OR specialist_id = '') "
        "AND status = 'pending' ORDER BY last_sync DESC LIMIT 50"
    ).fetchall()
    conn.close()
    return [{"id": r["id"], "registered_at": r["last_sync"]} for r in rows]


@app.post("/specialists/{specialist_id}/patients")
def add_patient(specialist_id: str, req: AddPatientRequest):
    """Specjalista przypisuje pacjenta do siebie. To jest jednocześnie moment AKTYWACJI
    konta pacjenta (status 'pending' -> 'active') — przed tym pacjent nie może wysyłać
    danych (patrz send_behavior_data), bo kwestie zgód/umowy i odpowiedzialności za
    tego uczestnika nie są jeszcze formalnie ustalone."""
    conn = get_db()
    row = conn.execute("SELECT id FROM patients WHERE id = ?", (req.patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Pacjent o takim ID jeszcze nie zarejestrował się w systemie (nie uruchomił apki)")
    conn.execute(
        "UPDATE patients SET specialist_id = ?, status = 'active' WHERE id = ?",
        (specialist_id, req.patient_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.patch("/specialists/{specialist_id}/patients/{patient_id}")
def update_patient(specialist_id: str, patient_id: str, req: UpdatePatientRequest):
    conn = get_db()
    if req.name is not None:
        conn.execute("UPDATE patients SET name = ? WHERE id = ?", (req.name, patient_id))
    if req.caregiver_slots is not None:
        conn.execute("UPDATE patients SET caregiver_slots = ? WHERE id = ?", (req.caregiver_slots, patient_id))
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/patients/{patient_id}/caregivers/count")
def caregiver_count(patient_id: str):
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) c FROM caregivers WHERE patient_id = ?", (patient_id,)).fetchone()
    slots = conn.execute("SELECT caregiver_slots FROM patients WHERE id = ?", (patient_id,)).fetchone()
    conn.close()
    return {"current": row["c"], "slots": slots["caregiver_slots"] if slots else 0}


@app.post("/patients/{patient_id}/contact")
def specialist_contact_patient(patient_id: str):
    """Specjalista inicjuje kontakt z pacjentem (po lokalnym potwierdzeniu w apce)."""
    conn = get_db()
    row = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    cur = conn.execute(
        "INSERT INTO messages (patient_id, direction, status, created_at) VALUES (?, 'to_patient', 'pending', ?)",
        (patient_id, now_iso()),
    )
    message_id = cur.lastrowid
    conn.commit()
    conn.close()
    push.notify("pacjent", patient_id, {"type": "contact", "message_id": message_id},
                dedupe_key=f"contact:{message_id}")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# OPIEKUN
# ---------------------------------------------------------------------------

@app.post("/caregivers/add")
def caregiver_add_patient(req: CaregiverAddRequest, request: Request):
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.subject != req.caregiver_device_id:
        raise HTTPException(403, "Identyfikator urządzenia nie zgadza się z tokenem")
    conn = get_db()
    patient = conn.execute("SELECT caregiver_slots FROM patients WHERE id = ?", (req.patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nie znaleziono pacjenta o takim ID")
    if patient["caregiver_slots"] <= 0:
        conn.close()
        raise HTTPException(403, "Specjalista nie zezwolił jeszcze na dodanie opiekunów dla tego pacjenta")
    current = conn.execute(
        "SELECT COUNT(*) c FROM caregivers WHERE patient_id = ?", (req.patient_id,)
    ).fetchone()["c"]
    if current >= patient["caregiver_slots"]:
        conn.close()
        raise HTTPException(403, "Limit opiekunów dla tego pacjenta został już osiągnięty")
    conn.execute(
        "INSERT OR IGNORE INTO caregivers (patient_id, caregiver_device_id) VALUES (?, ?)",
        (req.patient_id, req.caregiver_device_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.post("/patients/{patient_id}/contact-specialist")
def caregiver_contact_specialist(patient_id: str):
    """Opiekun inicjuje kontakt ze specjalistą -> pacjent dostaje '!' na liście specjalisty."""
    conn = get_db()
    row = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nieznany pacjent")
    conn.execute("UPDATE patients SET flag = 1 WHERE id = ?", (patient_id,))
    cur = conn.execute(
        "INSERT INTO messages (patient_id, direction, status, created_at) VALUES (?, 'to_specialist', 'pending', ?)",
        (patient_id, now_iso()),
    )
    message_id = cur.lastrowid
    spec_row = conn.execute("SELECT specialist_id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    conn.commit()
    conn.close()
    if spec_row and spec_row["specialist_id"]:
        push.notify("specjalista", spec_row["specialist_id"],
                    {"type": "contact_request", "patient_id": patient_id},
                    dedupe_key=f"cgcontact:{message_id}")
    return {"status": "ok"}


@app.post("/specialists/{specialist_id}/patients/{patient_id}/clear-flag")
def clear_flag(specialist_id: str, patient_id: str):
    """Specjalista klika wykrzyknik przy pacjencie i wybiera 'Podjęto działania' —
    zdejmujemy flagę ORAZ zapisujemy, kiedy to się stało (last_action_at), żeby
    można było to pokazać w szczegółach pacjenta."""
    conn = get_db()
    conn.execute(
        "UPDATE patients SET flag = 0, last_action_at = ? WHERE id = ?",
        (now_iso(), patient_id),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/health")
def health():
    return {"status": "ok", "time": now_iso()}


# ---------------------------------------------------------------------------
# DASHBOARD — podgląd podpiętych urządzeń w czasie rzeczywistym
# ---------------------------------------------------------------------------

@app.get("/api/devices", dependencies=[Depends(require_admin)])
def api_devices():
    """Lista wszystkich urządzeń, które kiedykolwiek odezwały się do serwera,
    posortowana od najświeżej aktywności. Używane przez /dashboard (polling co 2s)."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM devices ORDER BY last_seen DESC").fetchall()
    conn.close()

    now = datetime.now(timezone.utc)
    result = []
    for r in rows:
        try:
            last_seen_dt = datetime.fromisoformat(r["last_seen"])
            seconds_ago = int((now - last_seen_dt).total_seconds())
        except Exception:
            seconds_ago = None
        result.append({
            "device_id": r["device_id"],
            "role": r["role"],
            "model": r["model"],
            "mac_address": r["mac_address"],
            "ip_address": r["ip_address"],
            "last_endpoint": r["last_endpoint"],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "seconds_ago": seconds_ago,
            "online": seconds_ago is not None and seconds_ago < 60,
        })
    return result


@app.get("/api/logs", dependencies=[Depends(require_admin)])
def api_logs():
    """Ostatnie 300 zapytań do serwera, najnowsze pierwsze. Używane przez /dashboard."""
    return list(LOG_BUFFER)


# ---------------------------------------------------------------------------
# PANELE WWW — dwie osobne strony (obie za logowaniem administratora):
#   /dashboard — monitoring serwera: adres, logi żądań na żywo, podpięte urządzenia
#   /admin     — zarządzanie użytkownikami: dodawanie i operacje na specjalistach,
#                pacjentach (przypisanie/odpięcie/usunięcie) i ich opiekunach
# ---------------------------------------------------------------------------

class ResetPasswordRequest(BaseModel):
    new_password: str


class AssignPatientRequest(BaseModel):
    specialist_id: str


@app.post("/admin/specialists/{specialist_id}/reset-password", dependencies=[Depends(require_admin)])
def admin_reset_specialist_password(specialist_id: str, req: ResetPasswordRequest):
    """Administrator ustawia nowe hasło specjaliście (np. zapomniał hasła) — z
    wymuszeniem zmiany przy najbliższym logowaniu, więc admin nie zna hasła na stałe."""
    if len(req.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"Hasło jest za krótkie (minimum {MIN_PASSWORD_LENGTH} znaków)")
    conn = get_db()
    row = conn.execute("SELECT id FROM specialists WHERE LOWER(id) = LOWER(?)", (specialist_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Nie znaleziono specjalisty o takim ID")
    conn.execute(
        "UPDATE specialists SET password = ?, must_change_password = 1 WHERE id = ?",
        (hash_password(req.new_password), row["id"]),
    )
    conn.commit()
    conn.close()
    _LOGIN_FAILS.pop(_login_key(row["id"]), None)
    auth.delete_sessions_for(row["id"])
    return {"status": "ok"}


@app.post("/admin/patients/{patient_id}/assign", dependencies=[Depends(require_admin)])
def admin_assign_patient(patient_id: str, req: AssignPatientRequest):
    """Przypisuje pacjenta do wskazanego specjalisty (albo zmienia przypisanie) i
    aktywuje jego konto — to samo, co robi specjalista w apce, tylko z panelu."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nie znaleziono pacjenta o takim ID")
    spec = conn.execute("SELECT id FROM specialists WHERE LOWER(id) = LOWER(?)", (req.specialist_id.strip(),)).fetchone()
    if not spec:
        conn.close()
        raise HTTPException(404, "Nie znaleziono specjalisty o takim ID")
    conn.execute("UPDATE patients SET specialist_id = ?, status = 'active' WHERE id = ?", (spec["id"], patient_id))
    conn.commit()
    conn.close()
    return {"status": "ok", "specialist_id": spec["id"]}


@app.post("/admin/patients/{patient_id}/unassign", dependencies=[Depends(require_admin)])
def admin_unassign_patient(patient_id: str):
    """Odpina pacjenta od specjalisty i cofa go do stanu 'pending' (apka pacjenta
    przestaje wysyłać dane, dopóki ktoś go znów nie przypisze)."""
    conn = get_db()
    patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
    if not patient:
        conn.close()
        raise HTTPException(404, "Nie znaleziono pacjenta o takim ID")
    conn.execute("UPDATE patients SET specialist_id = NULL, status = 'pending' WHERE id = ?", (patient_id,))
    conn.commit()
    conn.close()
    return {"status": "ok"}


_PANEL_CSS = r"""
  :root { color-scheme: light dark; }
  body { font-family: -apple-system, Segoe UI, Roboto, sans-serif; margin: 0; padding: 0;
         background: #f4f5f7; color: #1a1a1a; }
  .nav { background: #0a5a62; padding: 0 24px; display: flex; align-items: center; gap: 4px; }
  .nav .brand { color: #7dd3fc; font-weight: 700; font-size: 14px; margin-right: 20px; padding: 14px 0; }
  .nav a { color: #ccc; text-decoration: none; font-size: 13px; padding: 14px 14px; border-bottom: 3px solid transparent; }
  .nav a:hover { color: white; }
  .nav a.active { color: white; border-bottom-color: #7dd3fc; }
  .nav .logout { margin-left: auto; background: transparent; border: 1px solid #7dd3fc; color: #e0f7fa; padding: 6px 14px; }
  .page { padding: 24px; max-width: 1200px; margin: 0 auto; }
  h2 { font-size: 15px; margin: 0 0 4px; }
  .banner { background: #0a5a62; color: white; padding: 16px 20px; border-radius: 10px; margin-bottom: 24px; }
  .banner .ip { font-family: ui-monospace, monospace; font-size: 22px; font-weight: 700; color: #7dd3fc; letter-spacing: 0.5px; }
  .banner .label { font-size: 12px; color: #aaa; text-transform: uppercase; letter-spacing: 0.5px; }
  section { margin-bottom: 28px; }
  .sub { color: #666; font-size: 13px; margin-bottom: 12px; }
  table { width: 100%; border-collapse: collapse; background: white; border-radius: 8px;
          overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
  th, td { text-align: left; padding: 8px 14px; font-size: 13px; border-bottom: 1px solid #eee; vertical-align: middle; }
  th { background: #fafafa; color: #555; font-weight: 600; text-transform: uppercase; font-size: 11px; }
  tr:last-child td { border-bottom: none; }
  .role { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; }
  .role-pacjent { background: #e3f2fd; color: #1565c0; }
  .role-specjalista { background: #f3e5f5; color: #6a1b9a; }
  .role-opiekun { background: #e8f5e9; color: #2e7d32; }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
  .dot-online { background: #2e7d32; }
  .dot-offline { background: #bbb; }
  .mono { font-family: ui-monospace, monospace; font-size: 12px; color: #444; }
  .empty { padding: 40px; text-align: center; color: #888; background: white; border-radius: 8px; }
  .muted { color: #999; }
  .status-ok { color: #2e7d32; font-weight: 600; }
  .status-err { color: #c62828; font-weight: 600; }
  .logs-table { max-height: 520px; overflow-y: auto; display: block; }
  .panel { background: white; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); padding: 16px 20px; }
  .panel input, .toolbar input, .toolbar select, td select { padding: 7px 10px; font-size: 13px; border: 1px solid #ddd; border-radius: 6px; box-sizing: border-box; }
  .form-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  .form-row input { flex: 1; min-width: 160px; }
  button { background: #0a5a62; color: white; border: none; padding: 8px 16px; border-radius: 6px; font-size: 13px; cursor: pointer; }
  button:hover { background: #2a2a4a; }
  button.secondary { background: #eee; color: #333; }
  button.secondary:hover { background: #ddd; }
  .form-msg { font-size: 12px; margin-top: 8px; min-height: 16px; }
  .form-msg.ok { color: #2e7d32; }
  .form-msg.err { color: #c62828; }
  .status-chip { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; }
  .status-pending { background: #fff3e0; color: #e65100; }
  .status-active { background: #e8f5e9; color: #2e7d32; }
  .btn-sm { background: #eee; color: #333; border: none; padding: 4px 10px; border-radius: 6px; font-size: 11px; cursor: pointer; margin-right: 4px; }
  .btn-sm:hover { background: #ddd; }
  .btn-danger { background: #ffebee; color: #c62828; }
  .btn-danger:hover { background: #ffcdd2; }
  .btn-warn { background: #fff3e0; color: #e65100; }
  .btn-warn:hover { background: #ffe0b2; }
  .tabs { display: flex; gap: 8px; margin-bottom: 20px; }
  .tab { background: white; color: #333; border: 1px solid #ddd; padding: 8px 18px; border-radius: 20px; font-size: 13px; cursor: pointer; }
  .tab.active { background: #0a5a62; color: white; border-color: #0a5a62; }
  .toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
  .toolbar input { min-width: 240px; }
  .stats { display: flex; gap: 12px; margin-bottom: 14px; flex-wrap: wrap; }
  .stat { background: white; border-radius: 8px; padding: 10px 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); font-size: 12px; color: #666; }
  .stat b { display: block; font-size: 20px; color: #1a1a1a; }
  .warn-banner { background: #fff3e0; color: #8a4b00; border: 1px solid #ffcc80; border-radius: 8px; padding: 10px 14px; font-size: 13px; margin-bottom: 14px; }
  .sub-row td { background: #fafafa; }
  .copy { cursor: pointer; }
  .copy:hover { text-decoration: underline; }
"""

_COMMON_JS = r"""
function escapeHtml(s) {
  return (s === null || s === undefined ? "" : String(s)).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function fmtAgo(sec) {
  if (sec === null || sec === undefined) return "—";
  if (sec < 5) return "przed chwilą";
  if (sec < 60) return sec + " s temu";
  if (sec < 3600) return Math.floor(sec / 60) + " min temu";
  return Math.floor(sec / 3600) + " godz. temu";
}
function fmtTime(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleTimeString("pl-PL");
}
function fmtDateTime(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("pl-PL");
}
async function adminLogout() {
  try { await fetch("/admin/logout", { method: "POST", headers: { "X-Admin": "1" } }); } catch (e) {}
  location.href = "/admin/login";
}
"""


def _render_panel_page(title: str, active: str, body: str, script: str, server_url: str) -> str:
    nav = (
        '<div class="nav"><span class="brand">DEPRESS-SENSE</span>'
        f'<a href="/dashboard" class="{"active" if active == "dashboard" else ""}">Monitoring serwera</a>'
        f'<a href="/admin" class="{"active" if active == "admin" else ""}">Użytkownicy</a>'
        + ('<button class="logout" onclick="adminLogout()">Wyloguj</button>' if ADMIN_PASSWORD else "")
        + '</div>'
    )
    return (
        '<!DOCTYPE html><html lang="pl"><head><meta charset="utf-8">'
        f"<title>{title}</title>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<style>{_PANEL_CSS}</style></head><body>{nav}"
        f'<div class="page">{body}</div><script>{_COMMON_JS}{script}</script></body></html>'
    ).replace("__SERVER_URL__", escape_html(server_url))


def escape_html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _public_server_url(request: Request) -> str:
    if PUBLIC_URL:
        # Serwer zewnętrzny — pokazujemy prawdziwy publiczny adres, a nie lokalny IP
        # kontenera (który i tak byłby bezużyteczny dla kogokolwiek spoza hosta).
        return PUBLIC_URL.rstrip("/")
    ip = get_local_ip()
    server_info = request.scope.get("server")
    port = server_info[1] if server_info and server_info[1] else os.environ.get("PORT", "8000")
    return f"http://{ip}:{port}"


_DASHBOARD_BODY = r"""
  <div class="banner">
    <div class="label">Serwer DEPRESS-SENSE działa pod adresem</div>
    <div class="ip">__SERVER_URL__</div>
    <div class="label" style="margin-top: 6px;">Adres jest zaszyty na stałe w kodzie wszystkich 3 apek — nie trzeba go nigdzie wpisywać.
      Zarządzanie kontami: zakładka „Użytkownicy”.</div>
  </div>
  <section>
    <h2>Logi żądań (na żywo)</h2>
    <div class="sub">Każde zapytanie trafiające do serwera. Odświeża się co 2 sekundy.</div>
    <div id="logs">Ładowanie...</div>
  </section>
  <section>
    <h2>Podpięte urządzenia</h2>
    <div class="sub">„Online” = kontakt w ciągu ostatnich 60 sekund.</div>
    <div id="devices">Ładowanie...</div>
  </section>
"""

_DASHBOARD_JS = r"""
async function refreshLogs() {
  const el = document.getElementById("logs");
  let logs;
  try { logs = await (await fetch("/api/logs")).json(); }
  catch (e) { el.innerHTML = '<div class="empty">Błąd połączenia z serwerem.</div>'; return; }
  if (!Array.isArray(logs)) { el.innerHTML = '<div class="empty">' + escapeHtml(logs.detail || "Brak dostępu.") + '</div>'; return; }
  if (logs.length === 0) { el.innerHTML = '<div class="empty">Jeszcze żadnych zapytań.</div>'; return; }
  let html = '<div class="logs-table"><table><thead><tr><th>Godzina</th><th>Metoda</th><th>Ścieżka</th><th>Status</th><th>Adres IP</th><th>Czas</th></tr></thead><tbody>';
  for (const l of logs) {
    const statusClass = l.status && l.status < 400 ? "status-ok" : "status-err";
    html += '<tr><td class="mono">' + fmtTime(l.time) + '</td><td class="mono">' + escapeHtml(l.method) +
      '</td><td class="mono">' + escapeHtml(l.path) + '</td><td class="mono ' + statusClass + '">' + escapeHtml(l.status ?? "błąd") +
      '</td><td class="mono muted">' + escapeHtml(l.ip) + '</td><td class="mono muted">' + l.duration_ms + ' ms</td></tr>';
  }
  el.innerHTML = html + '</tbody></table></div>';
}
async function refreshDevices() {
  const el = document.getElementById("devices");
  let devices;
  try { devices = await (await fetch("/api/devices")).json(); }
  catch (e) { el.innerHTML = '<div class="empty">Błąd połączenia z serwerem.</div>'; return; }
  if (!Array.isArray(devices)) { el.innerHTML = '<div class="empty">' + escapeHtml(devices.detail || "Brak dostępu.") + '</div>'; return; }
  if (devices.length === 0) { el.innerHTML = '<div class="empty">Żadne urządzenie jeszcze się nie odezwało.<br>Uruchom apkę Pacjent, Specjalista albo Opiekun.</div>'; return; }
  let html = '<table><thead><tr><th></th><th>Rola</th><th>Device ID</th><th>Model</th><th>Adres IP</th><th>MAC</th><th>Ostatni kontakt</th><th>Ostatnia akcja</th></tr></thead><tbody>';
  for (const d of devices) {
    html += '<tr><td><span class="dot ' + (d.online ? "dot-online" : "dot-offline") + '"></span></td>' +
      '<td><span class="role role-' + escapeHtml(d.role) + '">' + escapeHtml(d.role) + '</span></td>' +
      '<td class="mono">' + escapeHtml(d.device_id.slice(0, 8)) + '…</td><td>' + escapeHtml(d.model) + '</td>' +
      '<td class="mono">' + escapeHtml(d.ip_address) + '</td><td class="mono muted">' + escapeHtml(d.mac_address) + '</td>' +
      '<td>' + fmtAgo(d.seconds_ago) + '</td><td class="mono muted">' + escapeHtml(d.last_endpoint) + '</td></tr>';
  }
  el.innerHTML = html + '</tbody></table>';
}
function refreshAll() { refreshLogs(); refreshDevices(); }
refreshAll();
setInterval(refreshAll, 2000);
"""

_ADMIN_BODY = r"""
  <div class="tabs">
    <button class="tab active" data-tab="specialists">Specjaliści</button>
    <button class="tab" data-tab="patients">Pacjenci i opiekunowie</button>
  </div>

  <div id="tab-specialists">
    <section>
      <h2>Dodaj specjalistę</h2>
      <div class="sub">ID + hasło startowe do logowania w apce Specjalisty (min. 8 znaków). Nowe konto wymusza zmianę hasła przy pierwszym logowaniu.</div>
      <div class="panel">
        <div class="form-row">
          <input id="spec-id" type="text" placeholder="ID specjalisty (np. jkowalski)" autocomplete="off">
          <input id="spec-password" type="text" placeholder="Hasło startowe (min. 8 znaków)" autocomplete="off">
          <button class="secondary" id="gen-password" type="button">Generuj hasło</button>
          <button id="add-specialist" type="button">Dodaj specjalistę</button>
        </div>
        <div id="spec-msg" class="form-msg"></div>
      </div>
    </section>
    <section>
      <h2>Konta specjalistów</h2>
      <div id="specialists-warning"></div>
      <div id="specialists-list">Ładowanie...</div>
    </section>
  </div>

  <div id="tab-patients" style="display:none">
    <section>
      <h2>Eksport badawczy (pseudonimizowany)</h2>
      <div class="sub">Paczka danych (ZIP z CSV) bez imion, ID i dat kalendarzowych oraz osobny plik klucza (kod ↔ ID/nazwa).
        <b>Nie przechowuj ich razem.</b> Wymaga ustawionej zmiennej <code>DEPRESS_SENSE_PSEUDONYM_KEY</code> na serwerze.</div>
      <div class="panel"><div class="form-row">
        <a href="/admin/export/research.zip"><button type="button">Dane (ZIP/CSV)</button></a> <a href="/admin/export/research.sqlite"><button type="button">Dane (SQLite)</button></a> <a href="/admin/export/research.sql"><button type="button">Dane (.sql)</button></a>
        <a href="/admin/export/key.csv"><button class="secondary" type="button">Pobierz plik klucza (CSV)</button></a>
      </div></div>
    </section>
    <section>
      <h2>Pacjenci</h2>
      <div class="sub">Wszyscy zarejestrowani uczestnicy. „Oczekuje” = jeszcze nieprzypisany do żadnego specjalisty — apka pacjenta nie wysyła wtedy danych.
        Wybierz specjalistę z listy, aby przypisać (i aktywować) pacjenta; „— brak —” odpina go.</div>
      <div class="stats" id="patient-stats"></div>
      <div class="toolbar">
        <input id="patient-search" type="search" placeholder="Szukaj po ID, nazwie lub specjaliście…">
        <select id="patient-filter">
          <option value="all">Wszyscy</option>
          <option value="pending">Tylko oczekujący</option>
          <option value="active">Tylko aktywni</option>
        </select>
        <button class="secondary" id="patients-refresh" type="button">Odśwież</button>
      </div>
      <div id="admin-patients">Ładowanie...</div>
    </section>
  </div>
"""

_ADMIN_JS = r"""
let specialists = [];
let patients = [];
const openCaregivers = new Set();

async function call(method, path, body) {
  const opts = { method, headers: { "X-Admin": "1" } };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  try {
    const resp = await fetch(path, opts);
    if (resp.status === 401) { location.href = "/admin/login"; }
    let data = null;
    try { data = await resp.json(); } catch (e) {}
    return { ok: resp.ok, status: resp.status, data };
  } catch (e) {
    return { ok: false, status: 0, data: { detail: "Brak połączenia z serwerem." } };
  }
}
function errText(r) { return (r.data && r.data.detail) || ("Błąd (kod " + r.status + ")."); }

// --- zakładki
document.querySelectorAll(".tab").forEach(btn => btn.addEventListener("click", () => showTab(btn.dataset.tab)));
function showTab(name) {
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.getElementById("tab-specialists").style.display = name === "specialists" ? "" : "none";
  document.getElementById("tab-patients").style.display = name === "patients" ? "" : "none";
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
}

// --- specjaliści
async function refreshSpecialists() {
  const el = document.getElementById("specialists-list");
  const r = await call("GET", "/specialists");
  if (!r.ok) { el.innerHTML = '<div class="empty">' + escapeHtml(errText(r)) + '</div>'; return; }
  specialists = r.data;
  document.getElementById("specialists-warning").innerHTML = specialists.some(s => s.default_credentials)
    ? '<div class="warn-banner">⚠ Konto testowe <b>spec001</b> nadal ma domyślne, publicznie znane hasło. Zresetuj je albo usuń to konto, zanim serwer zacznie obsługiwać realnych uczestników.</div>' : "";
  if (specialists.length === 0) { el.innerHTML = '<div class="empty">Żadnego konta specjalisty.</div>'; renderPatients(); return; }
  let html = '<table><thead><tr><th>ID</th><th>Pacjenci</th><th>Hasło</th><th>Akcje</th></tr></thead><tbody>';
  for (const s of specialists) {
    html += '<tr><td class="mono">' + escapeHtml(s.id) + '</td><td>' + s.patient_count + '</td><td>' +
      (s.must_change_password ? '<span class="status-chip status-pending">wymagana zmiana</span>' : '<span class="status-chip status-active">ustawione</span>') +
      '</td><td>' +
      '<button class="btn-sm" data-action="reset-pw" data-id="' + escapeHtml(s.id) + '">Ustaw nowe hasło</button>' +
      '<button class="btn-sm btn-warn" data-action="force-pw" data-id="' + escapeHtml(s.id) + '">Wymuś zmianę hasła</button>' +
      '<button class="btn-sm btn-danger" data-action="delete-spec" data-id="' + escapeHtml(s.id) + '">Usuń</button></td></tr>';
  }
  el.innerHTML = html + '</tbody></table>';
  renderPatients();
}

function randomPassword() {
  const chars = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const bytes = new Uint32Array(14);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, b => chars[b % chars.length]).join("");
}
document.getElementById("gen-password").addEventListener("click", () => { document.getElementById("spec-password").value = randomPassword(); });
document.getElementById("add-specialist").addEventListener("click", async () => {
  const idEl = document.getElementById("spec-id"), pwEl = document.getElementById("spec-password"), msgEl = document.getElementById("spec-msg");
  const id = idEl.value.trim(), password = pwEl.value;
  msgEl.className = "form-msg";
  if (!id || !password) { msgEl.textContent = "Podaj ID i hasło."; msgEl.className = "form-msg err"; return; }
  const r = await call("POST", "/specialists/register", { specialist_id: id, password });
  if (r.ok) {
    msgEl.textContent = 'Dodano konto „' + id + '”. Hasło startowe: ' + password + ' (przekaż je specjaliście — przy pierwszym logowaniu będzie musiał je zmienić).';
    msgEl.className = "form-msg ok";
    idEl.value = ""; pwEl.value = "";
    refreshSpecialists();
  } else { msgEl.textContent = errText(r); msgEl.className = "form-msg err"; }
});

// --- pacjenci
async function refreshPatients() {
  const el = document.getElementById("admin-patients");
  const r = await call("GET", "/admin/patients");
  if (!r.ok) { el.innerHTML = '<div class="empty">' + escapeHtml(errText(r)) + '</div>'; return; }
  patients = r.data;
  renderPatients();
}

function renderPatients() {
  const el = document.getElementById("admin-patients");
  const active = patients.filter(p => p.status === "active").length;
  document.getElementById("patient-stats").innerHTML =
    '<div class="stat"><b>' + patients.length + '</b>wszyscy</div>' +
    '<div class="stat"><b>' + active + '</b>aktywni</div>' +
    '<div class="stat"><b>' + (patients.length - active) + '</b>oczekujący</div>' +
    '<div class="stat"><b>' + patients.reduce((a, p) => a + p.caregiver_count, 0) + '</b>opiekunów łącznie</div>';
  const q = document.getElementById("patient-search").value.trim().toLowerCase();
  const filter = document.getElementById("patient-filter").value;
  const rows = patients.filter(p =>
    (filter === "all" || p.status === filter) &&
    (!q || [p.id, p.name, p.specialist_id].some(v => (v || "").toLowerCase().includes(q))));
  if (patients.length === 0) { el.innerHTML = '<div class="empty">Żaden pacjent jeszcze się nie zarejestrował.</div>'; return; }
  if (rows.length === 0) { el.innerHTML = '<div class="empty">Brak pacjentów spełniających filtr.</div>'; return; }
  let html = '<table><thead><tr><th>ID pacjenta</th><th>Nazwa</th><th>Status</th><th>Specjalista</th><th>Ostatnia sync.</th><th>Opiekunowie</th><th>Akcje</th></tr></thead><tbody>';
  for (const p of rows) {
    const options = ['<option value="">— brak —</option>'].concat(specialists.map(s =>
      '<option value="' + escapeHtml(s.id) + '"' + (s.id === p.specialist_id ? " selected" : "") + '>' + escapeHtml(s.id) + '</option>')).join("");
    html += '<tr><td class="mono copy" title="Kliknij, aby skopiować" data-action="copy" data-id="' + escapeHtml(p.id) + '">' + escapeHtml(p.id.slice(0, 13)) + '…</td>' +
      '<td>' + escapeHtml(p.name || "—") + '</td>' +
      '<td>' + (p.status === "active" ? '<span class="status-chip status-active">aktywny</span>' : '<span class="status-chip status-pending">oczekuje</span>') + '</td>' +
      '<td><select data-assign="' + escapeHtml(p.id) + '">' + options + '</select></td>' +
      '<td>' + fmtDateTime(p.last_sync) + '</td>' +
      '<td>' + p.caregiver_count + (p.caregiver_count > 0 ? ' <button class="btn-sm" data-action="toggle-cg" data-id="' + escapeHtml(p.id) + '">' + (openCaregivers.has(p.id) ? "ukryj" : "zarządzaj") + '</button>' : '') + '</td>' +
      '<td><button class="btn-sm btn-danger" data-action="delete-patient" data-id="' + escapeHtml(p.id) + '">Usuń pacjenta</button></td></tr>';
    if (openCaregivers.has(p.id)) html += '<tr class="sub-row"><td colspan="7" id="cg-' + escapeHtml(p.id) + '">Ładowanie opiekunów…</td></tr>';
  }
  el.innerHTML = html + '</tbody></table>';
  for (const id of openCaregivers) loadCaregivers(id);
}

async function loadCaregivers(patientId) {
  const cell = document.getElementById("cg-" + patientId);
  if (!cell) return;
  const r = await call("GET", "/admin/patients/" + encodeURIComponent(patientId) + "/caregivers");
  if (!r.ok) { cell.textContent = errText(r); return; }
  if (r.data.length === 0) { cell.textContent = "Ten pacjent nie ma opiekunów."; return; }
  cell.innerHTML = 'Opiekunowie (device ID): ' + r.data.map(c =>
    '<span class="mono">' + escapeHtml(c.caregiver_device_id) + '</span> <button class="btn-sm btn-danger" data-action="remove-cg" data-id="' + escapeHtml(patientId) +
    '" data-cg="' + escapeHtml(c.caregiver_device_id) + '">Odłącz</button>').join(" &nbsp; ");
}

document.getElementById("patient-search").addEventListener("input", renderPatients);
document.getElementById("patient-filter").addEventListener("change", renderPatients);
document.getElementById("patients-refresh").addEventListener("click", refreshPatients);

document.addEventListener("change", async (ev) => {
  const sel = ev.target.closest("select[data-assign]");
  if (!sel) return;
  const patientId = sel.dataset.assign;
  const r = sel.value
    ? await call("POST", "/admin/patients/" + encodeURIComponent(patientId) + "/assign", { specialist_id: sel.value })
    : await call("POST", "/admin/patients/" + encodeURIComponent(patientId) + "/unassign");
  if (!r.ok) alert(errText(r));
  await refreshPatients();
  refreshSpecialists();
});

// --- akcje przyciskowe (delegacja zdarzeń)
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  const id = btn.dataset.id;
  switch (btn.dataset.action) {
    case "copy":
      try { await navigator.clipboard.writeText(id); btn.textContent = "skopiowano ✓"; setTimeout(renderPatients, 900); } catch (e) { prompt("ID pacjenta:", id); }
      break;
    case "force-pw":
      if (!confirm('Wymusić zmianę hasła dla „' + id + '” przy następnym logowaniu?')) return;
      { const r = await call("POST", "/specialists/" + encodeURIComponent(id) + "/force-password-change"); if (!r.ok) alert(errText(r)); }
      refreshSpecialists(); break;
    case "reset-pw": {
      const suggestion = randomPassword();
      const pw = prompt('Nowe hasło dla „' + id + '” (min. 8 znaków; przy logowaniu zostanie wymuszona jego zmiana):', suggestion);
      if (!pw) return;
      const r = await call("POST", "/admin/specialists/" + encodeURIComponent(id) + "/reset-password", { new_password: pw });
      alert(r.ok ? 'Hasło ustawione. Przekaż je specjaliście: ' + pw : errText(r));
      refreshSpecialists(); break;
    }
    case "delete-spec":
      if (!confirm('Usunąć konto specjalisty „' + id + '”? Jego pacjenci wrócą do stanu „oczekuje”.')) return;
      { const r = await call("DELETE", "/specialists/" + encodeURIComponent(id)); if (!r.ok) alert(errText(r)); }
      await refreshPatients(); refreshSpecialists(); break;
    case "delete-patient":
      if (!confirm('Usunąć pacjenta ' + id + ' i WSZYSTKIE jego dane (pomiary, samooceny, PHQ-9, MADRS, opiekunowie)? Operacja jest nieodwracalna.')) return;
      { const r = await call("DELETE", "/admin/patients/" + encodeURIComponent(id)); if (!r.ok) alert(errText(r)); }
      openCaregivers.delete(id);
      await refreshPatients(); refreshSpecialists(); break;
    case "toggle-cg":
      if (openCaregivers.has(id)) openCaregivers.delete(id); else openCaregivers.add(id);
      renderPatients(); break;
    case "remove-cg":
      if (!confirm('Odłączyć tego opiekuna od pacjenta?')) return;
      { const r = await call("DELETE", "/admin/patients/" + encodeURIComponent(id) + "/caregivers/" + encodeURIComponent(btn.dataset.cg)); if (!r.ok) alert(errText(r)); }
      await refreshPatients(); break;
  }
});

showTab(location.hash === "#patients" ? "patients" : "specialists");
refreshSpecialists().then(refreshPatients);
// Odświeżanie w tle co 15 s — pomijane, gdy admin akurat wybiera coś z listy/pisze w polu.
setInterval(() => {
  const a = document.activeElement;
  if (a && (a.tagName === "SELECT" || a.tagName === "INPUT")) return;
  refreshPatients(); refreshSpecialists();
}, 15000);
"""


_ADMIN_LOGIN_HTML = """<!DOCTYPE html><html lang="pl"><head><meta charset="utf-8"><title>Logowanie administratora</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3f7f9;font-family:system-ui,Segoe UI,sans-serif;color:#16323a}
form{background:#fff;padding:32px;border-radius:16px;width:100%;max-width:360px;box-shadow:0 4px 18px rgba(0,0,0,.08);border-top:5px solid #0e7c86}
h1{font-size:19px;margin:0 0 18px;color:#0a5a62}label{display:block;font-size:12px;font-weight:600;color:#5f7780;margin-bottom:14px}
input{display:block;width:100%;box-sizing:border-box;margin-top:5px;padding:10px 12px;border:1px solid #e1eaee;border-radius:10px;font:inherit}
button{width:100%;padding:11px;border:0;border-radius:10px;background:#0e7c86;color:#fff;font:inherit;font-weight:600;cursor:pointer}
.err{color:#d64545;font-size:13px;min-height:18px;margin-bottom:8px}</style></head><body>
<form id="f" autocomplete="off"><h1>✚ DEPRESS-SENSE — administrator</h1>
<label>Login<input id="u" name="u" autocomplete="off" required></label>
<label>Hasło<input id="p" name="p" type="password" autocomplete="new-password" required></label>
<div class="err" id="e"></div><button>Zaloguj</button></form>
<script>document.getElementById("f").onsubmit=async ev=>{ev.preventDefault();
const r=await fetch("/admin/login",{method:"POST",headers:{"Content-Type":"application/json","X-Admin":"1"},
body:JSON.stringify({username:u.value,password:p.value})});
if(r.ok){location.href="/admin";}else{let d={};try{d=await r.json()}catch(x){}e.textContent=d.detail||"Błąd logowania";p.value="";}};</script></body></html>"""


class AdminLoginRequest(BaseModel):
    username: str
    password: str


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page():
    return HTMLResponse(_ADMIN_LOGIN_HTML, headers={"Cache-Control": "no-store"})


@app.post("/admin/login")
def admin_login(req: AdminLoginRequest, request: Request, response: Response):
    if request.headers.get("x-admin") != "1":
        raise HTTPException(403, "Brak nagłówka X-Admin")
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Hasło administratora nie jest ustawione na serwerze (DEPRESS_SENSE_ADMIN_PASSWORD).")
    key = "__admin__"
    _check_login_throttle(key)
    ok = secrets.compare_digest(req.username.encode("utf-8"), ADMIN_USER.encode("utf-8")) and \
        secrets.compare_digest(req.password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))
    if not ok:
        _register_login_failure(key)
        raise HTTPException(401, "Błędny login lub hasło")
    _LOGIN_FAILS.pop(key, None)
    token = secrets.token_urlsafe(32)
    _ADMIN_SESSIONS[token] = time.time()
    # bez max_age => ciasteczko sesyjne (znika po zamknięciu przeglądarki)
    response.set_cookie(
        ADMIN_COOKIE, token, httponly=True, samesite="strict", path="/",
        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
    )
    return {"status": "ok"}


@app.post("/admin/logout")
def admin_logout(request: Request, response: Response):
    if request.headers.get("x-admin") != "1":
        raise HTTPException(403, "Brak nagłówka X-Admin")
    token = request.cookies.get(ADMIN_COOKIE)
    if token:
        _ADMIN_SESSIONS.pop(token, None)
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return {"status": "ok"}



@app.get("/dashboard", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def dashboard(request: Request):
    """Monitoring serwera na żywo (adres, logi żądań, urządzenia). Zarządzanie
    użytkownikami jest teraz osobno, na /admin."""
    return _render_panel_page(
        "DEPRESS-SENSE — monitoring", "dashboard", _DASHBOARD_BODY, _DASHBOARD_JS, _public_server_url(request),
    )


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def admin_panel(request: Request):
    """Osobny panel do dodawania użytkowników i operacji na nich (specjaliści,
    pacjenci, opiekunowie)."""
    return _render_panel_page(
        "DEPRESS-SENSE — użytkownicy", "admin", _ADMIN_BODY, _ADMIN_JS, _public_server_url(request),
    )


# ---------------------------------------------------------------------------
# Portal WWW specjalisty (/specjalista) — patrz portal.py
# ---------------------------------------------------------------------------
research_export.setup(app, get_db, require_admin)


def _mask_existing_device_rows():
    """Jednorazowo (i przy każdym starcie, idempotentnie) maskuje IP i ścieżki zapisane
    w tabeli devices przed wprowadzeniem pseudonimizacji."""
    conn = get_db()
    for r in conn.execute("SELECT device_id, ip_address, last_endpoint FROM devices").fetchall():
        ip, ep = mask_ip(r["ip_address"] or ""), mask_path(r["last_endpoint"] or "")
        if ip != r["ip_address"] or ep != r["last_endpoint"]:
            conn.execute("UPDATE devices SET ip_address = ?, last_endpoint = ? WHERE device_id = ?", (ip, ep, r["device_id"]))
    conn.commit()
    conn.close()


_mask_existing_device_rows()

import portal  # noqa: E402

portal.setup(app, globals())


# ---------------------------------------------------------------------------
# Uruchomienie bezpośrednio (`python main.py`, np. przyciskiem "Run" w IDE).
# Do tej pory plik nie miał tego bloku, więc odpalenie w ten sposób (bez
# wpisywania komendy `uvicorn main:app ...` w terminalu) po prostu definiowało
# `app` i kończyło proces (exit code 0) bez wystartowania serwera — wyglądało
# to tak, jakby serwer "działał", ale w rzeczywistości nic nie nasłuchiwało.
# Udokumentowana komenda `uvicorn main:app --host 0.0.0.0 --port 8000`
# (README.md, komenda startowa na Railway) działa tak jak dotychczas —
# ten blok tylko dodaje DRUGĄ, równoważną drogę startu, przydatną lokalnie.
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
    )
