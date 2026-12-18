"""Habitudes, features, scoring de palier 0 et explications."""

import math

import numpy as np
from core_fixtures import DOOR, QUIET, TZ, WINDOW, local_ts
from vigie_core.baseline import BaselineScorer, baseline_raw
from vigie_core.explain import alert_text, format_duration, sensor_display_name, sensor_label
from vigie_core.features import (
    FEATURE_NAMES,
    Site,
    WeatherPoint,
    WeatherSeries,
    as_dict,
    compute_features,
    schema_hash,
)
from vigie_core.habit import HabitProfile
from vigie_core.types import ObservationKind, SensorKind

SITE = Site(TZ, 45.5, 6.2)


def feats(house, habit, sensor, start, ts, kind, weather=None):
    return as_dict(
        compute_features(
            sensor_id=sensor,
            ts=ts,
            episode_start=start,
            obs_kind=kind,
            history=house,
            habit=habit,
            weather=weather,
            site=SITE,
        )
    )


def test_habit_learns_the_morning_airing(house):
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    morning = habit.active_rate(WINDOW, local_ts(30, 8.25))
    night = habit.active_rate(WINDOW, local_ts(30, 23.0))
    assert morning > 0.3 and night < 0.02
    # Une durée de 30 min est ordinaire, 6 h est extrême.
    assert 0.2 < habit.duration_pct(WINDOW, local_ts(30, 8.0), 1800) < 0.99
    assert habit.duration_pct(WINDOW, local_ts(30, 8.0), 6 * 3600) > 0.95


def test_habit_is_point_in_time(house):
    # Ajusté au jour 10, le profil ne voit que 9 épisodes : rien du futur.
    early = HabitProfile.fit(house, local_ts(10, 0), TZ)
    assert early.n_episodes(WINDOW) == 9
    assert HabitProfile.fit(house, local_ts(29, 0), TZ).n_episodes(WINDOW) == 28


def test_new_sensor_inherits_kind_prior(house):
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    # QUIET n'a jamais bougé : son taux du matin est tiré vers celui des fenêtres.
    assert habit.active_rate(QUIET, local_ts(30, 8.25)) > habit.active_rate(
        QUIET, local_ts(30, 3.0)
    )
    assert habit.duration_pct(QUIET, local_ts(30, 8.0), 6 * 3600) > 0.9


def test_feature_vector_shape_and_schema(house):
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    x = compute_features(
        sensor_id=WINDOW,
        ts=local_ts(29, 8.0),
        episode_start=local_ts(29, 8.0),
        obs_kind=ObservationKind.TRANSITION,
        history=house,
        habit=habit,
        weather=None,
        site=SITE,
    )
    assert x.shape == (len(FEATURE_NAMES),) and x.dtype == np.float32
    assert np.isfinite(x).all()
    assert len(schema_hash()) == 16
    f = as_dict(x)
    assert f["kind_window"] == 1.0 and f["weather_missing"] == 1.0
    assert f["doy_sin"] == 0.0  # moins de 400 jours d'historique : saison neutralisée


def test_features_ignore_the_future(house):
    habit = HabitProfile.fit(house, local_ts(15, 0), TZ)
    ts = local_ts(15, 8.0)
    before = feats(house, habit, WINDOW, ts, ts, ObservationKind.TRANSITION)
    house.open(DOOR, local_ts(20, 3.0))  # évènement postérieur à l'observation
    after = feats(house, habit, WINDOW, ts, ts, ObservationKind.TRANSITION)
    assert before == after


