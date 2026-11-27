"""MIEJSCE NA WŁASNY MODEL zmiany/anomalii pokazywanej na kafelkach.

Ustaw AVAILABLE = True i zaimplementuj score(). Funkcja jest wywoływana osobno dla każdej metryki
(np. "calls_in", "sms", "screen_time_minutes", "movement") przy każdym odczycie kafelków specjalisty,
który wybrał metodę „Własny model”, więc musi być szybka (wytrenowany model wczytaj raz, na poziomie modułu).

ctx (trend_methods.TrendContext):
    ctx.patient_id
    ctx.days      — ostatnie ukończone doby pacjenta (czas lokalny): [{"d": "RRRR-MM-DD", "cov": godziny_pomiaru,
                    "v": {metryka: wartość_na_dobę lub None}}]
    ctx.series(m) — [(data, wartość)] tylko z dób ważnych (≥12 h pomiaru)
    ctx.today     — wartości od północy (częściowa doba)
    ctx.recent    — typowa wartość z 7 dni;  ctx.baseline — norma z 28 dni wcześniej (może być None)
Zwróć: zmianę w % względem normy (float, + = wzrost) albo None („brak porównania”).

Dłuższą historię (np. do uczenia) weź z eksportu: /admin/export/research.sqlite
"""
AVAILABLE = False


def score(ctx, metric, params):
    # PRZYKŁAD (usuń): odchylenie ostatniej doby od mediany
    # s = [v for _, v in ctx.series(metric)]
    # if len(s) < 5: return None
    # med = sorted(s[:-1])[len(s[:-1]) // 2]
    # return None if med == 0 else round((s[-1] - med) / med * 100, 1)
    return None
