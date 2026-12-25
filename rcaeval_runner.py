"""
rcaeval_runner.py - Blind task exporter, 5-condition runner, and scorer for RCAEval.

Supports Hugging Face parquet data (`phamquiluan/RCAEval`, `cases.parquet` + `re2*` / `re3*`)
and writes predictions in the exact JSONL format required by `rcaeval-agent evaluate`
(see RCAEval `docs/AGENTS.md` and `docs/examples/baro_agent.py`).

Conditions:
  a) baro                BARO statistical baseline (RCAEval.e2e.baro)
  b) llm_raw             Single-shot LLM, tools off (compact case summary)
  c) ref                 rcaeval-agent run reference LLM agent (LiteLLM)
  d) devcontext_agent    DevContext investigator tool-calling loop
  e) devcontext_verified DevContext investigator + verifier pipeline

Usage:
  python rcaeval_runner.py export --dataset re2-ob --hf-dir rcaeval_data/hf --out agent_tasks
  python rcaeval_runner.py run --dataset re2-ob --tasks agent_tasks/re2-ob --method baro --split test
  python rcaeval_runner.py eval --dataset re2-ob --tasks agent_tasks/re2-ob --predictions results/rcaeval/re2-ob/baro_test.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from RCAEval.agent.export import ANSWER_FORMAT, SCHEMA_VERSION, STANDARD_LENGTH, place, system_of
from RCAEval.agent.predictions import evaluate as rcaeval_evaluate, load_answers, load_predictions
from RCAEval.benchmark.scoring import fault_to_indicator, indicator_ranks, to_service
from RCAEval.classes.graph import Node
from RCAEval.e2e import baro
from RCAEval.utility import read_metrics

from rcaeval_adapter import RCAEvalCaseAdapter, TOOL_SCHEMAS

HF_PREFIX = {
    "re2-ob": "re2ob",
    "re2-ss": "re2ss",
    "re2-tt": "re2tt",
    "re3-ob": "re3ob",
}

DS_LABEL = {
    "re2-ob": "RE2-OB",
    "re2-ss": "RE2-SS",
    "re2-tt": "RE2-TT",
    "re3-ob": "RE3-OB",
}

MAX_STEPS = 8

INVESTIGATOR_PROMPT = """You are an SRE diagnosing a real microservice failure from blind telemetry.
Use the tools to inspect anomalies, error logs, and traces (when available), then call submit_diagnosis with a ranked top-5 list of root-cause candidates.

