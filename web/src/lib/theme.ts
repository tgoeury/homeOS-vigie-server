// Thème de la page : choix de ce navigateur, sinon celui du profil homeOS, sinon le système.
// Les thèmes de la charte viennent de src/homeos/ (copie posée par homeos_theme/sync.py).

export const THEMES = [
  { id: "", label: "Automatique" },
  { id: "light", label: "Clair" },
  { id: "dark", label: "Sombre" },
  { id: "homeos", label: "homeOS" },
  { id: "flambee", label: "Flambée" },
  { id: "maroquin", label: "Maroquin" },
  { id: "quinquet", label: "Quinquet" },
  { id: "alcove", label: "Alcôve (Noël)" },
  { id: "soupente", label: "Soupente" },
] as const;

const KEY = "vigie.theme";
const known = (id: unknown): id is string => typeof id === "string" && id !== "" && THEMES.some((t) => t.id === id);

/** Valeur de prefs.global.theme (portail) → data-theme de Vigie ; null si absente ou inconnue. */
export function fromProfileTheme(theme: unknown): string | null {
  const id = theme === "clair" ? "light" : theme === "sombre" ? "dark" : theme;
  return known(id) ? id : null;
}

export function chosenTheme(): string {
  try {
    const stored = localStorage.getItem(KEY);
    return known(stored) ? stored : "";
  } catch {
    return "";
  }
}

function show(id: string | null) {
  if (id) document.documentElement.dataset.theme = id;
  else delete document.documentElement.dataset.theme;
}

export function chooseTheme(id: string) {
  try {
    if (id) localStorage.setItem(KEY, id);
    else localStorage.removeItem(KEY);
  } catch {
    /* thème non mémorisé */
  }
  show(id || profileTheme);
}

let profileTheme: string | null = null;

type Profile = { prefs?: { global?: { theme?: unknown } } } | null;

/** À appeler une fois au démarrage : suit le sélecteur de profil du portail. */
export function followProfile() {
  const read = (profile: Profile | undefined) => {
    profileTheme = fromProfileTheme(profile?.prefs?.global?.theme);
    if (!chosenTheme()) show(profileTheme);
  };
  document.addEventListener("homeos:profile", (event) => read((event as CustomEvent<Profile>).detail));
  read((window as { homeos?: { profile?: Profile } }).homeos?.profile);
}
