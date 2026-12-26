# Ginno — desktop app build
#
# Reproduces the full packaged-app pipeline documented in
# docs/p3-packaging-notes.md:
#
#     web (Next static export)  →  runtime (PyInstaller --onedir bundle with
#     web_out + all deps)  →  staged as a Tauri resource  →  Tauri app + dmg.
#
# The runtime is a PyInstaller *onedir* bundle (executable + _internal/), not
# --onefile: onefile re-extracts ~3000 files into a fresh temp dir on every
# launch, and macOS endpoint-security scanning of each freshly-written library
# made every start take 15-25s. With onedir the files live at a stable, signed
# path inside Ginno.app, so they are scanned once and cached — subsequent
# starts drop to ~1-2s.
#
# Usage:
#     make app        # full rebuild → apps/desktop/target/release/bundle/...
#     make runtime    # just the PyInstaller bundle (dist/ginno-runtime/)
#     make web        # just the web static export
#     make mod-broker # ginno-mod-broker CLI → target/release/ (Python 发现梯子)
#     make mod-runner # mod-runner.mjs bundle (packages/mod-runner/dist/)
#     make tray-panel-helper # Rune 托盘面板 helper（dev 调试；make app 自动打 release 版并打包）
#     make clean      # remove build artifacts
#
# NOTE: `make app` overwrites apps/desktop/target/release/bundle/macos/Ginno.app
# — quit the running Ginno.app first, or the bundle step can hit a file lock.

SHELL   := /bin/bash
# Make runs a non-interactive shell (no rc files), so ensure the rustup
# shims are visible even when invoked outside a login shell; otherwise
# TRIPLE resolves to empty and the tauri build can't find its sidecar.
export PATH := $(HOME)/.cargo/bin:$(PATH)
ROOT    := $(CURDIR)
WEB_OUT := $(ROOT)/apps/web/out
RUNTIME := $(ROOT)/packages/runtime
# Where the onedir bundle is staged; tauri.conf.json bundles it into
# Contents/Resources/resources/runtime/ and lib.rs launches the executable.
RUNTIME_RES := $(ROOT)/apps/desktop/resources/runtime
# tiktoken o200k_base BPE, cached filename = sha1(url); fetched best-effort
# before PyInstaller so the desktop bundle counts tokens offline.
TK_VOCAB := $(RUNTIME)/vendor/tiktoken/fb374d419588a4632f3f557e76b4b70aebbca790
# mod-runner.mjs staged beside it; tauri.conf.json bundles both under
# Contents/Resources/resources/ and lib.rs points GINNO_MOD_RUNNER_PATH at it.
RUNNER_RES := $(ROOT)/apps/desktop/resources/mod-runner.mjs
# Rune tray panel helper (release build) staged beside the runtime;
# `make app` passes tauri.package.conf.json (--config overlay) so the helper
# is bundled into Contents/Resources/resources/ without making plain
# `cargo check` require the file on a fresh checkout (tauri.conf.json stays
# helper-free on purpose; see the overlay's comment + packaging test).
# rune_panel::discover_binary then finds it there without an env override.
TRAY_HELPER     := $(ROOT)/crates/tray-panel-helper/target/release/ginno-tray-panel-helper
TRAY_HELPER_RES := $(ROOT)/apps/desktop/resources/ginno-tray-panel-helper

.PHONY: all app app-force app-impl tray-frames sidecar runtime web mod-broker mod-runner tray-panel-helper tray-panel-helper-bundle clean help e2e-ui

all: app

# 构建缓存（内容戳）：阶段未变则跳过。改一行 web 不再重跑 3-5 分钟的
# PyInstaller；clean 会一并清掉。戳 = 输入文件列表的内容哈希。
CACHE := $(ROOT)/.build-cache

## app: full rebuild — i18n check + web + runtime bundle + Tauri desktop app (+ dmg)
# The running-app guard first: rebuilding the runtime bundle in place while a
# live Ginno still maps it is the known zlib-extract corruption (CLAUDE.md
# 已知故障 #1). FORCE=1 skips the guard.
# 内层 $(MAKE) -j app-impl：mod-broker / mod-runner / sidecar(web→runtime)
# 三条独立链并行（guard 先串行通过，保持 fail-fast）。
app: check guard-app-not-running
	@$(MAKE) -j app-impl
	@# Unlock the dedicated codesign keychain (locked after sleep/reboot). It
	@# holds the self-signed "Ginno Local Code Signing" identity that keeps a
	@# stable designated requirement across rebuilds, so macOS TCC grants
	@# (Desktop/Documents access prompts) persist instead of resetting.
	@security unlock-keychain -p ginno $(HOME)/Library/Keychains/ginno-codesign.keychain-db 2>/dev/null || true
	@# 注意：Tauri 打包阶段会打印一行
	@#   "Warn skipping app notarization, no APPLE_ID & …"
	@# 这是本机自签（"Ginno Local Code Signing"）构建的**预期**输出，不是
	@# 配置错误——没有 Apple 公证凭据就不公证，.app 仍正常可用。
