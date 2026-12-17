#!/usr/bin/env bash
# Example custom cron script.
# Copy to /workspace/work/scripts/ (inside the claude-work volume), chmod +x,
# and reference it from crontab:
#   0 9 * * * /workspace/work/scripts/splunk-errors-report.sh >> /workspace/work/logs/cron.log 2>&1
set -euo pipefail

# claude-ask loads ~/.assistant/env and cd's to /workspace before running Claude.
/usr/local/bin/claude-ask "Проверь в Splunk ошибки за последние 24 часа (index=main level=ERROR). Сделай краткую сводку: сколько ошибок, топ сервисов/хостов, самые частые сообщения. Отправь сводку в Slack в канал по умолчанию через slack_post_message. Если ошибок нет — напиши одну строку, что всё чисто."
