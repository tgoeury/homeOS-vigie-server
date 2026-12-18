/** Requêtes partagées entre les pages. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { Schemas, Settings } from "./client";

export const keys = {
  state: ["state"] as const,
  alerts: ["alerts"] as const,
  sources: ["sources"] as const,
  sensors: ["sensors"] as const,
  triage: ["triage"] as const,
  rules: ["rules"] as const,
  modes: ["modes"] as const,
  model: ["model"] as const,
  settings: ["settings"] as const,
  tokens: ["tokens"] as const,
};

export const useAppState = () =>
  useQuery({ queryKey: keys.state, queryFn: () => unwrap(api.GET("/api/v1/state")), refetchInterval: 30_000 });

export const useAlerts = () =>
  useQuery({
    queryKey: keys.alerts,
    queryFn: () => unwrap(api.GET("/api/v1/alerts", { params: { query: { limit: 30 } } })),
  });

export const useSources = () =>
  useQuery({ queryKey: keys.sources, queryFn: () => unwrap(api.GET("/api/v1/sources")), refetchInterval: 15_000 });

export const useSensors = () =>
  useQuery({ queryKey: keys.sensors, queryFn: () => unwrap(api.GET("/api/v1/sensors")) });

export const useModes = () =>
  useQuery({ queryKey: keys.modes, queryFn: () => unwrap(api.GET("/api/v1/modes")) });

export const useRules = () =>
  useQuery({ queryKey: keys.rules, queryFn: () => unwrap(api.GET("/api/v1/rules")) });

export const useSettings = () =>
  useQuery({ queryKey: keys.settings, queryFn: async () => (await unwrap(api.GET("/api/v1/settings"))) as Settings });

/** Invalide tout ce qui dépend de l'état du logement. */
export function useRefreshAll() {
  const client = useQueryClient();
  return () => client.invalidateQueries();
}

export function useAnswerAlert() {
  const refresh = useRefreshAll();
  return useMutation({
    mutationFn: ({ id, value }: { id: number; value: Schemas["LabelValue"] | null }) =>
      unwrap(api.POST("/api/v1/alerts/{alert_id}/answer", { params: { path: { alert_id: id } }, body: { value } })),
    onSuccess: refresh,
  });
}

export function useToggleMode() {
  const refresh = useRefreshAll();
  return useMutation({
    mutationFn: async ({ id, active, durationS }: { id: number; active: boolean; durationS?: number | null }) =>
      active
        ? unwrap(
            api.POST("/api/v1/modes/{mode_id}/activate", {
              params: { path: { mode_id: id } },
              body: { duration_s: durationS ?? null },
            }),
          )
        : unwrap(api.POST("/api/v1/modes/{mode_id}/deactivate", { params: { path: { mode_id: id } } })),
    onSuccess: refresh,
  });
}
