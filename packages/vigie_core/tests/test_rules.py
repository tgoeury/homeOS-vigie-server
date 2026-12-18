"""Règles utilisateur : validation, conversion v1 → v2, évaluation, description."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from vigie_core.rules import (
    RuleContext,
    RuleDefinition,
    RuleSpec,
    RuleTracker,
    SensorSnapshot,
    TimeWindow,
    WeatherNow,
    WeatherPredicate,
    describe,
    parse_rule,
    sensor_ids_of,
    upgrade,
)

TZ = ZoneInfo("Europe/Paris")


def at(hour: int, minute: int = 0, day: int = 16) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)  # le 16/11/2026 est un lundi


OPEN = SensorSnapshot(1, 1, at(15).timestamp())
CLOSED = SensorSnapshot(2, 0, at(15).timestamp())


def ctx(now: datetime, *sensors: SensorSnapshot, weather: WeatherNow | None = None) -> RuleContext:
    return RuleContext(
        now_local=now,
        sensors={s.sensor_id: s for s in sensors},
        watched=frozenset(s.sensor_id for s in sensors),
        weather=weather,
    )


def step(tracker, rule, prev, now, *sensors, weather=None):
    spec = rule if isinstance(rule, RuleSpec) else upgrade(rule)
    return tracker.step(7, spec, prev_local=prev, ctx=ctx(now, *sensors, weather=weather))


def run(rule, prev, now, *sensors, weather=None):
    return step(RuleTracker(), rule, prev, now, *sensors, weather=weather)


def state(ids, value=1, quantifier="any", for_s=None):
    return {
        "op": "state",
        "sensor_ids": ids,
        "state": value,
        "quantifier": quantifier,
        "for_s": for_s,
    }


# ── validation ──────────────────────────────────────────────────────────────
def test_shape_is_validated():
    with pytest.raises(ValidationError):
        RuleDefinition(type="state_at_time")
    with pytest.raises(ValidationError):
        RuleDefinition(type="state_for_duration", duration_s=60, days=[9])
    with pytest.raises(ValidationError, match="au moins un capteur"):
        parse_rule({"when": {"op": "outdoor_temp", "cmp": "below", "value": 3}})
    with pytest.raises(ValidationError):
        parse_rule({"when": {"op": "all", "items": []}})
    deep: dict = state([1])
    for _ in range(7):
        deep = {"op": "not", "item": deep}
    with pytest.raises(ValidationError, match="imbriquée"):
        parse_rule({"when": deep})


def test_v1_is_accepted_wherever_a_rule_is_read():
    legacy = {"type": "state_at_time", "at": "22:30", "sensor_ids": [3], "repeat": "once"}
    spec = parse_rule(legacy)
    assert spec.version == 2 and spec.at == time(22, 30) and spec.repeat == "once"
    assert spec.when.op == "state" and sensor_ids_of(spec) == {3}
    # Une règle relue après enregistrement garde sa forme v2.
    assert parse_rule(spec.model_dump(mode="json")) == spec


# ── comportements v1, conservés après conversion ────────────────────────────
def test_still_open_at_2230_fires_once_when_the_hour_is_crossed():
    rule = RuleDefinition(type="state_at_time", at=time(22, 30), sensor_ids=[1, 2])
    assert run(rule, at(22, 28), at(22, 29), OPEN, CLOSED) == []
    fired = run(rule, at(22, 29), at(22, 30), OPEN, CLOSED)
    assert [w[0] for w in fired[0].witnesses] == [1]
    assert fired[0].dedupe_key == "rule:7:2026-11-16"
    assert run(rule, at(22, 30), at(22, 31), OPEN, CLOSED) == []


def test_at_time_survives_a_long_gap_between_evaluations():
    # Service redémarré : l'heure cible est passée pendant l'arrêt.
    rule = RuleDefinition(type="state_at_time", at=time(22, 30))
    assert len(run(rule, at(21, 0), at(23, 0), OPEN)) == 1


def test_window_wraps_midnight_and_dedupes_on_state_period():
    rule = RuleDefinition(
        type="state_during_window", window=TimeWindow(start=time(23), end=time(6))
    )
    tracker = RuleTracker()
    assert step(tracker, rule, at(22, 0), at(22, 1), OPEN) == []
    night = step(tracker, rule, at(2, 0, 17), at(2, 1, 17), OPEN)
    assert night and night[0].dedupe_key == f"rule:7:1:{int(OPEN.since)}"  # clé identique à la v1
    assert step(tracker, rule, at(2, 1, 17), at(2, 2, 17), OPEN) == []  # déjà signalé


def test_duration_and_weekday_filter():
    rule = RuleDefinition(type="state_for_duration", duration_s=7200)
    assert run(rule, at(16, 0), at(16, 30), OPEN) == []
    assert len(run(rule, at(17, 0), at(17, 1), OPEN)) == 1
    monday_only = RuleDefinition(type="state_for_duration", duration_s=60, days=[0])
    assert len(run(monday_only, at(17), at(17, 1), OPEN)) == 1
    tuesday = at(17, 1) + timedelta(days=1)
    assert run(monday_only, tuesday - timedelta(minutes=1), tuesday, OPEN) == []


def test_weather_predicate_blocks_when_unknown_or_unmet():
    rule = RuleDefinition(
        type="state_for_duration", duration_s=60, weather=WeatherPredicate(outdoor_temp_below=10)
    )
    assert run(rule, at(17), at(17, 1), OPEN) == []
    assert run(rule, at(17), at(17, 1), OPEN, weather=WeatherNow(temp_c=15)) == []
    assert len(run(rule, at(17), at(17, 1), OPEN, weather=WeatherNow(temp_c=4))) == 1


# ── v2 ──────────────────────────────────────────────────────────────────────
def test_closed_windows_at_21h_all_or_any():
    """Demande de l'utilisateur : « si les fenêtres de la chambre sont fermées à 21 h »."""
    w1, w2 = SensorSnapshot(1, 0, at(18).timestamp()), SensorSnapshot(2, 1, at(18).timestamp())
    every = parse_rule({"when": state([1, 2], value=0, quantifier="all"), "at": "21:00"})
    one = parse_rule({"when": state([1, 2], value=0, quantifier="any"), "at": "21:00"})
    assert run(every, at(20, 59), at(21), w1, w2) == []  # la seconde est ouverte
    assert [w[0] for w in run(one, at(20, 59), at(21), w1, w2)[0].witnesses] == [1]
    w2_closed = SensorSnapshot(2, 0, at(19).timestamp())
    fired = run(every, at(20, 59), at(21), w1, w2_closed)
    assert [w[0] for w in fired[0].witnesses] == [1, 2]


