.PHONY: help build cache cache-incremental worker install-agent install-integrations install-voice-summary disable-tts restart status stop check-route test check-mount

-include local.mk

UID_NUM := $(shell id -u)
REPO_DIR := $(CURDIR)
PREFIX ?= $(HOME)/.local/bin
BASE_DIR ?= $(HOME)/Library/Application Support/voice-notify
PLIST := $(HOME)/Library/LaunchAgents/com.local.voice-notify.plist
TTS_PLIST := $(HOME)/Library/LaunchAgents/com.local.voice-notify-tts.plist
STAGED_PLIST := build/com.local.voice-notify.plist
STAGED_TTS_PLIST := build/com.local.voice-notify-tts.plist
WORKER_BASE ?= /tmp/voice-notify-dev-$(UID_NUM)
VENV_PY ?= python3
TTS_MODEL ?= auto
TTS_CODEC ?= $(BASE_DIR)/models/Semantic-DACVAE-Japanese-32dim/weights.pth
# Runtime worker only; `make cache` always uses VENV_PY + TTS_MODEL. Point these at an mlx-audio venv + model directory for MLX.
WORKER_VENV_PY ?= $(VENV_PY)
WORKER_MODEL ?= $(TTS_MODEL)
HF_HOME ?= $(HOME)/.cache/huggingface
IDLE_UNLOAD ?= 600
# 0 = static clips only: the runtime TTS LaunchAgent is not started or health-checked.
RUNTIME_TTS ?= 1
RUNTIME_TTS_CLEAN := $(strip $(RUNTIME_TTS))
# 1 = restrict playback to headphones/USB audio only; 0 (default) = allow any idle output device.
REQUIRE_HEADPHONES ?= 0
REQUIRE_HEADPHONES_CLEAN := $(strip $(REQUIRE_HEADPHONES))
SOCKET_ARGS := $(if $(filter 0,$(RUNTIME_TTS_CLEAN)),--no-tts)
ROUTE_ARGS := $(if $(filter 1,$(REQUIRE_HEADPHONES_CLEAN)),--require-headphones)
DAEMON_PLIST_ARGS := $(strip $(if $(filter 0,$(RUNTIME_TTS_CLEAN)),--append-program-arg=--no-tts) $(if $(filter 1,$(REQUIRE_HEADPHONES_CLEAN)),--append-program-arg=--require-headphones))
SWIFT_CACHE ?= /tmp/swift-module-cache-$(UID_NUM)

help: ## Show available make targets
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-16s %s\n", $$1, $$2}'

check-mount: ## Verify external /Volumes/<name> mount point before writing (no-op for internal paths)
	@python3 -c 'import pathlib, sys; sys.path.insert(0, "scripts"); from tts_worker import ensure_volume_mounted; ensure_volume_mounted(pathlib.Path(sys.argv[1]))' "$(BASE_DIR)" || { \
		echo "[ERROR] External volume for BASE_DIR is not mounted: $(BASE_DIR)" >&2; \
		exit 1; \
	}

build: ## Compile native Swift daemon (voice-notifyd) and hook client (voice-notify-hook)
	mkdir -p build "$(SWIFT_CACHE)"
	swiftc -O -module-cache-path "$(SWIFT_CACHE)" src/voice_notifyd.swift -o build/voice-notifyd
	swiftc -O -module-cache-path "$(SWIFT_CACHE)" src/voice_notify_hook.swift -o build/voice-notify-hook

cache: check-mount ## Pre-generate Japanese clip pool into an immutable generation directory (F0 >= 200 Hz)
	HF_HOME="$(HF_HOME)" "$(VENV_PY)" scripts/generate_cache.py --base-dir "$(BASE_DIR)" --model "$(TTS_MODEL)" --codec "$(TTS_CODEC)"

