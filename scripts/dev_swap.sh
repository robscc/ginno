#!/usr/bin/env bash
# Dev hot-swap build 段（docs/runtime-hot-swap-design.md §3.4）：
#   检查 quiesce（无运行中 turn）→ [pytest] → make runtime → blue-green 预检
#   （新 bundle 在独立端口 + temp home 探活验指纹）→ ditto 到
#   dev-override/ginno-runtime.v{sha}-{ts}/ → symlink 原子切 → state.json=pending。
# 之后由壳的 finish_dev_swap 完成重启+验证+回滚（前端事件 / Debug 菜单 / agent）。
#
# 用法： make dev-swap [SKIP_TESTS=1] [FORCE=1]   （FORCE 跳过 quiesce 检查）
# 回出厂： make dev-swap-clean
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUNTIME="$ROOT/packages/runtime"
DIST="$RUNTIME/dist/ginno-runtime"
OVERRIDE_DIR="${GINNO_HOME:-$HOME/.ginno}/dev-override"
LINK="$OVERRIDE_DIR/ginno-runtime"
PORT="${GINNO_RUNTIME_PORT:-8787}"
# 进度上报端口（goal 约定：GINNO_PORT/PORT，默认 8787；回落 GINNO_RUNTIME_PORT）。
PROGRESS_PORT="${GINNO_PORT:-${PORT:-${GINNO_RUNTIME_PORT:-8787}}}"