# TAURI_ARGS: extra args passed through to `tauri build` (default empty).
# Release CI uses it to override bundle.macOS.signingIdentity with ad-hoc
# ("--config release-override.conf.json") — runners have no local signing
# identities; see .github/workflows/release.yml.
	@if [ "$$(uname -s)" = Darwin ]; then \
	  GINNO_AX_SIGN="$${GINNO_AX_SIGN:-$(if $(CI),-,Ginno Local Code Signing)}" \
	    bash packages/cua-native/build.sh "$(RUNTIME_RES)"; \
	fi
	@$(MAKE) tray-frames
	cd $(ROOT)/apps/desktop && node node_modules/@tauri-apps/cli/tauri.js build \
	  --config tauri.package.conf.json $(TAURI_ARGS)
	@# Regression guard: an only-linker-signed .app makes WKWebView's
	@# Networking helper reject every request -> the webview white-screens
	@# while the sidecar looks perfectly healthy. bundle.macOS.signingIdentity
	@# in tauri.conf.json must produce a real (ad-hoc or better) signature.
	@app="$(ROOT)/apps/desktop/target/release/bundle/macos/Ginno.app"; \
	if codesign -dvvv "$$app" 2>&1 | grep -q linker-signed; then \
	  echo "❌ $$app is only linker-signed — the webview will white-screen."; \
	  echo "   Set bundle.macOS.signingIdentity in apps/desktop/tauri.conf.json."; \
	  exit 1; \
	fi
	@app="$(ROOT)/apps/desktop/target/release/bundle/macos/Ginno.app"; \
	if [ "$$(codesign -d --entitlements - --xml "$$app" 2>/dev/null | plutil -extract 'com\.apple\.security\.device\.audio-input' raw -o - - 2>/dev/null)" != true ]; then \
	  echo "❌ $$app is missing the signed microphone entitlement."; \
	  exit 1; \
	fi
	@codesign --verify --strict -R '=identifier "io.ginno.desktop.ax"' \
	  "$(ROOT)/apps/desktop/target/release/bundle/macos/Ginno.app/Contents/Resources/resources/runtime/GinnoAX.app"
	@# Tray panel helper must ship inside the bundle: rune_panel::discover_binary
	@# first hop is resource_dir/resources. Missing → every left click silently
	@# falls back to opening the main window (no panel).
	@helper="$(ROOT)/apps/desktop/target/release/bundle/macos/Ginno.app/Contents/Resources/resources/ginno-tray-panel-helper"; \
	if [ ! -x "$$helper" ]; then \
	  echo "❌ tray panel helper missing from the app bundle (expected $$helper)."; \
	  echo "   Check bundle.resources in apps/desktop/tauri.package.conf.json and tray-panel-helper-bundle."; \
	  exit 1; \
	fi; \
	codesign --verify --strict "$$helper" || { echo "❌ tray panel helper signature invalid"; exit 1; }
	@echo "✅ Code signature, microphone entitlement and tray panel helper OK"
	@echo ""
	@echo "✅ Built:"
	@echo "   $(ROOT)/apps/desktop/target/release/bundle/macos/Ginno.app"
	@echo "   $(ROOT)/apps/desktop/target/release/bundle/dmg/"

## tray-frames: verify the checked-in tray PNGs and repair only missing or invalid frames
tray-frames:
	@check="$(ROOT)/apps/desktop/scripts/check_tray_frames.sh"; \
	bad=$$(bash "$$check" --bad-only) || true; \
	if [ -n "$$bad" ]; then \
	  echo "⚠️  修复托盘动画帧：$$bad"; \
	  for frame in $$bad; do \
	    path="apps/desktop/icons/tray_anim/$$frame"; \
	    if git -C "$(ROOT)" ls-files --error-unmatch -- "$$path" >/dev/null 2>&1; then \
	      git -C "$(ROOT)" restore --worktree -- "$$path" || exit 1; \
	    fi; \
	  done; \
	  bad=$$(bash "$$check" --bad-only) || true; \
	  if [ -n "$$bad" ]; then \
	    uv run --directory "$(RUNTIME)" --locked --extra docs python \
	      "$(ROOT)/apps/desktop/scripts/gen_tray_rainbow.py" --only $$bad || exit 1; \
	  fi; \
	fi; \
	bash "$$check"

