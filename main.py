"""
Главный модуль FastAPI-приложения для рекламного билборда.

Обслуживает:
  - Фронтенд (статические файлы)
  - API управления очередью и настройками
  - Загрузку и удаление видеофайлов
  - Раздачу медиа и погодных иконок
"""

import base64
import io
import json
import logging
import os
import secrets
import shutil
import time
import urllib.request
from pathlib import Path
from xml.etree import ElementTree

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
import pyotp
import qrcode

from fastapi import FastAPI, File, UploadFile, HTTPException, Request, WebSocket, WebSocketDisconnect, Cookie, Depends
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("billboard")

# ---------------------------------------------------------------------------
# Инициализация приложения
# ---------------------------------------------------------------------------

app = FastAPI(title="Рекламный билборд", version="1.0.0")

# ---------------------------------------------------------------------------
# WebSocket — менеджер активных подключений
# ---------------------------------------------------------------------------

class WSManager:
    """Хранит список активных WebSocket-клиентов и рассылает им сообщения."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        """Принимает новое подключение и добавляет в список."""
        await ws.accept()
        self.clients.add(ws)
        logger.info("WS подключён (всего: %d)", len(self.clients))

    def disconnect(self, ws: WebSocket) -> None:
        """Удаляет закрытое подключение из списка."""
        self.clients.discard(ws)
        logger.info("WS отключён (всего: %d)", len(self.clients))

    async def broadcast(self, message: str) -> None:
        """
        Рассылает текстовое сообщение всем подключённым клиентам.
        Автоматически удаляет «мёртвые» соединения.
        """
        dead: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


ws_manager = WSManager()

# Базовые пути проекта
BASE_DIR   = Path(__file__).parent
MEDIA_DIR  = BASE_DIR / "media" / "videos"
STATIC_DIR = BASE_DIR / "static"
CONFIG_FILE = BASE_DIR / "config.json"
CREDENTIALS_FILE = BASE_DIR / "credentials.json"

# Создаём необходимые директории при старте (если отсутствуют)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
(STATIC_DIR / "weather-icons").mkdir(parents=True, exist_ok=True)

# Конфигурация по умолчанию
DEFAULT_CONFIG: dict = {
    "weather_duration": 30,
    "location": {"lat": 49.95, "lon": 82.63},
    "timezone": "Asia/Almaty",
    "queue": [],
}

# ---------------------------------------------------------------------------
# Вспомогательные функции работы с конфигом
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """
    Читает config.json и возвращает словарь настроек.
    Если файл повреждён или отсутствует — возвращает значения по умолчанию.
    """
    if not CONFIG_FILE.exists():
        return DEFAULT_CONFIG.copy()
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return DEFAULT_CONFIG.copy()


def save_config(config: dict) -> None:
    """Записывает словарь настроек в config.json с форматированием."""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


# Создаём config.json при первом запуске, если он отсутствует
if not CONFIG_FILE.exists():
    save_config(DEFAULT_CONFIG)

# ---------------------------------------------------------------------------
# Монтирование статических файлов и медиа
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media/videos", StaticFiles(directory=str(MEDIA_DIR)), name="videos")

# ---------------------------------------------------------------------------
# Авторизация — константы, хранилища, вспомогательные функции
# ---------------------------------------------------------------------------

TOTP_ISSUER   = "Billboard Admin"
MAX_ATTEMPTS  = 5
BLOCK_MINUTES = 15
SESSION_TTL   = 8 * 3600  # 8 часов (скользящий)
TOTP_STEP_TTL = 5 * 60    # 5 минут на ввод второго фактора

# Устанавливать Secure-флаг на куки (включить через SECURE_COOKIES=true в окружении)
_SECURE_COOKIES = os.environ.get("SECURE_COOKIES", "").lower() in ("1", "true", "yes")

# argon2id хешировщик (параметры по умолчанию — безопасны)
_ph = PasswordHasher()

# Сессии: session_id → {"step": str, "expires_at": float}
_sessions: dict[str, dict] = {}

# Брутфорс-защита по IP: ip → {"count": int, "blocked_until": float | None}
_attempts: dict[str, dict] = {}

# Временное хранилище TOTP-секрета при первичной настройке (TTL 10 мин)
_pending_setup: dict | None = None


def _load_credentials() -> dict | None:
    """Читает credentials.json; возвращает None если учётные данные не настроены."""
    if not CREDENTIALS_FILE.exists():
        return None
    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "password_hash" in data and "totp_secret" in data:
            return data
    except Exception:
        pass
    return None


def _save_credentials(data: dict) -> None:
    """Записывает credentials.json."""
    with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _clean_sessions() -> None:
    """Удаляет просроченные сессии из памяти."""
    now = time.time()
    for sid in [k for k, v in list(_sessions.items()) if v["expires_at"] < now]:
        _sessions.pop(sid, None)


def _is_blocked(ip: str) -> bool:
    """Проверяет, заблокирован ли IP за многократные неудачные попытки."""
    info = _attempts.get(ip)
    if not info:
        return False
    blocked_until = info.get("blocked_until")
    if blocked_until:
        if time.time() < blocked_until:
            return True
        _attempts.pop(ip, None)  # блокировка истекла
    return False


def _record_fail(ip: str) -> None:
    """Фиксирует неудачную попытку входа с данного IP."""
    if ip not in _attempts:
        _attempts[ip] = {"count": 0, "blocked_until": None}
    _attempts[ip]["count"] += 1
    if _attempts[ip]["count"] >= MAX_ATTEMPTS:
        _attempts[ip]["blocked_until"] = time.time() + BLOCK_MINUTES * 60
        logger.warning("IP %s заблокирован на %d мин после %d неудачных попыток", ip, BLOCK_MINUTES, MAX_ATTEMPTS)
    else:
        logger.warning("Неудачный вход с IP %s (попытка %d/%d)", ip, _attempts[ip]["count"], MAX_ATTEMPTS)


def _clear_attempts(ip: str) -> None:
    """Сбрасывает счётчик неудачных попыток для IP."""
    _attempts.pop(ip, None)


def _get_ip(request: Request) -> str:
    """Возвращает IP клиента (учитывает Cloudflare X-Forwarded-For)."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _make_session(step: str, ttl: int) -> str:
    """Создаёт новую сессию и возвращает session_id."""
    _clean_sessions()
    sid = secrets.token_urlsafe(32)
    _sessions[sid] = {"step": step, "expires_at": time.time() + ttl}
    return sid