cache-incremental: check-mount ## Reuse verified clips from manifest.json and synthesize only new/changed variants
	HF_HOME="$(HF_HOME)" "$(VENV_PY)" scripts/generate_cache.py --base-dir "$(BASE_DIR)" --model "$(TTS_MODEL)" --codec "$(TTS_CODEC)" --reuse-existing

install-integrations: ## Symlink Pi and OMP in-process voice-notify extensions into ~/.pi and ~/.omp
	mkdir -p "$(HOME)/.pi/agent/extensions" "$(HOME)/.omp/agent/extensions"
	ln -sfn "$(REPO_DIR)/integrations/pi-voice-notify.ts" "$(HOME)/.pi/agent/extensions/voice-notify.ts"
	ln -sfn "$(REPO_DIR)/integrations/omp-voice-notify.ts" "$(HOME)/.omp/agent/extensions/voice-notify.ts"
	@echo "[OK] Linked Pi and OMP extensions"

install-voice-summary: ## Enable spoken summaries in new Claude Code sessions (sends replies to Claude Haiku; symlinks into ~/.claude/skills)
	mkdir -p "$(HOME)/.claude/skills"
	ln -sfn "$(REPO_DIR)/integrations/claude-voice-summary" "$(HOME)/.claude/skills/voice-summary"
	@echo "[OK] Linked voice-summary (remove the symlink to disable)"

worker: ## Run runtime Japanese TTS worker in foreground (isolated WORKER_BASE=/tmp/voice-notify-dev by default)
	@if [ -z "$$VOICE_NOTIFY_VOICES_CONFIG" ] && [ -f "$(BASE_DIR)/voices.json" ]; then export VOICE_NOTIFY_VOICES_CONFIG="$(BASE_DIR)/voices.json"; fi; \
	if [ -z "$$VOICE_NOTIFY_MODEL" ] && [ -f "$(BASE_DIR)/models/Irodori-TTS-v5-Small-MF/model.safetensors" ]; then export VOICE_NOTIFY_MODEL="$(BASE_DIR)/models/Irodori-TTS-v5-Small-MF/model.safetensors"; fi; \
	HF_HOME="$(HF_HOME)" "$(WORKER_VENV_PY)" scripts/tts_worker.py --base-dir "$(WORKER_BASE)" --model "$(WORKER_MODEL)" --codec "$(TTS_CODEC)" --idle-unload-sec "$(IDLE_UNLOAD)"

install-agent: check-mount build ## Stage & validate plists offline first, then swap binaries/LaunchAgents and verify sockets
	python3 scripts/render_plist.py $(DAEMON_PLIST_ARGS) config/com.local.voice-notify.plist.template "$(STAGED_PLIST)" \
		"__PREFIX__=$(PREFIX)" "__BASE_DIR__=$(BASE_DIR)" "__HOME__=$(HOME)"
	python3 scripts/render_plist.py config/com.local.voice-notify-tts.plist.template "$(STAGED_TTS_PLIST)" \
		"__VENV_PY__=$(WORKER_VENV_PY)" "__REPO_DIR__=$(REPO_DIR)" "__BASE_DIR__=$(BASE_DIR)" \
		"__TTS_MODEL__=$(WORKER_MODEL)" "__TTS_CODEC__=$(TTS_CODEC)" "__IDLE_UNLOAD__=$(IDLE_UNLOAD)" \
		"__HF_HOME__=$(HF_HOME)" "__HOME__=$(HOME)"
	plutil -lint "$(STAGED_PLIST)" "$(STAGED_TTS_PLIST)"
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify 2>/dev/null || true
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null || true
	@for _ in 1 2 3 4 5 6 7 8; do \
		alive=0; \
		launchctl print gui/$$(id -u)/com.local.voice-notify >/dev/null 2>&1 && alive=1; \
		launchctl print gui/$$(id -u)/com.local.voice-notify-tts >/dev/null 2>&1 && alive=1; \
		[ $$alive -eq 0 ] && break; \
		sleep 1; \
	done
	mkdir -p "$(PREFIX)" "$(HOME)/.config/voice-notify" "$(HOME)/Library/LaunchAgents" "$(BASE_DIR)/cache" "$(BASE_DIR)/logs"
	printf '%s\n' "$(BASE_DIR)" > "$(HOME)/.config/voice-notify/base_dir"
	rm -f "$(PREFIX)/voice-notifyd" "$(PREFIX)/voice-notify-hook"
	install -m 0755 build/voice-notifyd build/voice-notify-hook "$(PREFIX)/"
	cp "$(STAGED_PLIST)" "$(PLIST)"
