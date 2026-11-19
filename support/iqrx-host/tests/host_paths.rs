//! Exercise argument preservation and replacement of an existing config on each OS.
use std::io::Write;
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

#[test]
fn cli_and_console_preserve_spaces_and_save_existing_config() {
    let directory = std::env::temp_dir().join(format!(
        "radarhost paths {} {}",
        std::process::id(),
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()
    ));
    std::fs::create_dir(&directory).unwrap();
    let config = directory.join("board settings");
    // These unattached identities allow testing without opening a serial port.
    std::fs::write(
        &config,
        "[receiver one]\nrole = rx\nid = nonexistent-test-board-one\n\n\
         [receiver two]\nrole = rx\nid = nonexistent-test-board-two\n",
    ).unwrap();
    // Allow a cross-built test bundle to select its deployed executable.
    let binary = std::env::var_os("RADARHOST_TEST_BINARY")
        .unwrap_or_else(|| env!("CARGO_BIN_EXE_radarhost").into());
    let output = Command::new(&binary)
        .env("RADARHOST_CONFIG", &config)
        .args(["remove", "receiver one"])
        .output().unwrap();
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    let remaining = std::fs::read_to_string(&config).unwrap();
    assert!(!remaining.contains("receiver one"));
    assert!(remaining.contains("receiver two"));

    let mut console = Command::new(&binary)
        .env("RADARHOST_CONFIG", &config)
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().unwrap();
    console.stdin.take().unwrap().write_all(b"remove \"receiver two\"\nquit\n").unwrap();
    let output = console.wait_with_output().unwrap();
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    assert_eq!(std::fs::read_to_string(&config).unwrap(), "");
    assert!(!config.with_extension("partial").exists());
    std::fs::remove_dir_all(directory).unwrap();
}
