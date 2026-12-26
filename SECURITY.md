# Security Policy

## Reporting a Vulnerability

If you discover a security or privacy issue in OnionMint Tray, OnionMint Island, the worker scripts, or OnionMint OS, please open a private security advisory on this repository or report it via https://onionmint.com/privacy.

## Enforced Client Privacy Invariants

1. **Fail-closed local files:** Attached local documents in OnionMint Island require a local/LAN worker and fail closed with HTTP `403` rather than forwarding over the internet.
2. **Route generation pinning:** Requests include `X-OnionMint-Route-Generation` and reject with HTTP `409` if the user's route changed (preventing silent fallback from a private Friend Room to the public pool).
3. **Amnesic OnionMint OS:** Read-only SquashFS + volatile tmpfs, `swapoff -a`, `Storage=volatile`, and fail-closed `nftables` firewall (SSH disabled by default).
4. **Zero-upload OS ISO configuration:** Pre-configured ISOs on `https://onionmint.com/os` are patched locally in the user's browser; Wi-Fi credentials and account keys are never transmitted to OnionMint servers.
