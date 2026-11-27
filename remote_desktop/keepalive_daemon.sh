#!/bin/bash
# ==============================================================================
# 远程桌面 Web 服务保活守护脚本
# 特性：
# 1. 自动探测 Python 环境 (venv / Conda / 系统 python3)
# 2. HTTP 健康检查 + 精准 PID 识别，卡死自动重启，绝不误伤其他服务
# 3. flock 互斥，调度平台与 restart.sh 并发执行也只会拉起一个实例
# 4. 服务正常返回 0，拉起失败或端口被占返回 1，适合调度平台定时执行
# 5. 服务意外退出时自动拉起，状态日志输出到 stdout（由调度平台收集）
# ==============================================================================

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$PROJECT_DIR/app.pid"
LOG_FILE="$PROJECT_DIR/service.log"
PORT="${PORT:-5000}"

# 1. 动态探测 Python 执行环境
#    必须验证 Flask / pam 依赖，不能只判断解释器是否存在。
python_has_deps() {
    "$1" -c 'import flask, pam' >/dev/null 2>&1
}

pick_python() {
    local candidates=()
    local py
    if [ -n "${PYTHON_BIN:-}" ]; then
        candidates+=("$PYTHON_BIN")
    fi
    if [ -f "$PROJECT_DIR/venv/bin/python3" ]; then
        candidates+=("$PROJECT_DIR/venv/bin/python3")
    fi
    if [ -n "${CONDA_PREFIX:-}" ] && [ -f "$CONDA_PREFIX/bin/python3" ]; then
        candidates+=("$CONDA_PREFIX/bin/python3")
    fi
    if [ -f "$HOME/miniconda3/bin/python3" ]; then
        candidates+=("$HOME/miniconda3/bin/python3")
    fi
    if command -v python3 >/dev/null 2>&1; then
        candidates+=("$(command -v python3)")
    fi

    for py in "${candidates[@]}"; do
        if [ -x "$py" ] && python_has_deps "$py"; then
            PYTHON_BIN="$py"
            return 0
        fi
    done
    return 1
}

if ! pick_python; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [ERROR] 未找到已安装 Flask / python-pam 的 Python 环境" >> "$LOG_FILE"
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [ERROR] 请执行: $PROJECT_DIR/venv/bin/pip install -r $PROJECT_DIR/requirements.txt" >> "$LOG_FILE"
    exit 1
fi
case "$PYTHON_BIN" in
    "$HOME/miniconda3/bin/python3"|"$HOME"/miniconda3/envs/*/bin/python3)
        export PATH="$(dirname "$PYTHON_BIN"):$PATH" ;;
esac

export PYTHONUNBUFFERED=1

cd "$PROJECT_DIR" || exit 1

LOCK_FILE="$PROJECT_DIR/.keepalive.lock"
START_TIMEOUT="${START_TIMEOUT:-15}"   # 拉起后最多等待多少秒

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ----------------- [2. 互斥锁] -----------------
# 防止调度平台与 restart.sh 并发执行时拉起两个 app.py。
# 注意：拉起 app.py 时必须关闭 fd 9，否则子进程会一直持有锁。
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "[SKIP] 另一个保活/重启流程正在执行，本次跳过。"
    exit 0
fi

# ----------------- [3. 健康检查] -----------------
port_open() {
    nc -z 127.0.0.1 "$PORT" 2>/dev/null
}

# HTTP 探测：首页返回 2xx/3xx 视为健康；最多尝试 2 次，避免偶发慢响应误判
http_healthy() {
    local code i
    for i in 1 2; do
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:$PORT/" 2>/dev/null || true)
        case "$code" in
            2??|3??) return 0 ;;
        esac
        [ "$i" -lt 2 ] && sleep 2
    done
    return 1
}

# 本项目的 app.py 进程：app.pid + /proc 扫描（cwd 为本目录且命令行为 python app.py）
our_pids() {
    {
        if [ -f "$PID_FILE" ]; then
            cat "$PID_FILE" 2>/dev/null || true
        fi
        for proc in /proc/[0-9]*; do
            pid="${proc#/proc/}"
            cwd="$(readlink "$proc/cwd" 2>/dev/null || true)"
            [ "$cwd" = "$PROJECT_DIR" ] || continue
            cmd="$(tr '\0' ' ' < "$proc/cmdline" 2>/dev/null || true)"
            case "$cmd" in
                *python*" app.py"*|*python*"/app.py"*) echo "$pid" ;;
            esac
        done
    } | sort -u | while read -r pid; do
        [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && echo "$pid"
    done
}

if http_healthy; then
    log "[OK] Remote Desktop Web Service is running normally."
    exit 0
fi

# 端口在监听但 HTTP 不响应：本项目进程卡死则结束它；被其他程序占用则不动它，报错退出
if port_open; then
    mapfile -t PIDS < <(our_pids)
    if [ "${#PIDS[@]}" -eq 0 ]; then
        log "[ERROR] 端口 $PORT 被其他程序占用且 HTTP 无响应，未做任何处理。"
        exit 1
    fi
    log "[WARN] 服务无响应（PID: ${PIDS[*]}），正在结束卡死进程..."
    kill "${PIDS[@]}" 2>/dev/null || true
    for _ in 1 2 3 4 5; do
        port_open || break
        sleep 1
    done
    for pid in "${PIDS[@]}"; do
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    done
    sleep 1
fi

# ----------------- [4. 服务拉起逻辑] -----------------
log "[WARN] Service is down. Starting service on port $PORT..."
rm -f "$PID_FILE"

nohup "$PYTHON_BIN" app.py >> "$LOG_FILE" 2>&1 9>&- &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"

# 轮询等待服务就绪，最多 START_TIMEOUT 秒
for _ in $(seq 1 "$START_TIMEOUT"); do
    if ! kill -0 "$NEW_PID" 2>/dev/null; then
        break
    fi
    if port_open && curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/" 2>/dev/null; then
        log "[SUCCESS] Service successfully started with PID: $NEW_PID"
        exit 0
    fi
    sleep 1
done

rm -f "$PID_FILE"
log "[ERROR] Failed to start service. Check $LOG_FILE for details."
exit 1
