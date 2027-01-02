#!/usr/bin/env python3
"""Project-local macOS ARM64 service lifecycle and reversible Docker cutover."""
import argparse
import asyncio
import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import pathlib
import platform
import plistlib
import re
import resource
import shutil
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime" / "macos-native"
BIN = RUNTIME / "bin"
DATA = ROOT / "data"
JOURNAL = RUNTIME / "cutover.json"
# Stable for the same local directory even if callers spell "Code"/"code"
# differently on a case-insensitive volume.
_ROOT_STAT=ROOT.stat()
LABEL = "local.proxyconsole.native." + hashlib.sha256(f"{_ROOT_STAT.st_dev}:{_ROOT_STAT.st_ino}".encode()).hexdigest()[:12]
DOMAIN = f"gui/{os.getuid()}"
SERVICE = f"{DOMAIN}/{LABEL}"
PLIST = pathlib.Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
SWITCH_LABEL=LABEL+".cutover"
SWITCH_SERVICE=f"{DOMAIN}/{SWITCH_LABEL}"
SWITCH_PLIST=RUNTIME/"cutover-agent.plist"
SWITCH_LOG=RUNTIME/"cutover.log"
PYTHON = pathlib.Path(sys.executable).resolve()
PORTS = {"proxy": 1080, "forced": 1081, "web": 8080}
CHECK_URL = "https://www.gstatic.com/generate_204"
SB_VER = "1.14.4"
HY_VER = "1.3.5"
SB_ASSET = f"sing-box-{SB_VER}-darwin-arm64.tar.gz"
SB_URL = f"https://github.com/SagerNet/sing-box/releases/download/v{SB_VER}/{SB_ASSET}"
HY_URL = f"https://github.com/HyNetworks/hysteria/releases/download/v{HY_VER}/hysteria-darwin-arm64"
# Published by the official assets page and Hysteria hashes.txt respectively.
SB_ARCHIVE_SHA = "0d8c7f5ed5d587b0f1a5e9772a708ec3bfa4ac4c9329604b01d8d9c2ba406838"
HY_SHA = "ccb705e4171eaf243c163a32d408080f4d4df7293670a8ed1ddce34002057e0c"
PROVENANCE = BIN / "verified.json"


class NativeError(RuntimeError):
    pass


def run(args, timeout=15, check=True, **kwargs):
    try:
        p = subprocess.run([str(a) for a in args], timeout=timeout, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NativeError(f"{pathlib.Path(str(args[0])).name} 无法完成：{type(exc).__name__}") from exc
    if check and p.returncode:
        # Avoid leaking config secrets or proxy credentials from diagnostics.
        raise NativeError(f"{pathlib.Path(str(args[0])).name} 返回错误 {p.returncode}")
    return p


def private_dir(path):
    if not path.resolve().is_relative_to(ROOT.resolve()):
        raise NativeError("运行目录不得离开项目")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise NativeError("运行目录不是本用户的独立目录")
    path.chmod(0o700)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".native-", delete=False) as f:
        tmp = pathlib.Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def write_json(path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, indent=2).encode())


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NativeError(f"无法读取 {path.name}") from exc


@contextlib.contextmanager
def operation():
    private_dir(RUNTIME)
    with (RUNTIME / "operation.lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise NativeError("另一原生服务操作正在执行") from exc
        yield


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def verified_asset(path, url, expected):
    if path.is_file() and sha(path) == expected:
        return
    tmp = path.with_suffix(path.suffix + ".download")
    tmp.unlink(missing_ok=True)
    args = ["/usr/bin/curl", "--fail", "--location", "--silent", "--show-error",
            "--noproxy", "*", "--proto", "=https", "--proto-redir", "=https",
            "--connect-timeout", "10", "--max-time", "200", "--output", str(tmp), url]
    env=dict(os.environ)
    for key in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy",
                "NODE_USE_ENV_PROXY","NO_PROXY","no_proxy"):
        env.pop(key,None)
    try:
        run(args, timeout=205,env=env)
        if sha(tmp) != expected:
            raise NativeError("官方资产 SHA256 不一致；拒绝执行")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def ensure_binaries(required_hysteria=False):
    if not PROVENANCE.exists():
        raise NativeError("请先执行 ./native-macos.sh prepare")
    manifest = read_json(PROVENANCE)
    if required_hysteria and "hysteria" not in manifest:
        raise NativeError("配置含 Hysteria v1，必须先准备其官方 macOS 客户端")
    versions=[("sing-box",SB_VER)]+([("hysteria",HY_VER)] if "hysteria" in manifest else [])
    for name, version in versions:
        p = BIN / name
        entry = manifest.get(name, {})
        if (not p.is_file() or p.is_symlink() or p.stat().st_uid != os.getuid()
                or not os.access(p, os.X_OK) or entry.get("version") != version
                or entry.get("sha256") != sha(p)):
            raise NativeError(f"{name} 原生运行文件未通过本地完整性核对；重新 prepare")
    if manifest.get("sing-box", {}).get("archive_sha256") != SB_ARCHIVE_SHA or ("hysteria" in manifest and manifest["hysteria"].get("sha256") != HY_SHA):
        raise NativeError("原生发行版记录不匹配；重新 prepare")