## app-impl: app 的并行构建段（mod-broker / mod-runner / sidecar / tray-panel-helper 四链并发）
app-impl: mod-broker mod-runner sidecar tray-panel-helper-bundle

## pnpm-deps: 单次串行的 workspace 安装。mod-runner 与 web 两条链在 -j 下
## 并行，各自 `pnpm install` 会同时改根 node_modules 的 .pnpm hoist——
## 2026-10-21 打包失败即此竞态（两个 headless install 抢 unlink
## .pnpm/node_modules/autoprefixer → ENOENT → Error 254，间歇复现）。
## 两目标改为依赖本目标：安装只跑一次、且先于并行段开始。
## --config.confirm-modules-purge=false：node_modules 布局变化时 pnpm 会
## 交互式问「是否整目录重装」；make 构建（含 CI/脚本）不能卡在 stdin 上，
## 这里直接放行重建（内容由 lockfile 决定，结果不变）。
pnpm-deps:
	cd $(ROOT) && pnpm install --prefer-offline --config.confirm-modules-purge=false

## app-force: `app` without the running-app guard (FORCE=1) — convenience alias
# Exists because typing FORCE=1 in front of `make app` is easy to forget. It is
# a THIN alias: the guard's own warning and its reasoning are unchanged, and the
# post-build reminder below is printed unconditionally. If you want the safe
# path, quit Ginno first and use plain `make app`.
app-force:
	@$(MAKE) app FORCE=1
	@echo ""
	@echo "⚠️  Built while Ginno may have been running (guard skipped)."
	@echo "   FULLY QUIT AND RELAUNCH Ginno before verifying anything —"
	@echo "   otherwise lazy imports fail with 'zlib error: incorrect header"
	@echo "   check' and only a restart recovers (CLAUDE.md 已知故障 #1)."

## sidecar: stage the runtime onedir bundle as a Tauri resource
sidecar: runtime
	@# Never rm -rf the staging dir: Finder may recreate .DS_Store inside it
	@# mid-delete and rmdir would fail the build. rsync overwrites + prunes
	@# without rmdir-ing the watched dir, so the race cannot fail the build
	@# (a .DS_Store sneaking in mid-transfer just stays until find cleans it).
	mkdir -p $(RUNTIME_RES)
	rsync -a --delete $(RUNTIME)/dist/ginno-runtime/ $(RUNTIME_RES)/
	@find $(RUNTIME_RES) -name .DS_Store -delete
	@# mod-runner rides along as its own bundled resource (plain text, no
	@# signing concerns — design §11); mod-runner ran before us via app's
	@# prerequisite order, so the dist file exists.
	cp $(ROOT)/packages/mod-runner/dist/mod-runner.mjs $(RUNNER_RES)
	@echo "✅ Runtime bundle → $(RUNTIME_RES)"

## guard-app-not-running: refuse to build while a live Ginno maps the bundle
# Rebuilding the PyInstaller bundle in place under a running Ginno is the
# known zlib-extract failure (CLAUDE.md 已知故障 #1: PyInstaller re-opens the
# archive by path on every lazy extract; swapped bytes → garbage reads → only
# a restart recovers). Same for the broker/tauri app itself (file locks).
# FORCE=1 skips the guard for scripted rebuilds that already quit the app.
guard-app-not-running:
	@if [ "$(FORCE)" = "1" ]; then \
	  echo "⚠️  FORCE=1 — running-app guard skipped"; exit 0; \
	fi; \
	if ps -Aww -o args= | grep -qE '/[G]inno\.app/Contents/MacOS/(ginno-desktop|Ginno)([[:space:]]|$$)'; then \
	  echo "❌ Ginno.app is running. Replacing its bundle under a live process"; \
	  echo "   corrupts lazy PyInstaller extracts (zlib errors until restart)."; \
	  echo "   先用 ⌘Q 退出 Ginno，再运行 make app。"; \
	  echo "   如需保持运行，使用 make app-force，出包后用 ⌘Q 退出并打开新包。"; exit 1; \
	fi; \
	pids=$$(lsof -t -iTCP:8787 -sTCP:LISTEN 2>/dev/null); \
	if [ -n "$$pids" ]; then \
	  busy=""; \
	  for pid in $$pids; do \
	    if ps -p $$pid -o args= | grep -qE "ginno-runtime|ginno_runtime\.server|Ginno\.app"; then \
	      busy="$$busy $$pid"; \
	    fi; \
	  done; \
	  if [ -n "$$busy" ]; then \
	    echo "❌ Port 8787 is held by a Ginno sidecar ($$busy)."; \
	    echo "   停掉 sidecar 后运行 make app。如需保持运行，使用 make app-force 并在出包后重启。"; \
	    exit 1; \
	  fi; \
	fi; \
	echo "✅ No live Ginno / sidecar — safe to rebuild"

