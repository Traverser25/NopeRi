"""
Offline tests for session handling, AI provider routing and AI scoring retries.
No network: every HTTP call is faked.

Run:  pytest tests/test_core.py -v
"""
import base64
import json
import time
from types import SimpleNamespace

import pytest

import apply_agent
import src.client.job_classifier as job_classifier
import src.client.session_manager as session_manager
import src.utils.config_manager as config_manager
from src.client.job_classifier import JobFilterPipeline2
from src.client.naukri_client import NaukriLoginClient
from src.exceptions.exceptions import NaukriAuthError
from src.models.models import NaukriSession
from src.utils.config_manager import ConfigManager, DEFAULT_CONFIG, _deep_merge


def make_cfg(tmp_path, monkeypatch, **overrides):
    monkeypatch.setattr(config_manager, "CONFIG_PATH", tmp_path / "config.json")
    cfg = ConfigManager()
    cfg._config = _deep_merge(DEFAULT_CONFIG, overrides)
    cfg._veto = {"titles": [], "companies": []}
    return cfg


def jwt(exp: float) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{body}.sig"


def client_with_token(token):
    c = object.__new__(NaukriLoginClient)
    c.naukri_session = NaukriSession(bearer_token=token, cookies={}) if token is not None else None
    c.profile_id = None
    return c


# ── AI provider routing ──────────────────────────────────────────────────────

def test_gemini_provider_routes_to_ai_studio(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, monkeypatch, ai={"provider": "gemini"})
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    assert cfg.get_ai_url().startswith("https://generativelanguage.googleapis.com/")
    assert cfg.get_ai_key() == "g-key"
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    assert cfg.get_ai_key() == "google-key"


def test_other_providers_unchanged(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, monkeypatch, ai={"provider": "openrouter"})
    assert "openrouter.ai" in cfg.get_ai_url()
    cfg._config["ai"]["provider"] = "openai"
    assert "api.openai.com" in cfg.get_ai_url()


# ── Token expiry ─────────────────────────────────────────────────────────────

def test_token_expiry_from_jwt():
    assert client_with_token(jwt(time.time() + 3600)).is_token_expired() is False
    assert client_with_token(jwt(time.time() + 60)).is_token_expired(buffer_seconds=300) is True
    assert client_with_token(jwt(time.time() - 10)).is_token_expired() is True


def test_unreadable_token_is_not_treated_as_expired():
    assert client_with_token("not-a-jwt").is_token_expired() is False
    assert client_with_token(None).is_token_expired() is True
    assert client_with_token("").is_token_expired() is True


def test_is_authenticated_false_when_dashboard_rejects(monkeypatch):
    c = client_with_token(jwt(time.time() + 3600))
    def reject(self):
        raise NaukriAuthError("401")
    monkeypatch.setattr(NaukriLoginClient, "fetch_profile_id", reject)
    assert c.is_authenticated() is False
    monkeypatch.setattr(NaukriLoginClient, "fetch_profile_id", lambda self: "pid")
    assert c.is_authenticated() is True


# ── Session reuse ────────────────────────────────────────────────────────────

class FakeClient:
    instances = []

    def __init__(self, username="", password="", authed=True):
        self.username, self.password, self.authed = username, password, authed
        self.logins = 0
        self.profile_id = None
        self.session = SimpleNamespace(cookies={"nauk_at": "fresh-at", "nauk_rt": "fresh-rt"})
        FakeClient.instances.append(self)

    @classmethod
    def from_browser_cookies(cls, at, rt=""):
        return cls(authed=(at == "good-at"))

    def is_authenticated(self):
        return self.authed

    def login(self):
        self.logins += 1


@pytest.fixture
def fake_client(monkeypatch):
    FakeClient.instances = []
    monkeypatch.setattr(session_manager, "NaukriLoginClient", FakeClient)
    monkeypatch.setenv("NAUKRI_USERNAME", "user@example.com")
    monkeypatch.setenv("PASSWORD", "pw")
    return FakeClient


def test_get_client_resumes_working_session(tmp_path, monkeypatch, fake_client):
    cfg = make_cfg(tmp_path, monkeypatch, session={"nauk_at": "good-at"})
    client, how = session_manager.get_client(cfg)
    assert how == "resumed" and client.logins == 0
    assert not (tmp_path / "config.json").exists()  # nothing to save


def test_get_client_logs_in_and_saves_when_session_dead(tmp_path, monkeypatch, fake_client):
    cfg = make_cfg(tmp_path, monkeypatch, session={"nauk_at": "dead-at"})
    client, how = session_manager.get_client(cfg)
    assert how == "login" and client.logins == 1
    saved = json.loads((tmp_path / "config.json").read_text())
    assert saved["session"] == {"nauk_at": "fresh-at", "nauk_rt": "fresh-rt"}


def test_get_client_without_session_or_credentials_raises(tmp_path, monkeypatch, fake_client):
    monkeypatch.delenv("NAUKRI_USERNAME")
    cfg = make_cfg(tmp_path, monkeypatch)
    with pytest.raises(NaukriAuthError):
        session_manager.get_client(cfg)


