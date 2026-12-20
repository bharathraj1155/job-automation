# Job application bot

Finds jobs on LinkedIn (Easy Apply), Naukri, Foundit and Indeed, filters them with your rules,
and applies automatically, unattended. It starts by itself when you log in to Windows.

## How it runs

- `install_startup.ps1` put `JobBot.cmd` in your Windows Startup folder. At every logon it runs
  `run_all.ps1`, which starts one loop (`jobbot loop all`) that takes the sites in turn, one at a
  time (hidden console, one visible Brave window). Running five site loops at once made the
  8 GB laptop page and flicker. Remove it with `powershell -File install_startup.ps1 -Remove`.
- Each cycle, for the next site in turn: re-queue jobs whose questions now have answers and
  failed jobs (up to 3 tries), search, apply within the daily limit in `config/rules.yaml`,
  write `data/report.html`, then pause 10-20 min before the next site. A single site can still
  be looped on its own with `jobbot loop <site>`.
- Unattended: CAPTCHAs, OTPs and "verify you are human" pages are never bypassed; that site or
  job is skipped and retried in a later cycle. Indeed is often blocked by Cloudflare this way.
- New form questions: answered from `profile.yaml` / `answers.yaml`; otherwise asked to Claude
  (Claude Code on this PC) with your profile as the only facts, and saved to `answers.yaml`
  marked "automatically by Claude" so you can check them. Personal facts it cannot know are
  left for you (listed in the report).
- Logged out: the bot logs back in with the password stored in Windows Credential Manager.
  A site that asks for an OTP is skipped until you run `login <site>`.

## One-time setup

```
.venv\Scripts\python -m jobbot set-login linkedin      # then naukri, foundit (typed by you, hidden)
.venv\Scripts\python -m jobbot test-login linkedin     # logs in from an empty profile to check it
<claude.exe> setup-token                               # creates a long-lived Claude token
.venv\Scripts\python -m jobbot set-claude-token        # paste it (hidden)
.venv\Scripts\python -m jobbot test-claude
```

## Files you edit

| File | What it holds |
|---|---|
| `config/profile.yaml` | Your details, skills with years (from your projects), standard answers |
| `config/rules.yaml` | Search keywords, match rules, daily limits, delays |
| `config/answers.yaml` | Answers to other questions; Claude's answers are added here, marked |

## Commands

```
.venv\Scripts\python -m jobbot report          # rewrite data/report.html now
.venv\Scripts\python -m jobbot status          # jobs by status, today's limits
.venv\Scripts\python -m jobbot questions       # questions waiting for your answer
.venv\Scripts\python -m jobbot jobs manual --urls   # jobs to apply to yourself (company sites)
.venv\Scripts\python -m jobbot run linkedin --dry-run --max 3   # fill forms up to Submit, send nothing
.venv\Scripts\python -m jobbot login naukri    # log in by hand (sites have their own profile copies)
.venv\Scripts\python -m jobbot doctor          # check config, resume, database
.venv\Scripts\python -m pytest -q              # tests
```

## Notes

- Brave profiles: one copy per site in `data/brave_profile_<site>` so sites run side by side.
- Naukri and Foundit block hidden (headless) browsers, so the Brave windows are visible.
- The PC must be on and logged in for the bot to run.
- `data/` holds login sessions and job history. Don't share it.
