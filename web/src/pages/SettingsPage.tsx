import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, LogOut, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { renderSVG } from "uqr";
import { api, setToken, unwrap } from "../api/client";
import type { Settings } from "../api/client";
import { keys, useSettings, useSources } from "../api/hooks";
import { Button, Card, Field, Input, Notice, PageHeader, Query, SectionTitle, Select, Switch } from "../components/ui";
import { formatAgo } from "../lib/format";
import { ThemeToggle } from "../components/ThemeToggle";

function useSave(draft: Settings | null) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () => (await unwrap(api.PUT("/api/v1/settings", { body: draft! }))) as Settings,
    onSuccess: (saved) => {
      client.setQueryData(keys.settings, saved);
      void client.invalidateQueries();
    },
  });
}

function numberOrNull(value: string): number | null {
  return value.trim() === "" ? null : Number(value.replace(",", "."));
}

/** QR code d'appairage lu par l'application Android : adresse du serveur et jeton. */
function PairingCode({ token }: { token: string }) {
  const svg = useMemo(() => {
    const link = `vigie://pair?url=${encodeURIComponent(window.location.origin)}&token=${encodeURIComponent(token)}`;
    return renderSVG(link, { border: 2 });
  }, [token]);
  return (
    <div className="mt-3 flex flex-wrap items-center gap-4">
      {/* Le SVG est produit localement à partir du jeton : aucun contenu externe. */}
      <div className="size-44 shrink-0 overflow-hidden rounded-lg bg-white p-1" role="img" aria-label="QR code d'appairage" dangerouslySetInnerHTML={{ __html: svg }} />
      <p className="max-w-xs text-sm">
        Dans l'application Android, choisissez « Scanner le QR code ». Le téléphone doit pouvoir joindre{" "}
        <code>{window.location.origin}</code> : sur le même réseau, ou par VPN.
      </p>
    </div>
  );
}

const AGENT_LABELS: Record<string, [string, string]> = {
  router: ["Routeur", "Reconnaît l'intention de chaque message"],
  alert_reply: ["Réponses aux alertes", "Comprend « c'est moi, j'aère »"],
  rules: ["Règles", "Traduit « préviens-moi si… » en règle"],
  questions: ["Questions", "Répond à partir de l'état des capteurs"],
};

/** Modèles de langage : état des fournisseurs et affectation d'un modèle à chaque agent. */
function Assistant({ llm, onChange }: { llm: Settings["llm"]; onChange: (next: Settings["llm"]) => void }) {
  const status = useQuery({
    queryKey: ["agents-status"],
    queryFn: () => unwrap(api.GET("/api/v1/agents/status")),
    refetchInterval: 30_000,
  });
  const providers = status.data?.providers ?? [];
  const suggestions = providers.flatMap((p) => (p.models.length ? p.models : p.configured ? [p.example] : []));
  const routes = llm.routes as Record<string, string>;
  const usesExternal = [llm.default_model, ...Object.values(routes)].some((m) => m && !m.startsWith("ollama:"));

  return (
    <Card className="space-y-4 p-4">
      {status.data && !status.data.configured && (
        <Notice>
          Le service d'agents n'est pas branché (<code>VIGIE_AGENTS_URL</code> vide). Le chat répond aux commandes ;
          le langage libre n'est pas compris.
        </Notice>
      )}
      {status.data?.configured && !status.data.reachable && (
        <Notice tone="error">Le service d'agents ne répond pas. Le chat reste limité aux commandes.</Notice>
      )}
      {providers.length > 0 && (
        <ul className="grid gap-2 sm:grid-cols-2">
          {providers.map((p) => (
            <li key={p.id} className="flex items-center justify-between gap-2 rounded-lg border border-line px-3 py-2 text-sm">
              <span>{p.label}</span>
              <span className={p.configured && p.reachable !== false ? "text-good-ink" : "text-muted"}>
                {p.reachable === false
                  ? "injoignable"
                  : !p.configured
                    ? "non configuré"
                    : p.models.length
                      ? `${p.models.length} ${p.models.length > 1 ? "modèles" : "modèle"}`
                      : "configuré"}
              </span>
            </li>
          ))}
        </ul>
      )}
      <datalist id="vigie-models">
        {suggestions.map((m) => (
          <option key={m} value={m} />
        ))}
      </datalist>
      <Field label="Modèle par défaut" hint="Format fournisseur:nom — ollama, anthropic, openai, meta ou azure.">
        <Input list="vigie-models" value={llm.default_model} onChange={(e) => onChange({ ...llm, default_model: e.target.value })} />
      </Field>
      <div className="grid gap-4 sm:grid-cols-2">
        {Object.entries(AGENT_LABELS).map(([agent, [label, hint]]) => (
          <Field key={agent} label={label} hint={hint}>
            <Input
              list="vigie-models"
              placeholder="modèle par défaut"
              value={routes[agent] ?? ""}
              onChange={(e) => {
                const next = { ...routes };
                if (e.target.value.trim()) next[agent] = e.target.value.trim();
                else delete next[agent];
                onChange({ ...llm, routes: next as Settings["llm"]["routes"] });
              }}
            />
          </Field>
        ))}
      </div>
      {usesExternal && (
        <Notice>
          Un modèle externe est affecté : les messages du chat, les noms des capteurs, leurs états et leurs horaires
          sont envoyés à ce fournisseur pour les agents concernés. Les autres agents restent en local.
        </Notice>
      )}
    </Card>
  );
}

