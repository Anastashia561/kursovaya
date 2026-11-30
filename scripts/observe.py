"""Measure the deployed UBI193 lab from the host's loopback interface."""

import argparse
import json
import math
import os
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx

APP = "http://127.0.0.1:28000"
PROM = "http://127.0.0.1:29090"
GRAFANA = "http://127.0.0.1:23000"
PHASE_SECONDS = 65
REQUEST_INTERVAL = 4.1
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


def phase(client, name, media, expected_status):
    started = time.time()
    deadline = time.monotonic() + PHASE_SECONDS
    next_request = time.monotonic()
    records = []
    while next_request < deadline:
        time.sleep(max(0, next_request - time.monotonic()))
        submitted = time.time()
        result = client.post(
            APP + "/api/v1/send",
            json={"data": {"message": "synthetic monitoring sample"}, "media": media},
        )
        entry = {"at": utc(submitted), "timestamp": submitted, "http": result.status_code}
        if result.status_code == 200:
            entry["external_bytes"] = result.json()["bytes"]
        if result.status_code != expected_status:
            print(f"{name}: expected {expected_status}, observed {result.status_code}", flush=True)
        records.append(entry)
        next_request += REQUEST_INTERVAL
    time.sleep(max(0, deadline - time.monotonic()))
    matched = sum(
        r["http"] == expected_status
        and (expected_status != 200 or r.get("external_bytes", 0) > 0)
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


def dashboard_capture(path, password, start, end):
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
        page.goto(
            f"{GRAFANA}/d/ubi193/ubi193-egress?orgId=1"
            f"&from={int(start * 1000)}&to={int(end * 1000)}&kiosk",
            wait_until="domcontentloaded",
        )
        for title in ["Requests", "Denied by rule", "Reserved body bytes", "Check p95"]:
            page.get_by_text(title, exact=True).first.wait_for(timeout=30_000)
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
    print("Allow one complete Prometheus window after preliminary service checks.", flush=True)
    time.sleep(65)
    start = time.time() - 5
    phases = [
        phase(client, "normal", "application/json", 200),
        phase(client, "policy_rejection_r5", "application/octet-stream", 403),
        phase(client, "recovery", "application/json", 200),
    ]
    time.sleep(12)
    end = time.time()
    params = {"start": start, "end": end, "step": 5}
    series = {
        name: payload(client.get(PROM + "/api/v1/query_range", params={**params, "query": query}))
        for name, query in QUERIES.items()
    }
    # Grafana backend makes the same query through its provisioned data source.
    through_grafana = {}
    for panel in dashboard["panels"]:
        query = panel["targets"][0]["expr"]
        data = payload(client.get(
            GRAFANA + "/api/datasources/proxy/uid/prometheus/api/v1/query_range",
            params={**params, "query": query}, auth=grafana_auth,
        ))
        through_grafana[panel["title"]] = {
            "query": query,
            "series": len(data),
            "finite_samples": sum(math.isfinite(float(v)) for s in data for _, v in s["values"]),
        }
    counters = {}
    for name in ("decisions_total", "denied_r5_total", "reserved_bytes_total"):
        counters[name] = count_at(client, QUERIES[name], end) - count_at(client, QUERIES[name], start)
    passed = all(p["matched"] == len(p["records"]) for p in phases)
    passed &= all(p["finite_samples"] > 0 for p in through_grafana.values())
    passed &= counters["denied_r5_total"] == len(phases[1]["records"])
    evidence = {
        "dashboard": {"uid": dashboard["uid"], "title": dashboard["title"], "panels": through_grafana},
        "range": {**params, "start_utc": utc(start), "end_utc": utc(end)},
        "phases": phases, "queries": QUERIES, "series": series, "counter_deltas": counters,
        "passed": passed,
    }
    (args.output / "cluster-monitoring.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(json.dumps({"counter_deltas": counters, "panels": through_grafana, "passed": passed}), flush=True)
    if args.screenshot:
        dashboard_capture(args.output / "grafana-dashboard.png", password, start, end)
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
