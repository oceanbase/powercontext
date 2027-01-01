CI_NPM = $(if $(PC_CI_NODE_INSTALLER),node "$(PC_CI_NODE_INSTALLER)" npm,npm)
CI_PNPM = $(if $(PC_CI_NODE_INSTALLER),node "$(PC_CI_NODE_INSTALLER)" pnpm,pnpm)

.PHONY: install
install: ## Install the virtual environment and install the prek hooks
	@echo "🚀 Creating virtual environment using uv"
	@uv sync --locked --python 3.12
	@uv run prek install

.PHONY: skills-install
skills-install: ## Install recommended agent skills from skills-lock.json
	@echo "🚀 Installing recommended agent skills"
	@npx skills experimental_install
	@echo "Restart Codex to pick up new skills."

.PHONY: notebooks
notebooks: ## Open the PowerContext feature tutorials and complete team workflow in JupyterLab.
	@uv run --locked --group notebooks jupyter lab --notebook-dir=examples/jupyter

.PHONY: notebooks-test
notebooks-test: ## Execute provider-free tutorials in fresh kernels; use ARGS for models, HTTP, and browser.
	@uv run --locked --group notebooks python examples/jupyter/run.py $(ARGS)

.PHONY: check check-quality
check: upgrade-policy-check check-quality ## Run all repository quality checks.

check-quality: evaluation-scope-check schema-check version-check workflow-actions-check ci-runners-check ci-paths-check integration-manifest-check integration-guidance-check integration-lifecycle-check ## Run schema, version, workflow, runner, CI path ownership, and integration checks.

.PHONY: integration-guidance integration-guidance-check
integration-guidance: ## Copy shared Skills into native packages.
	@uv run python scripts/integration_guidance_skills.py --write

integration-guidance-check: ## Check native Skill copies without modifying files or calling models.
	@uv run python scripts/integration_guidance_skills.py --check

.PHONY: integration-lifecycle integration-lifecycle-check
integration-lifecycle: ## Write the lifecycle helper copies that plugins and SDK adapters ship.
	@uv run python scripts/generate_integration_lifecycle.py

integration-lifecycle-check: ## Reject a lifecycle helper copy that has drifted from its source.
	@uv run python scripts/generate_integration_lifecycle.py --check

.PHONY: ci-runners-check ci-paths-check
ci-runners-check: ## Verify actual Linux job routing and shared CI examples.
	@uv run python scripts/check_ci_runners.py

ci-paths-check: ## Verify every tracked file has explicit CI scope ownership.
	@uv run python scripts/ci_changes.py --check-ownership

.PHONY: workflow-actions-check
workflow-actions-check: ## Verify third-party GitHub Actions use immutable commit pins.
	@uv run python scripts/check_workflow_actions.py .github/workflows .github/actions .github/ci-examples
	@echo "🚀 Checking lock file consistency with 'pyproject.toml'"
	@uv lock --locked
	@uv lock --project e2e/bub --locked
	@uv lock --project evaluation --locked
	@echo "🚀 Linting code: Running prek"
	@uv run prek run -a
	@echo "🚀 Static type checking: Running ty"
	@uv run ty check
	@echo "🚀 Static type checking: Running ty for the Pydantic AI integration"
	@uv run ty check integrations/pydantic-ai/src

# pytest-xdist worker count; set PYTEST_WORKERS=0 to disable parallel workers.
PYTEST_WORKERS ?= auto
PYTEST_ARGS ?=

# Keep native Hook, subprocess, and live Server startup deadlines isolated from xdist contention.
SERIAL_E2E_TESTS := tests/e2e/test_zcode_service_chain.py tests/e2e/test_artifact_supervisor_real.py tests/e2e/test_local_model_persistence_e2e.py

.PHONY: test
test: ## Test the code with pytest
	@echo "🚀 Testing code: Running pytest"
	@uv run python -m pytest -n $(PYTEST_WORKERS) --doctest-modules $(addprefix --ignore=,$(SERIAL_E2E_TESTS))
	@uv run python -m pytest -n 0 --doctest-modules $(SERIAL_E2E_TESTS)

