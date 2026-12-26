"""Tests for the rule-based risk scoring and the risk service API."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "microservices" / "risk-service"
sys.path.insert(0, str(SERVICE))

import scoring  # noqa: E402

FULL = {
    "company_type": "LIMITED",
    "merchant_name": "Örnek Teknoloji Ltd",
    "trade_name": "Örnek Teknoloji Limited Şirketi",
    "mersis_number": "0123456789012345",
    "monthly_revenue": 250000,
    "hosting_vkn": "1234567890",
    "hosting_url": "https://example.com",
    "city": "İstanbul",
    "district": "Kadıköy",
    "address": "Örnek Mahallesi Test Sokak No:1",
    "bkm_number": "BKM123456",
}
REQUIRED_ONLY = {k: FULL[k] for k in (
    "company_type", "merchant_name", "trade_name", "city", "district", "address")}


def score(info):
    return scoring.calculate_risk_score(scoring.evaluate_sources(info))


def test_weights_total_100():
    assert sum(scoring.WEIGHTS.values()) == 100


def test_score_depends_on_the_application():
    assert score(FULL) == (50, "MEDIUM")
    assert score(REQUIRED_ONLY) == (0, "CRITICAL")


@pytest.mark.parametrize("field,value,lost", [
    ("mersis_number", "123", 15),
    ("hosting_vkn", "1234567891", 15),
    ("hosting_url", "http://example.com", 10),
    ("bkm_number", None, 5),
    ("monthly_revenue", 0, 5),
    ("monthly_revenue", 30000, 2),
])
def test_bad_values_lower_the_score(field, value, lost):
    assert score({**FULL, field: value})[0] == 50 - lost


def test_unqueried_sources_never_look_clean():
    sources = scoring.evaluate_sources(FULL)
    by_key = {s["key"]: s for s in sources}
    for key in ("trade_registry", "web_reputation", "fraud_check"):
        assert by_key[key]["status"] == scoring.NOT_CHECKED
        assert by_key[key]["score_contribution"] == 0
    recommendations = scoring.build_recommendations(sources, "MEDIUM")
    assert any("Fraud Database Check" in r for r in recommendations)
    assert not any("Approve with" in r for r in recommendations)


def test_approval_is_suggested_once_every_source_passes():
    sources = [{"source_name": k, "status": scoring.PASSED, "score_contribution": w}
               for k, w in scoring.WEIGHTS.items()]
    value, category = scoring.calculate_risk_score(sources)
    assert (value, category) == (100, "EXCELLENT")
    assert scoring.build_recommendations(sources, category) == [
        "✅ EXCELLENT risk profile - Approve with standard terms"]


@pytest.mark.parametrize("value,expected", [
    ("1234567890", True), ("1234567891", False), ("123456789", False),
    ("12345abcde", False), ("", False), (None, False),
])
def test_vkn(value, expected):
    assert scoring.is_valid_vkn(value) is expected


@pytest.mark.parametrize("value,expected", [
    ("https://example.com/shop", True), ("http://example.com", False),
    ("example.com", False), ("https://", False), ("https://[bad", False), (None, False),
])
def test_https_url(value, expected):
    assert scoring.is_https_url(value) is expected


@pytest.fixture
def service(tmp_path, monkeypatch):
    for module in ("fastapi", "sqlalchemy", "pytesseract", "PIL", "multipart", "httpx"):
        pytest.importorskip(module)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/risk.db")
    for name in ("shared.database", "shared.models", "shared"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("risk_service_main", SERVICE / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def submit(service, info):
    from fastapi.testclient import TestClient
    client = TestClient(service.app)
    person = {"tc_number": "10000000146", "first_name": "Ahmet", "last_name": "Yılmaz",
              "email": "ahmet@example.com", "mobile_phone": "+905551234567"}
    response = client.post("/risk-score", json={"application": {
        "company_info": info, "authorized_person": person, "documents": {}}})
    assert response.status_code == 200
    return client.get(f"/risk-score/{response.json()['application_id']}").json()


def test_api_uses_the_model_only_for_the_summary(service, monkeypatch):
    prompts = []

    def fake_do(self, task):
        prompts.append(task.description)
        return "AI summary"

    monkeypatch.setattr(service.Agent, "do", fake_do)
    result = submit(service, FULL)
    assert (result["status"], result["risk_score"], result["summary"]) == (
        "completed", 50, "AI summary")
    assert "no integration yet" in prompts[0]


def test_api_still_scores_when_the_model_is_down(service, monkeypatch):
    def broken_do(self, task):
        raise ConnectionError("Ollama is not running")

    monkeypatch.setattr(service.Agent, "do", broken_do)
    result = submit(service, REQUIRED_ONLY)
    assert (result["status"], result["risk_score"], result["risk_category"]) == (
        "completed", 0, "CRITICAL")
    assert result["summary"].startswith("Risk score: 0.0/100")