def find_local_asset(source,name,expected):
    """Recognize original and browser duplicate basenames, never partials."""
    source=pathlib.Path(source).expanduser().resolve()
    suffix=".tar.gz" if name.endswith(".tar.gz") else ""
    stem=name[:-len(suffix)] if suffix else name
    paths=[source/name,*sorted(source.glob(stem+" (*)"+suffix))]
    for candidate in paths:
        if candidate.is_file() and not candidate.is_symlink() and sha(candidate)==expected:
            return candidate
    return None


def import_local_assets(from_dir, downloads, required=True, include_hysteria=True):
    """Use only exact original bytes; never execute an unverified download."""
    found = []
    assets=[(SB_ASSET,downloads/"sing-box.tar.gz",SB_ARCHIVE_SHA)]
    if include_hysteria:
        assets.append(("hysteria-darwin-arm64",downloads/"hysteria",HY_SHA))
    for name, dest, expected in assets:
        if dest.is_file() and sha(dest)==expected:
            continue
        candidate=find_local_asset(from_dir,name,expected)
        if candidate is None:
            if required:
                raise NativeError(f"指定下载目录没有 SHA256 正确的原始文件 {name}")
            continue
        found.append((candidate,dest,expected))
    for candidate,dest,expected in found:
        tmp=dest.with_suffix(dest.suffix+".local-copy")
        try:
            shutil.copyfile(candidate,tmp)
            if sha(tmp)!=expected:
                raise NativeError("复制过程中内容变化；拒绝安装")
            tmp.chmod(0o600)
            os.replace(tmp,dest)
        finally:
            tmp.unlink(missing_ok=True)
    return len(found)


def prepare(from_dir=None, sing_box_only=False):
    if sing_box_only and any(o.get("type")=="hysteria" for o in project_config()["outbounds"]):
        raise NativeError("现有配置含 Hysteria v1；不可省略其官方原生文件")
    private_dir(BIN)
    downloads = RUNTIME / "downloads"
    private_dir(downloads)
    sb_archive = downloads / "sing-box.tar.gz"
    hy_asset = downloads / "hysteria"
    if from_dir is not None:
        import_local_assets(from_dir,downloads,include_hysteria=not sing_box_only)
    else:
        import_local_assets(RUNTIME/"incoming",downloads,required=False)
        import_local_assets(pathlib.Path.home()/"Downloads",downloads,required=False)
    verified_asset(sb_archive, SB_URL, SB_ARCHIVE_SHA)
    have_hysteria = (not sing_box_only or (hy_asset.is_file() and sha(hy_asset)==HY_SHA))
    if have_hysteria:
        verified_asset(hy_asset, HY_URL, HY_SHA)
    # Never extract arbitrary paths/symlinks from the archive. Copy only the
    # exact executable and license from the already authenticated tarball.
    with tempfile.TemporaryDirectory(prefix="verify-", dir=RUNTIME) as work:
        work = pathlib.Path(work)
        sb = work / "sing-box"
        hy = work / "hysteria"
        with tarfile.open(sb_archive, "r:gz") as tar:
            expected = f"sing-box-{SB_VER}-darwin-arm64/sing-box"
            member = tar.getmember(expected)
            if not member.isfile():
                raise NativeError("sing-box 官方归档结构异常")
            with tar.extractfile(member) as src, sb.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        clients=[(sb,SB_VER)]
        if have_hysteria:
            shutil.copyfile(hy_asset, hy)
            clients.append((hy,HY_VER))
        for path, version in clients:
            path.chmod(0o700)
            machine = run(["/usr/bin/file", "-b", path]).stdout
            if "Mach-O" not in machine or "arm64" not in machine:
                raise NativeError("官方文件不是 macOS ARM64")
            reported = run([path, "version"], timeout=10)
            if version not in reported.stdout+reported.stderr:
                raise NativeError("客户端自报版本与固定发行版不一致")
        for path,_ in clients:
            os.replace(path, BIN / path.name)
        # The repository includes both licenses; Linux binaries remain separate.
        manifest={"sing-box": {"version": SB_VER, "archive_sha256": SB_ARCHIVE_SHA, "sha256": sha(BIN/"sing-box"), "source": SB_URL}}
        if have_hysteria:
            manifest["hysteria"]={"version":HY_VER,"sha256":HY_SHA,"source":HY_URL}
        elif (BIN/"hysteria").is_file() and sha(BIN/"hysteria")==HY_SHA:
            manifest["hysteria"]={"version":HY_VER,"sha256":HY_SHA,"source":HY_URL}
        write_json(PROVENANCE,manifest)
    ensure_binaries()
    print(f"已核验 Mac ARM64 sing-box {SB_VER}；"+(f"Hysteria {HY_VER} 已准备" if "hysteria" in manifest else "Hysteria v1 未安装（当前无此类节点）")+"；未启动或切换服务。")


def same_file(a,b):
    try:
        return os.path.samefile(a,b)
    except (OSError,TypeError,ValueError):
        return False


def system_ca_fallback():
    """python.org's macOS Python may ship an unpopulated OpenSSL trust store.

    Use Apple's installed root-owned system PEM when that store is empty.
    Never disable certificate-chain/hostname checks or install new roots.
    """
    if ssl.create_default_context().cert_store_stats().get("x509_ca",0)>0:
        return None
    bundled=pathlib.Path("/etc/ssl/cert.pem")
    try:
        st=bundled.stat()
        if st.st_uid!=0 or st.st_mode&0o022:
            raise NativeError("系统 CA 文件归属或权限异常")
        ctx=ssl.create_default_context(cafile=str(bundled))
        if ctx.cert_store_stats().get("x509_ca",0)<=0:
            raise NativeError("系统 CA 证书库为空")
    except OSError as exc:
        raise NativeError("本机 Python 没有可用的受信任 CA 证书库") from exc
    return str(bundled)


