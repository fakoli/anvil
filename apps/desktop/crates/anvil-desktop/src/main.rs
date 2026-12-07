//! Anvil State native GPUI desktop binary entrypoint.

use anvil_client::AnvilClient;
use anvil_desktop::DesktopLaunchConfig;
use std::process::ExitCode;

fn parse_launch_config() -> Result<Option<DesktopLaunchConfig>, String> {
    let mut base_url = std::env::var("ANVIL_WEB_URL")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "http://127.0.0.1:8780".to_string());
    let bearer_token = std::env::var("ANVIL_WEB_TOKEN")
        .ok()
        .filter(|s| !s.trim().is_empty());

    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--base-url" => {
                base_url = args
                    .next()
                    .ok_or_else(|| "--base-url requires a URL argument".to_string())?;
            }
            "--help" | "-h" => {
                println!("usage: anvil-desktop [--base-url http://127.0.0.1:8780]");
                return Ok(None);
            }
            other => {
                return Err(format!("unknown argument: {other}"));
            }
        }
    }

    let cfg = DesktopLaunchConfig {
        base_url,
        bearer_token,
    };
    // Validate URL & token constraints fail-closed before initializing GUI platform.
    AnvilClient::new(cfg.to_client_config()).map_err(|e| e.to_string())?;
    Ok(Some(cfg))
}

fn main() -> ExitCode {
    let config = match parse_launch_config() {
        Ok(Some(cfg)) => cfg,
        Ok(None) => return ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("{msg}");
            return ExitCode::from(2);
        }
    };

    launch_platform(config)
}

#[cfg(target_os = "macos")]
fn launch_platform(config: DesktopLaunchConfig) -> ExitCode {
    gpui_platform::application().run(move |cx| anvil_desktop::open_workbench(cx, config));
    ExitCode::SUCCESS
}

#[cfg(all(any(target_os = "linux", target_os = "freebsd"), feature = "linux-gui"))]
fn launch_platform(config: DesktopLaunchConfig) -> ExitCode {
    gpui::Application::with_platform(gpui_linux::current_platform(false))
        .run(move |cx| anvil_desktop::open_workbench(cx, config));
    ExitCode::SUCCESS
}

#[cfg(not(any(
    target_os = "macos",
    all(any(target_os = "linux", target_os = "freebsd"), feature = "linux-gui")
)))]
fn launch_platform(config: DesktopLaunchConfig) -> ExitCode {
    eprintln!(
        "anvil-desktop compiled in headless mode (endpoint {} validated). \
         Build on macOS or pass `--features linux-gui` with fontconfig/xkb/wayland dev headers to open a window.",
        config.base_url
    );
    ExitCode::from(2)
}
