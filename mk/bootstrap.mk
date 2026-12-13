SKIP_RUST_CLIENT ?= 0
RUST_CLIENT_SRC  ?= $(ROOT)/tools/mcp-broker-client/src/main.rs
RUST_CLIENT_BIN  ?= $(ROOT)/bin/mcp-broker-client
RUSTUP_INIT_URL  ?= https://sh.rustup.rs

.PHONY: setup venv deps deps-floor build-rust-client clean

setup: config-init venv deps build-rust-client doctor ## Create config, venv, deps, Rust client, and verify runtime layout
	$(call log_success,"Setup complete")

venv: $(VENV_DIR)/bin/python ## Create project venv

$(VENV_DIR)/bin/python:
	$(call log_step,"Creating venv $(VENV_DIR)")
	@$(PYTHON_BIN) -m venv $(VENV_DIR)
	$(call log_success,"Venv ready")

deps: $(VENV_DIR)/.deps.stamp ## Install Python dependencies
	$(call log_success,"Dependencies ready")

deps-floor: $(VENV_DIR)/.deps.stamp ## Downgrade runtime deps to the floors pyproject permits
	$(call log_step,"Installing declared dependency floors")
	@$(PYTHON) "$(ROOT)/scripts/install_dependency_floors.py" \
		--pyproject "$(ROOT)/pyproject.toml" --pip "$(PIP)"
	$(call log_success,"Declared dependency floors installed")

$(VENV_DIR)/.deps.stamp: $(VENV_DIR)/bin/python $(REQUIREMENTS) pyproject.toml $(CONFIG_TEMPLATE_PATH)
	$(call log_step,"Installing dependencies")
	@$(PYTHON_BIN) "$(ROOT)/scripts/check_venv_owner.py" --venv "$(VENV_DIR)" --root "$(ROOT)"
	@if [[ "$(PIP_UPGRADE)" == "1" ]]; then $(PIP) install --upgrade pip; fi
	@$(PIP) install -r $(REQUIREMENTS)
	@find "$(VENV_DIR)"/lib/python*/site-packages -maxdepth 1 \( -name "mcp_broker-*.dist-info" -o -name "__editable__.mcp_broker-*.pth" \) -exec rm -rf {} +
	@$(PIP) install -e .
	@mkdir -p "$(VENV_DIR)/share/mcp-broker/config"
	@cp "$(CONFIG_TEMPLATE_PATH)" "$(VENV_DIR)/share/mcp-broker/config/broker.example.yaml"
	@touch $(VENV_DIR)/.deps.stamp
	$(call log_success,"Dependencies ready")

config-init: ## Create private runtime config from the public template if missing
	@test -f "$(CONFIG_TEMPLATE_PATH)" || { $(call log_error,"Missing CONFIG_TEMPLATE_PATH=$(CONFIG_TEMPLATE_PATH)"); exit 1; }
	@if [[ -f "$(CONFIG_PRIVATE_PATH)" ]]; then \
		printf "\033[1;32m[OK]\033[0m Private config already exists: %s\n" "$(CONFIG_PRIVATE_PATH)"; \
	else \
		mkdir -p "$$(dirname "$(CONFIG_PRIVATE_PATH)")"; \
		cp "$(CONFIG_TEMPLATE_PATH)" "$(CONFIG_PRIVATE_PATH)" || exit 1; \
		printf "\033[1;32m[OK]\033[0m Created private config: %s\n" "$(CONFIG_PRIVATE_PATH)"; \
	fi

config-validate: runtime-layout ## Validate CONFIG_PATH against the public JSON Schema and runtime loader
	@PYTHONPATH="$(PYTHONPATH)" $(PYTHON) -m mcp_broker.config_validate \
		--config "$(CONFIG_PATH)" \
		--schema "$(CONFIG_SCHEMA_PATH)"
	$(call log_success,"Config validation passed")

bundle-validate: ## Validate BUNDLE without changing runtime state
	@test -n "$(BUNDLE)" || { $(call log_error,"BUNDLE is required"); exit 2; }
	@test -f "$(BUNDLE)" || { $(call log_error,"Missing BUNDLE=$(BUNDLE)"); exit 1; }
	@PYTHONPATH="$(PYTHONPATH)" $(PYTHON) -m mcp_broker.cli bundle validate --bundle "$(BUNDLE)"
	$(call log_success,"Bundle validation passed")

build-rust-client: ## Build the zero-dependency Rust mcp-broker-client binary into bin/mcp-broker-client
	@set -euo pipefail; \
	if [[ "$(SKIP_RUST_CLIENT)" == "1" ]]; then \
		printf "\033[1;34m[INFO]\033[0m Skipping Rust client build (SKIP_RUST_CLIENT=1)\n"; \
		exit 0; \
	fi; \
	src="$(RUST_CLIENT_SRC)"; \
	bin="$(RUST_CLIENT_BIN)"; \
	test -f "$$src" || { $(call log_error,"Missing Rust client source: $$src"); exit 1; }; \
	if [[ -x "$$bin" && ! "$$src" -nt "$$bin" ]]; then \
		printf "\033[1;32m[OK]\033[0m Rust client up to date: %s\n" "$$bin"; \
		exit 0; \
	fi; \
	cargo_rustc="$${CARGO_HOME:-$$HOME/.cargo}/bin/rustc"; \
	rustc_bin="$$(command -v rustc 2>/dev/null || true)"; \
	if [[ -z "$$rustc_bin" && -x "$$cargo_rustc" ]]; then \
		rustc_bin="$$cargo_rustc"; \
	fi; \
	if [[ -z "$$rustc_bin" ]]; then \
		printf "\033[1;34m[INFO]\033[0m rustc not found; installing minimal stable Rust via rustup (--no-modify-path)\n"; \
		command -v curl >/dev/null 2>&1 || { $(call log_error,"curl is required to install rustc via rustup"); exit 2; }; \
		curl --proto '=https' --tlsv1.2 -sSf "$(RUSTUP_INIT_URL)" | sh -s -- -y --profile minimal --default-toolchain stable --no-modify-path || { $(call log_error,"Failed to install minimal Rust toolchain via rustup"); exit 2; }; \
		rustc_bin="$$(command -v rustc 2>/dev/null || true)"; \
		if [[ -z "$$rustc_bin" && -x "$$cargo_rustc" ]]; then \
			rustc_bin="$$cargo_rustc"; \
		fi; \
		if [[ -z "$$rustc_bin" ]]; then \
			$(call log_error,"rustc not found in PATH or $$cargo_rustc after rustup install"); \
			exit 2; \
		fi; \
	fi; \
	mkdir -p "$$(dirname "$$bin")"; \
	tmp_bin="$$bin.tmp.$$$$"; \
	trap 'rm -f "$$tmp_bin"' EXIT; \
	"$$rustc_bin" --edition=2021 -O -o "$$tmp_bin" "$$src" && mv -f "$$tmp_bin" "$$bin"; \
	trap - EXIT; \
	printf "\033[1;32m[OK]\033[0m Built Rust client: %s\n" "$$bin"

clean: ## Remove generated artifacts
	@rm -rf "$(ROOT)/var/coverage" "$(ROOT)/var/test-logs" "$(ROOT)/var/quality" "$(ROOT)/.pytest_cache" "$(ROOT)/.mutmut-cache" "$(ROOT)/mutants" "$(ROOT)/htmlcov" "$(ROOT)/dist" "$(ROOT)/build"
	@rm -f "$(ROOT)/violations.json" "$(ROOT)/violations.log" "$(ROOT)/grade_quality_report.json"
	$(call log_success,"Clean complete")
