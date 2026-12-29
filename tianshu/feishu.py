"""Stateless Feishu transport. The caller owns authorisation and durable claims.

No configuration, discovery, token cache, redirection, retries or receipt lookup.
References (Feishu Open Platform)
  /document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token
  /document/server-docs/im-v1/message/create
"""

from contextlib import closing
from hashlib import sha256
from http.client import HTTPSConnection
import json
import re
import ssl
from urllib.parse import urlencode


_AUTH = ("accounts.feishu.cn", "/oauth/v3/token")
_SEND = ("open.feishu.cn", "/open-apis/im/v1/messages?receive_id_type=open_id")
_SCOPE = "im:message:send_as_bot"
_LIMIT = 1024 * 1024
_APP = re.compile(r"cli_[A-Za-z0-9]+")
_USER = re.compile(r"ou_[A-Za-z0-9]+")
_MESSAGE = re.compile(r"om_[A-Za-z0-9]+")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def validate_destination(app_id, open_id):
    """Check syntax only. An Open ID belongs to a specific app, not all apps."""
    if not _matches(_APP, app_id) or not _matches(_USER, open_id):
        raise ValueError("需要本应用标识与单个用户的 Open ID")


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("重复的响应字段")
    return value


def _invalid_number(_):
    raise ValueError("无效响应数值")


def _post(body, bearer=None):
    """One direct TLS request. No environment proxy or TLS key logging."""
    host, path = _AUTH if bearer is None else _SEND
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if bearer is not None:
        headers.update({"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + bearer})
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with closing(HTTPSConnection(host, context=context, timeout=8)) as connection:
        connection.set_debuglevel(0)
        connection.request("POST", path, body=body, headers=headers)
        with closing(connection.getresponse()) as response:
            length = response.getheader("Content-Length")
            if length is not None and (not length.isdecimal() or int(length) > _LIMIT
                                       or response.getheader("Transfer-Encoding") is not None):
                raise ValueError("响应长度异常")
            raw = response.read(_LIMIT + 1)
            if len(raw) > _LIMIT or length is not None and int(length) != len(raw):
                raise ValueError("响应不完整")
            return response.status, raw


def _decode(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_number)
    if type(value) is not dict or type(value.get("code")) is not int:
        raise ValueError("响应格式异常")
    return value


def authenticate(app_id, secret):
    """Custom apps with client_secret_post enabled. Never store the token."""
    if (not _matches(_APP, app_id) or type(secret) is not str or not secret
            or not secret.isprintable() or secret.strip() != secret):
        raise ValueError("自建应用凭证格式无效")
    try:
        body = urlencode(dict(grant_type="client_credentials", client_id=app_id, client_secret=secret,
                              scope=_SCOPE)).encode("ascii")
        status, raw = _post(body)
        result = _decode(raw)
        token = result.get("access_token")
        expiry = result.get("expires_in")
        if (status == 200 and result["code"] == 0 and "error" not in result
                and result.get("token_type") == "Bearer" and _matches(_BEARER, token)
                and type(expiry) is int and 0 < expiry <= 7200
                and ("scope" not in result or result["scope"] == _SCOPE)):
            return token
    except Exception:
        # A transport exception can include header values or a raw error body.
        pass
    raise ValueError("飞书应用身份未确认")


def send_text(token, open_id, text, uuid):
    """Send once to one Open ID. Gateway acceptance is not recipient proof.

    The caller supplies the persisted per-message idempotency key. The service
    deduplication window is only one hour. Ambiguity must never trigger resend.
    """
    result = dict(operation="unknown", code=None, message_ref=None, response_digest=None)
    if (not _matches(_BEARER, token) or not _matches(_USER, open_id)
            or type(uuid) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", uuid)
            or type(text) is not str or not text.strip() or len(text) > 150 * 1024):
        return result | {"operation": "failed"}
    try:
        content = json.dumps({"text": text}, ensure_ascii=False, separators=(",", ":"))
        body = json.dumps(dict(receive_id=open_id, msg_type="text", content=content, uuid=uuid),
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > 150 * 1024:
            return result | {"operation": "failed"}
        status, raw = _post(body, token)
        if raw:
            result["response_digest"] = sha256(raw).hexdigest()
        reply = _decode(raw)
        code = reply["code"]
        data = reply.get("data")
        if not 0 <= code < 2**31:
            return result
        result["code"] = code
        if status == 200 and code == 0 and isinstance(data, dict) and "error" not in reply:
            message = data.get("message_id")
            if (_matches(_MESSAGE, message) and data.get("msg_type", "text") == "text"
                    and data.get("chat_type", "p2p") == "p2p" and data.get("receive_id", open_id) == open_id):
                result.update(operation="accepted", message_ref=sha256(message.encode("ascii")).hexdigest())
        elif (code not in (0, 230049) and (status == 200 or 400 <= status < 500 and status not in (408, 409))
              and (data is None or isinstance(data, dict) and "message_id" not in data)):
            result["operation"] = "failed"
    except Exception:
        # No error text, body, identifier, credential or exception is exposed.
        pass
    return result
