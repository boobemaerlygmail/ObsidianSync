# Круглосуточный таймер напоминаний 24/7 (Cloudflare Workers Free)

Позволяет получать напоминания Telegram (05:50, -3ч / -1ч / -10м, вс 21:00) даже при выключенном ПК.
Пока `CF_REMINDER_URL` не задан в `C:\ObsidianSync\.env`, напоминания отправляет локальный 1-минутный тик Windows. Как только вы зададите `CF_REMINDER_URL` и `CF_REMINDER_KEY`, локальный ПК автоматически начнет выгружать `schedule.json` в Cloudflare и отключит локальную отправку (исключая дубли).

## Шаги развертывания (5 минут)
1. Установите Node.js LTS и выполните в `C:\ObsidianSync\cloudflare_worker`: `npx wrangler login`
2. Создайте KV-хранилище: `npx wrangler kv namespace create REMINDERS_KV` и вставьте полученный `id` в `wrangler.toml`.
3. Задайте 3 секрета через CLI (в код не попадают):
   - `npx wrangler secret put TG_BOT_TOKEN`
   - `npx wrangler secret put TG_ALLOWED_CHAT_ID`
   - `npx wrangler secret put SCHEDULE_API_KEY` (сгенерируйте случайный ключ 32+ символа)
4. Опубликуйте воркер: `npx wrangler deploy` -> получите URL `https://obsidian-reminders-24x7.<аккаунт>.workers.dev`.
5. Добавьте в `C:\ObsidianSync\.env` две строки:
   - `CF_REMINDER_URL=https://obsidian-reminders-24x7.<аккаунт>.workers.dev`
   - `CF_REMINDER_KEY=<ваш SCHEDULE_API_KEY>`
