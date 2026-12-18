"""Évaluation d'un modèle sur des énoncés français : c'est elle qui choisit le modèle local.

Les intentions et les structures se notent par comparaison exacte. Les réponses libres
de l'agent Questions peuvent être notées par un modèle externe (`--judge`), jamais en
production : le juge ne sert qu'ici.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from importlib import resources
from typing import Any, Literal

from pydantic import BaseModel
from pydantic_ai import Agent
from vigie_core.rules import (
    MeasureCondition,
    OutdoorTempCondition,
    RuleSpec,
    StateCondition,
    TimeCondition,
    walk,
)

from vigie_agents.config import AgentSettings
from vigie_agents.models import build_model
from vigie_agents.pipeline import interpret, render_context
from vigie_agents.schemas import (
    AlertCtx,
    Context,
    EpisodeCtx,
    InterpretRequest,
    ProposeRule,
    SensorCtx,
)

NOW = 1794866400.0  # lundi 16 novembre 2026, 23 h à Paris


class JudgeOutput(BaseModel):
    verdict: Literal["correct", "incorrect"]
    reason: str


JUDGE = """Tu notes la réponse d'un assistant domotique. On te donne les données du logement, la
question et la réponse. Réponds « correct » si la réponse est fidèle aux données et répond à la
question, « incorrect » si elle contredit les données, en invente, ou n'y répond pas."""


def load_dataset() -> dict[str, Any]:
    text = resources.files("vigie_agents").joinpath("data/eval_fr.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def context(
    names: list[str], pending: bool, measures: list[dict[str, Any]] | None = None
) -> Context:
    """Logement fictif : la fenêtre de la chambre 1 est ouverte depuis 2 h, le reste est fermé.

    Les capteurs de mesure sont numérotés à la suite des capteurs binaires.
    """
    sensors = [
        SensorCtx(
            id=i + 1,
            name=name,
            kind="door_exterior" if "porte" in name.lower() else "window",
            state=1 if i == 0 else 0,
            state_since=NOW - (7200 if i == 0 else 3600 * (i + 1)),
        )
        for i, name in enumerate(names)
    ]
    sensors += [
        SensorCtx(
            id=len(names) + i + 1,
            name=m["name"],
            value_type="numeric",
            category="environment",
            unit=m["unit"],
            value=m["value"],
            value_ts=NOW - 600,
        )
        for i, m in enumerate(measures or [])
    ]
    alert = AlertCtx(
        id=7,
        sensor_name=names[0],
        ts=NOW - 120,
        reason="ml",
        status="sent",
        message=(
            f"{names[0]} : ouverte depuis 2 h 00. Il est 23 h 00, 4 °C dehors. Normal ou anormal ?"
        ),
    )
    return Context(
        now=NOW,
        sensors=sensors,
        episodes=[
            EpisodeCtx(sensor_name=names[0], start_ts=NOW - 7200),
            EpisodeCtx(sensor_name=names[4], start_ts=NOW - 5 * 3600, end_ts=NOW - 5 * 3600 + 25),
        ],
        alerts=[alert] if pending else [],
        pending_alert=alert if pending else None,
        outdoor_temp_c=4.0,
        raining=False,
    )


def summarize(spec: RuleSpec, names: list[str]) -> dict[str, Any]:
    """Résumé comparable d'une règle v2 : ce que le jeu d'évaluation sait attendre."""
    out: dict[str, Any] = {
        "at": spec.at.strftime("%H:%M") if spec.at else None,
        "severity": spec.severity,
    }
    for cond in walk(spec.when):
        if isinstance(cond, StateCondition):
            out["sensors"] = sorted(names[i - 1] for i in cond.sensor_ids)
            out["state"], out["quantifier"], out["for_s"] = cond.state, cond.quantifier, cond.for_s
        elif isinstance(cond, MeasureCondition):
            out["measure"] = {
                "sensor": names[cond.sensor_id - 1],
                "cmp": cond.cmp,
                "value": cond.value,
                "for_s": cond.for_s,
            }
        elif isinstance(cond, TimeCondition):
            out["window"] = [cond.start.strftime("%H:%M"), cond.end.strftime("%H:%M")]
        elif isinstance(cond, OutdoorTempCondition):
            out["outdoor"] = {"cmp": cond.cmp, "value": cond.value}
    return out


