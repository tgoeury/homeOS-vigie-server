"""vigie_core — bibliothèque partagée de vigie.

Pure : aucune E/S, aucune base, aucun réseau. C'est la seule implémentation des
features, utilisée à l'identique par l'edge (inférence) et par le lab (entraînement).
"""

from vigie_core.types import LabelValue, ObservationKind, SensorKind, SensorRole

__all__ = ["LabelValue", "ObservationKind", "SensorKind", "SensorRole"]
__version__ = "0.1.0"
