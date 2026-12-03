"""Все модели Google основного аккаунта: шаблон «*» в прокси и фильтр в TaleEngine (2.31.6)."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "google_all", Path(__file__).resolve().parent.parent / "scripts" / "google_all.py")
ga = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ga)


def test_catch_all_uses_main_project_and_goes_last():
    cfg = {"model_list": [{"model_name": "gemini-4-carbon", "litellm_params": {"model": "vertex_ai/gemini-4-carbon"}},
                          {"model_name": "*", "litellm_params": {"model": "vertex_ai/*"}}],
           "litellm_settings": {"vertex_project": "main-p", "vertex_credentials": "/m.json"}}
    new, _ = ga.add_catch_all(cfg)
    names = [m["model_name"] for m in new["model_list"]]
    assert names[0] == "gemini-4-carbon" and names[-1] == "*"
    veo = [m for m in new["model_list"] if m["model_name"].startswith("veo-")]
    assert len(veo) == len(ga.VEO) and all(m["litellm_params"]["vertex_location"] == "us-central1" for m in veo)
    assert veo[0]["litellm_params"]["vertex_credentials"] == "/m.json"
    # Повторный запуск не плодит записи.
    again, _ = ga.add_catch_all(new)
    assert len(again["model_list"]) == len(new["model_list"])
    assert new["model_list"][-1]["litellm_params"] == {
        "model": "vertex_ai/*", "vertex_project": "main-p", "vertex_location": "global", "vertex_credentials": "/m.json"}


def test_catch_all_needs_project():
    with pytest.raises(SystemExit):
        ga.add_catch_all({"model_list": []})


async def test_model_list_shows_only_google_from_catch_all(monkeypatch):
    import httpx

    from backend import settings_service

    class FakeResp:
        status_code = 200

        def __init__(self, url):
            self.url = url

        def raise_for_status(self):
            pass

        def json(self):
            if self.url.endswith("/model/info"):
                return {"data": [{"model_name": "gemini-4-carbon"}, {"model_name": "my-alias"}, {"model_name": "*"}]}
            return {"data": [{"id": i} for i in (
                "gemini-4-carbon", "my-alias", "gemini-2.5-pro", "gemma-3-27b-it", "imagen-4.0-generate-001",
                "veo-3.0-generate-001", "text-embedding-005", "claude-fable-5-2@default", "zai-org/glm-5-maas",
                "meta/llama-4-maverick")]}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            return FakeResp(url)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    got = await settings_service.fetch_proxy_models({"base_url": "http://p:4000", "api_key": "",
                                                      "accounts": [{"name": "Основной", "prefix": ""}]})
    assert got == ["gemini-4-carbon", "my-alias", "gemini-2.5-pro", "gemma-3-27b-it", "imagen-4.0-generate-001",
                   "veo-3.0-generate-001", "text-embedding-005"]


def test_stale_veo_entries_removed():
    cfg = {"model_list": [{"model_name": "veo-2.0-generate-001", "litellm_params": {"model": "vertex_ai/veo-2.0-generate-001"},
                           "model_info": {"mode": "video_generation"}}],
           "litellm_settings": {"vertex_project": "main-p"}}
    new, _ = ga.add_catch_all(cfg)
    names = [m["model_name"] for m in new["model_list"]]
    assert "veo-2.0-generate-001" not in names and set(ga.VEO) <= set(names)