.PHONY: unit-test
unit-test: ## Run tests that do not cross the Server boundary end to end.
	@uv run python -m pytest -n $(PYTEST_WORKERS) --doctest-modules --ignore=tests/e2e $(PYTEST_ARGS)

.PHONY: e2e-test
e2e-test: ## Run CLI to Client SDK to Server end-to-end tests.
	@$(MAKE) e2e-test-parallel
	@$(MAKE) e2e-test-serial

.PHONY: e2e-test-parallel
e2e-test-parallel: ## Run end-to-end tests that can share xdist workers.
	@uv run python -m pytest -n $(PYTEST_WORKERS) tests/e2e $(addprefix --ignore=,$(SERIAL_E2E_TESTS)) $(PYTEST_ARGS)

.PHONY: e2e-test-serial
e2e-test-serial: ## Run deadline-sensitive end-to-end tests without xdist contention.
	@uv run python -m pytest -n 0 $(SERIAL_E2E_TESTS) $(PYTEST_ARGS)

.PHONY: gateway-tck
gateway-tck: ## Check gateway protocol behavior against pinned upstream compatibility suites.
	@$(CI_NPM) ci --prefix gateway/tck --no-audit --no-fund
	@cargo build --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app
	@uv run --no-project --python 3.11 python tests/e2e/gateway_tck.py $(ARGS)

# Installed evaluators need the separate uv project. Other suites use the root runtime
# unless a dedicated workflow owns them. Keep SWE-bench contract/web tests opt-in.
EVALUATION_PROJECT_TESTS := evaluation/artifact_evolution/tests \
	evaluation/coding/swebench_pro/tests/unit evaluation/coding/work_continuity/tests/unit \
	evaluation/memory/longmemeval_v2/tests evaluation/memory/capture_ownership/tests
EVALUATION_SPECIAL_TESTS := evaluation/skills/skill-up/tests evaluation/zcode_guidance/tests
EVALUATION_RUNTIME_TESTS := $(filter-out $(patsubst %/tests/unit,%/tests,$(EVALUATION_PROJECT_TESTS)) \
	$(EVALUATION_SPECIAL_TESTS),$(patsubst %/,%,$(wildcard evaluation/*/tests/ evaluation/*/*/tests/)))

.PHONY: evaluation-scope-check
evaluation-scope-check: ## Report offline tests without a suite, including tests under legacy paths.
	@unowned=$$(git ls-files --cached --others --exclude-standard -- \
		':(glob)evaluation/**/test_*.py' ':(glob)evaluation/**/*_test.py' \
		':(glob)tests/evaluation/**/test_*.py' ':(glob)tests/evaluation/**/*_test.py' \
		$(addprefix :!,$(EVALUATION_PROJECT_TESTS) $(EVALUATION_RUNTIME_TESTS) $(EVALUATION_SPECIAL_TESTS)) \
		':!evaluation/coding/swebench_pro/tests/contract' ':!evaluation/coding/swebench_pro/tests/web' \
		':!tests/evaluation/gateway/test_benchmark.py') || exit 1; \
	if [ -n "$$unowned" ]; then \
		echo "Move offline tests into their owning evaluation suite (see evaluation/README.md):"; \
		echo "$$unowned"; exit 1; \
	fi

.PHONY: evaluation-unit-test
evaluation-unit-test: evaluation-scope-check ## Run offline evaluation tests in their owning environments.
	@python3 scripts/ci_python_mirror.py sync --project evaluation --frozen --extra capture-ownership
	@uv run --project evaluation --frozen --extra capture-ownership pytest -c evaluation/pyproject.toml \
		$(EVALUATION_PROJECT_TESTS) -m "not live" -q
	@uv run --frozen python -m pytest -c pyproject.toml -n $(PYTEST_WORKERS) --import-mode=importlib \
		-p tests.conftest $(EVALUATION_RUNTIME_TESTS) -m "not live" -q $(PYTEST_ARGS)

