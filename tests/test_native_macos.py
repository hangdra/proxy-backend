"""macOS native mode: transport/ownership regressions with no production write."""
import ast
import base64
import copy
import json
import os
from pathlib import Path
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, ExitStack
from unittest.mock import patch, MagicMock
import urllib.request

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import native_macos as native

def my_ports(count):
    with ExitStack() as stack:
        socks=[]
        for _ in range(count):
            s=stack.enter_context(socket.socket())
            s.bind(("127.0.0.1",0)); socks.append(s)
        return [s.getsockname()[1] for s in socks]

def recv_exact(s,n):
    data=b""
    while len(data)<n:
        b=s.recv(n-len(data))
        if not b: raise EOFError("fixture connection closed")
        data+=b
    return data

def socks_connect(port,host,target_port):
    s=socket.create_connection(("127.0.0.1",port),timeout=12)
    try:
        s.sendall(b"\x05\x01\x00"); assert recv_exact(s,2)==b"\x05\x00"
        h=host.encode("ascii")
        s.sendall(b"\x05\x01\x00\x03"+bytes([len(h)])+h+struct.pack("!H",target_port))
        h=recv_exact(s,4); assert h[:2]==b"\x05\x00",h
        recv_exact(s,{1:4,4:16}.get(h[3],0) if h[3]!=3 else recv_exact(s,1)[0]);recv_exact(s,2)
        return s
    except BaseException:
        s.close();raise

def http_connect(port,host,target_port):
    s=socket.create_connection(("127.0.0.1",port),timeout=12)
    try:
        s.sendall(f"CONNECT {host}:{target_port} HTTP/1.1\r\nHost: {host}:{target_port}\r\n\r\n".encode())
        head=b""
        while not head.endswith(b"\r\n\r\n"):
            head+=recv_exact(s,1)
        assert b" 200 " in head.split(b"\r\n",1)[0],head[:100]
        return s
    except BaseException:
        s.close();raise

def echo(s):
    s.sendall(b"native-fixture")
    assert recv_exact(s,len(b"native-fixture"))==b"native-fixture"

class SocksEcho(socketserver.BaseRequestHandler):
    def handle(self):
        s=self.request
        try:
            ver,n=recv_exact(s,2);recv_exact(s,n)
            s.sendall(b"\x05\x00")
            v,cmd,_,typ=recv_exact(s,4)
            assert (v,cmd)==(5,1)
            recv_exact(s,{1:4,4:16}.get(typ,0) if typ!=3 else recv_exact(s,1)[0])
            recv_exact(s,2)
            s.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x01")
            while True:
                b=s.recv(4096)
                if not b:return
                s.sendall(b)
        except (OSError,EOFError):
            pass

@contextmanager
def socks_echo_server():
    class Server(socketserver.ThreadingTCPServer):
        daemon_threads=True
        allow_reuse_address=True
    with Server(("127.0.0.1",0),SocksEcho) as server:
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:yield server.server_address[1]
        finally:server.shutdown();t.join()

def api(cfg,port,path,method="GET",body=None):
    auth=base64.b64encode((cfg.get("web_username","")+":"+cfg.get("web_password","")).encode()).decode()
    headers={"Authorization":"Basic "+auth,"Content-Type":"application/json"}
    request=urllib.request.Request(f"http://127.0.0.1:{port}"+path,data=None if body is None else json.dumps(body).encode(),headers=headers,method=method)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=5) as res:
        return json.load(res)

def wait(fn,timeout=12):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        try:
            result=fn()
            if result:return result
        except (OSError,ValueError,native.NativeError):
            pass
        time.sleep(.2)
    raise AssertionError("fixture did not reach expected state")

def resident(cfg,port):
    return native.admin_status(cfg,port)["managed_clients"]["singbox"]

def memory_summary(pid):
    r=subprocess.run(["/bin/ps","-p",str(pid),"-o","rss="],capture_output=True,text=True)
    a=subprocess.run(["/usr/bin/vmmap","-summary",str(pid)],capture_output=True,text=True)
    return {"rss_MiB":round(int(r.stdout.strip())/1024,1) if r.returncode==0 and r.stdout.strip().isdigit() else None,
            "footprint":next((line.split(":",1)[1].strip() for line in a.stdout.splitlines() if line.startswith("Physical footprint:")),None)}