def test_weather_and_house_context(house):
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    weather = WeatherSeries()
    weather.add(WeatherPoint(local_ts(28, 22.0), temp_c=10.0))
    weather.add(
        WeatherPoint(local_ts(29, 22.0), temp_c=4.0, humidity=80, wind_speed=3, raining=True)
    )
    house.open(DOOR, local_ts(29, 22.4))
    f = feats(
        house, habit, WINDOW, local_ts(29, 16.0), local_ts(29, 22.5), ObservationKind.TICK, weather
    )
    assert f["weather_missing"] == 0.0 and f["outdoor_temp_c"] == 4.0
    assert f["outdoor_temp_delta_24h"] == -6.0 and f["is_raining"] == 1.0
    assert f["others_active_count"] == 1.0 and f["house_transitions_30m"] == 1.0
    assert math.isclose(math.expm1(f["elapsed_active_s_log"]), 6.5 * 3600, rel_tol=1e-3)


def test_baseline_ranks_the_spec_examples(house):
    """Les deux exemples du cahier des charges doivent ressortir, pas la routine."""
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    T, K = ObservationKind.TRANSITION, ObservationKind.TICK
    routine_open = baseline_raw(feats(house, habit, DOOR, local_ts(29, 7.5), local_ts(29, 7.5), T))
    night_open = baseline_raw(feats(house, habit, DOOR, local_ts(29, 3.0), local_ts(29, 3.0), T))
    airing = baseline_raw(feats(house, habit, WINDOW, local_ts(29, 8.0), local_ts(29, 8.25), K))
    left_open = baseline_raw(feats(house, habit, WINDOW, local_ts(29, 16.0), local_ts(29, 22.5), K))
    assert night_open > 0.85 > routine_open
    assert left_open > 0.85 > airing


def test_scorer_threshold_respects_budget_and_floor():
    rng = np.random.default_rng(0)
    raw = rng.uniform(0, 0.7, 2000).tolist()
    episode_max = rng.uniform(0, 0.7, 600).tolist()
    # Rien ne dépasse le plancher : le budget ne doit pas forcer des alertes.
    scorer = BaselineScorer.calibrate(raw, episode_max, days=30, budget_per_day=3, min_raw=0.85)
    assert scorer.raw_threshold == 0.85
    # Beaucoup d'épisodes très inhabituels : le budget remonte le seuil au-dessus du plancher.
    busy = BaselineScorer.calibrate(
        raw + [0.95] * 400,
        episode_max + rng.uniform(0.86, 1.0, 400).tolist(),
        days=30,
        budget_per_day=3,
        min_raw=0.85,
    )
    assert busy.raw_threshold > 0.85
    result = busy.score({"obs_kind": 1.0, "habit_active_rate": 0.0, "habit_duration_pct": 1.0})
    assert result.alert and 0.0 <= result.threshold <= result.score <= 1.0


def test_alert_text_matches_the_expected_wording(house):
    habit = HabitProfile.fit(house, local_ts(29, 0), TZ)
    weather = WeatherSeries()
    weather.add(WeatherPoint(local_ts(29, 22.0), temp_c=4.0))
    f = feats(
        house, habit, WINDOW, local_ts(29, 16.5), local_ts(29, 22.7), ObservationKind.TICK, weather
    )
    text = alert_text(
        sensor_name="Fenêtre chambre 1",
        kind=SensorKind.WINDOW,
        ts=local_ts(29, 22.7),
        tz=SITE.tz,
        features=f,
        reason="ml",
        typical_duration_s=habit.typical_duration_s(WINDOW),
    )
    assert text.startswith("Fenêtre chambre 1 : ouverte depuis 6 h 12.")
    assert "Il est 22 h 42, 4 °C dehors." in text
    assert "moins de 1 % du temps à cette heure" in text and "durée habituelle 30 min" in text
    assert format_duration(45) == "45 s" and format_duration(90000) == "1 j 1 h"


def test_sensor_names_carry_the_room() -> None:
    # Chat et alertes : « Nom - Pièce » ; règles : « Pièce-Nom ». Le nom seul sans pièce.
    assert sensor_display_name("Fenêtre", "Bureau") == "Fenêtre - Bureau"
    assert sensor_display_name(" Porte ", "") == "Porte"
    assert sensor_label("Frigo", "Température") == "Frigo-Température"
    assert sensor_label("", "Porte") == "Porte"
