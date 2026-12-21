# ChakraOps local quick-start (Windows)

Canonical directory:

```text
C:\Users\swap2\NEEWA-Personal\projects\ChakraOps
```

Do not use `C:\Development\Workspace\ChakraOps` unless it is this same checkout (that path was an empty non-git folder during the 2026-12-17 restore).

## Commands (from repo root)

```powershell
powershell -NoProfile -File .\chakra.ps1 setup
powershell -NoProfile -File .\chakra.ps1 start
powershell -NoProfile -File .\chakra.ps1 status
powershell -NoProfile -File .\chakra.ps1 stop
powershell -NoProfile -File .\chakra.ps1 test
```

## URLs (loopback only)

- Frontend: http://127.0.0.1:18873
- Backend: http://127.0.0.1:18800
- Health: http://127.0.0.1:18800/api/healthz

## ORATS credentials (secure local entry)

1. Open `backend\.env` in a local editor (never commit it; never paste the token into chat).
2. Set `ORATS_API_TOKEN=` to your existing ORATS token.
3. Keep fail-closed scheduler keys as in `backend\.env.example` (`CHAKRAOPS_SCHEDULER_ENABLED=false`, legacy/opt-in/nightly/EOD flags false).
4. Restart with `.\chakra.ps1 stop` then `.\chakra.ps1 start`.

Optional AI/TTS/Slack/broker OAuth keys are not required to boot the core app. Broker writes stay off; trading is manual.

## Decision kits / flowcharts

Operator checkoff diagrams for Stage-1/Stage-2 options, shares, scoring bands, and alerts:

- [OPERATOR_DECISION_FLOWCHARTS.md](./OPERATOR_DECISION_FLOWCHARTS.md)