def children_pid(parent):
    data=subprocess.check_output(["/bin/ps","-axo","pid=,ppid=,comm="],text=True)
    return [int(parts[0]) for line in data.splitlines() if len(parts:=line.strip().split(None,2))==3 and int(parts[1])==parent and parts[2].endswith("/sing-box")]

@contextmanager
def isolated_backend(cfg, forced, fake_bin=None):
    with tempfile.TemporaryDirectory(prefix="native-proxy-fixture-") as temp:
        d=Path(temp);d.chmod(0o700)
        file=d/"config.json";file.write_text(json.dumps(cfg));file.chmod(0o600)
        with (d/"service.log").open("wb") as log:
            code="import sys,native_macos; native_macos.serve(sys.argv[1],int(sys.argv[2]),idle_ttl=15)"
            if fake_bin:
                code="import sys,pathlib,native_macos; native_macos.BIN=pathlib.Path(sys.argv[3]); native_macos.ensure_binaries=lambda *args,**kw:None; native_macos.serve(sys.argv[1],int(sys.argv[2]),idle_ttl=15)"
            p=subprocess.Popen([sys.executable,"-u","-B","-c",code,str(d),str(forced)]+([str(fake_bin)] if fake_bin else []), cwd=native.ROOT,stdout=log,stderr=subprocess.STDOUT)
            try:
                port=native.config_ports(cfg,forced)["web"]
                wait(lambda:native.admin_status(cfg,port),15)
                yield d,p
            finally:
                if p.poll() is None:
                    p.terminate()
                    try:p.wait(timeout=30)
                    except subprocess.TimeoutExpired:p.kill();p.wait()
                if p.returncode not in (0,-15):
                    # Don't print raw production-copy logs that may name nodes.
                    raise AssertionError(f"isolated native server exited with code {p.returncode}")