def test_relogin_needs_credentials(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, monkeypatch)
    with pytest.raises(NaukriAuthError):
        session_manager.relogin(FakeClient(username="", password=""), cfg)
    c = FakeClient(username="u", password="p")
    c.profile_id = "stale"
    session_manager.relogin(c, cfg)
    assert c.logins == 1 and c.profile_id is None


# ── Search argument order (was: experience passed as page, page as job_age) ──

def test_fetch_jobs_passes_search_args_by_name(monkeypatch):
    calls = []

    class FakeJC:
        def search_jobs(self, keyword, location="", page=2, job_age=3, experience=2, **kw):
            calls.append(dict(keyword=keyword, location=location, page=page, job_age=job_age, experience=experience))
            return []

    monkeypatch.setattr(apply_agent.time, "sleep", lambda s: None)
    config = {"queries": [{"keyword": "python", "location": "Pune"}],
              "search": {"job_age": 7, "pages_per_query": 1},
              "profile": {"experience_years": 4}}
    apply_agent._fetch_jobs(FakeJC(), config)
    assert calls == [dict(keyword="python", location="Pune", page=1, job_age=7, experience=4)]


# ── AI scoring retries + cache ───────────────────────────────────────────────

def ai_reply(scores: dict, status=200):
    body = {"choices": [{"message": {"content": "```json\n" + json.dumps(scores) + "\n```"}}]}
    return SimpleNamespace(status_code=status, text=json.dumps(body), json=lambda: body)


def http(status):
    return SimpleNamespace(status_code=status, text="err", json=lambda: {})


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(JobFilterPipeline2, "_load_cache", lambda self: {})
    monkeypatch.setattr(JobFilterPipeline2, "_save_cache", lambda self: None)
    monkeypatch.setattr(job_classifier.time, "sleep", lambda s: None)
    return JobFilterPipeline2(config_manager=cfg)


def fake_post(monkeypatch, replies):
    calls = []
    def post(*a, **kw):
        calls.append(1)
        r = replies[min(len(calls), len(replies)) - 1]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(job_classifier.requests, "post", post)
    return calls


JOBS = [{"job_id": "j1", "title": "Python Developer", "company": "Acme"}]


def test_ai_retries_rate_limit_then_succeeds(pipeline, monkeypatch):
    calls = fake_post(monkeypatch, [http(429), http(503), ai_reply({"0": {"score": 88, "reason": "fit"}})])
    out = pipeline.ai_score_batch([dict(j) for j in JOBS])
    assert len(calls) == 3 and out[0]["ai_score"] == 88
    assert pipeline.cache["j1"]["score"] == 88


def test_ai_retries_timeout(pipeline, monkeypatch):
    calls = fake_post(monkeypatch, [job_classifier.requests.Timeout("slow"), ai_reply({"0": {"score": 70, "reason": "ok"}})])
    assert pipeline.ai_score_batch([dict(j) for j in JOBS])[0]["ai_score"] == 70
    assert len(calls) == 2


def test_ai_bad_key_is_not_retried(pipeline, monkeypatch):
    calls = fake_post(monkeypatch, [http(401)])
    pipeline.ai_score_batch([dict(j) for j in JOBS])
    assert len(calls) == 1


def test_failed_scoring_is_not_cached(pipeline, monkeypatch):
    calls = fake_post(monkeypatch, [http(503)])
    out = pipeline.ai_score_batch([dict(j) for j in JOBS])
    assert len(calls) == JobFilterPipeline2.AI_ATTEMPTS
    assert out[0]["ai_score"] == 0
    assert "j1" not in pipeline.cache  # gets another chance next run


# ── Questionnaire common Q&A when skip_ai is enabled ─────────────────────────

def test_questionnaire_common_qa_used_when_skip_ai(tmp_path, monkeypatch):
    from src.client.questionnaire_ai import QuestionnaireAI

    cfg = make_cfg(
        tmp_path, monkeypatch,
        questionnaire={
            "skip_ai": True,
            "common_qa": [{"question": "node.js", "answer": "Yes"}],
        },
    )
    monkeypatch.setenv("OPEN_API_KEY", "test-key")  # would enable AI if not skipped
    qa = QuestionnaireAI(cfg, cache_path=tmp_path / "qa_cache.json")
    called = []
    monkeypatch.setattr(qa, "_ai_batch", lambda *a, **k: called.append(1) or {})

    out = qa.answer([{
        "questionId": "q1",
        "questionName": "Do you have experience with Node.js?",
        "questionType": "choice",
        "answerOption": {"1": "Yes", "2": "No"},
    }])
    assert out == {"q1": ["1"]}
    assert called == []  # skip_ai prevents AI calls but common_qa still resolves


# ── Apply pacing ─────────────────────────────────────────────────────────────

def test_apply_pause_uses_config_and_defaults(monkeypatch):
    monkeypatch.setattr(apply_agent.random, "uniform", lambda a, b: b)
    assert apply_agent._apply_pause({"apply": {"delay_seconds": 8, "jitter_seconds": 4}}) == 12
    assert apply_agent._apply_pause({}) == 12
    assert apply_agent._apply_pause({"apply": {"delay_seconds": 0, "jitter_seconds": 0}}) == 0
