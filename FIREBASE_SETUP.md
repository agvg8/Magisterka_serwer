# Push (Firebase Cloud Messaging) — konfiguracja

Dzięki temu powiadomienia przychodzą **także przy zamkniętej apce** (serwer wysyła je natychmiast).
Bez tej konfiguracji apki działają jak dotąd (odpytywanie co 30 s, tylko przy otwartej apce).
Kod apek i serwera jest już gotowy — brakuje tylko Twojego projektu Firebase i dwóch wpisów w Gradle.

## 1. Projekt Firebase (raz, ok. 10 min, bezpłatnie)
1. https://console.firebase.google.com → **Dodaj projekt** (Analytics możesz wyłączyć).
2. W projekcie: **Dodaj aplikację → Android**, trzy razy — po jednej na apkę. Nazwa pakietu MUSI być
   identyczna z `applicationId` w `build.gradle` danej apki (np. `com.depresssense.pacjent`,
   `com.depresssense.specjalista`, `com.depresssense.opiekun`).
3. Dla każdej apki pobierz `google-services.json` i wrzuć do folderu `app/` jej modułu.

## 2. Gradle (w każdej z trzech apek)
`build.gradle.kts` (projekt):
```kotlin
plugins {
    id("com.google.gms.google-services") version "4.4.2" apply false
}
```
`app/build.gradle.kts` (moduł):
```kotlin
plugins {
    id("com.google.gms.google-services")
}
dependencies {
    implementation(platform("com.google.firebase:firebase-bom:33.7.0"))
    implementation("com.google.firebase:firebase-messaging")
}
```
(W wersji Groovy: `id 'com.google.gms.google-services'` i `implementation platform(...)`.)

## 3. Serwer (Railway)
1. Firebase → ⚙ Ustawienia projektu → **Konta usługi** → **Generuj nowy klucz prywatny** → plik JSON.
2. Railway → Variables → `DEPRESS_SENSE_FCM_SERVICE_ACCOUNT` = **cała zawartość** tego pliku JSON.
3. Wgraj nowy zip serwera (są w nim nowe zależności `google-auth`, `requests`) i zrestartuj.
4. Sprawdź (zalogowana jako admin): `https://mgsw.up.railway.app/admin/push-status` →
   `{"configured": true, "tokens": {...}}`. Liczby tokenów rosną, gdy apki się uruchomią.
Klucz JSON to hasło do wysyłania push — nie wrzucaj go do repozytorium ani na czat.

## Co i do kogo przychodzi (nowi pacjenci NIE wysyłają push — pojawiają się na liście nieprzypisanych)
| Zdarzenie | Odbiorca |
|---|---|
| Wynik PHQ-9 z pytaniem 9. > 0 | specjalista pacjenta + opiekunowie pacjenta (natychmiast) |
| Trwała zmiana zachowania / brak kontaktu >48 h | specjalista (kontrola co 5 min) |
| Opiekun prosi o kontakt | specjalista |
| Specjalista inicjuje kontakt | pacjent |

W wiadomości push lecą tylko typ zdarzenia i identyfikatory techniczne — **bez imion, wyników i treści**;
tekst powiadomienia budują same apki.

## Uwagi
- Android 13+: apka musi mieć zgodę na powiadomienia (prosi o nią przy uruchomieniu).
- Xiaomi/MIUI, Huawei i niektóre Samsungi zabijają apki w tle: dla każdej apki włącz *Autostart* i
  ustaw baterię na *Bez ograniczeń*. Apka **wymuszenie zatrzymana** (Force stop) nie odbierze push, dopóki
  się jej nie uruchomi.
- Endpointy apek nadal nie mają uwierzytelnienia (Faza 12) — `/push/register` też; kto zna ID, mógłby
  podpiąć własny token. Do wersji badawczej akceptowalne, do produkcji do zamknięcia fazą 12.
