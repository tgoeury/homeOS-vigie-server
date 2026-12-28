import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Plus, Radar, Trash2, XCircle } from "lucide-react";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import type { Discovered, Sensor, Source } from "../api/client";
import { keys, useSensors, useSources } from "../api/hooks";
import { ManualSensorForm } from "../components/ManualSensorForm";
import { Badge, Button, Card, Empty, Field, Input, Notice, PageHeader, Query, SectionTitle, Select, Switch } from "../components/ui";
import { formatAgo, isLiveSource, KIND_LABELS } from "../lib/format";

const SOURCE_TYPES = {
  datasette: {
    label: "Datasette (base homeOS)",
    hint: "Historique disponible. Interrogée toutes les 15 s.",
    fields: [
      { key: "base_url", label: "URL de la base", placeholder: "http://192.168.1.10:8001/cache" },
      { key: "token", label: "Jeton d'accès", placeholder: "laisser vide si public", secret: true },
    ],
  },
  mqtt_z2m: {
    label: "Zigbee2MQTT (MQTT)",
    hint: "Temps réel, sans historique : associez une source à historique pour l'import initial.",
    fields: [
      { key: "host", label: "Hôte du broker MQTT", placeholder: "192.168.1.10" },
      { key: "username", label: "Utilisateur", placeholder: "laisser vide si anonyme" },
      { key: "password", label: "Mot de passe", placeholder: "", secret: true },
    ],
  },
  mqtt_topics: {
    label: "MQTT, tous les messages",
    hint: "N'importe quel message du broker : résultats des services homeOS, autre appareil… Pour être prévenu d'une erreur ou d'un silence.",
    fields: [
      { key: "host", label: "Hôte du broker MQTT", placeholder: "192.168.1.10" },
      { key: "username", label: "Utilisateur", placeholder: "laisser vide si anonyme" },
      { key: "password", label: "Mot de passe", placeholder: "", secret: true },
      { key: "filter", label: "Topics proposés à la découverte", placeholder: "# (tous), ou homeos-events/#" },
    ],
  },
  sqlite_file: {
    label: "Fichier SQLite (schéma homeOS)",
    hint: "Fichier monté en lecture seule sur le même hôte.",
    fields: [{ key: "path", label: "Chemin du fichier", placeholder: "/data/cache.db" }],
  },
} as const;
type SourceType = keyof typeof SOURCE_TYPES;

