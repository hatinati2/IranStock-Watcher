"""Shared Telegram proxy parsing and isolated per-bot proxy bridges."""

from __future__ import annotations



import json

import os

import shutil

import socket

import subprocess

import threading

import time

import urllib.parse

import uuid

from pathlib import Path



def parse_vmess(raw):
    import base64
    payload = raw[len("vmess://"):].split("#", 1)[0].split("?", 1)[0]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode("utf-8"))
    except Exception as exc:
        raise ValueError("بدنه لینک VMess معتبر نیست.") from exc
    server = data.get("add") or data.get("address")
    port = int(data.get("port") or 0)
    user_id = data.get("id") or data.get("uuid")
    if not server or not port or not user_id:
        raise ValueError("لینک VMess باید add، port و id داشته باشد.")
    out = {
        "type": "vmess", "tag": "proxy-out", "server": server,
        "server_port": port, "uuid": user_id,
        "security": data.get("scy") or data.get("cipher") or "auto",
        "alter_id": int(data.get("aid") or data.get("alterId") or 0),
    }
    tls_mode = str(data.get("tls") or "").lower()
    if tls_mode in {"tls", "true", "1"}:
        tls = {"enabled": True, "server_name": data.get("sni") or data.get("host") or server}
        if data.get("alpn"):
            tls["alpn"] = [x.strip() for x in str(data["alpn"]).split(",") if x.strip()]
        out["tls"] = tls
    net = str(data.get("net") or "tcp").lower()
    path = data.get("path") or ""
    host = data.get("host") or ""
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net == "grpc":
        out["transport"] = {"type": "grpc", "service_name": path.lstrip("/")}
    elif net in {"httpupgrade", "http-upgrade"}:
        out["transport"] = {"type": "httpupgrade", "path": path}
    elif net not in {"tcp", "raw", ""}:
        raise ValueError("نوع انتقال VMess پشتیبانی نمی‌شود.")
    return out


def parse_trojan(raw):
    parsed = urllib.parse.urlsplit(raw)
    server, port = parsed.hostname, parsed.port
    password = urllib.parse.unquote(parsed.username or "")
    if not server or not port or not password:
        raise ValueError("لینک Trojan باید رمز، سرور و پورت داشته باشد.")
    q = urllib.parse.parse_qs(parsed.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or q.get("peer") or [server])[0]}
    alpn = (q.get("alpn") or [""])[0]
    if alpn:
        tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
    out = {"type": "trojan", "tag": "proxy-out", "server": server, "server_port": port, "password": password, "tls": tls}
    net = (q.get("type") or q.get("network") or ["tcp"])[0].lower()
    path = (q.get("path") or [""])[0]
    host = (q.get("host") or [""])[0]
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net == "grpc":
        out["transport"] = {"type": "grpc", "service_name": (q.get("serviceName") or [path.lstrip("/")])[0]}
    elif net not in {"tcp", "raw", ""}:
        raise ValueError("نوع انتقال Trojan پشتیبانی نمی‌شود.")
    return out


def parse_shadowsocks(raw):
    import base64
    payload = raw[len("ss://"):].split("#", 1)[0].split("?", 1)[0]
    if "@" not in payload:
        payload += "=" * (-len(payload) % 4)
        try:
            payload = base64.urlsafe_b64decode(payload.encode()).decode("utf-8")
        except Exception as exc:
            raise ValueError("بخش رمزگذاری‌شده لینک Shadowsocks معتبر نیست.") from exc
    parsed = urllib.parse.urlsplit("ss://" + payload)
    server, port = parsed.hostname, parsed.port
    username = urllib.parse.unquote(parsed.username or "")
    password_part = urllib.parse.unquote(parsed.password or "")
    # SIP002 links encode method:password as base64 in the username.
    if ":" not in username:
        try:
            decoded = base64.urlsafe_b64decode((username + "=" * (-len(username) % 4)).encode()).decode("utf-8")
            if ":" in decoded:
                username = decoded
        except Exception:
            pass
    if ":" in username:
        method, password = username.split(":", 1)
    else:
        method, password = username, password_part
    if not server or not port or not method or not password:
        raise ValueError("لینک Shadowsocks باید method:password@server:port داشته باشد.")
    return {
        "type": "shadowsocks", "tag": "proxy-out", "server": server,
        "server_port": port, "method": method, "password": password,
    }

