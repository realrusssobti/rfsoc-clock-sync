//! espload: loads an ESP32-S3 RAM image through the STM32 on the master
//! board, instead of through the ESP's own USB port.
//!
//! The ESP runs `spi-loader` from flash (installed once with espflash). This
//! tool asks the STM (firmware: ../../stm-link) to reset the ESP into it,
//! then sends the image's segments over the STM's SPI link in 4 KB frames
//! and starts the entry point. The image comes from `esptool elf2image
//! --ram-only-header`, exactly what `load-ram.sh` gives the ROM loader.
//!
//!   espload -p /dev/serial/by-id/usb-wcsng_eSpDR_STM32_link_* firmware.elf

use std::path::PathBuf;

use anyhow::Result;
use clap::Parser;

#[derive(Parser)]
#[command(about = "Load an ESP32-S3 RAM image through the master board's STM32")]
struct Args {
    /// The STM32's USB serial port.
    #[arg(short, long, env = "STM")]
    port: String,
    /// Firmware ELF, linked for RAM.
    elf: PathBuf,
}

fn main() -> Result<()> {
    let args = Args::parse();
    let image = iqrx_host::elf_to_image(&args.elf)?;
    // Stops any stream the STM is forwarding and drains what was in flight.
    let mut port = iqrx_host::open_stm(&args.port)?;
    println!("{}", iqrx_host::load_image(&mut *port, &image)?);
    Ok(())
}