.PHONY: code-seekdb-test
code-seekdb-test: ## Exercise native code indexing against a real embedded seekdb instance.
	@python3 scripts/ci_python_mirror.py sync --locked --extra seekdb --extra code
	@uv run --locked --extra seekdb --extra code python -m pytest -o faulthandler_timeout=0 tests/e2e/test_mysql_source_roundtrip.py tests/e2e/test_native_code_seekdb.py

.PHONY: real-e2e-test
real-e2e-test: ## Run opt-in real Codex Experience/Skill tests; REAL_E2E_MODE defaults to all.
	@uv run python -m pytest -s tests/e2e/real_experience_skill --run-real-e2e \
		--real-e2e-mode="$${REAL_E2E_MODE:-all}" \
		--real-codex-timeout="$${REAL_CODEX_TIMEOUT:-600}" \
		--real-e2e-env-file="$${REAL_E2E_ENV_FILE:-.env}"

.PHONY: topic-memory-r8-acceptance
topic-memory-r8-acceptance: ## Run bounded R8 hermetic and available real product-chain layers.
	@uv run python -m tests.e2e.topic_memory_product.harness \
		--layers="$${POWERCONTEXT_R8_LAYERS:-e0,e1,e2,e3,e4}" \
		--output="$${POWERCONTEXT_R8_OUTPUT:-.artifacts/topic-memory-r8}" \
		--codex-timeout="$${POWERCONTEXT_R8_CODEX_TIMEOUT:-180}" \
		--generation-timeout="$${POWERCONTEXT_R8_GENERATION_TIMEOUT:-240}"

.PHONY: harness-sync
harness-sync: ## Install the Bub replay harness environment.
	@python3 scripts/ci_python_mirror.py sync --project e2e/bub --locked

OPENDAL_TEST_RUN = python3 scripts/ci_python_mirror.py run --isolated --no-project --python 3.12 \
	--with-editable ".[server]" \
	--with-editable ./integrations/opendal \
	--with pytest --with ruff --with ty --

.PHONY: opendal-test
opendal-test: ## Validate the standalone OpenDAL Connector against this checkout.
	@$(OPENDAL_TEST_RUN) ruff check --no-fix integrations/opendal
	@$(OPENDAL_TEST_RUN) ruff format --check integrations/opendal
	@$(OPENDAL_TEST_RUN) ty check --python .venv --python-version 3.12 \
		--extra-search-path integrations/opendal/src integrations/opendal/src
	@$(OPENDAL_TEST_RUN) python -m pytest integrations/opendal/tests
	@$(OPENDAL_TEST_RUN) powercontext-connector-opendal --help >/dev/null

.PHONY: harness-check
harness-check: harness-lint harness-test ## Validate the Bub replay harness and committed scenarios.

.PHONY: harness-lint
harness-lint: ## Check harness formatting (also covered by Main's preflight).
	@uv run ruff check e2e/bub
	@uv run ruff format --check e2e/bub

.PHONY: harness-test
harness-test: ## Check harness types, scenarios and CLI without repeating formatting.
	@uv run ty check --project e2e/bub --python e2e/bub/.venv --python-version 3.12 e2e/bub/src integrations/bub/src
	@uv run --project e2e/bub python -m pytest e2e/bub/tests
	@uv run --project e2e/bub powercontext-e2e --help >/dev/null

.PHONY: harness-acceptance
harness-acceptance: ## Evaluate workloads by ID or category against an existing Server.
	@uv run --project e2e/bub powercontext-e2e acceptance \
		--output "$${POWERCONTEXT_E2E_OUTPUT:-e2e/bub/results}" $(ARGS)

.PHONY: harness-paired
harness-paired: ## Compare PowerContext off and on for paired workloads against an existing Server.
	@uv run --project e2e/bub powercontext-e2e paired \
		--output "$${POWERCONTEXT_E2E_OUTPUT:-e2e/bub/results/paired}" $(ARGS)

