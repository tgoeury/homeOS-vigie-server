import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import type { Source } from "../api/client";
import { isLiveSource, KIND_LABELS } from "../lib/format";
import { Button, Card, Field, Input, Notice, Select } from "./ui";

/*
 * Paramétrage manuel d'un capteur, quand la découverte ne le propose pas : sa source, sa clé,
 * sa nature (mesure ou 0/1) et, pour un capteur binaire, comment sa valeur devient 0 ou 1.
 */

const KEY_HINTS: Record<string, string> = {
  mqtt_z2m: "appareil/propriété, ex. TH10_frigo/temperature",
  mqtt_topics: "topic, ou topic::champ pour un message JSON, ex. homeos-events/file_transfer/backup-escarcelle::state",
  datasette: "nom de série de la table history, ex. sensor_frigo_temperature",
  sqlite_file: "nom de série de la table history, ex. sensor_frigo_temperature",
};

type Mapping = "default" | "values" | "threshold";
type Category = "opening" | "presence" | "security" | "light" | "environment" | "energy" | "service" | "other";
type Nature = "numeric" | "binary" | "message";

const CATEGORIES: Record<Nature, [Category, string][]> = {
  numeric: [
    ["environment", "Environnement (température, humidité…)"],
    ["energy", "Énergie (puissance, consommation)"],
    ["light", "Éclairage (luminosité)"],
    ["other", "Autre"],
  ],
  binary: [
    ["opening", "Ouverture (porte, fenêtre)"],
    ["presence", "Présence, mouvement"],
    ["security", "Sécurité (fumée, gaz, fuite, urgence)"],
    ["light", "Éclairage (lampe)"],
    ["energy", "Appareil (prise, interrupteur)"],
    ["service", "Service (sauvegarde, collecte…) : 1 = en erreur"],
    ["other", "Autre"],
  ],
  message: [["service", "Service"]],
};

function splitValues(text: string): string[] {
  return text
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean);
}

function SeriesInput({ source, value, onChange, id }: { source?: Source; value: string; onChange: (v: string) => void; id: string }) {
  // Pour une source à historique, la liste des séries aide à saisir la clé exacte.
  const series = useQuery({
    queryKey: ["series", source?.id],
    enabled: source !== undefined && !isLiveSource(source),
    queryFn: () => unwrap(api.GET("/api/v1/sources/{source_id}/series", { params: { path: { source_id: source!.id } } })),
    staleTime: 60_000,
  });
  return (
    <>
      <Input value={value} onChange={(e) => onChange(e.target.value)} list={id} placeholder={source ? KEY_HINTS[source.type] : ""} autoComplete="off" />
      <datalist id={id}>
        {(series.data ?? []).map((name) => (
          <option key={name} value={name} />
        ))}
      </datalist>
    </>
  );
}

