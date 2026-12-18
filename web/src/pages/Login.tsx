import { ShieldCheck } from "lucide-react";
import { useState } from "react";
import { setToken } from "../api/client";
import { Button, Card, Field, Input, Notice } from "../components/ui";

export function Login() {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const response = await fetch("/api/v1/state", { headers: { Authorization: `Bearer ${value.trim()}` } });
      if (response.ok) setToken(value.trim());
      else setError(response.status === 401 ? "Ce jeton n'est pas reconnu." : `Erreur ${response.status}`);
    } catch {
      setError("Le service ne répond pas.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md flex-col justify-center px-4">
      <Card className="p-6">
        <ShieldCheck className="size-8 text-accent" aria-hidden />
        <h1 className="mt-3 text-xl font-semibold">Vigie</h1>
        <p className="mt-1 text-sm text-ink-2">
          Collez le jeton d'accès. Le jeton administrateur initial est affiché une seule fois dans les
          journaux du service au premier démarrage, ou fixé par <code>VIGIE_BOOTSTRAP_TOKEN</code>.
        </p>
        <form onSubmit={submit} className="mt-5 space-y-4">
          <Field label="Jeton d'accès">
            <Input
              type="password"
              autoComplete="current-password"
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder="vigie_…"
              autoFocus
            />
          </Field>
          {error && <Notice tone="error">{error}</Notice>}
          <Button type="submit" variant="primary" busy={busy} disabled={!value.trim()} className="w-full">
            Se connecter
          </Button>
        </form>
      </Card>
    </main>
  );
}
