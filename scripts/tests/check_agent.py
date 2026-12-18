from pathlib import Path

from dotenv import dotenv_values

from nimbusDeskService.agent.engine import run_agent
from nimbusDeskService.api.client.nimbusDeskClient import NimbusDeskClient


project_root = Path(__file__).resolve().parents[2]
token = dotenv_values(project_root / ".env").get("ALICE_TOKEN")

if not token:
    raise SystemExit("Укажи ALICE_TOKEN в .env в корне проекта.")

client = NimbusDeskClient(
    base_url="http://127.0.0.1:8001",
    token=token,
)

print(run_agent(
    "Проверь мой текущий тариф. Могу ли я загрузить файл размером 1300 МиБ?",
    model_url="http://127.0.0.1:8000/v1",
    model_name="Qwen/Qwen3-8B-AWQ",
    domain_client=client,
))