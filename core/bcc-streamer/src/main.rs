#[cfg(windows)]
mod capture;
#[cfg(windows)]
mod encoder;
mod geometry;
mod protocol;
#[cfg(windows)]
mod selftest;
#[cfg(target_os = "macos")]
mod macos;
mod streamer;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        #[cfg(windows)]
        Some("--selftest-capture") => {
            let out = args.get(2).cloned().unwrap_or_else(|| "capture.pgm".into());
            if let Err(e) = selftest::capture(&out) {
                eprintln!("capture self-test failed: {e:?}");
                std::process::exit(1);
            }
        }
        #[cfg(windows)]
        Some("--selftest-encode") => {
            let out = args.get(2).cloned().unwrap_or_else(|| "capture.h264".into());
            let seconds = args.get(3).and_then(|s| s.parse().ok()).unwrap_or(5);
            if let Err(e) = selftest::encode(&out, seconds) {
                eprintln!("encode self-test failed: {e:?}");
                std::process::exit(1);
            }
        }
        #[cfg(target_os = "macos")]
        Some("--selftest-encode-synthetic") => {
            let out = args.get(2).cloned().unwrap_or_else(|| "synthetic.h264".into());
            let frames = args.get(3).and_then(|s| s.parse().ok()).unwrap_or(120);
            if let Err(e) = macos::selftest_encode_synthetic(&out, frames) {
                eprintln!("encode self-test failed: {e}");
                std::process::exit(1);
            }
        }
        Some("--version") => println!("bcc-streamer {} ({})", env!("CARGO_PKG_VERSION"), protocol::PROTOCOL_ID),
        _ => std::process::exit(streamer::run()),
    }
}
