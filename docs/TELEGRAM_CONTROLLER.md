# Необязательный Telegram-пульт

Контроллер — дополнительный компонент AI TEAM. Без отдельной настройки и ручного запуска он не обращается к Telegram API.

## Настройка

1. Создай отдельного бота через BotFather.
2. Узнай собственный числовой Telegram ID.
3. Запусти `python scripts/configure_telegram.py`.
4. Введи токен через скрытый prompt и Telegram ID. Конфигуратор создаст `XDG_CONFIG_HOME/ai-team/telegram-controller.json` с правами `600`.
5. Из каталога целевого Git-проекта запусти абсолютный путь к `scripts/ai-team-telegram` из каталога установки AI TEAM (например, `~/ai-team/scripts/ai-team-telegram`). Обёртка запускает контроллер из установки AI TEAM и передаёт целевой проект отдельно через `--root`. Не запускай `python -m ai_team.telegram_controller` из целевого проекта: там может находиться одноимённый пакет.

Не добавляй бота в группы. Разрешён только личный чат настроенного владельца. Не передавай конфигурационный JSON в чаты, логи, отчёты или Git.

Для остановки используй `Ctrl+C`. Контроллер удерживает межпроцессную блокировку: второй экземпляр с тем же профилем состояния не начнёт конкурирующий long polling. Восстановление незавершённых заданий выполняется только после захвата этой блокировки, поэтому второй экземпляр не пометит работу первого как прерванную. При временных ошибках Telegram API он повторяет подключение с ограниченной экспоненциальной задержкой и учитывает `retry_after` при HTTP 429. Повреждённый offset не сбрасывается автоматически, чтобы не вызвать повторную обработку старых команд.

## Запуск 24/7 на Android / Termux

Для ручного запуска:

```bash
cd ~/ai-team
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
./scripts/ai-team-telegram
```

Для автозапуска после перезагрузки установи приложение **Termux:Boot** из того же источника, что и Termux. Затем создай boot-скрипт:

```bash
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/ai-team-telegram <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
mkdir -p "$HOME/.local/state/ai-team"
cd "$HOME/ai-team"
export AI_TEAM_PROJECT_ROOT="$HOME/ai-team"
exec "$HOME/ai-team/scripts/ai-team-telegram" \
  >> "$HOME/.local/state/ai-team/telegram-controller.log" 2>&1
EOF
chmod 700 ~/.termux/boot/ai-team-telegram
```

Открой Termux:Boot один раз после установки и разреши автозапуск. Для работы в фоне отключи оптимизацию батареи для Termux и Termux:Boot. На Android производитель устройства всё равно может принудительно остановить фоновые процессы; абсолютную непрерывную работу 24/7 сама ОС не гарантирует. При запуске из boot-скрипта целевой проект по умолчанию — `~/ai-team`; другой путь укажи в `AI_TEAM_PROJECT_ROOT`.

Команды, которые выполняют или применяют изменения, сохраняют отдельное подтверждение.
