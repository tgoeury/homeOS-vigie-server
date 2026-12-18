import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useSensors } from "../api/hooks";
import { Button, Card, Empty, Notice, PageHeader, Query, SectionTitle, Select, StatTile } from "../components/ui";
import { DAYS, formatAgo, formatDuration, number, percent } from "../lib/format";

/** Paliers de la carte de chaleur : part du temps à l'état actif. Bornes hautes exclues. */
const BINS = [0.005, 0.02, 0.05, 0.1, 0.2, 0.4, 0.7];
const BIN_LABELS = ["< 0,5 %", "0,5–2 %", "2–5 %", "5–10 %", "10–20 %", "20–40 %", "40–70 %", "≥ 70 %"];

function bin(value: number): number {
  const index = BINS.findIndex((bound) => value < bound);
  return index === -1 ? BINS.length : index;
}

function Heatmap({ data, name }: { data: number[][]; name: string }) {
  const [hover, setHover] = useState<{ day: number; hour: number } | null>(null);
  const value = hover ? (data[hover.day]?.[hover.hour] ?? 0) : null;
  return (
    <figure>
      <div className="overflow-x-auto">
        <div className="min-w-[560px]">
          <div
            className="grid gap-0.5"
            style={{ gridTemplateColumns: "5.5rem repeat(24, minmax(0, 1fr))" }}
            onMouseLeave={() => setHover(null)}
          >
            {data.map((row, day) => (
              <div key={day} className="contents">
                <div className="flex items-center pr-2 text-xs text-ink-2">{DAYS[day]}</div>
                {row.map((cell, hour) => (
                  <div
                    key={hour}
                    role="img"
                    tabIndex={0}
                    aria-label={`${DAYS[day]} ${hour} h : ${percent(cell, 1)}`}
                    onMouseEnter={() => setHover({ day, hour })}
                    onFocus={() => setHover({ day, hour })}
                    onBlur={() => setHover(null)}
                    className="h-7 rounded-[3px] outline-offset-0"
                    style={{
                      background: `var(--heat-${bin(cell)})`,
                      boxShadow: hover?.day === day && hover.hour === hour ? "0 0 0 2px var(--ink)" : undefined,
                    }}
                  />
                ))}
              </div>
            ))}
            <div />
            {Array.from({ length: 24 }, (_, hour) => (
              <div key={hour} className="pt-1 text-center text-[10px] tabular-nums text-muted">
                {hour % 3 === 0 ? `${hour} h` : ""}
              </div>
            ))}
          </div>
        </div>
      </div>
      <figcaption className="mt-3 flex flex-wrap items-center justify-between gap-3">
        <p className="min-h-5 text-sm text-ink-2" aria-live="polite">
          {hover && value != null
            ? `${DAYS[hover.day]}, ${hover.hour} h – ${hover.hour + 1} h : ${name} ouvert ${percent(value, 1)} du temps`
            : "Survolez une case pour lire la valeur."}
        </p>
        <div className="flex items-center gap-1 text-[10px] text-muted">
          {BIN_LABELS.map((label, index) => (
            <span key={label} className="flex flex-col items-center gap-1">
              <span className="h-3 w-9 rounded-[2px]" style={{ background: `var(--heat-${index})` }} />
              {label}
            </span>
          ))}
        </div>
      </figcaption>
      <details className="mt-3 text-sm">
        <summary className="cursor-pointer text-ink-2">Voir les valeurs en tableau</summary>
        <div className="mt-2 overflow-x-auto">
          <table className="text-xs tabular-nums">
            <thead>
              <tr>
                <th className="pr-2 text-left font-medium">Jour</th>
                {Array.from({ length: 24 }, (_, h) => (
                  <th key={h} className="px-1 text-right font-medium text-muted">
                    {h} h
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.map((row, day) => (
                <tr key={day}>
                  <th className="pr-2 text-left font-normal">{DAYS[day]}</th>
                  {row.map((cell, h) => (
                    <td key={h} className="px-1 text-right">
                      {Math.round(cell * 100)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}

function Habits() {
  const sensors = useSensors();
  const [picked, setPicked] = useState<number | null>(null);
  const list = (sensors.data ?? []).filter((s) => s.episode_count > 0);
  const sensorId = picked ?? list[0]?.id ?? null;
  const habit = useQuery({
    queryKey: ["habit", sensorId],
    enabled: sensorId !== null,
    queryFn: () => unwrap(api.GET("/api/v1/models/habits/{sensor_id}", { params: { path: { sensor_id: sensorId! } } })),
  });
  const sensor = list.find((s) => s.id === sensorId);

  if (sensors.data && list.length === 0) {
    return <Empty title="Pas encore d'habitudes">Elles apparaissent dès qu'un capteur a un historique.</Empty>;
  }
  return (
    <Card className="p-4">
      <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h3 className="font-medium">Part du temps à l'état ouvert, par heure de la semaine</h3>
          {habit.data && (
            <p className="text-sm text-ink-2">
              {number(habit.data.n_episodes)} épisodes
              {habit.data.typical_duration_s != null && ` · durée médiane ${formatDuration(habit.data.typical_duration_s)}`}
            </p>
          )}
        </div>
        <Select className="w-56" aria-label="Capteur" value={sensorId ?? ""} onChange={(e) => setPicked(Number(e.target.value))}>
          {list.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </Select>
      </div>
      <Query query={habit}>{(h) => <Heatmap data={h.heatmap} name={sensor?.name ?? "capteur"} />}</Query>
    </Card>
  );
}

export function Model() {
  const client = useQueryClient();
  const model = useQuery({ queryKey: keys.model, queryFn: () => unwrap(api.GET("/api/v1/models/current")) });
  const refit = useMutation({
    mutationFn: () => unwrap(api.POST("/api/v1/models/refit")),
    onSuccess: () => client.invalidateQueries(),
  });

  return (
    <>
      <PageHeader
        title="Modèle"
        lead="Palier 0 : le système compare chaque situation aux habitudes de chaque capteur. Les modèles entraînés sur vos classifications viendront s'y ajouter avec le lab."
        actions={
          <Button busy={refit.isPending} onClick={() => refit.mutate()}>
            <RefreshCw className="size-4" aria-hidden /> Recalculer
          </Button>
        }
      />
      {refit.error && <Notice tone="error">{refit.error.message}</Notice>}
      <Query query={model}>
        {(m) => {
          const labels = m.labels_normal + m.labels_abnormal;
          return (
            <div className="space-y-8">
              <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                <StatTile label="Historique appris" value={`${number(m.span_days)} jours`} hint={`${number(m.n_episodes)} épisodes`} />
                <StatTile
                  label="Alertes attendues"
                  value={`${number(m.replay_alerts_per_day, 1)} par jour`}
                  hint={`Rejeu des 30 derniers jours · budget ${number(m.budget_per_day)} par jour`}
                />
                <StatTile
                  label="Classifications"
                  value={number(labels)}
                  hint={labels ? `${m.labels_abnormal} anormales · ${m.labels_normal} normales` : "Aucune pour l'instant"}
                />
                <StatTile
                  label="Alertes fondées"
                  value={m.alert_precision != null ? percent(m.alert_precision) : "—"}
                  hint={m.alerts_answered ? `Sur ${m.alerts_answered} alertes classées` : "Se mesure dès la première alerte classée"}
                />
              </div>
              <div>
                <SectionTitle>Habitudes apprises</SectionTitle>
                <Habits />
              </div>
              <p className="text-xs text-muted">
                Modèle {m.version} · schéma de features v{m.schema_version} ({m.schema_hash}) · seuil d'alerte à{" "}
                {percent(m.threshold)} · recalculé {formatAgo(m.fitted_at)}
              </p>
            </div>
          );
        }}
      </Query>
    </>
  );
}
