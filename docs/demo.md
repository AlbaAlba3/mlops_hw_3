# Сценарий демонстрации

На отдельном Compose-проекте с префиксом `nimbusdesk-eval` выполните `make up`, `make seed` и `make release-check`. Для двух следующих команд проект должен быть запущен с тем же `COMPOSE_PROJECT_NAME`, который установлен в PowerShell.

1. `make release-evidence` отправляет вопрос о лимите Team и проверяет ссылку `upload_limits v2`. Затем от имени Бориса запрашивает статус входа и проверяет INC-23. После этого переключает оба профиля и читает три реплики одного диалога после отката. Результаты и ошибки имитатора доступны в Jaeger и в `reports/evidence`.
2. `make test-ticket-flow` проверяет черновик до подтверждения, замену черновика, запись одного тикета, повтор после потери ответа и запрет для другого пользователя. `make test-memory` проверяет новую сессию, сохранение, замену и удаление памяти.
3. `docker compose run --rm --no-deps agent python -m unittest scripts.tests.test_knowledge.KnowledgeTest.test_publish_chunks_is_repeatable_and_replaces_active_version` показывает переключение поискового алиаса на обновлённую версию. Тест использует отдельный Qdrant in-memory. `make check-vectors` проверяет фактическую коллекцию стенда.
4. `make eval LIMIT=1 ATTEMPTS=1` и `make load CONCURRENCY=1 REQUESTS=1 LIMIT=1` проверяют быстрый путь до артефактов. Полное сравнение и нагрузка описаны в [инструкции](reliability-experiments.md).