class ControllerTests(unittest.TestCase):
    def test_open_file_limit_respects_existing_limits(self):
        for soft, hard, expected in [(256, native.resource.RLIM_INFINITY, 4096),
                                     (256, 512, 512), (8192, 8192, None)]:
            with self.subTest(soft=soft, hard=hard), patch.object(
                native.resource, "getrlimit", return_value=(soft, hard)
            ), patch.object(native.resource, "setrlimit") as setter:
                native.raise_open_file_limit()
                if expected is None:
                    setter.assert_not_called()
                else:
                    setter.assert_called_once_with(native.resource.RLIMIT_NOFILE, (expected, hard))

    def test_reserve_all_ports_conflict_leaves_first_free(self):
        a,b,c=my_ports(3)
        with socket.socket() as old:
            old.bind(("127.0.0.1",b));old.listen()
            with self.assertRaises(native.NativeError):
                with native.reserve_ports({"web":a,"proxy":b,"forced":c}):pass
            with native.reserve_ports({"web":a,"forced":c}):
                self.assertEqual(old.getsockname(),("127.0.0.1",b))
        with native.reserve_ports({"web":a,"proxy":b,"forced":c}) as held:
            self.assertEqual({s.getsockname() for s in held.values()},{("127.0.0.1",p) for p in (a,b,c)})

    def test_native_tls_trusted_system_ca_requires_validation(self):
        ctx=native.tls_context()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode,ssl.CERT_REQUIRED)
        self.assertGreater(ctx.cert_store_stats()["x509_ca"],0)

    def test_downloads_exact_sha_and_duplicate_filename(self):
        data=b"verified fixture bytes"
        digest=native.hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory(prefix="native-assets-fixture-") as temp:
            d=Path(temp)
            (d/"sing-box.tar.gz").write_bytes(b"wrong")
            ((d/"sing-box (1).tar.gz").resolve()).write_bytes(data)
            (d/"sing-box (2).tar.gz.crdownload").write_bytes(data)
            self.assertEqual(native.find_local_asset(d,"sing-box.tar.gz",digest),(d/"sing-box (1).tar.gz").resolve())
            (d/"hysteria-darwin-arm64").write_bytes(b"incomplete")
            self.assertIsNone(native.find_local_asset(d,"hysteria-darwin-arm64",digest))

    def test_launchagent_plist_ownership_and_lint(self):
        with tempfile.TemporaryDirectory(prefix="native-plist-fixture-") as temp:
            root=Path(temp)
            with patch.object(native,"PLIST",root/"native.plist"),patch.object(native,"RUNTIME",root):
                native.write_agent()
                self.assertTrue(native.own_plist())
                data=native.plistlib.loads(native.PLIST.read_bytes())
                self.assertEqual(data["ProgramArguments"],native.program_args())
                self.assertTrue(data["KeepAlive"])
                self.assertEqual(data["Umask"],0o077)
                self.assertEqual(native.PLIST.stat().st_mode&0o777,0o600)
                subprocess.run(["/usr/bin/plutil","-lint",str(native.PLIST)],check=True,capture_output=True)
                data["WorkingDirectory"]="/not-our-project"
                native.PLIST.write_bytes(native.plistlib.dumps(data))
                with self.assertRaises(native.NativeError):native.own_plist()

    def test_cutover_rollback_only_exact_old_when_native_fails(self):
        old={"Id":"verified-id","Image":"verified-image","State":{"Running":True,"Health":{"Status":"healthy"}}}
        cfg={"proxy_listen":":1080","web_listen":":8080","outbounds":[]}
        with ExitStack() as e:
            for key,val in {"ensure_binaries":lambda *args,**kw:None,"project_config":lambda:cfg,"loaded":lambda:False,"own_plist":lambda:False,"docker_inspect":lambda:old,"https_proxy_probe":lambda *a:204,"wait_ready":lambda *a,**k:{}}.items():
                e.enter_context(patch.object(native,key,val))
            cmd=e.enter_context(patch.object(native,"docker_command"))
            save=e.enter_context(patch.object(native,"write_json"))
            stable=e.enter_context(patch.object(native,"stable_container",return_value={"State":{"Running":False}}))
            failed=e.enter_context(patch.object(native,"start_native",side_effect=native.NativeError("controlled")))
            rollback=e.enter_context(patch.object(native,"restore_docker"))
            with self.assertRaisesRegex(native.NativeError,"原 Docker 已恢复"):
                native.cutover(native.CHECK_URL)
            cmd.assert_called_once_with("stop","--time","30","verified-id",timeout=55)
            self.assertEqual(save.call_args.args[1]["state"],"switching")
            self.assertEqual(rollback.call_args.args[0]["id"],old["Id"])
            self.assertEqual(rollback.call_args.args[0]["image"],old["Image"])
            failed.assert_called_once()

    def test_failed_old_probe_never_stops_container(self):
        old={"State":{"Running":True,"Health":{"Status":"healthy"}}}
        cfg={"proxy_listen":":1080","web_listen":":8080","outbounds":[]}
        with ExitStack() as e:
            for key,val in {"ensure_binaries":lambda *args,**kw:None,"project_config":lambda:cfg,"loaded":lambda:False,"own_plist":lambda:False,"docker_inspect":lambda:old,"wait_ready":lambda *a,**k:{}}.items():
                e.enter_context(patch.object(native,key,val))
            e.enter_context(patch.object(native,"https_proxy_probe",side_effect=native.NativeError("test target unavailable")))
            cmd=e.enter_context(patch.object(native,"docker_command"))
            with self.assertRaisesRegex(native.NativeError,"test target unavailable"):native.cutover(native.CHECK_URL)
            cmd.assert_not_called()

    def test_rollback_verifies_before_stopping_native(self):
        with patch.object(native,"stable_container",side_effect=native.NativeError("identity changed")),patch.object(native,"stop_native") as stop,patch.object(native,"docker_command") as cmd:
            with self.assertRaisesRegex(native.NativeError,"identity changed"):native.restore_docker({"id":"other"})
            stop.assert_not_called();cmd.assert_not_called()

    def test_rollback_waits_for_native_exit_before_exact_old_start(self):
        events=[]
        journal={"id":"verified-id","image":"verified-image","check_url":native.CHECK_URL}
        with ExitStack() as e:
            replacements={"stable_container":lambda j:{"State":{"Running":False}},
                          "loaded":lambda:True,"own_plist":lambda:True,
                          "stop_native":lambda:events.append("stop own native"),"ports_free":lambda:events.append("ports free"),
                          "docker_command":lambda *a,**k:events.append(a),"project_config":lambda:{},
                          "wait_ready":lambda *a,**k:events.append("ready"),"https_proxy_probe":lambda *a:events.append("proxy"),
                          "write_json":lambda p,v:events.append(v["state"])}
            for key,val in replacements.items():e.enter_context(patch.object(native,key,val))
            native.restore_docker(journal)
        self.assertEqual(events,["stop own native","ports free",("start","verified-id"),"ready","proxy","rolled_back"])