log()   { printf '%s[dev-swap]%s %s\n' "$C_CYAN" "$C_OFF" "$*"; }
die()   { printf '%s[dev-swap]%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; exit 1; }

RUN_ID=""      # = NEW_DIR（目标目录名），进度上报的幂等键
CURRENT_STAGE=""   # die() 时给当前阶段标 fail 用

# report <stage> <state> [detail] [pct] [log_tail]
#   1) 终端日志（保留原样）；2) [devswap-progress] 结构化行（sidecar 逐行
#   解析通道，registry.py _dev_swap_background）；3) curl POST 上报端点。
#   三个通道任何一个失败都静默——进度可视化绝不影响构建。
report() {
  local stage="$1" state="$2" detail="${3:-}" pct="${4:-}" log_tail="${5:-}"
  CURRENT_STAGE="$stage"
  local json
  json=$(RUN_ID="$RUN_ID" STAGE="$stage" STATE="$state" DETAIL="$detail" PCT="$pct" LOG_TAIL="$log_tail" \
    python3 -c '
import json, os, re
d = {"run_id": os.environ["RUN_ID"], "stage": os.environ["STAGE"],
     "state": os.environ["STATE"], "detail": os.environ["DETAIL"] or None}
pct = os.environ["PCT"]
if pct:
    d["pct"] = int(pct)
if log_tail := os.environ["LOG_TAIL"]:
    d["log_tail"] = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", log_tail)
print(json.dumps(d, ensure_ascii=False))
') || return 0
  # [devswap-progress] 前缀行：stdout 解析通道（run_id 为空时解析端会跳过）。
  # 与 curl 双写，端点侧以签名去重。
  printf '[devswap-progress] %s\n' "$json"
  curl -s -m 2 -X POST "http://127.0.0.1:$PROGRESS_PORT/api/devswap/progress" \
    -H 'Content-Type: application/json' -d "$json" >/dev/null 2>&1 || true
}

die_stage() {
  local detail="$1" log_tail="${2:-}"
  if [ -n "$RUN_ID" ] && [ -n "$CURRENT_STAGE" ]; then
    report "$CURRENT_STAGE" fail "$detail" "" "$log_tail"
  fi
  if [ -n "$log_tail" ]; then printf '%s\n' "$log_tail" >&2; fi
  die "$detail"
}
# 进度和可展开日志用于应用热切换面板。仅终端输出使用颜色。
if [ -t 1 ] || [ -t 2 ]; then
  C_CYAN=$'\033[36m'; C_RED=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_CYAN=''; C_RED=''; C_OFF=''
fi

# ---- 前置 ---------------------------------------------------------------
# GUI 最小 PATH 兜底：/dev-swap 由 sidecar 原样透传 os.environ 起 bash
# （registry.py _dev_swap_background），from-Finder 启动时 PATH 只有
# /usr/bin:/bin:...，而 uv 在 Homebrew、node 在 ~/.local/bin（pnpm 也依赖
# 二者，make runtime → web 链路同样要）。同款先例：rtk_bridge.detect_rtk、
# external_agents/base._resolve_cli 的 extra 目录清单。
for _d in /opt/homebrew/bin /usr/local/bin /opt/homebrew/sbin \
          "$HOME/.local/bin" "$HOME/bin"; do
  case ":$PATH:" in *":$_d:"*) continue ;; esac
  if [ -d "$_d" ]; then PATH="$_d:$PATH"; fi
done
unset _d
export PATH
command -v uv >/dev/null || die "uv 不在 PATH（已兜底 Homebrew 前缀与 ~/.local/bin）"
[ -x "$DIST/ginno-runtime" ] || die "dist bundle 不存在（先跑 make runtime）"

SHA="$(git -C "$ROOT" rev-parse --short HEAD)$(git -C "$ROOT" diff --quiet || printf -- -dirty)"
TS="$(date +%s)"
NEW_DIR="ginno-runtime.v${SHA%%-*}.$TS"   # v{sha8}.{epoch}
# 期望指纹 = bundle 自带的 build-info.json（2026-11-11 修复）：Makefile 的
# 跳过判定按 runtime 输入内容哈希——非 runtime 提交后跳过 PyInstaller
# 重建，bundle 指纹停在最后一个 runtime 提交；而这里原来用 HEAD sha 做
# 期望，必然失配 → preflight 必炸（bd613b7 scripts-only 提交实录）。
# bundle 指纹才是「将要上线的东西」的唯一真源。⚠️ 实际读取必须在
# make runtime 之后（2026-11-11 二段修：开头读的是旧 build-info.json，
# build 重建后内嵌指纹已变 → preflight 又失配）。此处仅声明默认值。
FINGERPRINT="$SHA"
RUN_ID="$NEW_DIR"

# ── 取消基建（2026-11-11 用户需求：取消热更新）─────────────────────────
# 写 pidfile 供 /api/devswap/cancel 定位；TERM=优雅取消（切换点之前杀掉
# 完全无副作用——blue-green：symlink 未切，当前运行零影响）；EXIT 清理。
printf '%s\n' "$$" > "$OVERRIDE_DIR/current-run.pid"
printf '{"run_id": "%s", "new_dir": "%s", "started": %s}\n' "$RUN_ID" "$NEW_DIR" "$(date +%s)" > "$OVERRIDE_DIR/current-run.json"
on_cancel_term() {
  report "${CURRENT_STAGE:-build}" cancelled "外部取消（/dev-swap-cancel）——切换点之前中止，当前运行不受影响"
  rm -f "$OVERRIDE_DIR/current-run.pid" "$OVERRIDE_DIR/current-run.json"
  exit 0
}
trap on_cancel_term TERM INT
cleanup_pidfile() { rm -f "$OVERRIDE_DIR/current-run.pid" "$OVERRIDE_DIR/current-run.json"; }
trap cleanup_pidfile EXIT

# ---- 0.5 public 完整性快照（2026-11-11 svg 失踪案防御）--------------------
# 三批 apps/web/public 静态资产丢失（fileicons ×24 等）全部发生在热切换
# 窗口内（fs_usage 实锤：切换时刻 ginno-runtime 进程对 public 资产做
# rename，具体触碰环节未定位——构建链/symlink 切/壳重启三者之一）。
# 防御：构建前记内容指纹，切换完成后比对；丢失立即 git restore 自愈并
# 大字告警——把「热切换窗口丢资产」从静默事故变成 5 秒内自愈事件。
PUBLIC_SNAP="$(find "$ROOT/apps/web/public" -type f 2>/dev/null | sort | xargs md5 -q 2>/dev/null | shasum | cut -d' ' -f1)"
log "public 快照指纹 $PUBLIC_SNAP"

# ---- 1. quiesce：无运行中 turn（⌘Q gate 同款聚合）------------------------
if [ "${FORCE:-0}" != "1" ]; then
  report quiesce running "检查运行中 turn"
  RUNNING="$(curl -sf --max-time 5 "http://127.0.0.1:$PORT/api/running" 2>/dev/null || echo '{"offline":true}')"
  if [ "${RUNNING#*offline}" != "$RUNNING" ]; then
    report quiesce ok "runtime 不在线，跳过静默检查"
    log "runtime 不在线（$PORT 无响应）——跳过 quiesce/预检，直接进入构建切换"
  else
    BUSY="$(printf '%s' "$RUNNING" | python3 -c '
import json, sys
d = json.load(sys.stdin)
# 2026-11-07：tasks 不再计入 BUSY——后台任务是独立 shell 进程（spool 于
# tasks 目录，不依赖 sidecar），sidecar 重启不打断它们；而计入会造成
# 「后台发起的 dev-swap 自己拦自己」的自锁（本任务恰在 /api/running.tasks
# 里）。quiesce 的保护对象只有 turn（内存态随重启丢失）。
n = sum(1 for s in d.get("sessions", []) if s.get("running"))
print(n)' 2>/dev/null || echo "?")"
    if [ "$BUSY" != "0" ] && [ "$BUSY" != "?" ]; then
      die_stage "有 $BUSY 个运行中 turn/任务（/api/running）。等它们结束，或 FORCE=1 强制"
    fi
    report quiesce ok "无运行中 turn"
    log "quiesce OK（无运行中 turn）"
  fi
fi

# ---- 2. 单测（默认跑；SKIP_TESTS=1 跳过）--------------------------------
if [ "${SKIP_TESTS:-0}" != "1" ]; then
  report unit running "pytest -m unit"
  log "pytest -m unit …（SKIP_TESTS=1 跳过）"
  UNIT_LOG="$(mktemp /tmp/ginno-devswap-unit.XXXXXX)"
  if ! (cd "$RUNTIME" && uv run --group test --extra docs pytest -v -m unit --no-header -x) >"$UNIT_LOG" 2>&1; then
    die_stage "pytest -m unit 失败（日志：$UNIT_LOG）" "$(tail -c 4096 "$UNIT_LOG" | tail -n 30)"
  fi
  report unit ok "$(tail -2 "$UNIT_LOG")"
  rm -f "$UNIT_LOG"
fi

# ---- 3. 构建（内容 hash 增量；跑着 app 也安全）--------------------------
# pct 采样（design §2.1）：build 是耗时大头，PyInstaller 无原生进度——按 dist
# 产物体积增速粗估，5s 一采、封顶 95%（未完成前不谎报 100）。基线 = 构建前
# 旧 bundle 体积；无旧 bundle（首建）用 256MB 经验值。增量命中秒完时循环
# 自然只跑一两拍，无碍。
BASE_KB="$(du -sk "$DIST" 2>/dev/null | awk '{print $1}')"
case "$BASE_KB" in ''|*[!0-9]*) BASE_KB=0 ;; esac
[ "$BASE_KB" -lt 10240 ] && BASE_KB=262144   # <10MB 视为无基线 → 256MB 默认
# 进度模型（2026-11-07 重写）：PyInstaller 的 Analyzing 阶段（约 6 成耗时）不写
# dist，du 采样会长期 1% 后突跳 95%。改为：make 输出锚点（Analyzing/hooks/
# ctypes/base_library/PYZ/EXE/COLLECT）定基础进度，Analyzing 段按时间插值
# （预期 90s）爬 5→45%，COLLECT 段用 du 占比细分 80→95%。
# 注意：BSD mktemp 的 XXXXXX 必须在模板末尾（带 .log 后缀会生成字面量文件，
# 第二次运行即 File exists——2026-11-07 实测教训）。
BUILD_LOG="$(mktemp /tmp/devswap-build.XXXXXX).log"
report build_runtime running "make runtime（PyInstaller）" 1
log "make runtime …（构建日志: ${BUILD_LOG}）"
T0=$(date +%s)
ANCHOR_T=$T0
LAST_ANCHOR=0
report build_runtime running "make runtime（PyInstaller）"
make -C "$ROOT" runtime > "$BUILD_LOG" 2>&1 &
MAKE_PID=$!
(
  while kill -0 "$MAKE_PID" 2>/dev/null; do
    sleep 5
    NOW=$(date +%s)
    # 锚点从晚到早探测（log 追加式：出现晚锚点意味着之前全过）
    if   command grep -q "Building COLLECT" "$BUILD_LOG"; then A=80
    elif command grep -q "Building EXE" "$BUILD_LOG"; then A=70
    elif command grep -q "Building PYZ" "$BUILD_LOG"; then A=60
    elif command grep -q "Building base_library" "$BUILD_LOG"; then A=55
    elif command grep -q "ctypes DLLs" "$BUILD_LOG"; then A=50
    elif command grep -q "Processing module hooks" "$BUILD_LOG"; then A=45
    elif command grep -q "Analyzing" "$BUILD_LOG"; then A=5
    else A=1; fi
    if [ "$A" != "$LAST_ANCHOR" ]; then ANCHOR_T=$NOW; LAST_ANCHOR=$A; fi
    P=$A
    if [ "$A" = "5" ]; then
      # Analyzing 大头：段内时间插值 5→45（预期 90s，超时压在 44 等锚点）
      ELAPSED=$(( NOW - ANCHOR_T ))
      [ "$ELAPSED" -gt 90 ] && ELAPSED=90
      P=$(( 5 + ELAPSED * 40 / 90 ))
    elif [ "$A" = "80" ]; then
      # COLLECT：dist 实际在写，du 占比细分 80→95
      K="$(du -sk "$DIST" 2>/dev/null | awk '{print $1}' || echo 0)"
      case "$K" in ''|*[!0-9]*) K=0 ;; esac
      R=$(( K * 15 / (BASE_KB > 0 ? BASE_KB : 1) ))
      [ "$R" -gt 15 ] && R=15
      P=$(( 80 + R ))
    fi
    [ "$P" -lt 1 ] && P=1
    [ "$P" -gt 95 ] && P=95
    report build_runtime running "make runtime（PyInstaller）" "$P"
  done
) &
PCT_PID=$!
if ! wait "$MAKE_PID"; then
  kill "$PCT_PID" 2>/dev/null || true
  wait "$PCT_PID" 2>/dev/null || true
  die_stage "make runtime 失败（日志：$BUILD_LOG）" "$(tail -c 4096 "$BUILD_LOG" | tail -n 30)"
