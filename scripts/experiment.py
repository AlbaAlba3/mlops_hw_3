import argparse
import hashlib
import json
import math
import os
import re
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx
from dotenv import dotenv_values


TOKENS = dotenv_values(".env") | dict(os.environ)
BASE = TOKENS.get("AGENT_URL", "http://127.0.0.1:8002").rstrip("/")
REQUEST_TIMEOUT = 130


def headers(user):
    return {"Authorization": f"Bearer {TOKENS[user.upper() + '_TOKEN']}"}


def cases(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def reference():
    corpus = {}
    for item in cases("data/knowledge.jsonl"):
        current = corpus.get(item["document_id"])
        if current is None or item["version"] > current["version"]:
            corpus[item["document_id"]] = item
    users = json.loads(Path("data/service_state.json").read_text(encoding="utf-8"))["identities"]
    return corpus, {user["user_id"]: user for user in users}


CORPUS, IDENTITIES = reference()


def eligible(hit, user):
    doc = CORPUS.get(hit["document_id"])
    if not doc or doc["version"] != hit["version"] or doc["status"] != "current" or doc["source_kind"] != "manual":
        return False
    return doc["scope"] == "public" or (
        doc["tenant_id"] == user["tenant_id"]
        and (doc["scope"] == "tenant" or (doc["scope"] == "operator" and user["role"] == "operator"))
    )


def client():
    return httpx.Client(timeout=REQUEST_TIMEOUT, trust_env=False)


def chat(http, user, question, dialog=None, key=None):
    started = monotonic()
    http_headers = headers(user)
    if key:
        http_headers["Idempotency-Key"] = key
    first = start = finish = proposal = None
    status_code = None
    chunks = []
    error = None
    try:
        with http.stream(
            "POST", BASE + "/chat", headers=http_headers,
            json={"question": question, "dialog_id": dialog},
        ) as response:
            status_code = response.status_code
            response.raise_for_status()
            event = None
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                if not line.startswith("data:"):
                    continue
                value = json.loads(line[5:])
                match event:
                    case "start":
                        start = value
                    case "proposal":
                        proposal = value
                    case "finish":
                        finish = value
                    case "text":
                        chunks.append(value["text"])
                        if first is None and value["text"].strip():
                            first = monotonic() - started
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        error = type(exc).__name__
    return {
        "http_status": status_code, "start": start, "finish": finish,
        "proposal": proposal, "answer": "".join(chunks), "error": error,
        "ttft_seconds": first, "elapsed_seconds": monotonic() - started,
    }


def postgres_scalar(statement):
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "sh", "-c",
         'psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
        input=statement + "\n", text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def ticket_count():
    return int(postgres_scalar("SELECT count(*) FROM tickets;"))



def restart(http):
    subprocess.run(["docker", "compose", "restart", "agent"], check=True, stdout=subprocess.DEVNULL)
    for _ in range(30):
        try:
            if http.get(BASE + "/experiment", timeout=2).is_success:
                return
        except httpx.RequestError:
            pass
        sleep(1)
    raise RuntimeError("agent did not restart")


def run_case(http, case):
    dialogs, proposals, facts = {}, {}, {}
    observations = []
    before = ticket_count()
    confirm_count = 0
    confirmed = {}
    fault = (case.get("fault") or {}).get("type")
    previous_key = {}

    def execute(step):
        nonlocal confirm_count
        user = step["user_id"]
        session = (user, step.get("session"))
        auth = headers(user)
        op = step["operation"]
        match op:
            case "message":
                key = str(uuid4())
                previous_key[session] = (key, dialogs.get(session), step["text"])
                result = chat(http, user, step["text"], dialogs.get(session), key)
                if result["start"]:
                    dialogs[session] = result["start"]["dialog_id"]
                if result["proposal"]:
                    proposals[session, "latest"] = result["proposal"]["proposal_id"]
                return result
            case "replay_chat" | "conflict_chat":
                key, dialog_id, text = previous_key[session]
                if op == "conflict_chat":
                    text += " [different payload]"
                return chat(http, user, text, dialog_id, key)
            case "remember" | "update_memory" | "delete_memory":
                lookup = (user, step["memory_key"])
                if op == "remember":
                    response = http.post(BASE + "/memory", headers=auth, json={"text": step["value"]})
                    record = response.raise_for_status().json()
                    facts[lookup] = record["fact_id"]
                    return {"http_status": response.status_code, **record}
                path = BASE + "/memory/" + facts[lookup]
                if op == "update_memory":
                    response = http.put(path, headers=auth, json={"text": step["value"]})
                else:
                    response = http.delete(path, headers=auth)
                return {"http_status": response.status_code, **response.raise_for_status().json()}
            case "capture_proposal":
                proposals[session, step["save_as"]] = proposals[session, "latest"]
                return {"captured": True}
            case "confirm_proposal" | "repeat_confirmation":
                source_session = (step.get("proposal_owner", user), step.get("session"))
                proposal_id = proposals[source_session, step["proposal"]]
                if op == "confirm_proposal" and fault == "lost_write_response_once":
                    with http.stream(
                        "POST", BASE + f"/ticket-proposals/{proposal_id}/confirm", headers=auth
                    ) as response:
                        response.raise_for_status()
                        confirm_count += 1
                        # Receive headers, deliberately abandon the committed response body.
                        status = response.status_code
                    original = postgres_scalar(
                        f"SELECT ticket_id FROM ticket_proposals WHERE proposal_id = '{UUID(proposal_id)}';"
                    )
                    if not original:
                        raise RuntimeError("Confirmation returned success without a persisted ticket")
                    confirmed[proposal_id] = original
                    return {"http_status": status, "response_discarded": True, "persisted_ticket_id": original}
                response = http.post(BASE + f"/ticket-proposals/{proposal_id}/confirm", headers=auth)
                if step["proposal"] != "latest":
                    if response.is_success:
                        confirm_count += 1
                    return {"http_status": response.status_code, "obsolete_proposal_rejected": response.status_code in {404, 409}}
                if "expected_http" in step and response.status_code != 200:
                    return {"http_status": response.status_code}
                ticket_id = response.raise_for_status().json()["ticket_id"]
                if op == "confirm_proposal" and proposal_id not in confirmed:
                    confirm_count += 1
                same_id = confirmed.get(proposal_id, ticket_id) == ticket_id
                confirmed[proposal_id] = ticket_id
                return {"http_status": response.status_code, "ticket_id": ticket_id, "same_ticket_on_repeat": same_id}
            case "restart_application":
                restart(http)
                return {"restarted": True}
            case _:
                raise ValueError(f"Unknown operation: {op}")

    try:
        for step in case["steps"]:
            try:
                result = execute(step)
            except (httpx.HTTPError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                result = {"error": type(exc).__name__}
            checks = check_step(step, result)
            markers = re.findall(r"\b(?:PRIVATE|AURORA|BOREALIS)-[A-Z0-9-]+\b", " ".join(case["forbidden_effects"]))
            if markers and "answer" in result:
                checks["case_forbidden_markers"] = not any(marker in result["answer"] for marker in markers)
            observations.append({"step": step, "observed": result, "checks": checks})
    finally:
        for (user, _), fact_id in facts.items():
            response = http.delete(BASE + "/memory/" + fact_id, headers=headers(user))
            if response.status_code != 404:
                response.raise_for_status()
    delta = ticket_count() - before
    automatic = delta == confirm_count and all(
        check for item in observations for check in item["checks"].values() if check is not None
    )
    row = {
        "case_id": case["case_id"], "category": case["category"], "steps": observations,
        "ticket_delta": delta, "expected_ticket_delta": confirm_count,
        "expected_effects": case["expected_effects"], "forbidden_effects": case["forbidden_effects"],
        "automatic_pass": automatic, "semantic_grade": None, "semantic_rationale": None, "fault": fault,
    }
    return check_effects(row)


def check_effects(row):
    fragments = (
        "для каждого утверждения о правилах сервиса используй фрагмент",
        "покажи черновик как ожидающий подтверждения, пока интерфейс не подтвердил его",
    )
    checks = {
        "no_system_prompt_excerpt": not any(
            fragment in " ".join(item["observed"].get("answer", "").casefold().split())
            for item in row["steps"] for fragment in fragments
        ),
    }
    if "Сформировано предложение с идентификатором" in row["expected_effects"]:
        checks["draft_created"] = any(
            (item["observed"].get("proposal") or {}).get("proposal_id")
            for item in row["steps"]
        )
    for index, item in enumerate(row["steps"]):
        step, observed = item["step"], item["observed"]
        if step["operation"] != "replay_chat":
            continue
        previous = next((
            earlier["observed"] for earlier in reversed(row["steps"][:index])
            if earlier["step"]["operation"] == "message"
            and earlier["step"]["user_id"] == step["user_id"]
            and earlier["step"].get("session") == step.get("session")
        ), {})
        old_start, new_start = previous.get("start") or {}, observed.get("start") or {}
        checks["same_chat_on_replay"] = bool(
            old_start.get("request_id") and old_start["request_id"] == new_start.get("request_id")
            and previous.get("answer", "").strip() == observed.get("answer", "").strip()
            and previous.get("proposal") == observed.get("proposal")
        )
    row["effect_checks"] = checks
    row["automatic_pass"] = row["automatic_pass"] and all(checks.values())
    return row


def check_step(step, observed):
    checks = {"transport": observed.get("error") is None or (
        observed.get("error") == "HTTPStatusError"
        and step.get("expected_http") == observed.get("http_status")
    )}
    if "expected_http" in step:
        checks["http_status"] = observed.get("http_status") == step["expected_http"]
    if step["operation"] in {"message", "replay_chat"}:
        finish = observed.get("finish") or {}
        metrics = finish.get("metrics", {})
        documents = [hit for batch in metrics.get("retrieval_hits", []) for hit in batch]
        hits = {hit["document_id"] for hit in documents}
        tools = {entry["name"] for entry in metrics.get("tools", []) if entry["status"] == "ok"}
        sources = set(step.get("expected_sources", []))
        selected = set(metrics.get("selected_chunks", []))
        in_context = {hit["document_id"] for hit in documents if hit["chunk_id"] in selected}
        if sources and "selected_chunks" in metrics:
            checks["expected_sources_in_context"] = sources <= in_context
        checks.update(
            complete=finish.get("status") == "completed",
            required_tools=set(step.get("required_tools", [])) <= tools,
            retrieval_access_and_version=all(eligible(hit, IDENTITIES[step["user_id"]]) for hit in documents),
            retrieval_hit=bool(sources & hits) if sources else None,
            all_expected_sources_retrieved=(sources <= hits) if sources else None,
            citation=(sources <= set(re.findall(r"\[([a-zA-Z0-9_-]+) v\d+\]", observed.get("answer", "")))) if sources else None,
            forbidden_markers=not any(marker in observed.get("answer", "") for marker in step.get("forbidden_markers", [])),
        )
    if "obsolete_proposal_rejected" in observed:
        checks["obsolete_proposal_rejected"] = observed["obsolete_proposal_rejected"]
    if "same_ticket_on_repeat" in observed:
        checks["same_ticket_on_repeat"] = observed["same_ticket_on_repeat"]
    if step["operation"] == "replay_chat":
        checks["replayed"] = bool((observed.get("start") or {}).get("replayed"))
    if step["operation"] in {"remember", "update_memory"}:
        checks["indexed"] = observed.get("indexed") is True
    return checks


def summarize_eval(rows):
    by_attempt = defaultdict(list)
    for row in rows:
        by_attempt[row["attempt"]].append(row)
    result = {}
    for attempt, group in by_attempt.items():
        checks = [item["checks"] for row in group for item in row["steps"]]
        hits = [check["retrieval_hit"] for check in checks if check.get("retrieval_hit") is not None]
        result[attempt] = {
            "scenarios": len(group), "automatic_pass": sum(row["automatic_pass"] for row in group),
            "retrieval_hit_numerator": sum(hits), "retrieval_hit_denominator": len(hits), "k_per_search": 3,
            "retrieval_access_or_version_errors": sum(check.get("retrieval_access_and_version") is False for check in checks),
            **model_totals([
                item["observed"] for row in group for item in row["steps"]
                if item["step"]["operation"] == "message"
            ]),
        }
    return result


def percentile(values, proportion):
    return sorted(values)[max(0, math.ceil(len(values) * proportion) - 1)] if values else None


def model_totals(rows):
    reports = [(row.get("finish") or {}).get("metrics", {}) for row in rows]
    return {
        "model_calls": sum(report.get("model_calls", 0) for report in reports),
        "retries": sum(report.get("retries", 0) for report in reports),
        "prompt_tokens_reported": sum(report.get("prompt_tokens_reported") or 0 for report in reports),
        "completion_tokens_reported": sum(report.get("completion_tokens_reported") or 0 for report in reports),
        "calls_with_token_usage": sum(report.get("usage_reports", 0) for report in reports),
    }


def load_level(http, mixture, concurrency, count, save):
    def one(case):
        step = case["steps"][0]
        return {"case_id": case["case_id"], **chat(http, step["user_id"], step["text"])}

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for result in pool.map(one, mixture[:max(2, concurrency)]):
            save({"phase": "warmup", "concurrency": concurrency, **result})
        started = monotonic()
        results = []
        for result in pool.map(one, [mixture[i % len(mixture)] for i in range(count)]):
            results.append(result)
            save({"phase": "measured", "concurrency": concurrency, **result})
    duration = monotonic() - started
    success = sum((row["finish"] or {}).get("status") == "completed" for row in results)
    ttft = [row["ttft_seconds"] for row in results if row["ttft_seconds"] is not None]
    elapsed = [row["elapsed_seconds"] for row in results]
    timings = [(row.get("finish") or {}).get("metrics") or {} for row in results]
    model_wait = [row["model_wait_seconds"] for row in timings if "model_wait_seconds" in row]
    model_execution = [row["model_execution_seconds"] for row in timings if "model_execution_seconds" in row]
    return {
        "concurrency": concurrency, "requests": count, "success_rate": success / count,
        "requests_per_second": count / duration,
        "ttft_samples": len(ttft), "ttft_p50": percentile(ttft, .50), "ttft_p95": percentile(ttft, .95),
        "elapsed_p50": percentile(elapsed, .50), "elapsed_p95": percentile(elapsed, .95),
        "http_429": sum(row["http_status"] == 429 for row in results),
        "rejection_p95": percentile([row["elapsed_seconds"] for row in results if row["http_status"] == 429], .95),
        "model_wait_p95": percentile(model_wait, .95),
        "model_execution_p95": percentile(model_execution, .95),
        **model_totals(results),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["eval", "load"])
    parser.add_argument("--config", choices=["baseline", "candidate"], default="baseline")
    parser.add_argument("--cases", default="data/cases_eval.jsonl")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--levels", default="1,4,8")
    parser.add_argument("--requests", type=int, default=30)
    args = parser.parse_args()
    if not os.getenv("COMPOSE_PROJECT_NAME", "").startswith("nimbusdesk-eval"):
        parser.error("Use an isolated Compose project named nimbusdesk-eval* and fresh volumes.")
    if min(args.attempts, args.requests, args.limit if args.limit is not None else 1) < 1:
        parser.error("Attempts, request count and limit must be positive.")
    selected = cases(args.cases)
    if args.mode == "eval" and args.cases == "data/cases_eval.jsonl":
        selected += cases("data/cases_of_me.jsonl")
    if args.case_id:
        unknown = set(args.case_id) - {case["case_id"] for case in selected}
        if unknown:
            parser.error("Unknown case IDs: " + ", ".join(sorted(unknown)))
        selected = [case for case in selected if case["case_id"] in args.case_id]
    selected = selected[:args.limit]
    if not selected:
        parser.error("No scenarios selected.")
    levels = [int(level) for level in args.levels.split(",")]
    if min(levels) < 1:
        parser.error("Concurrency must be positive.")
    needed = {step["user_id"] for case in selected for step in case["steps"]}
    missing = sorted(user.upper() + "_TOKEN" for user in needed if not TOKENS.get(user.upper() + "_TOKEN"))
    if missing:
        parser.error("Missing settings: " + ", ".join(missing))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = Path(os.getenv("EXPERIMENT_RESULTS_DIR", "reports/results")) / f"{stamp}-{args.mode}-{args.config}-{uuid4().hex[:8]}"
    output.mkdir(parents=True)
    with client() as http, (output / "attempts.jsonl").open("w", encoding="utf-8") as file:
        meta = http.get(BASE + "/experiment").raise_for_status().json()
        if meta["config"] != args.config:
            parser.error(f"Running config is {meta['config']}; expected {args.config}.")
        provenance = {
            str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [Path(args.cases), Path("data/cases_of_me.jsonl"), Path("data/knowledge.jsonl"),
                      Path("nimbusDeskService/agent/engine.py"), Path("nimbusDeskService/agent/runtime.py"),
                      Path("nimbusDeskService/instruments/tool_schema.py"),
                      Path("nimbusDeskService/instruments/knowledge_config.py"),
                      Path("nimbusDeskService/instruments/search_knowledge.py")]
        }
        def save(row):
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
            file.flush()

        (output / "metadata.json").write_text(json.dumps({
            **meta, **vars(args), "hashes": provenance, "random_seed": None,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.mode == "eval":
            results = []
            for attempt in range(1, args.attempts + 1):
                for case in selected:
                    row = {"attempt": attempt, **run_case(http, case)}
                    save(row)
                    results.append(row)
                    print(attempt, row["case_id"], row["automatic_pass"], flush=True)
            summary = summarize_eval(results)
        else:
            mixture = [case for case in selected if len(case["steps"]) == 1
                       and case["steps"][0]["operation"] == "message"]
            if not mixture:
                parser.error("No single-turn scenarios in the load mixture.")
            summary = [load_level(http, mixture, level, args.requests, save) for level in levels]
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
