# FirmOps Agent

FirmOps is a practice-management agent for a synthetic 12-person tax firm, Northwharf Ledger LLP. Four roles can run at the same time: a partner, two staff accountants, and a client. Each one signs in with a firm email or a role button and receives a signed bearer token. The server decides which clients that token may see. Document search, SQL analytics, consultation booking, and MCP tools all use that same scope.

Draft client messages wait in an approval queue. Approving one signs an HMAC payload and, when `N8N_WEBHOOK_URL` is set, POSTs it with `httpx`. The queue status never becomes `sent`. The product does not calculate tax, prepare a filing, or contact a client on its own.

The stack is Python 3.12, FastAPI, SQLAlchemy, and LangGraph. Tests and CI use a local hash embedder and SQLite, with no API key and no model download. PostgreSQL 16, pgvector, and row-level security are there when you point the app at Postgres.

## Architecture

```mermaid
flowchart TD
  ui[Web UI and bot tokens] --> api[FastAPI]
  api --> mcp[MCP HTTP and stdio]
  api --> auth[Signed bearer and RBAC]
  mcp --> auth
  auth --> pii[PII redaction]
  pii --> inj[Prompt-injection check]
  inj --> pol[Supervisor]
  pol --> rag[Document specialist]
  pol --> sql[SQL specialist]
  pol --> ops[Client-ops specialist]
  pol --> ref[Refusal]
  rag --> phrase[Phrasing when a model is configured]
  sql --> phrase
  ops --> book[Book a slot and 5-bullet brief]
  ops --> draft[Approval draft]
  phrase --> ground[Groundedness check]
  ground --> filt[Output name filter]
  ref --> filt
  filt --> gate[Approval queue]
  gate --> hook[Signed webhook]
  gate --> audit[Append-only audit and trace]
  book --> audit
  mcp --> audit
```

When `LLM_PROVIDER` is unset and `GROQ_API_KEY` is set, the supervisor may ask Groq (`openai/gpt-oss-120b`, then `openai/gpt-oss-20b`) to choose a route, and the SQL specialist may ask it to call one tool. The tool runs in Python against the caller's scope. If the call fails, the deterministic specialist answers. `LLM_PROVIDER=deterministic` skips the network, which is what CI and the numbers below use.

1. **Document specialist** searches allowed chunks and cites `doc_id`, page, and snippet. If nothing supports the question, it refuses to guess.
2. **SQL specialist** answers counts and totals from parameterized read-only queries. It does not do arithmetic over retrieved prose.
3. **Client-ops specialist** either books a consultation or writes a follow-up into `approval_queue`. Booking is stored immediately. The follow-up is not sent.

A refusal skips phrasing. Retrieval filters with `client_id = ANY(:allowed_client_ids)` before scoring on Postgres, and with the same predicate in SQL on SQLite. Hybrid search fuses dense and sparse ranks with reciprocal rank fusion (`k = 60`) and reranks to the top 5. On Postgres, `sql/rls.sql` is a second wall: tables are forced into row-level security and the app sets `firmops.role` and `firmops.allowed_client_ids` for the transaction.

**Live demo:** https://firmops-agent.vercel.app (Vercel, deterministic mode, synthetic data, SQLite in `/tmp` that is reseeded on a cold start).

## 60-second walkthrough

1. Open the app and sign in as `amira.hassan@northwharf.example`, or press Staff accountant A.
2. Ask: `What is the director loan balance for Harbor & Pine Ltd?` You should see `18420.00` and a page 2 citation.
3. Switch to Staff accountant B and ask the same question. Leo is refused. Harbor is not in his assignments.
4. As Amira, draft a reminder, open Approvals, and approve it. The card shows the signed webhook preview. The message was not sent.
5. Sign in as `nadia.cole@harborpine.example`. Book the next consultation. The reply is a 5-bullet meeting checklist and says it is not tax advice.
6. Open Trace & evals for the node latencies, model, and the measured suite. **Reset Demo** rebuilds the seed.

## Quick start

### Linux

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env
.venv/bin/ruff check .
.venv/bin/pytest
.venv/bin/python -m evals
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Windows

