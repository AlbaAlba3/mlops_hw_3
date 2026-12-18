import json
from pathlib import Path
from time import perf_counter

import httpx
from dotenv import dotenv_values


def main() -> None:
    project_root = Path(__file__).resolve().parents[2]
    config = dotenv_values(project_root / ".env")

    agent_url = config.get("AGENT_URL")
    if not agent_url:
        raise SystemExit("Укажи AGENT_URL в .env")

    token = config.get("ALICE_TOKEN")
    if not token:
        raise SystemExit("Укажи ALICE_TOKEN в .env")

    events = []
    chunks = []
    first_text_at = None
    started_at = perf_counter()

    with httpx.Client(timeout=120.0, trust_env=False) as client:
        with client.stream(
            "POST",
            f"{agent_url.rstrip('/')}/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"question": "Какой у меня тариф?"},
        ) as response:
            if response.status_code != 200:
                response.read()
                raise SystemExit(f"HTTP {response.status_code}: {response.text}")

            content_type = response.headers.get("content-type", "")
            assert content_type.startswith("text/event-stream"), content_type

            event_name = None
            event_data = None

            for line in response.iter_lines():
                if line.startswith("event:"):
                    event_name = line.removeprefix("event:").strip()
                elif line.startswith("data:"):
                    event_data = json.loads(line.removeprefix("data:").strip())
                elif line == "" and event_name is not None:
                    assert event_data is not None, f"Нет data для {event_name}"
                    events.append((event_name, event_data))

                    if event_name == "text":
                        text = event_data["text"]
                        if text:
                            if first_text_at is None:
                                first_text_at = perf_counter()
                            chunks.append(text)
                            print(text, end="", flush=True)

                    event_name = None
                    event_data = None

    print()
    names = [name for name, _ in events]
    assert names == ["start", *(["text"] * max(0, len(names) - 2)), "finish"], names

    start = events[0][1]
    finish = events[-1][1]
    assert start["request_id"] == finish["request_id"], (start, finish)
    assert finish["status"] == "completed", finish
    assert first_text_at is not None, "Поток не прислал ни одного непустого text"
    assert "team" in "".join(chunks).lower(), "В ответе нет ожидаемого тарифа Team"

    print(f"OK | request_id={start['request_id']} | фрагментов: {len(chunks)}")
    print(f"До первого текста: {first_text_at - started_at:.2f} с")


if __name__ == "__main__":
    main()