def tls_context():
    fallback=system_ca_fallback()
    return ssl.create_default_context(cafile=fallback) if fallback else ssl.create_default_context()


def project_config(data=DATA):
    cfg = read_json(data / "config.json")
    if not isinstance(cfg.get("outbounds"), list) or not isinstance(cfg.get("rules"), list):
        raise NativeError("配置格式不完整；不启动空配置")
    return cfg


def config_ports(cfg, forced=PORTS["forced"]):
    try:
        ports = {"web": int(cfg["web_listen"].rsplit(":",1)[1]),
                 "proxy": int(cfg["proxy_listen"].rsplit(":",1)[1]), "forced": int(forced)}
        if len(set(ports.values())) != 3 or any(not 1 <= p <= 65535 for p in ports.values()):
            raise ValueError()
        return ports
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
        raise NativeError("三处监听端口不合法或重复") from exc


def check_exact_ports(cfg):
    if config_ports(cfg) != PORTS:
        raise NativeError("当前配置与原 Docker 1080/1081/8080 发布端口不一致；拒绝自动切换")


@contextlib.contextmanager
def reserve_ports(ports):
    sockets = {}
    try:
        for key, port in ports.items():
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sockets[key] = sock
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(128)
            sock.setblocking(False)
        yield sockets
    except OSError as exc:
        raise NativeError(f"无法独占三处本地监听端口（{type(exc).__name__}），未启动第二实例") from exc
    finally:
        for sock in sockets.values():
            sock.close()


def ports_free():
    with reserve_ports(PORTS):
        return True


def raise_open_file_limit():
    # Each forwarded connection needs two sockets, in addition to concurrent probes.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError) as exc:
            print(f"[原生服务] 无法提高文件描述符上限，沿用 {soft}：{exc}", file=sys.stderr)
        else:
            print(f"[原生服务] 文件描述符软上限 {soft} → {target}")


def serve(data=DATA, forced=PORTS["forced"], *, idle_ttl=None):
    """The only code path that writes data, after claiming all three sockets."""
    raise_open_file_limit()
    data = pathlib.Path(data).resolve()
    cfg = project_config(data)
    ensure_binaries(any(o.get("type")=="hysteria" for o in cfg["outbounds"]))
    ports = config_ports(cfg, forced)
    if same_file(data,DATA):
        check_exact_ports(cfg)
    with reserve_ports(ports) as sockets:
        os.environ.update(DATA_DIR=str(data), PROXY_BIND_HOST="127.0.0.1",
                          FORCE_PROXY_LISTEN=f"127.0.0.1:{ports['forced']}",
                          SINGBOX_BIN=str(BIN/"sing-box"), HYSTERIA_BIN=str(BIN/"hysteria"),
                          HOST_ALIAS="", PYTHONUNBUFFERED="1", TZ="Asia/Shanghai")
        # macOS may inherit proxy environment from the launching shell; no
        # global changes, only remove them from this local service process.
        for key in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy",
                    "NODE_USE_ENV_PROXY","NO_PROXY","no_proxy"):
            os.environ.pop(key,None)
        if idle_ttl is not None:
            os.environ["PROXY_MANAGED_IDLE_TTL"]=str(idle_ttl)
        ca=system_ca_fallback()
        if ca:
            os.environ["SSL_CERT_FILE"]=ca  # only this service, never global
        if hasattr(time,"tzset"):
            time.tzset()
        import main
        asyncio.run(main.main(prebound_sockets=sockets))


def admin_status(cfg, port=PORTS["web"]):
    user, pw = cfg.get("web_username") or "", cfg.get("web_password") or ""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/status")
    req.add_header("Authorization", "Basic "+base64.b64encode(f"{user}:{pw}".encode()).decode())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=3) as resp:
        result = json.load(resp)
    if not result.get("running") or not isinstance(result.get("managed_clients"),dict):
        raise NativeError("管理接口未确认新版服务运行")
    return result


def https_proxy_probe(port, url=CHECK_URL):
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None,443):
        raise NativeError("探测地址必须是无身份信息的 HTTPS 443")
    conn=http.client.HTTPSConnection("127.0.0.1",port,timeout=12,context=tls_context())
    conn.set_tunnel(u.hostname,443)
    try:
        path=(u.path or "/")+("?" + u.query if u.query else "")
        conn.request("GET", path, headers={"Connection":"close","User-Agent":"ProxyConsole native check"})
        res=conn.getresponse()
        res.read(512)
        if not 200 <= res.status < 300:
            raise NativeError(f"真实 HTTPS 代理检查返回 HTTP {res.status}")
        return res.status
    finally:
        conn.close()


def socks_greeting(port):
    with socket.create_connection(("127.0.0.1",port),timeout=3) as sock:
        sock.sendall(b"\x05\x01\x00")
        reply = b""
        while len(reply)<2:
            chunk=sock.recv(2-len(reply))
            if not chunk:
                break
            reply+=chunk
        if reply!=b"\x05\x00":
            raise NativeError("本地 SOCKS5 协商失败")


