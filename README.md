# CHEV AUTOMATION

Telegram booking bot backend. Application source: bot/. Database schema snapshot: supabase/schema.sql.

## AI profile setup

The admin `/create` flow uses the OpenAI Chat Completions API to extract project details from forwarded or pasted free-form Telegram messages. Configure `OPENAI_API_KEY` on the Render web service. Optional `OPENAI_MODEL` defaults to `gpt-4.1-mini`. The blogger activates the project with a one-time deep link; after activation, the bot sends their customer booking link and routes new-booking notifications to that Telegram account. If an `owner_username` was extracted, activation is accepted only from that Telegram username.
