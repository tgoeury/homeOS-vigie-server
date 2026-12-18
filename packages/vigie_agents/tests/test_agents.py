"""Agents : tout ce qui ne dépend pas d'un vrai modèle (aucun appel réseau)."""

from __future__ import annotations

import asyncio
from datetime import time

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel
from vigie_agents import pipeline
from vigie_agents.config import AgentSettings
from vigie_agents.evals import summarize
from vigie_agents.models import ModelError, build_model, split_spec
from vigie_agents.pipeline import (
    RuleIncomplete,
    build_rule,
    duration_minutes_in,
    interpret,
    match_sensors,
    render_context,
    sensors_in,
    times_in,
)
from vigie_agents.schemas import (
    AlertCtx,
    Context,
    EpisodeCtx,
    InterpretRequest,
    RuleProposal,
    SensorCtx,
)
from vigie_agents.service import create_app

NOW = 1794866400.0  # lundi 16 novembre 2026, 23 h à Paris
SENSORS = [
    SensorCtx(id=1, name="Chambre 1 fenêtre", kind="window", state=1, state_since=NOW - 7200),
    SensorCtx(id=2, name="Chambre 2 fenêtre", kind="window", state=0, state_since=NOW - 9000),
    SensorCtx(id=3, name="Entrée porte", kind="door_exterior", state=0, state_since=NOW - 600),
]
FRIDGE = SensorCtx(
    id=4,
    name="Réfrigérateur",
    value_type="numeric",
    category="environment",
    unit="°C",
    value=4.9,
    value_ts=NOW - 720,
    description="Sonde du réfrigérateur ; au-dessus de 8 °C la nourriture se gâte.",
)
ALERT = AlertCtx(
    id=7, sensor_name="Chambre 1 fenêtre", ts=NOW - 60, reason="ml", status="sent", message="…"
)
CTX = Context(
    now=NOW,
    sensors=SENSORS,
    episodes=[EpisodeCtx(sensor_name="Entrée porte", start_ts=NOW - 620, end_ts=NOW - 600)],
    outdoor_temp_c=4.0,
    raining=False,
)


def run(text: str, outputs: dict[str, dict], ctx: Context = CTX, **request: object) -> object:
    """Fait tourner le pipeline avec des modèles de test : un par agent, à sortie fixée."""

    def fake_build(spec: str, settings: AgentSettings) -> TestModel:
        agent = spec.removeprefix("test:")
        return TestModel(custom_output_args=outputs[agent])

    routes = {a: f"test:{a}" for a in ("router", "alert_reply", "rules", "questions")}
    original, pipeline.build_model = pipeline.build_model, fake_build  # type: ignore[assignment]
    try:
        req = InterpretRequest(text=text, context=ctx, routes=routes, **request)  # type: ignore[arg-type]
        return asyncio.run(interpret(req, AgentSettings()))
    finally:
        pipeline.build_model = original


# ── extraction déterministe ─────────────────────────────────────────────────
def test_times_and_durations_are_read_from_french_text() -> None:
    assert times_in("encore ouverte après 22h30") == [time(22, 30)]
    assert times_in("entre 23 h et 6h") == [time(23, 0), time(6, 0)]
    assert times_in("à 21:15 précises") == [time(21, 15)]
    assert times_in("entre minuit et 5h") == [time(0, 0), time(5, 0)]
    assert times_in("la chambre 1 et la chambre 2") == []
    assert duration_minutes_in("ouverte depuis plus de 2 heures") == 120
    assert duration_minutes_in("reste ouverte plus de 20 min") == 20
    assert duration_minutes_in("à 22h30") == 0


def test_sensors_are_matched_despite_accents_and_wording() -> None:
    found, unknown = match_sensors(["chambre 1 fenetre", "Entree porte", "garage"], SENSORS)
    assert [s.id for s in found] == [1, 3] and unknown == ["garage"]
    # Dans le message : tous les mots du nom doivent y figurer.
    assert [s.id for s in sensors_in("la fenêtre de la chambre 1 est ouverte", SENSORS)] == [1]
    assert sensors_in("la fenêtre est ouverte", SENSORS) == []


def summary(action) -> dict:
    return summarize(action.definition, [s.name for s in SENSORS])


def test_rule_is_completed_from_the_message_when_the_model_left_blanks() -> None:
    text = "Préviens-moi si la fenêtre de la chambre 1 est encore ouverte après 22h30"
    action, found = build_rule(RuleProposal(kind="at_time"), SENSORS, text)
    got = summary(action)
    assert got["at"] == "22:30" and got["sensors"] == ["Chambre 1 fenêtre"] and got["state"] == 1
    assert [s.name for s in found] == ["Chambre 1 fenêtre"]

    # Rangée à tort en at_time par le modèle : la durée citée la reclasse.
    action, _ = build_rule(
        RuleProposal(kind="at_time"),
        SENSORS,
        "si la porte de l'entrée reste ouverte plus de 20 minutes",
    )
    assert summary(action)["at"] is None and summary(action)["for_s"] == 1200


