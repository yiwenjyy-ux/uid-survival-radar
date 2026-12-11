"""UID Survival Radar — deregistration-risk warnings for Bittensor miners.

Read-only by design: no wallet, no signing, no keys. Data comes from the
free metagraph.sh API (or offline fixtures captured from it).
"""

from .data import (
    MetagraphedClient,
    RadarDataError,
    TaoStatsClient,
    load_fixture,
    save_fixture,
)
from .models import BurnPoint, Hyperparams, Neuron, SubnetSnapshot

__version__ = "0.1.0"

__all__ = [
    "BurnPoint",
    "Hyperparams",
    "MetagraphedClient",
    "Neuron",
    "RadarDataError",
    "SubnetSnapshot",
    "TaoStatsClient",
    "load_fixture",
    "save_fixture",
    "__version__",
]
