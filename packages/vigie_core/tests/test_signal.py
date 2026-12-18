"""Normalisation, debounce et épisodes."""

from itertools import pairwise

from hypothesis import given
from hypothesis import strategies as st
from vigie_core.signal import (
    Debouncer,
    Transition,
    episodes_from_transitions,
    normalize,
    transitions_from_points,
)


def test_normalize_handles_broker_formats():
    # history : texte 'True'/'False' ; cache : JSON 'true'/'false' ; MQTT : booléen.
    assert normalize("True") == 1
    assert normalize("false") == 0
    assert normalize(True) == 1
    assert normalize('"true"') == 1
    assert normalize("n'importe quoi") is None
    assert normalize(None) is None


def test_contact_sensor_polarity_is_inverted():
    # contact = True signifie fermé : avec invert, 1 doit vouloir dire ouvert.
    assert normalize("True", invert=True) == 0
    assert normalize("False", invert=True) == 1


def test_bounce_on_close_yields_a_single_close():
    # Relevé réel : fermeture de la porte d'entrée = True/False/True dans la même seconde.
    points = [(0.0, "False"), (30.0, "True"), (30.2, "False"), (30.4, "True"), (3600.0, "True")]
    out = transitions_from_points(points, invert=True, debounce_s=2.0)
    assert [t.state for t in out] == [1, 0]
    assert out[1].ts == 30.4


def test_heartbeats_do_not_create_events():
    points = [
        (0.0, "True"),
        (900.0, "True"),
        (1800.0, "True"),
        (2000.0, "False"),
        (2900.0, "False"),
    ]
    out = transitions_from_points(points, invert=True)
    assert out == [Transition(2000.0, 1)]


def test_brief_real_opening_is_kept():
    # Ouverture de 4 s observée sur la porte d'entrée : au-dessus du debounce de 2 s.
    out = transitions_from_points([(0.0, "True"), (100.0, "False"), (104.0, "True")], invert=True)
    assert [(t.ts, t.state) for t in out] == [(100.0, 1), (104.0, 0)]


def test_flush_confirms_only_after_debounce():
    deb = Debouncer(2.0, initial_state=0)
    assert deb.feed(10.0, 1) == []
    assert deb.flush(11.0) == []
    assert deb.flush(12.0) == [Transition(10.0, 1)]
    assert deb.state == 1


def test_episodes_keep_open_one():
    trs = [Transition(1, 1), Transition(5, 0), Transition(9, 1)]
    assert episodes_from_transitions(trs) == [(1, 5), (9, None)]


@given(
    st.lists(
        st.tuples(st.floats(0.01, 50, allow_nan=False), st.booleans()), min_size=1, max_size=80
    )
)
def test_debounce_properties(steps):
    ts, points = 0.0, []
    for gap, value in steps:
        ts += gap
        points.append((ts, value))
    out = transitions_from_points(points, debounce_s=2.0, initial_state=0, now=ts + 10)
    # Les états alternent strictement, en partant de l'état initial.
    assert [t.state for t in out] == [(i + 1) % 2 for i in range(len(out))]
    # Aucun état confirmé ne dure moins que le debounce.
    assert all(b.ts - a.ts >= 2.0 for a, b in pairwise(out))
    # Insérer des répétitions (battements de cœur) ne change rien.
    doubled = [p for point in points for p in (point, (point[0] + 0.001, point[1]))]
    again = transitions_from_points(doubled, debounce_s=2.0, initial_state=0, now=ts + 10)
    assert [t.state for t in again] == [t.state for t in out]