## runtime-wheel: pure-python wheel of the runtime (benchmark harness delivery).
# workbuddy-bench freezes this into a PyInstaller onefile inside manylinux_2_28
# (configs/harnesses/ginno/docker/Dockerfile in the bench fork). Pure python →
# the wheel built on macOS installs fine on Linux.
runtime-wheel:
	cd $(RUNTIME) && uv build --out-dir dist
	@echo "✅ Wheel → $(RUNTIME)/dist/ginno_runtime-*.whl"
	@echo "   stage into the bench: scripts/ginno/stage-wheel.sh <wheel>"

## mod-broker: the ginno-mod-broker CLI (dev/web mode — Python spawns it)
# --target-dir $(ROOT)/target puts the binary exactly on the runtime's
# discovery ladder (bridge_utils.py: <repo>/target/{debug,release}/). The
# desktop app does NOT use this binary — it links the crate in-process via a
# path dependency (design §2: one crate, two hosts).
mod-broker:
	cargo build --release --manifest-path $(ROOT)/crates/mod-broker/Cargo.toml --target-dir $(ROOT)/target
	@echo "✅ Broker CLI → $(ROOT)/target/release/ginno-mod-broker"

## tray-panel-helper: Rune 托盘面板 helper（macOS 左键面板，docs 见
## crates/tray-panel-helper/README.md）。独立 crate、不入 workspace；dev 调试构建
## target/debug（壳的发现梯子第三跳），make app 走 tray-panel-helper-bundle 打
## release 版并 stage 进 resources，找不到 helper 就把左键改为打开主窗口。
## 测试：cd crates/tray-panel-helper && cargo test（headless Runtime，不开窗）。
# 必须在 crate 目录内跑 cargo：rustup 按 cwd 读该目录的 rust-toolchain.toml
# （1.99.1，与 Rune 固定 revision 一致）；stable 1.97 解析不了 Rune 的 manifest。
tray-panel-helper:
	cd $(ROOT)/crates/tray-panel-helper && cargo build
	@echo "✅ Tray panel helper → crates/tray-panel-helper/target/debug/ginno-tray-panel-helper"

## tray-panel-helper-bundle: 打包用 release 版 helper → apps/desktop/resources/
# tauri.package.conf.json（make app 的 --config 叠加）把它收进 Contents/Resources/resources/，
# rune_panel::discover_binary 第一跳（resource_dir/resources）即命中；发布包
# 不再依赖 GINNO_TRAY_PANEL_HELPER 或本机 dev checkout 的 target 目录。
tray-panel-helper-bundle:
	mkdir -p $(dir $(TRAY_HELPER_RES))
	cd $(ROOT)/crates/tray-panel-helper && cargo build --release
	cp $(TRAY_HELPER) $(TRAY_HELPER_RES)
	@echo "✅ Tray panel helper (release) → $(TRAY_HELPER_RES)"

## mod-runner: the mod-runner.mjs single-file bundle (esbuild)
# Packaged form: sidecar stages it as a Tauri resource; dev/web form: the
# runtime's resolve_runner() finds it at packages/mod-runner/dist/.
# 内容戳：源未变且 dist 在 → 跳过。
mod-runner: pnpm-deps
	@mkdir -p $(CACHE); \
	h=$$( (find $(ROOT)/packages/mod-runner/src $(ROOT)/packages/mod-runner/package.json -type f 2>/dev/null | sort | xargs cat 2>/dev/null) | shasum | cut -d' ' -f1); \
	if [ -f $(CACHE)/mod-runner.stamp ] && [ "$$(cat $(CACHE)/mod-runner.stamp)" = "$$h" ] && [ -f $(ROOT)/packages/mod-runner/dist/mod-runner.mjs ]; then \
	  echo "⏭️  mod-runner 未变，跳过"; \
	else \
	  cd $(ROOT) && pnpm --filter @ginno/mod-runner build && echo "$$h" > $(CACHE)/mod-runner.stamp; \
	fi
	@echo "✅ Runner bundle → $(ROOT)/packages/mod-runner/dist/mod-runner.mjs"

