.DEFAULT_GOAL := help
.PHONY: help env up down logs psql counts reset lint test

help:  ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

env:  ## Create .env from the example if it doesn't exist
	@test -f .env || cp .env.example .env

up: env  ## Start Postgres and the orders generator
	docker compose up -d --build

down:  ## Stop everything (keeps data)
	docker compose down

logs:  ## Follow generator logs
	docker compose logs -f orders-generator

psql:  ## Open a SQL shell on the source database
	docker compose exec postgres psql -U kestrel -d kestrel

counts:  ## Row counts per source table
	docker compose exec postgres psql -U kestrel -d kestrel -c "\
	  SELECT 'customers' t, count(*) FROM shop.customers UNION ALL \
	  SELECT 'subscriptions', count(*) FROM shop.subscriptions UNION ALL \
	  SELECT 'orders', count(*) FROM shop.orders UNION ALL \
	  SELECT 'order_lines', count(*) FROM shop.order_lines UNION ALL \
	  SELECT 'shipments', count(*) FROM shop.shipments; \
	  SELECT sim_now FROM sim.clock;"

reset:  ## Delete all generated data and start over
	docker compose down -v

lint:  ## Lint Python code
	ruff check . && ruff format --check .

test:  ## Run unit tests
	pytest -q