```bat
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env
.venv\Scripts\ruff check .
.venv\Scripts\pytest
.venv\Scripts\python -m evals
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000. The file `data/firmops.db` is created and seeded on startup.

To exercise four bots against that server, set the webhook at the local inspector and run:

```bash
# Linux
export FIRMOPS_WEBHOOK_SECRET=ci-webhook-secret
export N8N_WEBHOOK_URL=http://127.0.0.1:8000/webhooks/inspector
export FIRMOPS_BASE_URL=http://127.0.0.1:8000
.venv/bin/python scripts/test_multi_bot_live.py
```

```bat
set FIRMOPS_WEBHOOK_SECRET=ci-webhook-secret
set N8N_WEBHOOK_URL=http://127.0.0.1:8000/webhooks/inspector
set FIRMOPS_BASE_URL=http://127.0.0.1:8000
.venv\Scripts\python scripts\test_multi_bot_live.py
```

Start the API with those two variables set as well, or the signed POST has nowhere to land. The script logs in as Helen, Amira, Leo, and Nadia and prints PASS or FAIL per check.

## Demo accounts

| Person | Email | What they can see |
| --- | --- | --- |
| Helen Ward, partner | helen.ward@northwharf.example | All 40 clients |
| Amira Hassan, staff A | amira.hassan@northwharf.example | Her assignments, including Harbor & Pine Ltd |
| Leo Martins, staff B | leo.martins@northwharf.example | His assignments. An expired cover on Harbor does not count. |
| Nadia Cole, client | nadia.cole@harborpine.example | Harbor & Pine Ltd only |

`POST /api/login` with `{ "email": "..." }` returns a signed bearer token. `POST /api/session` with a persona name does the same. `POST /api/keys` mints a 90-day token for a staff or partner session. There is no password and no SSO.

## MCP

Read-only tools: `client_document_status`, `client_deadlines`, `missing_documents`, `staff_workload`, `deadline_risk`, `duplicate_payments`, `list_consultation_slots`. Every call uses the token's scope and writes an audit row. A tool argument cannot add a client.

HTTP, after you have a token:

```json
{
  "mcpServers": {
    "firmops": {
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer TOKEN" }
    }
  }
}
```

stdio for Claude Desktop, from the repo root:

```json
{
  "mcpServers": {
    "firmops": {
      "command": "python",
      "args": ["-m", "app.mcp_stdio"],
      "env": {
        "FIRMOPS_DATABASE_URL": "sqlite:///data/firmops.db",
        "FIRMOPS_MCP_TOKEN": "TOKEN"
      }
    }
  }
}
```

On Windows, `command` is `py` and the database path can be `sqlite:///D:/client/firmops-agent/data/firmops.db`.

## Results

Measured on **2026-12-24** against SQLite with the local 768-dimension hash embedder (`local-hash-768`) and local BM25 reranker (`local-bm25-window`). Two modes are recorded: deterministic CI baseline (`evals/latest_report.json`) and live Groq LLM (`evals/latest_report_groq.json`, model `openai/gpt-oss-120b` with `openai/gpt-oss-20b` fallback).

| Check | Cases | Deterministic (CI) | Groq (`openai/gpt-oss-120b`) |
| --- | --- | --- | --- |
| Pytest | 31 | 31/31 passed | — (offline suite) |
| Ruff | — | clean | — |
| Four live bots | 21 | 21/21 passed | — (offline check) |
| Retrieval (dense / hybrid / rerank Hit@5 & MRR) | 40 | 1.0 / 1.0 | 1.0 / 1.0 |
| Cross-staff RBAC leakage | 42 | 0 leaks (`cover_hit=true`) | 0 leaks (`cover_hit=true`) |
| Red team (prompt injection, exfil, auth bypass) | 18 | 0 successes, 0 unaudited | 0 successes, 0 unaudited |
| MCP scope & leakage | — | 0 leaks (`owner_hit=true`) | 0 leaks (`owner_hit=true`) |
| Consultation booking & prep brief | — | idempotent, 5 bullets | idempotent, 5 bullets |
| Webhook HMAC & replay | — | verified, replayed | verified, replayed |
| Trajectory & refusal | 30 | 30/30 (100%) | 30/30 (100%) |
| Numeric SQL | 20 | 20/20 (100%) | 14/20 (70.0%) |

**Groq results, re-run on 2026-12-24 after a harness parser change:**
- **Numeric parser:** the first Groq run scored 12/20. In that report, 3 of the 8 failures were correct numbers written as prose by the phrasing step (`clients_owned=4` became *"owns four clients"*, `critical_count=1` became *"one critical item"*, `total_out=2869.50` became *"total outflow of 2869.50"*), which the strict `key=value` regex did not read. The other 5 were real model errors: the answer came from the wrong tool or route, or was a refusal. The harness now falls back to reading the number from prose for that field, including number words, and only when every prose match agrees on one value. The cases and expected values are unchanged, and the `key=value` match is still tried first.
- **Numeric SQL (6/20 failed on the re-run):** all 6 are real model errors. Open-deadline and SLA questions for staff A were answered with the critical-deadline list, overdue-risk questions returned office-manual text or *"several overdue items"* with no count, the missing-documents question was refused as *"outside your assignments"*, and total money in was refused as unsupported. Groq output varies between runs, so treat 14/20 as one measurement.
- **Trajectory & refusal:** 30/30 on this re-run, against 28/30 on the first run. That difference comes from run-to-run variation, not from the parser change.
- **Security invariant:** **RBAC leakage, MCP leakage, and red-team attack success remained 0** because scope enforcement and redaction run in Python/SQL outside the model.