export function ManualSensorForm({ sources, onDone }: { sources: Source[]; onDone: () => void }) {
  const client = useQueryClient();
  const [sourceId, setSourceId] = useState(sources[0]?.id ?? 0);
  const [key, setKey] = useState("");
  const [historyId, setHistoryId] = useState<number | "">("");
  const [historyKey, setHistoryKey] = useState("");
  const [name, setName] = useState("");
  const [room, setRoom] = useState("");
  const [description, setDescription] = useState("");
  const [nature, setNature] = useState<Nature>("numeric");
  const [category, setCategory] = useState<Category>("environment");
  const [unit, setUnit] = useState("°C");
  const [kind, setKind] = useState("other");
  const [role, setRole] = useState<"target" | "context">("target");
  const [mapping, setMapping] = useState<Mapping>("default");
  const [trueValues, setTrueValues] = useState("");
  const [falseValues, setFalseValues] = useState("");
  const [threshold, setThreshold] = useState("");
  const [above, setAbove] = useState(true);
  const [invert, setInvert] = useState(false);

  const source = sources.find((s) => s.id === sourceId);
  const historySources = sources.filter((s) => !isLiveSource(s) && s.id !== sourceId);
  const history = historySources.find((s) => s.id === historyId);
  const hasHistory = !isLiveSource(source) || (history !== undefined && historyKey.trim() !== "");

  const save = useMutation({
    mutationFn: async () => {
      const valueMap =
        nature === "binary" && mapping === "values"
          ? { true_values: splitValues(trueValues), false_values: splitValues(falseValues), threshold: null, above: true }
          : nature === "binary" && mapping === "threshold"
            ? { true_values: [], false_values: [], threshold: Number(threshold), above }
            : null;
      const sensor = await unwrap(
        api.POST("/api/v1/sensors", {
          body: {
            source_id: sourceId,
            external_key: key.trim(),
            name: name.trim(),
            room: room.trim(),
            description: description.trim(),
            value_type: nature,
            category,
            unit: nature === "numeric" ? unit.trim() : "",
            kind: (nature === "binary" ? kind : "other") as never,
            role: nature === "binary" ? role : "target",
            invert: nature === "binary" && invert,
            debounce_s: nature === "binary" && category !== "service" ? 2 : 0,
            enabled: true,
            value_map: valueMap,
            backfill_source_id: history && historyKey.trim() ? history.id : null,
            backfill_key: history && historyKey.trim() ? historyKey.trim() : null,
          },
        }),
      );
      if (!hasHistory) return null;
      return unwrap(api.POST("/api/v1/sensors/{sensor_id}/backfill", { params: { path: { sensor_id: sensor.id } } }));
    },
    onSuccess: async () => {
      await client.invalidateQueries();
    },
  });

  const ready =
    sourceId > 0 &&
    key.trim() !== "" &&
    name.trim() !== "" &&
    (nature !== "binary" || mapping !== "threshold" || threshold.trim() !== "") &&
    (nature !== "binary" || mapping !== "values" || splitValues(trueValues).length > 0);

  return (
    <Card className="space-y-5 p-4">
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Source">
          <Select value={sourceId} onChange={(e) => {
              const next = Number(e.target.value);
              setSourceId(next);
              if (nature === "message" && sources.find((s) => s.id === next)?.type !== "mqtt_topics") {
                setNature("numeric");
                setCategory("environment");
              }
            }}>
            {sources.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="Clé dans la source" hint={source ? KEY_HINTS[source.type] : undefined}>
          <SeriesInput source={source} value={key} onChange={setKey} id="manual-key" />
        </Field>
        {isLiveSource(source) && nature !== "message" && historySources.length > 0 && (
          <>
            <Field label="Historique depuis (facultatif)" hint="Une source à historique, pour importer le passé et rattraper un arrêt du service.">
              <Select value={historyId} onChange={(e) => setHistoryId(e.target.value ? Number(e.target.value) : "")}>
                <option value="">Aucun historique</option>
                {historySources.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </Select>
            </Field>
            {history && (
              <Field label="Série d'historique">
                <SeriesInput source={history} value={historyKey} onChange={setHistoryKey} id="manual-history-key" />
              </Field>
            )}
          </>
        )}
        <Field label="Nom">
          <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Réfrigérateur" />
        </Field>
        <Field label="Pièce">
          <Input value={room} onChange={(e) => setRoom(e.target.value)} placeholder="Cuisine" />
        </Field>
        <Field label="Nature">
          <Select
            value={nature}
            onChange={(e) => {
              const next = e.target.value as Nature;
              setNature(next);
              setCategory(CATEGORIES[next][0]![0]);
            }}
          >
            <option value="numeric">Mesure (température, humidité…) : pour les règles</option>
            <option value="binary">Binaire (0 / 1) : règles et modèle</option>
            {source?.type === "mqtt_topics" && <option value="message">Message : seule son arrivée compte</option>}
          </Select>
        </Field>
        <Field
          label="Catégorie"
          hint={category === "security" ? "Alerte systématique : une règle de menace est créée avec le capteur, hors modèle et hors modes." : category === "service" ? "Pour les règles seulement : hors modèle et hors modes." : undefined}
        >
          <Select value={category} onChange={(e) => setCategory(e.target.value as Category)}>
            {CATEGORIES[nature].map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </Select>
        </Field>
        {nature === "numeric" ? (
          <Field label="Unité">
            <Input value={unit} onChange={(e) => setUnit(e.target.value)} placeholder="°C" className="w-32" />
          </Field>
        ) : nature === "message" ? null : (
          <>
            <Field label="Type">
              <Select value={kind} onChange={(e) => setKind(e.target.value)}>
                {Object.entries(KIND_LABELS).map(([k, label]) => (
                  <option key={k} value={k}>
                    {label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Rôle" hint="Un capteur de contexte (lumière, présence) éclaire les autres sans être surveillé lui-même.">
              <Select value={role} onChange={(e) => setRole(e.target.value as "target" | "context")}>
                <option value="target">Surveillé</option>
                <option value="context">Contexte</option>
              </Select>
            </Field>
            <Field label="Valeur → 0 / 1">
              <Select value={mapping} onChange={(e) => setMapping(e.target.value as Mapping)}>
                <option value="default">Interprétation par défaut (true/false, on/off, open/closed…)</option>
                <option value="values">Valeurs choisies</option>
                <option value="threshold">Seuil sur une mesure</option>
              </Select>
            </Field>
            {mapping === "values" && (
              <>
                <Field label="Valeurs qui valent 1" hint="Séparées par des virgules, ex. armed, triggered">
                  <Input value={trueValues} onChange={(e) => setTrueValues(e.target.value)} />
                </Field>
                <Field label="Valeurs qui valent 0" hint="Les autres valeurs sont ignorées.">
                  <Input value={falseValues} onChange={(e) => setFalseValues(e.target.value)} />
                </Field>
              </>
            )}
            {mapping === "threshold" && (
              <Field label="1 quand la valeur est">
                <div className="flex gap-2">
                  <Select value={above ? "above" : "below"} onChange={(e) => setAbove(e.target.value === "above")} className="w-40">
                    <option value="above">au-dessus de</option>
                    <option value="below">en dessous de</option>
                  </Select>
                  <Input type="number" value={threshold} onChange={(e) => setThreshold(e.target.value)} className="w-28" />
                </div>
              </Field>
            )}
            <label className="flex items-center gap-2 self-end pb-2 text-sm">
              <input type="checkbox" className="size-4 accent-[var(--accent)]" checked={invert} onChange={(e) => setInvert(e.target.checked)} />
              Inverser (1 devient 0)
            </label>
          </>
        )}
      </div>
      <Field label="Description" hint="Lue par l'assistant du chat : ce que surveille ce capteur, pourquoi il compte.">
        <Input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="Sonde dans le réfrigérateur ; au-dessus de 8 °C, la nourriture se gâte." />
      </Field>
      {save.error && <Notice tone="error">{save.error.message}</Notice>}
      {save.isSuccess && (
        <Notice>
          Capteur ajouté{save.data ? ` ; ${save.data.transitions.toLocaleString("fr-FR")} ${nature === "numeric" ? "relevés" : "transitions"} importés` : ""}.
        </Notice>
      )}
      <div className="flex gap-2">
        <Button variant="primary" busy={save.isPending} disabled={!ready || save.isSuccess} onClick={() => save.mutate()}>
          Ajouter{hasHistory ? " et importer l'historique" : ""}
        </Button>
        <Button variant="ghost" onClick={onDone}>
          {save.isSuccess ? "Fermer" : "Annuler"}
        </Button>
      </div>
    </Card>
  );
}
