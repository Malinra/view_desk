#!/usr/bin/env python3
"""
Web-based Remote Desktop Gateway
==================================
流程：
  1. 用户访问 /  → 显示登录页
  2. POST /login → 验证 Linux 账号/密码（PAM 或 shadow 文件）
  3. 验证通过后：
       a. 为该用户启动 TigerVNC 会话（如果未运行）
       b. 为该 VNC 会话启动独立的 websockify 进程
       c. 返回 noVNC 页面（自动连接到 WebSocket，分辨率自适应客户端）
  4. GET /logout → 结束会话、停止 VNC + websockify
"""

import os
import sys
import shutil
import socket
import re
import signal
import subprocess
import tempfile
import threading
import time
import hashlib
import secrets
import json
import uuid
import atexit
import logging
from pathlib import Path
from flask import (
    Flask, request, session, redirect, url_for,
    render_template, jsonify, abort, send_from_directory
)
import pam   # python-pam; fallback: shadow-file check

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)   # 每次重启随机，可改为固定值

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ─────────────────────────── 配置 ───────────────────────────
NOVNC_PATH   = Path("/opt/novnc")          # noVNC 静态文件目录
VNC_BASE_PORT = 5900                        # VNC 基础端口 (display :10 -> 5910)
WS_BASE_PORT  = 26900                       # websockify 监听端口起始（避开默认的 6900）
MAX_USERS     = 10                          # 最多同时在线用户数
VNC_GEOMETRY  = "1920x1080"                 # 初始分辨率（noVNC 会按浏览器缩放）
VNC_DEPTH     = "24"
XSTARTUP      = Path(__file__).parent / "xstartup"
SESSION_TIMEOUT = 3600                      # 会话超时 1 小时
WEB_PORT      = int(os.environ.get("PORT", "5000"))

# 剪贴板桥：x0vncserver 本身不支持 RFB 剪贴板，由同机的 Tk 守护进程
# 直接读写 X11 CLIPBOARD，再通过 Flask API 与浏览器同步。
CLIPBOARD_BRIDGE = Path(__file__).parent / "clipboard_bridge.py"
CLIPBOARD_MAX_BYTES = 1_000_000
_clipboard_proc = None
_clipboard_env: dict = {}
_clipboard_state_path = None
_clipboard_request_path = None
_clipboard_log_fh = None
clipboard_lock = threading.RLock()
clipboard_write_lock = threading.Lock()   # 串行化“写入远程剪贴板”请求

# 运行中的会话 {username: {"vnc_display": int, "vnc_pid": int, "ws_port": int, "ws_proc": Popen}}
active_sessions: dict = {}
sessions_lock = threading.Lock()

# ─────────────────────────── 认证 ───────────────────────────
def authenticate(username: str, password: str) -> bool:
    """先尝试 PAM，失败则回退到 shadow 文件比对。"""
    # 安全：用户名只允许合法 Linux 用户名字符
    if not re.fullmatch(r"[a-z_][a-z0-9_\-]{0,31}", username):
        return False
    try:
        p = pam.pam()
        ok = p.authenticate(username, password, service="login")
        log.info("PAM auth for %s: %s", username, ok)
        return ok
    except Exception as e:
        log.warning("PAM auth failed (%s), trying fallback: %s", username, e)

    # Fallback：读取 /etc/shadow（需要 root 权限或 shadow 组）
    try:
        import spwd, crypt
        entry = spwd.getspnam(username)
        hashed = crypt.crypt(password, entry.sp_pwdp)
        return secrets.compare_digest(hashed, entry.sp_pwdp)
    except Exception as e2:
        log.error("Shadow fallback also failed: %s", e2)
        return False

# ─────────────────────────── 剪贴板桥 ───────────────────────────
def _clipboard_dir() -> Path:
    """所有剪贴板状态文件放在仅当前用户可访问的临时目录。"""
    path = Path(tempfile.gettempdir()) / f"viewdesk-clipboard-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path

def _clipboard_display_key(display: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]", "_", display) or "0"

def _close_clipboard_log():
    global _clipboard_log_fh
    if _clipboard_log_fh is not None:
        try:
            _clipboard_log_fh.close()
        except Exception:
            pass
        _clipboard_log_fh = None