## runtime: PyInstaller onedir bundle with web_out + all deps (incl. docs extra)
# `--extra docs` installs the file-parsing deps. files/extractors.py imports
# them lazily (keeps startup light); the --collect-all flags bundle them
# regardless, so no eager import at startup is needed (see _frozen_imports.py).
# 内容戳：runtime 源/web_out/extension 未变且 bundle 在 → 跳过（改一行 web
# 不再重跑几分钟的 PyInstaller）。FORCE_RUNTIME=1 强制重打。
# arm64 macOS 实测：PyInstaller 的 --strip 用 strip -S 去除调试符号，
# 并在调整 dylib 路径后重新签名。可用 RUNTIME_STRIP_FLAG= 重建对照包。
RUNTIME_STRIP_FLAG := $(if $(filter Darwin-arm64,$(shell uname -s)-$(shell uname -m)),--strip)
#
# PyInstaller 的 5 条已知良性 WARNING 在这里过滤掉（否则每次 make app 都刷
# 一屏警告）：
#   · langchain_openai/.middleware、langchain_anthropic/.middleware —— 可选
#     集成子包，只在装了 `langchain`（非本项目依赖）时可 import；
#   · pandas.plotting._matplotlib —— 可选绘图后端，没装 matplotlib；
#   · Library user32/msvcrt required via ctypes not found —— 只在 Windows
#     存在的系统 DLL，macOS 侧是误报。
# 只按精确文案过滤这 5 类；其他任何新 WARNING 仍然照常输出（不要改成
# --log-level ERROR，会连真问题一起吞掉）。`set -o pipefail` 保证
# PyInstaller 失败时管道不把非零退出码吞掉（macOS /bin/sh = bash 3.2 支持）。
# Compress only the copied draw.io asset before recording the runtime stamp.
# The Next export and dev server keep their ordinary JavaScript asset.
# Monty imports _binary from its native module, outside PyInstaller analysis.
runtime: web
	@monty_worker=$$(cd $(RUNTIME) && PYTHONPATH=src uv run --locked --extra docs python -m ginno_runtime.code_mode.monty_worker) || exit $$?; \
	monty_digest=$$(shasum -a 256 "$$monty_worker") || exit $$?; \
	monty_digest=$${monty_digest%% *}; \
	mkdir -p $(CACHE); \
	h=$$( (find $(RUNTIME)/src $(RUNTIME)/bin $(ROOT)/packages/extension/src $(ROOT)/packages/extension/native-host -type f 2>/dev/null | sort | xargs cat 2>/dev/null; \
	       find $(WEB_OUT) -type f 2>/dev/null | sort | xargs shasum 2>/dev/null; \
	       cat $(RUNTIME)/pyproject.toml $(RUNTIME)/uv.lock $(ROOT)/Makefile; \
	       printf '%s\n' "$$monty_digest" '$(RUNTIME_STRIP_FLAG)') | shasum | cut -d' ' -f1); \
	if [ "$(FORCE_RUNTIME)" != "1" ] && [ -f $(CACHE)/runtime.stamp ] && [ "$$(cat $(CACHE)/runtime.stamp)" = "$$h" ] && [ -x $(RUNTIME)/dist/ginno-runtime/ginno-runtime ] && [ -x $(RUNTIME)/dist/ginno-runtime/_internal/code_mode_worker/monty ]; then \
	  echo "⏭️  runtime 输入未变，跳过 PyInstaller"; \
	else \
	  rm -f $(CACHE)/runtime.stamp || exit $$?; \
	  printf '{"fingerprint": "%s", "channel": "app", "built_at": "%s", "repo": "%s", "input_fingerprint": "%s"}\n' \
	    "$$(git rev-parse --short HEAD 2>/dev/null || echo nogit)$$(git diff --quiet 2>/dev/null || printf -- -dirty)" \
	    "$$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$$(cd $(ROOT) && pwd)" "$$h" > $(RUNTIME)/build-info.json; \
	  python3 $(RUNTIME)/scripts/fetch_tiktoken_vocab.py || true; \
	  cd $(RUNTIME) && set -o pipefail && uv run --locked --extra docs pyinstaller $(RUNTIME_STRIP_FLAG) --noconfirm --onedir --paths src --name ginno-runtime \
	  --collect-all tiktoken \
	  --collect-all tiktoken_ext \
	  --hidden-import ginno_runtime.cua_native --hidden-import pydantic_monty._binary \
	  --add-binary="$${monty_worker}:code_mode_worker" \
	  --collect-all langchain_openai --collect-all langchain_anthropic \
	  --collect-all langgraph --collect-all mcp --collect-all pydantic \
	  --collect-all pandas --collect-all python_calamine --collect-all openpyxl \
  --exclude-module pandas.tests --exclude-module 'pandas.tests.*' \
  --exclude-module pandas.conftest --exclude-module pandas.util._test_decorators \
	  --collect-all docx --collect-all pptx --collect-all pypdf \
	  --add-data "$(WEB_OUT):web_out" \
	  --add-data "$(RUNTIME)/build-info.json:." \
	  --add-data "$(ROOT)/packages/extension/src:extension_src" \
	  --add-data "$(ROOT)/packages/extension/native-host:extension_src_native_host" \
	  --add-data "$(RUNTIME)/src/ginno_runtime/i18n:ginno_runtime/i18n" \
	  --add-data "$(RUNTIME)/src/ginno_runtime/codex_capabilities.json:ginno_runtime" \
	  --add-data "$(RUNTIME)/src/ginno_runtime/skills/builtin:ginno_runtime/skills/builtin" \
	  --add-data "$(ROOT)/apps/web/messages:web_messages" \
	  --exclude-module anthropic._vendor.httpx_aiohttp \
	  --exclude-module aiohttp \
	  --exclude-module yarl \
	  --exclude-module frozenlist \
	  --exclude-module multidict \
	  --exclude-module aiosignal \
	  --exclude-module setuptools \
	  --exclude-module pkg_resources \
	  --exclude-module pip \
	  --exclude-module wheel \
	  $(if $(wildcard $(TK_VOCAB)),--add-data "$(TK_VOCAB):tiktoken_cache",) \
	  bin/ginno-runtime.py 2>&1 \
	    | python3 $(ROOT)/scripts/filter_build_output.py 'WARNING: (Failed to collect submodules for .(langchain_openai|langchain_anthropic)\.middleware.|Failed to collect submodules for .pandas\.plotting\._matplotlib.|Library (user32|msvcrt) required via ctypes not found)' \
	  && test "$$($(RUNTIME)/dist/ginno-runtime/_internal/code_mode_worker/monty --version)" = "monty-runtime 1.7.0" \
	  && gzip -n -9 $(RUNTIME)/dist/ginno-runtime/_internal/web_out/vendor/viewer-static.min.js \
	  && echo "$$h" > $(CACHE)/runtime.stamp; \
	fi
	@# 2026-11-18 瘦身（零风险通道）：剥 collect_all 附带的 *.dist-info。
	@# 例外保留 mcp（fastmcp/__init__ 顶层无兜底调用 importlib.metadata.version
	@# "mcp"）；langchain/aiohttp 系查询均有 try/except 兜底。
	@# 2026-11-19 补救（P0 回归）：httpx2/__version__.py 在 import 顶层调
	@# version("httpx2") 无兜底——anthropic/_types.py import 它，瘦身剥掉其
	@# dist-info 后懒加载 import anthropic 即炸（每日总结定时任务实锤：
	@# PackageNotFoundError: httpx2）；httpcore2（httpx2 传输层）与
	@# ginno_runtime（mods/ops.py version("ginno-runtime")）同款地雷——
	@# 三者 import 顶层查元数据且无兜底，白名单保留，其余照剥。
	@# 防回归：tests/e2e/test_packaged_import_health.py 实测两条懒加载链。
	@# 2026-11-24 瘦身：--collect-all pandas 会把 pandas/tests 整棵子包连同
	@# 数据文件收进来（_internal/pandas/tests 15M + PYZ 里 7.46M 含 _pytest），
	@# 运行时零引用。上面 --exclude-module 挡 PYZ 模块；数据文件不走模块
	@# 分析，这里物理剥除（与 dist-info 剥除同款零风险通道）。
	@rm -rf $(RUNTIME)/dist/ginno-runtime/_internal/pandas/tests
	@find $(RUNTIME)/dist/ginno-runtime/_internal -maxdepth 1 -name '*.dist-info' \
	  ! -name 'mcp-*' ! -name 'httpx2-*' ! -name 'httpcore2-*' ! -name 'ginno_runtime-*' \
	  -exec rm -rf {} + 2>/dev/null || true
	@echo "✅ Runtime → $(RUNTIME)/dist/ginno-runtime/"

