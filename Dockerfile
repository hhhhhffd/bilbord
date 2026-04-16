# Базовый образ — Python 3.11 slim
FROM python:3.11-slim

# Рабочая директория внутри контейнера
WORKDIR /app

# Копируем файл зависимостей и устанавливаем пакеты
# (отдельным слоем — для кэширования при сборке)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем исходный код проекта
COPY . .

# Создаём директории для медиафайлов и иконок погоды,
# если они отсутствуют (например, при сборке без volumes)
RUN mkdir -p media/videos static/weather-icons

# Открываем порт приложения
EXPOSE 8000

# Запуск FastAPI через uvicorn
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