def parse_tuic(raw):
    parsed = urllib.parse.urlsplit(raw)
    server, port = parsed.hostname, parsed.port
    uuid = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    if not server or not port or not uuid or not password:
        raise ValueError("لینک TUIC باید UUID، رمز، سرور و پورت داشته باشد.")
    q = urllib.parse.parse_qs(parsed.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or [server])[0], "alpn": (q.get("alpn") or ["h3"])[0].split(",")}
    insecure = (q.get("allowInsecure") or q.get("insecure") or [""])[0]
    if insecure in {"1", "true", "yes"}:
        tls["insecure"] = True
    return {
        "type": "tuic", "tag": "proxy-out", "server": server, "server_port": port,
        "uuid": uuid, "password": password,
        "congestion_control": (q.get("congestion_control") or ["bbr"])[0],
        "udp_relay_mode": (q.get("udp_relay_mode") or ["native"])[0],
        "tls": tls,
    }


def parse_telegram_proxy(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return {"kind": "direct"}
    if raw.startswith(("t.me/proxy", "https://t.me/proxy", "http://t.me/proxy", "tg://proxy")):
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        q = urllib.parse.parse_qs(parsed.query)
        secret = (q.get("secret") or [""])[0].lower()
        server = (q.get("server") or [""])[0]
        port = int((q.get("port") or ["0"])[0])
        if not server or not port or not secret:
            raise ValueError("لینک MTProxy باید شامل server، port و secret باشد.")
        return {"kind": "mtproto", "server": server, "port": port, "secret": secret}
    if raw.startswith(("t.me/socks", "https://t.me/socks", "tg://socks")):
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        q = urllib.parse.parse_qs(parsed.query)
        server = (q.get("server") or [""])[0]
        port = int((q.get("port") or ["0"])[0])
        user = (q.get("user") or [""])[0]
        password = (q.get("pass") or [""])[0]
        auth = (urllib.parse.quote(user, safe="") + ":" + urllib.parse.quote(password, safe="") + "@") if user or password else ""
        return {"kind": "http", "url": f"socks5h://{auth}{server}:{port}"}
    p = urllib.parse.urlsplit(raw)
    scheme = p.scheme.lower()
    if scheme in {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}:
        if not p.hostname or not p.port:
            raise ValueError("آدرس پراکسی باید شامل سرور و پورت باشد.")
        return {"kind": "http", "url": raw}
    if scheme == "vless":
        vless_query = urllib.parse.parse_qs(p.query, keep_blank_values=True)
        vless_transport = (vless_query.get("type") or vless_query.get("network") or ["tcp"])[0].lower()
        if vless_transport in {"xhttp", "splithttp"}:
            return {
                "kind": "xray",
                "protocol": "VLESS XHTTP",
                "outbound": parse_vless_xhttp(raw),
            }
    parsers = {
        "vless": ("VLESS", parse_vless),
        "vmess": ("VMess", parse_vmess),
        "trojan": ("Trojan", parse_trojan),
        "ss": ("Shadowsocks", parse_shadowsocks),
        "tuic": ("TUIC", parse_tuic),
        "hysteria2": ("Hysteria2", parse_hy2),
        "hy2": ("Hysteria2", parse_hy2),
    }
    if scheme in parsers:
        label, parser = parsers[scheme]
        return {"kind": "singbox", "protocol": label, "outbound": parser(raw)}
    raise ValueError("پروکسی پشتیبانی نمی‌شود. HTTP/SOCKS5، MTProxy یا لینک‌های VLESS، VMess، Trojan، Shadowsocks، TUIC و Hysteria2 را وارد کن.")


def parse_vless_xhttp(raw):
    """Build an official Xray-core VLESS outbound for XHTTP/SplitHTTP links."""
    p = urllib.parse.urlsplit(raw)
    server, port, user_id = p.hostname, p.port, urllib.parse.unquote(p.username or "")
    if not server or not port or not user_id:
        raise ValueError("لینک VLESS XHTTP ناقص است؛ UUID، سرور یا پورت وجود ندارد.")

    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    security = (q.get("security") or ["none"])[0].lower()
    if security not in {"none", "tls", "reality"}:
        raise ValueError(f"نوع امنیت VLESS با نام «{security}» پشتیبانی نمی‌شود.")

    def first(*names, default=""):
        for name in names:
            values = q.get(name)
            if values:
                return values[0]
        return default

    user = {
        "id": user_id,
        "encryption": first("encryption", default="none") or "none",
    }
    flow = first("flow")
    if flow:
        user["flow"] = flow

    stream = {"network": "xhttp", "security": security}
    xhttp = {}
    host = first("host")
    path = first("path")
    mode = first("mode")
    if host:
        xhttp["host"] = host
    if path:
        xhttp["path"] = path
    if mode:
        mode = mode.lower()
        if mode not in {"auto", "packet-up", "stream-up", "stream-one"}:
            raise ValueError("حالت XHTTP نامعتبر است؛ مقادیر مجاز: auto، packet-up، stream-up، stream-one.")
        xhttp["mode"] = mode

    extra_raw = first("extra")
    if extra_raw:
        try:
            extra = json.loads(extra_raw)
        except json.JSONDecodeError:
            # Some subscription generators apply one additional URL-encoding layer.
            try:
                extra = json.loads(urllib.parse.unquote(extra_raw))
            except json.JSONDecodeError as exc:
                raise ValueError("پارامتر extra در لینک XHTTP باید یک شیء JSON معتبر باشد.") from exc
        if not isinstance(extra, dict):
            raise ValueError("پارامتر extra در لینک XHTTP باید یک شیء JSON باشد.")
        xhttp["extra"] = extra

    stream["xhttpSettings"] = xhttp

    sni = first("sni", "serverName", default=server) or server
    fingerprint = first("fp", "fingerprint")
    alpn = [item.strip() for item in first("alpn").split(",") if item.strip()]

    if security == "tls":
        tls_settings = {"serverName": sni}
        if fingerprint:
            tls_settings["fingerprint"] = fingerprint
        if alpn:
            tls_settings["alpn"] = alpn
        ech = first("ech")
        if ech:
            tls_settings["echConfigList"] = ech
        verify_name = first("vcn")
        if verify_name:
            tls_settings["verifyPeerCertByName"] = verify_name
        stream["tlsSettings"] = tls_settings
    elif security == "reality":
        public_key = first("pbk", "publicKey")
        if not public_key:
            raise ValueError("VLESS Reality به پارامتر pbk نیاز دارد.")
        reality = {
            "serverName": sni,
            "password": public_key,
        }
        if fingerprint:
            reality["fingerprint"] = fingerprint
        short_id = first("sid", "shortId")
        if short_id:
            reality["shortId"] = short_id
        spider_x = first("spx")
        if spider_x:
            reality["spiderX"] = spider_x
        pq_verify = first("pqv")
        if pq_verify:
            reality["mldsa65Verify"] = pq_verify
        stream["realitySettings"] = reality

    return {
        "tag": "proxy-out",
        "protocol": "vless",
        "settings": {
            "vnext": [{
                "address": server,
                "port": port,
                "users": [user],
            }]
        },
        "streamSettings": stream,
    }


def parse_vless(raw):
    p = urllib.parse.urlsplit(raw)
    server, port, uid = p.hostname, p.port, urllib.parse.unquote(p.username or "")
    if not server or not port or not uid:
        raise ValueError("لینک VLESS ناقص است.")
    q = urllib.parse.parse_qs(p.query)
    security = (q.get("security") or ["none"])[0].lower()
    out = {"type": "vless", "tag": "proxy-out", "server": server, "server_port": port, "uuid": uid}
    flow = (q.get("flow") or [""])[0]
    if flow:
        out["flow"] = flow
    if security in {"tls", "reality"}:
        tls = {"enabled": True, "server_name": (q.get("sni") or q.get("serverName") or [server])[0]}
        fp = (q.get("fp") or q.get("fingerprint") or [""])[0]
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        if security == "reality":
            pbk = (q.get("pbk") or q.get("publicKey") or [""])[0]
            if not pbk:
                raise ValueError("VLESS Reality به پارامتر pbk نیاز دارد.")
            reality = {"enabled": True, "public_key": pbk}
            sid = (q.get("sid") or q.get("shortId") or [""])[0]
            if sid:
                reality["short_id"] = sid
            tls["reality"] = reality
        out["tls"] = tls
    net = (q.get("type") or q.get("network") or ["tcp"])[0].lower()
    path = (q.get("path") or [""])[0]
    host = (q.get("host") or q.get("authority") or [""])[0]
    if net in {"ws", "websocket"}:
        transport = {"type": "ws"}
        if path:
            transport["path"] = path
        if host:
            transport["headers"] = {"Host": host}
        out["transport"] = transport
    elif net in {"grpc", "gun"}:
        out["transport"] = {"type": "grpc", "service_name": (q.get("serviceName") or [path.lstrip("/")])[0]}
    elif net in {"httpupgrade", "http-upgrade"}:
        transport = {"type": "httpupgrade", "path": path}
        if host:
            transport["host"] = host
        out["transport"] = transport
    elif net in {"http", "h2"}:
        transport = {"type": "http"}
        if path:
            transport["path"] = path
        if host:
            transport["host"] = [part.strip() for part in host.split(",") if part.strip()]
        out["transport"] = transport
    elif net == "quic":
        out["transport"] = {"type": "quic"}
    elif net in {"tcp", "raw", ""}:
        pass
    else:
        raise ValueError(
            f"نوع انتقال VLESS با نام «{net}» در پارسر فعلی پشتیبانی نمی‌شود. "
            "نوع‌های TCP، WS، gRPC، HTTP، HTTPUpgrade و QUIC پشتیبانی می‌شوند؛ "
            "XHTTP/SplitHTTP با نسخه رسمی sing-box نصب‌شده قابل اجرا نیست."
        )
    return out


def parse_hy2(raw):
    p = urllib.parse.urlsplit(raw)
    server, port = p.hostname, p.port
    password = urllib.parse.unquote(p.username or p.password or "")
    if not server or not port or not password:
        raise ValueError("لینک Hysteria2 باید سرور، پورت و رمز داشته باشد.")
    q = urllib.parse.parse_qs(p.query)
    tls = {"enabled": True, "server_name": (q.get("sni") or [server])[0], "alpn": (q.get("alpn") or ["h3"])[0].split(",")}
    insecure = (q.get("insecure") or q.get("allowInsecure") or [""])[0]
    if insecure in {"1", "true", "yes"}:
        tls["insecure"] = True
    out = {"type": "hysteria2", "tag": "proxy-out", "server": server, "server_port": port, "password": password, "tls": tls}
    obfs = (q.get("obfs") or [""])[0]
    obfs_password = (q.get("obfs-password") or q.get("obfs_password") or [""])[0]
    if obfs:
        if not obfs_password:
            raise ValueError("Hysteria2 obfs-password ندارد.")
        out["obfs"] = {"type": obfs, "password": obfs_password}
    return out



class TelegramProxyError(RuntimeError):
    """Safe proxy startup error; credentials are never included."""


class TelegramProxyManager:
    """Process-local proxy bridge used only by one Telegram bot process."""

    def __init__(self, raw: str, *, data_dir: str | Path | None = None):
        self.raw = str(raw or "").strip()
        self.data_dir = Path(data_dir or os.environ.get(
            "DATA_DIR", "/opt/iranstock-watcher/data"
        )) / "user-bot-proxy"
        self._process = None
        self._config_path = None
        self._log_path = None
        self._proxy_url = None
        self._started = False
        self._lock = threading.RLock()
        self._instance_id = uuid.uuid4().hex[:12]

    def _runtime_paths(self, kind: str):
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
        stem = "user-bot-{}-{}-{}".format(kind, os.getpid(), self._instance_id)
        self._config_path = self.data_dir / (stem + ".json")
        self._log_path = self.data_dir / (stem + ".log")

    def _write_config(self, config: dict):
        self._config_path.write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        os.chmod(self._config_path, 0o600)

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _launch(self, command: list[str], port: int):
        try:
            fd = os.open(
                self._log_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "ab") as log:
                os.chmod(self._log_path, 0o600)
                self._process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                )
        except OSError as exc:
            raise TelegramProxyError("اجرای موتور پراکسی ناموفق بود.") from exc

        deadline = time.time() + 12
        while time.time() < deadline:
            if self._process.poll() is not None:
                raise TelegramProxyError("موتور پراکسی پیش از آماده‌شدن متوقف شد.")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    return
            except OSError:
                time.sleep(0.2)
        raise TelegramProxyError("پراکسی محلی در زمان مجاز آماده نشد.")

    def _start_singbox(self, outbound: dict) -> str:
        executable = os.environ.get("SING_BOX_PATH") or shutil.which("sing-box")
        if not executable:
            raise TelegramProxyError("sing-box نصب نیست؛ ابتدا موتور sing-box را نصب کن.")
        self._runtime_paths("singbox")
        port = self._free_port()
        config = {
            "log": {"level": "warn", "timestamp": True},
            "inbounds": [{
                "type": "socks", "tag": "local-in",
                "listen": "127.0.0.1", "listen_port": port,
            }],
            "outbounds": [
                outbound,
                {"type": "direct", "tag": "direct"},
            ],
            "route": {"final": "proxy-out"},
        }
        self._write_config(config)
        try:
            check = subprocess.run(
                [executable, "check", "-c", str(self._config_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise TelegramProxyError("بررسی پیکربندی sing-box ناموفق بود.") from exc
        if check.returncode:
            raise TelegramProxyError("sing-box پیکربندی پراکسی مشترک را نپذیرفت.")
        self._launch([executable, "run", "-c", str(self._config_path)], port)
        return "socks5h://127.0.0.1:{}".format(port)

    def _start_xray(self, outbound: dict) -> str:
        executable = os.environ.get("XRAY_PATH") or shutil.which("xray")
        if not executable:
            raise TelegramProxyError("برای VLESS XHTTP نصب Xray-core لازم است.")
        self._runtime_paths("xray")
        port = self._free_port()
        config = {
            "log": {"loglevel": "warning"},
            "inbounds": [{
                "listen": "127.0.0.1", "port": port, "protocol": "socks",
                "settings": {"auth": "noauth", "udp": False, "ip": "127.0.0.1"},
            }],
            "outbounds": [
                outbound,
                {"tag": "direct", "protocol": "freedom"},
            ],
        }
        self._write_config(config)
        try:
            check = subprocess.run(
                [executable, "run", "-test", "-config", str(self._config_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise TelegramProxyError("بررسی پیکربندی Xray ناموفق بود.") from exc
        if check.returncode:
            raise TelegramProxyError("Xray پیکربندی VLESS XHTTP را نپذیرفت.")
        self._launch([executable, "run", "-config", str(self._config_path)], port)
        return "socks5h://127.0.0.1:{}".format(port)

    def start(self) -> str | None:
        with self._lock:
            if self._started:
                return self._proxy_url
            try:
                parsed = parse_telegram_proxy(self.raw)
                kind = parsed["kind"]
                if kind == "direct":
                    self._proxy_url = None
                elif kind == "http":
                    self._proxy_url = parsed["url"]
                elif kind == "singbox":
                    self._proxy_url = self._start_singbox(parsed["outbound"])
                elif kind == "xray":
                    self._proxy_url = self._start_xray(parsed["outbound"])
                elif kind == "mtproto":
                    raise TelegramProxyError(
                        "MTProxy مستقیم برای HTTP Bot API قابل استفاده نیست؛ "
                        "یک پراکسی HTTP/SOCKS5 یا VLESS را در تنظیمات تلگرام پنل انتخاب کن."
                    )
                else:
                    raise TelegramProxyError("روش اتصال پراکسی مشترک پشتیبانی نمی‌شود.")
                self._started = True
                return self._proxy_url
            except TelegramProxyError:
                self.close()
                raise
            except Exception as exc:
                self.close()
                raise TelegramProxyError("پیکربندی پراکسی تلگرام معتبر یا قابل اجرا نیست.") from exc

    def close(self):
        with self._lock:
            if self._process and self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=3)
            self._process = None
            if self._config_path:
                self._config_path.unlink(missing_ok=True)
            self._proxy_url = None
            self._started = False

