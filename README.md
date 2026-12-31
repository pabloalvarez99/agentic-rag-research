<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/readme/header-dark.svg">
  <img alt="agentic-rag-research" src="docs/readme/header-light.svg" width="900">
</picture>

A research agent that looks up what it needs in steps, answers only with cited passages,
and says so when it cannot answer.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/readme/run-dark.svg">
  <img alt="Terminal session: one question answered with two cited passages, one question refused for lack of evidence, and the text of the report" src="docs/readme/run-light.svg" width="900">
</picture>

The session above is real output, also kept as [text](docs/readme/run.txt).

## Try it

Python 3.12+, no API key. On Windows, activate with `.venv\Scripts\activate`.

```bash
git clone https://github.com/pabloalvarez99/agentic-rag-research && cd agentic-rag-research
python -m venv .venv && . .venv/bin/activate
pip install -e .
uvicorn agentic_rag.main:app --port 8010
```

Open <http://127.0.0.1:8010/> and press **Run research**. The command line, the API and the
library are in [docs/USAGE.md](docs/USAGE.md).

## What is different

- **It refuses.** A question the corpus cannot answer ends as `refused` with a reason, not
  with an invented paragraph. All 12 unanswerable cases in the
  [golden set](data/eval/golden_research.jsonl) are refused.
- **It always ends.** A step budget and a cap per tool are enforced in the run's state, and
  no sub-question is retrieved twice ([ADR-0002](docs/adr/0002-step-budget.md)).
- **Every run explains itself.** The trace lists each step, tool call, note and the reason it
  stopped. The same input gives the same trace, so tests can assert on it.
- **Two runs can be compared.** Download them and diff them field by field
  ([ADR-0005](docs/adr/0005-compare-on-payloads.md)).

## Limits

- The default retriever is a small fixture corpus, and the planner, critic and writer are
  deterministic rules. This shows how the loop behaves, not how good an answer is.
- The [production-rag](https://github.com/pabloalvarez99/production-rag) retriever is
  optional and tested only against a mock.
- No authentication, rate limiting or durable storage. Do not expose it to an untrusted
  network ([SECURITY.md](SECURITY.md)).
- There is no hosted demo: it has been paused since November 2026.

## How it works

```text
question -> plan -> retrieve -> critique -> cited report
                       ^            |-----> refusal with a reason
                       |------------|  a gap is named and steps remain
```

Only `critique` ends the loop. A run finishes as `done`, `budget_exhausted` (cited findings
plus what is still missing) or `refused`. Details are in
[docs/architecture.md](docs/architecture.md) and [docs/adr/](docs/adr/).

This is the second of five related projects ([the map](docs/PORTFOLIO.md)).

## License

MIT, see [LICENSE](LICENSE). Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).
