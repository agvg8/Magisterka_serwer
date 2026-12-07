# DEPRESS-SENSE — jak zapisywane są dane i jak je wyeksportować (Faza 14)

## 1. Zasady pomiaru
- Aplikacja pacjenta zbiera dane w tle (usługa pierwszoplanowa, stałe powiadomienie) i co ~15 min wysyła „okno” pomiarowe (`window_seconds` = ile sekund obejmuje).
- **NULL = „nie mierzono” (na kafelku „brak danych”), 0 = zmierzono zero.** Nic nie jest wymyślane.
- Połączenia liczone po ID wpisu w rejestrze połączeń (bez dosypywania historii z instalacji): przychodzące (count + minuty), wychodzące (count + minuty), nieodebrane, odrzucone.
- SMS: wysłane (`sms_sent`) i odebrane (`sms_received`).
- Aplikacje: 5 kategorii — społeczności, zakupy, system, produktywność, inne (minuty).
- Ruch (żyroskop/akcelerometr, GPS) tylko w wariancie „motion” aplikacji (`app_variant` = motion / basic).
- Ankieta samooceny: skala 1–10 (`scale_version` = 2). Stare wiersze (skala błędna, wersja 1) zostają w bazie, ale są oznaczone.
- Nic nie jest usuwane z bazy.

## 2. Kafelki (panel / aplikacja specjalisty)
- Wartość główna = **typowa wartość na dobę z ostatnich 7 dni** (sumy / czas faktycznie pokryty pomiarem), nie sztywne „dziś vs wczoraj”.
- Zmiana % = względem **własnej normy pacjenta** (28 dni poprzedzających te 7). Brak normy → „zbiera się norma”.
- „dziś” = od lokalnej północy (Europe/Warsaw, zmienna `DEPRESS_SENSE_TZ`).
- Odświeżanie co godzinę (migawka w `patient_stats_snapshots`).
- Dane sprzed Fazy 13 (bez `window_seconds`) nie wchodzą do statystyk ani eksportu — ale zostają w bazie.

## 3. Eksport do własnych testów (panel admina → pacjent → przyciski)
| Plik | Zawartość |
|---|---|
| `research.zip` | CSV: behavior_windows, behavior_hourly, behavior_daily, self_assessment, phq9, madrs, key.csv + README |
| `research.sqlite` | ta sama struktura jako gotowa baza SQLite |
| `research.sql` | zrzut SQL (CREATE + INSERT) do wczytania w dowolnej bazie |

Pseudonimizacja: identyfikator pacjenta = HMAC z klucza `DEPRESS_SENSE_PSEUDONYM_KEY` (ustaw go na serwerze!). Czas: `day_index` i `hour` w czasie lokalnym.
Tabele: `behavior_windows` (surowe okna), `behavior_hourly` (godziny), `behavior_daily` (doby: sumy, średnie ważone, `coverage_h`, `valid_day` = ≥12 h pokrycia, `night_screen_min`, `active_hours`, średni czas rozmów).
Przykład: `sqlite3 research.sqlite "select * from behavior_daily where valid_day=1"`.

Modeli nie ma w paczce — eksport jest wejściem do Twoich własnych modeli.

## 4. Metoda liczenia % zmiany na kafelkach (Faza 15)
Wybierana w Ustawieniach konta specjalisty (panel WWW: Ustawienia; aplikacja: Ustawienia na liście pacjentów). API: `GET/PUT /specialists/{id}/settings`.
| id | co robi |
|---|---|
| `own_norm` (domyślna) | typowa wartość z 7 dni vs własna norma pacjenta (28 dni wcześniej) |
| `day_vs_mean` | ostatnia pełna doba (`last_day`) albo średnia 7 dni (`last_7d`) vs średnia dzienna z `ref_days` wcześniejszych dób — np. wczoraj 5 rozmów, średnio 10 → ▼ |
| `custom` | TWÓJ MODEL: plik `custom_model.py` (`AVAILABLE = True` + funkcja `score(ctx, metric, params)` zwracająca % zmiany lub None) |
Serwer trzyma w migawce (co godzinę) szereg dobowy pacjenta z 35 dób, więc zmiana metody działa od razu. Nową metodę dodasz w `trend_methods.py` (słownik `METHODS`) — pojawi się w obu ustawieniach bez zmian w aplikacji. Błąd w modelu nie psuje panelu (kafelek pokazuje „brak porównania”).