.PHONY: harness-rescore
harness-rescore: ## Rescore REPLAY without rerunning Bub or PowerContext.
	@test -n "$${REPLAY:-}" || { echo "REPLAY is required" >&2; exit 2; }
	@uv run --project e2e/bub powercontext-e2e rescore "$${REPLAY}" \
		--output "$${POWERCONTEXT_E2E_OUTPUT:-e2e/bub/results/rescore}"

.PHONY: harness-compose-check
harness-compose-check: ## Validate the SQLite and OceanBase Compose environments.
	@POWERCONTEXT_E2E_DATABASE=sqlite e2e/bub/run.sh check
	@POWERCONTEXT_E2E_DATABASE=oceanbase e2e/bub/run.sh check

.PHONY: harness-compose-acceptance
harness-compose-acceptance: ## Build and evaluate workloads by ID or category in the fixed harness.
	@e2e/bub/run.sh acceptance $(ARGS)

.PHONY: harness-compose-down
harness-compose-down: ## Stop the selected isolated harness environment and remove its volumes.
	@e2e/bub/run.sh down

.PHONY: contract-test
contract-test: api-generate-check js-api-generate-check ## Verify generated API code and contract bindings.
	@uv run python -m pytest tests/test_api_contract.py tests/test_js_operations.py tests/test_desktop_contract.py

.PHONY: api-generate
api-generate: ## Generate API models and operations from OpenAPI.
	@uv run python scripts/generate_api.py

.PHONY: api-generate-check
api-generate-check: ## Verify generated API code is current.
	@uv run python scripts/generate_api.py --check

.PHONY: js-api-generate
js-api-generate: ## Generate JavaScript integration operation tables from OpenAPI.
	@uv run python scripts/generate_js_operations.py

.PHONY: js-api-generate-check
js-api-generate-check: ## Verify generated JS operations are current.
	@uv run python scripts/generate_js_operations.py --check

.PHONY: js-test
js-test: ## Install, build, and test the DeepSeek Harness plugin.
	@$(CI_PNPM) --dir integrations/dsh/plugins/powercontext install --frozen-lockfile --config.auto-install-peers=false
	@pnpm --dir integrations/dsh/plugins/powercontext test
	@pnpm --dir integrations/dsh/plugins/powercontext build
	@git diff --exit-code -- \
		integrations/dsh/plugins/powercontext/src/operations.generated.ts \
		integrations/dsh/plugins/powercontext/lib \
		integrations/dsh/plugins/dsh-pet/lib
	@node --test integrations/dsh/plugins/dsh-pet/tests/adapter.test.mjs integrations/dsh/plugins/dsh-pet/tests/package.test.mjs
	@pnpm --dir integrations/dsh/plugins/powercontext test
	@pnpm --dir integrations/dsh/plugins/powercontext test:e2e

.PHONY: dsh-pet-runtime-test
dsh-pet-runtime-test: ## Exercise the packed pet adapter in pinned DSH Web (or set DSH_PET_TEST_DESKTOP_APP).
	@DSH_PET_TEST_BIN="$${DSH_PET_TEST_BIN:-$$(command -v dsh)}" node --test integrations/dsh/plugins/dsh-pet/tests/runtime.test.mjs

.PHONY: dsh-runtime-test
dsh-runtime-test: ## Test the built plugin in the pinned real DSH runtime with a local model fixture.
	@$(CI_PNPM) --dir integrations/dsh/plugins/powercontext/tests/runtime install --frozen-lockfile
	@pnpm --dir integrations/dsh/plugins/powercontext test:e2e:runtime

.PHONY: alma-build
alma-build: ## Build the standalone Alma plugin in integrations/alma/dist/powercontext.
	@$(CI_PNPM) --dir integrations/dsh/plugins/powercontext install --frozen-lockfile --config.auto-install-peers=false
	@pnpm --dir integrations/dsh/plugins/powercontext exec tsdown --config ../../../alma/tsdown.config.ts

