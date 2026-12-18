/** Flux temps réel (SSE) lu par `fetch`, ce qui permet de poser l'en-tête d'authentification. */
import { getToken } from "../api/client";

export type LiveEvent = { type: string; [key: string]: unknown };

export function subscribe(onEvent: (event: LiveEvent) => void): () => void {
  const controller = new AbortController();
  let stopped = false;

  async function run(): Promise<void> {
    while (!stopped) {
      try {
        const response = await fetch("/api/v1/stream", {
          headers: { Authorization: `Bearer ${getToken() ?? ""}` },
          signal: controller.signal,
        });
        if (!response.ok || !response.body) throw new Error(String(response.status));
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += value;
          const frames = buffer.split("\n\n");
          buffer = frames.pop() ?? "";
          for (const frame of frames) {
            const line = frame.split("\n").find((l) => l.startsWith("data: "));
            if (line) onEvent(JSON.parse(line.slice(6)) as LiveEvent);
          }
        }
      } catch {
        /* coupure réseau : nouvelle tentative ci-dessous */
      }
      if (!stopped) await new Promise((resolve) => setTimeout(resolve, 3000));
    }
  }

  void run();
  return () => {
    stopped = true;
    controller.abort();
  };
}