def test_the_message_wins_over_what_the_model_invents() -> None:
    """Relevé réel sur Llama 3.2 3B : une plage 08:00–18:00 inventée pour « plus de 20 minutes »."""
    invented = RuleProposal(
        kind="during_window", window_start="08:00", window_end="18:00", duration_minutes=5
    )
    text = "Alerte-moi si la porte de l'entrée reste ouverte plus de 20 minutes"
    action, _ = build_rule(invented, SENSORS, text)
    assert summary(action)["for_s"] == 1200 and "window" not in summary(action)

    wrong = RuleProposal(
        kind="during_window", window_start="22:00", window_end="23:59", outdoor_temp_below=12
    )
    text = "Avertis-moi si la chambre 2 est encore ouverte à 22h quand il fait moins de 5 degrés"
    action, found = build_rule(wrong, SENSORS, text)
    got = summary(action)
    assert got["at"] == "22:00" and got["outdoor"] == {"cmp": "below", "value": 5.0}
    assert [s.name for s in found] == ["Chambre 2 fenêtre"]  # « la chambre 2 » suffit

    night = build_rule(RuleProposal(), SENSORS, "si l'entrée porte s'ouvre entre 23h et 6h")[0]
    assert summary(night)["window"] == ["23:00", "06:00"] and summary(night)["at"] is None
    # Une heure donnée par le modèle mais absente du message n'est pas retenue.
    with pytest.raises(RuleIncomplete, match="quelle heure"):
        build_rule(
            RuleProposal(kind="at_time", at="21:00"), SENSORS, "préviens-moi pour la fenêtre"
        )


def test_closed_all_and_reminder_come_from_the_message() -> None:
    """Demande de l'utilisateur : être prévenu, à 21 h, si les fenêtres des chambres sont fermées."""
    text = "Rappelle-moi d'aérer si toutes les fenêtres sont fermées à 21h"
    action, _ = build_rule(RuleProposal(), SENSORS, text)
    got = summary(action)
    assert got["state"] == 0 and got["quantifier"] == "all" and got["severity"] == "reminder"
    assert got["sensors"] == [
        "Chambre 1 fenêtre",
        "Chambre 2 fenêtre",
    ]  # les fenêtres, pas la porte
    assert got["at"] == "21:00"
    not_closed = build_rule(
        RuleProposal(), SENSORS, "préviens-moi si l'entrée n'est pas fermée à 23h"
    )
    assert summary(not_closed[0])["state"] == 1


def test_measure_rules_from_the_chat() -> None:
    sensors = [*SENSORS, FRIDGE]
    text = "Préviens-moi si le frigo dépasse 8 °C pendant plus de 30 minutes"
    action, found = build_rule(RuleProposal(sensor_names=["Réfrigérateur"]), sensors, text)
    got = summarize(action.definition, [s.name for s in sensors])
    assert got["measure"] == {
        "sensor": "Réfrigérateur",
        "cmp": "above",
        "value": 8.0,
        "for_s": 1800,
    }
    assert "sensors" not in got and [s.name for s in found] == ["Réfrigérateur"]
    # Fenêtre ouverte, et froid dehors : deux seuils, chacun à sa place.
    office = build_rule(
        RuleProposal(),
        sensors,
        "préviens-moi si la chambre 1 est ouverte et que le frigo est au-dessus de 6 "
        "et qu'il fait moins de 12 degrés dehors",
    )[0]
    got = summarize(office.definition, [s.name for s in sensors])
    assert got["sensors"] == ["Chambre 1 fenêtre"] and got["outdoor"] == {
        "cmp": "below",
        "value": 12.0,
    }
    assert got["measure"]["value"] == 6.0 and got["at"] is None
    with pytest.raises(RuleIncomplete, match="seuil"):
        build_rule(RuleProposal(), sensors, "préviens-moi si le frigo chauffe")


def test_rule_asks_for_what_is_missing() -> None:
    with pytest.raises(RuleIncomplete, match="quelle heure"):
        build_rule(RuleProposal(kind="at_time"), SENSORS, "préviens-moi pour la chambre 1")
    with pytest.raises(RuleIncomplete, match="Capteurs connus"):
        build_rule(
            RuleProposal(kind="at_time", at="21:00", sensor_names=["véranda"]),
            SENSORS,
            "la véranda à 21h",
        )


def test_context_is_rendered_as_plain_facts() -> None:
    text = render_context(CTX)
    assert "Heure actuelle : lundi 16/11, 23 h 00." in text
    assert "- Chambre 1 fenêtre (fenêtre) : ouverte depuis 2 h 00" in text
    assert "- Entrée porte : à 22 h 49 (il y a 10 min), pendant 20 s" in text
    assert "Aucune alerte dans les dernières 24 heures." in text


