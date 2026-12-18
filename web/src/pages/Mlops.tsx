import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, FlaskConical, RotateCcw } from "lucide-react";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import type { Schemas } from "../api/client";
import { useSettings } from "../api/hooks";
import { Badge, Button, Card, Empty, Notice, PageHeader, Query, SectionTitle, StatTile } from "../components/ui";
import { formatAgo, formatWhen, number, percent } from "../lib/format";

type Bundle = Schemas["BundleOut"];
type Report = Record<string, unknown>;

const STATUS: Record<string, string> = { active: "En service", shadow: "Challenger", archived: "Archivé" };
const MEMBER_STATUS: Record<string, string> = {
  retained: "retenu",
  dropped: "écarté",
  failed: "en échec",
  skipped: "non entraîné",
};

function metric(b: Bundle, key: string, digits = 3): string {
  const value = b.metrics[key];
  return value === undefined || value === null ? "—" : number(value, digits);
}

function BundleCard({ bundle, children }: { bundle: Bundle; children?: React.ReactNode }) {
  return (
    <Card className="p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="font-medium">{bundle.version}</p>
          <p className="text-sm text-ink-2">
            Palier {bundle.tier} · installé {formatAgo(bundle.installed_at)} · seuil {percent(bundle.threshold ?? 0)}
          </p>
        </div>
        <Badge tone={bundle.status === "active" ? "good" : bundle.status === "shadow" ? "accent" : "neutral"}>
          {STATUS[bundle.status] ?? bundle.status}
        </Badge>
      </div>
      <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div>
          <p className="text-xs text-muted">PR-AUC de l'ensemble</p>
          <p className="font-semibold">{metric(bundle, "proxy_ap")}</p>
        </div>
        <div>
          <p className="text-xs text-muted">Habitudes seules</p>
          <p className="font-semibold">{metric(bundle, "habit_proxy_ap")}</p>
        </div>
        <div>
          <p className="text-xs text-muted">Alertes par jour au rejeu</p>
          <p className="font-semibold">{metric(bundle, "replay_alerts_per_day", 2)}</p>
        </div>
        <div>
          <p className="text-xs text-muted">Latence mesurée ici</p>
          <p className="font-semibold">{number((bundle.self_test.latency_s ?? 0) * 1000, 1)} ms</p>
        </div>
      </div>
      <p className="mt-3 text-sm text-ink-2">
        Membres :{" "}
        {bundle.members.map((m) => `${m.name}${bundle.tier === 2 ? ` (${number(Number(m.weight), 2)})` : ""}`).join(", ")}
      </p>
      {children && <div className="mt-4 flex flex-wrap gap-2">{children}</div>}
    </Card>
  );
}

