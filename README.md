# Рекламный Билборд

Полностековая система цифровых вывесок на базе FastAPI. Управляет очередью
воспроизведения видеороликов и экрана погоды на одном экране; обновляет
контент в реальном времени через WebSocket без перезагрузки страницы.
Разворачивается одной командой `docker compose up` и при необходимости
пробрасывает публичный URL через Cloudflare Tunnel.

---

## Технический стек

| Категория | Технологии |
|-----------|-----------|
| **Core** | Python 3.11, FastAPI, Uvicorn (ASGI) |
| **Real-time** | WebSocket (нативный FastAPI) |
| **Auth** | Argon2id (argon2-cffi), TOTP 2FA (pyotp), QR-code (qrcode) |
| **Frontend** | Vanilla JS (ES2020), HTML5 `<video>`, iframe |
| **Infra** | Docker, Docker Compose, Cloudflare Tunnel (cloudflared) |
| **Внешние API** | Open-Meteo (погода), Национальный Банк РК — RSS курсов валют |

---

## Архитектура системы

### Диаграмма потоков данных

```mermaid
flowchart TD
    Browser["Браузер\n(index.html)"]
    AdminBrowser["Браузер\n(admin.html)"]
    CF["Cloudflare Tunnel\ncloudflared"]
    API["FastAPI\nmain.py :8000"]
    WS["WebSocket\n/ws"]
    FS_Config["config.json\n(очередь, координаты)"]
    FS_Creds["credentials.json\n(argon2id hash + TOTP)"]
    FS_Media["media/videos/\n(mp4, webm, ogg, mov)"]
    NBK["Нац. Банк КЗ\nRSS /rates_all.xml"]
    Weather["static/weather.html\niframe"]

    CF -->|"HTTPS → HTTP"| API
    Browser -->|"GET /"| API
    AdminBrowser -->|"GET /admin\n(session cookie)"| API

    API -->|"serve static"| Browser
    API -->|"serve static"| AdminBrowser

    Browser <-->|"ws:// или wss://"| WS
    WS -->|"config_updated broadcast"| Browser

    API -->|"read/write"| FS_Config
    API -->|"read/write"| FS_Creds
    API -->|"read/write/delete"| FS_Media

    API -->|"proxy GET"| NBK
    NBK -->|"XML → JSON"| API

    Browser -->|"iframe src=/static/weather.html"| Weather
```

### Поток двухфакторной авторизации

```mermaid
sequenceDiagram
    participant C as Клиент
    participant S as FastAPI

    C->>S: GET /setup (первый запуск)
    S-->>C: HTML setup.html
    C->>S: GET /api/auth/setup
    S-->>C: { qr: "data:image/png;base64,..." }
    Note over C: Сканирует QR в приложении-аутентификаторе
    C->>S: POST /api/auth/setup { password, totp_code }
    S->>S: argon2id.hash(password) → credentials.json
    S-->>C: 200 OK + redirect /login

    C->>S: POST /api/auth/login { password }
    S->>S: argon2id.verify()
    S-->>C: Set-Cookie: session_id (step=totp_pending, TTL 5 мин)

    C->>S: POST /api/auth/totp { code }
    S->>S: pyotp.TOTP.verify(code, valid_window=1)
    S-->>C: Set-Cookie: session_id (step=authenticated, TTL 8 ч)

    Note over S: Скользящий TTL: продлевается при каждом API-запросе
```

### Поток обновления очереди без перезагрузки

```mermaid
sequenceDiagram
    participant A as Админ
    participant API as FastAPI
    participant WS as WSManager
    participant BB as Экран билборда

    BB->>API: WS /ws (connect)
    API->>WS: register client

    A->>API: POST /api/config { queue: [...] }
    API->>API: save_config() → config.json
    API->>WS: broadcast("config_updated")
    WS->>BB: "config_updated"
    BB->>API: GET /api/config
    BB->>BB: перезапустить очередь с queueIndex=0
```

---

## Архитектурные решения (ADR)

**ADR-1: FastAPI вместо Django/Flask**
FastAPI выбран за нативную поддержку async/await и WebSocket без сторонних
расширений. Тип-аннотации (Pydantic) обеспечивают автовалидацию входящих
данных; встроенный OpenAPI-документ генерируется без дополнительной
конфигурации.

**ADR-2: JSON-файлы вместо базы данных**
Состояние системы (очередь, настройки, учётные данные) хранится в
`config.json` и `credentials.json`. Это устраняет зависимость от PostgreSQL/
Redis для однонодового деплоя на Raspberry Pi или мини-ПК при билборде.
Файлы монтируются как Docker volumes — данные переживают пересборку образа.

**ADR-3: Argon2id + TOTP вместо JWT**
Для одно-пользовательского сценария (единственный администратор) сессионные
cookie с `HttpOnly + SameSite=Strict` безопаснее JWT в localStorage. Argon2id
— победитель Password Hashing Competition, устойчив к GPU-брутфорсу. TOTP
(RFC 6238) не требует SMS-сервиса и работает офлайн.

**ADR-4: Cloudflare Tunnel вместо port-forwarding**
cloudflared позволяет пробросить приложение наружу без открытия портов на
роутере и без статического IP. Профиль `tunnel` даёт временный URL за
30 секунд; профиль `tunnel-token` — постоянный домен через Zero Trust.

