"""scripts/add_account.py: ещё один аккаунт Google под префиксом (2.31.1)."""
import importlib.util
from pathlib import Path

import yaml

_spec = importlib.util.spec_from_file_location(
    "add_account", Path(__file__).resolve().parent.parent / "scripts" / "add_account.py")
aa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(aa)

CFG = {"model_list": [
    {"model_name": "gemini-4-carbon", "litellm_params": {"model": "vertex_ai/gemini-4-carbon", "vertex_project": "a"}},
    {"model_name": "gemini-4-carbon-priority", "litellm_params": {
        "model": "vertex_ai/gemini-4-carbon", "vertex_project": "a", "extra_headers": {"X": "priority"}}},
    {"model_name": "gpt", "litellm_params": {"model": "openai/gpt"}},
    {"model_name": "acc2/old", "litellm_params": {"model": "vertex_ai/old"}},
], "general_settings": {"master_key": "sk"}}


def test_add_account_wildcard_and_alias_copies():
    new, _ = aa.add(yaml.safe_load(yaml.safe_dump(CFG)), "acc2", "proj-b", "/k.json")
    by = {m["model_name"]: m["litellm_params"] for m in new["model_list"]}
    assert "acc2/old" not in by
    assert by["acc2/*"] == {"model": "vertex_ai/*", "vertex_location": "global",
                            "vertex_project": "proj-b", "vertex_credentials": "/k.json"}
    pr = by["acc2/gemini-4-carbon-priority"]
    assert pr["vertex_project"] == "proj-b" and pr["extra_headers"] == {"X": "priority"}
    assert "acc2/gemini-4-carbon" not in by and "acc2/gpt" not in by
    # Основные модели не тронуты.
    assert by["gemini-4-carbon-priority"]["vertex_project"] == "a"
    assert new["general_settings"]["master_key"] == "sk"


def test_add_account_main_writes_backup(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(CFG), encoding="utf-8")
    assert aa.main(["x", str(p), "acc2/", "proj-b", "/k.json"]) == 0
    assert list(tmp_path.glob("config.yaml.bak-*"))
    assert any(m["model_name"] == "acc2/*" for m in yaml.safe_load(p.read_text())["model_list"])


def test_add_account_refuses_shared_login_file():
    import pytest
    cfg = {"model_list": [{"model_name": "gemini-4-carbon", "litellm_params": {
        "model": "vertex_ai/gemini-4-carbon", "vertex_credentials": "/k.json"}}]}
    with pytest.raises(SystemExit, match="уже занят"):
        aa.add(cfg, "acc2/", "proj-b", "/k.json")


def test_add_account_own_bucket():
    new, _ = aa.add(yaml.safe_load(yaml.safe_dump(CFG)), "acc2/", "proj-b", "/k.json", bucket="b-bucket")
    by = {m["model_name"]: m["litellm_params"] for m in new["model_list"]}
    assert by["acc2/*"]["gcs_bucket_name"] == "b-bucket"
    assert by["acc2/gemini-4-carbon-priority"]["gcs_bucket_name"] == "b-bucket"
    assert "gcs_bucket_name" not in by["gemini-4-carbon"]