def rule_matches(action: ProposeRule, expected: dict[str, Any], names: list[str]) -> bool:
    """Chaque clé attendue doit correspondre ; les clés absentes ne sont pas vérifiées.

    `type` (format v1) reste accepté : il se traduit en heure, durée ou plage.
    """
    got = summarize(action.definition, names)
    legacy = expected.get("type")
    if legacy == "state_at_time" and got["at"] is None:
        return False
    if legacy == "state_for_duration" and got.get("for_s") != expected.get("duration_s"):
        return False
    if legacy == "state_during_window" and "window" not in got:
        return False
    if "start" in expected and got.get("window") != [expected["start"], expected["end"]]:
        return False
    if "sensors" in expected and got.get("sensors", []) != sorted(expected["sensors"]):
        return False
    for key in ("at", "severity", "state", "quantifier", "for_s", "measure", "outdoor"):
        if key in expected and got.get(key) != expected[key]:
            return False
    return True


async def run_eval(
    cfg: AgentSettings, model: str, judge: str | None, limit: int | None
) -> dict[str, Any]:
    data = load_dataset()
    names: list[str] = data["sensors"]
    measures: list[dict[str, Any]] = data.get("measures", [])
    every_name = names + [m["name"] for m in measures]
    cases: list[dict[str, Any]] = data["cases"][:limit]
    judge_agent: Agent[None, JudgeOutput] | None = None
    if judge:
        judge_agent = Agent(build_model(judge, cfg), output_type=JudgeOutput, instructions=JUDGE)

    scores: dict[str, list[bool]] = defaultdict(list)
    latencies: dict[str, list[float]] = defaultdict(list)
    failures: list[str] = []
    print(
        f"Modèle évalué : {model} — {len(cases)} énoncés" + (f" — juge : {judge}" if judge else "")
    )
    for case in cases:
        ctx = context(names, bool(case.get("pending")), measures)
        request = InterpretRequest(text=case["text"], context=ctx, default_model=model)
        started = time.perf_counter()
        try:
            response = await interpret(request, cfg)
        except Exception as exc:
            scores["intention"].append(False)
            failures.append(f"{case['text']!r} : erreur {type(exc).__name__}")
            continue
        latencies[case["intent"]].append(time.perf_counter() - started)

        intent_ok = response.intent == case["intent"]
        scores["intention"].append(intent_ok)
        if not intent_ok:
            failures.append(
                f"{case['text']!r} : intention {response.intent}, attendu {case['intent']}"
            )
            continue
        if "verdict" in case:
            ok = (
                response.action is not None
                and getattr(response.action, "value", None) == case["verdict"]
            )
            scores["réponse d'alerte"].append(ok)
            if not ok:
                failures.append(
                    f"{case['text']!r} : verdict {getattr(response.action, 'value', 'aucun')}"
                )
        if "rule" in case:
            ok = isinstance(response.action, ProposeRule) and rule_matches(
                response.action, case["rule"], every_name
            )
            scores["règle"].append(ok)
            if not ok:
                got = response.action.model_dump(mode="json") if response.action else response.reply
                failures.append(f"{case['text']!r} : règle {got}")
        if case["intent"] == "question" and judge_agent is not None:
            prompt = (
                f"{render_context(ctx)}\n\nQuestion : {case['text']}\nRéponse : {response.reply}"
            )
            verdict = (await judge_agent.run(prompt)).output
            scores["réponse libre (juge)"].append(verdict.verdict == "correct")
            if verdict.verdict != "correct":
                failures.append(f"{case['text']!r} : {response.reply!r} — {verdict.reason}")

    summary: dict[str, Any] = {"model": model, "scores": {}, "latency_s": {}}
    print("\nRésultats")
    for name, values in scores.items():
        summary["scores"][name] = {"ok": sum(values), "total": len(values)}
        print(f"  {name:<24} {sum(values):>2} / {len(values)}")
    print("Latence médiane par intention")
    for name, durations in sorted(latencies.items()):
        median = sorted(durations)[len(durations) // 2]
        summary["latency_s"][name] = round(median, 1)
        print(f"  {name:<24} {median:5.1f} s")
    if failures:
        print("Échecs")
        for line in failures:
            print("  -", line)
    summary["failures"] = failures
    return summary
