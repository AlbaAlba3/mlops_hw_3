import os
from urllib.error import URLError
from urllib.request import urlopen


def check(name: str, url: str) -> bool:
    try:
        with urlopen(url, timeout=5) as response:
            print(f"{name}: HTTP {response.status}")
            return True
    except (OSError, URLError) as exc:
        print(f"{name}: unavailable ({exc})")
        return False


if __name__ == "__main__":
    checks = [
        check("Agent", "http://agent:8000/openapi.json"),
        check("NimbusDesk API", os.environ["NIMBUSDESK_URL"] + "/openapi.json"),
        check("Qdrant", os.environ["QDRANT_URL"] + "/readyz"),
        check("Jaeger", "http://jaeger:16686/"),
    ]
    check("LLM", os.environ["MODEL_URL"] + "/models")
    raise SystemExit(0 if all(checks) else 1)
