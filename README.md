# DEPRESS-SENSE — serwer lokalny

Testowy backend (Python + FastAPI + SQLite) dla 3 aplikacji: Pacjent, Specjalista, Opiekun.
Pełna instrukcja konfiguracji krok po kroku jest w głównym pliku `SETUP.md` w repozytorium —
tu jest tylko szybki start.

## Szybki start

```bash
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

`--host 0.0.0.0` jest kluczowe — dzięki temu telefon w tej samej sieci WiFi
też się połączy (nie tylko `localhost` na komputerze).

## Automatyczne otwieranie strony z logami przy starcie

Zaraz po uruchomieniu serwer sam otwiera w domyślnej przeglądarce stronę
`/dashboard`. Na samej górze tej strony jest wyraźny baner z adresem, pod
którym serwer nasłuchuje (np. `http://192.168.1.23:8000`) — to jest adres,
który trzeba wpisać w każdej z 3 aplikacji na telefonie. Adres IP jest
wykrywany automatycznie (nie trzeba go nigdzie wpisywać ręcznie), a port —
odczytywany z faktycznie działającego serwera, więc baner jest poprawny
niezależnie od tego, jaki `--port` podano przy starcie.

Jeśli nie chcesz, żeby przeglądarka otwierała się sama (np. na serwerze bez
GUI), ustaw zmienną środowiskową `DEPRESS_SENSE_NO_BROWSER=1` przed uruchomieniem:

```bash
DEPRESS_SENSE_NO_BROWSER=1 uvicorn main:app --host 0.0.0.0 --port 8000
```

Zmienna `PORT` (jeśli ustawiona) jest używana tylko przy budowaniu adresu w
banerze — faktyczny port nasłuchiwania zawsze ustawia się przez `--port` w
komendzie uvicorn.

## Sprawdzenie, czy działa

W przeglądarce na komputerze: http://localhost:8000/health
Powinno zwrócić: `{"status":"ok","time":"..."}`

Interaktywna dokumentacja API (przydatna do ręcznego testowania): http://localhost:8000/docs

## Dashboard: adres IP, logi żądań i podpięte urządzenia (w czasie rzeczywistym)

http://localhost:8000/dashboard (albo `http://<IP_komputera>:8000/dashboard` z dowolnego
urządzenia w sieci) — otwiera się automatycznie przy starcie serwera (patrz wyżej) i
pokazuje trzy sekcje:

1. **Baner z adresem serwera** — na samej górze, duży i czytelny, żeby łatwo było go
   przepisać do konfiguracji aplikacji na telefonie.
2. **Logi żądań** — na żywo, każde żądanie HTTP trafiające do serwera (metoda, ścieżka,
   kod odpowiedzi, adres IP nadawcy, czas trwania), najnowsze na górze. Przydatne do
   szybkiego sprawdzenia, czy dana apka faktycznie się komunikuje z serwerem i czy nie
   dostaje błędów. Trzyma w pamięci ostatnie 300 żądań (surowe dane: `/api/logs`).
3. **Podpięte urządzenia** — lista wszystkich urządzeń, które kiedykolwiek odezwały się
   do serwera: rolę (pacjent/specjalista/opiekun), Device ID, model telefonu, adres IP,
   kiedy ostatnio nawiązały kontakt, i czy są "online" (kontakt w ciągu ostatnich 60 s).

Cała strona odświeża się sama co 2 sekundy (zwykły `fetch()` w JS, bez WebSocketów —
prościej i równie "na żywo" dla potrzeb testów).

**Dlaczego nie ma prawdziwego adresu MAC:** od Androida 6.0 system celowo blokuje
aplikacjom odczyt realnego MAC-adresu karty WiFi — zwraca zawsze fałszywą wartość
`02:00:00:00:00:00`, a od Androida 10 dodatkowo losuje inny MAC dla każdej sieci
(ochrona prywatności, nie da się tego obejść bez roota). Dashboard pokazuje to pole
jako informację "niedostępny", a jako realny identyfikator urządzenia w sieci używa
**adresu IP** — ten serwer widzi bezpośrednio z połączenia TCP, więc jest zawsze
prawdziwy — w połączeniu z Device ID (stały UUID generowany przy pierwszym uruchomieniu
każdej z 3 apek).

