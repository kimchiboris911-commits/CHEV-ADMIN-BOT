# CHEV AUTOMATION

Telegram booking bot backend. Application source: bot/. Database schema snapshot: supabase/schema.sql.

## Profile creation scenarios

The admin `/create` flow offers four deterministic templates: blogger/expert, business/company, specialist, and custom. Each template has tailored prompts, greeting copy, and customer-facing booking wording. No external AI API key is required. Parsed project settings are stored on the business profile, including its `scenario_type`.
