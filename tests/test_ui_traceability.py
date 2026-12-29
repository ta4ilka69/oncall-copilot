"""Прослеживаемость фактов: идентификаторы у значений метрик, ссылки из гипотезы ведут к фактам на странице."""
from __future__ import annotations

import json
import re
from pathlib import Path

from conftest import send_and_wait

REPO = Path(__file__).resolve().parents[1]


def write_example(path, data) -> str:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


# Значение только за 15 минут: ячейка окна 60 минут остаётся пустой («—»).
PARTIAL = {
    "alertname": "HighHttp5xx", "service": "payment",
    "prometheus": {"15m": {"http_5xx_pct": 13}, "60m": {}},
    "gitlab": [],
}


async def test_metric_cells_show_fact_ids(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    metric_ids = [f["id"] for f in card["facts"] if f["source"] == "prometheus"]
    assert len(metric_ids) == 8, "в сценарии d01 восемь значений метрик: 4 метрики на 2 окна"
    for fact_id in metric_ids:
        cell = f'<span id="{fact_id}" class="cell"><span class="fact-id">{fact_id}</span>'
        assert cell in html, f"значение {fact_id} показано в своей ячейке с видимым идентификатором"
    assert html.count('class="cell"') == len(metric_ids)


async def test_missing_metric_value_stays_a_dash(stand_factory, tmp_path):
    stand = await stand_factory(replay_file=write_example(tmp_path / "partial.json", PARTIAL))
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    metric_ids = [f["id"] for f in card["facts"] if f["source"] == "prometheus"]
    assert len(metric_ids) == 1 and f'<span id="{metric_ids[0]}" class="cell">' in html
    assert '<span class="muted">—</span>' in html, "пустая ячейка остаётся прочерком без идентификатора"


async def test_every_fact_link_target_exists_on_page(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    targets = re.findall(r'id="(F\d+)"', html)
    # Идентификаторы на странице — ровно ключи фактов из базы этого анализа.
    assert sorted(targets) == sorted(f["id"] for f in card["facts"]), "каждый факт базы виден на странице один раз"
    links = set(re.findall(r'href="#(F\d+)"', html))
    assert links, "гипотеза или проверка обоснования ссылается на факты"
    for fact_id in links:
        assert fact_id in targets, f"ссылка {fact_id} ведёт к значению или событию на этой же странице"


async def test_cited_links_point_to_stored_facts(stand):
    _, card = await send_and_wait(stand.client)
    html = (await stand.client.get(f"/alerts/{card['id']}")).text
    stored = {f["id"] for f in card["facts"]}
    for fact_id in card["hypothesis"]["fact_ids"]:
        assert fact_id in stored and f'href="#{fact_id}"' in html, "ссылка гипотезы — ключ факта из базы"