def launch_pid():
    text = run(["/bin/launchctl", "print", SERVICE], check=False).stdout
    match = re.search(r"(?m)^\s*pid = (\d+)\s*$",text)
    return int(match.group(1)) if match else None


def loaded():
    return run(["/bin/launchctl","print",SERVICE],check=False).returncode == 0


def program_args():
    return [str(PYTHON),"-u","-B",str(ROOT/"native_macos.py"),"_serve"]


def own_plist():
    if PLIST.is_symlink():
        raise NativeError("LaunchAgent 文件是符号链接；拒绝操作")
    if not PLIST.exists():
        return False
    try:
        p=plistlib.loads(PLIST.read_bytes())
    except (OSError,ValueError,plistlib.InvalidFileException) as exc:
        raise NativeError("LaunchAgent 文件无法验证归属") from exc
    args=p.get("ProgramArguments") or []
    if (p.get("Label")!=LABEL or len(args)!=5 or args[1:3]!=["-u","-B"]
            or args[-1]!="_serve" or not same_file(args[-2],ROOT/"native_macos.py")
            or not same_file(p.get("WorkingDirectory"),ROOT)):
        raise NativeError("LaunchAgent 同名但不属于本项目；拒绝操作")
    return True


def verify_listeners(pid):
    # Exact PID from our launchd label, not process-name search.
    p=run(["/usr/sbin/lsof","-nP","-a","-p",str(pid),"-iTCP","-sTCP:LISTEN","-Fn"],check=False)
    rows={line[1:] for line in p.stdout.splitlines() if line.startswith("n")}
    expected={f"127.0.0.1:{x}" for x in PORTS.values()}
    return rows==expected


def loaded_job_owned():
    """Validate launchd's loaded job as well as the plist on disk."""
    if not own_plist():return False
    job=run(["/bin/launchctl","print",SERVICE],check=False)
    if job.returncode:return False
    lines=job.stdout.splitlines()
    path=next((l.strip().split(" = ",1)[1] for l in lines if l.strip().startswith("path = ")),None)
    cwd=next((l.strip().split(" = ",1)[1] for l in lines if l.strip().startswith("working directory = ")),None)
    try:
        i=next(i for i,line in enumerate(lines) if line.strip()=="arguments = {")
        j=next(j for j in range(i+1,len(lines)) if lines[j].strip()=="}")
        args=[line.strip() for line in lines[i+1:j]]
    except StopIteration:
        return False
    return (same_file(path,PLIST) and same_file(cwd,ROOT) and len(args)==5
            and args[1:3]==["-u","-B"] and same_file(args[3],ROOT/"native_macos.py") and args[4]=="_serve")


def write_agent():
    own_plist()
    log = RUNTIME / "native.log"
    if log.is_symlink():
        raise NativeError("运行日志路径是符号链接")
    log.touch(mode=0o600,exist_ok=True)
    log.chmod(0o600)
    # Only rotate while no native process is active.
    if log.stat().st_size>8*1024*1024:
        os.replace(log,RUNTIME/"native.previous.log")
        log.touch(mode=0o600)
    config={"Label":LABEL, "ProgramArguments":program_args(),"WorkingDirectory":str(ROOT),
            "RunAtLoad":True,"KeepAlive":True,"ThrottleInterval":30,
            "ExitTimeOut":30,"StandardOutPath":str(log),"StandardErrorPath":str(log),
            "Umask":0o077}
    atomic(PLIST,plistlib.dumps(config))


def wait_ready(cfg, native=False, timeout=25):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            pid=launch_pid() if native else None
            if native and (not pid or not verify_listeners(pid)):
                raise NativeError("等待项目独占三个回环监听")
            result=admin_status(cfg)
            for key in ("proxy","forced"):
                socks_greeting(PORTS[key])
            return result
        except (OSError,ValueError,NativeError,urllib.error.URLError):
            time.sleep(.4)
    raise NativeError("服务未在时限内完成三端口就绪和管理接口校验")


def start_native(check_url=None):
    cfg=project_config()
    ensure_binaries(any(o.get("type")=="hysteria" for o in cfg["outbounds"]))
    check_exact_ports(cfg)
    if loaded():
        if not loaded_job_owned():
            raise NativeError("已加载的同名 LaunchAgent 无法核验归属")
        wait_ready(cfg,native=True)
        print("原生服务已就绪，无需重复启动。")
        return
    # If a local Docker Desktop engine is available, do not create a second
    # writer even if someone changed that container's published ports.
    reject_running_docker()
    ports_free()
    write_agent()
    try:
        run(["/bin/launchctl","bootstrap",DOMAIN,PLIST],timeout=10)
        wait_ready(cfg,native=True)
        if check_url:
            https_proxy_probe(PORTS["forced"],check_url)
    except BaseException:
        stop_native()
        raise
    print("Mac 原生服务已启动；三端口仅监听127.0.0.1。")


def process_identity(pid):
    if not pid:
        return ""
    return run(["/bin/ps","-p",str(pid),"-o","lstart=","-o","comm="],check=False).stdout.strip()


