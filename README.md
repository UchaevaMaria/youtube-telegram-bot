# YouTube Telegram Bot

Бот скачивает собственные или разрешённые к скачиванию видео YouTube. Поддерживает обычные ссылки, `youtu.be` и Shorts. В чате можно выбрать MP4 до 360p, MP4 до 720p или MP3.

## Запуск в Windows и PyCharm

1. Распакуй архив и открой папку с `bot.py` в PyCharm. Используй Python 3.11 или новее. Если у тебя уже есть рабочий `.env`, скопируй его в новую папку рядом с `bot.py`. При первом запуске создай `.env` из `.env.example` и впиши токен от `@BotFather`.
2. Установи Deno и FFmpeg, если их ещё нет.

   ```powershell
   winget install -e --id DenoLand.Deno
   winget install -e --id Gyan.FFmpeg
   ```

   Вместо Deno подойдёт уже установленный Node.js 22+. После установки перезапусти PyCharm. Проверь `deno --version` (или `node --version`), `ffmpeg -version` и `ffprobe -version` в новом терминале.

3. Останови старый процесс бота, если он запущен с тем же токеном. В терминале нового проекта выполни:

   ```powershell
   python -m pip install -U -r requirements.txt
   python bot.py
   ```

4. Отправь ссылку боту в личном чате и выбери формат.



## Развёртывание на Bothost с Dockerfile

В проект добавлен Dockerfile, который устанавливает FFmpeg, Deno и Python-зависимости. В настройках Bothost включи «Использовать собственный Dockerfile», затем сделай повторный деплой. Точку запуска задаёт команда CMD python bot.py. Файл cookies.txt исключён из Docker-сборки и загружается отдельно в /app/data/cookies.txt.
