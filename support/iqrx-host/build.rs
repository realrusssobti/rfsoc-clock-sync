//! Copies prebuilt RAM images or converts tx-spi/rx-spi ELFs into OUT_DIR, so
//! that `radarhost` carries its firmware and a Pi needs neither the firmware
//! tree nor esptool. Without a built firmware the images are left empty and
//! `radarhost` says so when asked to load one.

use std::path::{Path, PathBuf};
use std::process::Command;

fn main() {
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    println!("cargo:rerun-if-env-changed=RADARHOST_FIRMWARE");
    let firmware = std::env::var("RADARHOST_FIRMWARE").map(PathBuf::from).unwrap_or_else(|_| {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../firmware/target/xtensa-esp32s3-none-elf/release")
    });
    for bin in ["tx-spi", "rx-spi"] {
        let elf = firmware.join(bin);
        let image = out.join(format!("{bin}.bin"));
        println!("cargo:rerun-if-changed={}", elf.display());
        let prebuilt = firmware.join(format!("{bin}.bin"));
        println!("cargo:rerun-if-changed={}", prebuilt.display());
        let converted = if prebuilt.exists() {
            std::fs::copy(&prebuilt, &image).expect("copying prebuilt RAM image");
            true
        } else {
            elf.exists()
                && Command::new("esptool")
                    .args(["--chip", "esp32s3", "elf2image", "--ram-only-header", "-o"])
                    .arg(&image)
                    .arg(&elf)
                    .stdout(std::process::Stdio::null())
                    .status()
                    .is_ok_and(|s| s.success())
        };
        if !converted {
            println!("cargo:warning={bin} not embedded: provide RAM .bin images via RADARHOST_FIRMWARE, or build firmware/ with esptool on PATH");
            std::fs::write(&image, []).unwrap();
        }
    }
}