fi
kill "$PCT_PID" 2>/dev/null; wait "$PCT_PID" 2>/dev/null || true
report build_runtime ok "bundle 已重建" 100

# 期望指纹以 build 产物为准（build-info.json 是 make runtime 刚写的；
# 跳过重建时它是上一次的值——与 dist 内嵌一致，两种情况都对）。
FINGERPRINT="$(python3 -c "import json;print(json.load(open('$ROOT/packages/runtime/build-info.json')).get('fingerprint',''))" 2>/dev/null || true)"
[ -n "$FINGERPRINT" ] || FINGERPRINT="$SHA"
log "期望指纹（bundle build-info）：$FINGERPRINT"

# ---- 4. blue-green 预检：新 bundle 独立端口 + temp home 探活 -------------
# 起不来/指纹不对 → 直接判失败，绝不进入切换（当前运行不受任何影响）。
if curl -sf --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  report preflight running "blue-green 预检（临时数据目录和独立端口）"
  TMPHOME="$(mktemp -d /tmp/ginno-swap-preflight.XXXXXX)"
  PREFLIGHT_LOG="$TMPHOME/preflight.log"
  # Port 0 lets the OS reserve a port for this process, including concurrent swaps.
  # A clean runtime home never loads the desktop's delegated-chat configuration.
  env -u GINNO_SHELL_PID -u GINNO_MOD_BROKER_SOCK -u GINNO_MOD_BROKER_TOKEN -u GINNO_MOD_RUNNER_PATH \
    GINNO_HOME="$TMPHOME" GINNO_RUNTIME_PORT=0 "$DIST/ginno-runtime" >"$PREFLIGHT_LOG" 2>&1 &
  BG_PID=$!
  cleanup_bg() { kill "$BG_PID" 2>/dev/null || true; wait "$BG_PID" 2>/dev/null || true; rm -rf "$TMPHOME"; }
  trap 'cleanup_bg; cleanup_pidfile' EXIT
  OK=0
  PREFLIGHT_PORT=""
  for _ in $(seq 1 60); do
    kill -0 "$BG_PID" 2>/dev/null || break
    if [ -z "$PREFLIGHT_PORT" ]; then
      PREFLIGHT_PORT="$(sed -nE 's/.*Uvicorn running on http:\/\/127\.0\.0\.1:([0-9]+).*/\1/p' "$PREFLIGHT_LOG" | tail -1)"
      if [ -n "$PREFLIGHT_PORT" ]; then log "blue-green 预检：新 bundle 监听 :$PREFLIGHT_PORT"; fi
    fi
    if [ -n "$PREFLIGHT_PORT" ]; then
      FP="$(curl -sf --max-time 2 "http://127.0.0.1:$PREFLIGHT_PORT/api/health" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("build",{}).get("fingerprint",""))' 2>/dev/null || true)"
      if [ "$FP" = "$FINGERPRINT" ]; then OK=1; break; fi
    fi
    sleep 1
  done
  cleanup_bg; trap cleanup_pidfile EXIT
  [ "$OK" = "1" ] || die_stage "预检失败：新 bundle 未通过启动和指纹验证（期望 $FINGERPRINT）"
  report preflight ok "新 bundle 指纹 $FINGERPRINT"
  log "预检 OK：新 bundle 指纹 $FINGERPRINT"
