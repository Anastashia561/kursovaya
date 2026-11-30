"""Measure the deployed UBI193 lab from the host's loopback interface."""

import argparse
import json
import math
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

APP = "http://127.0.0.1:28000"
PROM = "http://127.0.0.1:29090"
GRAFANA = "http://127.0.0.1:23000"
SAMPLE = {"message": "synthetic monitoring sample"}
PROBE_TOTAL = "sum by(expected,observed)(egress_policy_probe_total)"
QUERIES = {
    "request_rate": "sum(rate(egress_requests_total[1m]))",
    "denied_by_rule": "sum by(rule)(increase(egress_blocked_total[1m]))",
    "reserved_byte_rate": "sum(rate(egress_bytes_total[1m]))",
    "check_p95_seconds": (
        "histogram_quantile(0.95,sum by(le)(rate(egress_check_seconds_bucket[1m])))"
    ),
    "denied_r5_rate": 'sum(rate(egress_blocked_total{rule="R5"}[1m]))',
    "decisions_total": "sum(egress_requests_total)",
    "denied_r5_total": 'sum(egress_blocked_total{rule="R5"})',
    "reserved_bytes_total": "sum(egress_bytes_total)",
}


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


@contextmanager
def forwards(result_dir):
    processes = []
    logs = []
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        for namespace, service, ports in (
            ("app", "app-service", "28000:8000"),
            ("monitoring", "prometheus", "29090:9090"),
            ("monitoring", "grafana", "23000:3000"),
        ):
            log = (result_dir / f"observation-forward-{service}.log").open("w")
            logs.append(log)
            processes.append(
                subprocess.Popen(
                    ["kubectl", "-n", namespace, "port-forward", "--address",
                     "127.0.0.1", f"service/{service}", ports],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                )
            )
        yield
    finally:
        for proc in processes:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for log in logs:
            log.close()


def ready(client, addr):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        try:
            if client.get(addr).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError(f"Readiness timeout for {addr}")


def active_policy():
    # The lab security service already has read access to its own policy row.
    read_policy = """
import json
from common.config import Settings
from common.models import Rule
with Settings().sessions()() as session:
    rule = session.get(Rule, "app-service")
    keys = ("types", "max_requests", "max_bytes", "window_seconds", "block_seconds")
    print(json.dumps({ key: getattr(rule, key) for key in keys }))
"""
    result = subprocess.run(
        ["kubectl", "-n", "security", "exec", "deployment/security-service",
         "--", "python", "-c", read_policy],
        capture_output=True, text=True, timeout=25, check=True,
    )
    return json.loads(result.stdout)


def seconds(value):
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    parts = re.findall(r"(\d+)([smhdw])", value)
    if not parts or "".join(f"{number}{unit}" for number, unit in parts) != value:
        raise ValueError(f"Unsupported Prometheus duration {value!r}")
    return sum(int(number) * units[unit] for number, unit in parts)


