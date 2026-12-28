/** Client d'API typé à partir du contrat OpenAPI (`npm run api` le régénère). */
import createClient from "openapi-fetch";
import type { components, paths } from "./schema";

const TOKEN_KEY = "vigie.token";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* stockage indisponible : le jeton ne vaudra que pour cette page */
  }
  window.dispatchEvent(new Event("vigie:auth"));
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export const api = createClient<paths>({ baseUrl: "/" });

api.use({
  onRequest({ request }) {
    const token = getToken();
    if (token) request.headers.set("Authorization", `Bearer ${token}`);
    return request;
  },
  async onResponse({ response }) {
    if (response.ok) return response;
    if (response.status === 401) setToken(null);
    let message = `Erreur ${response.status}`;
    try {
      const body = await response.clone().json();
      const detail = body.title ?? body.detail;
      if (typeof detail === "string") message = detail;
      else if (Array.isArray(detail)) {
        message = detail.map((d: { msg?: string }) => d.msg ?? "").join(" ; ");
      }
    } catch {
      /* corps non JSON */
    }
    throw new ApiError(response.status, message);
  },
});

/** Déballe une réponse openapi-fetch : les erreurs sont déjà levées par le middleware. */
export async function unwrap<T>(call: Promise<{ data?: T }>): Promise<T> {
  const { data } = await call;
  return data as T;
}

export type Schemas = components["schemas"];
export type Sensor = Schemas["SensorOut"];
export type Source = Schemas["SourceOut"];
export type Discovered = Schemas["DiscoveredOut"];
export type Observation = Schemas["ObservationOut"];
export type Alert = Schemas["AlertOut"];
export type Mode = Schemas["ModeOut"];
export type Rule = Schemas["RuleOut"];
export type RuleSpec = Schemas["RuleSpec-Input"];
export type Condition = RuleSpec["when"];
export type StateCondition = Schemas["StateCondition"];
export type MeasureCondition = Schemas["MeasureCondition"];
export type SilenceCondition = Schemas["SilenceCondition"];
export type OutdoorTempCondition = Schemas["OutdoorTempCondition"];
export type RainCondition = Schemas["RainCondition"];
export type TimeCondition = Schemas["TimeCondition"];
/** Le serveur renvoie toujours tous les champs ; le schéma les marque optionnels à cause des défauts. */
type DeepRequired<T> = T extends (infer U)[]
  ? DeepRequired<U>[]
  : T extends object
    ? { [K in keyof T]-?: DeepRequired<T[K]> }
    : T;
export type Settings = DeepRequired<Schemas["SettingsOut"]>;
export type State = Schemas["StateOut"];
export type Model = Schemas["ModelOut"];
export type Token = Schemas["TokenOut"];