fi

# ---- 5. ditto 到轮换目录（绝不写运行中路径）-----------------------------
mkdir -p "$OVERRIDE_DIR"
log "ditto → $OVERRIDE_DIR/$NEW_DIR"
ditto "$DIST" "$OVERRIDE_DIR/$NEW_DIR"
# ditto 残缺兜底（2026-11-04 实锤：B 目录为空却继续走到了 switch）：产物
# 二进制不存在 = 拷贝失败，就地判死，绝不切一个空 bundle。
if [ ! -x "$OVERRIDE_DIR/$NEW_DIR/ginno-runtime" ]; then
  die_stage "ditto 产物不完整：$OVERRIDE_DIR/$NEW_DIR/ginno-runtime 缺失"
fi

# ---- 6. 记旧值 → symlink 原子切 → state.json=pending ---------------------
# 遗言预告（docs/lastwords-design.md §1）：切 symlink 壳会重启 sidecar，
# 杀进程前请旧进程把进行中 turn 写成快照落盘（重启后新进程扫描恢复）。
# 容错：sidecar 不在/超时即跳过——SIGTERM 兜底（lifespan finally）仍在。
if curl -sf --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  LW_JSON="$(curl -s -m 8 -X POST "http://127.0.0.1:$PORT/api/devswap/lastwords/prepare" -H 'Content-Type: application/json' -d "{\"fingerprint_old\":\"$FINGERPRINT\"}" 2>/dev/null || true)"
  log "lastwords prepare: ${LW_JSON:-<no response>}"
