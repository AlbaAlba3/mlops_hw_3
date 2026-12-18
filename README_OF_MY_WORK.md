# Как я делал ДЗ

Сначала я пытался делать всё сам. Сам поднял Docker Compose и написал HTTP API для NimbusDesk. Потом понял, что задание слишком большое, и дальше уже вайбкодил и спидранил. Промпты подтюнил с помощью ИИ. Документацию и сводки в `reports` тоже собирал с ИИ по ходу работы и развёртывания. Сырые результаты там от реальных прогонов.
Все прогоны и красивые отчеты делал уже с ИИ, когда все поднял + рефакторинг также с ИИ.

## Как запустить

1. **Откройте PowerShell в корне клона.** Нужны запущенный Docker Desktop с Compose, GNU Make, Python и `uv` для скачивания модели. Для локального vLLM нужен доступ Docker к NVIDIA GPU. Я запускал на RTX 5060 Ti с 16 ГиБ VRAM.

2. **Создайте файл `.env` рядом с `Makefile`.** Скопируйте эти значения для локального запуска. Сам файл `.env` в Git не нужен.

   ```dotenv
   POSTGRES_USER=nimbusdesk
   POSTGRES_PASSWORD=local-test-password
   POSTGRES_DB=nimbusdesk
   DATABASE_URL=postgresql://nimbusdesk:local-test-password@postgres:5432/nimbusdesk
   ALICE_TOKEN=local-test-alice
   BORIS_TOKEN=local-test-boris
   ANTON_TOKEN=local-test-anton
   OLGA_TOKEN=local-test-olga
   AGENT_URL=http://127.0.0.1:8002
   ```

3. **Скачайте модель.** `make model` загружает около 6,1 ГБ для ревизии `257e300a6fb456d1b4629cd555a45e10de80a081`. При первом запуске я скачал файлы Qwen3-8B-AWQ вручную в `models/Qwen3-8B-AWQ`. Если модель уже скачана в другое место, укажите её папку в `.env`, например `MODEL_DIR=C:/models/Qwen3-8B-AWQ`.

   ```powershell
   make model
   ```

4. **Поднимите сервисы и заполните индекс.** Имя Compose-проекта пригодится для оценочных прогонов. Используйте тот же PowerShell для следующих шагов.

   ```powershell
   $env:COMPOSE_PROJECT_NAME = "nimbusdesk-eval-homework"
   make up CONFIG=baseline
   make seed
   ```

   PostgreSQL и Qdrant поднимаются через Compose. Схемы базы создаются при запуске, `make seed` строит индекс. На первом запуске vLLM может прогреваться несколько минут, а `make seed` скачивает модель эмбеддингов и требует интернет. Если порты Qdrant заняты, добавьте в `.env` `QDRANT_HTTP_PORT=16333` и `QDRANT_GRPC_PORT=16334`. Для перезапуска Qdrant есть `docker compose restart qdrant`.

## Как запустить проверки

1. **Проверка перед сдачей**

   ```powershell
   make release-check
   ```

   Команда включает `make health`, тесты тикетов и памяти, проверку поискового индекса и валидацию данных задания. Для отдельной проверки поднятых сервисов есть `make health`.

2. **Быстрый прогон с настоящей моделью**

   ```powershell
   python -m pip install httpx==0.29.0 python-dotenv==1.2.4
   make eval CONFIG=baseline LIMIT=1 ATTEMPTS=1
   ```

   Эти две Python-зависимости нужны на хосте для раннеров. Остальные зависимости ставятся в контейнерах. Результат появится в `reports/results/`.

3. **Полный эксперимент из задания**

   ```powershell
   make eval CONFIG=baseline ATTEMPTS=2
   make up CONFIG=candidate
   make eval CONFIG=candidate ATTEMPTS=2
   make up CONFIG=baseline
   make load CONFIG=baseline LEVELS=1,4,8 REQUESTS=30
   ```

   По умолчанию `make eval` берёт 24 выданных сценария и 12 собственных. Только свои сценарии можно запустить с `CASE_FILE=data/cases_of_me.jsonl`. Готовые результаты и ручные оценки уже приложены к отчёту.

## Что смотреть

- [Swagger агента](http://127.0.0.1:8002/docs). Нажмите **Authorize**, введите `local-test-alice` и отправьте в `POST /chat` тело `{"question":"Какой максимальный размер одного файла на Team?"}`. Ожидается ответ про 1024 МиБ со ссылкой на `upload_limits v2`. Для продолжения диалога передайте `dialog_id` из события `start`.
- [Jaeger](http://127.0.0.1:16686). После запроса можно посмотреть трассу агента. Команда `make release-evidence` на учебном стенде воспроизводит четыре трассы и проверяет откат. [Сценарий демонстрации](docs/demo.md).
- [Отчёт по заданию](reports/REPORT_TEMPLATE.md), [полный прогон](reports/results/full) и [перепроверка 12 своих сценариев](reports/results/scenario-r3).

`make down` останавливает стенд. `make clean` удаляет тома выбранного проекта вместе с базой и индексами.
