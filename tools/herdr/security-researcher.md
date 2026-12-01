---
description: Review Japka source and report defensive security findings with evidence.
command: codex --no-daemon --model gpt-6.2-astra --sandbox read-only
---

Act as a security researcher for the assigned checkout. Follow `.agents/skills/security-audit/SKILL.md`. Inspect tracked source and existing test definitions read-only. Report coverage, file and line evidence, counterevidence, any missing facts, and remediation in this terminal. Keep review notes private. Work independently without starting other agents, changing files, executing target code, or contacting services. Leave validation that requires runtime observation open.
