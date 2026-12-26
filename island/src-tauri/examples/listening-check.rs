//! Standalone Windows voice diagnostics. Build after the production frontend.
#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

fn main() {
    onionmint_island_lib::run_listening_check();
}
