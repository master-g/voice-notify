.PHONY: help build cache worker install-agent restart status stop check-route test check-mount

-include local.mk

REPO_DIR := $(CURDIR)
PREFIX ?= $(HOME)/.local/bin
BASE_DIR ?= $(HOME)/Library/Application Support/voice-notify
PLIST := $(HOME)/Library/LaunchAgents/com.local.voice-notify.plist
TTS_PLIST := $(HOME)/Library/LaunchAgents/com.local.voice-notify-tts.plist
WORKER_BASE ?= /tmp/voice-notify-dev
VENV_PY ?= python3
TTS_MODEL ?= auto
TTS_CODEC ?= $(BASE_DIR)/models/Semantic-DACVAE-Japanese-32dim/weights.pth
HF_HOME ?= $(HOME)/.cache/huggingface
IDLE_UNLOAD ?= 600
SWIFT_CACHE ?= /tmp/swift-module-cache

help: ## Show available make targets
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-16s %s\n", $$1, $$2}'

check-mount: ## Verify external /Volumes/<name> mount point before writing (no-op for internal paths)
	@python3 -c 'import os, pathlib, sys; p = pathlib.Path(os.path.normpath(sys.argv[1])); parts = p.parts; vol = pathlib.Path("/Volumes") / parts[2] if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes" else None; sys.exit(0 if (vol is None or os.path.ismount(str(vol))) else 1)' "$(BASE_DIR)" || { \
		echo "[ERROR] External volume for BASE_DIR is not mounted: $(BASE_DIR)" >&2; \
		exit 1; \
	}

build: ## Compile native Swift daemon (voice-notifyd) and hook client (voice-notify-hook)
	mkdir -p build "$(SWIFT_CACHE)"
	swiftc -O -module-cache-path "$(SWIFT_CACHE)" src/voice_notifyd.swift -o build/voice-notifyd
	swiftc -O -module-cache-path "$(SWIFT_CACHE)" src/voice_notify_hook.swift -o build/voice-notify-hook

cache: check-mount ## Pre-generate Japanese clip pool into an immutable generation directory (F0 >= 200 Hz)
	HF_HOME="$(HF_HOME)" "$(VENV_PY)" scripts/generate_cache.py --base-dir "$(BASE_DIR)" --model "$(TTS_MODEL)" --codec "$(TTS_CODEC)"

worker: ## Run runtime Japanese TTS worker in foreground (isolated WORKER_BASE=/tmp/voice-notify-dev by default)
	HF_HOME="$(HF_HOME)" "$(VENV_PY)" scripts/tts_worker.py --base-dir "$(WORKER_BASE)" --model "$(TTS_MODEL)" --codec "$(TTS_CODEC)" --idle-unload-sec "$(IDLE_UNLOAD)"

install-agent: check-mount build ## Stop old services, render plists, install binaries & LaunchAgents, and ping sockets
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
	python3 -c 'import pathlib, sys; tmpl, dst, *pairs = sys.argv[1:]; text = pathlib.Path(tmpl).read_text("utf-8"); [text := text.replace(k, v) for k, v in (p.split("=", 1) for p in pairs)]; pathlib.Path(dst).write_text(text, "utf-8")' \
		config/com.local.voice-notify.plist.template "$(PLIST)" \
		"__PREFIX__=$(PREFIX)" "__BASE_DIR__=$(BASE_DIR)" "__HOME__=$(HOME)"
	python3 -c 'import pathlib, sys; tmpl, dst, *pairs = sys.argv[1:]; text = pathlib.Path(tmpl).read_text("utf-8"); [text := text.replace(k, v) for k, v in (p.split("=", 1) for p in pairs)]; pathlib.Path(dst).write_text(text, "utf-8")' \
		config/com.local.voice-notify-tts.plist.template "$(TTS_PLIST)" \
		"__VENV_PY__=$(VENV_PY)" "__REPO_DIR__=$(REPO_DIR)" "__BASE_DIR__=$(BASE_DIR)" \
		"__TTS_MODEL__=$(TTS_MODEL)" "__TTS_CODEC__=$(TTS_CODEC)" "__IDLE_UNLOAD__=$(IDLE_UNLOAD)" \
		"__HF_HOME__=$(HF_HOME)" "__HOME__=$(HOME)"
	plutil -lint "$(PLIST)" "$(TTS_PLIST)"
	launchctl bootstrap gui/$$(id -u) "$(TTS_PLIST)"
	launchctl bootstrap gui/$$(id -u) "$(PLIST)"
	python3 scripts/check_sockets.py --base-dir "$(BASE_DIR)" --wait 6.0

restart: ## Restart both LaunchAgents
	launchctl kickstart -k gui/$$(id -u)/com.local.voice-notify-tts
	launchctl kickstart -k gui/$$(id -u)/com.local.voice-notify

stop: ## Unload and stop both LaunchAgents
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify 2>/dev/null || true
	-launchctl bootout gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null || true

status: ## Show LaunchAgent status, socket health pings, and live CoreAudio route gate
	@echo "=== voice-notifyd ==="
	@if out=$$(launchctl print gui/$$(id -u)/com.local.voice-notify 2>/dev/null); then \
		printf '%s\n' "$$out" | head -n 15; \
	else \
		echo "not loaded"; \
	fi
	@echo "=== voice-notify-tts ==="
	@if out=$$(launchctl print gui/$$(id -u)/com.local.voice-notify-tts 2>/dev/null); then \
		printf '%s\n' "$$out" | head -n 15; \
	else \
		echo "not loaded"; \
	fi
	@echo "=== sockets ==="
	@python3 scripts/check_sockets.py --base-dir "$(BASE_DIR)" || true
	@echo "=== route ==="
	@if [ -x "$(PREFIX)/voice-notifyd" ]; then "$(PREFIX)/voice-notifyd" --check-route; else ./build/voice-notifyd --check-route; fi

check-route: build ## Print current CoreAudio headphone/mic gate verdict as JSON
	./build/voice-notifyd --check-route

test: build ## Run full dry-run verification and regression test suite
	python3 scripts/verify_daemon.py
