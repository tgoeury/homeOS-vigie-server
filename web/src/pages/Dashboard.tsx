import { Link } from "@tanstack/react-router";
import { BellRing, CloudRain, Thermometer } from "lucide-react";
import { api, unwrap } from "../api/client";
import type { Alert, Mode, Sensor } from "../api/client";
import { useAlerts, useAnswerAlert, useAppState, useRefreshAll, useToggleMode } from "../api/hooks";
import { Badge, Button, Card, Empty, PageHeader, Query, SectionTitle, Switch } from "../components/ui";
import { formatDuration, formatWhen } from "../lib/format";

const REASON: Record<string, string> = { ml: "Inhabituel", rule: "Règle", override: "Mode", silence: "Capteur muet" };
const STATUS: Record<string, string> = {
  pending: "Envoi en cours",
  sent: "En attente de réponse",
  reminded: "Relancée",
  unanswered: "Sans réponse",
  answered: "Répondue",
  notified: "Rappel envoyé",
};

function reasonLabel(alert: Alert): string {
  return alert.severity === "reminder" ? "Rappel" : (REASON[alert.reason] ?? alert.reason);
}

function AwayToggle({ modes }: { modes: Mode[] }) {
  const toggle = useToggleMode();
  const refresh = useRefreshAll();
  const away = modes.find((m) => m.name === "Absent");

  async function set(active: boolean) {
    let id = away?.id;
    if (id === undefined) {
      const created = await unwrap(api.POST("/api/v1/modes", { body: { name: "Absent", type: "armed", scope_all: true, sensor_ids: [] } }));
      id = created.id;
      await refresh();
    }
    toggle.mutate({ id, active });
  }

  return (
    <Card className={`flex items-center justify-between gap-4 p-4 ${away?.active ? "border-accent" : ""}`}>
      <div className="min-w-0">
        <p className="font-medium">Mode Absent</p>
        <p className="text-sm text-ink-2">
          {away?.active
            ? "Actif : toute ouverture est signalée immédiatement."
            : "Inactif : seules les situations inhabituelles sont signalées."}
        </p>
      </div>
      <Switch checked={!!away?.active} onChange={set} label="Mode Absent" disabled={toggle.isPending} />
    </Card>
  );
}

