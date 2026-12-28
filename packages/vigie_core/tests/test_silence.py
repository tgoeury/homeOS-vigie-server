"""Condition « aucun message depuis » : un capteur, une sonde ou un service qui se tait."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from vigie_core.rules import (
    Heard,
    RuleContext,
    RuleTracker,
    describe,
    evaluate,
    parse_rule,
    sensor_ids_of,
    silent_witnesses,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Paris"))
T = NOW.timestamp()
H = 3600.0
DAY_RULE = {"when": {"op": "silence", "sensor_ids": [1, 2], "for_s": 26 * 3600}}


def ctx(heard: dict[int, Heard], now: datetime = NOW) -> RuleContext:
    return RuleContext(now_local=now, sensors={}, watched=frozenset(), heard=heard)


def test_true_for_each_sensor_silent_longer_than_the_delay() -> None:
    spec = parse_rule(DAY_RULE)
    heard = {1: Heard(T - 27 * H, T - 90 * H), 2: Heard(T - 25 * H, T - 90 * H)}
    assert evaluate(spec.when, ctx(heard)) == (True, frozenset({(1, T - 27 * H)}))
    assert silent_witnesses(spec, ctx(heard)) == {(1, T - 27 * H)}


def test_unknown_sensor_is_never_called_silent() -> None:
    assert evaluate(parse_rule(DAY_RULE).when, ctx({})) == (False, frozenset())


def test_a_restart_or_cut_leaves_time_to_hear_again() -> None:
    """Au retour de la liaison, un battement de 10 min n'est jugé qu'après 10 min d'écoute ;
    une tâche quotidienne, après une heure au plus."""
    beat = parse_rule({"when": {"op": "silence", "sensor_ids": [1], "for_s": 600}})
    assert not evaluate(beat.when, ctx({1: Heard(T - 5 * H, T - 300)}))[0]
    assert evaluate(beat.when, ctx({1: Heard(T - 5 * H, T - 600)}))[0]
    daily = parse_rule(DAY_RULE)
    assert not evaluate(daily.when, ctx({1: Heard(T - 30 * H, T - 0.9 * H)}))[0]
    assert evaluate(daily.when, ctx({1: Heard(T - 30 * H, T - H)}))[0]


def test_one_firing_per_silence_then_again_after_a_message() -> None:
    spec, tracker = parse_rule(DAY_RULE), RuleTracker()

    def step(minutes: float, last: float) -> list[str]:
        now = NOW + timedelta(minutes=minutes)
        fired = tracker.step(
            7, spec, prev_local=now - timedelta(minutes=1), ctx=ctx({1: Heard(last, 0.0)}, now)
        )
        return [f.dedupe_key for f in fired]

    first, second = T - 26 * H, T + 60
    assert step(0, first) == [f"rule:7:1:{int(first)}"]
    assert step(1, first) == []
    assert step(2, second) == []
    assert step(27 * 60, second) == [f"rule:7:1:{int(second)}"]


def test_silence_alone_makes_a_valid_rule_and_reads_in_french() -> None:
    spec = parse_rule(DAY_RULE)
    assert sensor_ids_of(spec) == {1, 2}
    assert describe(spec, {1: "Escarcelle", 2: "Vigie"}) == (
        "dès que « Escarcelle » ou « Vigie » n'a rien envoyé depuis plus de 26 h"
    )
    for bad in ({"sensor_ids": [], "for_s": 600}, {"sensor_ids": [1], "for_s": 10}):
        with pytest.raises(ValidationError):
            parse_rule({"when": {"op": "silence", **bad}})


def test_state_words_follow_the_sensor() -> None:
    spec = parse_rule({"when": {"op": "state", "sensor_ids": [1], "state": 1}})
    words = {1: ("en erreur", "en ordre")}
    assert describe(spec, {1: "Sauvegarde"}, words=words) == "dès que « Sauvegarde » est en erreur"