def _set_session_cookie(response: Response, sid: str, max_age: int) -> None:
    """Устанавливает HttpOnly session cookie."""
    response.set_cookie(
        key="session_id",
        value=sid,
        httponly=True,
        samesite="strict",
        max_age=max_age,
        path="/",
        secure=_SECURE_COOKIES,
    )


def _clear_session_cookie(response: Response) -> None:
    """Удаляет session cookie."""
    response.delete_cookie(key="session_id", path="/")


async def _require_auth(session_id: str | None = Cookie(default=None)) -> None:
    """FastAPI dependency для API-эндпоинтов: возвращает 401 если не авторизован."""
    session = _sessions.get(session_id) if session_id else None
    if not session or session.get("step") != "authenticated" or session["expires_at"] < time.time():
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    # Скользящий TTL — продлеваем при каждом запросе
    session["expires_at"] = time.time() + SESSION_TTL


# ---------------------------------------------------------------------------
# HTML-маршруты
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def billboard_page():
    """Возвращает главную страницу — полноэкранный экран билборда."""
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/weather", response_class=HTMLResponse)
async def weather_page():
    """Возвращает автономную страницу экрана погоды."""
    return FileResponse(str(STATIC_DIR / "weather.html"))


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, session_id: str | None = Cookie(default=None)):
    """Возвращает страницу панели администратора; защищена авторизацией."""
    if _load_credentials() is None:
        return RedirectResponse(url="/setup", status_code=302)
    session = _sessions.get(session_id) if session_id else None
    if not session or session.get("step") != "authenticated" or session["expires_at"] < time.time():
        return RedirectResponse(url="/login", status_code=302)
    session["expires_at"] = time.time() + SESSION_TTL
    return FileResponse(str(STATIC_DIR / "admin.html"))