def stop_native():
    owned=own_plist()
    pid=launch_pid()
    initial=process_identity(pid)
    if loaded():
        if not owned or not loaded_job_owned():
            raise NativeError("磁盘配置与已加载任务的归属无法验证；不停止")
        run(["/bin/launchctl","bootout",SERVICE],timeout=36)
    deadline=time.monotonic()+36
    while time.monotonic()<deadline:
        if not loaded() and (not initial or process_identity(pid)!=initial):
            break
        time.sleep(.4)
    else:
        raise NativeError("原生进程退场未确认；不启动旧 Docker")
    if owned:
        PLIST.unlink(missing_ok=True)
    print("原生任务已停止并取消登录自启动。")


def listener_pids(port):
    """Inspect only listening sockets on this project's three port numbers."""
    p=run(["/usr/sbin/lsof","-nP",f"-iTCP:{int(port)}","-sTCP:LISTEN","-Fp"],check=False)
    return {int(m.group(1)) for m in re.finditer(r"(?m)^p(\d+)$",p.stdout)}


def listener_map(ports=None):
    return {key:listener_pids(port) for key,port in (ports or PORTS).items()}


def python_entry(command,cwd):
    """Return explicit local entry point; never authorize an arbitrary -c job."""
    try:
        args=shlex.split(command)
    except ValueError:
        return None
    if not args or not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:w)?",pathlib.Path(args[0]).name.lower()):
        return None
    i=1
    while i<len(args):
        arg=args[i]
        if arg=="-m":
            return "main.py" if i+1==len(args)-1 and args[i+1]=="main" and same_file(cwd,ROOT) else None
        if arg=="-c":return None
        if arg=="--":
            i+=1;break
        if arg in ("-X","-W"):
            i+=2;continue
        if re.fullmatch(r"-[uBIESsOdqv]+",arg) or arg.startswith(("-X","-W")):
            i+=1;continue
        if arg.startswith("-"):return None
        break
    if i>=len(args):return None
    path=pathlib.Path(args[i])
    if not path.is_absolute():path=pathlib.Path(cwd)/path
    tail=args[i+1:]
    if same_file(path,ROOT/"main.py") and not tail:
        return "main.py"
    if same_file(path,ROOT/"native_macos.py") and tail==["_serve"]:
        return "native_macos.py _serve"
    return None


def manual_identity(pid):
    """OS ownership, executable, start identity, working directory and argv.

    Do not inspect process environments (which may hold credentials).
    """
    identity=process_identity(pid)
    if not identity:return None
    uid=run(["/bin/ps","-p",str(pid),"-o","uid="],check=False).stdout.strip()
    comm=run(["/bin/ps","-p",str(pid),"-o","comm="],check=False).stdout.strip()
    if (uid!=str(os.getuid()) or not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:w)?",pathlib.Path(comm).name.lower())):
        return None
    p=run(["/usr/sbin/lsof","-nP","-a","-p",str(pid),"-d","cwd","-Fn"],check=False)
    cwds=[line[1:] for line in p.stdout.splitlines() if line.startswith("n")]
    if len(cwds)!=1 or not same_file(cwds[0],ROOT):
        return None
    cmd=run(["/bin/ps","-p",str(pid),"-o","command="],check=False).stdout.strip()
    entry=python_entry(cmd,cwds[0])
    if not entry or process_identity(pid)!=identity:
        return None
    return (pid,identity,entry)


def manual_service(cfg=None,ports=None):
    """Confirm a manually launched project by *both* proxy and admin sockets.

    Return None only when all three local port reservations are possible.
    Unknown processes, mixed ownership or a failed authenticated status
    check are blockers, never targets for killing.
    """
    ports=ports or PORTS
    owners=listener_map(ports)
    if not any(owners.values()):
        with reserve_ports(ports):
            return None
    shared=owners["proxy"] & owners["web"]
    if len(shared)!=1:
        raise NativeError("本机端口存在其他/不完整的监听；无法证实为本项目，不停止任何未知进程")
    pid=next(iter(shared))
    if owners["proxy"]!={pid} or owners["web"]!={pid}:
        raise NativeError("代理与管理端口归属不唯一；不停止未知进程")
    evidence=manual_identity(pid)
    if evidence is None:
        raise NativeError(f"监听本机代理和管理端口的 PID {pid} 未通过本项目目录/启动命令/UID核验，不停止")
    try:
        result=admin_status(cfg or project_config(),ports["web"])
        reported=config_ports(result,ports["forced"])
        if reported!=ports:
            raise NativeError("管理接口公布的端口与当前项目不一致")
    except (OSError,ValueError,NativeError,urllib.error.URLError) as exc:
        raise NativeError(f"PID {pid} 的本机管理接口未能证实项目归属；不停止") from exc
    # Revalidate after the potentially slow API check to prevent a reused PID.
    after=listener_map(ports)
    if (manual_identity(pid)!=evidence or after["proxy"]!={pid} or after["web"]!={pid}):
        raise NativeError("检测期间进程或监听已改变；不停止")
    return {"pid":pid,"identity":evidence,"status":result,"other_forced":sorted(after["forced"]-{pid})}


def process_gone(pid,identity):
    # An exited child can remain a zombie until its parent reaps it; it no
    # longer holds listeners or executes.
    if process_identity(pid)!=identity:return True
    state=run(["/bin/ps","-p",str(pid),"-o","stat="],check=False).stdout.strip()
    return not state or state.startswith("Z")