ifneq ($(RUNTIME_TTS_CLEAN),0)
	cp "$(STAGED_TTS_PLIST)" "$(TTS_PLIST)"
	launchctl enable gui/$$(id -u)/com.local.voice-notify-tts
	launchctl bootstrap gui/$$(id -u) "$(TTS_PLIST)"
else
	-launchctl disable gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null || true
	rm -f "$(TTS_PLIST)"
	python3 -c 'import os, stat, sys; p = sys.argv[1]; st = os.lstat(p) if os.path.lexists(p) else None; os.unlink(p) if (st and stat.S_ISSOCK(st.st_mode)) else None' "$(BASE_DIR)/tts.sock"
endif
	launchctl bootstrap gui/$$(id -u) "$(PLIST)"
	python3 scripts/check_sockets.py --base-dir "$(BASE_DIR)" --wait 6.0 $(SOCKET_ARGS)

disable-tts: ## Stop only the runtime TTS LaunchAgent, also after login (set RUNTIME_TTS := 0 in local.mk too)
	launchctl disable gui/$$(id -u)/com.local.voice-notify-tts
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null || true
	python3 -c 'import os, stat, sys; p = sys.argv[1]; st = os.lstat(p) if os.path.lexists(p) else None; os.unlink(p) if (st and stat.S_ISSOCK(st.st_mode)) else None' "$(BASE_DIR)/tts.sock"

restart: ## Restart the enabled LaunchAgents
ifneq ($(RUNTIME_TTS_CLEAN),0)
	launchctl kickstart -k gui/$$(id -u)/com.local.voice-notify-tts
endif
	launchctl kickstart -k gui/$$(id -u)/com.local.voice-notify

stop: ## Unload and stop both LaunchAgents
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify 2>/dev/null || true
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null || true

status: ## Show LaunchAgent status, live CoreAudio route gate, and verify 0600 sockets (non-zero if unhealthy)
	@rc=0; \
	echo "=== voice-notifyd ==="; \
	if out=$$(launchctl print gui/$$(id -u)/com.local.voice-notify 2>/dev/null); then \
		printf '%s\n' "$$out" | head -n 15; \
	else \
		echo "not loaded"; rc=1; \
	fi; \
	echo "=== voice-notify-tts ==="; \
	if out=$$(launchctl print gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null); then \
		printf '%s\n' "$$out" | head -n 15; \
	elif [ "$(RUNTIME_TTS_CLEAN)" = "0" ]; then \
		echo "disabled (RUNTIME_TTS=0)"; \
	else \
		echo "not loaded"; rc=1; \
	fi; \
	echo "=== route ==="; \
	if [ -x "$(PREFIX)/voice-notifyd" ]; then "$(PREFIX)/voice-notifyd" --check-route $(ROUTE_ARGS); else ./build/voice-notifyd --check-route $(ROUTE_ARGS); fi; \
	echo "=== sockets ==="; \
	python3 scripts/check_sockets.py --base-dir "$(BASE_DIR)" $(SOCKET_ARGS) || rc=1; \
	exit $$rc

check-route: build ## Print current CoreAudio output/mic gate verdict as JSON (set REQUIRE_HEADPHONES=1 for headphones-only)
	./build/voice-notifyd --check-route $(ROUTE_ARGS)

test: build ## Run full dry-run verification and regression test suite
	python3 scripts/verify_daemon.py
