"""Statistical anomaly detection on numeric fields.

Each numeric field's recent values (from the storage layer) form a baseline;
a fresh value more than 3 standard deviations from the mean is flagged.
Anomalies alert humans but do not quarantine by themselves — the fill-rate
and missing-field checks own that decision.
"""

from __future__ import annotations

from spiderforge.contracts.models import Anomaly, FieldType, ScrapedRecord, SiteConfig
from spiderforge.ports import StorageRepository

_Z_THRESHOLD = 3.0
_NUMERIC_TYPES = {FieldType.INT, FieldType.FLOAT, FieldType.PRICE_CENTS}


def z_score(value: float, mean: float, std: float) -> float | None:
    if std == 0:
        return None  # no variance -> no information
    return (value - mean) / std


async def detect_numeric_anomalies(
    records: list[ScrapedRecord],
    config: SiteConfig,
    storage: StorageRepository,
) -> list[Anomaly]:
    anomalies: list[Anomaly] = []
    for field in config.fields:
        if field.type not in _NUMERIC_TYPES:
            continue
        stats = await storage.recent_numeric_stats(config.slug, field.name)
        if stats is None or stats[2] < 10:
            continue  # not enough history for a meaningful baseline
        mean, std, _ = stats
        for record in records:
            value = record.payload.get(field.name)
            if value is None or isinstance(value, bool):
                continue
            z = z_score(float(value), mean, std)
            if z is not None and abs(z) > _Z_THRESHOLD:
                anomalies.append(
                    Anomaly(
                        field=field.name,
                        description=f"value {value} is {abs(z):.1f} sigma from mean",
                        observed=float(value),
                        expected_mean=mean,
                        z_score=z,
                    )
                )
    return anomalies