def stop_manual(cfg=None,ports=None,timeout=35):
    ports=ports or PORTS
    found=manual_service(cfg,ports)
    if found is None:return False
    pid,identity,entry=found["identity"]
    # Immediate final proof before signal. Never enumerate name-based kills.
    if manual_identity(pid)!=found["identity"]:
        raise NativeError("进程身份已改变；不停止")
    last=listener_map(ports)
    if last["proxy"]!={pid} or last["web"]!={pid} or process_identity(pid)!=identity:
        raise NativeError("端口归属或进程启动时间已改变；不停止")
    try:
        os.kill(pid,signal.SIGTERM)
    except ProcessLookupError:
        if not process_gone(pid,identity):
            raise NativeError("进程退出尚未确认")
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        current=listener_map(ports)
        if process_gone(pid,identity) and all(pid not in v for v in current.values()):
            print(f"已优雅停止本项目手动实例 PID {pid}（{entry}）。")
            if any(current.values()):
                print("其他进程仍占用端口，保持不动。")
            return True
        time.sleep(.25)
    raise NativeError(f"PID {pid} 已收到停止请求，但尚未确认退出；不强杀，不启动第二实例")


def start_service():
    if loaded():
        start_native()
        return
    reject_running_docker()
    found=manual_service()
    if found:
        print(f"本项目手动实例 PID {found['pid']} 已运行，不重复启动；如需切换为登录自动启动，请本机执行 ./restart.sh。")
        return
    start_native()


def stop_service():
    stopped=False
    if loaded() or own_plist():
        stop_native()
        stopped=True
    # Also support a prior manual instance with no PID file or launchd job.
    if stop_manual():
        stopped=True
    if not stopped:
        print("本项目原生服务未运行；未停止其他进程。")


def restart_service():
    stop_service()
    # If an unrelated listener remains, start_service/ports_free refuse
    # duplicate or ambiguous service ownership instead of killing anything.
    start_service()


def docker_vm_active():
    # Do not wake a quit/sleeping Docker Desktop merely to inspect status.
    rows=run(["/bin/ps","-axo","comm="],check=False).stdout.splitlines()
    return any("/Applications/Docker.app/" in row and
               any(x in row for x in ("com.docker.virtualization","com.docker.hyperkit","com.docker.qemu","com.docker.krun"))
               for row in rows)


def docker_command(*args, timeout=15, check=True):
    # Explicitly require a local Unix endpoint before any docker action.
    # Prevent inherited remote Docker contexts or DOCKER_HOST surprises.
    env=dict(os.environ)
    for k in ("DOCKER_HOST","DOCKER_CONTEXT","DOCKER_TLS_VERIFY","DOCKER_CERT_PATH"):
        env.pop(k,None)
    context=run(["docker","context","show"],env=env,timeout=6).stdout.strip()
    if not context:
        raise NativeError("未找到本机 Docker context")
    info=run(["docker","context","inspect",context],env=env,timeout=6)
    endpoint=json.loads(info.stdout)[0]["Endpoints"]["docker"]["Host"]
    if not endpoint.startswith("unix://"):
        raise NativeError("当前 Docker context 并非本机 Unix socket；拒绝切换")
    return run(["docker","--context",context,*args],env=env,timeout=timeout,check=check)


def reject_running_docker():
    # On a machine whose Docker VM is shut down, docker ps fails; that is
    # normal for standalone native mode, and reservation still proves ports.
    if not shutil.which("docker") or not docker_vm_active():
        return
    try:
        p=docker_command("container","inspect","proxy-console",timeout=5,check=False)
    except NativeError:
        return
    if p.returncode==0:
        rows=json.loads(p.stdout)
        if len(rows)==1 and rows[0].get("State",{}).get("Running"):
            raise NativeError("同名 Docker 容器正在运行；必须通过 cutover 交接")


def docker_inspect(target="proxy-console"):
    p=docker_command("container","inspect",target,timeout=8)
    rows=json.loads(p.stdout)
    if len(rows)!=1:
        raise NativeError("Docker 容器身份不唯一")
    obj=rows[0]
    labels=obj.get("Config",{}).get("Labels") or {}
    project=labels.get("com.docker.compose.project.working_dir","")
    mounts=[m for m in obj.get("Mounts",[]) if m.get("Destination")=="/data"]
    expected={f"{port}/tcp":[{"HostIp":"127.0.0.1","HostPort":str(port)}] for port in PORTS.values()}
    bindings=obj.get("HostConfig",{}).get("PortBindings")
    if (obj.get("Name")!="/proxy-console" or labels.get("com.docker.compose.service")!="proxy"
            or not project or not same_file(project,ROOT)
            or len(mounts)!=1 or mounts[0].get("Type")!="bind"
            or not same_file(mounts[0].get("Source",""),DATA)
            or bindings!=expected):
        raise NativeError("Docker 不是本项目的既有回环容器/数据挂载；拒绝停止或启动")
    return obj


def stable_container(journal):
    ob=docker_inspect(journal["id"])
    if ob.get("Id")!=journal["id"] or ob.get("Image")!=journal["image"]:
        raise NativeError("原 Docker 容器已被替换；拒绝自动回滚")
    return ob