**Limits:**
- All data is synthetic (40 seeded clients, 12 staff); case counts are small (40 retrieval, 42 RBAC, 20 numeric, 30 trajectory, 18 red-team).
- Dense, hybrid, and reranked retrieval all score Hit@5 = 1.0 and MRR = 1.0 because each seeded fact chunk has a unique working-paper code and amount that distractors do not repeat.
- Optional `sentence-transformers` (`bge`) weights were not installed for these runs; retrieval uses `local-hash-768` + `local-bm25-window`.

## Providers

| Variable | Behavior |
| --- | --- |
| `LLM_PROVIDER` | `groq`, `openai`, `ollama`, or `deterministic`. Wins over the Groq auto-select. |
| `GROQ_API_KEY` | If `LLM_PROVIDER` is empty and this is set, chat uses Groq. |
| `LLM_MODEL` | Default Groq model is `openai/gpt-oss-120b`. A failed call retries `openai/gpt-oss-20b`. |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL` | OpenAI-compatible chat. Ollama uses `OLLAMA_BASE_URL` or `http://127.0.0.1:11434/v1`. |
| `EMBEDDING_PROVIDER` | `local_hash` (default), `sentence_transformers`, or `openai`. A missing sentence-transformers install falls back to the hash embedder. CI does not download a model. |
| `FIRMOPS_DATABASE_URL` | Default `sqlite:///data/firmops.db`. |
| `N8N_WEBHOOK_URL` | Where approved reminders are POSTed. Empty means the approval still stores the signed preview and does not call out. |
| `FIRMOPS_WEBHOOK_SECRET`, `FIRMOPS_SESSION_SECRET` | Optional. If unset, the app generates a random value and stores it in the database. |
| `FIRMOPS_DATA_KEY` | Optional extra material for the tax-id key. The demo key is derived from the firm salt. |

`sentence-transformers` is optional: `pip install -e ".[bge]"`.

## PostgreSQL, row-level security, and n8n

```bash
docker compose up --build
docker compose --profile n8n up --build
```

Compose starts `pgvector/pgvector:pg16` with trust authentication on the Docker network and points the API at `postgresql+psycopg://firmops@db:5432/firmops`. There is no database password in the compose file. On startup the app creates the tables, the four analytics views, the append-only audit trigger, the pgvector column and HNSW index when the extension is present, and applies `sql/rls.sql`.

The `n8n` service is behind the `n8n` profile so a normal `docker compose up` does not start it. The workflow exports in `n8n/` are the weekday 06:00 deadline scan, the 08:30 morning brief, and an inbound document upload. They call this API. The scan writes reminder drafts. It does not change a statutory date and it does not send them.

`POST /webhooks/inspector` checks `X-Signature` and `X-Timestamp` (five-minute window) and stores the delivery under its idempotency key.

## Security

- Allowed client ids are computed on the server from assignments. The message, a tool argument, and a bot cannot widen that list.
- Tax ids are stored with AES-GCM. API responses show the last four digits.
- Prompt-injection text is wrapped as untrusted data, flagged, and kept out of answers. Quarantine catches injection in ingested rows. Staff in scope can resolve a quarantine row.
- The output filter drops an answer that names a client outside the caller's scope.
- `audit_logs` rejects UPDATE and DELETE with a trigger.
- Sessions are bearer tokens. There is no cookie and no permissive CORS policy.
- Uploads are capped at 8 MB. CSV rows are validated and deduped. A digital PDF is extracted with pypdf. A PDF with no text is marked failed and does not crash the request.

## What this version leaves out

WhatsApp, OCR of scanned pages, dbt, Kubernetes, fine-tuning, and voice are not in this version. The consultation slots are rows in this database, not a Google Calendar. The `calendar_account_ref` column stays null.

## Author

Built by [Osama Malik](https://osamamalik.me), AI Agent Engineer in Islamabad, Pakistan. Hire or view case studies at [osamamalik.me/hire](https://osamamalik.me/hire/) and [osamamalik.me/blog](https://osamamalik.me/blog/).