@app.get("/login", response_class=HTMLResponse)
async def login_page(session_id: str | None = Cookie(default=None)):
    """Возвращает страницу входа; перенаправляет в /admin если уже авторизован."""
    if _load_credentials() is None:
        return RedirectResponse(url="/setup", status_code=302)
    session = _sessions.get(session_id) if session_id else None
    if session and session.get("step") == "authenticated" and session["expires_at"] >= time.time():
        return RedirectResponse(url="/admin", status_code=302)
    return FileResponse(str(STATIC_DIR / "login.html"))


@app.get("/setup", response_class=HTMLResponse)
async def setup_page():
    """Страница первичной настройки; доступна только до создания credentials.json."""
    if _load_credentials() is not None:
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse(str(STATIC_DIR / "setup.html"))

# ---------------------------------------------------------------------------
# Auth API-эндпоинты
# ---------------------------------------------------------------------------

@app.get("/api/auth/setup")
async def api_auth_setup_get():
    """
    Генерирует TOTP-секрет и возвращает QR-код в виде data URL.
    Доступен только до создания credentials.json.
    """
    global _pending_setup
    if _load_credentials() is not None:
        raise HTTPException(status_code=403, detail="Настройка уже выполнена")

    secret = pyotp.random_base32()
    _pending_setup = {"secret": secret, "expires_at": time.time() + 600}

    totp_uri = pyotp.TOTP(secret).provisioning_uri(name="admin", issuer_name=TOTP_ISSUER)
    img = qrcode.make(totp_uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    qr_b64 = base64.b64encode(buf.read()).decode()
    return {"qr": f"data:image/png;base64,{qr_b64}"}


@app.post("/api/auth/setup")
async def api_auth_setup_post(request: Request):
    """
    Сохраняет пароль и TOTP-секрет при первичной настройке.
    Проверяет TOTP-код, чтобы убедиться что пользователь корректно отсканировал QR.
    """
    global _pending_setup
    if _load_credentials() is not None:
        raise HTTPException(status_code=403, detail="Настройка уже выполнена")
    if not _pending_setup or _pending_setup["expires_at"] < time.time():
        raise HTTPException(status_code=400, detail="Сессия настройки истекла, обновите страницу")

    data     = await request.json()
    password = data.get("password", "")
    totp_code = data.get("totp_code", "")

    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Пароль должен быть не менее 8 символов")

    # Проверяем что пользователь корректно отсканировал QR-код
    if not pyotp.TOTP(_pending_setup["secret"]).verify(totp_code, valid_window=1):
        raise HTTPException(status_code=400, detail="Неверный код TOTP — проверьте, что QR отсканирован правильно")

    _save_credentials({"password_hash": _ph.hash(password), "totp_secret": _pending_setup["secret"]})
    _pending_setup = None
    return {"status": "ok", "message": "Настройка завершена"}


@app.post("/api/auth/login")
async def api_auth_login(request: Request):
    """Шаг 1 входа: проверка пароля → создаёт промежуточную сессию totp_pending."""
    creds = _load_credentials()
    if creds is None:
        raise HTTPException(status_code=400, detail="Учётные данные не настроены")

    ip = _get_ip(request)
    if _is_blocked(ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Подождите 15 минут")

    data     = await request.json()
    password = data.get("password", "")

    try:
        _ph.verify(creds["password_hash"], password)
    except VerifyMismatchError:
        _record_fail(ip)
        att = _attempts.get(ip, {})
        remaining = MAX_ATTEMPTS - att.get("count", 0)
        detail = "Неверный пароль" + (
            f". Осталось попыток: {max(0, remaining)}" if remaining > 0
            else ". Аккаунт заблокирован на 15 минут"
        )
        raise HTTPException(status_code=401, detail=detail)

    # Пароль верный — создаём промежуточную сессию (только до TOTP)
    logger.info("Шаг 1 входа (пароль) пройден: %s", ip)
    sid = _make_session("totp_pending", TOTP_STEP_TTL)
    response = JSONResponse({"status": "ok", "next": "totp"})
    _set_session_cookie(response, sid, TOTP_STEP_TTL)
    return response


@app.post("/api/auth/totp")
async def api_auth_totp(request: Request, session_id: str | None = Cookie(default=None)):
    """Шаг 2 входа: проверка TOTP-кода → выдаёт полноценную сессию."""
    creds = _load_credentials()
    if creds is None:
        raise HTTPException(status_code=400, detail="Учётные данные не настроены")

    session = _sessions.get(session_id) if session_id else None
    if not session or session.get("step") != "totp_pending" or session["expires_at"] < time.time():
        raise HTTPException(status_code=401, detail="Сначала введите пароль")

    ip = _get_ip(request)
    if _is_blocked(ip):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Подождите 15 минут")

    data = await request.json()
    if not pyotp.TOTP(creds["totp_secret"]).verify(data.get("code", ""), valid_window=1):
        _record_fail(ip)
        raise HTTPException(status_code=401, detail="Неверный код TOTP")

    # TOTP верный — удаляем промежуточную сессию и создаём полноценную
    _clear_attempts(ip)
    logger.info("Успешный вход (2FA): %s", ip)
    _sessions.pop(session_id, None)
    sid = _make_session("authenticated", SESSION_TTL)
    response = JSONResponse({"status": "ok"})
    _set_session_cookie(response, sid, SESSION_TTL)
    return response


@app.post("/api/auth/logout")
async def api_auth_logout(session_id: str | None = Cookie(default=None)):
    """Выход — удаляет сессию и cookie."""
    if session_id:
        _sessions.pop(session_id, None)
    response = JSONResponse({"status": "ok"})
    _clear_session_cookie(response)
    return response


# ---------------------------------------------------------------------------
# API-эндпоинты
# ---------------------------------------------------------------------------

@app.get("/api/config")
async def api_get_config():
    """Возвращает текущую конфигурацию: очередь, координаты, длительность погоды."""
    return load_config()


@app.post("/api/config", dependencies=[Depends(_require_auth)])
async def api_save_config(request: Request):
    """
    Принимает новую конфигурацию и записывает в config.json.
    После сохранения рассылает 'config_updated' всем WebSocket-клиентам —
    билборд обновляется без перезагрузки страницы.
    """
    data = await request.json()
    if "queue" not in data:
        raise HTTPException(status_code=400, detail="Поле 'queue' обязательно")
    # Валидация координат местоположения
    location = data.get("location")
    if isinstance(location, dict):
        try:
            lat = float(location.get("lat", 0))
            lon = float(location.get("lon", 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Некорректные значения координат")
        if not (-90 <= lat <= 90):
            raise HTTPException(status_code=400, detail="Широта должна быть от -90 до 90")
        if not (-180 <= lon <= 180):
            raise HTTPException(status_code=400, detail="Долгота должна быть от -180 до 180")
    save_config(data)
    logger.info("Конфиг сохранён")
    # Уведомляем все подключённые экраны билборда
    await ws_manager.broadcast("config_updated")
    return {"status": "ok", "message": "Конфигурация сохранена"}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """
    WebSocket-эндпоинт для двустороннего соединения с билбордом.
    Клиент подключается и ждёт сообщений (ping/config_updated).
    """
    await ws_manager.connect(ws)
    try:
        while True:
            # Ожидаем любые входящие сообщения (ping от клиента)
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)


@app.get("/api/currencies")
def api_currencies():
    """
    Проксирует курсы валют с RSS-ленты Национального Банка Казахстана.
    Обходит CORS-ограничения браузера — запрос делается на сервере.
    Возвращает: { "rates": { "USD": 490.5, "EUR": 530.2, "RUB": 5.4 } }
    """
    url = "https://nationalbank.kz/rss/rates_all.xml"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml_bytes = resp.read()

        root = ElementTree.fromstring(xml_bytes)
        rates: dict[str, float] = {}
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            desc  = (item.findtext("description") or "").strip()
            if title in ("USD", "EUR", "RUB"):
                try:
                    rates[title] = float(desc)
                except ValueError:
                    pass

        return {"rates": rates}
    except Exception as e:
        logger.error("Ошибка получения курсов валют: %s", e)
        raise HTTPException(status_code=503, detail=f"Ошибка получения курсов: {e}")



@app.get("/api/videos", dependencies=[Depends(_require_auth)])
async def api_list_videos():
    """Возвращает список загруженных видеофайлов с размером в МБ."""
    allowed = {".mp4", ".webm", ".ogg", ".mov"}
    videos = []
    if MEDIA_DIR.exists():
        for f in sorted(MEDIA_DIR.iterdir()):
            if f.is_file() and f.suffix.lower() in allowed:
                size_mb = round(f.stat().st_size / (1024 * 1024), 2)
                videos.append({"filename": f.name, "size_mb": size_mb})
    return {"videos": videos}


@app.post("/api/upload", dependencies=[Depends(_require_auth)])
async def api_upload_video(file: UploadFile = File(...)):
    """
    Загружает видеофайл на сервер в директорию media/videos/.
    Проверяет расширение файла и защищает от path-traversal атак.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="Имя файла не указано")

    allowed = {".mp4", ".webm", ".ogg", ".mov"}
    ext = Path(file.filename).suffix.lower()
    if ext not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый формат. Разрешены: {', '.join(sorted(allowed))}",
        )

    # Берём только имя файла без пути — защита от path-traversal
    safe_name = Path(file.filename).name
    dest = MEDIA_DIR / safe_name

    with open(dest, "wb") as buf:
        shutil.copyfileobj(file.file, buf)

    size_mb = round(dest.stat().st_size / (1024 * 1024), 2)
    logger.info("Загружен файл: %s (%.1f МБ)", safe_name, size_mb)
    return {"status": "ok", "filename": safe_name}


@app.delete("/api/video/{filename}", dependencies=[Depends(_require_auth)])
async def api_delete_video(filename: str):
    """Удаляет видеофайл по имени из директории media/videos/."""
    # Берём только имя файла без пути — защита от path-traversal
    safe_name = Path(filename).name
    path = MEDIA_DIR / safe_name

    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден")

    path.unlink()
    logger.info("Удалён файл: %s", safe_name)
    return {"status": "ok", "message": f"Файл '{safe_name}' удалён"}


@app.patch("/api/video/{filename}", dependencies=[Depends(_require_auth)])
async def api_rename_video(filename: str, request: Request):
    """
    Переименовывает видеофайл.
    Автоматически обновляет ссылки в config.json если файл есть в очереди.
    """
    safe_old = Path(filename).name
    old_path = MEDIA_DIR / safe_old
    if not old_path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден")

    data = await request.json()
    new_name = Path(data.get("new_name", "").strip()).name
    if not new_name:
        raise HTTPException(status_code=400, detail="Новое имя не указано")

    allowed = {".mp4", ".webm", ".ogg", ".mov"}
    if Path(new_name).suffix.lower() not in allowed:
        raise HTTPException(status_code=400, detail="Недопустимое расширение файла")

    new_path = MEDIA_DIR / new_name
    if new_path.exists():
        raise HTTPException(status_code=409, detail=f"Файл '{new_name}' уже существует")

    old_path.rename(new_path)

    # Обновляем ссылки в очереди если файл там есть
    cfg = load_config()
    changed = False
    for item in cfg.get("queue", []):
        if item.get("filename") == safe_old:
            item["filename"] = new_name
            changed = True
    if changed:
        save_config(cfg)
        await ws_manager.broadcast("config_updated")

    logger.info("Переименован файл: %s → %s", safe_old, new_name)
    return {"status": "ok", "old_name": safe_old, "new_name": new_name}