---

## Структура проекта

```
.
├── main.py              # FastAPI-приложение (единственный Python-модуль)
├── config.json          # Состояние очереди и настроек (монтируется как volume)
├── credentials.json     # Argon2id-хеш + TOTP-секрет (создаётся при setup)
├── requirements.txt     # Python-зависимости
├── Dockerfile           # python:3.11-slim → uvicorn
├── docker-compose.yml   # Сервисы: billboard, cloudflared, cloudflared-token
├── media/
│   └── videos/          # Загружаемые видеофайлы (монтируется как volume)
└── static/
    ├── index.html       # Экран билборда (canvas 1152×576, масштабируется)
    ├── admin.html       # Панель администратора
    ├── weather.html     # Экран погоды (Open-Meteo API)
    └── weather-icons/   # SVG/GIF иконки погоды
```

---

## Запуск и деплой

### Предварительные требования

- Docker ≥ 24 и Docker Compose plugin

### 1. Клонирование репозитория

```bash
git clone <repo-url>
cd bilbord
```

### 2. Запуск приложения

```bash
docker compose up -d
```

Приложение будет доступно на `http://localhost:8000`.

### 3. Первичная настройка (один раз)

При первом запуске откройте `http://localhost:8000/admin` — браузер
автоматически перенаправит на `/setup`.

1. На странице настройки будет показан QR-код — отсканируйте его в
   приложении-аутентификаторе (Google Authenticator, Aegis и т.д.)
2. Введите пароль (минимум 8 символов) и TOTP-код из приложения
3. После подтверждения `credentials.json` создаётся и закрепляется в volume

> **Важно:** если `credentials.json` отсутствует в volume, настройка
> запросится при каждом старте контейнера.

### 4. Переменные окружения

| Переменная | Описание | Значение по умолчанию |
|------------|----------|-----------------------|
| `SECURE_COOKIES` | Устанавливает флаг `Secure` на session cookie | `false` |
| `CLOUDFLARE_TUNNEL_TOKEN` | Токен для постоянного туннеля Cloudflare | — |

Для HTTPS-деплоя (через Cloudflare Tunnel или обратный прокси) обязательно
установите `SECURE_COOKIES=true`:

```yaml
# docker-compose.yml → services.billboard.environment
- SECURE_COOKIES=true
```

### 5. Настройка геолокации для погоды

Координаты по умолчанию — **49.95, 82.63** (Восточный Казахстан).
Изменить можно через API после авторизации:

```bash
curl -X POST http://localhost:8000/api/config \
  -H "Content-Type: application/json" \
  -b "session_id=<ваш_токен>" \
  -d '{
    "queue": [{"type": "weather"}, {"type": "video", "filename": "ad.mp4"}],
    "weather_duration": 30,
    "location": {"lat": 51.18, "lon": 71.45},
    "timezone": "Asia/Almaty"
  }'
```

### 6. Публичный доступ через Cloudflare Tunnel

**Временная ссылка** (без аккаунта Cloudflare):
```bash
docker compose --profile tunnel up -d
docker logs cloudflared  # URL появится в логах
```

**Постоянный домен** (нужен аккаунт Cloudflare Zero Trust):
```bash
# 1. Cloudflare Dashboard → Zero Trust → Networks → Tunnels → Create tunnel
# 2. Скопируйте токен и запустите:
CLOUDFLARE_TUNNEL_TOKEN=eyJ... docker compose --profile tunnel-token up -d
```

При использовании туннеля включите `SECURE_COOKIES=true` — соединение
проходит через HTTPS.

---

## API Reference

| Метод | Путь | Авторизация | Описание |
|-------|------|-------------|----------|
| `GET` | `/api/config` | Нет | Текущая конфигурация |
| `POST` | `/api/config` | Да | Сохранить конфиг + broadcast WS |
| `GET` | `/api/videos` | Да | Список загруженных видео |
| `POST` | `/api/upload` | Да | Загрузить видеофайл |
| `DELETE` | `/api/video/{name}` | Да | Удалить видеофайл |
| `PATCH` | `/api/video/{name}` | Да | Переименовать (обновляет очередь) |
| `GET` | `/api/currencies` | Нет | Курсы USD/EUR/RUB (НБ РК) |
| `GET` | `/api/auth/setup` | Нет | Генерация QR-кода TOTP |
| `POST` | `/api/auth/setup` | Нет | Сохранить пароль + TOTP |
| `POST` | `/api/auth/login` | Нет | Шаг 1: проверка пароля |
| `POST` | `/api/auth/totp` | Нет | Шаг 2: проверка TOTP |
| `POST` | `/api/auth/logout` | Нет | Выход, удаление сессии |
| `WS` | `/ws` | Нет | Подписка на события конфига |

---

## Безопасность

- **Argon2id** с параметрами по умолчанию (time=3, memory=65536, parallelism=4)
- **Брутфорс-защита**: блокировка IP на 15 минут после 5 неудачных попыток
- **Path-traversal защита**: `Path(filename).name` при загрузке и удалении файлов
- **HttpOnly + SameSite=Strict** session cookies
- **Скользящий TTL сессии**: 8 часов, продлевается при каждом запросе
- **TOTP**: окно проверки ±1 шаг (±30 сек) для учёта рассинхрона часов

---

## Deliverables & Links

*Soon...*
