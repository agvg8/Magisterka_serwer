"""Eksport badawczy z pseudonimizacją (RODO art. 4 pkt 5 — pseudonimizacja, nie anonimizacja).

Dwa oddzielne pliki, które NIE powinny być przechowywane razem:
  1) paczka danych (ZIP z CSV)  — bez imion, ID pacjentów, ID specjalistów i dat kalendarzowych,
  2) plik klucza (CSV)          — kod uczestnika ↔ prawdziwe ID/nazwa; tylko dla administratora badania.

Kod uczestnika = HMAC-SHA256(klucz, patient_id): stały (ten sam pacjent = ten sam kod we
wszystkich eksportach), nieodwracalny bez klucza. Klucz jest w zmiennej środowiskowej
DEPRESS_SENSE_PSEUDONYM_KEY (poza bazą danych!). Bez niej eksport jest wyłączony (503).

Co robimy z danymi:
  * patient_id → kod "P-XXXXXXXXXX", specialist_id (ocena MADRS) → "S-XXXXXX",
  * imię/nazwa pacjenta, opiekunowie, urządzenia, IP — nie wchodzą do eksportu,
  * znaczniki czasu → numer dnia od pierwszego wpisu uczestnika (day_index) + godzina doby
    tylko dla pomiarów behawioralnych (potrzebna do analizy rytmu dobowego),
  * pole tekstowe `occasion` (MADRS) pomijane — wolny tekst może zawierać dane osobowe.
"""
import csv
import hashlib
import hmac
import io
import os
import sqlite3
import zipfile
from datetime import datetime

from fastapi import HTTPException
from fastapi.responses import Response

MIN_KEY_LEN = 16


def _key() -> bytes:
    k = os.environ.get("DEPRESS_SENSE_PSEUDONYM_KEY", "")
    if len(k) < MIN_KEY_LEN:
        raise HTTPException(
            503,
            "Eksport wyłączony: ustaw zmienną DEPRESS_SENSE_PSEUDONYM_KEY (min. 16 znaków, losowa) "
            "na serwerze — klucz przechowuj poza bazą danych.",
        )
    return k.encode("utf-8")


