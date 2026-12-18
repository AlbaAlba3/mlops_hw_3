import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import sleep
from uuid import uuid4

from scripts.experiment import BASE, chat, client, headers


OUTPUT = Path("reports/evidence")
JAEGER = "http://127.0.0.1:16686"


def compose(*arguments, settings=None):
    subprocess.run(["docker", "compose", *arguments], check=True, env=settings)


def agent(config, **overrides):
    settings = {**os.environ, "CONFIG": config, **overrides}
    compose("up", "--wait", "--wait-timeout", "90", "--no-deps", "agent", settings=settings)


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def select_trace(node, trace_id):
    if isinstance(node, dict):
        return {
            key: ([item for item in value if item.get("traceId") == trace_id]
                  if key == "spans" and isinstance(value, list) else select_trace(value, trace_id))
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [select_trace(item, trace_id) for item in node]
    return node


def save_trace(http, name, request_id):
    for _ in range(12):
        now = datetime.now(timezone.utc)
        result = http.get(JAEGER + "/api/v3/traces", params={
            "query.service_name": "nimbusdesk-agent",
            "query.start_time_min": (now - timedelta(minutes=30)).isoformat(),
            "query.start_time_max": (now + timedelta(minutes=1)).isoformat(),
        }).raise_for_status()
        for line in result.text.splitlines():
            if not line.strip():
                continue
            data = json.loads(line)
            for span in walk(data):
                attributes = {item["key"]: item["value"] for item in span.get("attributes", [])
                              if isinstance(item, dict) and "key" in item and "value" in item}
                if attributes.get("nimbusdesk.request_id", {}).get("stringValue") == request_id:
                    (OUTPUT / f"{name}.json").write_text(
                        json.dumps(select_trace(data, span["traceId"]), ensure_ascii=False, indent=2), encoding="utf-8",
                    )
                    return span["traceId"]
        sleep(2)
    raise RuntimeError(f"No exported Jaeger trace for {name}: {request_id}")


def main():
    project = os.getenv("COMPOSE_PROJECT_NAME", "")
    if not project.startswith("nimbusdesk-eval"):
        raise SystemExit("Set COMPOSE_PROJECT_NAME to your isolated nimbusdesk-eval project.")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    records = {}
    rollout = []

    def probe(http, name, user, question, status="completed", dialog_id=None):
        row = chat(http, user, question, dialog_id)
        finish = row.get("finish") or {}
        if finish.get("status") != status:
            raise RuntimeError(f"{name}: expected {status}; received {finish}")
        return row

    def capture(http, name, row):
        request_id = row["start"]["request_id"]
        records[name] = {"request_id": request_id, "trace_id": save_trace(http, name, request_id), **row}

    fixture_name = f"{project}-trace-fixture"
    with client() as http:
        agent("baseline")
        normal = None
        for _ in range(3):
            normal = probe(http, "rag", "alice", "По документации какой лимит одного файла на Team? Укажи источник.")
            if "[upload_limits v2]" in normal["answer"]:
                break
        if "[upload_limits v2]" not in normal["answer"]:
            raise RuntimeError("The live RAG smoke did not cite upload_limits v2.")
        capture(http, "rag", normal)
        tools = probe(http, "tools", "boris", "Сейчас вход в нашей организации вообще работает?")
        assert "INC-23" in tools["answer"] and {"get_account", "get_service_status"} <= {
            item["name"] for item in tools["finish"]["metrics"]["tools"]
        }
        capture(http, "tools", tools)
        dialog = normal["start"]["dialog_id"]
        rollout.append({"config": "baseline", "request_id": normal["start"]["request_id"]})
        for config in ("candidate", "baseline"):
            agent(config)
            assert http.get(BASE + "/experiment").raise_for_status().json()["config"] == config
            row = probe(http, config, "alice", "Есть ли сейчас проблема с загрузкой у нас?", dialog_id=dialog)
            rollout.append({"config": config, "request_id": row["start"]["request_id"]})
        turns = http.get(BASE + f"/dialogs/{dialog}", headers=headers("alice")).raise_for_status().json()["turns"]
        assert [{"config": turn["config"], "request_id": turn["request_id"]} for turn in turns] == rollout
        (OUTPUT / "rollback.json").write_text(json.dumps({
            "dialog_id": dialog, "retained_turns": rollout,
        }, indent=2), encoding="utf-8")

        compose("run", "-d", "--rm", "--no-deps", "--name", fixture_name, "agent", "python", "-m", "scripts.trace_fixture")
        try:
            settings = {
                "CONTAINER_MODEL_URL": f"http://{fixture_name}:8765/v1",
                "MODEL_NAME": "trace-fixture", "CHAT_DEADLINE_SECONDS": "2",
            }
            agent("baseline", **settings)
            row = probe(http, "retry", "alice", "trace-retry " + str(uuid4()))
            assert row["finish"]["metrics"]["retries"] == 1
            capture(http, "retry", row)
            row = probe(http, "deadline", "alice", "trace-timeout " + str(uuid4()), status="error")
            assert row["finish"]["code"] == "budget_exceeded"
            capture(http, "deadline", row)
            failed_dialog = row["start"]["dialog_id"]
            assert http.get(BASE + f"/dialogs/{failed_dialog}", headers=headers("alice")).raise_for_status().json()["turns"] == []
        finally:
            agent("baseline")
            subprocess.run(["docker", "stop", fixture_name], check=True)

    (OUTPUT / "index.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Release verification: three preserved turns, four Jaeger traces, baseline active.")


if __name__ == "__main__":
    main()
