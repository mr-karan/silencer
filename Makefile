# Variables
IMAGE_NAME := silencer
VERSION := 0.2.0
DOCKER_REPO := mrkaran

# Local Development
.PHONY: install
install:
	uv sync

.PHONY: run
run:
	uv run python main.py

.PHONY: test
test:
	uv run pytest test_main.py -v

# Docker Commands
.PHONY: docker-build
docker-build:
	docker build -t $(IMAGE_NAME):$(VERSION) .
	docker tag $(IMAGE_NAME):$(VERSION) $(IMAGE_NAME):latest

.PHONY: docker-run
docker-run:
	docker run -p 7788:7788 \
		-e MATTERMOST_TOKENS \
		-e MATTERMOST_WEBHOOK_TOKENS \
		-e ALERTMANAGER_URL \
		-e MATTERMOST_URL \
		-e MATTERMOST_BOT_TOKEN \
		-e ALLOWED_USERS \
		$(IMAGE_NAME):latest

# Docker Publishing
.PHONY: docker-login
docker-login:
	docker login

.PHONY: docker-tag
docker-tag:
	docker tag $(IMAGE_NAME):$(VERSION) $(DOCKER_REPO)/$(IMAGE_NAME):$(VERSION)
	docker tag $(IMAGE_NAME):$(VERSION) $(DOCKER_REPO)/$(IMAGE_NAME):latest

.PHONY: docker-push
docker-push: docker-tag
	docker push $(DOCKER_REPO)/$(IMAGE_NAME):$(VERSION)
	docker push $(DOCKER_REPO)/$(IMAGE_NAME):latest

# Full Release Process
.PHONY: release
release: docker-build docker-login docker-push
