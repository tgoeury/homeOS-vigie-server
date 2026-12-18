import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import type { Mode, Rule, Sensor } from "../api/client";
import { useModes, useRules, useSensors, useToggleMode } from "../api/hooks";
import { RuleEditor, SensorPicker } from "../components/RuleEditor";
import { Badge, Button, Card, Empty, Field, Input, Notice, PageHeader, Query, SectionTitle, Select, Switch } from "../components/ui";
import { formatAgo, formatWhen } from "../lib/format";

function ModeCard({ mode, sensors }: { mode: Mode; sensors: Sensor[] }) {
  const client = useQueryClient();
  const toggle = useToggleMode();
  const [duration, setDuration] = useState("");
  const save = useMutation({
    mutationFn: (change: { scope_all: boolean; sensor_ids: number[] }) =>
      unwrap(
        api.PUT("/api/v1/modes/{mode_id}", {
          params: { path: { mode_id: mode.id } },
          body: { name: mode.name, type: mode.type as "armed" | "muted", ...change },
        }),
      ),
    onSuccess: () => client.invalidateQueries(),
  });
  const remove = useMutation({
    mutationFn: () => unwrap(api.DELETE("/api/v1/modes/{mode_id}", { params: { path: { mode_id: mode.id } } })),
    onSuccess: () => client.invalidateQueries(),
  });

  return (
    <Card className={`p-4 ${mode.active ? "border-accent" : ""}`}>
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="font-medium">{mode.name}</p>
          <p className="text-sm text-ink-2">
            {mode.type === "armed" ? "Toute ouverture du périmètre est signalée." : "Les alertes du périmètre sont suspendues."}
            {mode.active && mode.expires_at != null && ` Jusqu'à ${formatWhen(mode.expires_at)}.`}
          </p>
        </div>
        <Switch
          checked={mode.active}
          label={`Mode ${mode.name}`}
          disabled={toggle.isPending}
          onChange={(active) => toggle.mutate({ id: mode.id, active, durationS: duration ? Number(duration) * 3600 : null })}
        />
      </div>
      <div className="mt-4 grid gap-4 sm:grid-cols-[1fr_auto]">
        <div>
          <label className="mb-2 flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              className="size-4 accent-[var(--accent)]"
              checked={mode.scope_all}
              onChange={(e) => save.mutate({ scope_all: e.target.checked, sensor_ids: mode.sensor_ids })}
            />
            Tous les capteurs
          </label>
          {!mode.scope_all && (
            <SensorPicker sensors={sensors} value={mode.sensor_ids} onChange={(ids) => save.mutate({ scope_all: false, sensor_ids: ids })} />
          )}
        </div>
        {!mode.active && (
          <Field label="Durée">
            <Select value={duration} onChange={(e) => setDuration(e.target.value)} className="w-40">
              <option value="">Sans limite</option>
              <option value="2">2 heures</option>
              <option value="8">8 heures</option>
              <option value="24">24 heures</option>
              <option value="168">7 jours</option>
            </Select>
          </Field>
        )}
      </div>
      <div className="mt-3 flex justify-end">
        <Button size="sm" variant="ghost" busy={remove.isPending} onClick={() => remove.mutate()}>
          <Trash2 className="size-4" aria-hidden /> Supprimer
        </Button>
      </div>
    </Card>
  );
}

