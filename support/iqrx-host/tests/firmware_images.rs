//! Offline check of the exact RAM images embedded by radarhost's build script.
//! Run explicitly after supplying RAM .bin images or building firmware with esptool:
//! cargo test --test firmware_images -- --ignored --nocapture

use iqrx_host::image_segments;

#[test]
#[ignore = "requires tx-spi/rx-spi RAM images, or ESP ELFs and esptool"]
fn embedded_ram_images_fit_loader_contract() {
    for (name, image) in [
        (
            "tx-spi",
            include_bytes!(concat!(env!("OUT_DIR"), "/tx-spi.bin")).as_slice(),
        ),
        (
            "rx-spi",
            include_bytes!(concat!(env!("OUT_DIR"), "/rx-spi.bin")).as_slice(),
        ),
    ] {
        assert!(!image.is_empty(), "{name}: firmware was not embedded");
        let (segments, entry) = image_segments(image).expect("host must parse its embedded image");
        assert!(!segments.is_empty(), "{name}: missing RAM segments");
        assert!(
            segments.iter().any(|(address, data)| {
                (0x4037_8000..0x403E_0000).contains(address)
                    && entry >= *address
                    && u64::from(entry) < u64::from(*address) + data.len() as u64
            }),
            "{name}: entry {entry:#x} is outside loaded executable RAM"
        );

        let mut checksum = 0xef;
        let mut offset = 24;
        let mut payload_bytes = 0;
        for (address, data) in &segments {
            assert!(!data.is_empty(), "{name}: empty load segment");
            for (index, chunk) in data.chunks(4096).enumerate() {
                let load_address = address.checked_add((index * 4096) as u32).unwrap();
                // Match spi-loader's target contract, including the IRAM/DRAM
                // physical alias and the loader's own live memory exclusion.
                let destination = match load_address {
                    0x4037_8000..0x403E_0000 => load_address - 0x6f_0000,
                    0x3FC8_8000..0x3FD0_0000 | 0x600F_E000..0x6010_0000 => load_address,
                    _ => panic!("{name}: unsupported load address {load_address:#x}"),
                };
                let end = destination.checked_add(chunk.len() as u32).unwrap();
                assert!(
                    (destination >= 0x3FC8_8000 && end <= 0x3FD0_0000)
                        || (destination >= 0x600F_E000 && end <= 0x6010_0000),
                    "{name}: load chunk crosses a supported RAM boundary"
                );
                assert!(
                    destination >= 0x3FCC_9000 || end <= 0x3FCB_8000,
                    "{name}: load chunk overlaps the running SPI loader"
                );
            }
            checksum = data.iter().fold(checksum, |sum, byte| sum ^ byte);
            offset += 8 + data.len();
            payload_bytes += data.len();
        }
        // ESP RAM image checksum follows zero padding, in the final byte of
        // a 16-byte block; RAM-only images do not append a SHA-256 digest.
        let checksum_offset = offset | 15;
        assert_eq!(
            image.len(),
            checksum_offset + 1,
            "{name}: unexpected image tail"
        );
        assert_eq!(
            image[checksum_offset], checksum,
            "{name}: invalid ESP checksum"
        );
        println!(
            "{name}: {} bytes, {} segments, {payload_bytes} load bytes, entry {entry:#x}; checksum and loader ranges valid",
            image.len(),
            segments.len()
        );
    }
}