# ── fournisseurs ────────────────────────────────────────────────────────────
def test_model_specs_and_unconfigured_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert split_spec("ollama:llama3.2:3b") == ("ollama", "llama3.2:3b")
    with pytest.raises(ModelError, match="fournisseur:nom"):
        split_spec("gpt-4")
    for var in ("OPENAI_API_KEY", "META_API_KEY", "AZURE_OPENAI_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    for spec in ("openai:x", "meta:x", "azure:x"):
        with pytest.raises(ModelError, match="n'est pas configuré"):
            build_model(spec, AgentSettings())
    assert build_model("ollama:llama3.2:3b", AgentSettings()).model_name == "llama3.2:3b"


# ── pipeline ────────────────────────────────────────────────────────────────
def test_each_agent_gets_only_its_own_model() -> None:
    outputs = {"router": {"intent": "question"}, "questions": {"kind": "open_now"}}
    result = run("dis, les fenêtres, ça donne quoi", outputs)
    assert result.intent == "question" and result.action is None
    assert result.reply == "Ouvert en ce moment :\n• Chambre 1 fenêtre : ouverte depuis 2 h 00"
    # Seuls les agents réellement sollicités apparaissent, chacun avec le modèle affecté.
    assert result.models == {"router": "test:router", "questions": "test:questions"}


def test_unambiguous_phrasings_are_routed_without_the_model() -> None:
    assert pipeline.quick_intent("Préviens-moi si la porte reste ouverte", False) == "rule_request"
    assert pipeline.quick_intent("Tout est bien fermé ?", False) == "question"
    assert pipeline.quick_intent("je pars en week-end", False) == "away_on"
    assert pipeline.quick_intent("nous sommes revenus de vacances", False) == "away_off"
    assert pipeline.quick_intent("tu peux arrêter la surveillance totale", False) == "away_off"
    assert pipeline.quick_intent("merci beaucoup", False) is None
    # Une alerte attend : « c'est moi, je pars » y répond d'abord.
    assert pipeline.quick_intent("c'est moi, je pars", True) is None
    # Le routeur factice dirait « other » : il n'est pas consulté pour une question.
    result = run(
        "Des fenêtres sont ouvertes ?",
        {"router": {"intent": "other"}, "questions": {"text": "Oui."}},
    )
    assert result.intent == "question" and "router" not in result.models


def test_with_a_pending_alert_the_reply_is_checked_before_routing() -> None:
    pending = CTX.model_copy(update={"pending_alert": ALERT})
    # Relevé réel : le routeur classait « j'avais oublié, je ferme » en annonce de retour.
    outputs = {"router": {"intent": "away_off"}, "alert_reply": {"verdict": "abnormal"}}
    result = run("ah non, j'avais oublié, je ferme tout de suite", outputs, pending)
    assert result.intent == "alert_reply" and result.action.value == "abnormal"
    assert result.models == {"alert_reply": "test:alert_reply"}
    # Message sans rapport avec l'alerte : il suit le chemin normal.
    outputs = {"router": {"intent": "other"}, "alert_reply": {"verdict": "unrelated"}}
    assert run("je pars en week-end", outputs, pending).action.model_dump() == {
        "type": "set_away",
        "active": True,
    }
    assert run("merci", outputs, pending).intent == "other"


def test_alert_reply_only_when_an_alert_is_pending() -> None:
    outputs = {"router": {"intent": "alert_reply"}, "alert_reply": {"verdict": "normal"}}
    assert run("c'est moi", outputs).intent == "other"  # pas d'alerte : le routeur est corrigé
    result = run("c'est moi", outputs, CTX.model_copy(update={"pending_alert": ALERT}))
    assert result.action.model_dump() == {"type": "answer_alert", "alert_id": 7, "value": "normal"}
    unclear = run(
        "hum",
        {"router": {"intent": "alert_reply"}, "alert_reply": {"verdict": "unclear"}},
        CTX.model_copy(update={"pending_alert": ALERT}),
    )
    assert unclear.action is None and "normal" in unclear.reply


def test_rule_request_becomes_a_validated_proposal() -> None:
    text = "Préviens-moi si la fenêtre de la chambre 1 est encore ouverte à 22h30"
    result = run(
        text,
        {
            # « Préviens-moi si » route sans le modèle : ce routeur factice dirait « other ».
            "router": {"intent": "other"},
            "rules": {"kind": "at_time", "name": "Chambre le soir"},
        },
    )
    assert "router" not in result.models
    assert result.action.type == "propose_rule"
    assert summary(result.action)["sensors"] == ["Chambre 1 fenêtre"]
    assert (
        result.reply
        == "Je propose la règle « Chambre le soir » (menace) : à 22:30, si « Chambre 1 fenêtre » est ouvert."
    )
    vague = run(
        "surveille la maison", {"router": {"intent": "rule_request"}, "rules": {"kind": "at_time"}}
    )
    assert vague.action is None and vague.reply == "À quelle heure dois-je vérifier ?"


def test_away_intents_propose_but_do_not_act() -> None:
    assert run("je pars", {"router": {"intent": "away_on"}}).action.model_dump() == {
        "type": "set_away",
        "active": True,
    }
    assert run("je rentre", {"router": {"intent": "away_off"}}).action.active is False


def test_service_reports_bad_models_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = TestClient(create_app(AgentSettings(ollama_base_url="http://127.0.0.1:9/v1")))
    body = {"text": "bonjour", "context": {"now": NOW}, "default_model": "openai:x"}
    response = client.post("/v1/interpret", json=body)
    assert response.status_code == 422 and "OpenAI n'est pas configuré" in response.json()["detail"]
    status = client.get("/v1/status").json()
    by_id = {p["id"]: p for p in status["providers"]}
    assert set(by_id) == {"ollama", "anthropic", "openai", "meta", "azure"}
    assert by_id["ollama"]["reachable"] is False and by_id["openai"]["configured"] is False


def test_service_requires_the_shared_token_when_one_is_set() -> None:
    cfg = AgentSettings(token="jeton-partage", ollama_base_url="http://127.0.0.1:9/v1")
    client = TestClient(create_app(cfg))
    assert client.get("/v1/status").status_code == 401
    assert client.get("/v1/status", headers={"Authorization": "Bearer faux"}).status_code == 401
    assert (
        client.get("/v1/status", headers={"Authorization": "Bearer jeton-partage"}).status_code
        == 200
    )
    assert client.get("/health").status_code == 200


# ── questions : réponses écrites par le code ────────────────────────────────
def test_questions_are_answered_from_the_data_not_by_the_model() -> None:
    """Relevé réel : le modèle rédigeait « l'entrée est ouverte » alors que tout était fermé."""
    none = {"router": {"intent": "other"}, "questions": {"kind": "unknown"}}
    assert run("Est-ce que tout est fermé ?", none).reply.startswith("Ouvert en ce moment :")
    closed = CTX.model_copy(
        update={"sensors": [s.model_copy(update={"state": 0}) for s in SENSORS]}
    )
    assert run("Est-ce que tout est fermé ?", none, closed).reply == "Tout est fermé."
    assert (
        run("La porte d'entrée est-elle fermée ?", none).reply
        == "Entrée porte : fermée depuis 10 min."
    )
    reply = run("Y a-t-il eu du passage par l'entrée cette nuit ?", none).reply
    assert (
        reply
        == "1 ouverture(s) dans les 12 dernières heures :\n• Entrée porte à 22 h 49, pendant 20 s"
    )
    assert (
        run("Quelle est la dernière alerte ?", none).reply
        == "Aucune alerte dans les 24 dernières heures."
    )
    assert run("quelle est la capitale de l'Australie ?", none).reply == pipeline.UNKNOWN_QUESTION


def test_the_model_only_classifies_an_unusual_question() -> None:
    outputs = {
        "router": {"intent": "other"},
        "questions": {"kind": "openings", "sensor_names": ["Entrée porte"]},
    }
    result = run("et l'entrée, ça a bougé ?", outputs)
    assert result.models == {"questions": "test:questions"}
    assert result.reply.startswith("1 ouverture(s) dans les 24 dernières heures")


def test_measure_questions_are_answered_from_the_data() -> None:
    ctx = CTX.model_copy(update={"sensors": [*SENSORS, FRIDGE]})
    none: dict[str, dict] = {}  # aucun modèle ne doit être consulté
    for text in ("Quelle est la température du frigo ?", "Le réfrigérateur est-il froid ?"):
        result = run(text, none, ctx)
        assert (
            result.reply == "Réfrigérateur : 4,9 °C (relevé il y a 12 min)." and not result.models
        )
    assert run("Quelle température fait-il dehors ?", none, ctx).reply == "Dehors : 4 °C."
    assert run("Quelles températures dans la maison ?", none, ctx).reply.startswith("Réfrigérateur")
    # Une mesure n'est pas « ouverte » : elle n'apparaît pas dans ce qui est ouvert.
    assert run("Qu'est-ce qui est ouvert ?", none, ctx).reply == (
        "Ouvert en ce moment :\n• Chambre 1 fenêtre : ouverte depuis 2 h 00"
    )
    context_text = render_context(ctx)
    assert "- Réfrigérateur (mesure) : 4,9 °C (relevé il y a 12 min) — Sonde du réfrigérateur" in (
        context_text
    )
