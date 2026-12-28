import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { api, unwrap } from "../api/client";
import type {
  Condition,
  MeasureCondition,
  OutdoorTempCondition,
  RainCondition,
  Rule,
  RuleSpec,
  Sensor,
  SilenceCondition,
  StateCondition,
  TimeCondition,
} from "../api/client";
import { bySensorLabel, sensorLabel } from "../lib/format";
import { Button, Card, Field, Input, Notice, Select } from "./ui";

/*
 * Éditeur de règles composées. L'arbre affiché est une version « éditable » de la condition
 * de l'API : chaque nœud porte un identifiant stable et un drapeau NON, au lieu d'un nœud
 * `not` séparé. `toApi` / `fromApi` font la conversion.
 */

type Leaf = StateCondition | MeasureCondition | SilenceCondition | OutdoorTempCondition | RainCondition | TimeCondition;
type Node = { id: string; negate: boolean } & ({ kind: "group"; op: "all" | "any"; items: Node[] } | { kind: "leaf"; cond: Leaf });
type GroupNode = Extract<Node, { kind: "group" }>;

const MAX_DEPTH = 4;
const DAY_LETTERS = ["L", "M", "M", "J", "V", "S", "D"];
const DAY_NAMES = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"];

let counter = 0;
const nextId = () => `n${++counter}`;

function leaf(cond: Leaf): Node {
  return { id: nextId(), negate: false, kind: "leaf", cond };
}

function group(op: "all" | "any", items: Node[]): GroupNode {
  return { id: nextId(), negate: false, kind: "group", op, items };
}

type LeafOp = Leaf["op"];
const NEW_LEAF: Record<Exclude<LeafOp, "measure">, () => Leaf> = {
  state: () => ({ op: "state", sensor_ids: [], state: 1, quantifier: "any", for_s: null }),
  silence: () => ({ op: "silence", sensor_ids: [], for_s: 26 * 3600 }),
  outdoor_temp: () => ({ op: "outdoor_temp", cmp: "below", value: 10 }),
  raining: () => ({ op: "raining", value: true }),
  time: () => ({ op: "time", start: "22:00", end: "06:00" }),
};

export function toApi(node: Node): Condition {
  let base: Condition;
  if (node.kind === "group") {
    const items = node.items.map(toApi);
    const [only] = items;
    base = items.length === 1 && only !== undefined && !node.negate ? only : { op: node.op, items };
  } else {
    base = node.cond;
  }
  return node.negate ? { op: "not", item: base } : base;
}

export function fromApi(cond: Condition): Node {
  if (cond.op === "not") {
    const inner = fromApi(cond.item);
    return { ...inner, negate: !inner.negate };
  }
  if (cond.op === "all" || cond.op === "any") {
    return group(cond.op, cond.items.map(fromApi));
  }
  return leaf({ ...cond } as Leaf);
}

function rootOf(cond: Condition | undefined): GroupNode {
  if (!cond) return group("all", [leaf(NEW_LEAF.state())]);
  const node = fromApi(cond);
  return node.kind === "group" && !node.negate ? node : group("all", [node]);
}

/** Chips de sélection de capteurs. */
export function SensorPicker({ sensors, value, onChange }: { sensors: Sensor[]; value: number[]; onChange: (ids: number[]) => void }) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {bySensorLabel(sensors).map((sensor) => {
        const on = value.includes(sensor.id);
        return (
          <button
            key={sensor.id}
            type="button"
            aria-pressed={on}
            onClick={() => onChange(on ? value.filter((id) => id !== sensor.id) : [...value, sensor.id])}
            className={`rounded-full border px-2.5 py-1 text-xs transition ${
              on ? "border-accent bg-accent-soft text-accent" : "border-line text-ink-2 hover:bg-raised"
            }`}
          >
            {sensorLabel(sensor)}
          </button>
        );
      })}
    </div>
  );
}

const isMeasure = (s: Sensor) => s.value_type === "numeric";
const hasState = (s: Sensor) => s.value_type === "binary";

function newMeasure(sensor: Sensor): MeasureCondition {
  return { op: "measure", sensor_id: sensor.id, cmp: "above", value: 8, high: null, for_s: 1800 };
}