function RuleRow({ rule, sensors }: { rule: Rule; sensors: Sensor[] }) {
  const client = useQueryClient();
  const [editing, setEditing] = useState(false);
  const refresh = () => client.invalidateQueries();
  const update = useMutation({
    mutationFn: (enabled: boolean) =>
      unwrap(
        api.PUT("/api/v1/rules/{rule_id}", {
          params: { path: { rule_id: rule.id } },
          body: { name: rule.name, definition: rule.definition, enabled },
        }),
      ),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: () => unwrap(api.DELETE("/api/v1/rules/{rule_id}", { params: { path: { rule_id: rule.id } } })),
    onSuccess: refresh,
  });
  if (editing) {
    return (
      <li className="p-2">
        <RuleEditor sensors={sensors} rule={rule} onDone={() => setEditing(false)} />
      </li>
    );
  }
  const reminder = rule.definition.severity === "reminder";
  return (
    <li className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
      <div className="min-w-0">
        <p className="flex items-center gap-2 font-medium">
          {rule.name}
          <Badge tone={reminder ? "neutral" : "critical"}>{reminder ? "Rappel" : "Menace"}</Badge>
          {!rule.enabled && <Badge>Désactivée</Badge>}
        </p>
        <p className="text-sm text-ink-2">{rule.description.charAt(0).toUpperCase() + rule.description.slice(1)}</p>
        <p className="text-xs text-muted">Dernier déclenchement : {formatAgo(rule.last_fired_at)}</p>
      </div>
      <div className="flex items-center gap-2">
        <Switch checked={rule.enabled} label={`Activer ${rule.name}`} onChange={(v) => update.mutate(v)} />
        <Button size="sm" variant="ghost" aria-label={`Modifier ${rule.name}`} onClick={() => setEditing(true)}>
          <Pencil className="size-4" aria-hidden />
        </Button>
        <Button size="sm" variant="ghost" aria-label={`Supprimer ${rule.name}`} busy={remove.isPending} onClick={() => remove.mutate()}>
          <Trash2 className="size-4" aria-hidden />
        </Button>
      </div>
    </li>
  );
}

export function Rules() {
  const client = useQueryClient();
  const modes = useModes();
  const rules = useRules();
  const sensors = useSensors();
  const [adding, setAdding] = useState(false);
  const [modeName, setModeName] = useState("");
  const targets = (sensors.data ?? []).filter((s) => s.enabled && s.role !== "context");
  // Une règle peut nommer n'importe quel capteur actif, y compris un capteur de contexte.
  const ruleSensors = (sensors.data ?? []).filter((s) => s.enabled);
  const createMode = useMutation({
    mutationFn: () => unwrap(api.POST("/api/v1/modes", { body: { name: modeName.trim(), type: "armed", scope_all: true, sensor_ids: [] } })),
    onSuccess: async () => {
      setModeName("");
      await client.invalidateQueries();
    },
  });

  return (
    <>
      <PageHeader
        title="Règles et modes"
        lead="Les modes priment sur tout, puis les règles, puis le modèle. Règles et modes sont évalués sans IA : ils se déclenchent toujours de la même façon."
      />
      <div className="space-y-8">
        <div>
          <SectionTitle>Modes override</SectionTitle>
          <Query query={modes}>
            {(list) => (
              <div className="space-y-3">
                {list.length === 0 && <p className="text-sm text-muted">Aucun mode. Le mode « Absent » se crée aussi depuis le tableau de bord.</p>}
                {list.map((mode) => (
                  <ModeCard key={mode.id} mode={mode} sensors={targets} />
                ))}
                <div className="flex gap-2">
                  <Input value={modeName} onChange={(e) => setModeName(e.target.value)} placeholder="Nom d'un nouveau mode (ex. Nuit)" className="max-w-xs" />
                  <Button busy={createMode.isPending} disabled={!modeName.trim()} onClick={() => createMode.mutate()}>
                    <Plus className="size-4" aria-hidden /> Créer
                  </Button>
                </div>
                {createMode.error && <Notice tone="error">{createMode.error.message}</Notice>}
              </div>
            )}
          </Query>
        </div>

        <div>
          <SectionTitle
            aside={
              !adding && (
                <Button size="sm" onClick={() => setAdding(true)}>
                  <Plus className="size-4" aria-hidden /> Nouvelle règle
                </Button>
              )
            }
          >
            Règles
          </SectionTitle>
          {adding && <RuleEditor sensors={ruleSensors} onDone={() => setAdding(false)} />}
          <Query query={rules}>
            {(list) =>
              list.length === 0 && !adding ? (
                <Empty title="Aucune règle">
                  Exemples : « préviens-moi si la chambre est encore ouverte à 22 h 30 », ou « rappelle-moi d'aérer si les fenêtres de
                  la chambre sont toutes fermées à 21 h ».
                </Empty>
              ) : (
                list.length > 0 && (
                  <Card className="mt-3">
                    <ul className="divide-y divide-line">
                      {list.map((rule) => (
                        <RuleRow key={rule.id} rule={rule} sensors={ruleSensors} />
                      ))}
                    </ul>
                  </Card>
                )
              )
            }
          </Query>
        </div>
      </div>
    </>
  );
}
