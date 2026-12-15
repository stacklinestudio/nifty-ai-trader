# AI System

Primary provider: **Anthropic**, model `claude-haiku-4-5-20251001` (`AI_PROVIDER`, `AI_MODEL`), called over HTTPS
with a 15 s timeout and `max_tokens=1024`. `AIProvider` is an interface with an explicit unavailable default;
`AIRouter` validates structured `AIAnalysis` and caches unchanged fact sets. AI receives summarized facts only at
controlled research/post-trade points. It never receives execution authority, arbitrary-code capability, or a path
around the risk engine. AI failures and timeouts are isolated: deterministic trading and risk continue.

Opt-in only (never automatic, never per trade event): `learning-analysis --ai`, `learning-multi-review --ai`
(at most 4 calls; same-model reviews are labelled ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW, never independent
corroboration), `strategy-research --ai` (one interpretation call; cannot change a classification). Retrieved
knowledge notes and AI outputs are untrusted data, framed and escaped; AI text never becomes canonical evidence.
