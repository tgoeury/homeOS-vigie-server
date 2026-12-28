import { describe, expect, it } from "vitest";
import type { Condition } from "../api/client";
import { fromApi, hasSensor, toApi } from "./RuleEditor";

const A: Condition = { op: "state", sensor_ids: [1], state: 1, quantifier: "any", for_s: null };
const B: Condition = { op: "state", sensor_ids: [2], state: 0, quantifier: "all", for_s: 600 };
const COLD: Condition = { op: "outdoor_temp", cmp: "below", value: 12 };

describe("condition « aucun message depuis »", () => {
  const silence = (sensor_ids: number[]): Condition => ({ op: "silence", sensor_ids, for_s: 93_600 });

  it("suffit à faire une règle, dès qu'un capteur est choisi", () => {
    expect(hasSensor(fromApi(silence([3])))).toBe(true);
    expect(hasSensor(fromApi(silence([])))).toBe(false);
    expect(toApi(fromApi(silence([3])))).toEqual(silence([3]));
  });
});

describe("arbre de l'éditeur ↔ condition de l'API", () => {
  it("garde une condition composée à l'identique, NON compris", () => {
    const cond: Condition = {
      op: "all",
      items: [{ op: "any", items: [A, B] }, { op: "not", item: { op: "all", items: [A, COLD] } }, { op: "not", item: B }],
    };
    expect(toApi(fromApi(cond))).toEqual(cond);
  });

  it("un double NON s'annule, un groupe d'un seul élément se simplifie", () => {
    expect(toApi(fromApi({ op: "not", item: { op: "not", item: A } }))).toEqual(A);
    expect(toApi(fromApi({ op: "all", items: [COLD] }))).toEqual(COLD);
  });
});