function SourceForm({ onDone }: { onDone: () => void }) {
  const client = useQueryClient();
  const [type, setType] = useState<SourceType>("datasette");
  const [name, setName] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const body = () => ({
    name: name || SOURCE_TYPES[type].label,
    enabled: true,
    config: { type, ...Object.fromEntries(Object.entries(values).filter(([, v]) => v !== "")) },
  });
  const test = useMutation({ mutationFn: () => unwrap(api.POST("/api/v1/sources/test", { body: body() })) });
  const save = useMutation({
    mutationFn: () => unwrap(api.POST("/api/v1/sources", { body: body() })),
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: keys.sources });
      onDone();
    },
  });

  return (
    <Card className="space-y-4 p-4">
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Type de source" hint={SOURCE_TYPES[type].hint}>
          <Select
            value={type}
            onChange={(e) => {
              setType(e.target.value as SourceType);
              setValues({});
              test.reset();
            }}
          >
            {Object.entries(SOURCE_TYPES).map(([key, t]) => (
              <option key={key} value={key}>
                {t.label}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="Nom">
          <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={SOURCE_TYPES[type].label} />
        </Field>
        {SOURCE_TYPES[type].fields.map((field) => (
          <Field key={field.key} label={field.label}>
            <Input
              type={"secret" in field && field.secret ? "password" : "text"}
              autoComplete="off"
              value={values[field.key] ?? ""}
              placeholder={field.placeholder}
              onChange={(e) => setValues({ ...values, [field.key]: e.target.value })}
            />
          </Field>
        ))}
      </div>
      {test.data && (
        <Notice tone={test.data.ok ? "info" : "error"}>
          {test.data.message}
          {test.data.ok && test.data.details?.devices != null && ` — ${String(test.data.details.devices)} appareils`}
        </Notice>
      )}
      {(test.error || save.error) && <Notice tone="error">{(test.error ?? save.error)?.message}</Notice>}
      <div className="flex flex-wrap gap-2">
        <Button busy={test.isPending} onClick={() => test.mutate()}>
          Tester la connexion
        </Button>
        <Button variant="primary" busy={save.isPending} onClick={() => save.mutate()}>
          Enregistrer la source
        </Button>
        <Button variant="ghost" onClick={onDone}>
          Annuler
        </Button>
      </div>
    </Card>
  );
}

type Draft = { selected: boolean; name: string; room: string; kind: string; invert: boolean; history?: Discovered };

const CATEGORY_LABELS: Record<string, string> = {
  opening: "Ouverture",
  presence: "Présence",
  security: "Sécurité",
  light: "Éclairage",
  environment: "Environnement",
  energy: "Énergie",
  service: "Service",
  other: "Autre",
};
// Ordre d'affichage : la sécurité et les ouvertures d'abord.
const CATEGORY_ORDER = ["security", "opening", "presence", "light", "environment", "energy", "service", "other"];

function Discovery({ source, sources, onDone }: { source: Source; sources: Source[]; onDone: () => void }) {
  const client = useQueryClient();
  const found = useQuery({
    queryKey: ["discover", source.id],
    queryFn: () =>
      unwrap(api.GET("/api/v1/sources/{source_id}/discover", { params: { path: { source_id: source.id } } })),
    staleTime: 0,
  });
  // Pour une source temps réel, l'historique vient d'une source à historique : on apparie
  // les séries par le nom de l'appareil Zigbee.
  const historySource = source.type === "mqtt_z2m" ? sources.find((s) => !isLiveSource(s)) : undefined;
  const past = useQuery({
    queryKey: ["discover", historySource?.id],
    enabled: historySource !== undefined,
    queryFn: () =>
      unwrap(api.GET("/api/v1/sources/{source_id}/discover", { params: { path: { source_id: historySource!.id } } })),
  });
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [search, setSearch] = useState("");
  const [progress, setProgress] = useState<string | null>(null);

  const draft = (series: Discovered): Draft => {
    // Même appareil et même propriété : la température d'une sonde avec sa température.
    const match = past.data?.find(
      (p) => p.device_hint && p.device_hint === series.device_hint && p.prop === series.prop && !p.stale,
    );
    const base = match ?? series;
    return (
      drafts[series.key] ?? {
        // Mesures et messages du broker sont nombreux : on les choisit un à un.
        selected: !series.stale && series.sensor_id == null && series.value_type === "binary" && series.category !== "service",
        name: base.suggested_name,
        room: base.suggested_room,
        kind: base.suggested_kind,
        invert: series.suggested_invert,
        history: match,
      }
    );
  };
  const patch = (series: Discovered, change: Partial<Draft>) =>
    setDrafts({ ...drafts, [series.key]: { ...draft(series), ...change } });

  const add = useMutation({
    mutationFn: async (list: Discovered[]) => {
      let transitions = 0;
      for (const [index, series] of list.entries()) {
        const d = draft(series);
        setProgress(`${index + 1} / ${list.length} — ${d.name}`);
        const sensor = await unwrap(
          api.POST("/api/v1/sensors", {
            body: {
              source_id: source.id,
              external_key: series.key,
              name: d.name,
              room: d.room,
              kind: d.kind as Sensor["kind"] as never,
              role: series.suggested_role as "target" | "context",
              invert: d.invert,
              debounce_s: series.value_type === "binary" && series.category !== "service" ? 2 : 0,
              enabled: true,
              backfill_source_id: d.history ? historySource!.id : null,
              backfill_key: d.history?.key ?? null,
              value_type: series.value_type as "binary" | "numeric" | "message",
              value_map: series.suggested_value_map ?? null,
              unit: series.unit,
              category: series.category as never,
              description: "",
            },
          }),
        );
        if (d.history || series.has_history) {
          const result = await unwrap(
            api.POST("/api/v1/sensors/{sensor_id}/backfill", { params: { path: { sensor_id: sensor.id } } }),
          );
          transitions += result.transitions;
        }
      }
      return transitions;
    },
    onSettled: async () => {
      setProgress(null);
      await client.invalidateQueries();
    },
  });

  return (
    <Card className="p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <h3 className="font-medium">Capteurs proposés par « {source.name} »</h3>
        <Button variant="ghost" size="sm" onClick={onDone}>
          Fermer
        </Button>
      </div>
      <Query query={found}>
        {(list) => {
          const fresh = list.filter((s) => s.sensor_id == null);
          const chosen = fresh.filter((s) => draft(s).selected);
          if (list.length === 0) return <p className="text-sm text-muted">Aucun capteur reconnu dans cette source. Utilisez « Paramétrer à la main ».</p>;
          const needle = search.trim().toLowerCase();
          const shown = needle ? list.filter((s) => `${s.key} ${draft(s).name}`.toLowerCase().includes(needle)) : list;
          const ordered = [...shown].sort((a, b) => CATEGORY_ORDER.indexOf(a.category) - CATEGORY_ORDER.indexOf(b.category));
          return (
            <>
              {list.length > 12 && (
                <Input className="mb-3 max-w-sm" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Filtrer par nom ou topic" aria-label="Filtrer les capteurs proposés" />
              )}
              <div className="overflow-x-auto">
                <table className="w-full min-w-[760px] text-sm">
                  <thead className="text-left text-xs text-muted">
                    <tr>
                      <th className="w-8 py-2" />
                      <th>Nom</th>
                      <th>Pièce</th>
                      <th>Catégorie</th>
                      <th>Type</th>
                      <th title="Cocher si la valeur « vrai » signifie fermé (contact Zigbee)">1 = ouvert</th>
                      <th>Historique</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {ordered.map((series) => {
                      const d = draft(series);
                      const added = series.sensor_id != null;
                      return (
                        <tr key={series.key} className={added || series.stale ? "opacity-50" : ""}>
                          <td className="py-2">
                            <input
                              type="checkbox"
                              className="size-4 accent-[var(--accent)]"
                              aria-label={`Suivre ${d.name}`}
                              checked={d.selected && !added}
                              disabled={added}
                              onChange={(e) => patch(series, { selected: e.target.checked })}
                            />
                          </td>
                          <td className="pr-2">
                            <Input className="h-8" value={d.name} disabled={added} onChange={(e) => patch(series, { name: e.target.value })} />
                            <span className="text-xs text-muted">{series.label}</span>
                          </td>
                          <td className="pr-2 align-top">
                            <Input className="h-8" value={d.room} disabled={added} onChange={(e) => patch(series, { room: e.target.value })} />
                          </td>
                          <td className="pr-2 align-top text-xs">
                            <span className="flex h-8 items-center gap-1.5">
                              <Badge tone={series.category === "security" ? "critical" : "neutral"}>{CATEGORY_LABELS[series.category] ?? series.category}</Badge>
                            </span>
                            <span className="text-muted">{series.type_label}</span>
                          </td>
                          <td className="pr-2 align-top">
                            {series.value_type === "numeric" ? (
                              <span className="flex h-8 items-center text-xs text-ink-2">
                                Mesure{series.current_value != null ? ` · ${series.current_value.toLocaleString("fr-FR")} ${series.unit}` : ""}
                              </span>
                            ) : series.category === "opening" || series.category === "presence" ? (
                              <Select className="h-8" value={d.kind} disabled={added} onChange={(e) => patch(series, { kind: e.target.value })}>
                                {Object.entries(KIND_LABELS).map(([key, label]) => (
                                  <option key={key} value={key}>
                                    {label}
                                  </option>
                                ))}
                              </Select>
                            ) : (
                              <span className="flex h-8 items-center text-xs text-ink-2">{series.category === "security" ? "Alerte systématique" : series.value_type === "message" ? "Arrivée des messages" : series.category === "service" ? "Règles seulement" : "Contexte"}</span>
                            )}
                          </td>
                          <td className="align-top">
                            {series.category === "opening" && (
                              <label className="flex h-8 items-center gap-1.5 text-xs">
                                <input type="checkbox" className="size-4 accent-[var(--accent)]" checked={d.invert} disabled={added} onChange={(e) => patch(series, { invert: e.target.checked })} />
                                inversé
                              </label>
                            )}
                          </td>
                          <td className="align-top text-xs text-ink-2">
                            <span className="flex h-8 items-center">
                              {added
                                ? "déjà suivi"
                                : series.stale
                                  ? `périmé (${formatAgo(series.last_update)})`
                                  : d.history
                                    ? `depuis ${historySource?.name}`
                                    : series.has_history
                                      ? "disponible"
                                      : "aucun"}
                            </span>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              {add.error && <Notice tone="error">{add.error.message}</Notice>}
              {add.data !== undefined && !add.isPending && (
                <Notice>Capteurs ajoutés. {add.data.toLocaleString("fr-FR")} transitions et relevés importés de l'historique.</Notice>
              )}
              <div className="mt-4 flex flex-wrap items-center gap-3">
                <Button variant="primary" busy={add.isPending} disabled={chosen.length === 0} onClick={() => add.mutate(chosen)}>
                  Suivre {chosen.length} {chosen.length > 1 ? "capteurs" : "capteur"}{source.type !== "mqtt_topics" && " et importer l'historique"}
                </Button>
                {progress && <span className="text-sm text-muted">{progress}</span>}
              </div>
            </>
          );
        }}
      </Query>
    </Card>
  );
}

function SensorTable({ sensors, sources }: { sensors: Sensor[]; sources: Source[] }) {
  const client = useQueryClient();
  const refresh = () => client.invalidateQueries();
  const update = useMutation({
    mutationFn: ({ id, body }: { id: number; body: { enabled?: boolean; kind?: string; name?: string; room?: string } }) =>
      unwrap(api.PATCH("/api/v1/sensors/{sensor_id}", { params: { path: { sensor_id: id } }, body: body as never })),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: (id: number) => unwrap(api.DELETE("/api/v1/sensors/{sensor_id}", { params: { path: { sensor_id: id } } })),
    onSuccess: refresh,
  });
  const [confirm, setConfirm] = useState<number | null>(null);
  const sourceName = (id: number) => sources.find((s) => s.id === id)?.name ?? "?";

  return (
    <Card className="overflow-x-auto">
      <table className="w-full min-w-[760px] text-sm">
        <thead className="border-b border-line text-left text-xs text-muted">
          <tr>
            <th className="px-4 py-2">Capteur</th>
            <th>Type</th>
            <th>Source</th>
            <th className="text-right">Épisodes</th>
            <th className="px-4 text-right">Suivi</th>
            <th className="w-10" />
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {sensors.map((sensor) => (
            <tr key={sensor.id}>
              <td className="px-4 py-2">
                <div className="flex gap-2">
                  <Input
                    className="h-8 w-48 font-medium"
                    aria-label="Nom du capteur"
                    defaultValue={sensor.name}
                    onBlur={(e) => {
                      const name = e.target.value.trim();
                      if (name && name !== sensor.name) update.mutate({ id: sensor.id, body: { name } });
                    }}
                  />
                  <Input
                    className="h-8 w-32"
                    aria-label={`Pièce de ${sensor.name}`}
                    placeholder="Pièce"
                    defaultValue={sensor.room}
                    onBlur={(e) => {
                      const room = e.target.value.trim();
                      if (room !== sensor.room) update.mutate({ id: sensor.id, body: { room } });
                    }}
                  />
                </div>
                <span className="mt-1 block text-xs text-muted">
                  {sensor.state_label} · vu {formatAgo(sensor.last_seen_ts)}
                </span>
              </td>
              <td>
                {sensor.value_type === "numeric" ? (
                  <span className="text-ink-2">Mesure{sensor.unit ? ` (${sensor.unit})` : ""}</span>
                ) : sensor.value_type === "message" ? (
                  <span className="text-ink-2">Messages</span>
                ) : sensor.category !== "opening" && sensor.category !== "presence" ? (
                  <span className="text-ink-2">{CATEGORY_LABELS[sensor.category] ?? sensor.category}</span>
                ) : (
                  <Select
                    className="h-8 w-44"
                    value={sensor.kind}
                    aria-label={`Type de ${sensor.name}`}
                    onChange={(e) => update.mutate({ id: sensor.id, body: { kind: e.target.value } })}
                  >
                    {Object.entries(KIND_LABELS).map(([key, label]) => (
                      <option key={key} value={key}>
                        {label}
                      </option>
                    ))}
                  </Select>
                )}
              </td>
              <td className="text-ink-2">{sourceName(sensor.source_id)}</td>
              <td className="text-right tabular-nums">
                {sensor.value_type !== "binary" ? "—" : sensor.episode_count.toLocaleString("fr-FR")}
              </td>
              <td className="px-4">
                <div className="flex justify-end">
                  <Switch
                    checked={sensor.enabled}
                    label={`Suivre ${sensor.name}`}
                    onChange={(enabled) => update.mutate({ id: sensor.id, body: { enabled } })}
                  />
                </div>
              </td>
              <td className="pr-2">
                {confirm === sensor.id ? (
                  <Button size="sm" variant="danger" busy={remove.isPending} onClick={() => remove.mutate(sensor.id)}>
                    Supprimer
                  </Button>
                ) : (
                  <Button size="sm" variant="ghost" aria-label={`Supprimer ${sensor.name}`} onClick={() => setConfirm(sensor.id)}>
                    <Trash2 className="size-4" aria-hidden />
                  </Button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {(update.error || remove.error) && (
        <div className="p-3">
          <Notice tone="error">{(update.error ?? remove.error)?.message}</Notice>
        </div>
      )}
      {confirm !== null && (
        <p className="border-t border-line px-4 py-2 text-xs text-muted">
          Supprimer un capteur efface son historique, ses observations et ses labels dans Vigie. La source n'est pas touchée.
        </p>
      )}
    </Card>
  );
}

export function Setup() {
  const sources = useSources();
  const sensors = useSensors();
  const client = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [discovering, setDiscovering] = useState<number | null>(null);
  const [manual, setManual] = useState(false);
  const remove = useMutation({
    mutationFn: (id: number) => unwrap(api.DELETE("/api/v1/sources/{source_id}", { params: { path: { source_id: id } } })),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.sources }),
  });

  return (
    <>
      <PageHeader
        title="Sources et capteurs"
        lead="Connectez une source, choisissez les capteurs à suivre, puis importez leur historique. Les sources ne sont jamais modifiées."
      />
      <div className="space-y-8">
        <div>
          <SectionTitle
            aside={
              !adding && (
                <Button size="sm" onClick={() => setAdding(true)}>
                  <Plus className="size-4" aria-hidden /> Ajouter une source
                </Button>
              )
            }
          >
            1 · Sources
          </SectionTitle>
          {adding && <SourceForm onDone={() => setAdding(false)} />}
          <Query query={sources}>
            {(list) =>
              list.length === 0 && !adding ? (
                <Empty title="Aucune source">
                  Commencez par la base homeOS (Datasette) pour disposer de l'historique, puis ajoutez Zigbee2MQTT pour le temps réel.
                </Empty>
              ) : (
                <div className="mt-3 space-y-3">
                  {list.map((source) => (
                    <div key={source.id}>
                      <Card className="flex flex-wrap items-center justify-between gap-3 p-4">
                        <div className="min-w-0">
                          <p className="font-medium">{source.name}</p>
                          <p className="flex flex-wrap items-center gap-x-2 text-sm text-ink-2">
                            {source.status.ok === true && <CheckCircle2 className="size-4 text-good" aria-hidden />}
                            {source.status.ok === false && <XCircle className="size-4 text-critical" aria-hidden />}
                            <span>{source.status.ok === false ? `En panne : ${source.status.message}` : source.status.message}</span>
                            <span className="text-muted">
                              · {source.sensor_count} {source.sensor_count > 1 ? "capteurs" : "capteur"}
                            </span>
                          </p>
                        </div>
                        <div className="flex gap-2">
                          <Button size="sm" onClick={() => setDiscovering(source.id)}>
                            <Radar className="size-4" aria-hidden /> Découvrir les capteurs
                          </Button>
                          {source.sensor_count === 0 && (
                            <Button size="sm" variant="ghost" aria-label={`Supprimer ${source.name}`} busy={remove.isPending} onClick={() => remove.mutate(source.id)}>
                              <Trash2 className="size-4" aria-hidden />
                            </Button>
                          )}
                        </div>
                      </Card>
                      {discovering === source.id && (
                        <div className="mt-3">
                          <Discovery source={source} sources={list} onDone={() => setDiscovering(null)} />
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )
            }
          </Query>
        </div>

        <div>
          <SectionTitle
            aside={
              <span className="flex items-center gap-2">
                {sensors.data && <Badge>{sensors.data.length} suivis</Badge>}
                {!manual && (sources.data ?? []).length > 0 && (
                  <Button size="sm" onClick={() => setManual(true)}>
                    <Plus className="size-4" aria-hidden /> Paramétrer à la main
                  </Button>
                )}
              </span>
            }
          >
            2 · Capteurs suivis
          </SectionTitle>
          {manual && (
            <div className="mb-3">
              <ManualSensorForm sources={sources.data ?? []} onDone={() => setManual(false)} />
            </div>
          )}
          <Query query={sensors}>
            {(list) =>
              list.length === 0 ? (
                <Empty title="Aucun capteur suivi">Utilisez « Découvrir les capteurs » sur une source.</Empty>
              ) : (
                <SensorTable sensors={list} sources={sources.data ?? []} />
              )
            }
          </Query>
        </div>
      </div>
    </>
  );
}
