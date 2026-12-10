docs:
	docker build -f containers/docs/Dockerfile --output site .

# Regenerate containers/requirements-frozen.txt (hashed) from the module requirements;
# existing pins are kept unless UPGRADE=--upgrade (or --upgrade-package NAME).
UV_IMAGE := ghcr.io/astral-sh/uv:0.13.13-python3.13-trixie-slim@sha256:9e39bc6371dd6bbbff46f98f7228ad4aa0ba50a4082055908b4344f205c49e00
lock:
	docker run --rm --user "$$(id -u):$$(id -g)" -e UV_CACHE_DIR=/tmp/uv-cache \
		-v "$(CURDIR)":/src -w /src $(UV_IMAGE) \
		uv pip compile --python-version 3.13 --python-platform linux --generate-hashes $(UPGRADE) \
		modules/shared/setup.py modules/subscriber/setup.py modules/subscription_manager/setup.py \
		modules/task_manager/setup.py containers/requirements-build.in \
		-o containers/requirements-frozen.txt

.PHONY: docs lock