Surowe dane w JSON, jeśli wolisz je przetwarzać programowo: `/api/devices`.

## Statystyki pacjenta: średnia z 24h, przeliczana co godzinę

Aplikacja Pacjenta wysyła paczkę danych co 15 minut (patrz `SyncWorker` w apce). Serwer
nie pokazuje jednak specjaliście/opiekunowi surowej, ostatniej paczki — zamiast tego
liczy **średnią z ostatnich 24 godzin** dla każdej metryki (aktywność telefonu, używanie
aplikacji, aktywność ruchowa, aktywność w pomieszczeniu, blokowanie/odblokowanie,
połączenia, SMS) i do tego **% zmiany względem poprzednio przeliczonej średniej**.

Przeliczenie nowej średniej następuje **najwyżej raz na godzinę** na pacjenta:

- Za każdym razem, gdy specjalista lub opiekun otworzy dane pacjenta
  (`GET /patients/{id}/data`), serwer sprawdza wiek ostatniej zapisanej migawki
  (`patient_stats_snapshots`) i przelicza nową tylko, jeśli minęła już ponad godzina —
  więc przeglądanie danych nie wpływa na częstotliwość przeliczeń.
- Niezależnie od tego, w tle działa pętla (`asyncio`, co 5 minut), która sama sprawdza
  wszystkich pacjentów i dolicza świeżą migawkę, gdy zrobi się nieaktualna — dzięki temu
  statystyki są aktualne nawet, jeśli akurat nikt nie zagląda na ekran danych.

Wynik w odpowiedzi API: `stats_computed_at` (kiedy policzono) oraz dla każdej metryki pola
`{metryka}_avg` (średnia) i `{metryka}_pct` (procent zmiany; `null`, gdy nie ma jeszcze
poprzedniej migawki do porównania — np. przy pierwszym pomiarze pacjenta).

## Rytm dobowy: wykrywanie przesunięcia wzorca aktywności (15% tolerancji)

Oprócz statystyk 24h opisanych wyżej, serwer liczy osobno **rytm dobowy** pacjenta —
czy jego wzorzec aktywności w ciągu doby (o jakich godzinach jest aktywny, a o jakich
nie) zmienił się od wczoraj. To co innego niż zwykła średnia: dwóch pacjentów może mieć
identyczną średnią aktywność z całej doby, ale zupełnie inny rozkład w czasie (jeden
aktywny rano, drugi w nocy) — rytm dobowy wyłapuje właśnie tę zmianę rozkładu.

**Jak to jest liczone:**

1. Z tabeli `behavior_data` z ostatnich 24h budowany jest **profil godzinowy** —
   24 wartości (jedna na każdą godzinę doby 0–23), każda to średnia `phone_activity`
   ze wszystkich pakietów, jakie wpadły w tę godzinę (`strftime('%H', timestamp)`).
2. Ten świeży profil jest porównywany z **poprzednio zapisanym profilem** (migawka
   sprzed ~doby, tabela `patient_circadian_snapshots`) — liczona jest średnia
   bezwzględna % różnica, godzina po godzinie, tylko dla godzin, w których obie migawki
   mają dane.
3. Jeśli ta średnia różnica przekracza **próg tolerancji 15%**, pacjent jest oznaczany
   jako `shifted: true` (rytm dobowy się zmienił) — inaczej `shifted: false` (stabilny).
4. Tak jak przy statystykach 24h, przeliczenie jest **leniwe i ograniczone do raz na
   dobę na pacjenta**: przy każdym odczycie `GET /patients/{id}/data` serwer sprawdza
   wiek ostatniej migawki rytmu i liczy nową tylko, jeśli minęło ponad 24h; dodatkowo
   w tle (ta sama pętla co statystyki 24h) dolicza świeże migawki, nawet gdy nikt nie
   zagląda na ekran.