def code(prefix: str, value: str, length: int) -> str:
    digest = hmac.new(_key(), f"{prefix}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{prefix}-{digest[:length].upper()}"


def _date(ts: str):
    return datetime.fromisoformat(ts).date()


def _csv(header, rows) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


README = """DEPRESS-SENSE — eksport badawczy (pseudonimizowany)

UWAGA PRAWNA: dane są PSEUDONIMIZOWANE, nie zanonimizowane. Pozostają danymi osobowymi (dane o zdrowiu,
RODO art. 9) dopóki istnieje plik klucza lub klucz HMAC. Nie przechowuj tej paczki razem z plikiem klucza.

participant  — kod uczestnika (P-...), ten sam we wszystkich plikach i eksportach
rater        — kod oceniającego specjalisty (S-...), tylko MADRS
day_index    — numer dnia LOKALNEGO (Europa/Warszawa) od pierwszego wpisu uczestnika (0 = pierwszy dzień)
hour         — godzina doby LOKALNEJ 0-23, tylko tabele behawioralne
Puste pole / NULL — brak pomiaru (brak uprawnienia, czujnika, zgody), NIE zero.

W eksporcie są tylko okna z Fazy 13+ (mają window_seconds); starsze rekordy miały zera zamiast braków.

behavior_windows  jedno okno pomiarowe (~15 min) = jeden wiersz. Minuty i liczniki są ADDYTYWNE w oknie,
                  udziały % (phone_activity, app_usage, movement, mobility, room_activity) to 0-100.
                  sms = SMS WYSŁANE, sms_received = odebrane. calls_in/out/missed/rejected = rozmowy wg typu,
                  *_minutes = czas (tylko rozmowy odebrane/wykonane). app_variant = motion | basic.
                  screen_suspect = 1: okno po przerwie (>2 h) z ekranem >=90% okna — wartość podejrzana (artefakt licznika);
                  surowa wartość zostaje w tej tabeli, ale agregaty hourly/daily jej NIE używają (czas ekranu = NULL).
behavior_hourly   agregat: uczestnik x dzień x godzina (sumy; udziały % ważone długością okna)
behavior_daily    agregat: uczestnik x dzień (+ coverage_h, valid_day >= 12 h, night_screen_min, active_hours,
                  średni czas rozmowy przychodzącej/wychodzącej = łączne minuty / liczba rozmów)
self_assessment   samoocena; scale_version 2 = przyciski 1-10, 1 = stara skala 0-10 z błędem zaokrągleń
phq9, madrs       kwestionariusze kliniczne (bez pola tekstowego "occasion")

Formaty: research.zip (CSV), research.sqlite (baza SQLite z tabelami powyżej), research.sql (zrzut CREATE+INSERT
do wgrania do Postgresa/MySQL — typy dostosuj ręcznie, jeśli trzeba).
"""

BCOLS = ["phone_activity", "app_usage", "movement", "mobility", "room_activity", "unlocks",
         "calls", "calls_in", "calls_in_minutes", "calls_out", "calls_out_minutes", "calls_missed", "calls_rejected",
         "sms", "sms_received", "call_duration_minutes", "screen_time_minutes",
         "category_social_minutes", "category_shopping_minutes", "category_system_minutes",
         "category_productivity_minutes", "category_other_minutes", "steps", "act_still_min", "act_walking_min", "act_running_min", "act_vehicle_min", "pressure_hpa", "pressure_delta_hpa", "accel_activity", "category_messaging_minutes", "category_entertainment_minutes", "category_games_minutes", "category_finance_minutes", "category_health_minutes", "category_navigation_minutes", "category_browser_minutes", "category_learning_minutes", "window_seconds", "app_variant"]
PCT_COLS = ["phone_activity", "app_usage", "movement", "mobility", "room_activity", "pressure_hpa", "pressure_delta_hpa", "accel_activity"]
ADD_COLS = ["unlocks", "calls", "calls_in", "calls_in_minutes", "calls_out", "calls_out_minutes", "calls_missed",
            "calls_rejected", "sms", "sms_received", "call_duration_minutes", "screen_time_minutes",
            "category_social_minutes", "category_shopping_minutes", "category_system_minutes",
            "category_productivity_minutes", "category_other_minutes", "steps", "act_still_min", "act_walking_min", "act_running_min", "act_vehicle_min", "category_messaging_minutes", "category_entertainment_minutes", "category_games_minutes", "category_finance_minutes", "category_health_minutes", "category_navigation_minutes", "category_browser_minutes", "category_learning_minutes"]
SA_COLS = ["mood", "energy", "sleep_quality", "anhedonia"]

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(os.environ.get("DEPRESS_SENSE_TZ", "Europe/Warsaw"))
except Exception:
    from datetime import timezone as _tz
    _TZ = _tz.utc


def _local(ts: str) -> datetime:
    t = datetime.fromisoformat(ts)
    if t.tzinfo is None:
        from datetime import timezone as tz
        t = t.replace(tzinfo=tz.utc)
    return t.astimezone(_TZ)


def _date(ts: str):
    return _local(ts).date()


def _collect(get_db):
    """Pseudonimizowane tabele jako listy wierszy: {nazwa: (kolumny, wiersze)}."""
    conn = get_db()
    pats = [r["id"] for r in conn.execute("SELECT id FROM patients WHERE status = 'active'").fetchall()]
    first = {}
    for pid in pats:
        ts = conn.execute(
            """SELECT MIN(t) AS t FROM (
                 SELECT MIN(timestamp) AS t FROM behavior_data WHERE patient_id = ? AND window_seconds IS NOT NULL
                 UNION ALL SELECT MIN(timestamp) FROM self_assessments WHERE patient_id = ?
                 UNION ALL SELECT MIN(timestamp) FROM phq9_responses WHERE patient_id = ?
                 UNION ALL SELECT MIN(timestamp) FROM madrs_assessments WHERE patient_id = ?)""",
            (pid, pid, pid, pid),
        ).fetchone()["t"]
        if ts:
            first[pid] = _date(ts)

    def day_idx(pid, ts):
        return (_date(ts) - first[pid]).days

    T = {}
    rows = []
    for pid in first:
        cod = code("P", pid, 10)
        for r in conn.execute(f"SELECT timestamp, {', '.join(BCOLS)} FROM behavior_data "
                              "WHERE patient_id = ? AND window_seconds IS NOT NULL ORDER BY timestamp", (pid,)):
            ws, st = r["window_seconds"], r["screen_time_minutes"]
            suspect = 1 if (ws and ws > 7200 and st is not None and st >= 0.9 * ws / 60.0) else 0
            rows.append([cod, day_idx(pid, r["timestamp"]), _local(r["timestamp"]).hour] + [r[c] for c in BCOLS] + [suspect])
    T["behavior_windows"] = (["participant", "day_index", "hour"] + BCOLS + ["screen_suspect"], rows)

    rows = []
    for pid in first:
        for r in conn.execute(f"SELECT timestamp, {', '.join(SA_COLS)}, scale_version FROM self_assessments WHERE patient_id = ? ORDER BY timestamp", (pid,)):
            rows.append([code("P", pid, 10), day_idx(pid, r["timestamp"])] + [r[c] for c in SA_COLS] + [r["scale_version"]])
    T["self_assessment"] = (["participant", "day_index"] + SA_COLS + ["scale_version"], rows)

    items9 = [f"item{i}" for i in range(1, 10)]
    rows = []
    for pid in first:
        for r in conn.execute(f"SELECT timestamp, {', '.join(items9)}, total_score, severity, safety_flag, safety_reviewed FROM phq9_responses WHERE patient_id = ? ORDER BY timestamp", (pid,)):
            rows.append([code("P", pid, 10), day_idx(pid, r["timestamp"])] + [r[c] for c in items9]
                        + [r["total_score"], r["severity"], r["safety_flag"], r["safety_reviewed"]])
    T["phq9"] = (["participant", "day_index"] + items9 + ["total_score", "severity", "safety_flag", "safety_reviewed"], rows)

    items10 = [f"item{i}" for i in range(1, 11)]
    rows = []
    for pid in first:
        for r in conn.execute(f"SELECT timestamp, specialist_id, {', '.join(items10)}, total_score, severity, safety_flag FROM madrs_assessments WHERE patient_id = ? ORDER BY timestamp", (pid,)):
            rows.append([code("P", pid, 10), code("S", r["specialist_id"], 6) if r["specialist_id"] else "", day_idx(pid, r["timestamp"])]
                        + [r[c] for c in items10] + [r["total_score"], r["severity"], r["safety_flag"]])
    T["madrs"] = (["participant", "rater", "day_index"] + items10 + ["total_score", "severity", "safety_flag"], rows)
    conn.close()
    return T


def _csv_cell(v):
    return "" if v is None else v


def build_zip(get_db) -> bytes:
    _key()  # wczesne sprawdzenie konfiguracji
    T = _collect(get_db)
    files = {f"{'behavior' if n == 'behavior_windows' else n}.csv": _csv(cols, [[_csv_cell(v) for v in r] for r in rows])
             for n, (cols, rows) in T.items()}
    files["README.txt"] = README
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def _weighted(col: str, alias: str = None) -> str:
    return (f"SUM({col} * window_seconds) * 1.0 / NULLIF(SUM(CASE WHEN {col} IS NOT NULL THEN window_seconds END), 0)"
            f" AS {alias or col}")


def _sqlite_db(get_db) -> sqlite3.Connection:
    """Pseudonimizowana baza SQLite w pamięci: tabele źródłowe + agregaty godzinowe i dzienne liczone SQL-em."""
    _key()
    T = _collect(get_db)
    db = sqlite3.connect(":memory:")
    for name, (cols, rows) in T.items():
        typed = []
        for c in cols:
            if c in ("participant", "rater", "severity", "app_variant"): t = "TEXT"
            elif c in ("day_index", "hour", "scale_version") or c.startswith("item") or c in ("safety_flag", "safety_reviewed", "total_score", "screen_suspect"): t = "INTEGER"
            else: t = "REAL"
            typed.append(f'"{c}" {t}')
        db.execute(f'CREATE TABLE {name} ({", ".join(typed)})')
        db.executemany(f'INSERT INTO {name} VALUES ({", ".join("?" for _ in cols)})', rows)
    # Agregaty liczone z widoku bez podejrzanych odczytów czasu ekranu (screen_suspect = 1 -> NULL);
    # surowa tabela behavior_windows zachowuje oryginalne wartości i flagę.
    clean_cols = ", ".join(
        f"CASE WHEN screen_suspect = 1 THEN NULL ELSE {c} END AS {c}" if c in ("screen_time_minutes", "phone_activity") else c
        for c in ["participant", "day_index", "hour"] + BCOLS)
    db.execute(f"CREATE VIEW behavior_windows_clean AS SELECT {clean_cols}, screen_suspect FROM behavior_windows")
    add_sum = ", ".join(f"SUM({c}) AS {c}" for c in ADD_COLS)
    pct = ", ".join(_weighted(c) for c in PCT_COLS)
    derived = ("SUM(calls_in_minutes) * 1.0 / NULLIF(SUM(calls_in), 0) AS calls_in_avg_minutes, "
               "SUM(calls_out_minutes) * 1.0 / NULLIF(SUM(calls_out), 0) AS calls_out_avg_minutes")
    db.execute(f"""CREATE TABLE behavior_hourly AS
        SELECT participant, day_index, hour, COUNT(*) AS windows, SUM(window_seconds) AS coverage_s,
               {add_sum}, {pct}, {derived}, MAX(app_variant) AS app_variant
        FROM behavior_windows_clean GROUP BY participant, day_index, hour""")
    db.execute(f"""CREATE TABLE behavior_daily AS
        SELECT participant, day_index, COUNT(*) AS windows, SUM(window_seconds) / 3600.0 AS coverage_h,
               CASE WHEN SUM(window_seconds) >= 12 * 3600 THEN 1 ELSE 0 END AS valid_day,
               {add_sum}, {pct}, {derived},
               SUM(CASE WHEN hour < 6 THEN screen_time_minutes END) AS night_screen_min,
               MAX(app_variant) AS app_variant
        FROM behavior_windows_clean GROUP BY participant, day_index""")
    db.execute("ALTER TABLE behavior_daily ADD COLUMN active_hours INTEGER")
    db.execute("""UPDATE behavior_daily SET active_hours = (
        SELECT COUNT(*) FROM behavior_hourly h WHERE h.participant = behavior_daily.participant
          AND h.day_index = behavior_daily.day_index AND h.screen_time_minutes > 0.5)""")
    db.commit()
    return db


def build_sqlite(get_db) -> bytes:
    import tempfile
    db = _sqlite_db(get_db)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "research.sqlite")
        out = sqlite3.connect(path)
        db.backup(out)
        out.close()
        db.close()
        with open(path, "rb") as f:
            return f.read()


