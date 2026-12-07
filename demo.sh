#!/usr/bin/env bash
# DevContext silent demo. Run from the repo root: bash demo.sh
set -e
PY=$(command -v python || command -v python3 || command -v py || true)
[ -z "$PY" ] && PY="$CONDA_PREFIX/python.exe"
c() { printf "\n\033[1;36m# %s\033[0m\n" "$1"; sleep "${2:-3}"; }

clear
c "DevContext: runtime context (logs, deploys, health) for coding agents" 4
c "Simulated incident: order-processing is failing" 4

c "The data an on-call engineer would check, spread across 3 files:" 3
ls mock_data
sleep 3

c "One command pulls it together and diagnoses:" 3
"$PY" cli.py diagnose --service order-processing
sleep 12

c "Root cause: a deploy 3s before the error spike cut the DB pool from 20 to 5" 6

c "Also runs as an MCP server, so agents (Claude Desktop, Cursor) can call it as a tool:" 4
printf '{ "mcpServers": { "devcontext": { "command": "python", "args": ["server.py"] } } }\n'
sleep 5

c "Benchmark: 135 held-out scenarios. Rule-based 40.7% -> investigator + verifier agent 88.9%" 6
c "All incidents simulated. Repo: github.com/sid-stack001/devcontext" 5