def test_boolean_tree_from_the_user_example():
    """(A | B) & (C | D) & !(J & K)."""
    spec = parse_rule(
        {
            "when": {
                "op": "all",
                "items": [
                    {"op": "any", "items": [state([1]), state([2])]},
                    {"op": "any", "items": [state([3]), state([4])]},
                    {"op": "not", "item": {"op": "all", "items": [state([5]), state([6])]}},
                ],
            }
        }
    )

    def snap(sid, value):
        return SensorSnapshot(sid, value, at(10).timestamp())

    base = [snap(1, 1), snap(2, 0), snap(3, 0), snap(4, 1), snap(5, 1), snap(6, 0)]
    fired = run(spec, at(11), at(11, 1), *base)
    assert [w[0] for w in fired[0].witnesses] == [1, 4]  # J et K n'y figurent pas (sous un NON)
    blocked = [*base[:4], snap(5, 1), snap(6, 1)]
    assert run(spec, at(11), at(11, 1), *blocked) == []


def test_window_open_while_cold_inside_rule_with_weather():
    """« Fenêtre du bureau ouverte et moins de 12 °C dehors » (la mesure intérieure : lot 2)."""
    spec = parse_rule(
        {
            "when": {
                "op": "all",
                "items": [state([1]), {"op": "outdoor_temp", "cmp": "below", "value": 12}],
            },
            "severity": "reminder",
        }
    )
    assert run(spec, at(17), at(17, 1), OPEN, weather=WeatherNow(temp_c=14)) == []
    assert len(run(spec, at(17), at(17, 1), OPEN, weather=WeatherNow(temp_c=9))) == 1