fi
# state.sha 存完整 fingerprint（含 -dirty）：壳的 finish_dev_swap 与
# /api/health 的 build.fingerprint 严格相等比较。
report switch running "symlink → dev-override/$NEW_DIR"
OLD="$(basename "$(readlink "$LINK" 2>/dev/null || echo '')" 2>/dev/null || true)"
# symlink 原子切：mv(1) 在目标是「指向目录的符号链接」时会跟着链接把源
# 挪进目标目录（BSD/macOS 语义——2026-11-04 实锤：旧 bundle 目录里躺着
# 历次 run 的 .tmp-link 残骸，主链接从未被脚本更新过）。改用 rename(2)
# 语义的 os.replace 原子替换，与壳侧 flip_link（std::fs::rename）同款；
# tmp 名也用壳侧同名的点前缀，避免残骸再入目录列表。
TMP_LINK="$OVERRIDE_DIR/.ginno-runtime.tmp-link"
rm -f "$TMP_LINK"
ln -sfn "$NEW_DIR" "$TMP_LINK" 2>/dev/null || ln -sf "$NEW_DIR" "$TMP_LINK"
python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$TMP_LINK" "$LINK"
# 切完即验：链接确实指到新目录，否则后面所有验证都在验错的 bundle。
[ "$(readlink "$LINK" 2>/dev/null)" = "$NEW_DIR" ] || die_stage "symlink 切换未生效（仍指向 $(readlink "$LINK" 2>/dev/null || echo none)）"

