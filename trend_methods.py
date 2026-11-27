"""Metody liczenia strzałki/% zmiany na kafelkach (Faza 15).

Specjalista wybiera metodę w ustawieniach konta (GET/PUT /specialists/{id}/settings, a w panelu WWW
zakładka „Ustawienia”). Serwer przechowuje w migawce (patient_stats_snapshots.stats_json) szereg
DOBOWY pacjenta (ostatnie ~35 dób, czas lokalny), więc metodę można zmienić bez ponownego liczenia.

JAK DODAĆ WŁASNY MODEL
----------------------
1. Najprościej: wpisz kod w `custom_model.py` (funkcja `score`) — metoda „custom” pojawi się jako dostępna.
2. Albo dopisz nową funkcję poniżej i zarejestruj ją w METHODS (id, nazwa, opis, parametry).
Każda metoda dostaje:
    ctx    — TrendContext (dane pacjenta, patrz niżej)
    metric — nazwa metryki, np. "calls_in", "screen_time_minutes", "phone_activity"
    params — słownik parametrów wybranych w ustawieniach (z domyślnymi wartościami)
i zwraca zmianę w % (float; dodatnia = wzrost względem normy pacjenta) albo None („brak porównania”).
"""
from dataclasses import dataclass, field
from statistics import mean
from typing import Callable, Optional

MIN_VALID_DAY_H = 12.0      # doba liczy się, gdy ma ≥12 h pomiarów
MIN_REF_DAYS = 3            # minimalna liczba dób odniesienia


@dataclass
class TrendContext:
    patient_id: str
    # doby ukończone (od najstarszej): [{"d": "2026-11-20", "cov": 23.5, "v": {metryka: wartość_na_dobę|None}}]
    days: list = field(default_factory=list)
    today: dict = field(default_factory=dict)      # wartości od lokalnej północy (częściowa doba)
    recent: dict = field(default_factory=dict)     # typowa wartość z ostatnich 7 dni (na dobę)
    baseline: dict = field(default_factory=dict)   # ta sama miara z 28 dni przed tymi 7 (None, gdy za mało)

    def series(self, metric: str, min_cov: float = MIN_VALID_DAY_H) -> list:
        """[(data, wartość)] z dób ważnych (≥ min_cov h), bez braków pomiaru."""
        return [(d["d"], d["v"].get(metric)) for d in self.days
                if d["cov"] >= min_cov and d["v"].get(metric) is not None]


def _pct(cur: Optional[float], ref: Optional[float]) -> Optional[float]:
    if cur is None or ref is None:
        return None
    if ref == 0:
        return None if cur == 0 else 100.0
    return round((cur - ref) / ref * 100.0, 1)


def own_norm(ctx: TrendContext, metric: str, params: dict) -> Optional[float]:
    """Typowa wartość z 7 dni vs własna norma (28 dni wcześniej). Domyślna."""
    return _pct(ctx.recent.get(metric), ctx.baseline.get(metric))


def day_vs_mean(ctx: TrendContext, metric: str, params: dict) -> Optional[float]:
    """Odchylenie od średniej dziennej: ostatnia pełna doba (albo średnia 7 dni) vs średnia z N wcześniejszych dób.
    Przykład: wczoraj 5 rozmów, a średnio 10 → -50% (strzałka w dół)."""
    n = int(params.get("ref_days", 14))
    s = ctx.series(metric)
    if params.get("current", "last_day") == "last_7d":
        cur_days, ref_days = s[-7:], s[:-7][-n:]
        cur = mean(v for _, v in cur_days) if len(cur_days) >= 3 else None
    else:
        if not s:
            return None
        cur, ref_days = s[-1][1], s[:-1][-n:]
    if len(ref_days) < MIN_REF_DAYS:
        return None
    return _pct(cur, mean(v for _, v in ref_days))


def custom(ctx: TrendContext, metric: str, params: dict) -> Optional[float]:
    """Miejsce na własny model — patrz custom_model.py."""
    import custom_model
    return custom_model.score(ctx, metric, params)


def custom_available() -> bool:
    try:
        import custom_model
        return bool(getattr(custom_model, "AVAILABLE", False))
    except Exception:
        return False


METHODS = {
    "own_norm": {
        "name": "Własna norma pacjenta (7 dni vs 28 dni wcześniej)",
        "description": "Typowa wartość z ostatnich 7 dni porównana z normą pacjenta z 28 dni poprzedzających.",
        "params": {}, "fn": own_norm,
    },
    "day_vs_mean": {
        "name": "Odchylenie od średniej dziennej",
        "description": "Ostatnia pełna doba (albo średnia 7 dni) vs średnia dobowa z wcześniejszych dób. "
                       "Np. wczoraj 5 rozmów, średnio 10 → strzałka w dół.",
        "params": {
            "current": {"label": "Porównuj: last_day = ostatnia pełna doba, last_7d = średnia 7 dni", "default": "last_day", "options": ["last_day", "last_7d"]},
            "ref_days": {"label": "Z ilu wcześniejszych dób liczyć średnią dzienną (3–28)", "default": 14, "min": 3, "max": 28},
        },
        "fn": day_vs_mean,
    },
    "custom": {
        "name": "Własny model (custom_model.py)",
        "description": "Model dopisany przez administratora w pliku custom_model.py. "
                       "Dopóki nie jest zaimplementowany, kafelki pokazują „brak porównania”.",
        "params": {}, "fn": custom,
    },
}
DEFAULT_METHOD = "own_norm"


def resolve_params(method_id: str, raw: Optional[dict]) -> dict:
    """Parametry z ustawień + domyślne, z przycinaniem do dozwolonych zakresów."""
    spec = METHODS[method_id]["params"]
    raw = raw or {}
    out = {}
    for k, s in spec.items():
        v = raw.get(k, s["default"])
        if "options" in s:
            v = v if v in s["options"] else s["default"]
        else:
            try:
                v = max(s["min"], min(s["max"], int(v)))
            except Exception:
                v = s["default"]
        out[k] = v
    return out


def compute_percents(method_id: str, ctx: TrendContext, metrics: list, raw_params: Optional[dict] = None) -> dict:
    if method_id not in METHODS:
        method_id = DEFAULT_METHOD
    fn: Callable = METHODS[method_id]["fn"]
    params = resolve_params(method_id, raw_params)
    out = {}
    for m in metrics:
        try:
            out[m] = fn(ctx, m, params)
        except Exception:
            out[m] = None   # błąd modelu nie może zepsuć panelu
    return out


def describe() -> list:
    return [{"id": k, "name": v["name"], "description": v["description"], "params": v["params"],
             "available": (custom_available() if k == "custom" else True)} for k, v in METHODS.items()]
