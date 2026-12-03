"""
Открыть через прокси ВСЕ модели Google основного аккаунта (2.31.6).

    python3 scripts/google_all.py /путь/к/config.yaml

Добавляет в конец model_list общую запись «*» → «vertex_ai/*» с проектом и
входом основного аккаунта (из litellm_settings): любое имя модели, которого
нет в конфиге поштучно, уходит в Vertex — gemini-…, gemma-…, imagen-…, veo-….
Прописанные поштучно модели (с их регионом и заголовками) важнее шаблона.
Видео Veo живёт не в «global», а в us-central1 и в /v1/models шаблон его не
раскрывает, — для Veo добавляются отдельные записи (вызов: POST /v1/videos).
TaleEngine из раскрытого шаблона показывает только модели Google.
Старый файл — рядом, config.yaml.bak-ГГГГММДД-ЧЧММСС.
"""
from __future__ import annotations

import shutil
import sys
import time


# Veo, которые Google показывает проекту в Model Garden (publishers/google/models,
# проверено 03.12.2026). Старые (2.0, 3.0, preview) там уже не числятся.
VEO = ("veo-3.1-generate-001", "veo-3.1-fast-generate-001", "veo-3.1-lite-generate-001")
VEO_LOCATION = "us-central1"


def add_catch_all(cfg: dict, location: str = "global") -> tuple[dict, str]:
    ls = cfg.get("litellm_settings") or {}
    if not ls.get("vertex_project"):
        raise SystemExit("В litellm_settings нет vertex_project основного аккаунта — откуда брать проект?")
    entry = {"model_name": "*", "litellm_params": {
        "model": "vertex_ai/*", "vertex_project": ls["vertex_project"], "vertex_location": location}}
    if ls.get("vertex_credentials"):
        entry["litellm_params"]["vertex_credentials"] = ls["vertex_credentials"]
    # Записи Veo, которые раньше ставил этот скрипт, но которых больше нет в VEO, — убираем.
    models = [m for m in (cfg.get("model_list") or []) if m.get("model_name") != "*" and not (
        str(m.get("model_name", "")).startswith("veo-") and m.get("model_name") not in VEO
        and (m.get("model_info") or {}).get("mode") == "video_generation")]
    have = {m.get("model_name") for m in models}
    veo = []
    for name in VEO:
        if name in have:
            continue
        p = {"model": "vertex_ai/" + name, "vertex_project": ls["vertex_project"], "vertex_location": VEO_LOCATION}
        if ls.get("vertex_credentials"):
            p["vertex_credentials"] = ls["vertex_credentials"]
        veo.append({"model_name": name, "litellm_params": p, "model_info": {"mode": "video_generation"}})
    msg = f"«*» → все модели Vertex проекта {ls['vertex_project']}; видео Veo: {len(veo)} записей ({VEO_LOCATION})"
    return dict(cfg, model_list=models + veo + [entry]), msg


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    path = argv[1]
    try:
        import yaml
    except ImportError:
        print("Нужен PyYAML: apt-get install -y python3-yaml")
        return 1
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    new, msg = add_catch_all(cfg)
    backup = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(new, fh, allow_unicode=True, sort_keys=False, default_flow_style=False)
    print(msg)
    print(f"Готово. Старый файл: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