## 5. Czas ekranu — zabezpieczenia (Faza 15b)
- Telefon: gdy dziennik systemu i własny licznik ekranu coś widzą, bierze się MNIEJSZY odczyt; licznik nie doli­cza już czasu po restarcie procesu; na pierwszym planie liczy się jedna aplikacja naraz.
- Serwer: czas ekranu ≤ długość okna; okno po przerwie (>2 h) z ekranem ≥90% okna to „podejrzane” — w statystykach kafelków i agregatach eksportu czas ekranu z niego = NULL (rekord zostaje w bazie; w eksporcie flaga `screen_suspect`).
- Średnia na dobę wymaga ≥6 h wiarygodnego pokrycia daną metryką (norma: ≥72 h), inaczej kafelek = „brak danych”.
- Admin: `/admin/patients/{id}/raw-windows.csv` — surowe okna z kolumną diag (do diagnozy).

## 6. Faza 16 — diagnostyka danych, nowe pomiary, rytm dobowy, przegląd tygodniowy (2026-12-07)

**Wysyłka i diagnostyka**
- `POST /patients/{id}/data`: nowe pola `window_id` (unikalny ID okna → ponowna wysyłka zwraca `{"status":"duplicate"}`, bez zdublowania; unikalny indeks `(patient_id, window_id)`) i `app_version`.
- `POST /patients/{id}/heartbeat` (rola P): `app_version` + `info` (JSON z flagami technicznymi: optymalizacja baterii, uprawnienia, rozmiar kolejki; bez treści). Tabela `patient_heartbeats`, kolumny `patients.app_version`, `patients.last_heartbeat`.
- `data_health()` → werdykt `ok | opoznione | usluga_nie_zbiera | brak_sygnalu | brak_danych` (+ pokrycie dziś/7 dni, brakujące godziny z 24 h, podejrzane okna ekranu). W portalu: karta „Zdrowie danych”.

**Nowe metryki (kolumny `behavior_data`, eksport badawczy je zawiera)**
`steps`, `act_still_min`, `act_walking_min`, `act_running_min`, `act_vehicle_min`, `pressure_hpa`, `pressure_delta_hpa`, `accel_activity`, oraz kategorie `category_{messaging,entertainment,games,finance,health,navigation,browser,learning}_minutes`. Pochodne: `app_minutes` (suma kategorii = czas W aplikacjach) i `screen_no_app_minutes` (czas ekranu bez aplikacji).
- Telefon wysyła tylko SUMY minut na kategorię (klasyfikacja lokalna po `ApplicationInfo.category` i liście znanych pakietów; nazwy aplikacji nie opuszczają telefonu).
- Minuty chodu/biegu/bez ruchu to **szacunek z kadencji kroków** (30–119 kroków/min = chód, ≥120 = bieg), nie rozpoznawanie aktywności Google; `act_vehicle_min` pozostaje puste.
- Kroki wymagają zgody ACTIVITY_RECOGNITION (Android 10+); brak zgody/czujnika = `null`, nie 0.

**Nowe endpointy**
- Portal (`/portal/api`): `/patients/{id}/series?days=` (sumy dobowe + pokrycie), `/patients/{id}/rhythm` (profil godzinowy 7 dni vs 28 dni wcześniej, mapa 14×24, środek aktywności liczony średnią kołową, okno nocnego spokoju, aktywność nocna 0–6), `/weekly` (7 dób + zmiana vs poprzedni tydzień). `/patients/{id}` zwraca dodatkowo `self_week` (samoocena dzień po dniu) i `data.health`.
- Apki: `GET /patients/{id}/preview` (rola S i C): kafelki + szeregi dobowe, **bez rytmu dobowego i bez samooceny/kwestionariuszy** — podgląd opiekuna.

**Zasada kafelków**: wartości całkowite; zmiana ≥ ±20% = „poza normą” (czerwony), mniejsza = „w normie” (zielony); brak normy = „zbiera się norma”. Kolory i strzałki tylko w panelu/apce specjalisty i podglądzie opiekuna; aplikacja pacjenta pokazuje wyłącznie wartości z dzisiaj i działa wyłącznie w jasnym motywie.

**Faza 17 — endpointy odczytu dla aplikacji**: `my-week` (P), `rhythm` (S), `series` (S, C). Nie zmieniają zapisu danych ani eksportu; ruch (kroki, chód, bieg, przyspieszeniomierz, ciśnienie) nadal jest tylko zbierany, bez wykresów.
