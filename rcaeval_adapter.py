"""
rcaeval_adapter.py - DevContext tool adapter over a single blind RCAEval case.

Strictly blind: reads only task.json and the telemetry files inside <case_dir>
(never reads answers.jsonl or source directory names). Uses RCAEval.utility
read_metrics / read_logs / read_traces so both parquet and CSV layouts work.

All tool outputs are compact JSON strings (capped to MAX_TOOL_CHARS) so they fit
comfortably in a 7B model's context window.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from RCAEval.benchmark.scoring import indicator_ranks, to_service
from RCAEval.utility import read_logs, read_metrics, read_traces

MAX_TOOL_CHARS = 3500

_NORMALIZE_PATTERNS = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<UUID>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.I), "<HEX>"),
    (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<HASH>"),
    (re.compile(r"\b\d+(?:\.\d+)?ms\b"), "<N>ms"),
    (re.compile(r"\b\d+(?:\.\d+)?\b"), "<N>"),
]

_ERROR_RE = re.compile(
    r"error|err|fail|exception|timeout|timed out|refused|unavailable|panic|fatal|oom|killed|5\d\d|reset",
    re.I,
)


def _normalize_msg(msg: str) -> str:
    s = str(msg).strip()
    if len(s) > 180:
        s = s[:180]
    for pat, repl in _NORMALIZE_PATTERNS:
        s = pat.sub(repl, s)
    return s


def _clip(obj: Any, max_chars: int = MAX_TOOL_CHARS) -> dict[str, Any] | str:
    text = json.dumps(obj, default=str)
    if len(text) <= max_chars:
        return obj
    return text[:max_chars] + "...[truncated]"


def _prepare_metrics(df: pd.DataFrame, inject_time: int, half_window: int) -> pd.DataFrame:
    df = df.drop(columns=["time.1"], errors="ignore")
    df = df.loc[:, ~df.columns.str.endswith("_latency-50")]
    df = df.replace([np.inf, -np.inf], np.nan).ffill().fillna(0)
    pre = df[df["time"] < inject_time].tail(half_window)
    post = df[df["time"] >= inject_time].head(half_window)
    out = pd.concat([pre, post], ignore_index=True)
    return out.rename(columns=lambda c: c.replace("_latency-90", "_latency"))


def _robust_z_change(before: np.ndarray, after: np.ndarray) -> float:
    """Robust z-score change between pre-inject and post-inject windows (BARO-style)."""
    if len(before) == 0 or len(after) == 0:
        return 0.0
    med_b = float(np.median(before))
    mad_b = float(np.median(np.abs(before - med_b))) * 1.4826
    std_b = float(np.std(before))
    scale = mad_b if mad_b > 1e-9 else (std_b if std_b > 1e-9 else 1.0)
    peak_a = float(np.max(after))
    med_a = float(np.median(after))
    # Capture both sustained shifts and sharp spikes
    z_med = abs(med_a - med_b) / scale
    z_max = abs(peak_a - med_b) / scale
    return max(z_med, 0.5 * z_max)


class RCAEvalCaseAdapter:
    """Lazy, compact DevContext tool interface over one blind RCAEval case."""

    def __init__(self, case_dir: str | Path):
        self.case_dir = Path(case_dir)
        self.task = json.loads((self.case_dir / "task.json").read_text(encoding="utf-8"))
        self.inject_time = int(self.task["inject_time"])
        win = self.task["standard_window"]
        self.win_start = int(win["start"])
        self.win_end = int(win["end"])
        self.half_window = max(60, self.inject_time - self.win_start)
        self.candidate_services = list(self.task["candidate_services"])
        self.candidate_indicators = list(self.task["candidate_indicators"])

        self._metrics_df: pd.DataFrame | None = None
        self._logs_loaded = False
        self._logs_df: pd.DataFrame | None = None
        self._traces_loaded = False
        self._traces_df: pd.DataFrame | None = None
        self.submission: dict[str, Any] | None = None

    def _get_metrics(self) -> pd.DataFrame:
        if self._metrics_df is None:
            raw = read_metrics(str(self.case_dir))
            self._metrics_df = _prepare_metrics(raw, self.inject_time, self.half_window)
        return self._metrics_df

    def _get_logs(self) -> pd.DataFrame | None:
        if not self._logs_loaded:
            self._logs_loaded = True
            self._logs_df = read_logs(str(self.case_dir))
        return self._logs_df

    def _get_traces(self) -> pd.DataFrame | None:
        if not self._traces_loaded:
            self._traces_loaded = True
            self._traces_df = read_traces(str(self.case_dir))
        return self._traces_df

    # ------------------------------------------------------------------
    # Tool implementations (compact JSON outputs)
    # ------------------------------------------------------------------
    def describe_case(self) -> dict[str, Any]:
        files = self.task.get("files", {})
        return {
            "case_id": self.task["case_id"],
            "dataset": self.task["dataset"],
            "system": self.task["system"],
            "inject_time": self.inject_time,
            "standard_window": {"start": self.win_start, "end": self.win_end},
            "available_telemetry": {
                "metrics": "metrics" in files,
                "logs": "logs" in files,
                "traces": "traces" in files,
                "deploys": False,
            },
            "candidate_services": self.candidate_services,
            "n_candidate_indicators": len(self.candidate_indicators),
        }

    def get_recent_deploys(self, service: str | None = None, limit: int = 5) -> dict[str, Any]:
        """RCAEval contains no deployment history; return empty without fabricating."""
        return {
            "available": False,
            "deploys": [],
            "note": "RCAEval has no deployment history; do not attribute faults to deploys.",
        }

    def get_service_health(self, service: str | None = None, top_k: int = 12) -> dict[str, Any]:
        """Per-service metric anomaly summary around inject_time (robust z-score)."""
        df = self._get_metrics()
        before = df[df["time"] < self.inject_time]
        after = df[df["time"] >= self.inject_time]
        top_k = max(1, min(int(top_k), 25))

        rows = []
        for col in df.columns:
            if col == "time":
                continue
            svc = to_service(col)
            if service and service.lower() not in svc.lower():
                continue
            b = before[col].to_numpy(dtype=np.float64)
            a = after[col].to_numpy(dtype=np.float64)
            if len(b) == 0 or len(a) == 0:
                continue
            if float(np.std(b)) < 1e-12 and float(np.std(a)) < 1e-12 and abs(float(np.mean(a)) - float(np.mean(b))) < 1e-12:
                continue
            z = _robust_z_change(b, a)
            rows.append({
                "metric": col,
                "service": svc,
                "z_score": round(z, 2),
                "before_mean": round(float(np.mean(b)), 4),
                "after_mean": round(float(np.mean(a)), 4),
                "after_max": round(float(np.max(a)), 4),
            })

        rows.sort(key=lambda r: r["z_score"], reverse=True)
        # Compact per-service peak z-score across all metrics
        per_svc: dict[str, dict[str, Any]] = {}
        for r in rows:
            s = r["service"]
            if s not in per_svc:
                per_svc[s] = {"service": s, "peak_z": r["z_score"], "top_metric": r["metric"]}

        return {
            "inject_time": self.inject_time,
            "service_filter": service,
            "top_metrics": rows[:top_k],
            "top_services": sorted(per_svc.values(), key=lambda x: x["peak_z"], reverse=True)[:10],
        }

    def get_recent_errors(
        self,
        service: str | None = None,
        pattern: str | None = None,
        window_seconds: int | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        """Error-first normalized log signature summary comparing before vs after inject_time."""
        df = self._get_logs()
        if df is None or df.empty:
            return {"available": False, "reason": "no logs in this case", "signatures": []}

        limit = max(1, min(int(limit), 25))
        ts_col = "timestamp" if "timestamp" in df.columns else df.columns[0]
        svc_col = "container_name" if "container_name" in df.columns else (
            "service" if "service" in df.columns else df.columns[1]
        )
        msg_col = "message" if "message" in df.columns else df.columns[-1]

        half = max(60, min(int(window_seconds), 3600)) if window_seconds else self.half_window
        t0, t1 = self.inject_time - half, self.inject_time + half

        ts = pd.to_numeric(df[ts_col], errors="coerce")
        sub = df[(ts >= t0) & (ts <= t1)].copy()
        sub["_ts"] = ts[(ts >= t0) & (ts <= t1)]
        if service:
            sub = sub[sub[svc_col].astype(str).str.contains(re.escape(service), case=False, na=False)]
        if pattern:
            try:
                rx = re.compile(pattern, re.I)
                sub = sub[sub[msg_col].astype(str).str.contains(rx, na=False)]
            except re.error:
                sub = sub[sub[msg_col].astype(str).str.contains(re.escape(pattern), case=False, na=False)]

        if sub.empty:
            return {
                "available": True,
                "service_filter": service,
                "pattern": pattern,
                "window": [t0, t1],
                "total_matched": 0,
                "signatures": [],
            }

        # Error-first: keep error-like lines if any exist; otherwise summarize all lines
        err_mask = sub[msg_col].astype(str).str.contains(_ERROR_RE, na=False)
        err_df = sub[err_mask]
        mode = "errors_only" if not err_df.empty else "all_messages_no_errors_matched"
        target = err_df if not err_df.empty else sub

        # Cap row processing on huge log dumps to keep latency low
        if len(target) > 50000:
            pre_t = target[target["_ts"] < self.inject_time].tail(25000)
            post_t = target[target["_ts"] >= self.inject_time].head(25000)
            target = pd.concat([pre_t, post_t], ignore_index=True)

        counts: dict[tuple[str, str], list[int]] = {}
        for s_val, m_val, t_val in zip(
            target[svc_col].astype(str),
            target[msg_col].astype(str),
            target["_ts"].to_numpy(),
        ):
            sig = _normalize_msg(m_val)
            pair = counts.setdefault((s_val, sig), [0, 0])
            if t_val >= self.inject_time:
                pair[1] += 1
            else:
                pair[0] += 1

        ranked = sorted(
            (
                {
                    "service": svc,
                    "pattern": sig,
                    "before": b,
                    "after": a,
                    "delta": a - b,
                }
                for (svc, sig), (b, a) in counts.items()
            ),
            key=lambda x: (x["delta"], x["after"]),
            reverse=True,
        )
        return {
            "available": True,
            "mode": mode,
            "service_filter": service,
            "window": [t0, t1],
            "total_in_window": int(len(sub)),
            "total_error_lines": int(err_mask.sum()),
            "signatures": ranked[:limit],
        }

    def trace_summary(self, service: str | None = None, top_k: int = 10) -> dict[str, Any]:
        """Per-service trace latency (p50/p90) and error rate before vs after inject_time."""
        df = self._get_traces()
        if df is None or df.empty:
            return {"available": False, "reason": "no traces in this case", "services": []}

        top_k = max(1, min(int(top_k), 20))
        svc_col = "serviceName" if "serviceName" in df.columns else (
            "service" if "service" in df.columns else df.columns[0]
        )
        dur_col = "duration" if "duration" in df.columns else None
        status_col = "statusCode" if "statusCode" in df.columns else None

        if "startTimeMillis" in df.columns:
            ts_sec = pd.to_numeric(df["startTimeMillis"], errors="coerce") / 1000.0
        elif "startTime" in df.columns:
            ts_sec = pd.to_numeric(df["startTime"], errors="coerce") / 1e6
        else:
            ts_sec = pd.Series(np.zeros(len(df)))

        t0, t1 = self.inject_time - self.half_window, self.inject_time + self.half_window
        sub = df[(ts_sec >= t0) & (ts_sec <= t1)].copy()
        sub["_ts"] = ts_sec[(ts_sec >= t0) & (ts_sec <= t1)]
        if service:
            sub = sub[sub[svc_col].astype(str).str.contains(re.escape(service), case=False, na=False)]
        if sub.empty:
            return {"available": True, "service_filter": service, "services": []}

        if dur_col:
            sub["_dur_ms"] = pd.to_numeric(sub[dur_col], errors="coerce").fillna(0.0) / 1000.0
        else:
            sub["_dur_ms"] = 0.0
        if status_col:
            st = sub[status_col].astype(str).str.strip()
            sub["_err"] = (~st.isin(["0", "200", "OK", "ok", ""])).astype(np.int32)
        else:
            sub["_err"] = 0

        rows = []
        for svc, grp in sub.groupby(svc_col, sort=False):
            pre = grp[grp["_ts"] < self.inject_time]
            post = grp[grp["_ts"] >= self.inject_time]
            b_p90 = float(np.percentile(pre["_dur_ms"], 90)) if len(pre) else 0.0
            a_p90 = float(np.percentile(post["_dur_ms"], 90)) if len(post) else 0.0
            b_err = float(pre["_err"].mean()) if len(pre) else 0.0
            a_err = float(post["_err"].mean()) if len(post) else 0.0
            rows.append({
                "service": str(svc),
                "before_n": int(len(pre)),
                "after_n": int(len(post)),
                "before_p90_ms": round(b_p90, 2),
                "after_p90_ms": round(a_p90, 2),
                "p90_ratio": round(a_p90 / max(b_p90, 0.01), 2) if len(pre) and len(post) else 0.0,
                "before_err_rate": round(b_err, 4),
                "after_err_rate": round(a_err, 4),
            })

        rows.sort(key=lambda x: (x["after_err_rate"] - x["before_err_rate"], x["p90_ratio"]), reverse=True)
        return {"available": True, "service_filter": service, "services": rows[:top_k]}

    def submit_diagnosis(self, ranks: list[str], reasoning: str = "") -> dict[str, Any]:
        valid_svcs = {s.lower() for s in self.candidate_services}
        valid_inds = {i.lower() for i in self.candidate_indicators}
        cleaned = []
        for r in ranks or []:
            item = str(r).strip().lower()
            if not item or item in cleaned:
                continue
            if item in valid_inds or item in valid_svcs:
                cleaned.append(item)
            else:
                # Keep only if it maps cleanly to a known candidate service
                svc = to_service(item)
                if svc in valid_svcs and svc not in cleaned:
                    cleaned.append(svc)
        self.submission = {"ranks": cleaned[:5], "reasoning": str(reasoning)[:500]}
        return {"accepted": True, "ranks": self.submission["ranks"]}

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if name == "describe_case":
            return _clip(self.describe_case())
        if name == "get_service_health":
            return _clip(self.get_service_health(
                service=args.get("service"),
                top_k=int(args.get("top_k", 12)),
            ))
        if name == "get_recent_errors":
            return _clip(self.get_recent_errors(
                service=args.get("service"),
                pattern=args.get("pattern"),
                window_seconds=args.get("window_seconds"),
                limit=int(args.get("limit", 12)),
            ))
        if name == "trace_summary":
            return _clip(self.trace_summary(
                service=args.get("service"),
                top_k=int(args.get("top_k", 10)),
            ))
        if name == "get_recent_deploys":
            return _clip(self.get_recent_deploys(
                service=args.get("service"),
                limit=int(args.get("limit", 5)),
            ))
        if name == "submit_diagnosis":
            return self.submit_diagnosis(
                ranks=args.get("ranks", []),
                reasoning=args.get("reasoning", ""),
            )
        return {"error": f"unknown tool {name}"}


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "describe_case",
            "description": "Case metadata: system, inject_time, available telemetry, candidate_services.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_service_health",
            "description": "Compact per-service metric anomaly summary (robust z-score before vs after inject_time).",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "Optional service name filter"},
                    "top_k": {"type": "integer", "description": "Max anomalous metrics (default 12)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_errors",
            "description": "Error-first normalized log signature summary comparing counts before vs after inject_time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "Optional service name filter"},
                    "pattern": {"type": "string", "description": "Optional regex pattern"},
                    "window_seconds": {"type": "integer", "description": "Half-window around inject_time in seconds"},
                    "limit": {"type": "integer", "description": "Max signatures (default 12)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trace_summary",
            "description": "Per-service trace latency (p90 ms) and error rate before vs after inject_time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "Optional service name filter"},
                    "top_k": {"type": "integer", "description": "Max services (default 10)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_deploys",
            "description": "Recent deployments (returns empty if the dataset has no deployment history).",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_diagnosis",
            "description": "Submit ranked top-5 root cause candidates (from candidate_services or candidate_indicators).",
            "parameters": {
                "type": "object",
                "required": ["ranks"],
                "properties": {
                    "ranks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Top-5 ranked root-cause services or <service>_<indicator> names, most likely first",
                    },
                    "reasoning": {"type": "string", "description": "Brief evidence summary"},
                },
            },
        },
    },
]