## web: build the Next.js static export (bundled into the runtime as web_out/)
# pnpm install first: a fresh pull may add deps (lockfile-synced, ~1s no-op
# when up to date) — without it `next build` fails on missing modules.
# 校验构建输入、Next 构建 ID 和导出文件。旧版仅记录输入的缓存首次会重建。
web: pnpm-deps
	@# 构建前预检自愈（2026-11-14）：src/assets/fileicons 被神秘批量删除导致
	@# next build 解析 `@/assets/fileicons/*.svg` import 失败、整包构建挂掉。
	@# #90 的守卫只盯 apps/web/public 且在 build 之后，救不及（build 已失败）。
	@# 构建不应修改 git 跟踪的资产文件——发现 D/改动即 git restore，确保 build
	@# 前 fileicons 齐全；未跟踪文件（vendor 构建产物等）不动。
	@if ! git -C $(ROOT) diff --quiet -- apps/web/src/assets apps/web/public 2>/dev/null; then \
	  echo "⚠️⚠️  构建前发现 src/assets|public 跟踪资产被改动/删除——git restore 自愈"; \
	  git -C $(ROOT) status --porcelain -- apps/web/src/assets apps/web/public | head -8; \
	  git -C $(ROOT) checkout -- apps/web/src/assets apps/web/public 2>/dev/null || true; \
	  echo "✅ 资产已对照 HEAD 恢复（构建继续）"; \
	fi
	@python3 "$(ROOT)/scripts/build_web.py" "$(WEB_OUT)" "$(CACHE)/web.stamp"
	# 防呆（2026-10-14 icon 事故）：next build 曾静默漏拷整个 public/ 到 out/
	# （2026-11-09 svg 事故根因补丁）：public/ 此前不在内容戳里——新增
	# fileicons/、vendor/ 等静态资产时 stamp 命中跳过重建，旧 out/ 永远缺
	# 新资产，全靠下方补拷兜底自愈。现已把 public/ 纳入指纹：资产变更
	# 正确触发重建，补拷保留作第二道防线（防 next build 偶发污染）。
	# （app 内 /icon.png 被 sidecar catch-all 兜底成 index.html → icon 消失，
	# 构建全程无报错；且 stamp 已写，后续构建跳过重建、沿用坏产物）。校验
	# 因此必须独立于 skip/重建两条路径、每次都跑：缺了就补拷自愈，补不上
	# 则构建失败——宁可 loudly fail，不可静默带病出包。
	for f in $(ROOT)/apps/web/public/*; do \
	  [ -e "$$f" ] || continue; \
	  b=$$(basename "$$f"); \
	  ok=0; out_n=-1; src_n=0; \
	  if [ -d "$$f" ]; then \
	    src_n=$$(find "$$f" -type f 2>/dev/null | wc -l | tr -d ' '); \
	    if [ -d "$(WEB_OUT)/$$b" ]; then \
	      out_n=$$(find "$(WEB_OUT)/$$b" -type f 2>/dev/null | wc -l | tr -d ' '); \
	    fi; \
	    [ "$$src_n" = "$$out_n" ] && ok=1; \
	  elif [ -e "$(WEB_OUT)/$$b" ]; then \
	    ok=1; \
	  fi; \
	  if [ "$$ok" != "1" ]; then \
	    echo "⚠️  导出缺/损 public 资源 $$b（源 $$src_n / 导出 $$out_n 个文件），已补拷"; \
	    if [ -e "$(WEB_OUT)/$$b" ]; then rm -rf "$(WEB_OUT)/$$b"; fi; \
	    cp -R "$$f" "$(WEB_OUT)/$$b" || { echo "❌ 补拷失败：$$b"; exit 1; }; \
	  fi; \
	done

	# ── public 完整性自检+自愈（第三次 svg 失踪 2026-11-12；同 dev_swap §0.5）──
	# 构建窗口内 public 资产物理清零已发生 ×3，元凶毫秒级未目击。fileicons
	# 已迁 src/assets（import 打包，构建链摸不到）；本守卫护住 public 剩余
	# 跟踪资产（icon.png、vendor/viewer-static.min.js 等）——构建不应修改
	# git 跟踪的 public 文件，出现 D/改动即 git restore 拦截 + 告警。
	@if git -C $(ROOT) status --porcelain -- apps/web/public 2>/dev/null | grep -q .; then \
	  echo "⚠️⚠️  public 资产在构建窗口内被改动/删除——git restore 自愈中"; \
	  git -C $(ROOT) status --porcelain -- apps/web/public | head -5; \
	  git -C $(ROOT) checkout -- apps/web/public 2>/dev/null || true; \
	  echo "✅ public 已对照 HEAD 自愈（构建继续）"; \
	fi

.PHONY: check-filename-case
## check-filename-case: 文件名大小写冲突检查（macOS 默认磁盘不区分大小写，TS1149 会让 app 构建失败）
check-filename-case:
	python3 $(ROOT)/scripts/check_filename_case.py

.PHONY: check
## check: i18n catalog 一致性检查（i18n-design.md §10.2；app 的前置依赖，构建即拦截）
check: check-filename-case
	python3 $(ROOT)/scripts/check_i18n.py
	python3 $(ROOT)/scripts/check_i18n_hardcode.py

.PHONY: smoke
## smoke: 全流程确定性冒烟（odw-comparison P2-④）——fake LLM 下 server 装配
## → 会话一轮对话 → workflow run 走完。CI/发版前的最短「整机能转」证据链。
smoke:
	cd $(ROOT)/packages/runtime && uv run --group test --locked pytest tests/e2e/test_smoke_fake_llm.py -q

## e2e-ui: packaged-UI Playwright e2e — 真浏览器验证列表/添加session（缺 chromium 自动安装）
# Sync with --extra docs too: a bare `--group test` sync would UNINSTALL the
# docs extras (pandas/openpyxl/…), silently breaking the files-preview unit
# tests afterward.
e2e-ui:
	cd $(RUNTIME) && uv sync --locked --group test --extra docs && uv run --locked --group test --extra docs pytest tests/e2e/test_packaged_ui_playwright.py -q

## clean: remove build artifacts (web export, PyInstaller output, staged bundle)
clean:
	rm -rf $(WEB_OUT)
	rm -rf $(RUNTIME)/dist $(RUNTIME)/build $(RUNTIME)/ginno-runtime.spec
	rm -rf $(RUNTIME_RES) $(RUNNER_RES) $(ROOT)/apps/desktop/binaries
	rm -rf $(ROOT)/target $(ROOT)/crates/mod-broker/target
	rm -rf $(CACHE)

.PHONY: loc
## loc: 统计代码行数（按树分组，排除构建产物/依赖；零依赖 find+wc，无需 cloc）
loc:
	@ex='( -name node_modules -o -name .venv -o -name __pycache__ -o -name dist \
	      -o -name build -o -name out -o -name target -o -name .next \
	      -o -name coverage -o -name .turbo -o -name .git ) -prune -o -type f'; \
	count() { \
	  n=$$(find "$$1" $$ex \( $$2 \) -print 2>/dev/null | wc -l | tr -d ' '); \
	  l=$$(find "$$1" $$ex \( $$2 \) -print0 2>/dev/null | xargs -0 cat 2>/dev/null | wc -l | tr -d ' '); \
	  printf '%-26s %8s %12s\n' "$$3" "$$n" "$$l"; \
	  tn=$$((tn + n)); tl=$$((tl + l)); \
	}; \
	tn=0; tl=0; \
	printf '%-26s %8s %12s\n' 'tree' 'files' 'lines'; \
	count $(RUNTIME)/src       '-name *.py'          'runtime src (py)'; \
	count $(RUNTIME)/tests     '-name *.py'          'runtime tests (py)'; \
	count $(ROOT)/apps/web/src '-name *.ts -o -name *.tsx' 'web src (ts/tsx)'; \
	count $(ROOT)/apps/desktop/src '-name *.rs'      'desktop (rs)'; \
	count $(ROOT)/crates/mod-broker/src '-name *.rs' 'mod-broker (rs)'; \
	count $(ROOT)/packages/mod-runner '-name *.mjs -o -name *.ts' 'mod-runner'; \
	count $(ROOT)/packages/extension '-name *.js -o -name *.py'   'extension'; \
	count $(ROOT)/scripts     '-name *.py -o -name *.sh' 'scripts'; \
	printf '%-26s %8s %12s\n' '──────' '──────' '────────'; \
	printf '%-26s %8s %12s\n' 'total' "$$tn" "$$tl"

## help: list targets
help:
	@grep -E '^## ' $(MAKEFILE_LIST) | sed 's/## /  /'

## dev-swap: 开发热切换 build 段（docs/runtime-hot-swap-design.md）。
## 完成切换需壳 finish_dev_swap（前端事件自动触发 / Debug 菜单手动）。
dev-swap:
	@FORCE=$${FORCE:-0} SKIP_TESTS=$${SKIP_TESTS:-0} \
	  DEV_SWAP_REQUESTED_BY=$${DEV_SWAP_REQUESTED_BY:-cli} bash scripts/dev_swap.sh

## dev-swap-clean: 删除 dev-override，回到 app 内置 bundle（下次重启生效）。
dev-swap-clean:
	@rm -rf "$${GINNO_HOME:-$$HOME/.ginno}/dev-override" && echo "✅ dev-override 已清除（重启 runtime 后回到 app 内置 bundle）"
