# Using the agent

Everything here runs on the built-in fixture retriever: no key, no signup, no network.
Requires Python 3.12+. On Windows, activate with `.venv\Scripts\activate`.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
```

## Command line

```bash
python -m agentic_rag.research --question "Why use reciprocal rank fusion?" --retriever fake
```

The JSON goes to stdout and a one-line summary to stderr, so `| jq` works without a flag.

## Library

```python
from agentic_rag.agent import run_research

state = run_research("What does hybrid retrieval buy over dense retrieval alone?")
state.status         # <ResearchStatus.DONE: 'done'>
state.stop_reason    # 'evidence_sufficient'
state.steps_taken    # 1
[c.marker for c in state.citations]
[e.event for e in state.trace]
```

A `Note` is `{id, claim, source, citation}`: the claim is the retrieved chunk verbatim and
`citation` is the chunk id behind it. The stop rule scores grounded, on-topic notes and the
question terms they cover, never the note count alone ([ADR-0004](adr/0004-notes-are-a-store.md)).

## HTTP and the web page

```bash
uvicorn agentic_rag.main:app --port 8010
```

The page is at <http://127.0.0.1:8010/>, the API document at <http://127.0.0.1:8010/docs>.
The page always uses the fixture retriever.

```bash
curl -s http://127.0.0.1:8010/v1/research \
  -H "content-type: application/json" \
  -d '{"question":"Why use reciprocal rank fusion?","retriever":"fake"}'
```

| Route | What it does |
| --- | --- |
| `GET /health` | Liveness and version. |
| `POST /v1/research` | One run: status, report, citations, trace. |
| `GET /v1/research/stream` | The same run as server-sent events. |
| `POST /v1/research/trace` | Runs the question and returns the events as an attachment. |
| `GET /v1/runs/{id}` | A stored run; `/run.json` and `/trace.json` download it. |
| `POST /v1/runs/compare` | Field differences between two downloaded runs; page at `/compare` ([ADR-0005](adr/0005-compare-on-payloads.md)). |
| `POST /v1/experiments/pack` | A pack with a diff and a hash; page at `/pack`. |
| `GET /metrics` | Prometheus text. Counters are per process; question text is never a label. |

Stored runs live in the memory of one process. Download a run if you want to keep it.

## Using production-rag as the retriever

Set `PRODUCTION_RAG_URL` and pass `retriever=http`. The agent reads the `citations` of
`POST /v1/query`, not the generated answer. Without the URL the request fails with
`capability_missing`; it never falls back to the fixture and labels it as real output.
This path is tested against a mock transport only.

## Evaluation

```bash
python -m agentic_rag.evals.run
```

48 hand-written cases ([schema](../data/eval/README.md)). It checks control flow: stop
reasons, budgets, citations present and refusals. It does not measure answer quality.

## Screenshots

[A grounded answer](assets/ui-done.png), [an expanded trace](assets/ui-trace.png) and
[a budget that ran out](assets/ui-budget.png). Rebuild them with
`pip install -e ".[docs]"`, `playwright install chromium`, `python scripts/capture_ui.py`.
The trace capture predates the `note_added` events.