def test_a_new_sensor_fires_again_while_the_rule_stays_true():
    spec = parse_rule({"when": state([1, 2])})
    tracker = RuleTracker()
    door = SensorSnapshot(1, 1, at(23).timestamp())
    first = step(tracker, spec, at(23), at(23, 1), door, CLOSED)
    assert len(first) == 1
    assert step(tracker, spec, at(23, 1), at(23, 2), door, CLOSED) == []
    window = SensorSnapshot(2, 1, at(23, 5).timestamp())
    again = step(tracker, spec, at(23, 5), at(23, 6), door, window)
    assert [w[0] for w in again[0].witnesses] == [2]  # seul le nouveau est signalé
    # Tout se referme : la règle se réarme.
    shut = (
        SensorSnapshot(1, 0, at(23, 10).timestamp()),
        SensorSnapshot(2, 0, at(23, 10).timestamp()),
    )
    assert step(tracker, spec, at(23, 10), at(23, 11), *shut) == []
    assert not tracker.active and not tracker.reported


def test_restart_does_not_repeat_an_alert():
    spec = parse_rule({"when": state([1, 2])})
    both = SensorSnapshot(1, 1, at(9).timestamp()), SensorSnapshot(2, 1, at(9, 5).timestamp())
    before = run(spec, at(10), at(10, 1), *both)
    after_restart = run(spec, at(11), at(11, 1), *both)  # nouvelle mémoire, même situation
    assert before[0].dedupe_key == after_restart[0].dedupe_key


def test_unknown_or_missing_sensors_never_satisfy_a_condition():
    spec = parse_rule({"when": state([1, 9], quantifier="all")})
    assert run(spec, at(10), at(10, 1), OPEN) == []  # « tous » : le 9, inconnu, empêche de conclure
    assert len(run(parse_rule({"when": state([1, 9])}), at(10), at(10, 1), OPEN)) == 1  # « un »
    unknown = SensorSnapshot(1, None, None)
    assert run(parse_rule({"when": state([1])}), at(10), at(10, 1), unknown) == []


def test_describe_is_readable():
    names = {1: "Fenêtre bureau", 2: "Chambre 1", 3: "Chambre 2"}
    spec = parse_rule(
        {
            "when": {
                "op": "all",
                "items": [
                    state([1], for_s=1800),
                    {"op": "outdoor_temp", "cmp": "below", "value": 12},
                    {
                        "op": "any",
                        "items": [state([2, 3], value=0, quantifier="all"), {"op": "raining"}],
                    },
                ],
            },
            "days": [0, 1],
        }
    )
    assert describe(spec, names) == (
        "dès que « Fenêtre bureau » est ouvert depuis plus de 30 min et il fait moins de 12 °C "
        "dehors et (« Chambre 1 » et « Chambre 2 » sont tous fermés ou il pleut) (les lun, mar)"
    )
    at_time = parse_rule({"when": state([], value=0), "at": "21:00"})
    assert describe(at_time) == "à 21:00, si un capteur est fermé"
    legacy = RuleDefinition(
        type="state_at_time", at=time(22, 30), weather=WeatherPredicate(outdoor_temp_below=10)
    )
    assert describe(legacy) == "à 22:30, si le capteur est actif (ouvert) (moins de 10 °C dehors)"


# ── mesures (lot 2) ─────────────────────────────────────────────────────────
def fridge(*points):
    """Relevés (heure décimale, °C) de la sonde n° 5, le 16/11."""
    return {5: [(at(int(h), round((h % 1) * 60)).timestamp(), v) for h, v in points]}