function PendingAlert({ alert }: { alert: Alert }) {
  const answer = useAnswerAlert();
  const asksLabel = alert.reason === "ml";
  return (
    <Card className="border-critical p-4">
      <div className="flex items-start gap-3">
        <BellRing className="mt-0.5 size-5 shrink-0 text-critical" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="text-sm">{alert.message
              .replace(/^\[#\d+\]\s*/, "")
              .replace(/\s*Normal ou anormal \?$/, "")
              .replace(/\s*Répondez « vu » pour en accuser réception\.$/, "")}</p>
          <p className="mt-1 text-xs text-muted">
            {formatWhen(alert.ts)} · {STATUS[alert.status] ?? alert.status}
          </p>
          <div className="mt-3 flex flex-wrap gap-2">
            {asksLabel ? (
              <>
                <Button size="sm" busy={answer.isPending} onClick={() => answer.mutate({ id: alert.id, value: "normal" })}>
                  C'est normal
                </Button>
                <Button size="sm" variant="danger" busy={answer.isPending} onClick={() => answer.mutate({ id: alert.id, value: "abnormal" })}>
                  C'est anormal
                </Button>
              </>
            ) : (
              <Button size="sm" busy={answer.isPending} onClick={() => answer.mutate({ id: alert.id, value: null })}>
                Vu
              </Button>
            )}
          </div>
        </div>
      </div>
    </Card>
  );
}

function SensorRow({ sensor, now }: { sensor: Sensor; now: number }) {
  const active = sensor.state === 1;
  const message = sensor.value_type === "message"; // son libellé dit déjà depuis quand
  const stale = sensor.last_seen_ts != null && now - sensor.last_seen_ts > 26 * 3600;
  return (
    <li className="flex items-center justify-between gap-3 px-4 py-3">
      <div className="flex min-w-0 items-center gap-3">
        <span
          aria-hidden
          className={`size-2.5 shrink-0 rounded-full ${active ? "bg-accent" : "border border-muted"}`}
        />
        <span className="truncate">{sensor.name}</span>
      </div>
      <div className="flex shrink-0 items-center gap-2 text-sm">
        {stale && !message && <Badge>muet depuis {formatDuration(now - (sensor.last_seen_ts ?? now))}</Badge>}
        <span className={active ? "font-medium text-accent" : "text-ink-2"}>{sensor.state_label}</span>
        {sensor.state_since != null && (
          <span className="hidden text-muted sm:inline">depuis {formatDuration(now - sensor.state_since)}</span>
        )}
      </div>
    </li>
  );
}

export function Dashboard() {
  const state = useAppState();
  const alerts = useAlerts();

  return (
    <Query query={state}>
      {(s) => {
        if (!s.configured) {
          return (
            <>
              <PageHeader title="Bienvenue" />
              <Empty title="Aucun capteur n'est encore suivi">
                <p>Connectez une source de données, choisissez les capteurs à surveiller, puis importez leur historique.</p>
                <Link to="/setup" className="mt-4 inline-block">
                  <Button variant="primary">Lancer l'assistant</Button>
                </Link>
              </Empty>
            </>
          );
        }
        const rooms = new Map<string, Sensor[]>();
        for (const sensor of s.sensors.filter((x) => x.enabled)) {
          const room = sensor.room || "Sans pièce";
          rooms.set(room, [...(rooms.get(room) ?? []), sensor]);
        }
        const open = s.sensors.filter((x) => x.enabled && x.state === 1 && x.category !== "service").length;
        const list = alerts.data ?? [];
        const pending = list.filter((a) => ["pending", "sent", "reminded", "unanswered"].includes(a.status));
        const history = list.filter((a) => !pending.includes(a)).slice(0, 8);

        return (
          <>
            <PageHeader
              title={open === 0 ? "Tout est fermé" : `${open} ${open > 1 ? "capteurs actifs" : "capteur actif"}`}
              lead={
                s.triage_count > 0
                  ? `${s.triage_count} ${s.triage_count > 1 ? "situations attendent" : "situation attend"} votre avis dans Classification.`
                  : undefined
              }
              actions={
                s.weather && (
                  <span className="inline-flex items-center gap-1.5 text-sm text-ink-2">
                    {s.weather.raining ? <CloudRain className="size-4" aria-hidden /> : <Thermometer className="size-4" aria-hidden />}
                    {s.weather.temp_c != null ? `${Math.round(s.weather.temp_c)} °C dehors` : "Météo partielle"}
                  </span>
                )
              }
            />

            <div className="space-y-6">
              <AwayToggle modes={s.modes} />

              {pending.length > 0 && (
                <div>
                  <SectionTitle>Alertes à traiter</SectionTitle>
                  <div className="space-y-3">
                    {pending.map((a) => (
                      <PendingAlert key={a.id} alert={a} />
                    ))}
                  </div>
                </div>
              )}

              <div>
                <SectionTitle>Capteurs</SectionTitle>
                <div className="grid gap-4 md:grid-cols-2">
                  {[...rooms.entries()].map(([room, sensors]) => (
                    <Card key={room}>
                      <h3 className="border-b border-line px-4 py-2 text-sm font-medium text-ink-2">{room}</h3>
                      <ul className="divide-y divide-line">
                        {sensors.map((sensor) => (
                          <SensorRow key={sensor.id} sensor={sensor} now={s.now} />
                        ))}
                      </ul>
                    </Card>
                  ))}
                </div>
              </div>

              <div>
                <SectionTitle>Alertes récentes</SectionTitle>
                {history.length === 0 ? (
                  <p className="text-sm text-muted">Aucune alerte passée.</p>
                ) : (
                  <Card>
                    <ul className="divide-y divide-line">
                      {history.map((a) => (
                        <li key={a.id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-sm">
                          <span className="min-w-0">
                            <span className="font-medium">{a.sensor_name}</span>
                            <span className="text-muted"> · {formatWhen(a.ts)}</span>
                          </span>
                          <span className="flex items-center gap-2">
                            <Badge>{reasonLabel(a)}</Badge>
                            {a.label === "abnormal" && <Badge tone="critical">Anormal</Badge>}
                            {a.label === "normal" && <Badge tone="good">Normal</Badge>}
                            {!a.label && <span className="text-muted">{STATUS[a.status] ?? a.status}</span>}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </Card>
                )}
              </div>
            </div>
          </>
        );
      }}
    </Query>
  );
}