.PHONY: alma-test
alma-test: alma-build ## Type-check and test the packaged Alma hooks and their Server integration.
	@pnpm --dir integrations/dsh/plugins/powercontext exec tsc --strict --module esnext --moduleResolution bundler --types node --target es2022 --noEmit --skipLibCheck --allowImportingTsExtensions ../../../alma/src/main.ts
	@node --test integrations/alma/tests/*.test.mjs
	@uv run pytest tests/e2e/test_alma.py -q

.PHONY: cindy-test
cindy-test: ## Build and test the standalone Cindy hook adapter; no DSH runtime is packaged.
	@$(CI_PNPM) --dir integrations/dsh/plugins/powercontext install --frozen-lockfile --config.auto-install-peers=false
	@pnpm --dir integrations/dsh/plugins/powercontext exec tsdown --config ../../../cindy/tsdown.config.ts
	@git diff --exit-code -- integrations/cindy/plugins/powercontext-hooks/node/worker.cjs
	@node --test integrations/cindy/tests/*.test.cjs
	@uv run python integrations/cindy/scripts/package.py

.PHONY: openclaw-plugin-build
openclaw-plugin-build: ## Build the external OpenClaw memory plugin.
	@pnpm --dir integrations/openclaw/plugins/memory-powercontext build

.PHONY: openclaw-plugin-test
openclaw-plugin-test: ## Install, test, type-check, and build with a Node runtime supported by the OpenClaw SDK.
	@$(CI_PNPM) --dir integrations/openclaw/plugins/memory-powercontext install --frozen-lockfile
	@pnpm --dir integrations/openclaw/plugins/memory-powercontext test
	@pnpm --dir integrations/openclaw/plugins/memory-powercontext run typecheck
	@pnpm --dir integrations/openclaw/plugins/memory-powercontext run build

.PHONY: openclaw-plugin-pack
openclaw-plugin-pack: ## Build and pack the external OpenClaw memory plugin.
	@pnpm --dir integrations/openclaw/plugins/memory-powercontext pack:local

.PHONY: opencode-test
opencode-test: ## Install, test, type-check, and build the OpenCode plugin; verify the committed bundle is current.
	@$(CI_PNPM) --dir integrations/opencode/plugins/powercontext install --frozen-lockfile
	@pnpm --dir integrations/opencode/plugins/powercontext test
	@pnpm --dir integrations/opencode/plugins/powercontext run typecheck
	@pnpm --dir integrations/opencode/plugins/powercontext run build
	@git diff --exit-code -- integrations/opencode/plugins/powercontext/lib

.PHONY: pi-test
pi-test: ## Install and test the Pi package.
	@$(CI_PNPM) --dir integrations/pi/plugins/powercontext install --frozen-lockfile
	@pnpm --dir integrations/pi/plugins/powercontext test
	@pnpm --dir integrations/pi/plugins/powercontext run typecheck

.PHONY: dify-test
dify-test: ## Check the isolated Dify SDK plugin and real PowerContext HTTP/SQLite tools.
	@python3 scripts/ci_python_mirror.py sync --locked --project integrations/dify --python 3.12
	@uv run --project integrations/dify python integrations/dify/generate_requirements.py --check
	@uv run --project integrations/dify python -X utf8 integrations/dify/generate_contract.py --check
	@uv run --project integrations/dify ruff check integrations/dify
	@uv run --project integrations/dify ruff format --check integrations/dify
	@uv run --project integrations/dify ty check --project integrations/dify --python integrations/dify/.venv
	@uv run --project integrations/dify python -X utf8 -m pytest integrations/dify/tests
	@uv run python -X utf8 -m pytest tests/e2e/test_dify_tools_http.py

.PHONY: build
build: clean-build ## Build wheel file
	@echo "🚀 Creating wheel file"
	@python3 scripts/ci_python_mirror.py build

# Export rather than interpolate VERSION into shell commands.
export VERSION

.PHONY: version-bump
version-bump: ## Synchronize release references: make version-bump VERSION=X.Y.Z (does not tag or publish).
	@uv run python scripts/release_version.py --write
	@$(MAKE) api-generate
	@$(MAKE) version-check
	@echo "Before publishing a stable release, add its website release notes and run make release-check."

.PHONY: version-check
version-check: ## Check release references and generated API code; optionally assert VERSION=X.Y.Z or a release tag.
	@uv run python scripts/release_version.py --check
	@$(MAKE) api-generate-check js-api-generate-check

.PHONY: release-check
release-check: schema-release-check version-check upgrade-policy-check docs-install ## Check version references and require matching bilingual notes for a stable release.
	@cd website && node --import tsx --test tests/releases.test.ts

.PHONY: upgrade-policy-check
upgrade-policy-check: ## Verify the declared upgrade matrix, persistence review, and installation guidance.
	@uv run --locked python scripts/upgrade_release_gate.py

.PHONY: upgrade-release-test
upgrade-release-test: ## Validate distributions in dist and require successful installed-release upgrades.
	@uv run python scripts/run_upgrade_release_gate.py

.PHONY: clean-build
clean-build: ## Clean build artifacts
	@echo "🚀 Removing build artifacts"
	@uv run python -c "import shutil; import os; shutil.rmtree('dist') if os.path.exists('dist') else None"

.PHONY: publish
publish: ## Publish after release upgrade acceptance; UPGRADE_RELEASE_NOTES must name the reviewed release notes file.
	@uv run python scripts/run_upgrade_release_gate.py --release --publish --release-notes "$$UPGRADE_RELEASE_NOTES"

.PHONY: build-and-publish
build-and-publish: build publish ## Build and publish.

.PHONY: docs-install
docs-install: ## Install the website dependencies.
	@cd website && $(CI_PNPM) install --frozen-lockfile

.PHONY: docs-build
docs-build: docs-install ## Build the static website, including HTTP and Python API references.
ifeq ($(PC_REFRESH_CONTRIBUTORS),1)
	@cd website && node --import tsx scripts/refresh-contributors.ts
endif
	@cd website && CI=true pnpm build

.PHONY: docs-test
docs-test: docs-install ## Lint and build the static website.
	@cd website && CI=true pnpm lint
	@cd website && CI=true pnpm test
	@cd website && CI=true pnpm build

.PHONY: integration-manifest-docs
integration-manifest-docs: ## Generate the checked-in integration capability matrix pages.
	@uv run python scripts/generate_integration_manifest_docs.py

.PHONY: integration-manifest-docs-check
integration-manifest-docs-check: ## Verify the integration capability matrix pages are current.
	@uv run python scripts/generate_integration_manifest_docs.py --check

.PHONY: integration-manifest-check
integration-manifest-check: integration-manifest-docs-check ## Verify the complete integration capability contract.
	@uv run python -m pytest tests/test_integration_manifest.py

.PHONY: docs
docs: docs-install ## Build and serve the website locally.
	@cd website && pnpm dev -- $(ARGS)

.PHONY: help
help:
	@uv run python -c "import re; \
	[[print(f'\033[36m{m[0]:<20}\033[0m {m[1]}') for m in re.findall(r'^([a-zA-Z0-9_-]+):.*?## (.*)$$', open(makefile).read(), re.M)] for makefile in ('$(MAKEFILE_LIST)').strip().split()]"

.DEFAULT_GOAL := help

.PHONY: schema-check schema-release-check schema-freeze
schema-check: ## Validate the shared draft and registered Server migration chains.
	@uv run --locked python scripts/schema_release.py check

schema-release-check: ## Reject an unfrozen 000 migration before publication.
	@uv run --locked python scripts/schema_release.py check --release

schema-freeze: ## Freeze shared 000 resources after version-bump: VERSION=X.Y.Z.
	@uv run --locked python scripts/schema_release.py freeze