# 切换点已过：取消通道关闭（API 侧对 state=pending 拒绝；脚本侧摘 TERM
# trap 防误杀——pending 之后杀脚本会留下未 finish 的状态机）。
trap - TERM INT

# ── public 完整性自检+自愈（同上快照；丢失 5 秒内恢复）─────────────────
PUBLIC_NOW="$(find "$ROOT/apps/web/public" -type f 2>/dev/null | sort | xargs md5 -q 2>/dev/null | shasum | cut -d' ' -f1)"
if [ "$PUBLIC_NOW" != "$PUBLIC_SNAP" ]; then
  log "⚠️⚠️ 检测到 public 资产在热切换窗口内丢失/变化——git restore 自愈中"
  git -C "$ROOT" checkout -- apps/web/public 2>/dev/null || git -C "$ROOT" restore apps/web/public 2>/dev/null || true
  PUBLIC_FIX="$(find "$ROOT/apps/web/public" -type f 2>/dev/null | sort | xargs md5 -q 2>/dev/null | shasum | cut -d' ' -f1)"
  if [ "$PUBLIC_FIX" = "$PUBLIC_SNAP" ]; then
    log "✅ public 已自愈（git restore）——事故被拦截，构建继续"
  else
    log "⚠️ public 自愈后指纹仍不一致（可能含未跟踪新文件）——继续切换，请人工核对 apps/web/public"
  fi
fi

# 新 bundle 的 built_at（build-info.json）：壳的指纹验证除 fingerprint 外
# 加验它——同一棵脏工作树连续构建 fingerprint 相同，只比指纹会把「ladder
# 落到 factory/旧 bundle」验成假阳性（2026-11-04 实锤，shell.log 三条
# stale 后跟 verified）。
BUILT_AT="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("built_at") or "")' "$DIST/_internal/build-info.json" 2>/dev/null || true)"

python3 - "$OVERRIDE_DIR/state.json" "$NEW_DIR" "$OLD" "$FINGERPRINT" "$BUILT_AT" <<'PY'
import json, os, sys
path, new, old, sha, built_at = sys.argv[1:6]
state = {
    "state": "pending",
    "new": new,
    "old": old or "",
    "sha": sha,
    # 新 bundle 构建时刻（ISO-8601 Z）：finish_dev_swap 与 /api/health 的
    # build.built_at 严格比对，堵住同指纹假阳性。
    "built_at": built_at,
    "created": int(__import__("time").time()),
    "requested_by": os.environ.get("DEV_SWAP_REQUESTED_BY", "cli"),
    # 发起会话（/dev-swap 命令路径由 registry 注入 env；make dev-swap 为空）：
    # 重启后新进程的 finish 终态上报 + 前端结果落块都以此定位会话。
    "session_id": os.environ.get("DEV_SWAP_SESSION_ID", ""),
}
# G1 无头授权（channel-devswap-unattended-design.md §1.4）：channel 发起的
# run 带 confirm 标记 + chat_key；手动 make dev-swap 无此 env，字段缺省，
# 桌面确认弹窗路径零变化。
for _k, _env in (("unattended", "DEV_SWAP_UNATTENDED"),
                 ("chat_key", "DEV_SWAP_CHAT_KEY")):
    _v = os.environ.get(_env, "")
    if _v:
        state[_k] = _v
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(state, f, ensure_ascii=False, indent=2)
os.replace(tmp, path)
print(json.dumps(state, ensure_ascii=False))
PY

