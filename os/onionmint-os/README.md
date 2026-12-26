# OnionMint OS — Headless Amnesic AI Compute Appliance (x86_64)

**OnionMint OS** is a minimal, privacy-hardened Debian 12 live Linux image built to turn **old Chromebooks, spare laptops, and mini PCs** into quiet, closed-lid AI cluster nodes.

## Why Flash OnionMint OS?
- **+50% More Usable Model RAM on 4 GB Chromebooks:** Stock ChromeOS + Crostini consumes ~1.4–1.7 GB of RAM. OnionMint OS runs headless with no desktop GUI, no browser, and no VM (~110–145 MB footprint), reclaiming **~3.7–3.8 GB usable RAM** on a 4 GB Chromebook (**~37–38 GB across 10 Chromebooks**).
- **Amnesic / Zero-Trace Runtime:** Boots from a read-only SquashFS filesystem with a volatile RAM overlay (`Storage=volatile`, swap disabled, core dumps disabled). Unplugging power leaves zero prompts, keys, or logs on internal storage.
- **Fail-Closed Privacy Firewall (`nftables`):**
  - Default `DROP` on all inbound traffic except private RFC1918 LAN ports (`11490`, `50052`).
  - SSH is **disabled by default** (only enabled with `ENABLE_SSH=1` + explicit `SSH_PUBKEY`).
  - Strict **`ONIONMINT_LAN_ONLY=1`** mode drops all outbound non-LAN traffic for air-gapped home clusters.
  - Optional **`ONIONMINT_USE_TOR=1`** routes coordinator signaling through local Tor SOCKS5 (`127.0.0.1:9050`).
- **Closed-Lid Blade-Server Mode:** `HandleLidSwitch=ignore` + automatic screen blanking & backlight off let you close the lids and stack old laptops on a shelf.

## Quick Start (3 Steps)
1. **Download `OnionMintOS-x86_64.iso`** from https://onionmint.com/os and flash it to any 4 GB+ USB drive using Rufus or BalenaEtcher.
2. **Generate `onionmint.conf` locally in your browser** at https://onionmint.com/os (your Wi-Fi password and 16-digit key never leave your browser) and copy it onto a FAT32 USB partition (or a second tiny USB stick).
3. **Boot from USB:**
   - **Old Windows/Linux laptops & mini PCs:** Press F12 / Esc / Del at boot and select the USB drive.
   - **Chromebooks:** Enable Developer Mode + run MrChromebox `RW_LEGACY` (no screwdriver required), then press **`Ctrl+L`** at the white boot screen to boot from USB without erasing ChromeOS.

## Build Reproducibly Yourself
```bash
sudo bash os/onionmint-os/build-iso.sh dist/OnionMintOS-x86_64.iso
```
