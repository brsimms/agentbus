.PHONY: check check-all check-rust lint test probes soak image fmt

ENGINE ?= $(shell command -v podman || command -v docker)
CHECK_IMAGE = agentbus-hub-check
RUST_SHIM = rust/bus-shim/Cargo.toml

check: lint test

# Everything, including what `check` leaves out. Needs Chrome, Rust, and Podman or Docker.
check-all: export REQUIRE_BROWSER = 1
check-all: check check-rust probes soak image

check-rust:
	cargo fmt --check --manifest-path $(RUST_SHIM)
	cargo clippy --release --locked --all-targets --manifest-path $(RUST_SHIM) -- -D warnings
	cargo test --release --locked --manifest-path $(RUST_SHIM)
	cargo build --release --locked --manifest-path $(RUST_SHIM)
	uv run --locked python -m pytest -q rust/bus-shim

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run python scripts/check_docs.py

test:
	uv run pytest -q

probes:
	uv run pytest -q tools/client-probes

soak:
	SOAK_SECONDS=30 uv run pytest -q -s tests/test_soak.py

# Builds the hub image and waits for it to answer, on a port the engine picks.
image:
	$(ENGINE) build -f Containerfile -t $(CHECK_IMAGE) .
	@$(ENGINE) run -d --rm --name $(CHECK_IMAGE) -p 127.0.0.1::8765 -e ADMIN_TOKEN=check-only $(CHECK_IMAGE)
	@url=http://$$($(ENGINE) port $(CHECK_IMAGE) 8765); \
	curl -fsS --retry 30 --retry-delay 1 --retry-all-errors $$url/v1/health; rc=$$?; echo; \
	if [ $$rc -ne 0 ]; then $(ENGINE) logs $(CHECK_IMAGE); fi; \
	$(ENGINE) stop $(CHECK_IMAGE) >/dev/null; exit $$rc

fmt:
	uv run ruff format .
	uv run ruff check --fix .
