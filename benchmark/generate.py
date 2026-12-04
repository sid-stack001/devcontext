"""
benchmark/generate.py - Deterministic generator for the DevContext benchmark.

Produces benchmark/scenarios/<id>/{<service>.log, deploys.json, health.json,
expected_diagnosis.json}. Every scenario is seeded, so output is reproducible.

Root-cause types: bad_deploy, disk, memory_leak, downstream_dependency, db_pool

Variants (what makes it hard):
  clean               sparse logs, one clear signal
  noisy               300+ lines, benign WARNs (incl. right before the incident),
                      decoy health metric on some families
  red_herring_deploy  (non-deploy causes) unrelated deploy 2-8 min before errors
  delayed             (bad_deploy) deploy 25-90 min before errors start

Log formats alternate between plain text and JSON-lines.

Usage:  python benchmark/generate.py
"""

import json
import random
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).parent / "scenarios"
UTC = timezone.utc
SEEDS = tuple(range(10))

SERVICES = [
    "payment-service", "storage-service", "analytics-worker", "user-service",
    "notification-service", "search-api", "order-processing", "auth-gateway",
    "inventory-sync", "billing-engine",
]
AUTHORS = ["ops-team", "alice.chen", "bob.rao", "charlie.brown", "dana.k", "evan.wright"]
VENDORS = ["sendgrid", "stripe", "twilio", "mapbox", "algolia"]

BENIGN_INFO = [
    "Processed request #{n} in {ms}ms",
    "Health check OK",
    "Cache refreshed ({n} keys)",
    "Heartbeat sent to scheduler",
    "Metrics flushed ({n} points)",
    "Session #{n} closed normally",
]
BENIGN_WARN = [
    "Slow query took {ms}ms (threshold 1000ms)",
    "Retry 1/3 succeeded for upstream call #{n}",
    "Cache miss ratio elevated: 31%",
    "Deprecated API version header used by client #{n}",
    "GC pause {ms}ms exceeded soft target",
]
BENIGN_DEPLOYS = [
    ("Update README and CI badge", "README.md: docs only"),
    ("Bump eslint dev dependency", "package.json: eslint 8.56 -> 8.57"),
    ("Tweak email template CSS", "templates/email.html: responsive CSS tweaks"),
    ("Adjust log formatting", "logging.py: include request id in log prefix"),
    ("Rename internal helper", "utils.py: rename _fmt to format_value, no behavior change"),
]

# Bad-deploy bug catalogue: (commit message, diff summary, error templates)
BUGS = [
    ("Scale down worker thread pool from 50 to 4 workers",
     "config/workers.yaml: max_workers changed from 50 to 4",
     ["Worker pool exhausted: 4/4 threads active, request #{n} queued",
      "Thread pool allocation timeout after 5000ms for transaction #{n}"]),
    ("Add NOT NULL column to orders table",
     "migrations/0042_add_region.sql: ALTER TABLE orders ADD COLUMN region TEXT NOT NULL",
     ["Migration 0042 failed: column \"region\" contains null values",
      "Query failed for order #{n}: column \"region\" does not exist"]),
    ("Lower request timeout to 200ms",
     "config/http.yaml: request_timeout_ms changed from 5000 to 200",
     ["Request #{n} aborted: timeout after 200ms",
      "Upstream call exceeded deadline (200ms) for transaction #{n}"]),
    ("Rotate secrets config keys",
     "config/secrets.yaml: renamed PAYMENT_API_SECRET to PAYMENT_SECRET",
     ["Config error: required key PAYMENT_API_SECRET not set",
      "Failed to initialise signer for request #{n}: missing secret"]),
    ("Refactor response serializer",
     "serializers/order.py: unpack tuple from lookup() without None check",
     ["TypeError: cannot unpack non-iterable NoneType object (request #{n})",
      "Serializer crashed while building response for order #{n}"]),
]

# Non-deploy causes: error templates + health overrides
FAMILIES = {
    "disk": {
        "errors": ["Failed to write blob file #{n}: No space left on device (Errno 28)",
                   "Storage write transaction #{n} aborted: Disk full"],
        "precursor": "Disk usage at {pct}% on /mnt/data",
        "health": lambda r: {"disk_percent": r.randint(96, 99)},
    },
    "memory_leak": {
        "errors": ["java.lang.OutOfMemoryError: Java heap space (request #{n})",
                   "Process killed by OS OOM-killer (PID {n})"],
        "precursor": "Heap usage at {pct}% after full GC",
        "health": lambda r: {"memory_percent": r.randint(93, 99)},
    },
    "downstream_dependency": {
        "errors": ["HTTP 503 Service Unavailable from external API https://api.{vendor}.com/v1/send",
                   "Failed to deliver request #{n}: Third-party API unreachable"],
        "precursor": None,
        "health": lambda r: {},
    },
    "db_pool": {
        "errors": ["Timeout acquiring connection from pool (size=20), waited 30000ms for request #{n}",
                   "Database connection pool exhausted: 20/20 active, request #{n} queued"],
        "precursor": "Connection pool utilisation at {pct}%",
        "health": lambda r: {"active_db_connections": 20, "max_db_connections": 20},
    },
}


def _hex(r):
    return "".join(r.choice("0123456789abcdef") for _ in range(7))


def _fill(tpl, r, vendor="sendgrid", pct=None):
    return tpl.format(n=r.randint(1000, 99999), ms=r.randint(150, 4000),
                      vendor=vendor, pct=pct if pct is not None else r.randint(90, 97))