Pole `shifted = null` (zamiast `true`/`false`) oznacza, że nie ma jeszcze punktu
odniesienia (np. pierwsza doba pacjenta w systemie) — wtedy apki pokazują "ustalanie
wzorca…" zamiast koloru ostrzegawczego.

Wynik w API (`GET /patients/{id}/data`): `circadian_computed_at`, `circadian_deviation_pct`,
`circadian_shifted`. Historia wszystkich migawek zostaje w bazie (append-only, jak reszta
danych behawioralnych) — tabela `patient_circadian_snapshots` nigdy nie jest nadpisywana.

Przetestowane: symulacja dwóch dób z profilem przesuniętym o +40% poprawnie daje
`shifted: true`, a profil przesunięty tylko o +5% (w granicach tolerancji) poprawnie
daje `shifted: false`; leniwe cachowanie (brak przeliczenia przed upływem 24h) też
zweryfikowane.

## Czas korzystania z telefonu (screen time)

Nowa metryka obok dotychczasowych: `screen_time_minutes` — realny czas w minutach, przez
jaki ekran telefonu był interaktywny w oknie danego pakietu (pacjent realnie trzymał/
patrzył na telefon, nie tylko miał go przy sobie). Liczona z tego samego dziennika
`UsageEvents`, z którego już liczony był `phone_activity` (tam jako % okna, tu jako
liczba minut) — więc nie ma dodatkowego zużycia baterii ani nowych uprawnień. W API
(podobnie jak pozostałe metryki) dochodzi `screen_time_minutes_avg` (średnia z 24h) i
`screen_time_minutes_pct` (% zmiany względem poprzedniej migawki).

## Ostatnia podjęta akcja specjalisty (`last_action_at`)

Kiedy specjalista kliknie wykrzyknik przy pacjencie na liście i potwierdzi "Podjęto
działania", serwer zapisuje aktualny czas w polu `patients.last_action_at` (oprócz
wyzerowania flagi `flag`). To pole **jest aktualizowane w miejscu** (podobnie jak profil
pacjenta) — celowo, bo interesuje nas tylko *ostatnia* taka akcja, nie cała historia
kliknięć; jeśli w przyszłości potrzebna byłaby pełna historia działań specjalisty, to
osobna tabela append-only, analogiczna do `patient_circadian_snapshots`.

## Domyślne konto specjalisty (do testów)

- ID: `spec001`
- Hasło: `test1234`

To konto jest zaszyte w kodzie serwera (`init_db()` w `main.py`) i wgrywane do bazy
samo przy pierwszym starcie (`INSERT OR IGNORE`, więc kolejne restarty nic nie zmieniają).

## Logowanie specjalisty: ID jest NIEczułe na wielkość liter

Żeby uniknąć klasycznej pułapki "wpisałem ID z telefonu i serwer mówi, że hasło jest
złe, bo klawiatura capitalizuje pierwszą literę" — logowanie (`POST /specialists/login`)
porównuje ID **bez rozróżniania wielkości liter** (`LOWER(id) = LOWER(?)`). Hasło wciąż
jest porównywane dokładnie. Rejestracja (`POST /specialists/register`) też sprawdza
duplikaty bez rozróżniania wielkości liter, więc nie da się przez przypadek stworzyć
`spec001` i `Spec001` jako dwóch różnych kont. Serwer zawsze odsyła ID w takiej
wielkości liter, w jakiej jest zapisane w bazie (nie w takiej, jaką wpisano przy
logowaniu) — apka Specjalisty używa tego zwróconego ID do dalszych zapytań (lista
pacjentów itd.), więc to musi się zgadzać z kolumną `specialist_id` w tabeli `patients`.

## Panel dodawania specjalistów

Na `/dashboard` jest teraz sekcja "Specjaliści" — prosty formularz (ID + hasło), który
dodaje nowe konto specjalisty bez grzebania w bazie ręcznie, plus lista istniejących kont
(tylko ID, hasła nigdy nie są pokazywane). Pod spodem wywołuje:

- `POST /specialists/register` — body `{"specialist_id": "...", "password": "..."}`.
  `409`, jeśli takie ID już istnieje; `400`, jeśli ID lub hasło jest puste.