/** Bot Telegram : jeton, discussions autorisées, découverte des discussions qui écrivent au bot. */
function Telegram({ value, onChange, dirty }: { value: Settings["telegram"]; onChange: (next: Settings["telegram"]) => void; dirty: boolean }) {
  const status = useQuery({
    queryKey: ["telegram"],
    queryFn: () => unwrap(api.GET("/api/v1/settings/telegram")),
    refetchInterval: 10_000,
  });
  const test = useMutation({ mutationFn: () => unwrap(api.POST("/api/v1/settings/telegram/test")) });
  const allow = (id: number) => onChange({ ...value, chat_ids: [...value.chat_ids, id] });
  const revoke = (id: number) => onChange({ ...value, chat_ids: value.chat_ids.filter((c) => c !== id) });
  return (
    <Card className="space-y-4 p-4">
      <div className="flex items-center justify-between gap-3">
        <p className="text-sm text-ink-2">
          Les alertes arrivent avec deux boutons, « Normal » et « Anormal ». Les messages transitent par les serveurs de
          Telegram : c'est le seul canal qui sort du réseau local.
        </p>
        <Switch checked={value.enabled} label="Activer Telegram" onChange={(enabled) => onChange({ ...value, enabled })} />
      </div>
      <Field label="Jeton du bot" hint="Créer un bot avec @BotFather sur Telegram, puis coller le jeton qu'il donne.">
        <Input type="password" autoComplete="off" value={value.bot_token} onChange={(e) => onChange({ ...value, bot_token: e.target.value })} placeholder="123456:ABC…" />
      </Field>
      {status.data && (
        <p className={`text-sm ${status.data.ok === false ? "text-critical" : "text-ink-2"}`}>État : {status.data.message}</p>
      )}
      <div>
        <p className="mb-2 text-sm font-medium">Discussions autorisées</p>
        {value.chat_ids.length === 0 ? (
          <p className="text-sm text-muted">
            Aucune. Ajoutez le bot à un groupe (ou écrivez-lui), envoyez <code>/aide</code> : la discussion apparaîtra
            ci-dessous.
          </p>
        ) : (
          <ul className="flex flex-wrap gap-2">
            {value.chat_ids.map((id) => (
              <li key={id} className="flex items-center gap-1 rounded-full border border-line py-0.5 pl-3 pr-1 text-sm">
                <code>{id}</code>
                <Button size="sm" variant="ghost" aria-label={`Retirer ${id}`} onClick={() => revoke(id)}>
                  <Trash2 className="size-4" aria-hidden />
                </Button>
              </li>
            ))}
          </ul>
        )}
        {(status.data?.pending_chats ?? []).length > 0 && (
          <div className="mt-3 rounded-lg bg-raised p-3 text-sm">
            <p className="font-medium">Ont écrit au bot sans être autorisées</p>
            <ul className="mt-2 space-y-1">
              {status.data!.pending_chats.map((c) => (
                <li key={c.chat_id} className="flex flex-wrap items-center justify-between gap-2">
                  <span>
                    {c.title} <code className="text-muted">{c.chat_id}</code> · {formatAgo(c.seen_at)}
                  </span>
                  <Button size="sm" onClick={() => allow(c.chat_id)} disabled={value.chat_ids.includes(c.chat_id)}>
                    Autoriser
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
      <p className="text-xs text-muted">
        Dans un groupe, un bot ne lit par défaut que les commandes et les boutons. Pour lui parler librement, désactivez
        son mode « privacy » auprès de @BotFather (<code>/setprivacy</code>).
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <Button busy={test.isPending} disabled={dirty} onClick={() => test.mutate()}>
          Envoyer un message de test
        </Button>
        {dirty && <span className="text-xs text-muted">Enregistrez d'abord les modifications.</span>}
        {test.data && <span className="text-sm text-good-ink">{test.data.message}</span>}
      </div>
      {test.error && <Notice tone="error">{test.error.message}</Notice>}
    </Card>
  );
}

function Tokens() {
  const client = useQueryClient();
  const tokens = useQuery({ queryKey: keys.tokens, queryFn: () => unwrap(api.GET("/api/v1/tokens")) });
  const [name, setName] = useState("");
  const [scope, setScope] = useState<"app" | "admin" | "lab" | "agents">("app");
  const create = useMutation({
    mutationFn: () => unwrap(api.POST("/api/v1/tokens", { body: { name: name.trim(), scopes: [scope] } })),
    onSuccess: () => {
      setName("");
      void client.invalidateQueries({ queryKey: keys.tokens });
    },
  });
  const revoke = useMutation({
    mutationFn: (id: number) => unwrap(api.DELETE("/api/v1/tokens/{token_id}", { params: { path: { token_id: id } } })),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.tokens }),
  });

  return (
    <Card className="p-4">
      <Query query={tokens}>
        {(list) => (
          <ul className="divide-y divide-line">
            {list.map((token) => (
              <li key={token.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                <span>
                  <span className="font-medium">{token.name}</span>
                  <span className="text-muted">
                    {" "}
                    · {token.scopes.join(", ")} · utilisé {formatAgo(token.last_used_at)}
                  </span>
                </span>
                <Button size="sm" variant="ghost" aria-label={`Révoquer ${token.name}`} onClick={() => revoke.mutate(token.id)}>
                  <Trash2 className="size-4" aria-hidden />
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Query>
      {revoke.error && <Notice tone="error">{revoke.error.message}</Notice>}
      <div className="mt-4 flex flex-wrap items-end gap-2">
        <Field label="Nouveau jeton">
          <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Téléphone de Thomas" className="w-56" />
        </Field>
        <Select value={scope} onChange={(e) => setScope(e.target.value as typeof scope)} className="w-48" aria-label="Portée">
          <option value="app">Application</option>
          <option value="admin">Administration</option>
          <option value="lab">Lab (entraînement)</option>
          <option value="agents">Agents</option>
        </Select>
        <Button busy={create.isPending} disabled={!name.trim()} onClick={() => create.mutate()}>
          Créer
        </Button>
      </div>
      {create.data && (
        <div className="mt-3">
          <Notice>
            <p>Copiez ce jeton maintenant : il ne sera plus affiché.</p>
            <p className="mt-1 flex items-center gap-2">
              <code className="break-all">{create.data.token}</code>
              <Button size="sm" variant="ghost" aria-label="Copier le jeton" onClick={() => void navigator.clipboard?.writeText(create.data.token)}>
                <Copy className="size-4" aria-hidden />
              </Button>
            </p>
            {create.data.scopes.includes("app") && <PairingCode token={create.data.token} />}
          </Notice>
        </div>
      )}
    </Card>
  );
}

export function SettingsPage() {
  const settings = useSettings();
  const sources = useSources();
  const [draft, setDraft] = useState<Settings | null>(null);
  useEffect(() => {
    if (settings.data && draft === null) setDraft(settings.data);
  }, [settings.data, draft]);
  const save = useSave(draft);
  const test = useMutation({ mutationFn: () => unwrap(api.POST("/api/v1/settings/synology/test")) });
  const pin = useMutation({
    mutationFn: () => unwrap(api.POST("/api/v1/settings/synology/certificate")),
    onSuccess: (cert) => draft && setDraft({ ...draft, synology: { ...draft.synology, ca_cert_pem: cert.pem } }),
  });

  if (!draft) return <Query query={settings}>{() => null}</Query>;
  const set = <K extends keyof Settings>(key: K, change: Partial<Settings[K]>) =>
    setDraft({ ...draft, [key]: { ...draft[key], ...change } });
  const dirty = JSON.stringify(draft) !== JSON.stringify(settings.data);
  const historySources = (sources.data ?? []).filter((s) => s.type !== "mqtt_z2m");
  const webhook = `${window.location.origin}/api/v1/chat/synology/webhook`;

  return (
    <>
      <PageHeader title="Paramètres" lead="Tout se règle ici ; aucun fichier à modifier à la main." />
      <div className="space-y-8 pb-24">
        <div>
          <SectionTitle>Localisation et météo</SectionTitle>
          <Card className="grid gap-4 p-4 sm:grid-cols-3">
            <Field label="Latitude" hint="Sert à calculer la hauteur du soleil.">
              <Input inputMode="decimal" defaultValue={draft.location.latitude ?? ""} onBlur={(e) => set("location", { latitude: numberOrNull(e.target.value) })} placeholder="45,55" />
            </Field>
            <Field label="Longitude">
              <Input inputMode="decimal" defaultValue={draft.location.longitude ?? ""} onBlur={(e) => set("location", { longitude: numberOrNull(e.target.value) })} placeholder="6,22" />
            </Field>
            <Field label="Fuseau horaire">
              <Input value={draft.location.timezone} onChange={(e) => set("location", { timezone: e.target.value })} />
            </Field>
            <Field label="Origine de la météo">
              <Select value={draft.weather.mode} onChange={(e) => set("weather", { mode: e.target.value as Settings["weather"]["mode"] })}>
                <option value="none">Aucune</option>
                <option value="open_meteo">Open-Meteo (appel sortant, par coordonnées)</option>
                <option value="source">Séries d'une source existante</option>
              </Select>
            </Field>
            {draft.weather.mode === "source" && (
              <>
                <Field label="Source">
                  <Select value={draft.weather.source_id ?? ""} onChange={(e) => set("weather", { source_id: e.target.value ? Number(e.target.value) : null })}>
                    <option value="">Choisir…</option>
                    {historySources.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name}
                      </option>
                    ))}
                  </Select>
                </Field>
                <Field label="Série de température">
                  <Input value={draft.weather.temperature_key} onChange={(e) => set("weather", { temperature_key: e.target.value })} />
                </Field>
                <Field label="Série d'humidité">
                  <Input value={draft.weather.humidity_key} onChange={(e) => set("weather", { humidity_key: e.target.value })} />
                </Field>
                <Field label="Série de vent">
                  <Input value={draft.weather.wind_speed_key} onChange={(e) => set("weather", { wind_speed_key: e.target.value })} />
                </Field>
                <Field label="Série de ciel (texte)" hint="La pluie en est déduite.">
                  <Input value={draft.weather.sky_key} onChange={(e) => set("weather", { sky_key: e.target.value })} />
                </Field>
              </>
            )}
          </Card>
        </div>

        <div>
          <SectionTitle>Alertes</SectionTitle>
          <Card className="grid gap-6 p-4 sm:grid-cols-2">
            <Field label={`Budget : ${draft.alerts.budget_per_day} alertes par jour au plus`} hint="Le seuil est calé pour ne pas dépasser ce nombre en moyenne.">
              <input type="range" min={1} max={5} step={1} value={draft.alerts.budget_per_day} onChange={(e) => set("alerts", { budget_per_day: Number(e.target.value) })} className="w-full accent-[var(--accent)]" />
            </Field>
            <Field
              label={`Sensibilité : ${draft.alerts.sensitivity > 0 ? "plus d'alertes" : draft.alerts.sensitivity < 0 ? "moins d'alertes" : "neutre"}`}
              hint="Décale le seuil sans recalculer le modèle."
            >
              <input type="range" min={-1} max={1} step={0.25} value={draft.alerts.sensitivity} onChange={(e) => set("alerts", { sensitivity: Number(e.target.value) })} className="w-full accent-[var(--accent)]" />
            </Field>
            <Field label="Relance après (minutes)">
              <Input type="number" min={1} value={Math.round(draft.alerts.reminder_s / 60)} onChange={(e) => set("alerts", { reminder_s: Number(e.target.value) * 60 })} />
            </Field>
            <Field label="Classée « sans réponse » après (minutes)" hint="L'alerte passe alors en tête de la classification.">
              <Input type="number" min={5} value={Math.round(draft.alerts.timeout_s / 60)} onChange={(e) => set("alerts", { timeout_s: Number(e.target.value) * 60 })} />
            </Field>
          </Card>
        </div>

        <div>
          <SectionTitle>Synology Chat</SectionTitle>
          <Card className="space-y-4 p-4">
            <div className="flex items-center justify-between gap-3">
              <p className="text-sm text-ink-2">Les alertes sont publiées dans un canal dédié ; tous ses membres les reçoivent et peuvent y répondre.</p>
              <Switch checked={draft.synology.enabled} label="Activer Synology Chat" onChange={(enabled) => set("synology", { enabled })} />
            </div>
            <Field label="Webhook entrant du canal" hint="Synology Chat → Intégration → Webhook entrant → copier l'URL.">
              <Input type="password" autoComplete="off" value={draft.synology.incoming_url} onChange={(e) => set("synology", { incoming_url: e.target.value })} placeholder="https://nas:5001/webapi/entry.cgi?api=SYNO.Chat.External&method=incoming&…" />
            </Field>
            <Field label="Jeton du webhook sortant" hint={`À créer dans le même canal, avec cette URL : ${webhook}`}>
              <Input type="password" autoComplete="off" value={draft.synology.outgoing_tokens[0] ?? ""} onChange={(e) => set("synology", { outgoing_tokens: e.target.value ? [e.target.value] : [] })} />
            </Field>
            <div className="rounded-lg bg-raised p-3 text-sm">
              <p className="font-medium">Certificat du NAS</p>
              <p className="mt-1 text-ink-2">
                {draft.synology.ca_cert_pem
                  ? "Certificat épinglé : seul ce certificat est accepté."
                  : draft.synology.verify_tls
                    ? "Vérification standard. Si le NAS utilise un certificat auto-signé, épinglez-le."
                    : "Vérification désactivée : la connexion n'est pas authentifiée."}
              </p>
              <div className="mt-2 flex flex-wrap gap-2">
                <Button size="sm" busy={pin.isPending} onClick={() => pin.mutate()}>
                  Lire et épingler le certificat
                </Button>
                {draft.synology.ca_cert_pem && (
                  <Button size="sm" variant="ghost" onClick={() => set("synology", { ca_cert_pem: "" })}>
                    Retirer
                  </Button>
                )}
              </div>
              {pin.error && <p className="mt-2 text-critical">{pin.error.message}</p>}
              {pin.isSuccess && <p className="mt-2 text-ink-2">Certificat lu sur le NAS. Enregistrez pour l'épingler ; ne le faites que depuis votre réseau.</p>}
            </div>
            <div className="flex flex-wrap items-center gap-3">
              <Button busy={test.isPending} disabled={dirty} onClick={() => test.mutate()}>
                Envoyer un message de test
              </Button>
              {dirty && <span className="text-xs text-muted">Enregistrez d'abord les modifications.</span>}
              {test.data && <span className="text-sm text-good-ink">{test.data.message}</span>}
            </div>
            {test.error && <Notice tone="error">{test.error.message}</Notice>}
          </Card>
        </div>

        <div>
          <SectionTitle>Telegram</SectionTitle>
          <Telegram value={draft.telegram} dirty={dirty} onChange={(telegram) => setDraft({ ...draft, telegram })} />
        </div>

        <div>
          <SectionTitle>Assistant du chat</SectionTitle>
          <Assistant llm={draft.llm} onChange={(llm) => setDraft({ ...draft, llm })} />
        </div>

        <div>
          <SectionTitle>Lab d'entraînement</SectionTitle>
          <Card className="grid gap-4 p-4 sm:grid-cols-2">
            <Field label="Adresse de MLflow" hint="Lien affiché dans l'onglet MLOps. Ex. http://yoga.local:5000">
              <Input value={draft.mlops.mlflow_url} onChange={(e) => set("mlops", { mlflow_url: e.target.value })} />
            </Field>
            <Field label="Adresse de Prefect" hint="Ex. http://yoga.local:4200">
              <Input value={draft.mlops.prefect_url} onChange={(e) => set("mlops", { prefect_url: e.target.value })} />
            </Field>
          </Card>
        </div>

        <div>
          <SectionTitle>Jetons d'accès</SectionTitle>
          <Tokens />
        </div>

        <div className="md:hidden">
          <SectionTitle>Cet appareil</SectionTitle>
          <Card className="flex flex-wrap items-center justify-between gap-2 p-2">
            <ThemeToggle />
            <Button variant="ghost" onClick={() => setToken(null)}>
              <LogOut className="size-4" aria-hidden /> Se déconnecter
            </Button>
          </Card>
        </div>
      </div>

      {dirty && (
        <div className="fixed inset-x-0 bottom-0 z-20 border-t border-line bg-surface px-4 py-3 md:left-56">
          <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-3">
            <span className="text-sm text-ink-2">{save.error ? <span className="text-critical">{save.error.message}</span> : "Modifications non enregistrées."}</span>
            <div className="flex gap-2">
              <Button variant="ghost" onClick={() => setDraft(settings.data ?? null)}>
                Annuler
              </Button>
              <Button variant="primary" busy={save.isPending} onClick={() => save.mutate(undefined, { onSuccess: (saved) => setDraft(saved) })}>
                Enregistrer
              </Button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
