# Design Assistant: event-driven Telegram delivery
Separate free Worker and queue, not shared with Job Tracker. Configure Worker
secrets TELEGRAM_SECRET (random base64url 32 bytes), FORWARD_SECRET (another
random base64url 32 bytes), QUEUE_KEY (independent 32 bytes AES-256-GCM key).
Render stores GATEWAY_WEBHOOK_URL (Worker /telegram), GATEWAY_TELEGRAM_SECRET,
and GATEWAY_FORWARD_HASH (SHA-256 hex of FORWARD_SECRET). Never copy BOT_TOKEN,
Upstash credentials, or client files into the Worker. Keep queue and dead-letter
retention at the free-plan minimum/default; never expose or log payloads.

Only authenticated Telegram updates go to the queue. The Worker processes
metadata in memory and stores authenticated ciphertext with a fresh nonce.
The backend maintains access controls and durable update-ID deduplication
in the existing Redis. Actual client media file bytes and Mini App endpoints
continue along their existing paths. No cron or scheduled keepalive is used. Each queued update is delivered by one authenticated POST; the same endpoint returns 503 until ready. The first retry waits five seconds, subsequent retries keep the existing bounded backoff. The queue retains ordering and Redis replay protection.
Cloudflare is a processor, not end-to-end encryption against Cloudflare.

Deploy Worker and bind both queues before setting Render variables.
Verify Worker /health, warm Telegram /start, then a cold /start without
touching Render first. During rollback, drain the queue first, remove
GATEWAY_WEBHOOK_URL and set WEBHOOK_PREVIOUS_URL to the exact Worker URL,
deploy, and confirm the direct webhook. Do not purge pending updates.
