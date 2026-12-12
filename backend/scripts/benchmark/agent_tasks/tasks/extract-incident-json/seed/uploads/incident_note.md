# Synthetic Incident Note: INC-2026-041 (Synthetic Data)

This document contains synthetic incident data created for offline benchmark evaluation.

## 09:15 UTC - Initial Triage

On-call engineer Maya Lin opened ticket INC-2026-041 with initial severity SEV-1
after error alerts fired on `auth-proxy`. Early dashboard estimates suggested 42
affected accounts and an initial downtime estimate of 35 minutes.

## 09:42 UTC - Investigation

Engineering traced the error spike to stale entries in `token-cache` rather than
a regression in `auth-proxy`. Flushing `token-cache` restored full service at
09:37 UTC.

## 10:05 UTC - Final Post-Incident Update

Post-incident verification confirmed the final figures for INC-2026-041:

- Root-cause service: `token-cache` (superseded initial attribution to `auth-proxy`)
- Final severity: `SEV-2` (downgraded from SEV-1)
- Confirmed affected accounts: 18 (the earlier figure of 42 included internal test probes)
- Confirmed downtime minutes: 22
- Follow-up owner: `priya.nair`
- Resolved: yes
