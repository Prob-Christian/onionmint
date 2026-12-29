"""OnionMint 3-Controller Planner + Grounder Computer-Use Engine.

Architecture inspired by NVIDIA/NOCA (Apache-2.0) and simular-ai/Agent-S (Apache-2.0):
  - Controller 1: terminal_use (deterministic OS, files, spreadsheets, volume, shell)
  - Controller 2: browser_use  (Playwright CDP DOM snapshots + element-ID interaction)
  - Controller 3: computer_use (Windows UIA + NOCA freshness check + Vision Grounder)
  - Planner + Verifier routed 100% through OnionMint pooled local GPUs (localhost:11442..11449)
  - Live step HUD & Allow [Y] / Deny [N] approvals via OnionMint Island (127.0.0.1:17442)
"""
