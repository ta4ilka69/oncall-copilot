"""Формулировки карточки для дежурного: без служебного «T», режимы источников словами,
проверка сервером отделена от решения дежурного, параметры модели спрятаны в свёрнутый блок."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

from app import net
from conftest import alert_payload, send_and_wait, wait_terminal, webhook

REPO = Path(__file__).resolve().parents[1]


def plain(html: str) -> str:
    return re.sub("<[^>]+>", "", html)


def write_example(path, data) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


# Диск в норме при высокой памяти: модель, назвавшая причиной диск, получает противоречие.
CARD_DISK = {
    "alertname": "HighHttp5xx", "service": "payment",
    "prometheus": {
        "15m": {"http_5xx_pct": 13, "memory_limit_used_pct": 99, "disk_limit_used_pct": 45},
        "60m": {"http_5xx_pct": 4, "memory_limit_used_pct": 99, "disk_limit_used_pct": 45}},
    "gitlab": [],
}


async def test_ready_page_has_no_t_notation(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    text = plain(html)
    assert "T−" not in text and "[T−" not in text and " до T" not in text, "служебное «T» не показывается дежурному"
    assert "Метрики Prometheus" in html and "до срабатывания алерта" in html
    assert "События GitLab" in html and "за час до срабатывания алерта" in html
    assert "Окна данных отсчитываются от начала срабатывания алерта" in text
    assert "за 35 минут до срабатывания" in text, "момент события GitLab назван словами"
    assert card["facts"][0]["period"].startswith(("T", "[")), "в API служебное обозначение T сохраняется"


async def test_error_page_has_no_t_notation(stand):
    stand.model.fail = "connect"
    _, card = await send_and_wait(stand.client)
    assert card["status"] == "ERROR"
    text = plain((await stand.client.get(f"/alerts/{card['id']}")).text)
    assert "T−" not in text and "[T−" not in text and " до T" not in text


async def test_insufficient_page_has_no_t_notation(stand):
    stand.model.reply = json.dumps(
        {"status": "insufficient", "missing": "Нет данных о состоянии вызываемого сервиса.",
         "next_step": "Проверить ошибки вызовов зависимости."}
    )
    _, card = await send_and_wait(stand.client)
    assert card["status"] == "INSUFFICIENT"
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    text = plain(html)
    assert "T−" not in text and "[T−" not in text and " до T" not in text
    assert "Недостаточно данных" in text and "Что проверить дальше" in text


async def test_contradicted_error_page_keeps_server_check_wording(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "disk.json", CARD_DISK))
    posted = (await stand.client.post("/webhooks/alertmanager", json=webhook([alert_payload()]))).json()["items"][0]
    original = stand.model.handler

    def handler(request):
        # Модель называет причиной диск и ссылается на нормальные значения диска — как в карточке 33.
        if request.url.path == "/api/chat":
            facts = json.loads(json.loads(request.content)["messages"][1]["content"])["facts"]
            disk = [f["id"] for f in facts if f.get("metric") == "disk_limit_used_pct"]
            stand.model.reply = json.dumps({"status": "ready", "class": "resources", "cause": "disk_pressure",
                                            "text": "Диск payment переполнен.", "fact_ids": disk})
        return original(request)

    net.set_transport_override("model", httpx.MockTransport(handler))
    card = await wait_terminal(stand.client, posted["id"])
    assert card["status"] == "ERROR"
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    text = plain(html)
    assert "T−" not in text and "[T−" not in text and " до T" not in text
    assert "Проверка обоснования сервером" in text, "итог проверки называет сервер, а не абстрактную проверку"
    assert "Формулировка модели — исходная, не редактировалась" in text


async def test_mode_labels_are_human(stand):
    _, card = await send_and_wait(stand.client)
    text = plain((await stand.client.get(f"/alerts/{card['id']}")).text)
    assert "учебный пример (replay)" in text and "выключен" in text, "режимы источников названы словами"
    assert "replay (пример из dev/)" not in text and "live (HTTP)" not in text


async def test_grounding_and_decision_are_distinct(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    text = plain(html)
    # Серверная проверка — нейтральная плашка с оговоркой, решение дежурного — отдельная плашка.
    assert 'class="badge info">Проверка обоснования сервером: подтверждено фактами' in html
    assert "но не доказывает, что причина верна" in text, "около проверки есть оговорка о её смысле"
    assert 'class="badge neutral">Решение дежурного: ожидает решения' in html
    assert "Это предположение, а не установленная причина" in text

    await stand.client.post(f"/api/alerts/{card['id']}/decision", json={"decision": "confirmed"})
    confirmed = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert 'class="badge ok">Решение дежурного: Подтверждена' in confirmed
    assert 'class="badge info">Проверка обоснования' in confirmed, "проверка сервера осталась отдельной от решения"


async def test_model_params_and_original_text_stay_in_details(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    assert "<summary>Параметры модели</summary>" in html, "технические параметры спрятаны в свёрнутый блок"
    assert f"<summary>Формулировка модели — исходная, не редактировалась</summary>" in html
    assert card["model_answer"]["text"] in html, "исходный текст модели остаётся доступным"
    assert "temperature" in html and "тайм-аут" in html, "параметры модели не удалены, а спрятаны"


def test_flash_highlight_script_is_inline_in_base():
    base = (REPO / "app" / "templates" / "base.html").read_text(encoding="utf-8")
    assert 'classList.add("flash")' in base and 'classList.remove("flash")' in base
