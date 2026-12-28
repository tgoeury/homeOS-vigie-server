/** Mise en forme des durées et des dates, en français. */

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const minutes = Math.floor(s / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ${String(minutes % 60).padStart(2, "0")}`;
  return `${Math.floor(hours / 24)} j ${hours % 24} h`;
}

const clock = new Intl.DateTimeFormat("fr-FR", { hour: "2-digit", minute: "2-digit" });
const dayClock = new Intl.DateTimeFormat("fr-FR", {
  weekday: "short",
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
});

export function formatWhen(ts: number, now = Date.now() / 1000): string {
  const date = new Date(ts * 1000);
  const sameDay = new Date(now * 1000).toDateString() === date.toDateString();
  return sameDay ? clock.format(date) : dayClock.format(date);
}

export function formatAgo(ts: number | null | undefined, now = Date.now() / 1000): string {
  if (ts == null) return "jamais";
  const delta = now - ts;
  if (delta < 45) return "à l'instant";
  return `il y a ${formatDuration(delta)}`;
}

export function percent(value: number, digits = 0): string {
  return `${(value * 100).toFixed(digits).replace(".", ",")} %`;
}

export function number(value: number, digits = 0): string {
  return value.toLocaleString("fr-FR", { maximumFractionDigits: digits });
}

export const KIND_LABELS: Record<string, string> = {
  door_exterior: "Porte extérieure",
  door_interior: "Porte intérieure",
  window: "Fenêtre",
  motion: "Mouvement",
  other: "Autre",
};

export const DAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"];

/** Source en direct, sans historique (à l'inverse d'une base interrogée). */
export function isLiveSource(source: { type: string } | undefined): boolean {
  return source?.type === "mqtt_z2m" || source?.type === "mqtt_topics";
}

/** Nom d'un capteur dans les règles : « Pièce-Nom » (le nom seul quand la pièce est vide). */
export function sensorLabel(sensor: { name: string; room?: string | null }): string {
  const room = sensor.room?.trim();
  return room ? `${room}-${sensor.name.trim()}` : sensor.name.trim();
}

/** Capteurs triés selon leur libellé « Pièce-Nom ». */
export function bySensorLabel<T extends { name: string; room?: string | null }>(sensors: T[]): T[] {
  return [...sensors].sort((a, b) => sensorLabel(a).localeCompare(sensorLabel(b), "fr"));
}
