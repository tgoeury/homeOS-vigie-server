import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, ArrowUp, Undo2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api, unwrap } from "../api/client";
import type { Observation, Schemas } from "../api/client";
import { keys } from "../api/hooks";
import { Badge, Button, Card, Empty, Notice, PageHeader, Query } from "../components/ui";
import { formatDuration, formatWhen, KIND_LABELS } from "../lib/format";

const WHY: Record<string, string> = {
  alert: "Alerte restée sans réponse",
  uncertain: "Cas incertain pour le modèle",
  top_score: "Parmi les plus inhabituels",
  random: "Tirage au hasard",
};

function ScoreMeter({ score, threshold }: { score: number; threshold: number }) {
  return (
    <div>
      <div className="relative h-2 rounded-full bg-raised">
        <div className="h-2 rounded-full bg-accent" style={{ width: `${Math.max(2, score * 100)}%` }} />
        <div
          className="absolute -top-1 h-4 w-0.5 bg-ink"
          style={{ left: `${threshold * 100}%` }}
          title="Seuil d'alerte"
        />
      </div>
      <p className="mt-1.5 text-xs text-muted">
        Plus inhabituel que {Math.round(score * 100)} % de l'historique · seuil d'alerte à {Math.round(threshold * 100)} %
      </p>
    </div>
  );
}

function TriageCard({ obs }: { obs: Observation }) {
  const elapsed = obs.ts - obs.episode_start;
  const detail = obs.explanation.replace(/^[^:]+:\s*/, "");
  const text = detail.charAt(0).toUpperCase() + detail.slice(1);
  return (
    <Card className="p-6">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={obs.sampling_reason === "alert" ? "critical" : "neutral"}>{WHY[obs.sampling_reason] ?? "À classer"}</Badge>
        <span className="text-xs text-muted">{KIND_LABELS[obs.sensor_kind] ?? obs.sensor_kind}</span>
      </div>
      <h2 className="mt-4 text-2xl font-semibold tracking-tight">{obs.sensor_name}</h2>
      <p className="mt-1 text-ink-2">
        <span className="font-medium text-ink">{obs.sensor_room || "Pièce non renseignée"}</span>
        {" · "}
        {formatWhen(obs.ts)}
        {elapsed >= 60 && ` · dans cet état depuis ${formatDuration(elapsed)}`}
        {obs.episode_end != null && ` · a duré ${formatDuration(obs.episode_end - obs.episode_start)} au total`}
      </p>
      <p className="mt-4 text-sm leading-relaxed">{text}</p>
      <div className="mt-5">
        <ScoreMeter score={obs.score} threshold={obs.threshold} />
      </div>
    </Card>
  );
}

export function Triage() {
  const client = useQueryClient();
  const queue = useQuery({
    queryKey: keys.triage,
    queryFn: () => unwrap(api.GET("/api/v1/triage/next", { params: { query: { limit: 20 } } })),
    refetchOnWindowFocus: false,
  });
  const [index, setIndex] = useState(0);
  const [done, setDone] = useState(0);
  const label = useMutation({
    mutationFn: ({ obs, value }: { obs: Observation; value: Schemas["LabelValue"] }) =>
      unwrap(
        api.POST("/api/v1/labels", {
          body: { observation_id: obs.id, value, sampling_reason: obs.sampling_reason, source: "web" },
        }),
      ),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.state }),
  });

  const list = queue.data ?? [];
  const current = list[index];

  const next = useCallback(async () => {
    if (index + 1 < list.length) {
      setIndex(index + 1);
    } else {
      setIndex(0);
      await queue.refetch();
    }
  }, [index, list.length, queue]);

  const decide = useCallback(
    (value: Schemas["LabelValue"]) => {
      if (!current || label.isPending) return;
      label.mutate({ obs: current, value }, { onSuccess: () => (setDone((n) => n + 1), void next()) });
    },
    [current, label, next],
  );

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.target instanceof HTMLInputElement || event.target instanceof HTMLSelectElement) return;
      if (event.key === "ArrowLeft") decide("abnormal");
      else if (event.key === "ArrowRight") decide("normal");
      else if (event.key === "ArrowUp") void next();
      else if (event.key === "Backspace" && index > 0) setIndex(index - 1);
      else return;
      event.preventDefault();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [decide, next, index]);

  return (
    <>
      <PageHeader
        title="Classification"
        lead="Dites si chaque situation était normale. C'est ce qui apprend au système vos habitudes ; une correction reste toujours possible."
        actions={done > 0 && <Badge tone="good">{done} classées cette session</Badge>}
      />
      <Query query={queue}>
        {() =>
          !current ? (
            <Empty title="Rien à classer pour le moment">
              Les nouvelles situations apparaîtront ici : alertes restées sans réponse, cas incertains et quelques tirages au hasard.
            </Empty>
          ) : (
            <div className="mx-auto max-w-xl">
              <p className="mb-2 text-right text-xs text-muted">
                {index + 1} / {list.length}
              </p>
              <TriageCard obs={current} />
              {label.error && (
                <div className="mt-3">
                  <Notice tone="error">{label.error.message}</Notice>
                </div>
              )}
              <div className="mt-4 grid grid-cols-2 gap-3">
                <Button size="lg" variant="danger" busy={label.isPending} onClick={() => decide("abnormal")}>
                  <ArrowLeft className="size-5" aria-hidden /> Anormal
                </Button>
                <Button size="lg" variant="primary" busy={label.isPending} onClick={() => decide("normal")}>
                  Normal <ArrowRight className="size-5" aria-hidden />
                </Button>
              </div>
              <div className="mt-3 flex justify-between">
                <Button variant="ghost" size="sm" disabled={index === 0} onClick={() => setIndex(index - 1)}>
                  <Undo2 className="size-4" aria-hidden /> Revenir à la précédente
                </Button>
                <Button variant="ghost" size="sm" onClick={() => void next()}>
                  Passer <ArrowUp className="size-4" aria-hidden />
                </Button>
              </div>
              <p className="mt-6 hidden text-center text-xs text-muted sm:block">
                Clavier : ← anormal · → normal · ↑ passer · ⌫ revenir
              </p>
            </div>
          )
        }
      </Query>
    </>
  );
}