def restore_docker(journal):
    old=stable_container(journal) # Verify before stopping native.
    if loaded() or own_plist():
        stop_native()
    if not old.get("State",{}).get("Running"):
        ports_free()
        docker_command("start",journal["id"],timeout=40)
    cfg=project_config()
    wait_ready(cfg,native=False,timeout=40)
    https_proxy_probe(PORTS["forced"],journal.get("check_url",CHECK_URL))
    write_json(JOURNAL,{**journal,"state":"rolled_back"})
    print("原 Docker 容器已恢复，原数据、三端口和真实代理探测均通过。")


def cutover(check_url):
    cfg=project_config()
    ensure_binaries(any(o.get("type")=="hysteria" for o in cfg["outbounds"]))
    check_exact_ports(cfg)
    if loaded() or own_plist():
        raise NativeError("原生任务已存在；请先检查 status 或 rollback")
    old=docker_inspect()
    state=old.get("State",{})
    if not state.get("Running") or state.get("Health",{}).get("Status")!="healthy":
        raise NativeError("旧 Docker 服务未处于健康运行状态；自动切换已取消")
    wait_ready(cfg,native=False)
    https_proxy_probe(PORTS["forced"],check_url)
    journal={"id":old["Id"],"image":old["Image"],"check_url":check_url,
             "state":"switching","at":time.time()}
    write_json(JOURNAL,journal)
    try:
        print("旧代理将短时中断；若新服务未就绪，本进程自动恢复旧容器。",flush=True)
        docker_command("stop","--time","30",journal["id"],timeout=55)
        if stable_container(journal).get("State",{}).get("Running"):
            raise NativeError("旧容器退出未确认")
        start_native(check_url)
        write_json(JOURNAL,{**journal,"state":"native"})
    except BaseException:
        print("切换失败，正在尝试精确恢复原 Docker 容器。",flush=True)
        try:
            restore_docker(journal)
        except BaseException as exc:
            raise NativeError("自动恢复尚未完成；请在本机执行 ./native-macos.sh rollback") from exc
        raise NativeError("切换未完成，原 Docker 已恢复")
    print("原生切换成功；保留原 Docker 容器和同一 data 目录。")
    print("确认无其他容器后，可自行退出 Docker Desktop 来释放整台虚拟机内存。")


def status():
    if loaded():
        if not loaded_job_owned():
            raise NativeError("同名 LaunchAgent 非本项目或实际加载参数不符")
        result=wait_ready(project_config(),native=True,timeout=5)
        p=launch_pid()
        print(f"原生服务运行中 PID {p}；下一次登录自动启动。")
        managed=result["managed_clients"]
        print(f"实际代理节点 {managed.get('rule_proxy_nodes')}；活跃连接 {result.get('connections')}；已启动客户端 {sum(int(managed[k]['running']) for k in ('singbox','hysteria'))}")
    else:
        try:
            found=manual_service()
        except NativeError as exc:
            print("端口归属未确认："+str(exc))
            found=None
        if found:
            result=found["status"]
            print(f"本项目手动实例运行中 PID {found['pid']}（非登录自启动）。")
            print(f"活跃连接 {result.get('connections')}；可使用 ./stop.sh 优雅停止，或 ./restart.sh 转为原生登录自启动。")
        else:
            print("本项目未确认原生实例运行。")
        if own_plist():
            print("原生 LaunchAgent 文件尚在磁盘；可使用 stop 清除。")
        if docker_vm_active():
            try:
                old=docker_inspect()
                print("Docker 回退容器："+("运行中" if old["State"]["Running"] else "已停止"))
            except NativeError:
                print("Docker 当前不可核验。")
        else:
            print("Docker VM 未运行；不唤醒 Docker 查询。")
    if JOURNAL.exists():
        print("上次切换状态："+str(read_json(JOURNAL).get("state")))


def switch_state():
    p=run(["/bin/launchctl","print",SWITCH_SERVICE],check=False)
    if p.returncode:
        return {"loaded":False,"running":False,"exit_status":None}
    text=p.stdout
    pid=re.search(r"(?m)^\s*pid = (\d+)\s*$",text)
    status=re.search(r"(?m)^\s*last exit code = (-?\d+)",text)
    return {"loaded":True,"running":bool(pid),"exit_status":int(status.group(1)) if status else None}


def own_switch_plist():
    if SWITCH_PLIST.is_symlink():
        raise NativeError("切换任务文件是符号链接；拒绝操作")
    if not SWITCH_PLIST.exists():
        return False
    try:
        p=plistlib.loads(SWITCH_PLIST.read_bytes())
    except (OSError,ValueError,plistlib.InvalidFileException) as exc:
        raise NativeError("无法核验切换任务归属") from exc
    args=p.get("ProgramArguments") or []
    if (p.get("Label")!=SWITCH_LABEL or len(args)!=7 or args[1:3]!=["-u","-B"]
            or not same_file(args[3],ROOT/"native_macos.py") or args[4:6]!=["cutover","--check-url"]
            or not same_file(p.get("WorkingDirectory"),ROOT)):
        raise NativeError("切换任务非本项目；拒绝操作")
    return True