def _pid_is_clipboard_bridge(pid: int, state_path: Path) -> bool:
    """确认 PID 确实是使用同一状态文件的剪贴板守护进程，避免误杀。"""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    cmdline = raw.replace(b"\0", b" ").decode("utf-8", "ignore")
    return "clipboard_bridge.py" in cmdline and str(state_path) in cmdline

def _stop_stale_clipboard_bridge(state_path: Path):
    """清理上次进程被强杀后遗留的剪贴板守护进程。"""
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return
    pid = state.get("pid") if isinstance(state, dict) else None
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    if not _pid_is_clipboard_bridge(pid, state_path):
        return

    log.warning("Stopping stale clipboard bridge pid=%s", pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError as e:
        log.warning("Cannot stop stale clipboard bridge %s: %s", pid, e)
        return

    for _ in range(30):
        if not Path(f"/proc/{pid}").exists():
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass

def _start_clipboard_bridge(display: str, xauthority: str = "") -> bool:
    """启动（或复用）X11 剪贴板守护进程。"""
    global _clipboard_proc, _clipboard_env, _clipboard_state_path
    global _clipboard_request_path, _clipboard_log_fh

    with clipboard_lock:
        if _clipboard_proc is not None and _clipboard_proc.poll() is None:
            return True

        base = _clipboard_dir()
        key = _clipboard_display_key(display)
        state_path = base / f"state-{key}.json"
        request_path = base / f"request-{key}.json"

        # 上一次服务被 SIGKILL 时守护进程可能残留，先清理，避免两个桥
        # 同时抢占 X11 CLIPBOARD 导致版本号与内容互相覆盖。
        _stop_stale_clipboard_bridge(state_path)

        # 不要让上一次守护进程遗留的请求被重放
        try:
            request_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

        env = os.environ.copy()
        env["DISPLAY"] = display
        if xauthority:
            env["XAUTHORITY"] = xauthority

        _close_clipboard_log()
        log_path = Path(__file__).parent / "clipboard_bridge.log"
        try:
            # 简单轮转，避免长期运行把日志写满磁盘
            if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
                log_path.replace(log_path.with_suffix(".log.1"))
        except OSError:
            pass
        try:
            _clipboard_log_fh = open(log_path, "ab", buffering=0)
        except OSError:
            _clipboard_log_fh = None

        cmd = [
            sys.executable, str(CLIPBOARD_BRIDGE),
            "--display", display,
            "--state", str(state_path),
            "--request", str(request_path),
        ]
        log.info("Starting X11 clipboard bridge: %s", " ".join(cmd))
        try:
            proc = subprocess.Popen(
                cmd, env=env,
                stdout=_clipboard_log_fh or subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
        except Exception as e:
            log.error("Failed to launch clipboard bridge: %s", e)
            return False

        _clipboard_proc = proc
        _clipboard_env = {"display": display, "xauthority": xauthority}
        _clipboard_state_path = state_path
        _clipboard_request_path = request_path

        # 等待“新”守护进程接管状态文件。注意不能只判断文件是否存在：
        # 上次运行留下的状态文件会一直存在，必须核对 pid。
        deadline = time.time() + 3.0
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(state, dict) and state.get("pid") == proc.pid:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.05)

        if ready:
            log.info("Clipboard bridge ready (pid=%s)", proc.pid)
            return True

        log.warning("Clipboard bridge did not become ready in time; restarting it")
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        _clipboard_proc = None
        return False

def _ensure_clipboard_bridge() -> bool:
    """桥进程意外退出时按需重启。"""
    with clipboard_lock:
        if _clipboard_proc is not None and _clipboard_proc.poll() is None:
            return True
        if not _clipboard_env:
            return False
        display = _clipboard_env.get("display", ":0")
        xauthority = _clipboard_env.get("xauthority", "")
    return _start_clipboard_bridge(display, xauthority)

def _read_clipboard_state() -> dict:
    path = _clipboard_state_path
    if not path:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _write_clipboard_request(req_id: str, text: str) -> bool:
    """原子写入剪贴板设置请求，供守护进程消费。"""
    path = _clipboard_request_path
    if not path:
        return False
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(
            json.dumps({"id": req_id, "text": text, "ts": time.time()},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log.error("Failed to write clipboard request: %s", e)
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass

def _stop_clipboard_bridge():
    global _clipboard_proc
    with clipboard_lock:
        proc = _clipboard_proc
        _clipboard_proc = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    _close_clipboard_log()

atexit.register(_stop_clipboard_bridge)

def _handle_shutdown(signum, _frame):
    """SIGTERM/SIGINT 时先回收剪贴板守护进程。"""
    log.info("Received signal %s, shutting down", signum)
    _stop_clipboard_bridge()
    raise SystemExit(0)

# ─────────────────────────── VNC 管理 ───────────────────────────
def _find_free_display() -> int:
    """找一个未被占用的 VNC display 编号（从 10 开始，避开系统已有桌面）。"""
    import socket
    used = {s["vnc_display"] for s in active_sessions.values()}
    for d in range(10, 100):
        if d not in used and not Path(f"/tmp/.X{d}-lock").exists():
            # 严格测试对应 TCP 端口是否被占用
            p = VNC_BASE_PORT + d
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(('127.0.0.1', p))
                sock.close()
                return d
            except OSError:
                sock.close()
                continue
    raise RuntimeError("No free VNC display available")

def _find_free_ws_port() -> int:
    """找一个未被占用的 websockify 端口（从 26900 开始）。"""
    import socket
    used = {s["ws_port"] for s in active_sessions.values()}
    for p in range(WS_BASE_PORT, WS_BASE_PORT + MAX_USERS):
        if p not in used:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(('0.0.0.0', p))
                sock.close()
                return p
            except OSError:
                sock.close()
                continue
    raise RuntimeError("No free websockify port available")

def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False

def _kill_vnc_on_port(port: int):
    """/usr/bin/x0vncserver 是会自行后台化的包装脚本，Popen 句柄拿不到真正的服务进程，
    这里按 -rfbport 精确匹配本用户的 x0vncserver 进程并结束。"""
    uid = os.getuid()
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != uid:
                continue
            args = (proc / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(b"x0vncserver" in a or b"X0tigervnc" in a for a in args[:2]) \
                and b"-rfbport" in args and str(port).encode() in args:
            try:
                os.kill(int(proc.name), signal.SIGTERM)
            except OSError:
                pass

def _detect_real_display(default_xauth: str = "") -> tuple:
    """探测当前真实物理桌面的 DISPLAY 与 XAUTHORITY。

    GDM 注销/重新登录后，真实桌面的显示号可能从 :0 变成 :1，不能写死 :0。
    做法：扫描当前用户的桌面会话进程（gnome-shell 等）读取其环境变量。
    可通过环境变量 REAL_DISPLAY 强制指定。
    """
    forced = os.environ.get("REAL_DISPLAY")
    if forced:
        return forced, default_xauth
    uid = os.getuid()
    preferred = ("gnome-shell", "gnome-session-b", "xfce4-session",
                 "plasmashell", "mate-session", "cinnamon-sessio")
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != uid:
                continue
            comm = (proc / "comm").read_text().strip()
            if comm not in preferred:
                continue
            env = dict(
                kv.split("=", 1) for kv in
                (proc / "environ").read_bytes().decode(errors="ignore").split("\0")
                if "=" in kv
            )
        except (OSError, ValueError):
            continue
        disp = env.get("DISPLAY", "")
        m = re.match(r"^:(\d+)", disp)
        if not m or not Path(f"/tmp/.X11-unix/X{m.group(1)}").exists():
            continue
        found.append((preferred.index(comm), disp, env.get("XAUTHORITY", "")))
    if found:
        found.sort()
        _, disp, xauth = found[0]
        if xauth and Path(xauth).exists():
            return disp, xauth
        return disp, default_xauth
    return ":0", default_xauth

def start_vnc_session(username: str) -> dict:
    """为 username 启动 TigerVNC + websockify，返回会话信息。"""
    # 已有会话但 x0vncserver / websockify 已退出（例如桌面注销重登），先清理再重建
    with sessions_lock:
        existing = active_sessions.get(username)
    if existing and (not _port_open(existing["vnc_port"])
                     or existing["ws_proc"].poll() is not None):
        log.warning("Stale session for %s detected (VNC/websockify exited), restarting", username)
        stop_vnc_session(username)

    with sessions_lock:
        if username in active_sessions:
            return active_sessions[username]

        display = _find_free_display()
        vnc_port = VNC_BASE_PORT + display
        ws_port  = _find_free_ws_port()

        # 写入无密码的 VNC passwd 文件（连接走 WebSocket，不暴露 VNC 端口到公网）
        vnc_passwd_dir  = Path(f"/tmp/vnc_{username}")
        vnc_passwd_dir.mkdir(mode=0o700, exist_ok=True)
        vnc_passwd_file = vnc_passwd_dir / "passwd"
        # 生成随机内部密码（8字节）
        internal_pass = secrets.token_hex(4)       # 8 hex chars
        subprocess.run(
            ["vncpasswd", "-f"],
            input=f"{internal_pass}\n{internal_pass}\n",
            stdout=open(vnc_passwd_file, "wb"),
            text=True, check=True
        )
        vnc_passwd_file.chmod(0o600)

        # 确保 xstartup 脚本存在（启动 XFCE/GNOME/xterm）
        _ensure_xstartup()

        # 启动 x0vncserver 直接镜像抓取真实屏幕（显示号动态探测）
        env = os.environ.copy()
        env["USER"] = username
        env["HOME"] = str(Path(f"/home/{username}"))

        # 寻找真实桌面的 Xauthority 凭据
        xauth_candidates = [
            "/run/user/1000/gdm/Xauthority",
            str(Path(f"/home/{username}/.Xauthority")),
            os.environ.get("XAUTHORITY", "")
        ]
        xauth_path = next((p for p in xauth_candidates if p and Path(p).exists()), "")
        real_display, xauth_path = _detect_real_display(xauth_path)
        env["DISPLAY"] = real_display
        if xauth_path:
            env["XAUTHORITY"] = xauth_path

        x0vnc_bin = shutil.which("x0vncserver") or "/usr/bin/x0vncserver"
        vnc_cmd = [
            x0vnc_bin,
            "-display", real_display,
            "-rfbport", str(vnc_port),
            "-rfbauth", str(vnc_passwd_file),
            "-localhost", "yes",   # 仅本机监听，安全
            "-SecurityTypes", "VncAuth"
        ]
        log.info("Starting x0vncserver (Real Display %s): %s", real_display, " ".join(vnc_cmd))
        proc = subprocess.Popen(vnc_cmd, env=env)

        # 等待端口就绪
        connected = False
        for _ in range(20):
            try:
                with socket.create_connection(("127.0.0.1", vnc_port), timeout=0.5):
                    connected = True
                    break
            except (socket.error, ConnectionRefusedError):
                time.sleep(0.5)

        if not connected:
            _kill_vnc_on_port(vnc_port)
            raise RuntimeError(f"VNC server on port {vnc_port} failed to start (display {real_display})")

        # 寻址 websockify 可执行程序
        websockify_bin = shutil.which("websockify")
        if not websockify_bin:
            for candidate in [
                str(Path(sys.executable).parent / "websockify"),
                str(Path.home() / "miniconda3/bin/websockify"),
                "/usr/local/bin/websockify",
                "/usr/bin/websockify"
            ]:
                if Path(candidate).exists():
                    websockify_bin = candidate
                    break

        if websockify_bin:
            ws_cmd = [
                websockify_bin, "--web", str(NOVNC_PATH),
                str(ws_port), f"127.0.0.1:{vnc_port}"
            ]
        else:
            # 保底使用当前 python 解释器的模块执行模式
            ws_cmd = [
                sys.executable, "-m", "websockify", "--web", str(NOVNC_PATH),
                str(ws_port), f"127.0.0.1:{vnc_port}"
            ]

        log.info("Starting websockify: %s", " ".join(ws_cmd))
        ws_proc = subprocess.Popen(ws_cmd)
        time.sleep(1)
        if ws_proc.poll() is not None:
            raise RuntimeError(f"websockify failed to start (port {ws_port} in use?)")

        info = {
            "vnc_display": display,
            "vnc_port":    vnc_port,
            "vnc_proc":    proc,
            "ws_port":     ws_port,
            "ws_proc":     ws_proc,
            "internal_pass": internal_pass,
            "real_display": real_display,
            "xauth_path":  xauth_path,
            "last_active": time.time(),
        }
        active_sessions[username] = info
        log.info("Session started for %s: display=:%d ws_port=%d", username, display, ws_port)

    # 剪贴板桥用于镜像真实桌面的 X11 剪贴板（x0vncserver 不支持 RFB 剪贴板）
    try:
        _start_clipboard_bridge(info.get("real_display", ":0"), info.get("xauth_path", ""))
    except Exception as e:
        log.warning("Clipboard bridge unavailable: %s", e)

    return info

def stop_vnc_session(username: str):
    """停止用户的 x0vncserver + websockify 会话。"""
    with sessions_lock:
        info = active_sessions.pop(username, None)
    if not info:
        return
    # 停 websockify
    try:
        info["ws_proc"].terminate()
        info["ws_proc"].wait(timeout=5)
    except Exception:
        pass
    # 停 x0vncserver（包装脚本已自行退出，需按端口结束真实服务进程）
    if "vnc_proc" in info:
        try:
            info["vnc_proc"].terminate()
            info["vnc_proc"].wait(timeout=5)
        except Exception:
            pass
    _kill_vnc_on_port(info["vnc_port"])
    log.info("Session stopped for %s", username)

def _ensure_xstartup():
    """如果 xstartup 不存在则创建一个默认的（优先 XFCE，回退 xterm）。"""
    if XSTARTUP.exists():
        return
    content = """\
#!/bin/sh
# xstartup for TigerVNC
unset SESSION_MANAGER
unset DBUS_SESSION_BUS_ADDRESS
export XKL_XMODMAP_DISABLE=1

# 尝试启动桌面环境（按优先级）
if command -v startxfce4 >/dev/null 2>&1; then
    exec startxfce4
elif command -v gnome-session >/dev/null 2>&1; then
    exec gnome-session
elif command -v startkde >/dev/null 2>&1; then
    exec startkde
else
    # 最终回退：只启动一个终端
    xterm &
    exec openbox-session 2>/dev/null || exec fluxbox 2>/dev/null || wait
fi
"""
    XSTARTUP.write_text(content)
    XSTARTUP.chmod(0o755)
    log.info("Created xstartup at %s", XSTARTUP)

# ─────────────────────────── 路由 ───────────────────────────
@app.route("/", methods=["GET"])
def index():
    if "username" in session:
        return redirect(url_for("desktop"))
    return render_template("login.html")

@app.route("/login", methods=["POST"])
def login():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if not username or not password:
        return render_template("login.html", error="请填写用户名和密码")

    if len(active_sessions) >= MAX_USERS and username not in active_sessions:
        return render_template("login.html", error="当前在线用户已满，请稍后再试")

    if not authenticate(username, password):
        log.warning("Failed login attempt for user: %s from %s", username, request.remote_addr)
        return render_template("login.html", error="用户名或密码错误")

    try:
        info = start_vnc_session(username)
    except Exception as e:
        log.error("Failed to start VNC session for %s: %s", username, e)
        return render_template("login.html", error=f"无法启动桌面会话：{e}")

    session["username"]  = username
    session["ws_port"]   = info["ws_port"]
    session["vnc_pass"]  = info["internal_pass"]
    session.permanent    = True
    app.permanent_session_lifetime = SESSION_TIMEOUT

    return redirect(url_for("desktop"))

@app.route("/desktop")
def desktop():
    if "username" not in session:
        return redirect(url_for("index"))
    username = session["username"]
    # 更新活跃时间
    with sessions_lock:
        if username in active_sessions:
            active_sessions[username]["last_active"] = time.time()
    return render_template("desktop.html",
                           username=username,
                           ws_port=session["ws_port"],
                           vnc_pass=session["vnc_pass"])

@app.route("/logout")
def logout():
    username = session.pop("username", None)
    session.clear()
    if username:
        stop_vnc_session(username)
    return redirect(url_for("index"))

@app.route("/novnc_ws/<path:filename>")
def novnc_static(filename):
    """服务 noVNC 静态文件（JS / CSS / HTML）。
    desktop.html 中引用的 /novnc_ws/core/rfb.js 由此路由提供。
    """
    return send_from_directory(str(NOVNC_PATH), filename)

@app.route("/api/clipboard", methods=["GET"])
def clipboard_get():
    """返回远程 X11 剪贴板的当前版本与文本（供前端轮询）。"""
    if "username" not in session:
        return jsonify({"error": "unauthorized"}), 401
    if not _ensure_clipboard_bridge():
        return jsonify({"error": "clipboard_bridge_unavailable"}), 503

    try:
        since = int(request.args.get("since", "-1"))
    except (TypeError, ValueError):
        since = -1

    # 长轮询：带 wait 参数时，在版本号变化前挂起最多 wait 秒。远程一复制，
    # 浏览器就能在几十毫秒内拿到新内容，而不是等下一轮定时轮询。
    try:
        wait = min(max(float(request.args.get("wait", "0")), 0.0), 25.0)
    except (TypeError, ValueError):
        wait = 0.0

    def _version_of(st: dict) -> int:
        try:
            return int(st.get("version", 0))
        except (TypeError, ValueError):
            return 0

    state = _read_clipboard_state()
    version = _version_of(state)
    if wait and version == since:
        deadline = time.time() + wait
        path = _clipboard_state_path
        last_sig = None
        while time.time() < deadline:
            time.sleep(0.03)
            try:
                st = path.stat()
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                sig = None
            if sig == last_sig:
                continue
            last_sig = sig
            state = _read_clipboard_state()
            version = _version_of(state)
            if version != since:
                break
            if _clipboard_proc is not None and _clipboard_proc.poll() is not None:
                break
    text = state.get("text", "")
    if not isinstance(text, str):
        text = ""

    payload = {"version": version, "changed": version != since}
    if payload["changed"]:
        payload["text"] = text
    return jsonify(payload)

@app.route("/api/clipboard", methods=["POST"])
def clipboard_set():
    """把浏览器剪贴板文本写入远程 X11 CLIPBOARD，并等待守护进程确认。"""
    if "username" not in session:
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    text = payload.get("text")
    if not isinstance(text, str):
        return jsonify({"error": "text_required"}), 400
    if len(text.encode("utf-8")) > CLIPBOARD_MAX_BYTES:
        return jsonify({"error": "text_too_large"}), 413
    if not _ensure_clipboard_bridge():
        return jsonify({"error": "clipboard_bridge_unavailable"}), 503

    # 请求文件只有一个槽位，多个浏览器同时写入会互相覆盖，因此串行处理。
    with clipboard_write_lock:
        req_id = uuid.uuid4().hex
        if not _write_clipboard_request(req_id, text):
            return jsonify({"error": "request_write_failed"}), 500

        # 等待守护进程真正把文本写入 X11，再返回给前端，确保随后发送的
        # Ctrl+V 一定能粘贴到最新内容。
        deadline = time.time() + 2.5
        while time.time() < deadline:
            state = _read_clipboard_state()
            if state.get("request_id") == req_id:
                try:
                    version = int(state.get("version", 0))
                except (TypeError, ValueError):
                    version = 0
                return jsonify({"ok": True, "version": version})
            if _clipboard_proc is not None and _clipboard_proc.poll() is not None:
                break
            time.sleep(0.01)

    log.warning("Clipboard request %s timed out", req_id)
    return jsonify({"error": "clipboard_timeout"}), 504

@app.route("/api/keepalive", methods=["POST"])
def keepalive():
    """前端每 60 秒调用一次，更新活跃时间。"""
    username = session.get("username")
    if username:
        with sessions_lock:
            if username in active_sessions:
                active_sessions[username]["last_active"] = time.time()
    return jsonify({"ok": True})

# ─────────────────────────── 超时清理 ───────────────────────────
def _cleanup_idle_sessions():
    """后台线程：每 5 分钟检查一次，清理超时会话。"""
    while True:
        time.sleep(300)
        now = time.time()
        expired = [u for u, s in active_sessions.items()
                   if now - s["last_active"] > SESSION_TIMEOUT]
        for u in expired:
            log.info("Cleaning up idle session for %s", u)
            stop_vnc_session(u)

threading.Thread(target=_cleanup_idle_sessions, daemon=True).start()

# ─────────────────────────── 入口 ───────────────────────────
if __name__ == "__main__":
    # systemd / restart.sh 使用 SIGTERM，确保子进程一起回收
    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _handle_shutdown)
        except (ValueError, OSError):
            pass

    # 仅监听内网；端口可通过 PORT 环境变量覆盖（默认 5000）
    app.run(host="0.0.0.0", port=WEB_PORT, debug=False, threaded=True)
