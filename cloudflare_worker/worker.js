// Cloudflare Workers Free: круглосуточный таймер напоминаний 24/7 для ObsidianSync v7.0
// Секреты задаются строго через wrangler secret put: TG_BOT_TOKEN, TG_ALLOWED_CHAT_ID, SCHEDULE_API_KEY
// KV binding: REMINDERS_KV

async function sendTelegram(env, text) {
  const url = `https://api.telegram.org/bot${env.TG_BOT_TOKEN}/sendMessage`;
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: Number(env.TG_ALLOWED_CHAT_ID),
      text: String(text || "").slice(0, 4000),
    }),
  });
  return resp.ok;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true, now_ts: Math.floor(Date.now() / 1000) }), {
        headers: { "Content-Type": "application/json" },
      });
    }
    const auth = request.headers.get("Authorization") || "";
    if (!env.SCHEDULE_API_KEY || auth !== `Bearer ${env.SCHEDULE_API_KEY}`) {
      return new Response("Unauthorized", { status: 401 });
    }
    if (request.method === "POST" && url.pathname === "/schedule") {
      const raw = await request.text();
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed.events)) {
        return new Response("Bad schedule payload", { status: 400 });
      }
      await env.REMINDERS_KV.put("schedule", raw);
      return new Response(JSON.stringify({ ok: true, count: parsed.events.length }), {
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response("Not Found", { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    const rawSched = await env.REMINDERS_KV.get("schedule");
    if (!rawSched) return;
    let events = [];
    try {
      events = JSON.parse(rawSched).events || [];
    } catch {
      return;
    }
    const nowTs = Math.floor(Date.now() / 1000);
    const due = events.filter((ev) => ev.fire_at_ts <= nowTs && nowTs <= ev.expire_at_ts);
    if (due.length === 0) return;

    const rawSent = await env.REMINDERS_KV.get("sent");
    const sent = rawSent ? JSON.parse(rawSent) : {};
    let changed = false;

    for (const ev of due) {
      if (sent[ev.id]) continue;
      const ok = await sendTelegram(env, ev.text);
      if (ok) {
        sent[ev.id] = nowTs;
        changed = true;
      }
    }

    if (changed) {
      const cutoff = nowTs - 45 * 86400;
      const pruned = {};
      for (const [k, ts] of Object.entries(sent)) {
        if (Number(ts) >= cutoff) pruned[k] = ts;
      }
      await env.REMINDERS_KV.put("sent", JSON.stringify(pruned));
    }
  },
};