function SilenceEditor({ cond, sensors, onChange }: { cond: SilenceCondition; sensors: Sensor[]; onChange: (c: Leaf) => void }) {
  const [unit, setUnit] = useState(cond.for_s % 3600 === 0 ? 3600 : 60);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Rien reçu depuis plus de">
          <Input
            type="number"
            min={1}
            value={String(cond.for_s / unit)}
            className="w-24"
            onChange={(e) => onChange({ ...cond, for_s: Math.round(Number(e.target.value) * unit) })}
          />
        </Field>
        <Field label="Unité">
          <Select
            value={unit}
            onChange={(e) => {
              const next = Number(e.target.value);
              onChange({ ...cond, for_s: (cond.for_s / unit) * next });
              setUnit(next);
            }}
            className="w-32"
          >
            <option value={60}>minutes</option>
            <option value={3600}>heures</option>
          </Select>
        </Field>
      </div>
      <SensorPicker sensors={sensors} value={cond.sensor_ids} onChange={(next) => onChange({ ...cond, sensor_ids: next })} />
      <p className="text-xs text-muted">
        Vraie dès qu'un des capteurs choisis se tait. Pour une tâche quotidienne, prévoyez une marge : 26 heures plutôt que 24.
      </p>
    </div>
  );
}

function LeafEditor({ cond, sensors, onChange }: { cond: Leaf; sensors: Sensor[]; onChange: (c: Leaf) => void }) {
  if (cond.op === "measure") {
    const measures = bySensorLabel(sensors.filter(isMeasure));
    const unit = measures.find((s) => s.id === cond.sensor_id)?.unit ?? "";
    const range = cond.cmp === "between" || cond.cmp === "outside";
    const minutes = cond.for_s ? String(Math.round(cond.for_s / 60)) : "";
    return (
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Mesure">
          <Select value={cond.sensor_id} onChange={(e) => onChange({ ...cond, sensor_id: Number(e.target.value) })} className="w-48">
            {measures.map((s) => (
              <option key={s.id} value={s.id}>
                {sensorLabel(s)}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="Est">
          <Select
            value={cond.cmp}
            onChange={(e) => {
              const cmp = e.target.value as MeasureCondition["cmp"];
              const needsHigh = cmp === "between" || cmp === "outside";
              onChange({ ...cond, cmp, high: needsHigh ? (cond.high ?? cond.value + 5) : null });
            }}
            className="w-44"
          >
            <option value="above">au-dessus de</option>
            <option value="below">en dessous de</option>
            <option value="between">entre</option>
            <option value="outside">hors de l'intervalle</option>
          </Select>
        </Field>
        <Field label={range ? `De (${unit})` : unit || "Valeur"}>
          <Input type="number" value={String(cond.value)} className="w-24" onChange={(e) => onChange({ ...cond, value: Number(e.target.value) })} />
        </Field>
        {range && (
          <Field label={`À (${unit})`}>
            <Input type="number" value={String(cond.high ?? "")} className="w-24" onChange={(e) => onChange({ ...cond, high: Number(e.target.value) })} />
          </Field>
        )}
        <Field label="Depuis plus de (min)" hint="Évite les fausses alertes : une porte ouverte fait monter la température quelques minutes.">
          <Input
            type="number"
            min={1}
            value={minutes}
            placeholder="optionnel"
            className="w-32"
            onChange={(e) => onChange({ ...cond, for_s: e.target.value ? Number(e.target.value) * 60 : null })}
          />
        </Field>
      </div>
    );
  }
  if (cond.op === "silence") return <SilenceEditor cond={cond} sensors={sensors} onChange={onChange} />;
  if (cond.op === "state") {
    const ids = cond.sensor_ids ?? [];
    const services = ids.length > 0 && ids.every((id) => sensors.find((s) => s.id === id)?.category === "service");
    const minutes = cond.for_s ? String(Math.round(cond.for_s / 60)) : "";
    return (
      <div className="space-y-3">
        <div className="flex flex-wrap items-end gap-3">
          {ids.length > 1 && (
            <Field label="Capteurs">
              <Select value={cond.quantifier} onChange={(e) => onChange({ ...cond, quantifier: e.target.value as "any" | "all" })} className="w-40">
                <option value="any">Au moins un</option>
                <option value="all">Tous</option>
              </Select>
            </Field>
          )}
          <Field label="État">
            <Select value={String(cond.state)} onChange={(e) => onChange({ ...cond, state: Number(e.target.value) as 0 | 1 })} className="w-48">
              <option value="1">{services ? "en erreur" : "ouvert ou actif"}</option>
              <option value="0">{services ? "en ordre" : "fermé ou inactif"}</option>
            </Select>
          </Field>
          <Field label="Depuis plus de (min)">
            <Input
              type="number"
              min={1}
              value={minutes}
              placeholder="optionnel"
              className="w-32"
              onChange={(e) => onChange({ ...cond, for_s: e.target.value ? Number(e.target.value) * 60 : null })}
            />
          </Field>
        </div>
        <SensorPicker sensors={sensors.filter(hasState)} value={ids} onChange={(next) => onChange({ ...cond, sensor_ids: next })} />
        <p className="text-xs text-muted">
          {ids.length === 0 ? "Aucun choisi : tous les capteurs surveillés." : `${ids.length} choisi${ids.length > 1 ? "s" : ""}.`}
          {sensors.some(isMeasure) && " Les sondes (température…) se choisissent avec le type « Mesure »."}
        </p>
      </div>
    );
  }
  if (cond.op === "outdoor_temp") {
    return (
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Température extérieure">
          <Select value={cond.cmp} onChange={(e) => onChange({ ...cond, cmp: e.target.value as "below" | "above" })} className="w-40">
            <option value="below">en dessous de</option>
            <option value="above">au-dessus de</option>
          </Select>
        </Field>
        <Field label="°C">
          <Input type="number" value={String(cond.value)} className="w-24" onChange={(e) => onChange({ ...cond, value: Number(e.target.value) })} />
        </Field>
        <p className="pb-2 text-xs text-muted">Sans météo connue, la condition n'est pas remplie.</p>
      </div>
    );
  }
  if (cond.op === "raining") {
    return (
      <Field label="Pluie">
        <Select value={String(cond.value ?? true)} onChange={(e) => onChange({ ...cond, value: e.target.value === "true" })} className="w-48">
          <option value="true">il pleut</option>
          <option value="false">il ne pleut pas</option>
        </Select>
      </Field>
    );
  }
  return (
    <div className="flex flex-wrap items-end gap-3">
      <Field label="Entre">
        <Input type="time" value={cond.start.slice(0, 5)} onChange={(e) => onChange({ ...cond, start: e.target.value })} />
      </Field>
      <Field label="Et" hint="La plage peut enjamber minuit.">
        <Input type="time" value={cond.end.slice(0, 5)} onChange={(e) => onChange({ ...cond, end: e.target.value })} />
      </Field>
    </div>
  );
}

/** Options des types de condition ; « Mesure » seulement s'il existe un capteur de mesure. */
function LeafOptions({ sensors }: { sensors: Sensor[] }) {
  return (
    <>
      <option value="state">Capteur (ouvert / fermé)</option>
      {sensors.some(isMeasure) && <option value="measure">Mesure (température…)</option>}
      <option value="silence">Aucun message depuis…</option>
      <option value="outdoor_temp">Température extérieure</option>
      <option value="raining">Pluie</option>
      <option value="time">Plage horaire</option>
    </>
  );
}

function newLeaf(op: LeafOp, sensors: Sensor[]): Leaf {
  const firstMeasure = bySensorLabel(sensors.filter(isMeasure))[0];
  return op === "measure" && firstMeasure ? newMeasure(firstMeasure) : NEW_LEAF[op === "measure" ? "state" : op]();
}

function AddMenu({ depth, sensors, onAdd }: { depth: number; sensors: Sensor[]; onAdd: (node: Node) => void }) {
  const [choice, setChoice] = useState<LeafOp | "group">("state");
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Select value={choice} onChange={(e) => setChoice(e.target.value as LeafOp | "group")} className="w-56" aria-label="Type de condition à ajouter">
        <LeafOptions sensors={sensors} />
        {depth < MAX_DEPTH && <option value="group">Groupe de conditions</option>}
      </Select>
      <Button size="sm" onClick={() => onAdd(choice === "group" ? group("any", [leaf(NEW_LEAF.state())]) : leaf(newLeaf(choice, sensors)))}>
        <Plus className="size-4" aria-hidden /> Ajouter
      </Button>
    </div>
  );
}

function NodeEditor({
  node,
  depth,
  sensors,
  onChange,
  onRemove,
}: {
  node: Node;
  depth: number;
  sensors: Sensor[];
  onChange: (node: Node) => void;
  onRemove?: () => void;
}) {
  const header = (
    <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-3">
        {node.kind === "leaf" && (
          <Select
            value={node.cond.op}
            onChange={(e) => onChange({ ...node, cond: newLeaf(e.target.value as LeafOp, sensors) })}
            className="w-56"
            aria-label="Type de condition"
          >
            <LeafOptions sensors={sensors} />
          </Select>
        )}
        {node.kind === "group" && (
          <Select
            value={node.op}
            onChange={(e) => onChange({ ...node, op: e.target.value as "all" | "any" })}
            className="w-64"
            aria-label="Combinaison du groupe"
          >
            <option value="all">Toutes ces conditions (ET)</option>
            <option value="any">Au moins une de ces conditions (OU)</option>
          </Select>
        )}
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="size-4 accent-[var(--accent)]" checked={node.negate} onChange={(e) => onChange({ ...node, negate: e.target.checked })} />
          {node.kind === "group" ? "Inverser le groupe (NON)" : "Inverser (NON)"}
        </label>
      </div>
      {onRemove && (
        <Button size="sm" variant="ghost" aria-label="Retirer cette condition" onClick={onRemove}>
          <Trash2 className="size-4" aria-hidden />
        </Button>
      )}
    </div>
  );

  if (node.kind === "leaf") {
    return (
      <div className={`rounded-lg border p-3 ${node.negate ? "border-critical" : "border-line"}`}>
        {header}
        <LeafEditor cond={node.cond} sensors={sensors} onChange={(cond) => onChange({ ...node, cond })} />
      </div>
    );
  }
  return (
    <div className={`rounded-lg border p-3 ${depth > 0 ? "bg-raised" : ""} ${node.negate ? "border-critical" : "border-line"}`}>
      {header}
      <div className="space-y-3">
        {node.items.map((item) => (
          <NodeEditor
            key={item.id}
            node={item}
            depth={depth + 1}
            sensors={sensors}
            onChange={(next) => onChange({ ...node, items: node.items.map((n) => (n.id === item.id ? next : n)) })}
            onRemove={node.items.length > 1 ? () => onChange({ ...node, items: node.items.filter((n) => n.id !== item.id) }) : undefined}
          />
        ))}
        <AddMenu depth={depth + 1} sensors={sensors} onAdd={(added) => onChange({ ...node, items: [...node.items, added] })} />
      </div>
    </div>
  );
}

export function hasSensor(node: Node): boolean {
  if (node.kind === "group") return node.items.some(hasSensor);
  const { cond } = node;
  return cond.op === "state" || cond.op === "measure" || (cond.op === "silence" && cond.sensor_ids.length > 0);
}

export function RuleEditor({ sensors, rule, onDone }: { sensors: Sensor[]; rule?: Rule; onDone: () => void }) {
  const client = useQueryClient();
  const initial = rule?.definition;
  const [name, setName] = useState(rule?.name ?? "");
  const [root, setRoot] = useState<GroupNode>(() => rootOf(initial?.when as Condition | undefined));
  const [atTime, setAtTime] = useState(initial?.at ? initial.at.slice(0, 5) : "");
  const [days, setDays] = useState<number[]>(initial?.days ?? [0, 1, 2, 3, 4, 5, 6]);
  const [severity, setSeverity] = useState<"threat" | "reminder">(initial?.severity ?? "threat");
  const [once, setOnce] = useState(initial?.repeat === "once");
  const [preview, setPreview] = useState<{ text?: string; error?: string }>({});

  const definition: RuleSpec = {
    version: 2,
    when: toApi(root),
    at: atTime || null,
    days,
    severity,
    repeat: once ? "once" : "daily",
  };
  const valid = hasSensor(root) && days.length > 0;
  const key = JSON.stringify(definition);

  // Aperçu en français, demandé au serveur : c'est lui qui fait foi.
  useEffect(() => {
    if (!valid) {
      setPreview({ error: days.length ? "La règle doit porter sur au moins un capteur." : "Choisissez au moins un jour." });
      return;
    }
    const handle = setTimeout(() => {
      api
        .POST("/api/v1/rules/describe", { body: { name: name || "aperçu", enabled: true, definition } })
        .then(({ data }) => setPreview({ text: data?.message }))
        .catch((e: Error) => setPreview({ error: e.message }));
    }, 300);
    return () => clearTimeout(handle);
  }, [key, valid]);

  const save = useMutation({
    mutationFn: () => {
      const body = { name: name.trim() || preview.text?.slice(0, 160) || "Règle", enabled: rule?.enabled ?? true, definition };
      return rule
        ? unwrap(api.PUT("/api/v1/rules/{rule_id}", { params: { path: { rule_id: rule.id } }, body }))
        : unwrap(api.POST("/api/v1/rules", { body }));
    },
    onSuccess: async () => {
      await client.invalidateQueries();
      onDone();
    },
  });

  return (
    <Card className="space-y-5 p-4">
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Nom de la règle">
          <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Fermer la fenêtre du bureau" />
        </Field>
        <Field
          label="Gravité"
          hint={severity === "threat" ? "Relancée tant que personne n'en accuse réception (« vu »)." : "Un seul message ; rien n'est attendu."}
        >
          <Select value={severity} onChange={(e) => setSeverity(e.target.value as "threat" | "reminder")}>
            <option value="threat">Menace</option>
            <option value="reminder">Rappel</option>
          </Select>
        </Field>
        <Field label="Déclenchement" hint={atTime ? "La condition est vérifiée une fois par jour, à cette heure." : "Dès que la condition devient vraie, puis pour chaque nouveau capteur en cause."}>
          <div className="flex items-center gap-2">
            <Select value={atTime ? "at" : "when"} onChange={(e) => setAtTime(e.target.value === "at" ? "21:00" : "")} className="w-56">
              <option value="when">Dès que c'est vrai</option>
              <option value="at">À une heure précise</option>
            </Select>
            {atTime && <Input type="time" value={atTime} onChange={(e) => setAtTime(e.target.value)} className="w-32" />}
          </div>
        </Field>
        <label className="flex items-center gap-2 self-end pb-2 text-sm">
          <input type="checkbox" className="size-4 accent-[var(--accent)]" checked={once} onChange={(e) => setOnce(e.target.checked)} />
          Une seule fois, puis désactiver la règle
        </label>
      </div>

      <div>
        <p className="mb-2 text-sm font-medium">Conditions</p>
        <NodeEditor node={root} depth={0} sensors={sensors} onChange={(next) => setRoot(next as GroupNode)} />
      </div>

      <div>
        <p className="mb-2 text-sm font-medium">Jours</p>
        <div className="flex gap-1.5">
          {DAY_LETTERS.map((letter, day) => {
            const on = days.includes(day);
            return (
              <button
                key={day}
                type="button"
                aria-pressed={on}
                aria-label={DAY_NAMES[day]}
                onClick={() => setDays(on ? days.filter((d) => d !== day) : [...days, day].sort())}
                className={`size-9 rounded-full border text-sm ${on ? "border-accent bg-accent-soft text-accent" : "border-line text-muted"}`}
              >
                {letter}
              </button>
            );
          })}
        </div>
      </div>

      <div className="rounded-lg bg-raised px-3 py-2 text-sm" aria-live="polite">
        {preview.text ? (
          <>
            <span className="text-muted">Prévenir </span>
            {preview.text}
          </>
        ) : (
          <span className="text-critical">{preview.error ?? "…"}</span>
        )}
      </div>

      {save.error && <Notice tone="error">{save.error.message}</Notice>}
      <div className="flex gap-2">
        <Button variant="primary" busy={save.isPending} disabled={!valid} onClick={() => save.mutate()}>
          {rule ? "Enregistrer" : "Créer la règle"}
        </Button>
        <Button variant="ghost" onClick={onDone}>
          Annuler
        </Button>
      </div>
    </Card>
  );
}
