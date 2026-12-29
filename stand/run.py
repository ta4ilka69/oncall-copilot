#!/usr/bin/env python3
"""Start the On-call Copilot training stand with a reproducible history.

Run from the stand directory:

    python run.py --scenario memory --onset-min 20

Steps:
  1. read the effective Compose configuration: project name, volume names and
     published ports (so an isolated copy with another COMPOSE_PROJECT_NAME and
     *_PORT never touches the main stand's volumes or URLs);
  2. stop and remove the generator/prometheus/alertmanager containers;
  3. remove this project's promdata / alertmanagerdata volumes (fresh history;
     pgdata is never touched), unless --no-reset is given;
  4. start db prometheus alertmanager generator gitlab-mock with SCENARIO and
     FAULT_START_MIN_AGO from the arguments (the copilot service is declared
     in docker-compose.yml but is NOT started here - it is owned elsewhere);
  5. wait until Prometheus is ready, the payment target is up and the whole
     history got accepted (count_over_time >= 300 per series over 60m);
  6. print the stand URLs and the current alert rule states.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

STAND_DIR = os.path.dirname(os.path.abspath(__file__))
STAND_SERVICES = ["db", "prometheus", "alertmanager", "generator", "gitlab-mock"]
RESTART_SERVICES = ["generator", "alertmanager", "prometheus"]
# Ключи томов в docker-compose.yml; полные имена берутся из итоговой конфигурации проекта.
RESET_VOLUME_KEYS = ["promdata", "alertmanagerdata"]
PORT_SERVICES = {"prometheus": 9090, "alertmanager": 9093, "generator": 8081}
REQUIRED_CODES = {"200", "404", "500", "502", "504"}
MIN_SAMPLES = 300
WAIT_SECONDS = 120


def run_cmd(args, env=None, check=True):
    print("+ " + " ".join(args), flush=True)
    return subprocess.run(args, cwd=STAND_DIR, env=env, check=check)


def compose(args, env=None, check=True):
    return run_cmd(["docker", "compose"] + args, env=env, check=check)


def compose_config(env=None) -> dict:
    """Итоговая конфигурация Compose в JSON: имя проекта, тома и порты — как их видит сам Compose."""
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"], cwd=STAND_DIR,
        env=env or os.environ.copy(), check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return json.loads(result.stdout)


def published_port(config: dict, service: str, default: int) -> int:
    for port in config.get("services", {}).get(service, {}).get("ports") or []:
        try:
            return int(str(port.get("published")))
        except (TypeError, ValueError):
            continue
    return default


def resolve_stand(config: dict) -> dict:
    """Проект, томы для сброса и адреса — по фактической конфигурации, а не по зашитым именам.

    Имена томов берутся из конфигурации проекта: у изолированной копии они с её префиксом,
    поэтому тома основной копии не удаляются.
    """
    project = config.get("name") or "oncall"
    volumes = config.get("volumes") or {}
    reset = []
    for key in RESET_VOLUME_KEYS:
        entry = volumes.get(key)
        name = entry.get("name") if isinstance(entry, dict) else None
        if not name or not name.startswith(f"{project}_"):
            sys.exit(f"FAILED: том {key!r} проекта {project!r} имеет неожиданное имя {name!r} — сброс отменён")
        reset.append(name)
    urls = {service: f"http://127.0.0.1:{published_port(config, service, default)}"
            for service, default in PORT_SERVICES.items()}
    return {"project": project, "reset_volumes": reset, "urls": urls}


def http_get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def api_query(prometheus, query):
    body = urllib.parse.urlencode({"query": query}).encode()
    req = urllib.request.Request(prometheus + "/api/v1/query", data=body)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def prom_ready(prometheus):
    with urllib.request.urlopen(prometheus + "/-/ready", timeout=3) as resp:
        return resp.status == 200


def payment_target_up(prometheus):
    data = http_get_json(prometheus + "/api/v1/targets")
    for target in data.get("data", {}).get("activeTargets", []):
        if target.get("labels", {}).get("job") == "payment" and target.get("health") == "up":
            return True
    return False


def history_counts(prometheus):
    """count_over_time(http_requests_total{job="payment"}[60m]) per code."""
    data = api_query(prometheus, 'count_over_time(http_requests_total{job="payment"}[60m])')
    counts = {}
    for series in data.get("data", {}).get("result", []):
        code = series.get("metric", {}).get("code", "?")
        counts[code] = float(series.get("value", [0, "0"])[1])
    return counts


def history_accepted(prometheus):
    counts = history_counts(prometheus)
    return REQUIRED_CODES.issubset(counts.keys()) \
        and all(v >= MIN_SAMPLES for v in counts.values())


def wait_until(description, fn, deadline):
    while True:
        try:
            result = fn()
            if result:
                print(f"OK: {description}", flush=True)
                return result
        except Exception:
            pass
        if time.time() > deadline:
            print(f"FAILED: {description} (timeout {WAIT_SECONDS}s)", flush=True)
            sys.exit(1)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="Start the On-call Copilot training stand.")
    parser.add_argument("--scenario", default="baseline",
                        help="baseline, memory, cpu, disk, bank, runner, helm, "
                             "bank_down, bank_errors, bank_slow, readiness, fds, ci_yaml, env, artifact")
    parser.add_argument("--onset-min", type=int, default=0,
                        help="how many minutes ago the fault started")
    parser.add_argument("--no-reset", action="store_true",
                        help="keep prometheus/alertmanager volumes, restart only the "
                             "generator (and gitlab-mock if its config changed)")
    args = parser.parse_args()

    env = os.environ.copy()
    env["SCENARIO"] = args.scenario
    env["FAULT_START_MIN_AGO"] = str(args.onset_min)

    # Адреса и имена томов — по фактическому проекту; проверяется до любой команды с удалением.
    stand = resolve_stand(compose_config(env))
    prometheus = stand["urls"]["prometheus"]
    print(f"== project {stand['project']}, Prometheus {prometheus}", flush=True)

    if args.no_reset:
        print(f"== --no-reset: keeping volumes, restarting the generator "
              f"(scenario={args.scenario}, onset={args.onset_min} min ago)", flush=True)
        compose(["stop", "generator"], env, check=False)
        compose(["rm", "-sf", "generator"], env, check=False)
        # Prometheus keeps running with its old data, so the restarted generator
        # must NOT re-send history (it would be rejected as out-of-order).
        env["SEND_HISTORY_ON_START"] = "0"
    else:
        print(f"== stopping {', '.join(RESTART_SERVICES)}", flush=True)
        compose(["stop", *RESTART_SERVICES], env, check=False)
        compose(["rm", "-sf", *RESTART_SERVICES], env, check=False)
        print(f"== removing volumes {', '.join(stand['reset_volumes'])} "
              f"(pgdata is never touched)", flush=True)
        run_cmd(["docker", "volume", "rm", *stand["reset_volumes"]], check=False)

    print(f"== starting stand services (SCENARIO={args.scenario}, "
          f"FAULT_START_MIN_AGO={args.onset_min})", flush=True)
    compose(["up", "-d", *STAND_SERVICES], env)

    deadline = time.time() + WAIT_SECONDS
    wait_until("Prometheus is ready", lambda: prom_ready(prometheus), deadline)
    wait_until("payment target is up", lambda: payment_target_up(prometheus), deadline)
    wait_until(f"history accepted (count_over_time >= {MIN_SAMPLES} per series over 60m)",
               lambda: history_accepted(prometheus), deadline)

    counts = history_counts(prometheus)
    print("== count_over_time(http_requests_total{job=\"payment\"}[60m]):", flush=True)
    for code in sorted(counts):
        print(f"   code={code}: {counts[code]:.0f}", flush=True)

    print("== URLs:", flush=True)
    print(f"   Prometheus:       {prometheus}", flush=True)
    print(f"   Alertmanager:     {stand['urls']['alertmanager']}", flush=True)
    print(f"   Generator state:  {stand['urls']['generator']}/__control/state", flush=True)

    print("== Alert rules:", flush=True)
    data = http_get_json(prometheus + "/api/v1/rules")
    for group in data.get("data", {}).get("groups", []):
        for rule in group.get("rules", []):
            print(f"   {rule.get('name')}: {rule.get('state')}", flush=True)


if __name__ == "__main__":
    main()
