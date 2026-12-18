import { describe, expect, it } from "vitest";
import { formatAgo, formatDuration, percent, sensorLabel } from "./format";

describe("formatDuration", () => {
  it("suit les mêmes paliers que les messages d'alerte du serveur", () => {
    expect(formatDuration(45)).toBe("45 s");
    expect(formatDuration(1800)).toBe("30 min");
    expect(formatDuration(6 * 3600 + 12 * 60)).toBe("6 h 12");
    expect(formatDuration(90000)).toBe("1 j 1 h");
  });
});

describe("formatAgo", () => {
  it("gère l'absence de donnée et l'instant présent", () => {
    expect(formatAgo(null)).toBe("jamais");
    expect(formatAgo(1000, 1010)).toBe("à l'instant");
    expect(formatAgo(1000, 1000 + 7200)).toBe("il y a 2 h 00");
  });
});

describe("percent", () => {
  it("utilise la virgule décimale", () => {
    expect(percent(0.123, 1)).toBe("12,3 %");
  });
});

describe("sensorLabel", () => {
  it("nomme un capteur « Pièce-Nom »", () => {
    expect(sensorLabel({ name: "Température", room: "Frigo" })).toBe("Frigo-Température");
    expect(sensorLabel({ name: "Fenêtre 2 ", room: " Chambre parentale" })).toBe("Chambre parentale-Fenêtre 2");
  });

  it("garde le nom seul sans pièce", () => {
    expect(sensorLabel({ name: "Porte", room: "" })).toBe("Porte");
  });
});
