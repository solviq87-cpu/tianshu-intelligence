"""Local and owner-approved HTTPS pairing and session checks. Secrets never travel in URLs or logs."""
from datetime import datetime, timezone
import json
import re

from . import owner


DESKTOP_PORT = 18347


def cookie_name(port):
    return f"tianshu_local_{port}"


class Access:
    def _trust_scope(self):
        if getattr(self.server,"phone_authority",None):
            import ssl
            if isinstance(self.connection,ssl.SSLSocket) and self.client_address[0]==self.server.device:
                return "phone-v1"
        elif (self.server.server_address[:2]==("127.0.0.1",DESKTOP_PORT)
              and self.headers.get_all("Host",[])==[f"127.0.0.1:{DESKTOP_PORT}"]):
            return "desktop-v1"
        return None

    def _cookie_name(self):
        if getattr(self.server, "phone_authority", None):
            return f"__Secure-tianshu_mobile_{self.server.server_port}"
        return cookie_name(self.server.server_port)

    def _origin(self):
        phone = getattr(self.server, "phone_authority", None)
        return "https://" + phone if phone else "http://" + self.headers["Host"]

    def acceptable_host(self):
        host = self.headers.get_all("Host", [])
        phone = getattr(self.server, "phone_authority", None)
        allowed = {phone} if phone else {f"{h}:{self.server.server_port}" for h in ("localhost", "127.0.0.1")}
        return (len(host) == 1 and host[0] in allowed
                and self.headers.get_all("Sec-Fetch-Site", ["none"]) in (["same-origin"], ["none"])
                and self.headers.get_all("Origin", []) in ([], [self._origin()]))

    def current_session(self):
        headers = self.headers.get_all("Cookie", [])
        if len(headers) != 1:
            return None
        name = self._cookie_name()
        values = [item.strip().partition("=")[2] for item in headers[0].split(";")
                  if item.strip().partition("=")[0] == name]
        if len(values) == 1 and re.fullmatch("[A-Za-z0-9_-]{43}", values[0]):
            return values[0]
        return None

    def access(self, path):
        if self.demo:
            if path == "/api/access":
                self.send_json({"state": "demo"})
                return False
            return True
        try:
            session = self.current_session()
            if not session:
                raise ValueError()
            info = owner.session_info(self.business_db, session, datetime.now(timezone.utc), scope=self._trust_scope())
        except ValueError:
            if path == "/api/access":
                self.send_json({"state": "locked"})
            else:
                self.reply(401, "text/plain", b"Unauthorized")
            return False
        if path == "/api/access":
            self.send_json(dict(info, heads=self.archive_heads()))
            return False
        return True

    def do_POST(self):
        if (self.demo or not self.acceptable_host()
                or self.headers.get_all("Origin") != [self._origin()]
                or self.headers.get_all("Content-Type") != ["application/json"]
                or self.headers.get_all("X-Tianshu-Local") != ["1"]
                or "Transfer-Encoding" in self.headers):
            return self.reply(403, "text/plain", b"Forbidden")
        if self.path not in ("/api/pair", "/api/renew-device", "/api/logout", "/api/research-watch"):
            return self.reply(404, "text/plain", b"Not found")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,3}", lengths[0]) or not 2 <= int(lengths[0]) <= 128:
            return self.reply(400, "text/plain", b"Invalid request")
        self.connection.settimeout(5)
        try:
            body = self.rfile.read(int(lengths[0]))
            if len(body) != int(lengths[0]):
                raise ValueError()
            data = json.loads(body.decode("ascii"), object_pairs_hook=lambda pairs: pairs)
            now = datetime.now(timezone.utc)
            if self.path == "/api/research-watch":
                if getattr(self.server, "phone_authority", None):
                    return self.reply(403, "text/plain", b"Forbidden")
                if not self.access(self.path):
                    return
                if (not isinstance(data, list) or len(data) != 2 or
                        not all(type(pair) is tuple for pair in data) or
                        set(dict(data)) != {"code", "selected"}):
                    return self.reply(400, "text/plain", b"Invalid preference")
                return self.research_watch(dict(data))
            if self.path == "/api/pair":
                trusted = False
                if (isinstance(data, list) and len(data) == 2 and all(type(p) is tuple for p in data)
                        and set(dict(data)) == {"code", "trusted"} and type(dict(data)["trusted"]) is bool):
                    trusted = dict(data)["trusted"]
                    data = [("code", dict(data)["code"])]
                if (not isinstance(data, list) or len(data) != 1 or type(data[0]) is not tuple
                        or data[0][0] != "code" or not isinstance(data[0][1], str)):
                    raise ValueError()
                scope = self._trust_scope() if trusted else None
                session = owner.pair(self.business_db, data[0][1], now, trusted=trusted, scope=scope)
                lifetime = int((owner.DEVICE_LIFETIME if scope else owner.session_lifetime(trusted)).total_seconds())
            elif self.path == "/api/renew-device":
                if not self._trust_scope() or body.strip()!=b"{}":
                    return self.reply(403, "text/plain", b"Forbidden")
                session = owner.renew_device(self.business_db,self.current_session(),now,self._trust_scope())
                if session is None:
                    return self.send_json({"ok": True})
                lifetime = int(owner.DEVICE_LIFETIME.total_seconds())
            else:
                if body.strip() != b"{}":
                    raise ValueError()
                owner.logout(self.business_db, self.current_session(), now, scope=self._trust_scope())
                session, lifetime = "", 0
            self.cookie = (f"{self._cookie_name()}={session}; Path=/api/; "
                           f"HttpOnly; Secure; SameSite=Strict; Max-Age={lifetime}")
            self.send_json({"ok": True})
        except (ValueError, OSError, RecursionError):
            self.reply(401, "text/plain", b"Unauthorized")