function TrainingReport({ report }: { report: Report }) {
  const [open, setOpen] = useState(false);
  const members = (report.members as { name: string; status: string; weight: number; reason: string }[]) ?? [];
  const metrics = (report.metrics as Record<string, number>) ?? {};
  return (
    <li className="px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="font-medium">
            {String(report.version)} <span className="font-normal text-muted">· {formatWhen(Number(report.ts))}</span>
          </p>
          <p className="text-sm text-ink-2">
            {String(report.reason)} — {String(report.gate)}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone={report.mode === "active" ? "good" : "accent"}>{report.mode === "active" ? "Champion" : "Challenger"}</Badge>
          <Button size="sm" variant="ghost" onClick={() => setOpen(!open)}>
            {open ? "Masquer" : "Détails"}
          </Button>
        </div>
      </div>
      {open && (
        <div className="mt-3 overflow-x-auto">
          <p className="mb-2 text-xs text-muted">
            {number(metrics.n_observations ?? 0)} observations · {number(metrics.n_labels ?? 0)} labels · rappel au seuil{" "}
            {percent(metrics.proxy_recall_at_threshold ?? 0)} · entraîné en {number(metrics.train_s ?? 0)} s
          </p>
          <table className="w-full min-w-[520px] text-sm">
            <thead className="text-left text-xs text-muted">
              <tr>
                <th className="py-1">Candidat</th>
                <th>Statut</th>
                <th>Poids</th>
                <th>Raison</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {members.map((m) => (
                <tr key={m.name}>
                  <td className="py-1 font-medium">{m.name}</td>
                  <td className={m.status === "retained" ? "text-good-ink" : "text-ink-2"}>{MEMBER_STATUS[m.status] ?? m.status}</td>
                  <td className="tabular-nums">{m.weight ? number(m.weight, 2) : "—"}</td>
                  <td className="text-ink-2">{m.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </li>
  );
}

function DriftReport({ report }: { report: Report }) {
  const drifted = (report.drifted as { feature: string; psi: number }[]) ?? [];
  const precision = report.alert_precision as number | null;
  return (
    <Card className="p-4">
      <p className="text-sm text-ink-2">
        Mesurée {formatAgo(Number(report.ts))} sur les {String(report.days)} derniers jours, par rapport aux données
        d'entraînement de {String(report.version)}.
      </p>
      <p className="mt-2 text-sm">
        Précision des alertes :{" "}
        <strong>{precision === null || precision === undefined ? "pas encore d'alerte classée" : percent(precision)}</strong>
      </p>
      {drifted.length === 0 ? (
        <p className="mt-2 text-sm text-good-ink">Aucune feature n'a dérivé de façon notable.</p>
      ) : (
        <>
          <p className="mt-3 text-sm">
            {drifted.length} feature(s) au-delà du seuil (PSI &gt; 0,2) : c'est le plus souvent la saison qui change. Le
            lab réentraîne alors au plus une fois par jour.
          </p>
          <ul className="mt-2 grid gap-1 text-sm sm:grid-cols-2">
            {drifted.slice(0, 10).map((d) => (
              <li key={d.feature} className="flex justify-between gap-3 rounded bg-raised px-2 py-1">
                <code>{d.feature}</code>
                <span className="tabular-nums">{number(d.psi, 2)}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </Card>
  );
}

export function Mlops() {
  const client = useQueryClient();
  const settings = useSettings();
  const status = useQuery({ queryKey: ["mlops"], queryFn: () => unwrap(api.GET("/api/v1/mlops/status")), refetchInterval: 30_000 });
  const refresh = () => client.invalidateQueries();
  const request = useMutation({ mutationFn: () => unwrap(api.POST("/api/v1/mlops/training-request")), onSuccess: refresh });
  const activate = useMutation({
    mutationFn: (version: string) => unwrap(api.POST("/api/v1/models/bundles/{version}/activate", { params: { path: { version } } })),
    onSuccess: refresh,
  });
  const builtin = useMutation({ mutationFn: () => unwrap(api.POST("/api/v1/models/builtin")), onSuccess: refresh });
  const dropShadow = useMutation({ mutationFn: () => unwrap(api.DELETE("/api/v1/models/shadow")), onSuccess: refresh });
  const error = request.error ?? activate.error ?? builtin.error ?? dropShadow.error;
  const links = settings.data?.mlops;

  return (
    <>
      <PageHeader
        title="MLOps"
        lead="Le lab entraîne un ensemble de modèles sur le Yoga et l'envoie ici. Un nouveau modèle ne remplace l'actuel que s'il fait au moins aussi bien ; sinon il tourne en challenger, sans alerter."
        actions={
          <Button busy={request.isPending} onClick={() => request.mutate()}>
            <FlaskConical className="size-4" aria-hidden /> Demander un entraînement
          </Button>
        }
      />
      {error && <Notice tone="error">{error.message}</Notice>}
      <Query query={status}>
        {(s) => {
          const active = s.bundles.find((b) => b.status === "active");
          const shadow = s.bundles.find((b) => b.status === "shadow");
          const archived = s.bundles.filter((b) => b.status === "archived");
          const trainings = s.reports.filter((r) => r.type === "training");
          const drift = s.reports.find((r) => r.type === "drift");
          return (
            <div className="space-y-8">
              <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                <StatTile label="Lab" value={s.lab_last_seen ? "Joignable" : "Jamais vu"} hint={s.lab_last_seen ? `Dernier passage ${formatAgo(s.lab_last_seen)}` : "Lancer vigie-lab sur le Yoga"} />
                <StatTile label="Modèle en service" value={active ? `Palier ${active.tier}` : "Intégré"} hint={active ? active.version : "Profil d'habitudes seul"} />
                <StatTile label="Entraînements" value={number(trainings.length)} hint={trainings[0] ? `Dernier ${formatAgo(Number(trainings[0].ts))}` : "Aucun pour l'instant"} />
                <StatTile
                  label="Demande d'entraînement"
                  value={s.requested_at && (!trainings[0] || Number(trainings[0].ts) < s.requested_at) ? "En attente" : "Aucune"}
                  hint={s.requested_at ? `Demandée ${formatAgo(s.requested_at)}` : "Le lab passe toutes les 30 min"}
                />
              </div>
              {!s.hmac_configured && (
                <Notice tone="error">
                  <code>VIGIE_BUNDLE_HMAC_KEY</code> n'est pas configuré : l'edge refusera tout bundle du lab.
                </Notice>
              )}
              {(links?.mlflow_url || links?.prefect_url) && (
                <div className="flex flex-wrap gap-2">
                  {links.mlflow_url && (
                    <a href={links.mlflow_url} target="_blank" rel="noreferrer">
                      <Button size="sm"><ExternalLink className="size-4" aria-hidden /> MLflow</Button>
                    </a>
                  )}
                  {links.prefect_url && (
                    <a href={links.prefect_url} target="_blank" rel="noreferrer">
                      <Button size="sm"><ExternalLink className="size-4" aria-hidden /> Prefect</Button>
                    </a>
                  )}
                </div>
              )}

              <div>
                <SectionTitle>Modèle en service</SectionTitle>
                {active ? (
                  <BundleCard bundle={active}>
                    <Button size="sm" variant="ghost" busy={builtin.isPending} onClick={() => builtin.mutate()}>
                      <RotateCcw className="size-4" aria-hidden /> Revenir au modèle intégré
                    </Button>
                  </BundleCard>
                ) : (
                  <Empty title="Modèle intégré">
                    Le profil d'habitudes décide seul. Le premier bundle du lab qui fait au moins aussi bien le remplacera.
                  </Empty>
                )}
              </div>

              {shadow && s.shadow && (
                <div>
                  <SectionTitle>Challenger en mode fantôme</SectionTitle>
                  <BundleCard bundle={shadow}>
                    <Button size="sm" variant="primary" busy={activate.isPending} onClick={() => activate.mutate(shadow.version)}>
                      Le mettre en service
                    </Button>
                    <Button size="sm" variant="ghost" busy={dropShadow.isPending} onClick={() => dropShadow.mutate()}>
                      Le retirer
                    </Button>
                  </BundleCard>
                  <Card className="mt-3 p-4 text-sm">
                    <p>
                      Depuis {s.shadow.since ? formatAgo(s.shadow.since).replace("il y a ", "") : "son installation"} :{" "}
                      {number(s.shadow.episodes)} épisode(s) observé(s). Le modèle en service en a signalé{" "}
                      <strong>{s.shadow.active_alerts}</strong>, le challenger en aurait signalé{" "}
                      <strong>{s.shadow.shadow_alerts}</strong> ({s.shadow.both} en commun).
                    </p>
                    {s.shadow.shadow_alerts > 0 && (
                      <p className="mt-1 text-ink-2">
                        Parmi ses alertes, {s.shadow.shadow_alerts_labelled_abnormal} classée(s) anormale(s) et{" "}
                        {s.shadow.shadow_alerts_labelled_normal} normale(s) par vous.
                      </p>
                    )}
                  </Card>
                </div>
              )}

              <div>
                <SectionTitle>Entraînements</SectionTitle>
                {trainings.length === 0 ? (
                  <p className="text-sm text-muted">Aucun rapport du lab pour l'instant.</p>
                ) : (
                  <Card>
                    <ul className="divide-y divide-line">
                      {trainings.slice(0, 10).map((r) => (
                        <TrainingReport key={String(r.version)} report={r} />
                      ))}
                    </ul>
                  </Card>
                )}
              </div>

              <div>
                <SectionTitle>Dérive des données</SectionTitle>
                {drift ? <DriftReport report={drift} /> : <p className="text-sm text-muted">Pas encore mesurée.</p>}
              </div>

              {archived.length > 0 && (
                <div>
                  <SectionTitle>Versions précédentes</SectionTitle>
                  <Card>
                    <ul className="divide-y divide-line">
                      {archived.map((b) => (
                        <li key={b.version} className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-sm">
                          <span>
                            <span className="font-medium">{b.version}</span>
                            <span className="text-muted"> · palier {b.tier} · PR-AUC {metric(b, "proxy_ap")}</span>
                          </span>
                          <Button size="sm" variant="ghost" busy={activate.isPending} onClick={() => activate.mutate(b.version)}>
                            Remettre en service
                          </Button>
                        </li>
                      ))}
                    </ul>
                  </Card>
                </div>
              )}
            </div>
          );
        }}
      </Query>
    </>
  );
}
