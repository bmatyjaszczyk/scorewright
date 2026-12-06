"""Certifications as fixed tiers: the same evidence always earns the same score."""

from __future__ import annotations

from scorewright.domain import Product
from scorewright.scoring.config import CertificationsConfig, CertificationTier


def _matches(tier: CertificationTier, cert: str) -> bool:
    return any(p.search(cert) for p in tier.compiled)


def certification_score(
    product: Product, cfg: CertificationsConfig
) -> tuple[float, dict[str, object]]:
    """The first tier the product reaches, plus a bonus for each further programme in tiers
    that count as programmes, capped at 100."""
    for tier in cfg.tiers:
        hits = [c for c in product.certifications if _matches(tier, c)]
        if hits or (tier.third_party_tested and product.third_party_tested):
            programmes = [
                c
                for c in product.certifications
                if any(t.counts_as_programme and _matches(t, c) for t in cfg.tiers)
            ]
            bonus = cfg.extra_programme_bonus * max(0, len(programmes) - 1)
            return min(100.0, tier.score + bonus), {
                "tier": tier.name,
                "matched": hits,
                "programmes": len(programmes),
            }
    return cfg.none_score, {"tier": "none", "matched": [], "programmes": 0}
