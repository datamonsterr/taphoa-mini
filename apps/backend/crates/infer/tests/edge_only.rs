use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

struct Worker(Child);
impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

#[test]
fn starts_with_only_the_edge_card() {
    let fixtures =
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let token = "edge-only-test-token-with-at-least-32-characters";
    let mut worker = Worker(
        Command::new(
            std::env::var("CARGO_BIN_EXE_taphoa-infer")
                .unwrap_or_else(|_| env!("CARGO_BIN_EXE_taphoa-infer").to_string()),
        )
        .env_clear()
        .env("EDGE_MODELS_CARD", fixtures.join("edge-models.json"))
        .env("MODEL_DIR", &fixtures)
        .env("INFERENCE_BIND", port.to_string())
        .env("INFERENCE_TOKEN", token)
        .env("RUST_LOG", "info")
        .envs(std::env::var_os("ORT_DYLIB_PATH").map(|path| ("ORT_DYLIB_PATH", path)))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap(),
    );
    let started = Instant::now();
    let mut stream = loop {
        if let Ok(stream) = std::net::TcpStream::connect(port) {
            break stream;
        }
        assert!(
            worker.0.try_wait().unwrap().is_none(),
            "edge-only worker exited"
        );
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "worker did not bind"
        );
        std::thread::sleep(Duration::from_millis(10));
    };
    use std::io::{Read, Write};
    write!(stream, "GET /v2/capabilities HTTP/1.1\r\nHost: {port}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n").unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let mut response = Vec::new();
    stream.read_to_end(&mut response).unwrap();
    assert!(response.starts_with(b"HTTP/1.1 200"), "{response:?}");
    let body = response;
    assert!(
        body.windows(b"fixture-embedder@1".len())
            .any(|w| w == b"fixture-embedder@1")
    );
    assert!(!body.windows(b"dinov2".len()).any(|w| w == b"dinov2"));
    // Sessions are opened before the listener binds, so the first request pays no load.
    if std::env::var_os("ORT_DYLIB_PATH").is_some() {
        use std::io::Read as _;
        let _ = worker.0.kill();
        let _ = worker.0.wait();
        let mut log = String::new();
        worker
            .0
            .stdout
            .take()
            .unwrap()
            .read_to_string(&mut log)
            .unwrap();
        assert!(log.contains("edge sessions warmed"), "{log}");
        assert!(!log.contains("edge warmup failed"), "{log}");
    }
}