def measure_ctx(now, measures, *sensors):
    return RuleContext(
        now_local=now,
        sensors={s.sensor_id: s for s in sensors},
        watched=frozenset(),
        measures=measures,
    )


def test_fridge_too_warm_for_30_minutes():
    spec = parse_rule(
        {"when": {"op": "measure", "sensor_id": 5, "cmp": "above", "value": 8, "for_s": 1800}}
    )
    tracker = RuleTracker()

    def check(now, measures):
        return tracker.step(
            7, spec, prev_local=now - timedelta(minutes=1), ctx=measure_ctx(now, measures)
        )

    # Porte ouverte : 10,6 °C pendant 10 minutes, puis retour à 5 °C. Pas d'alerte.
    assert check(at(10, 10), fridge((10.0, 10.6), (10.1, 5.0))) == []
    # Panne : au-dessus de 8 °C depuis 10 h 30.
    series = fridge((10.0, 5.0), (10.5, 8.4), (10.75, 9.1), (11.0, 9.8))
    assert check(at(10, 59), series) == []  # 29 min seulement
    fired = check(at(11, 1), series)
    assert fired and fired[0].witnesses == ((5, at(10, 30).timestamp()),)
    assert check(at(11, 2), series) == []  # déjà signalé


def test_stale_or_missing_readings_never_trigger():
    spec = parse_rule({"when": {"op": "measure", "sensor_id": 5, "cmp": "above", "value": 8}})
    old = fridge((6.0, 12.0))
    assert run_measure(spec, at(10), old) == []  # 4 h sans relevé : valeur périmée
    assert run_measure(spec, at(10), {}) == []
    assert len(run_measure(spec, at(6, 30), old)) == 1


def run_measure(spec, now, measures):
    return RuleTracker().step(
        7, spec, prev_local=now - timedelta(minutes=1), ctx=measure_ctx(now, measures)
    )


def test_ranges_and_description():
    outside = parse_rule(
        {"when": {"op": "measure", "sensor_id": 5, "cmp": "outside", "value": 2, "high": 7}}
    )
    assert len(run_measure(outside, at(10), fridge((9.9, 1.5)))) == 1
    assert run_measure(outside, at(10), fridge((9.9, 4.0))) == []
    with pytest.raises(ValidationError, match="borne haute"):
        parse_rule({"when": {"op": "measure", "sensor_id": 5, "cmp": "between", "value": 7}})
    office = parse_rule(
        {
            "when": {
                "op": "all",
                "items": [
                    state([1]),
                    {"op": "measure", "sensor_id": 5, "cmp": "below", "value": 17},
                    {"op": "outdoor_temp", "cmp": "below", "value": 12},
                ],
            },
            "severity": "reminder",
        }
    )
    assert sensor_ids_of(office) == {1, 5}
    assert describe(office, {1: "Fenêtre bureau", 5: "Bureau"}, {5: "°C"}) == (
        "dès que « Fenêtre bureau » est ouvert et « Bureau » est en dessous de 17 °C "
        "et il fait moins de 12 °C dehors"
    )
    assert describe(outside, {5: "Frigo"}, {5: "°C"}) == (
        "dès que « Frigo » est hors de l'intervalle 2 et 7 °C"
    )


def test_value_map_turns_any_value_into_0_or_1():
    from vigie_core.signal import ValueMap, normalize, to_float

    lux = ValueMap(threshold=50)
    assert normalize("120", value_map=lux) == 1 and normalize(12, value_map=lux) == 0
    dark = ValueMap(threshold=10, above=False)
    assert normalize(3.5, value_map=dark) == 1
    alarm = ValueMap(
        true_values=frozenset({"armed", "triggered"}), false_values=frozenset({"disarmed"})
    )
    assert normalize("Armed", value_map=alarm) == 1 and normalize("disarmed", value_map=alarm) == 0
    assert normalize("pending", value_map=alarm) is None
    assert normalize("true") == 1  # sans réglage : interprétation par défaut
    assert to_float("4,9") == 4.9 and to_float(True) is None and to_float("nan") is None