class ManualLifecycleTests(unittest.TestCase):
    def local_config(self,ports,node=None):
        nodes=[{"name":"DIRECT","type":"direct"}]
        rules=[]
        if node:
            nodes.append(node)
            rules=[{"type":"domain","value":"echo.fixture","outbound":"PROXY","enabled":True}]
        return {"proxy_listen":f"127.0.0.1:{ports['proxy']}","web_listen":f"127.0.0.1:{ports['web']}",
                "final_outbound":node["name"] if node else "DIRECT","outbounds":nodes,"rules":rules,
                "bypass_domains":[],"auto_learn":False,"auto_failover":False,
                "web_username":"fixture","web_password":"fixture","notify_email_enabled":False}

    @contextmanager
    def manual_main(self,cfg,ports,cwd=None):
        import os
        with tempfile.TemporaryDirectory(prefix="manual-proxy-stop-test-") as temp:
            d=Path(temp)
            (d/"config.json").write_text(json.dumps(cfg))
            env=dict(os.environ,DATA_DIR=str(d),PROXY_BIND_HOST="127.0.0.1",
                     FORCE_PROXY_LISTEN=f"127.0.0.1:{ports['forced']}",
                     SINGBOX_BIN=str(native.BIN/"sing-box"),HYSTERIA_BIN=str(native.BIN/"hysteria"),
                     TZ="Asia/Shanghai")
            with (d/"fixture.log").open("wb") as log:
                launched=subprocess.Popen([sys.executable,"-u","-B",str(native.ROOT/"main.py")],
                                         cwd=cwd or native.ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
                try:
                    wait(lambda:native.admin_status(cfg,ports["web"]),15)
                    yield launched,d
                finally:
                    if launched.poll() is None:
                        launched.terminate()
                        try:launched.wait(timeout=15)
                        except subprocess.TimeoutExpired:launched.kill();launched.wait()

    def test_python_entry_requires_current_project_and_explicit_entry(self):
        self.assertEqual(native.python_entry(f"{sys.executable} -u -B main.py",native.ROOT),"main.py")
        self.assertEqual(native.python_entry(f'{sys.executable} -u -B "{native.ROOT/"native_macos.py"}" _serve',native.ROOT),"native_macos.py _serve")
        self.assertEqual(native.python_entry(f"{sys.executable} -m main",native.ROOT),"main.py")
        self.assertIsNone(native.python_entry(f'{sys.executable} -c "import main"',native.ROOT))
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"main.py").write_text("pass")
            self.assertIsNone(native.python_entry(f"{sys.executable} main.py",root))
        self.assertIsNone(native.python_entry(f"{sys.executable} main.py --unknown",native.ROOT))

    def test_unknown_or_other_directory_listener_is_never_signalled(self):
        ports=dict(zip(("proxy","forced","web"),my_ports(3)))
        cfg=self.local_config(ports)
        with tempfile.TemporaryDirectory(prefix="foreign-proxy-test-") as other:
            # This is the same source, but an unrelated working directory/data
            # instance. Strict ownership guard must refuse even if API works.
            with self.manual_main(cfg,ports,cwd=other) as (proc,_):
                with patch.object(native.os,"kill") as signal_mock:
                    with self.assertRaisesRegex(native.NativeError,"未通过本项目"):
                        native.stop_manual(cfg,ports,timeout=2)
                    signal_mock.assert_not_called()
                self.assertIsNone(proc.poll())
                self.assertTrue(native.admin_status(cfg,ports["web"])["running"])
        # A generic Python -c listener from our cwd is also not our service.
        ports=dict(zip(("proxy","forced","web"),my_ports(3)))
        code="import socket,sys,time; ports=map(int,sys.argv[1:]); socks=[]; [(socks.append(socket.socket()), socks[-1].bind(('127.0.0.1',p)), socks[-1].listen()) for p in ports]; time.sleep(40)"
        proc=subprocess.Popen([sys.executable,"-B","-c",code,*map(str,ports.values())],cwd=native.ROOT)
        try:
            wait(lambda:native.listener_pids(ports["proxy"]))
            with patch.object(native.os,"kill") as signal_mock:
                with self.assertRaisesRegex(native.NativeError,"未通过本项目"):
                    native.stop_manual(cfg,ports,timeout=2)
                signal_mock.assert_not_called()
            self.assertIsNone(proc.poll())
        finally:
            proc.terminate();proc.wait(timeout=5)

    def test_docker_build_guard_keeps_exact_old_container_compatible(self):
        with patch.object(native,"loaded",return_value=False),patch.object(native,"own_plist",return_value=False),patch.object(native,"switch_state",return_value={"running":False}),patch.object(native,"docker_vm_active",return_value=True),patch.object(native,"docker_inspect",return_value={"State":{"Running":True}}),patch.object(native,"manual_service") as manual:
            native.forbid_docker_build()
            manual.assert_not_called()
        with patch.object(native,"loaded",return_value=False),patch.object(native,"own_plist",return_value=False),patch.object(native,"switch_state",return_value={"running":False}),patch.object(native,"docker_vm_active",return_value=False),patch.object(native,"docker_inspect") as docker,patch.object(native,"manual_service",return_value={"pid":1234}):
            with self.assertRaisesRegex(native.NativeError,"本项目手动服务"):
                native.forbid_docker_build()
            docker.assert_not_called()

    def test_changed_start_time_before_signal_is_never_killed(self):
        pid=12345
        fake={"pid":pid,"identity":(pid,"old time","main.py"),"status":{}}
        map_ports={"proxy":{pid},"web":{pid},"forced":{pid}}
        with patch.object(native,"manual_service",return_value=fake),patch.object(native,"manual_identity",return_value=fake["identity"]),patch.object(native,"listener_map",return_value=map_ports),patch.object(native,"process_identity",return_value="new time"),patch.object(native.os,"kill") as send:
            with self.assertRaisesRegex(native.NativeError,"启动时间已改变"):
                native.stop_manual({},{"proxy":1,"web":2,"forced":3},timeout=1)
            send.assert_not_called()

    @unittest.skipUnless(native.PROVENANCE.exists(),"verified Darwin sing-box required")
    def test_actual_manual_main_stop_gracefully_reaps_managed_child(self):
        ports=dict(zip(("proxy","forced","web"),my_ports(3)))
        with socks_echo_server() as upstream:
            node={"name":"fixture","type":"singbox","config":json.dumps({"type":"socks","version":"5","server":"127.0.0.1","server_port":upstream}),"country":"Fixture","country_code":"ZZ","region":"Fixture"}
            cfg=self.local_config(ports,node)
            with self.manual_main(cfg,ports) as (proc,d):
                found=native.manual_service(cfg,ports)
                self.assertEqual(found["pid"],proc.pid)
                self.assertEqual(found["identity"][2],"main.py")
                with socks_connect(ports["proxy"],"echo.fixture",9443) as sock:
                    echo(sock)
                    child_pid=wait(lambda:children_pid(proc.pid))[0]
                    child_started=native.process_identity(child_pid)
                    self.assertTrue(native.stop_manual(cfg,ports,timeout=15))
                    self.assertEqual(proc.wait(timeout=5),0)
                    self.assertTrue(native.process_identity(child_pid)!=child_started)
                self.assertTrue((d/"config.json").exists())
            self.assertIsNone(native.manual_service(cfg,ports))


