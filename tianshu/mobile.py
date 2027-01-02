"""An opt-in HTTPS view for one owner device. No relay or external service."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import ssl
import stat
from threading import Thread

from . import owner_cli
from .operations import service
from .web import handler, shared_library
from .relay_journal import refresh


_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_LOCAL = "127.0.0.1"


def _addresses(host, device):
    # Explicit RFC 1918 unicast addresses only. is_private also covers e.g.
    # link-local and unspecified addresses. Never resolve a DNS name here.
    if host == device == _LOCAL:
        return
    try:
        endpoints = [IPv4Address(value) for value in (host, device)]
    except ValueError:
        endpoints = []
    if (host == device or len(endpoints) != 2
            or any(str(a) != v or not any(a in net and a not in (net.network_address, net.broadcast_address)
                                          for net in _LAN) for a, v in zip(endpoints, (host, device)))):
        raise ValueError("须指定可信私网内电脑和本人手机的不同 IPv4 地址")


def _certificate(path, *, private=False):
    path = Path(path).absolute()
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_mode & 0o022 or path.parent.stat().st_mode & 0o022
            or (private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)))):
        raise ValueError("证书与私钥须为受保护的独立文件，私钥只限本人读取")
    return path


def _check_identity(tls, cert, host):
    # Verify the configured IP SAN and validity dates before listening. This
    # in-memory check says nothing about the phone's independent trust store.
    peer = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    peer.load_verify_locations(cafile=cert)
    peer.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = peer.wrap_bio(incoming, outgoing, server_hostname=host)
    server = tls.wrap_bio(outgoing, incoming, server_side=True)
    while True:
        try:
            client.do_handshake()
            return
        except ssl.SSLWantReadError:
            try:
                server.do_handshake()
            except ssl.SSLWantReadError:
                pass


class _PhoneServer(ThreadingHTTPServer):
    def verify_request(self, request, client_address):
        # The actual peer is authoritative. Forwarding headers have no role.
        return client_address[0] == self.device

    def finish_request(self, request, client_address):
        # Handshake in the worker, not the accept loop. There is no HTTP
        # fallback even for a stalled client or an untrusted certificate.
        request.settimeout(5)
        try:
            with self.tls.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
                # Signal EOF before closing, including a rejected request whose
                # body is unread. The original TCPServer socket is detached.
                self.shutdown_request(secure)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            return


@contextmanager
def server(db, host, port, device, cert, key, *, research_spec=None):
    _addresses(host, device)
    if not 0 <= port <= 65535:
        raise ValueError("手机服务端口无效")
    owner_cli.verify(db)
    cert, key = _certificate(cert), _certificate(key, private=True)
    if cert == key:
        raise ValueError("证书和私钥须分开保管")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        tls.load_cert_chain(cert, key, password=lambda: owner_cli.read_secret("证书私钥的解密口令　"))
        _check_identity(tls, cert, host)
    except ssl.SSLError as exc:
        raise ValueError("证书或私钥无效，请核对有效期和电脑 IP 地址") from exc
    library = shared_library(db,research_spec)
    with service(db), _PhoneServer((host, port), handler(db, False, library=library)) as http, refresh(library):
        http.library = library
        if library is not None:
            library.read()
        http.tls = tls
        http.device = device
        http.phone_authority = host if http.server_port == 443 else f"{host}:{http.server_port}"
        yield http


@contextmanager
def _desktop(db, port, library=None):
    if port is None:
        yield
        return
    if not 0 <= port <= 65535:
        raise ValueError("本机服务端口无效")
    with ThreadingHTTPServer((_LOCAL, port), handler(db, False, library=library)) as local:
        thread = Thread(target=local.serve_forever, daemon=True)
        thread.start()
        try:
            print(f"电脑工作台 http://{_LOCAL}:{local.server_port}/", flush=True)
            yield
        finally:
            local.shutdown()
            thread.join()


def arguments(commands):
    cmd = commands.add_parser("mobile", help="本人确认后开启指定私网手机的 HTTPS 工作台")
    cmd.add_argument("--host", required=True, help="电脑私网 IPv4 地址")
    cmd.add_argument("--device", required=True, help="仅允许此手机的私网 IPv4 地址")
    cmd.add_argument("--cert", required=True, type=Path, help="手机信任且含电脑 IP 的 PEM 证书链")
    cmd.add_argument("--key", required=True, type=Path, help="仅本人可读的 PEM 私钥文件")
    cmd.add_argument("--port", type=int, default=3443, help="手机 HTTPS 端口")
    cmd.add_argument("--research-spec", type=Path, help="与电脑同一份本人私有历史清单")
    cmd.add_argument("--local-port", type=int, help="同时启用电脑回环地址的本机入口")
    return cmd


def execute(args):
    _addresses(args.host, args.device)
    print(f"核对电脑 {args.host} 和本人设备 {args.device}。仅限受信私网，禁止转发端口。"
          "确认开启请验证本人口令，取消请中断。")
    with server(args.db, args.host, args.port, args.device, args.cert, args.key, research_spec=args.research_spec) as http, \
            _desktop(args.db, args.local_port, http.library):
        print(f"本人手机请核对证书，出现警告勿继续 https://{http.phone_authority}/", flush=True)
        http.serve_forever()