Rules:
- Only use names from candidate_services (e.g. "checkoutservice") or candidate_indicators (e.g. "checkoutservice_cpu").
- Always check get_service_health and get_recent_errors (and trace_summary when traces are available) before submitting.
- Do not blame deployments; RCAEval has no deployment history.
- Rank the most likely root cause FIRST (up to 5 unique entries)."""

VERIFIER_PROMPT = """You are a skeptical reviewer checking an SRE's top-5 root cause ranking against the tool outputs.
Verify that the top-ranked service/indicator is actually supported by anomalous metrics, error logs, or trace latency/errors in the tool outputs.
You may re-order or revise the top-5 list using ONLY names from candidate_services or candidate_indicators.
Respond with JSON only:
{"ranks": ["<best>", "<2nd>", "<3rd>", "<4th>", "<5th>"], "reasoning": "<one concise sentence>"}"""


def wilson_ci(p: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def split_cases(case_ids: list[str], split: str, dev_frac: float = 0.2, seed: int = 42) -> list[str]:
    """Deterministic 20% dev (prompt iteration) / 80% test (reported) split."""
    if split == "all":
        return list(case_ids)
    ids = sorted(case_ids)
    rng = random.Random(seed)
    rng.shuffle(ids)
    n_dev = max(1, int(round(len(ids) * dev_frac)))
    dev_set = set(ids[:n_dev])
    if split == "dev":
        return [c for c in case_ids if c in dev_set]
    return [c for c in case_ids if c not in dev_set]


def _case_id_order(dataset: str, sources: list[str]) -> list[str]:
    return sorted(sources, key=lambda s: hashlib.sha256(f"{dataset}:{s}".encode()).hexdigest())


def export_hf_subset(
    dataset: str,
    hf_dir: str | Path,
    out_dir: str | Path = "agent_tasks",
    force: bool = False,
    copy: bool = False,
) -> tuple[Path, Path]:
    """Export one HF-parquet RCAEval subset as a blind task view + separate answers.jsonl."""
    if dataset not in DS_LABEL:
        raise ValueError(f"Unsupported dataset {dataset!r}; choose from {sorted(DS_LABEL)}")
    hf_path = Path(hf_dir)
    cases_parquet = hf_path / "cases.parquet"
    if not cases_parquet.exists():
        raise FileNotFoundError(f"Missing {cases_parquet}. Download with huggingface_hub first.")

    df = pd.read_parquet(cases_parquet)
    sub = df[df["dataset"] == DS_LABEL[dataset]].copy()
    if sub.empty:
        raise ValueError(f"No rows for {DS_LABEL[dataset]} in {cases_parquet}")

    sources = [c for c in sub["case"].tolist() if (hf_path / c / "metrics.parquet").exists()]
    if not sources:
        raise FileNotFoundError(f"No downloaded parquet case dirs for {dataset} under {hf_path}")
    by_case = {r["case"]: r for r in sub.to_dict("records")}

    task_dir = Path(out_dir) / dataset
    answers_path = Path(out_dir) / f"{dataset}.answers.jsonl"
    if task_dir.exists() or answers_path.exists():
        if not force:
            raise FileExistsError(f"{task_dir} or {answers_path} already exists (pass --force)")
        shutil.rmtree(task_dir, ignore_errors=True)
        if answers_path.exists():
            answers_path.unlink()
    (task_dir / "cases").mkdir(parents=True, exist_ok=True)

    half = STANDARD_LENGTH * 60 // 2
    case_ids, answers = [], []
    for i, src_name in enumerate(_case_id_order(dataset, sources), start=1):
        row = by_case[src_name]
        src_dir = hf_path / src_name
        case_id = f"{dataset}-{i:04d}"
        case_dir = task_dir / "cases" / case_id
        case_dir.mkdir(parents=True, exist_ok=True)

        inject_time = int(row["inject_time"])
        files = {}
        for key, fname in (("metrics", "metrics.parquet"), ("logs", "logs.parquet"), ("traces", "traces.parquet")):
            sp = src_dir / fname
            if sp.exists():
                place(str(sp), str(case_dir / fname), copy)
                files[key] = fname

        # Candidate vocabulary matching RCAEval main.py / export.py
        raw_cols = list(pd.read_parquet(case_dir / "metrics.parquet").columns)
        indicators = []
        for c in raw_cols:
            if c in ("time", "time.1") or c.endswith("_latency-50"):
                continue
            if c.endswith("_latency-90"):
                c = c[: -len("-90")]
            if c not in indicators:
                indicators.append(c)
        services = sorted({to_service(c) for c in indicators})
        service = str(row["root_cause_service"])
        fault = str(row["fault"])
        indicator = fault_to_indicator(fault, dataset)
        in_candidates = service in services
        ind_in_candidates = indicator is not None and Node(service, indicator) in indicator_ranks(indicators)

        task = {
            "schema_version": SCHEMA_VERSION,
            "case_id": case_id,
            "dataset": dataset,
            "system": system_of(dataset),
            "inject_time": inject_time,
            "standard_window": {"start": inject_time - half, "end": inject_time + half},
            "files": files,
            "candidate_services": services,
            "candidate_indicators": indicators,
            "answer_format": ANSWER_FORMAT,
        }
        (case_dir / "task.json").write_text(json.dumps(task, indent=2), encoding="utf-8")

        case_ids.append(case_id)
        answers.append({
            "case_id": case_id,
            "dataset": dataset,
            "source": src_name,
            "service": service,
            "fault": fault,
            "indicator": indicator,
            "answer_in_candidates": in_candidates,
            "indicator_in_candidates": ind_in_candidates,
            "n_candidate_services": len(services),
            "n_candidate_indicators": len(indicators),
        })

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "dataset": dataset,
        "system": system_of(dataset),
        "n_cases": len(case_ids),
        "case_ids": case_ids,
        "answer_format": ANSWER_FORMAT,
    }
    (task_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    answers_path.write_text("\n".join(json.dumps(a) for a in answers) + "\n", encoding="utf-8")
    return task_dir, answers_path


# ----------------------------------------------------------------------
# Condition runners
# ----------------------------------------------------------------------
def _make_llm(run: int = 0, client=None):
    import agent as dev_agent
    return dev_agent.LLM(client=client, run=run)


def run_baro_case(case_dir: Path) -> dict[str, Any]:
    task = json.loads((case_dir / "task.json").read_text(encoding="utf-8"))
    t0 = time.perf_counter()
    df = read_metrics(str(case_dir))
    df = df.drop(columns=["time.1"], errors="ignore")
    df = df.loc[:, ~df.columns.str.endswith("_latency-50")]
    df = df.replace([np.inf, -np.inf], np.nan).ffill().fillna(0)
    inject_time = int(task["inject_time"])
    half = inject_time - int(task["standard_window"]["start"])
    df = pd.concat(
        [df[df["time"] < inject_time].tail(half), df[df["time"] >= inject_time].head(half)],
        ignore_index=True,
    )
    df = df.rename(columns=lambda c: c.replace("_latency-90", "_latency"))
    ranks = baro(df, inject_time, dataset=task["dataset"])["ranks"][:5]
    return {
        "case_id": task["case_id"],
        "ranks": [str(r).strip().lower() for r in ranks],
        "model": "baro",
        "usage": {"wall_time_s": round(time.perf_counter() - t0, 3)},
    }


def _parse_ranks_json(text: str, adapter: RCAEvalCaseAdapter) -> tuple[list[str], str]:
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return [], ""
    ranks = obj.get("ranks") if isinstance(obj, dict) else []
    reasoning = str(obj.get("reasoning", ""))[:500] if isinstance(obj, dict) else ""
    res = adapter.submit_diagnosis(ranks if isinstance(ranks, list) else [], reasoning)
    return res["ranks"], reasoning


def run_llm_raw_case(case_dir: Path, client=None, run: int = 0) -> dict[str, Any]:
    t0 = time.perf_counter()
    adapter = RCAEvalCaseAdapter(case_dir)
    llm = _make_llm(run=run, client=client)
    bundle = {
        "case": adapter.describe_case(),
        "metrics": adapter.call("get_service_health", {"top_k": 10}),
        "logs": adapter.call("get_recent_errors", {"limit": 8}),
        "traces": adapter.call("trace_summary", {"top_k": 8}),
    }
    prompt = (
        "Rank the top-5 most likely root causes from candidate_services or candidate_indicators.\n"
        f"EVIDENCE:\n{json.dumps(bundle, default=str)}\n\n"
        'Respond with JSON only: {"ranks": ["<1st>", "<2nd>", "<3rd>", "<4th>", "<5th>"], "reasoning": "<brief>"}'
    )
    msg = llm.chat([{"role": "user", "content": prompt}], json_mode=True)
    ranks, reasoning = _parse_ranks_json(msg["content"], adapter)
    u = llm.usage()
    return {
        "case_id": adapter.task["case_id"],
        "ranks": ranks,
        "reasoning": reasoning,
        "model": f"llm_raw/{llm.model}",
        "usage": {
            "total_tokens": u["tokens"],
            "llm_calls": u["calls"],
            "api_latency_s": u["latency_s"],
            "wall_time_s": round(time.perf_counter() - t0, 3),
        },
    }


def run_devcontext_case(case_dir: Path, verify: bool = False, client=None, run: int = 0) -> dict[str, Any]:
    t0 = time.perf_counter()
    adapter = RCAEvalCaseAdapter(case_dir)
    llm = _make_llm(run=run, client=client)
    meta = adapter.describe_case()
    messages = [
        {"role": "system", "content": INVESTIGATOR_PROMPT},
        {
            "role": "user",
            "content": (
                f"Diagnose case {meta['case_id']} ({meta['system']}, inject_time={meta['inject_time']}).\n"
                f"Available telemetry: {json.dumps(meta['available_telemetry'])}\n"
                f"Candidate services: {json.dumps(meta['candidate_services'])}"
            ),
        },
    ]
    seen: list[str] = []
    tool_calls = 0
    for _ in range(MAX_STEPS):
        msg = llm.chat(messages, tools=TOOL_SCHEMAS, tool_choice="required")
        if not msg["tool_calls"]:
            break
        messages.append({"role": "assistant", "content": msg["content"], "tool_calls": msg["tool_calls"]})
        for tc in msg["tool_calls"]:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            tool_calls += 1
            if name == "submit_diagnosis":
                adapter.submit_diagnosis(args.get("ranks", []), args.get("reasoning", ""))
                break
            out = adapter.call(name, args)
            out_s = json.dumps(out, default=str)
            seen.append(f"[{name} {json.dumps(args)}] {out_s}")
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out_s})
        if adapter.submission is not None:
            break

    draft = adapter.submission or {"ranks": [], "reasoning": "did not submit"}
    ranks = draft["ranks"]
    reasoning = draft["reasoning"]

    if verify:
        transcript = "\n".join(seen)[:6000]
        v_user = (
            f"CANDIDATE SERVICES: {json.dumps(meta['candidate_services'])}\n"
            f"DRAFT: {json.dumps(draft)}\n\n"
            f"TOOL OUTPUTS:\n{transcript}"
        )
        v_msg = llm.chat(
            [{"role": "system", "content": VERIFIER_PROMPT}, {"role": "user", "content": v_user}],
            json_mode=True,
        )
        v_ranks, v_reason = _parse_ranks_json(v_msg["content"], adapter)
        if v_ranks:
            ranks, reasoning = v_ranks, v_reason or reasoning

    u = llm.usage()
    label = "devcontext_verified" if verify else "devcontext_agent"
    return {
        "case_id": adapter.task["case_id"],
        "ranks": ranks,
        "reasoning": reasoning,
        "model": f"{label}/{llm.model}",
        "usage": {
            "total_tokens": u["tokens"],
            "llm_calls": u["calls"],
            "tool_calls": tool_calls,
            "api_latency_s": u["latency_s"],
            "wall_time_s": round(time.perf_counter() - t0, 3),
        },
    }


def evaluate_predictions(tasks_dir: Path, predictions_path: Path, split: str = "all") -> dict[str, Any]:
    answers_path = tasks_dir.parent / f"{tasks_dir.name}.answers.jsonl"
    all_answers = load_answers(str(answers_path))
    manifest = json.loads((tasks_dir / "manifest.json").read_text(encoding="utf-8"))
    selected = set(split_cases(manifest["case_ids"], split))
    answers = [a for a in all_answers if a["case_id"] in selected]
    preds = load_predictions(str(predictions_path), [a["case_id"] for a in answers])
    summary, rows = rcaeval_evaluate(answers, preds, max_k=5, predictions_path=None)

    # Attach 95% Wilson CIs
    for level in ("service", "indicator"):
        block = summary.get(level)
        if not block:
            continue
        n = block["n"]
        block["wilson_ci_95"] = {
            k: [round(x, 4) for x in wilson_ci(block[k], n)]
            for k in ("AC@1", "AC@3", "AC@5", "Avg@5")
        }
    return {"summary": summary, "rows": rows}


def print_summary(label: str, result: dict[str, Any]) -> None:
    s = result["summary"]
    svc = s["service"]
    print(f"\n=== {label} ({s['n_predicted']}/{s['n_cases']} predicted) ===")
    for k in ("AC@1", "AC@3", "AC@5", "Avg@5"):
        lo, hi = svc["wilson_ci_95"][k]
        print(f"  {k:<8} {svc[k]:.3f}  (95% CI [{lo:.3f}, {hi:.3f}])")
    print(f"  Chance@5 {svc['Chance@5']:.3f}   Lift@5 {svc['Lift@5']:.3f}")
    if s.get("service_by_fault"):
        print("  Avg@5 by fault (service):", {f: round(v["Avg@5"], 3) for f, v in s["service_by_fault"].items()})
    if s.get("usage"):
        print("  Usage mean:", {k: round(v["mean"], 3) for k, v in s["usage"].items()})


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--dataset", required=True, choices=sorted(DS_LABEL))
    p_exp.add_argument("--hf-dir", default="rcaeval_data/hf")
    p_exp.add_argument("--out", default="agent_tasks")
    p_exp.add_argument("--force", action="store_true")
    p_exp.add_argument("--copy", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--dataset", required=True, choices=sorted(DS_LABEL))
    p_run.add_argument("--tasks", required=True, type=Path)
    p_run.add_argument("--method", required=True, choices=["baro", "llm_raw", "devcontext_agent", "devcontext_verified"])
    p_run.add_argument("--split", default="test", choices=["dev", "test", "all"])
    p_run.add_argument("--out", type=Path, default=None)
    p_run.add_argument("--run-idx", type=int, default=0)

    p_eval = sub.add_parser("eval")
    p_eval.add_argument("--tasks", required=True, type=Path)
    p_eval.add_argument("--predictions", required=True, type=Path)
    p_eval.add_argument("--split", default="test", choices=["dev", "test", "all"])
    p_eval.add_argument("--json-out", type=Path, default=None)

    args = ap.parse_args()
    if args.cmd == "export":
        tdir, apath = export_hf_subset(args.dataset, args.hf_dir, args.out, force=args.force, copy=args.copy)
        print(f"Exported {args.dataset} -> {tdir} (answers: {apath})")
    elif args.cmd == "run":
        manifest = json.loads((args.tasks / "manifest.json").read_text(encoding="utf-8"))
        case_ids = split_cases(manifest["case_ids"], args.split)
        out_path = args.out or Path(f"results/rcaeval/{args.dataset}/{args.method}_{args.split}.jsonl")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as f:
            for i, cid in enumerate(case_ids, 1):
                cdir = args.tasks / "cases" / cid
                if args.method == "baro":
                    pred = run_baro_case(cdir)
                elif args.method == "llm_raw":
                    pred = run_llm_raw_case(cdir, run=args.run_idx)
                elif args.method == "devcontext_agent":
                    pred = run_devcontext_case(cdir, verify=False, run=args.run_idx)
                else:
                    pred = run_devcontext_case(cdir, verify=True, run=args.run_idx)
                f.write(json.dumps(pred) + "\n")
                f.flush()
                print(f"[{i}/{len(case_ids)}] {cid} -> {pred['ranks'][:3]}", flush=True)
        ev = evaluate_predictions(args.tasks, out_path, split=args.split)
        print_summary(f"{args.dataset} / {args.method} / {args.split}", ev)
        summary_path = out_path.with_suffix(".summary.json")
        summary_path.write_text(json.dumps(ev["summary"], indent=2), encoding="utf-8")
    elif args.cmd == "eval":
        ev = evaluate_predictions(args.tasks, args.predictions, split=args.split)
        print_summary(args.predictions.name, ev)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(ev["summary"], indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