def build_sql_dump(get_db) -> str:
    db = _sqlite_db(get_db)
    text = "-- DEPRESS-SENSE: eksport badawczy (pseudonimizowany). Patrz README w research.zip.\n" + "\n".join(db.iterdump()) + "\n"
    db.close()
    return text


def build_key_csv(get_db) -> str:
    _key()
    conn = get_db()
    rows = []
    for r in conn.execute("SELECT id, name, specialist_id FROM patients ORDER BY id"):
        ts = conn.execute(
            """SELECT MIN(t) AS t FROM (
                 SELECT MIN(timestamp) AS t FROM behavior_data WHERE patient_id = ?
                 UNION ALL SELECT MIN(timestamp) FROM self_assessments WHERE patient_id = ?
                 UNION ALL SELECT MIN(timestamp) FROM phq9_responses WHERE patient_id = ?
                 UNION ALL SELECT MIN(timestamp) FROM madrs_assessments WHERE patient_id = ?)""",
            (r["id"], r["id"], r["id"], r["id"]),
        ).fetchone()["t"]
        rows.append([code("P", r["id"], 10), r["id"], r["name"] or "", r["specialist_id"] or "",
                     code("S", r["specialist_id"], 6) if r["specialist_id"] else "",
                     str(_date(ts)) if ts else ""])
    conn.close()
    return _csv(["participant", "patient_id", "patient_name", "specialist_id", "rater_code", "day_index_0_date"], rows)


def setup(app, get_db, require_admin):
    from fastapi import Depends

    @app.get("/admin/export/research.zip", dependencies=[Depends(require_admin)])
    def export_research():
        data = build_zip(get_db)
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="depress-sense-research-pseudonymized.zip"',
            "Cache-Control": "no-store"})

    @app.get("/admin/export/research.sqlite", dependencies=[Depends(require_admin)])
    def export_research_sqlite():
        return Response(build_sqlite(get_db), media_type="application/vnd.sqlite3", headers={
            "Content-Disposition": 'attachment; filename="depress-sense-research-pseudonymized.sqlite"',
            "Cache-Control": "no-store"})

    @app.get("/admin/export/research.sql", dependencies=[Depends(require_admin)])
    def export_research_sql():
        return Response(build_sql_dump(get_db), media_type="application/sql; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="depress-sense-research-pseudonymized.sql"',
            "Cache-Control": "no-store"})

    @app.get("/admin/export/key.csv", dependencies=[Depends(require_admin)])
    def export_key():
        return Response(build_key_csv(get_db), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="depress-sense-KEY-do-not-share.csv"',
            "Cache-Control": "no-store"})
