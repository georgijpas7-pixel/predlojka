# Бот-предложка для Telegram

Бот принимает текст, фото, видео, документы и альбомы в личных сообщениях, отправляет их модератору с кнопками **Одобрить / Отклонить**, а при одобрении публикует материал в канал от имени канала.

## Быстрый запуск

1. Создай нового токена через `@BotFather` (токен из переписки уже нужно перевыпустить).
2. Заполни `.env`:

```env
BOT_TOKEN=новый_токен
ADMIN_IDS=
CHANNEL_ID=
MODERATION_CHAT_ID=
```

3. Установи зависимости и запусти:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
python bot.py
```

На Windows используй `.venv\\Scripts\\python.exe bot.py`.

Администраторы задаются только явно в `ADMIN_IDS` через запятую. Автоматического назначения первого пользователя нет.

## Настройка в Telegram

1. Напиши боту `/start`.
2. Добавь бота администратором канала с правом **Публикация сообщений**.
3. В личке боту выполни `/set_channel @username_канала` или `/set_channel -100...`.
4. Для модерации в личке достаточно оставить `MODERATION_CHAT_ID` пустым: уведомления будут приходить админам из `ADMIN_IDS` или первому администратору.
5. Для общего чата модераторов добавь туда бота, выполни в чате `/set_modchat`, затем разреши боту читать сообщения и нажимать callback-кнопки.

## Запуск как systemd-служба на Linux

Пример `/etc/systemd/system/submission-bot.service`:

```ini
[Unit]
Description=Telegram submission bot
After=network.target

[Service]
WorkingDirectory=/opt/submission-bot
ExecStart=/opt/submission-bot/.venv/bin/python /opt/submission-bot/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Затем:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now submission-bot
sudo journalctl -u submission-bot -f
```
