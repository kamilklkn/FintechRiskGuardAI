"""Rule-based merchant risk scoring.

The score comes only from what can be checked in the application itself. Sources
that have no integration yet contribute 0 points and are reported as not checked,
so a missing lookup can never look like a clean record.
"""
from typing import List, Optional, Tuple
from urllib.parse import urlparse

# Maximum points per source (total: 100)
WEIGHTS = {
    "mersis": 15,
    "tax_office": 15,
    "trade_registry": 10,
    "bkm": 10,
    "web_reputation": 15,
    "website": 10,
    "fraud_check": 20,
    "financial_health": 5,
}

PASSED = "passed"            # checked, no problem found
FAILED = "failed"            # checked, value is invalid
MISSING = "missing"          # applicant did not provide the value
NOT_CHECKED = "not_checked"  # needs an external source that is not integrated


def is_valid_mersis(value: Optional[str]) -> bool:
    """MERSIS numbers have exactly 16 digits."""
    value = (value or "").strip()
    return len(value) == 16 and value.isascii() and value.isdigit()


def is_valid_vkn(value: Optional[str]) -> bool:
    """Validate a 10-digit Turkish tax number (VKN) including its check digit."""
    value = (value or "").strip()
    if len(value) != 10 or not (value.isascii() and value.isdigit()):
        return False
    total = 0
    for i, digit in enumerate(value[:9]):
        shifted = (int(digit) + 9 - i) % 10
        if shifted:
            total += (shifted * 2 ** (9 - i)) % 9 or 9
    return (10 - total % 10) % 10 == int(value[9])


def is_https_url(value: Optional[str]) -> bool:
    """Check that the value is an https URL with a real-looking host name."""
    try:
        parsed = urlparse((value or "").strip())
        host = parsed.hostname or ""
    except ValueError:
        return False
    return parsed.scheme == "https" and "." in host.strip(".")


def _source(key: str, name: str, url: str, status: str, data: str, impact: str,
            points: float = 0) -> dict:
    return {
        "key": key,
        "source_name": name,
        "source_url": url,
        "status": status,
        "data_found": data,
        "risk_impact": impact,
        "score_contribution": float(points),
    }


def _check_value(key: str, name: str, url: str, label: str, value: Optional[str],
                 valid: bool) -> dict:
    if not (value or "").strip():
        return _source(key, name, url, MISSING, f"{label} not provided",
                       "NEGATIVE - Missing information")
    if not valid:
        return _source(key, name, url, FAILED, f"{label} is not valid",
                       "NEGATIVE - Invalid information")
    return _source(key, name, url, PASSED,
                   f"{label} format is valid (not confirmed at the source)",
                   "POSITIVE - Valid format", WEIGHTS[key])


def _check_bkm(value: Optional[str]) -> dict:
    name, url = "BKM Database", "https://bkm.com.tr"
    if not (value or "").strip():
        return _source("bkm", name, url, MISSING, "BKM number not provided",
                       "NEGATIVE - Missing information")
    # There is no public format to validate, so a declared number earns half.
    return _source("bkm", name, url, NOT_CHECKED,
                   "BKM number declared, membership not queried",
                   "NEUTRAL - Not verified", WEIGHTS["bkm"] / 2)


def _check_revenue(revenue: Optional[float]) -> dict:
    name, url = "Financial Analysis", "Internal"
    if revenue is None:
        return _source("financial_health", name, url, MISSING,
                       "Monthly revenue not provided", "NEGATIVE - Missing information")
    data = f"Declared monthly revenue: {revenue:,.2f} TL"
    if revenue <= 0:
        return _source("financial_health", name, url, FAILED, data,
                       "NEGATIVE - No revenue")
    if revenue > 100_000:
        level, points = "POSITIVE - Strong", 5
    elif revenue > 50_000:
        level, points = "POSITIVE - Good", 4
    elif revenue > 20_000:
        level, points = "NEUTRAL - Moderate", 3
    else:
        level, points = "NEGATIVE - Weak", 1
    return _source("financial_health", name, url, PASSED, data, level, points)


def _not_integrated(key: str, name: str, url: str) -> dict:
    return _source(key, name, url, NOT_CHECKED, "Not queried: no integration yet",
                   "UNKNOWN - Manual check required")


def evaluate_sources(company_info: dict) -> List[dict]:
    """Evaluate every risk source for the given company information."""
    mersis = company_info.get("mersis_number")
    vkn = company_info.get("hosting_vkn")
    website = company_info.get("hosting_url")
    return [
        _check_value("mersis", "MERSIS Registry", "https://mersis.gov.tr",
                     "MERSIS number", mersis, is_valid_mersis(mersis)),
        _check_value("tax_office", "Tax Office Records", "https://ivd.gib.gov.tr",
                     "Tax number (VKN)", vkn, is_valid_vkn(vkn)),
        _not_integrated("trade_registry", "Trade Registry", "https://ticaret.gov.tr"),
        _check_bkm(company_info.get("bkm_number")),
        _not_integrated("web_reputation", "Web Reputation Check", "Multiple sources"),
        _check_value("website", "Website Verification", website or "N/A",
                     "HTTPS website address", website, is_https_url(website)),
        _not_integrated("fraud_check", "Fraud Database Check", "Internal databases"),
        _check_revenue(company_info.get("monthly_revenue")),
    ]


def calculate_risk_score(sources: List[dict]) -> Tuple[float, str]:
    """Return the 0-100 score (higher is better) and its risk category."""
    score = min(100.0, max(0.0, sum(s["score_contribution"] for s in sources)))
    if score >= 80:
        category = "EXCELLENT"
    elif score >= 60:
        category = "LOW"
    elif score >= 40:
        category = "MEDIUM"
    elif score >= 20:
        category = "HIGH"
    else:
        category = "CRITICAL"
    return score, category


def build_recommendations(sources: List[dict], risk_category: str) -> List[str]:
    """Turn the source results into action items."""
    def names(status: str) -> str:
        return ", ".join(s["source_name"] for s in sources if s["status"] == status)

    recommendations = []
    if names(FAILED):
        recommendations.append(f"❌ Invalid information, ask for a correction: {names(FAILED)}")
    if names(MISSING):
        recommendations.append(f"ℹ️ Request the missing information: {names(MISSING)}")
    if names(NOT_CHECKED):
        recommendations.append(
            f"⚠️ Do not approve before checking these manually: {names(NOT_CHECKED)}")

    if risk_category in ("HIGH", "CRITICAL"):
        recommendations.append(f"❌ {risk_category} risk - Requires manual review or reject")
    elif not names(NOT_CHECKED) and not names(FAILED):
        recommendations.append({
            "EXCELLENT": "✅ EXCELLENT risk profile - Approve with standard terms",
            "LOW": "✅ LOW risk profile - Approve with standard monitoring",
            "MEDIUM": "⚠️ MEDIUM risk - Approve with enhanced monitoring",
        }[risk_category])
    return recommendations


def build_summary(sources: List[dict], risk_score: float, risk_category: str) -> str:
    """Plain summary of the findings, used when the language model is unavailable."""
    lines = [f"Risk score: {risk_score:.1f}/100 ({risk_category})."]
    lines += [f"{s['source_name']}: {s['data_found']}." for s in sources]
    return "\n".join(lines)
