// arbbot desktop shell (Tauri v2): starts the Python API as a sidecar, waits for it, then opens a window
// on the API's own URL (which serves the built dashboard). The page gets no Tauri capabilities.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::net::TcpStream;
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use tauri::{Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_shell::process::CommandChild;
use tauri_plugin_shell::ShellExt;

const PORT: u16 = 8765;

struct Backend(Mutex<Option<CommandChild>>);

fn wait_for_port(port: u16, timeout: Duration) -> bool {
    let start = Instant::now();
    while start.elapsed() < timeout {
        if TcpStream::connect(("127.0.0.1", port)).is_ok() {
            return true;
        }
        thread::sleep(Duration::from_millis(200));
    }
    false
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            let mut args = vec!["--port".to_string(), PORT.to_string()];
            if let Ok(db) = std::env::var("ARBBOT_DB") {
                args.extend(["--db".to_string(), db]);
            }
            // the API exits by itself if this process disappears without a clean shutdown
            let (_events, child) = app
                .shell()
                .sidecar("arbbot-api")?
                .args(args)
                .env("ARBBOT_PARENT_PID", std::process::id().to_string())
                .spawn()?;
            app.manage(Backend(Mutex::new(Some(child))));

            let handle = app.handle().clone();
            thread::spawn(move || {
                let up = wait_for_port(PORT, Duration::from_secs(90));
                let url = format!("http://127.0.0.1:{PORT}/");
                let target = if up {
                    WebviewUrl::External(url.parse().expect("valid url"))
                } else {
                    WebviewUrl::App("index.html".into())
                };
                if let Err(e) = WebviewWindowBuilder::new(&handle, "main", target)
                    .title("arbbot")
                    .inner_size(1280.0, 900.0)
                    .build()
                {
                    eprintln!("arbbot: could not open the window: {e}");
                }
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building the arbbot desktop app");

    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            if let Some(child) = handle.state::<Backend>().0.lock().expect("lock").take() {
                let _ = child.kill();
            }
        }
    });
}