- `GET /specialists` — lista `[{"id": "..."}, ...]`, bez haseł.

**Uwaga bezpieczeństwa (ważne, żeby wspomnieć na obronie):** ten endpoint nie wymaga
żadnej autoryzacji admina — każdy, kto ma dostęp do `/dashboard`, może dodać konto
specjalisty. To świadome uproszczenie prototypu testowego uruchamianego lokalnie albo na
własnym Railwayu (nie publicznego serwisu) — w realnym wdrożeniu rejestracja nowych
specjalistów powinna wymagać zalogowania jako administrator. Hasła są też przechowywane
w bazie jako zwykły tekst (bez haszowania) — tak samo jak konto domyślne `spec001` — co
jest kolejnym, celowym uproszczeniem tego prototypu, a nie wzorcem do pracy magisterskiej.

## Baza danych

Plik `depress_sense.db` (SQLite) tworzy się automatycznie przy pierwszym uruchomieniu w tym
samym katalogu (albo pod ścieżką ze zmiennej `DEPRESS_SENSE_DB_PATH` — patrz niżej). Żeby
zresetować wszystkie dane — po prostu go usuń i uruchom serwer ponownie.

**Dane behawioralne (`behavior_data`) i migawki statystyk (`patient_stats_snapshots`)
nigdy nie są nadpisywane ani kasowane** — każdy nowy pakiet danych od pacjenta i każde
przeliczenie średniej to zawsze nowy wiersz (`INSERT`), więc pełna historia pomiarów
zostaje w bazie na zawsze (przydatne do pracy magisterskiej — można w każdej chwili
odtworzyć cały przebieg w czasie, nie tylko ostatni stan). Aktualizowane w miejscu są
tylko pola **bieżącego stanu**, które z natury mają jedną aktualną wartość: profil
pacjenta (imię, limit opiekunów, ostatnia synchronizacja), status wiadomości
(`pending` → `seen`) i wpis urządzenia na dashboardzie (`ostatnio widziane`) — to
świadomy wybór, a nie utrata danych: gdyby np. adres IP telefonu zmieniał się przy
każdym połączeniu i za każdym razem dopisywał nowy wiersz, tabela `devices` rosłaby
w nieskończoność bez żadnej wartości analitycznej.

## Wdrożenie na serwerze zewnętrznym (żeby imitować prawdziwy backend, nie tylko lokalną sieć WiFi)

Domyślnie serwer zakłada, że telefon i komputer są w tej samej sieci WiFi (`SETUP.md`).
Żeby zamiast tego mieć serwer dostępny z internetu (np. do pokazania promotorowi bez
kombinowania z siecią), trzeba hosta z **trwałym dyskiem** — zwykły darmowy hosting bez
tej opcji kasuje plik `depress_sense.db` przy każdym restarcie/redeployu kontenera, bo jego
system plików jest tymczasowy.