class NativeFixtureBase:
    def exercise_loopback_and_live_lease_cleanup(self, fake_bin=None):
        p,f,w=my_ports(3)
        with socks_echo_server() as upstream_port:
            node={"name":"fixture","type":"singbox","config":json.dumps({"type":"socks","version":"5","server":"127.0.0.1","server_port":upstream_port}),"country":"Fixture","country_code":"ZZ","region":"Fixture"}
            cfg={"proxy_listen":f":{p}","web_listen":f":{w}","final_outbound":"fixture",
                 "outbounds":[{"name":"DIRECT","type":"direct"},node],
                 "rules":[{"type":"domain","value":"echo.fixture","outbound":"PROXY","enabled":True}],
                 "bypass_domains":[],"auto_learn":False,"auto_failover":False,"web_username":"fixture","web_password":"fixture",
                 "notify_email_enabled":False}
            with isolated_backend(cfg,f,fake_bin) as (data,proc):
                self.assertEqual(resident(cfg,w)["running"],0)
                listeners=subprocess.check_output(["/usr/sbin/lsof","-nP","-a","-p",str(proc.pid),"-iTCP","-sTCP:LISTEN","-Fn"],text=True)
                self.assertEqual({x[1:] for x in listeners.splitlines() if x.startswith("n")},{f"127.0.0.1:{n}" for n in (p,f,w)})
                with socks_connect(p,"echo.fixture",9443) as s,http_connect(f,"echo.fixture",9443) as h:
                    echo(s);echo(h)
                    self.assertEqual(resident(cfg,w)["running"],1)
                    self.assertEqual(resident(cfg,w)["leases"],2)
                    if not fake_bin:
                        pid=wait(lambda:children_pid(proc.pid))[0]
                        print("local native fixture memory",memory_summary(proc.pid),memory_summary(pid))
                    current=api(cfg,w,"/api/config")
                    current["rules"]=[];current["final_outbound"]="DIRECT"
                    self.assertTrue(api(cfg,w,"/api/config","PUT",current)["ok"])
                    self.assertEqual(resident(cfg,w)["warm_eligible"],0)
                    echo(s);echo(h);self.assertEqual(resident(cfg,w)["running"],1)
                wait(lambda:resident(cfg,w)["running"]==0,8)
                wait(lambda:not children_pid(proc.pid),8)
                # Source config data only was changed in temporary directory.
                self.assertTrue((data/"config.json").is_file())
            self.assertIsNotNone(proc.poll())
            with native.reserve_ports({"web":w,"proxy":p,"forced":f}):pass


