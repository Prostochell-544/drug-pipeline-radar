"""Корпоративные хуки после еженедельного запуска (Этап 2).

* ``WebhookHook`` — JSON-сводка о новых кандидатах и изменениях приоритета на URL
  (Telegram-бот, Mattermost, MS Teams, Bitrix24, n8n); адрес и токен — из окружения
  (``RADAR_WEBHOOK_URL``, ``RADAR_WEBHOOK_TOKEN``).
* ``FileDropHook`` — копия свежего ``.xlsx`` и ``.md``-выпуска в сетевую папку
  (``RADAR_FILEDROP_DIR``).
* ``SmtpHook`` — опциональная рассылка.
"""