def queue_cutover(check_url):
    """Run the exact cutover transaction in a one-shot user launchd service.

    Launchd owns the job independently of this CLI/remote session, so losing
    the old 1080 connection cannot kill the transaction or its rollback.
    No persistent login plist is created for this one-shot controller.
    """
    with operation():
        cfg=project_config()
        ensure_binaries(any(o.get("type")=="hysteria" for o in cfg["outbounds"]))
        check_exact_ports(cfg)
        if loaded() or own_plist():
            raise NativeError("原生任务已存在；请先检查 status 或 rollback")
        old=docker_inspect()
        if not old.get("State",{}).get("Running") or old.get("State",{}).get("Health",{}).get("Status")!="healthy":
            raise NativeError("旧容器未健康运行；不排队")
        prev=switch_state()
        if prev["loaded"]:
            if not own_switch_plist() or prev["running"]:
                raise NativeError("已有切换事务正在执行或无法验证归属")
            run(["/bin/launchctl","bootout",SWITCH_SERVICE],timeout=15)
        elif SWITCH_PLIST.exists():
            own_switch_plist()
        if SWITCH_LOG.is_symlink():
            raise NativeError("切换日志路径是符号链接")
        if SWITCH_LOG.exists():
            os.replace(SWITCH_LOG,RUNTIME/"cutover.previous.log")
        SWITCH_LOG.touch(mode=0o600)
        SWITCH_LOG.chmod(0o600)
        plan={"Label":SWITCH_LABEL,"ProgramArguments":[str(PYTHON),"-u","-B",str(ROOT/"native_macos.py"),"cutover","--check-url",check_url],
              "WorkingDirectory":str(ROOT),"RunAtLoad":True,"KeepAlive":False,
              "ExitTimeOut":120,"StandardOutPath":str(SWITCH_LOG),"StandardErrorPath":str(SWITCH_LOG),"Umask":0o077}
        atomic(SWITCH_PLIST,plistlib.dumps(plan))
    # Release the operation lock before launchd starts the child transaction.
    # The child executes cutover() and takes the same lock itself.
    run(["/bin/launchctl","bootstrap",DOMAIN,SWITCH_PLIST],timeout=12)
    print("独立切换事务已提交到本机 launchd；这不是切换成功确认。",flush=True)
    print("查询 ./native-macos.sh cutover-status 或查看 runtime/macos-native/cutover.log",flush=True)


def cutover_status():
    state=switch_state()
    print("独立切换任务:", "运行中" if state["running"] else "已结束" if state["loaded"] else "未加载",
          "退出码:",state["exit_status"])
    if JOURNAL.exists():
        r=read_json(JOURNAL)
        print("已记录事务状态:",r.get("state"))
    if SWITCH_LOG.is_file():
        # Controller log consists of progress/status messages, not node config.
        print("最近切换记录:")
        with SWITCH_LOG.open(encoding="utf-8",errors="replace") as f:
            lines=f.read(64*1024).splitlines()
        print("\n".join(lines[-20:]))
    status()


def forbid_docker_build():
    # A loaded job or installed autostart file means a future login/restart
    # could contend for the same persistent data and ports.
    if loaded() or own_plist() or switch_state()["running"]:
        raise NativeError("本机原生任务或切换事务仍启用；如需回 Docker，请先 rollback 或 stop")
    # Preserve the original Docker rebuild workflow when the exact known
    # project container is already running and owns these published ports.
    # Only inspect the container if the Docker VM is already awake.
    if docker_vm_active():
        try:
            old=docker_inspect()
        except NativeError:
            old=None
        if old and old.get("State",{}).get("Running"):
            return
    # Also refuse a manually launched local service (or ambiguous listeners).
    if manual_service():
        raise NativeError("本项目手动服务正在运行；请先 ./stop.sh 再使用 Docker")


def main_cli():
    if sys.platform!="darwin" or platform.machine()!="arm64" or os.geteuid()==0:
        raise NativeError("此脚本只支持普通用户的 Apple Silicon Mac")
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action",choices=["prepare","start","stop","restart","status","cutover","cutover-detached","cutover-status","rollback","_serve","_check-docker-build"])
    ap.add_argument("--sing-box-only",action="store_true",help="当前无 Hysteria v1 节点时，只准备 sing-box")
    ap.add_argument("--from-dir",type=pathlib.Path,help="使用已下载的两份原始官方文件目录；始终核对SHA256")
    ap.add_argument("--check-url",default=CHECK_URL,help="切换时旧、新代理均需通过的 HTTPS 检测地址")
    args=ap.parse_args()
    if args.action=="_serve":
        serve()
        return
    if args.action=="_check-docker-build":
        forbid_docker_build()
        return
    if args.action=="cutover-detached":
        queue_cutover(args.check_url)
        return
    if args.action=="cutover-status":
        cutover_status()
        return
    if args.action in ("cutover","rollback"):
        def interrupted(signum, frame):
            raise KeyboardInterrupt()
        for sig in (signal.SIGTERM,signal.SIGHUP):
            signal.signal(sig,interrupted)
    with operation():
        if args.action=="prepare":
            if loaded():
                raise NativeError("原生服务运行中；不要同时更换正在使用的二进制")
            prepare(args.from_dir,args.sing_box_only)
        elif args.action=="start": start_service()
        elif args.action=="stop": stop_service()
        elif args.action=="restart": restart_service()
        elif args.action=="status": status()
        elif args.action=="cutover": cutover(args.check_url)
        elif args.action=="rollback": restore_docker(read_json(JOURNAL))


if __name__=="__main__":
    try:
        main_cli()
    except (NativeError,OSError,ValueError) as exc:
        print(f"[原生服务] {exc if isinstance(exc,NativeError) else type(exc).__name__}",file=sys.stderr)
        sys.exit(1)
