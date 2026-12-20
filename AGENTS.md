# Notes for AI assistants

- **Operating cloud-desk for a user** (desktops, storage, image, experiments, costs): follow
  [.claude/skills/cloud-desk/SKILL.md](.claude/skills/cloud-desk/SKILL.md); details in
  [reference.md](.claude/skills/cloud-desk/reference.md). Commands create billed cloud resources: confirm with
  the user before anything that spends money or deletes data.
- **Changing the code**: layout is in the README's *Project layout*. Run `pytest` and
  `ruff check . && ruff format --check .` before finishing; tests use a fake `gcloud` and need no cloud access.
- Never print or commit `.env` or `.state/`.