@unittest.skipUnless(sys.platform=="darwin","Mac native runner")
class SyntheticNativeTests(NativeFixtureBase,unittest.TestCase):
    def test_native_runner_with_authenticated_socks_process_fixture(self):
        spec=ast.parse(Path(__file__).with_name("test_managed_clients.py").read_text())
        source=next(ast.literal_eval(n.value) for n in spec.body if isinstance(n,ast.Assign)
                    and any(isinstance(t,ast.Name) and t.id=="FAKE" for t in n.targets))
        with tempfile.TemporaryDirectory(prefix="native-fake-bins-") as temp:
            fake=Path(temp)
            for name in ("sing-box","hysteria"):
                f=fake/name;f.write_text(source);f.chmod(0o700)
            self.exercise_loopback_and_live_lease_cleanup(fake)


@unittest.skipUnless(sys.platform=="darwin" and native.PROVENANCE.exists(),"verified original Darwin ARM64 clients required")
class ActualNativeTests(NativeFixtureBase,unittest.TestCase):
    def test_real_singbox_three_loopback_ports_and_live_lease_cleanup(self):
        self.exercise_loopback_and_live_lease_cleanup()


def real_default():
    """Optional authorized check with exactly the current default node copy.
    Uses only temporary data and an explicitly fixed HTTPS 204 probe.
    """
    source=native.project_config()
    default=next(o for o in source["outbounds"] if o["name"]==source["final_outbound"])
    if default.get("type")!="singbox":
        raise RuntimeError("current default is not sing-box")
    p,f,w=my_ports(3)
    cfg=copy.deepcopy(source)
    cfg.update(proxy_listen=f":{p}",web_listen=f":{w}",auto_learn=False,auto_failover=False,
               notify_email_enabled=False,rule_share_enabled=False,bypass_domains=[],
               outbounds=[{"name":"DIRECT","type":"direct"},copy.deepcopy(default)],
               rules=[{"type":"domain","value":"www.gstatic.com","outbound":"PROXY","enabled":True}],
               web_username="fixture",web_password="fixture")
    with isolated_backend(cfg,f) as (_,proc):
        print("native default cold idle",resident(cfg,w)["running"],memory_summary(proc.pid))
        started=time.monotonic()
        first=native.https_proxy_probe(f)
        print("native default HTTP CONNECT",first,"wall_s",round(time.monotonic()-started,3))
        with socks_connect(p,"www.gstatic.com",443) as raw:
            with native.tls_context().wrap_socket(raw,server_hostname="www.gstatic.com") as s:
                pid=wait(lambda:children_pid(proc.pid))[0]
                print("native default active memory",memory_summary(proc.pid),memory_summary(pid),
                      "leases",resident(cfg,w)["leases"])
                s.sendall(b"GET /generate_204 HTTP/1.1\r\nHost: www.gstatic.com\r\nConnection: close\r\n\r\n")
                resp=s.recv(256); assert b" 204 " in resp.split(b"\r\n",1)[0], "SOCKS TLS probe did not return 204"
        wait(lambda:resident(cfg,w)["running"]==0,35)
        wait(lambda:not children_pid(proc.pid),8)
        print("isolated native default idle reaped",resident(cfg,w)["idle_reaped"],"remaining_processes",len(children_pid(proc.pid)))
    print("real default isolated process closed; production still untouched")


if __name__=="__main__":
    if sys.argv[1:]==["--real-default"]:
        real_default()
    else:
        unittest.main()
