import { Palette } from "lucide-react";
import { useState } from "react";
import { chooseTheme, chosenTheme, THEMES } from "../lib/theme";

export function ThemeToggle() {
  const [theme, setTheme] = useState(chosenTheme);
  return (
    <label className="flex items-center gap-2 px-3 py-2 text-sm text-ink-2">
      <Palette className="size-4 shrink-0" aria-hidden />
      <span className="sr-only">Thème</span>
      <select
        value={theme}
        onChange={(event) => {
          setTheme(event.target.value);
          chooseTheme(event.target.value);
        }}
        className="min-w-0 flex-1 rounded-lg border border-line bg-surface px-2 py-1 text-ink"
      >
        {THEMES.map(({ id, label }) => (
          <option key={id} value={id}>
            {label}
          </option>
        ))}
      </select>
    </label>
  );
}
