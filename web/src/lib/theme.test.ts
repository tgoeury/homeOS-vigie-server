/// <reference types="vite/client" />
import { describe, expect, it } from "vitest";
import page from "../index.css?raw";
import charte from "../homeos/homeos-themes.css?raw";
import { fromProfileTheme, THEMES } from "./theme";

describe("thèmes", () => {
  it("traduit le thème du profil homeOS", () => {
    expect(fromProfileTheme("clair")).toBe("light");
    expect(fromProfileTheme("sombre")).toBe("dark");
    expect(fromProfileTheme("alcove")).toBe("alcove");
    expect(fromProfileTheme("inconnu")).toBeNull();
    expect(fromProfileTheme(undefined)).toBeNull();
  });

  it("ne propose que des thèmes définis par la charte et habillés par index.css", () => {
    for (const { id } of THEMES.slice(4)) expect(charte).toContain(`[data-theme="${id}"]`);
    for (const { id } of THEMES.slice(3)) expect(page).toContain(`[data-theme="${id}"]`);
  });
});