Najprościej: **[Railway](https://railway.com)** ma gotowy szablon `FastAPI + SQLite`
z podpiętym trwałym wolumenem ([oficjalny przykład](https://railway.com/deploy/official-fastapi-backend-sqlite)),
więc obsługa woluminów jest tam standardowym, przetestowanym rozwiązaniem. Nowe konto
dostaje 30-dniowy okres próbny z $5 kredytu bez podawania karty, potem plan Hobby to
$5/mies. (niewielki ruch testowy tej apki mieści się w kredycie z zapasem). Alternatywy
z podobnym mechanizmem trwałych wolumenów: **[Fly.io](https://fly.io/learn/python-hosting/)**
(płatne od ok. $2/mies. za mały kontener, do tego wolumen) — dobre, jeśli wolisz Dockera
i CLI zamiast panelu webowego.

### Kroki (na przykładzie Railway)

1. Wrzuć zawartość folderu `server/` do repozytorium GitHub (albo użyj Railway CLI,
   które umie wdrożyć folder bez gita — `railway up`).
2. W Railway: **New Project → Deploy from GitHub repo**, wskaż to repozytorium.
3. Dodaj **Volume** (zakładka "Volumes" w serwisie) — punkt montowania np. `/data`.
4. Ustaw zmienne środowiskowe serwisu:
   ```
   DEPRESS_SENSE_DB_PATH=/data/depress_sense.db
   DEPRESS_SENSE_PUBLIC_URL=https://<twoja-domena>.up.railway.app
   ```
   (dokładną domenę Railway pokaże po pierwszym deployu, w zakładce "Settings → Networking
   → Generate Domain" — wtedy wróć i dopisz ją jako `DEPRESS_SENSE_PUBLIC_URL`, potem redeploy).
5. Ustaw komendę startową (Settings → Deploy → Start Command):
   ```
   uvicorn main:app --host 0.0.0.0 --port $PORT
   ```
6. Po wdrożeniu wejdź na `https://<twoja-domena>.up.railway.app/dashboard` — baner na
   górze pokaże teraz Twój publiczny adres (dzięki `DEPRESS_SENSE_PUBLIC_URL`) zamiast
   lokalnego IP, bo automatyczne wykrywanie IP nie ma sensu na hostingu w chmurze.
7. Adres serwera jest teraz zaszyty na stałe w kodzie aplikacji (stała
   `NetworkModule.DEFAULT_SERVER_URL` w każdej z 3 apek) — nie ma już ekranu, w którym
   użytkownik wpisuje go ręcznie. Jeśli zmienia się publiczny adres wdrożenia, trzeba
   zaktualizować tę stałą w kodzie wszystkich 3 apek i zbudować apki na nowo. Telefon i
   serwer nie muszą być w tej samej sieci WiFi — apka zadziała z dowolnego miejsca z internetem.

**Uwaga o `DEPRESS_SENSE_NO_BROWSER`:** na serwerze w chmurze automatyczne otwieranie
przeglądarki i tak się nie uda (brak GUI) — ustawienie `DEPRESS_SENSE_PUBLIC_URL` wyłącza tę
próbę automatycznie, więc nie trzeba dodatkowo ustawiać `DEPRESS_SENSE_NO_BROWSER`.

Sources:
- [Deploy & Host official-fastapi-backend-sqlite | Railway](https://railway.com/deploy/official-fastapi-backend-sqlite)
- [Railway Pricing](https://railway.com/pricing)
- [Best Python Hosting Providers in 2026 (Compared) — Fly.io](https://fly.io/learn/python-hosting/)


## Panele WWW i logowanie administratora (aktualizacja 2026-11-15)

Dwie osobne strony, obie za logowaniem administratora (HTTP Basic — przeglądarka sama
zapyta o login i hasło):

- `/dashboard` — **monitoring serwera**: adres, logi żądań na żywo, podpięte urządzenia.
- `/admin` — **użytkownicy**: dodawanie specjalistów (z generatorem hasła), reset/wymuszenie
  zmiany hasła, usuwanie kont; pacjenci (wyszukiwarka, filtr, przypisanie/odpięcie od
  specjalisty z listy, usuwanie wraz ze WSZYSTKIMI danymi) i opiekunowie (odłączanie).

Zmienne środowiskowe:

| Zmienna | Znaczenie |
|---|---|
| `DEPRESS_SENSE_ADMIN_PASSWORD` | hasło administratora. **Na Railway obowiązkowe** — bez niego panele i endpointy administracyjne zwracają 503. Bez tej zmiennej panele są **zamknięte** (503) dla każdego żądania, które nie jest bezpośrednim połączeniem z localhost — brak hasła nigdy nie oznacza otwartego dostępu. |
| `DEPRESS_SENSE_ADMIN_USER` | login administratora (domyślnie `admin`) |
| `DEPRESS_SENSE_SEED_TEST_ACCOUNT=1` | tworzy konto testowe `spec001`/`test1234` także na serwerze zewnętrznym (domyślnie tam NIE jest tworzone) |

Hasła specjalistów są zapisywane jako hash PBKDF2-SHA256 z solą; konta sprzed tej zmiany
(hasło jawnym tekstem) są automatycznie przepisywane na hash przy pierwszym udanym
logowaniu. Minimalna długość hasła: 8 znaków. Po 5 nieudanych próbach logowania w 5 minut
dane konto jest blokowane na resztę okna (429).

`python main.py` (np. przycisk Run w IDE) uruchamia serwer tak samo jak komenda `uvicorn`.

## Panel specjalisty WWW (aktualizacja 2026-11-16)

`https://<twój-serwer>/specjalista` — to samo, co w aplikacji Specjalista (lista pacjentów, alerty
PHQ-9 i zmiany zachowania, dodawanie pacjenta, MADRS, kontakt, edycja), plus wykresy:
**zbiorcze** (średnie po wszystkich pacjentach, PHQ-9 każdego pacjenta, rozkład nasilenia,
regularność samooceny) i **indywidualne** (aktywność, ekran, komunikacja, samoocena, PHQ-9/MADRS,
wynik modelu zmian; okna 14/30/90 dni).

Logowanie: ID specjalisty i hasło z aplikacji (wymuszona zmiana hasła działa tak samo). Sesja
w ciasteczku HttpOnly/SameSite=Strict (8 h), nagłówek `X-Portal` jako ochrona CSRF, każdy
specjalista widzi wyłącznie swoich pacjentów (cudzy → 404). Biblioteka wykresów jest
serwowana z serwera (`static/chart.umd.js`) — brak zależności od CDN.

### Logowanie i wylogowanie (aktualizacja 2026-11-16, wieczór)

HTTP Basic zastąpiono formularzem `/admin/login` (przeglądarka nie „zapamiętuje” już hasła, a
Basic nie dało się wylogować). Sesja administratora: ciasteczko sesyjne (znika po zamknięciu
przeglądarki), wygasa po 15 min bezczynności, przycisk **Wyloguj** w pasku `/admin` i `/dashboard`
unieważnia ją na serwerze. Panel specjalisty `/specjalista`: sesja wygasa po 30 min bezczynności,
też bez trwałego ciasteczka; pola logowania mają wyłączone podpowiadanie haseł.

### Nieprzypisani pacjenci i powiadomienia przeglądarkowe (2026-11-16)

- `GET /specialists/{id}/unassigned-patients` oraz `GET /portal/api/unassigned` — pacjenci ze statusem
  `pending` bez specjalisty (tylko ID i czas rejestracji). W portalu pod polem „ID pacjenta” jest lista
  z przyciskiem „Dodaj”; w apce Specjalisty okno „Dodaj pacjenta” podpowiada te ID.
- Portal: przycisk „Włącz powiadomienia” (Notification API). Co 30 s sprawdza nowe alerty bezpieczeństwa,
  zmiany zachowania i nowych pacjentów; każde zdarzenie zgłasza raz. Działa przy otwartej karcie panelu.

### Push (FCM) — powiadomienia przy zamkniętych apkach (2026-11-16)

Nowy moduł `push.py` (Firebase Cloud Messaging HTTP v1), tabele `push_tokens`/`push_sent`, endpointy
`POST /push/register`, `POST /push/unregister`, `GET /admin/push-status`. Wyzwalacze: PHQ-9 z flagą
bezpieczeństwa (specjalista + opiekunowie), zmiana zachowania / brak kontaktu (kontrola co 5 min),
prośba opiekuna, kontakt od specjalisty do pacjenta. Konfiguracja:
`FIREBASE_SETUP.md` (zmienna `DEPRESS_SENSE_FCM_SERVICE_ACCOUNT`). Bez niej push jest wyłączony, reszta działa.
Nowe zależności: `google-auth`, `requests`.

### Uwierzytelnianie apek mobilnych — Faza 12 (2026-11-16)

Moduł `auth.py` (middleware): każde żądanie do `/patients`, `/specialists`, `/caregivers`, `/push` musi mieć
`Authorization: Bearer <token>`. Specjalista dostaje token przy logowaniu (tabela `sessions`, w bazie tylko hash,
wygasa po 14 dniach bez użycia, unieważniany przy wylogowaniu, resecie hasła, wymuszeniu zmiany hasła, usunięciu konta).
Pacjent i opiekun używają losowego sekretu urządzenia (tabela `device_credentials`, hash; pierwsze użycie „zajmuje”
tożsamość). Specjalista widzi tylko swoich pacjentów, pacjent tylko siebie, opiekun tylko powiązanego pacjenta.
Brak/zły token → 401, brak uprawnień → 403. `/docs` i `/openapi.json` wyłączone.
Tryb przejściowy: `DEPRESS_SENSE_AUTH_ENFORCE=0` (nic nie odrzuca, tylko loguje) — na czas aktualizacji apek.
Uwaga: stare wersje apek (bez tokenu) po włączeniu dostają 401 — trzeba je zaktualizować.

### Pseudonimizacja (2026-11-16)

- **Eksport badawczy**: `/admin/export/research.zip` (CSV: behavior, self_assessment, phq9, madrs + README) i osobno
  `/admin/export/key.csv` (kod uczestnika ↔ ID/nazwa) — przyciski w `/admin` → „Pacjenci i opiekunowie”. Wymaga
  zmiennej `DEPRESS_SENSE_PSEUDONYM_KEY` (losowy ciąg ≥16 znaków, tylko w Railway Variables, NIE w bazie). Kod
  uczestnika = HMAC-SHA256(klucz, patient_id), stały między eksportami. Z paczki usunięte: imię/nazwa, ID pacjenta i
  specjalisty (→ kody P-…/S-…), opiekunowie, urządzenia, IP, pole tekstowe `occasion`; daty → `day_index`.
  **Nie zmieniaj ani nie zgub klucza** — bez niego nie odtworzysz kodów, a zmiana klucza zmienia wszystkie kody.
- **Logi i urządzenia**: adres IP zapisywany z zamazanym ostatnim oktetem, ID pacjentów w ścieżkach skracane do 6
  znaków (istniejące wpisy w tabeli `devices` są przemaskowane przy starcie).
- To pseudonimizacja, nie anonimizacja — paczka i plik klucza nie mogą leżeć razem.


## Faza 13 — poprawność pomiarów (aktualizacja 2026-11-26)

- `POST /patients/{id}/data`: każda metryka opcjonalna (`null` = nie zmierzono, nie 0); nowe pola `sms_received`, `window_seconds`, `observed_at`, `diag`; walidacja zakresów (422 poza nimi).
- Statystyki 24 h: minuty i liczniki = SUMA z doby, udziały % = średnia ważona długością okna (pola `*_avg` zachowane dla zgodności z apkami). Wykres dzienny czasu ekranu = suma za dzień.
- Eksport badawczy zawiera `sms_received` i `window_seconds`.
- `ZAPIS_DANYCH_I_MODELE.md` — jak dane są zbierane/zapisywane i jak zrobić z nich wejście do modeli anomalii (skrypty w zestawie `depress-sense-ml.zip`).

## Faza 14 — kafelki wg własnej normy, rozmowy osobno, eksport SQL (2026-11-27)
Opis: `ZAPIS_DANYCH_I_EKSPORT.md`. Nowe pola POST /behavior (calls_in/out + minuty, missed, rejected, category_shopping/system_minutes, app_variant), migracje automatyczne, `scale_version` ankiet, eksport `/admin/export/research.zip|.sqlite|.sql`.

## Faza 15 — metoda % zmiany w ustawieniach specjalisty
Pliki: `trend_methods.py` (rejestr metod), `custom_model.py` (miejsce na model), tabela `specialist_settings`, endpointy `GET/PUT /specialists/{id}/settings`, `GET/PUT /portal/api/settings`. Opis: `ZAPIS_DANYCH_I_EKSPORT.md` §4.

## Faza 16 — diagnostyka danych, nowe pomiary, rytm dobowy, przegląd tygodniowy (2026-12-07)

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

**Endpointy dla aplikacji (Faza 17)**: `GET /patients/{id}/my-week` (rola P — własna samoocena z 7 dób), `GET /patients/{id}/rhythm` (rola S), `GET /patients/{id}/series?days=7..90` (role S i C). Aplikacja opiekuna obsługuje wielu podopiecznych (lista ID lokalnie); obie aplikacje (specjalisty, opiekuna) mają wybór motywu Jasny / Ciemny / Automatyczny.
