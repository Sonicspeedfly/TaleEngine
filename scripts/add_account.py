"""
Подключить ещё один аккаунт Google к LiteLLM-прокси под префиксом (2.31.1).

    python3 scripts/add_account.py /путь/к/config.yaml acc2/ ID-проекта /путь/к/ключу.json [бакет]

Что делает:
  * убирает прежние записи с этим префиксом;
  * добавляет шаблон «acc2/*» → «vertex_ai/*» с проектом и ключом аккаунта:
    «acc2/gemini-4-carbon» уходит в gemini-4-carbon этого аккаунта;
  * для псевдонимов Vertex (имя ≠ id модели: «…-priority», nano-banana,
    эмбеддинги) добавляет копии «acc2/<имя>» — шаблон их не найдёт;
  * бакет (необязательно) — своё хранилище файлов аккаунта в ЕГО проекте
    (gcs_bucket_name у каждой записи): общий GCS_BUCKET_NAME прокси лежит в
    чужом проекте, и второй аккаунт получает 403 storage.objects.create;
  * старый файл — рядом, config.yaml.bak-ГГГГММДД-ЧЧММСС.
Ключ — JSON сервисного аккаунта или файл входа gcloud
(CLOUDSDK_CONFIG=/root/.gcloud-acc2 gcloud auth application-default login).
"""
from __future__ import annotations

import copy
import shutil
import sys
import time


def add(cfg: dict, prefix: str, project: str, creds: str, location: str = "global",
        bucket: str = "") -> tuple[dict, list[str]]:
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    models = [m for m in (cfg.get("model_list") or [])
              if not str(m.get("model_name") or "").startswith(prefix)]
    acc = {"vertex_project": project, "vertex_credentials": creds}
    if bucket:
        acc["gcs_bucket_name"] = bucket
    # Один файл входа на два аккаунта — беда (2.31.4): вход второго аккаунта
    # затирает файл первого, и модели первого получают 403 PERMISSION_DENIED.
    users = [str(m.get("model_name")) for m in models
             if (m.get("litellm_params") or {}).get("vertex_credentials") == creds]
    if users or (cfg.get("litellm_settings") or {}).get("vertex_credentials") == creds:
        raise SystemExit(f"Файл входа {creds} уже занят другими моделями ({', '.join(users[:3]) or 'litellm_settings'}). "
                         "Возьмите для этого аккаунта отдельный файл, например CLOUDSDK_CONFIG=/root/.gcloud-<имя>.")
    added = [{"model_name": prefix + "*",
              "litellm_params": {"model": "vertex_ai/*", "vertex_location": location, **acc}}]
    log = [f"  {prefix}*: все модели Vertex проекта {project}"]
    for m in models:
        name = str(m.get("model_name") or "")
        p = m.get("litellm_params") or {}
        model = str(p.get("model") or "")
        if not model.startswith("vertex_ai/") or "*" in name or model == "vertex_ai/" + name:
            continue
        q = copy.deepcopy(p)
        q.update(acc)
        added.append({"model_name": prefix + name, "litellm_params": q})
        log.append(f"  {prefix}{name}: копия псевдонима")
    return dict(cfg, model_list=models + added), log


def main(argv: list[str]) -> int:
    if len(argv) < 5:
        print(__doc__)
        return 2
    path, prefix, project, creds = argv[1:5]
    bucket = argv[5] if len(argv) > 5 else ""
    try:
        import yaml
    except ImportError:
        print("Нужен PyYAML: apt-get install -y python3-yaml")
        return 1
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    new, log = add(cfg, prefix, project, creds, bucket=bucket)
    backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(new, fh, allow_unicode=True, sort_keys=False, default_flow_style=False)
    print("\n".join(log))
    print(f"Готово. Старый файл: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