def schedule(client, panels):
    config = client.get(PROM + "/api/v1/status/config")
    config.raise_for_status()
    settings = yaml.safe_load(config.json()["data"]["yaml"])
    scrape = seconds(settings["global"]["scrape_interval"])
    ranges = [seconds(duration) for panel in panels for target in panel["targets"]
              for duration in re.findall(r"\[(\d+[smhdw])\]", target["expr"])]
    if not ranges:
        raise RuntimeError("Expected a literal lookback range in the security panels")
    lookback = max(ranges)
    policy = active_policy()
    if "application/json" not in policy["types"] or "application/octet-stream" in policy["types"]:
        raise RuntimeError("The active policy does not match the normal and refusal cases")
    body_bytes = len(json.dumps(SAMPLE, ensure_ascii=False, separators=(",", ":")).encode())
    cap = min(policy["max_requests"], policy["max_bytes"] // body_bytes)
    if cap < 1:
        raise RuntimeError("The ordinary sample exceeds the policy byte budget")
    cadence = (math.floor(policy["window_seconds"] / (cap * scrape)) + 1) * scrape
    return {
        "configured_policy": policy,
        "payload_bytes": body_bytes,
        "max_observations_per_policy_window": cap,
        "scrape_seconds": scrape,
        "lookback_seconds": lookback,
        "phase_seconds": lookback + scrape,
        "poll_interval_seconds": cadence,
        "warmup_seconds": max(lookback + scrape, policy["window_seconds"], policy["block_seconds"]),
        "settle_seconds": 2 * scrape,
        "basis": {
            "poll_interval_seconds": "Smallest whole scrape interval strictly above window / effective quota.",
            "phase_seconds": "Longest dashboard query lookback plus one full scrape interval.",
            "warmup_seconds": "Longest of the phase, policy window, and block interval.",
            "settle_seconds": "Two scrape intervals to capture the last response and a following sample.",
        },
    }


def phase(client, name, media, expected_status, plan):
    started = time.time()
    deadline = time.monotonic() + plan["phase_seconds"]
    next_request = time.monotonic()
    records = []
    while next_request < deadline:
        time.sleep(max(0, next_request - time.monotonic()))
        submitted = time.time()
        request_started = time.monotonic()
        result = client.post(
            APP + "/api/v1/send",
            json={"data": SAMPLE, "media": media},
        )
        entry = {
            "at": utc(submitted), "timestamp": submitted, "http": result.status_code,
            "elapsed_ms": round((time.monotonic() - request_started) * 1000, 3),
        }
        if result.status_code == 200:
            body = result.json()
            entry.update(
                external_bytes=body.get("bytes"),
                external_accepted=body.get("accepted"),
                external_service=body.get("service"),
            )
        if result.status_code != expected_status:
            print(f"{name}: expected {expected_status}, observed {result.status_code}", flush=True)
        records.append(entry)
        next_request = request_started + plan["poll_interval_seconds"]
    time.sleep(max(0, deadline - time.monotonic()))
    matched = sum(
        r["http"] == expected_status
        and (expected_status != 200 or (
            r.get("external_bytes") == plan["payload_bytes"]
            and r.get("external_accepted") is True
            and r.get("external_service") == "external-fixture"
        ))
        for r in records
    )
    ended = time.time()
    print(f"{name}: {matched}/{len(records)} HTTP observations match", flush=True)
    return {"name": name, "start": started, "end": ended, "start_utc": utc(started),
            "end_utc": utc(ended), "expected_http": expected_status, "matched": matched,
            "records": records}


def payload(response):
    response.raise_for_status()
    value = response.json()
    if value.get("status") != "success":
        raise RuntimeError("Prometheus returned an unsuccessful query response")
    return value["data"]["result"]


def count_at(client, metric, timestamp):
    series = payload(client.get(PROM + "/api/v1/query", params={"query": metric, "time": timestamp}))
    return sum(float(s["value"][1]) for s in series)


def probe_counts_at(client, timestamp):
    series = payload(client.get(PROM + "/api/v1/query",
                     params={"query": PROBE_TOTAL, "time": timestamp}))
    return {
        (row["metric"]["expected"], row["metric"]["observed"]): float(row["value"][1])
        for row in series
    }


def dashboard_capture(path, password, start, end, panels):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(GRAFANA + "/login", wait_until="domcontentloaded")
        page.locator('input[name="user"]').fill("admin")
        page.locator('input[name="password"]').fill(password)
        with page.expect_response(lambda response: response.url.endswith("/login")
                                  and response.request.method == "POST"):
            page.get_by_role("button", name="Log in").click()
        page.wait_for_url(lambda url: "/login" not in url, wait_until="commit")
        page.goto(
            f"{GRAFANA}/d/ubi193/ubi193-egress?orgId=1"
            f"&from={int(start * 1000)}&to={int(end * 1000)}&kiosk",
            wait_until="domcontentloaded",
        )
        for panel in panels:
            page.get_by_text(panel["title"], exact=True).first.wait_for(timeout=30_000)
        page.locator("canvas").first.wait_for(timeout=20_000)
        page.wait_for_timeout(2000)
        page.screenshot(path=str(path), full_page=True, animations="disabled")
        browser.close()


def collect(client, args):
    for addr in [APP + "/healthz", PROM + "/-/ready", GRAFANA + "/api/health"]:
        ready(client, addr)
    password = json.loads(args.credentials.read_text(encoding="utf-8"))["grafana_password"]
    grafana_auth = ("admin", password)
    dashboard = client.get(GRAFANA + "/api/dashboards/uid/ubi193", auth=grafana_auth)
    dashboard.raise_for_status()
    dashboard = dashboard.json()["dashboard"]
    panels = [panel for panel in dashboard["panels"] if panel.get("targets")]
    plan = schedule(client, panels)
    print(json.dumps({"schedule": plan}), flush=True)
    print("Allow one complete Prometheus window after preliminary service checks.", flush=True)
    time.sleep(plan["warmup_seconds"])
    start = time.time() - plan["scrape_seconds"]
    phases = [
        phase(client, "normal", "application/json", 200, plan),
        phase(client, "policy_rejection_r5", "application/octet-stream", 403, plan),
        phase(client, "recovery", "application/json", 200, plan),
    ]
    time.sleep(plan["settle_seconds"])
    end = time.time()
    params = {"start": start, "end": end, "step": plan["scrape_seconds"]}
    series = {
        name: payload(client.get(PROM + "/api/v1/query_range", params={**params, "query": query}))
        for name, query in QUERIES.items()
    }
    # Grafana backend makes the same query through its provisioned data source.
    through_grafana = {}
    panel_samples = {}
    for panel in panels:
        panel_samples[panel["title"]] = {}
        through_grafana[panel["title"]] = {}
        for target in panel["targets"]:
            query = target["expr"]
            data = payload(client.get(
                GRAFANA + "/api/datasources/proxy/uid/prometheus/api/v1/query_range",
                params={**params, "query": query}, auth=grafana_auth,
            ))
            panel_samples[panel["title"]][target["refId"]] = data
            through_grafana[panel["title"]][target["refId"]] = {
                "query": query,
                "series": len(data),
                "finite_samples": sum(math.isfinite(float(v)) for s in data for _, v in s["values"]),
            }
    counters = {}
    for name in ("decisions_total", "denied_r5_total", "reserved_bytes_total"):
        counters[name] = count_at(client, QUERIES[name], end) - count_at(client, QUERIES[name], start)
    before = probe_counts_at(client, start)
    after = probe_counts_at(client, end)
    keys = {(expected, observed) for expected in ("allow", "deny")
            for observed in ("delivered", "blocked", "error")}
    probe_deltas = {
        f"{expected}/{observed}": after.get((expected, observed), 0) - before.get((expected, observed), 0)
        for expected, observed in sorted(keys)
    }
    allowed = len(phases[0]["records"]) + len(phases[2]["records"])
    denied = len(phases[1]["records"])
    expected_deltas = dict.fromkeys(probe_deltas, 0)
    expected_deltas.update({"allow/delivered": allowed, "deny/blocked": denied})
    passed = all(p["matched"] == len(p["records"]) for p in phases)
    passed &= all(target["finite_samples"] > 0 for panel in through_grafana.values()
                  for target in panel.values())
    passed &= counters["denied_r5_total"] == denied
    passed &= counters["decisions_total"] == allowed + denied
    passed &= counters["reserved_bytes_total"] == allowed * plan["payload_bytes"]
    passed &= keys <= set(before) and keys <= set(after) and probe_deltas == expected_deltas
    evidence = {
        "dashboard": {"uid": dashboard["uid"], "title": dashboard["title"], "panels": through_grafana},
        "range": {**params, "start_utc": utc(start), "end_utc": utc(end)},
        "phases": phases, "queries": QUERIES, "series": series, "counter_deltas": counters,
        "schedule": plan,
        "probe_counter_deltas": probe_deltas, "expected_probe_counter_deltas": expected_deltas,
        "grafana_panel_series": panel_samples,
        "passed": passed,
    }
    (args.output / "cluster-monitoring.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(json.dumps({"counter_deltas": counters, "probe_counter_deltas": probe_deltas,
                      "panels": through_grafana, "passed": passed}), flush=True)
    if args.screenshot:
        dashboard_capture(args.output / "grafana-dashboard.png", password, start, end, panels)
    if not passed:
        raise RuntimeError("The monitoring observations did not match the experimental criteria.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, default=Path(".local/cluster/credentials.json"))
    parser.add_argument("--output", type=Path, default=Path("test-results"))
    parser.add_argument("--screenshot", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with forwards(args.output), httpx.Client(timeout=6, trust_env=False) as client:
        collect(client, args)


if __name__ == "__main__":
    main()
