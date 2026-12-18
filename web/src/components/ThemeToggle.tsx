import { Moon, Sun } from "lucide-react";
import { useState } from "react";

export function ThemeToggle() {
  const [dark, setDark] = useState(
    () =>
      document.documentElement.dataset.theme === "dark" ||
      (!document.documentElement.dataset.theme && window.matchMedia("(prefers-color-scheme: dark)").matches),
  );
  function toggle() {
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("vigie.theme", next);
    } catch {
      /* thème non mémorisé */
    }
    setDark(!dark);
  }
  return (
    <button type="button" onClick={toggle} className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm text-ink-2 hover:bg-raised">
      {dark ? <Sun className="size-4" aria-hidden /> : <Moon className="size-4" aria-hidden />}
      <span>{dark ? "Thème clair" : "Thème sombre"}</span>
    </button>
  );
}
