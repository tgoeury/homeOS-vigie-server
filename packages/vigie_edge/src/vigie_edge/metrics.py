"""Métriques Prometheus exposées sur /metrics."""

from prometheus_client import Counter, Gauge, Histogram

EVENTS = Counter("vigie_events_total", "Transitions enregistrées", ["origin"])
INFERENCE_SECONDS = Histogram(
    "vigie_inference_seconds",
    "Durée features + score d'une observation",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 1.0),
)
SCORE = Histogram("vigie_score", "Score p des observations", buckets=[i / 10 for i in range(1, 11)])
ALERTS = Counter("vigie_alerts_total", "Alertes créées", ["reason"])
LABELS = Counter("vigie_labels_total", "Labels reçus", ["value", "source"])
ALERT_RESPONSE_SECONDS = Histogram(
    "vigie_alert_response_seconds",
    "Délai entre l'envoi d'une alerte et sa réponse",
    buckets=(30, 60, 120, 300, 600, 1800, 3600, 14400),
)
SOURCE_LAST_SEEN = Gauge(
    "vigie_source_last_seen_timestamp", "Dernier point reçu d'une source", ["source"]
)
SOURCE_UP = Gauge("vigie_source_up", "1 si la source répond", ["source"])
NOTIFY_FAILURES = Counter("vigie_notify_failures_total", "Échecs d'envoi au chat", ["connector"])
