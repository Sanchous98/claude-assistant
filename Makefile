.PHONY: help build up down restart logs agent ask shell health test smoke ps

SERVICE := claude-assistant

help:
	@echo "make build    - собрать образ"
	@echo "make up       - собрать и запустить контейнер в фоне"
	@echo "make down     - остановить и удалить контейнер (тома сохраняются)"
	@echo "make restart  - перезапустить контейнер"
	@echo "make ps       - статус контейнера и healthcheck"
	@echo "make logs     - логи контейнера (follow)"
	@echo "make agent    - интерактивный Claude Code внутри контейнера (от пользователя claude)"
	@echo "make ask PROMPT='...' - one-shot запрос к Claude без Slack"
	@echo "make shell    - bash внутри контейнера от пользователя claude"
	@echo "make health   - проверить healthcheck"
	@echo "make test     - запустить unit-тесты внутри контейнера"
	@echo "make smoke    - расширенная проверка образа/инструментов"

build:
	docker compose build

up:
	docker compose up -d --build

down:
	docker compose down

restart:
	docker compose restart

ps:
	docker compose ps

logs:
	docker compose logs -f --tail=100

agent:
	docker compose exec -u claude claude

ask:
	@if [ -z "$(PROMPT)" ]; then echo "usage: make ask PROMPT='...'"; exit 2; fi
	docker compose exec -T -u claude claude --dangerously-skip-permissions -p "$(PROMPT)"

shell:
	docker compose exec -u claude bash

health:
	docker compose exec claude-assistant /usr/local/bin/healthcheck

test:
	docker compose run --rm --no-deps $(SERVICE) \
		/opt/venv/bin/python -m unittest discover -s /opt/assistant/tests -v

smoke:
	docker compose run --rm --no-deps $(SERVICE) /opt/assistant/scripts/smoke-test.sh