def _render(ts, level, svc, msg, fmt):
    if fmt == "jsonl":
        return json.dumps({"timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
                           "level": level, "service": svc, "message": msg})
    return f"{ts:%Y-%m-%d %H:%M:%S} {level:<5} [{svc}] {msg}"


def build(family, variant, seed):
    r = random.Random(f"{family}-{variant}-{seed}")
    svc = r.choice(SERVICES)
    fmt = "jsonl" if seed % 3 == 2 else "text"
    t_inc = datetime(2026, 9, 10, 9, 0, tzinfo=UTC) + timedelta(days=r.randint(0, 20),
                                                                  minutes=r.randint(0, 600))
    t_end = t_inc + timedelta(minutes=10)
    t_start = t_inc - timedelta(minutes=95)
    noisy = variant == "noisy"
    vendor = r.choice(VENDORS)

    events = []  # (ts, level, msg)

    # Background INFO traffic
    step = 20 if noisy else 240
    t = t_start
    while t < t_end:
        events.append((t, "INFO", _fill(r.choice(BENIGN_INFO), r)))
        t += timedelta(seconds=r.randint(step // 2, step * 2))

    # Benign WARNs (noisy: spread out, plus some right before the incident)
    if noisy:
        for _ in range(14):
            when = t_start + timedelta(seconds=r.randint(0, 95 * 60))
            events.append((when, "WARN", _fill(r.choice(BENIGN_WARN), r)))
        for _ in range(2):  # inside the 15-minute analysis window, before first real error
            when = t_inc - timedelta(seconds=r.randint(20, 240))
            events.append((when, "WARN", _fill(r.choice(BENIGN_WARN), r)))

    deploys, culprit = [], None
    # Old, unrelated deploys
    for i in range(r.randint(1, 3)):
        msg, diff = r.choice(BENIGN_DEPLOYS)
        deploys.append({"service": svc, "commit": _hex(r),
                        "timestamp": (t_inc - timedelta(hours=r.randint(5, 72))).isoformat(),
                        "author": r.choice(AUTHORS), "message": msg, "diff_summary": diff})

    health = {"status": "degraded", "cpu_percent": round(r.uniform(15, 70), 1),
              "memory_percent": round(r.uniform(35, 72), 1), "disk_percent": r.randint(40, 72),
              "uptime_seconds": r.randint(20000, 400000),
              "active_db_connections": r.randint(2, 9), "max_db_connections": 20,
              "last_updated": t_end.isoformat()}

    if family == "bad_deploy":
        msg, diff, errs = r.choice(BUGS)
        lag = timedelta(minutes=r.randint(25, 90)) if variant == "delayed" \
            else timedelta(minutes=r.randint(1, 4))
        t_dep = t_inc - lag
        culprit = _hex(r)
        deploys.append({"service": svc, "commit": culprit, "timestamp": t_dep.isoformat(),
                        "author": r.choice(AUTHORS), "message": msg, "diff_summary": diff})
        events.append((t_dep, "INFO", f"Deploy signal detected: commit={culprit}"))
        health["cpu_percent"] = round(r.uniform(40, 85), 1)
    else:
        spec = FAMILIES[family]
        health.update(spec["health"](r))
        if spec["precursor"]:
            for k, off in enumerate((40, 20)):
                pct = 88 + 4 * k + r.randint(0, 2)
                events.append((t_inc - timedelta(minutes=off), "WARN",
                               _fill(spec["precursor"], r, pct=pct)))
        errs = spec["errors"]
        if variant == "red_herring_deploy":
            msg, diff = r.choice(BENIGN_DEPLOYS)
            deploys.append({"service": svc, "commit": _hex(r),
                            "timestamp": (t_inc - timedelta(minutes=r.randint(2, 8))).isoformat(),
                            "author": r.choice(AUTHORS), "message": msg, "diff_summary": diff})
        if noisy and family in ("downstream_dependency", "db_pool"):
            health["disk_percent"] = r.randint(86, 89)  # decoy: trips "disk critical" flag

    # Incident errors
    for _ in range(r.randint(12, 30)):
        when = t_inc + timedelta(seconds=r.randint(0, 580))
        events.append((when, "ERROR", _fill(r.choice(errs), r, vendor=vendor)))
    events.append((t_inc, "ERROR", _fill(errs[0], r, vendor=vendor)))

    events.sort(key=lambda e: e[0])
    log = "\n".join(_render(ts, lvl, svc, m, fmt) for ts, lvl, m in events) + "\n"

    expected = {"service": svc, "root_cause_type": family,
                "should_blame_deploy": family == "bad_deploy",
                "correct_commit": culprit, "family": family,
                "variant": variant, "log_format": fmt}
    return svc, log, deploys, {svc: health}, expected


def variants_for(family):
    return ("clean", "noisy", "delayed") if family == "bad_deploy" \
        else ("clean", "noisy", "red_herring_deploy")


def main():
    if OUT.exists():
        shutil.rmtree(OUT)
    count = 0
    for family in ("bad_deploy", *FAMILIES):
        for variant in variants_for(family):
            for seed in SEEDS:
                svc, log, deploys, health, expected = build(family, variant, seed)
                d = OUT / f"{family}__{variant}__{seed}"
                d.mkdir(parents=True)
                (d / f"{svc}.log").write_text(log, encoding="utf-8")
                (d / "deploys.json").write_text(json.dumps(deploys, indent=2), encoding="utf-8")
                (d / "health.json").write_text(json.dumps(health, indent=2), encoding="utf-8")
                (d / "expected_diagnosis.json").write_text(json.dumps(expected, indent=2),
                                                           encoding="utf-8")
                count += 1
    print(f"Generated {count} scenarios in {OUT}")


if __name__ == "__main__":
    main()