report switch ok "state=pending，等壳收尾"
report finish running "壳重启 sidecar + 指纹验证"
log "✅ symlink 已切到 ${NEW_DIR}，state=pending。"
log "下一步（自动）：前端收到 runtime.dev_swap_pending 事件后 invoke finish_dev_swap；"
log "手动等价：Debug 菜单 → 完成热切换（Finish Dev Swap）。"

# ---- 旁路自愈记账（2026-11-18 旅程走查 P1-1）--------------------------------
# 断链：SIGTERM/child-exit 旁路把 sidecar 拉到新 bundle 时，会绕过壳的
# run_finish（验指纹+写终态只活在 finish_dev_swap command 里）——state.json
# 悬置 pending、新进程 watch_swap_finish 白等 1800s、前端确认条常亮无人记账。
# 补一条**如实记账**通道：若 /api/health 指纹+built_at 已等于新 bundle
# （说明新 sidecar 确实在跑——SIGTERM 旁路或用户已确认），CLI 补写 verified；
# 老 bundle 还在跑则不碰——用户确认门（2026-11-05 决策）语义零变化。
ASIDE_POLL_S=3
ASIDE_BUDGET_S=90
log "旁路自愈记账：轮询 /api/health（最多 ${ASIDE_BUDGET_S}s），新 bundle 已在跑则补记 verified …"
ASIDE_RESULT="$(python3 - "$OVERRIDE_DIR/state.json" "$FINGERPRINT" "$BUILT_AT" "$ASIDE_POLL_S" "$ASIDE_BUDGET_S" "$PROGRESS_PORT" <<'PY'
import json, os, sys, time, urllib.request

path, want_sha, want_built, poll_s, budget_s, port = sys.argv[1:7]
deadline = time.monotonic() + float(budget_s)
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/health", timeout=3
        ) as r:
            b = json.load(r)["build"]
    except Exception:  # noqa: BLE001 — sidecar 重启窗口，继续等
        time.sleep(float(poll_s))
        continue
    if b.get("fingerprint") == want_sha and (
        not want_built or b.get("built_at") == want_built
    ):
        try:
            st = json.loads(open(path).read()) if os.path.exists(path) else {}
        except Exception:  # noqa: BLE001 — 写到一半：下一轮再试
            st = {}
        if st.get("state") == "pending":  # 用户确认路径已写终态则不碰
            st["state"] = "verified"
            st["finished_via"] = "cli-aside-bookkeeping"
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            print("VERIFIED_ASIDE")
        else:
            print("ALREADY_" + str(st.get("state", "?")).upper())
        sys.exit(0)
    time.sleep(float(poll_s))
print("NOT_YET")  # 老 bundle 仍在跑：用户确认门未走，如实不记账
PY
)"
case "$ASIDE_RESULT" in
  VERIFIED_ASIDE) log "旁路记账：新 bundle 已验证在跑，state=verified（watch_swap_finish 将上报 finish ok）。" ;;
  NOT_YET) log "旁路记账：新 bundle 尚未上线（老 sidecar 仍在跑）——等用户确认条/Debug 菜单走正常门。" ;;
  *) log "旁路记账：state 已是 ${ASIDE_RESULT#ALREADY_}（正常门已闭环），不重复记账。" ;;
esac
