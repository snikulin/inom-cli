"""Small standard-library client for the INOM controller."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, request

ENDPOINT = "https://taskusers.ru/index.php?route=inom/controller"
DEFAULT_CACHE = Path.home() / ".cache" / "inom" / "session.json"
_SECRET_KEY = re.compile(r"password|passwd|token|secret", re.I)


class InomError(Exception):
    """An API, configuration, or transport failure safe to display."""


class AuthenticationError(InomError):
    """The server rejected authentication."""


def _read_config(config_path):
    """Only trust a private regular file owned by the current user."""
    if config_path is None:
        config_path = os.environ.get("INOM_CONFIG") or None
    if config_path is None:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        path = Path(base) / "inom" / "config.json"
    else:
        path = Path(config_path).expanduser()

    unsafe = ("Нужен обычный файл конфигурации текущего пользователя без "
              "символических ссылок, с правами chmod 600")
    try:
        # Check the opened file itself so a concurrent rename cannot bypass validation.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as file:
            st = os.fstat(file.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise InomError(unsafe)
            data = json.load(file)
    except FileNotFoundError:
        if config_path is None:
            return {}
        raise InomError(f"Файл конфигурации не найден: {path}") from None
    except OSError:
        raise InomError(unsafe) from None
    except ValueError:
        raise InomError("Некорректный JSON в файле конфигурации") from None
    if not isinstance(data, dict):
        raise InomError("В файле конфигурации ожидается JSON-объект")
    for key in ("login", "pass_entry", "endpoint", "cache_path"):
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            raise InomError(f"Поле {key} в файле конфигурации должно быть непустой строкой")
    return data


def redact(value, secrets=()):
    """Return a recursively redacted copy of a JSON-like value."""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if _SECRET_KEY.search(str(key)) else redact(item, secrets)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item, secrets) for item in value)
    if isinstance(value, str):
        for secret in secrets:
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[REDACTED]")
        return re.sub(r'(?i)\b(password|passwd|token|secret)\b(\s*[=:]\s*)([^\s,;&]+)',
                      r'\1\2[REDACTED]', value)
    return value


def parse_json(body):
    """Parse JSON even when PHP notices precede its document."""
    if isinstance(body, bytes):
        body = body.decode("utf-8-sig", errors="replace")
    decoder = json.JSONDecoder()
    body = body.lstrip("\ufeff \t\r\n")
    try:
        return json.loads(body)
    except (ValueError, TypeError):
        pass
    # PHP warnings/notices may be HTML or plain text before the JSON body.
    for match in re.finditer(r'[\[{]', body):
        try:
            value, end = decoder.raw_decode(body, match.start())
        except ValueError:
            continue
        if not body[end:].strip():
            return value
    raise InomError("Сервер вернул некорректный JSON")


def _get_token(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if key.lower() in ("token", "access_token") and isinstance(value, str) and value:
                return value
        for key in ("data", "result", "response"):
            token = _get_token(data.get(key))
            if token:
                return token
    return None


def _auth_error(data):
    if not isinstance(data, dict) or data.get("success") is True:
        return False
    status = str(data.get("status", "")).lower()
    code = str(data.get("code", "")).lower()
    message = str(data.get("error", "")) + " " + str(data.get("message", ""))
    return (status in ("401", "403", "unauthorized", "unauthenticated") or
            code in ("401", "403", "unauthorized", "invalid_token", "token_expired") or
            bool(re.search(r'token|токен|авторизац|authentication|unauthori[sz]ed', message, re.I)))


def _failed(data):
    return (isinstance(data, dict) and
            (data.get("success") is False or bool(data.get("error")) or
             str(data.get("status", "")).lower() in ("error", "failed", "failure")))


class InomClient:
    def __init__(self, login=None, password=None, *, pass_entry=None, cache_path=None,
                 endpoint=None, timeout=30, config_path=None):
        config = _read_config(config_path)
        if pass_entry is None:
            pass_entry = os.environ.get("INOM_PASS_ENTRY") or config.get("pass_entry")
        if password is None:
            password = os.environ.get("INOM_PASSWORD") or None
        if login is None:
            login = os.environ.get("INOM_LOGIN") or config.get("login")
        if login is None:
            digits = re.sub(r"\D", "", pass_entry or "")[-10:]
        else:
            digits = re.sub(r"\D", "", str(login))
        if len(digits) != 10:
            raise InomError("Укажите логин из 10 цифр через --login, INOM_LOGIN "
                            "или поле login в ~/.config/inom/config.json")
        self.login = digits
        self.password = password
        self.pass_entry = pass_entry
        if cache_path is None:
            cache_path = config.get("cache_path", DEFAULT_CACHE)
        self.cache_path = Path(cache_path).expanduser()
        self.endpoint = endpoint if endpoint is not None else config.get("endpoint", ENDPOINT)
        self.timeout = timeout
        self._session = None
        self._secrets = set()
        if password:
            self._secrets.add(password)

    @property
    def session(self):
        if self._session is None:
            self._session = self._read_cache()
        return self._session

    @session.setter
    def session(self, value):
        self._session = value

    def _read_cache(self):
        try:
            # Refuse symlinks and files readable by other users.
            if self.cache_path.is_symlink():
                return None
            st = self.cache_path.stat()
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                return None
            with self.cache_path.open(encoding="utf-8") as file:
                data = json.load(file)
            if (isinstance(data, dict) and data.get("login") == self.login and
                    data.get("pass_entry") == self.pass_entry and
                    data.get("endpoint", ENDPOINT) == self.endpoint and
                    isinstance(data.get("token"), str) and data["token"] and
                    data.get("account_id") is not None):
                return data
        except (OSError, ValueError, TypeError):
            pass
        return None

    def status(self):
        """Inspect cached-session availability without invoking pass or the network."""
        return {"login": self.login, "pass_entry": self.pass_entry,
                "cached": bool(self._session or self._read_cache())}

    def _write_cache(self, session):
        directory = self.cache_path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A custom cache may live in a shared directory or directly under HOME.
        if directory == DEFAULT_CACHE.parent:
            os.chmod(directory, 0o700)
        fd, path = tempfile.mkstemp(prefix=".session-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({**session, "login": self.login, "pass_entry": self.pass_entry,
                           "endpoint": self.endpoint}, file)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(path, self.cache_path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def _password(self):
        if self.password:
            self._secrets.add(self.password)
            return self.password
        if not self.pass_entry:
            raise InomError("Укажите pass_entry в ~/.config/inom/config.json, "
                            "INOM_PASS_ENTRY или INOM_PASSWORD")
        try:
            result = subprocess.run(["pass", "show", self.pass_entry], capture_output=True,
                                    text=True, check=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError):
            raise InomError("Не удалось прочитать пароль из pass") from None
        lines = result.stdout.splitlines()
        if not lines or not lines[0]:
            raise InomError("Запись pass не содержит пароль")
        self._secrets.add(lines[0])
        return lines[0]

    def _post(self, fields):
        payload = json.dumps({"info": fields}, ensure_ascii=False).encode("utf-8")
        req = request.Request(self.endpoint, data=payload, method="POST",
                              headers={"Content-Type": "application/json"})
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                return parse_json(response.read())
        except error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AuthenticationError("Ошибка авторизации API") from None
            raise InomError(f"Ошибка API: HTTP {exc.code}") from None
        except (error.URLError, OSError, TimeoutError):
            raise InomError("Не удалось связаться с API") from None

    def authenticate(self, *, force=False):
        if not force:
            session = self.session
            if session:
                self._secrets.add(session["token"])
                return session
        data = self._post({"action": "GetTokenNew", "login": self.login,
                           "password": self._password()})
        token = _get_token(data)
        if not token or _failed(data) or not isinstance(data, dict) or data.get("account_id") is None:
            raise AuthenticationError("Не удалось авторизоваться в API")
        session = {"token": token, "account_id": data["account_id"],
                   "login": self.login, "pass_entry": self.pass_entry,
                   "updated_at": datetime.now(timezone.utc).isoformat()}
        self._secrets.add(token)
        self._write_cache(session)
        self._session = session
        return session

    def request(self, action, **params):
        """Call a controller action, refreshing a rejected session at most once."""
        for attempt in range(2):
            session = self.authenticate(force=bool(attempt))
            fields = dict(params)
            fields.update(action=action, token=session["token"])
            if session.get("account_id") is not None:
                fields["account_id"] = session["account_id"]
            try:
                result = self._post(fields)
            except AuthenticationError:
                if attempt == 0:
                    continue
                raise
            if _auth_error(result):
                if attempt == 0:
                    continue
                raise AuthenticationError("Ошибка авторизации API")
            if _failed(result):
                safe = redact(result, self._secrets)
                detail = safe.get("errors") or safe.get("message") or safe.get("error")
                if detail:
                    raise InomError(f"API вернул ошибку: {detail}")
                raise InomError("API вернул ошибку")
            return redact(result, self._secrets)
        raise AuthenticationError("Ошибка авторизации API")
