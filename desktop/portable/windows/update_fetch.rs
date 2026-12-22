//! One HTTPS GET for signed updates and pinned model assets. WinHTTP owns TLS and the integrated
//! sign-in exchange. No cookies, automatic redirects, server sign-in, or token logging.
#[cfg(windows)]
use std::io::{self, Read, Write};

const PROXY: u32 = 1;
const NEGOTIATE: u32 = 16;
const NTLM: u32 = 2;

fn challenge(status: u32, target: u32, offers: u32) -> Option<u32> {
    if status != 407 || target != PROXY {
        return None;
    }
    [NEGOTIATE, NTLM]
        .into_iter()
        .find(|scheme| offers & scheme != 0)
}

fn model_location(host: &str, path: &str) -> bool {
    match host {
        "github.com" => {
            path.starts_with("/ggml-org/llama.cpp/releases/download/")
                || path.starts_with("/anomalyco/hex/releases/download/")
        }
        "release-assets.githubusercontent.com"
        | "cdn-lfs.hf.co"
        | "cdn-lfs-us-1.hf.co"
        | "cdn-lfs.huggingface.co" => true,
        "cas-bridge.xethub.hf.co" => path.starts_with("/xet-bridge-us/"),
        "huggingface.co" => {
            let path = path
                .strip_prefix("/api/resolve-cache/models")
                .unwrap_or(path);
            [
                "/Reson8/Rumble-2-Flash/",
                "/nvidia/Nemotron-3-Diarization/",
                "/axteam/Qwen3.5-2B-GGUF/",
                "/cisco-ai/stupase/",
                "/nicolamanzini/Rumble-2-Flash-transcribe-cpp-GGUF/",
                "/handy-computer/cohere-transcribe-2.0-nano-gguf/",
                "/handy-computer/cohere-transcribe-2.0-gguf/",
            ]
            .iter()
            .any(|prefix| path.starts_with(prefix))
        }
        _ => false,
    }
}

fn allowed(host: &str, path: &str, proxy: &str, model: bool) -> bool {
    let Some((name, port)) = proxy.split_once(':') else {
        return false;
    };
    !name.is_empty()
        && name.len() <= 253
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'.'))
        && port.parse::<u16>().is_ok_and(|p| p != 0)
        && port.bytes().all(|c| c.is_ascii_digit())
        && path.starts_with('/')
        && !path.starts_with("//")
        && path.len() <= 16384
        && path
            .bytes()
            .all(|c| c.is_ascii_graphic() && c != b'\\' && c != b'#')
        && if model {
            model_location(host, path)
        } else {
            match host {
                "api.github.com" => path.starts_with("/repos/AdamGera/Jaro/releases"),
                "github.com" => path.starts_with("/AdamGera/Jaro/releases/download/"),
                "release-assets.githubusercontent.com" => true,
                _ => false,
            }
        }
}

#[cfg(windows)]
mod windows {
    use super::*;
    use std::{
        ffi::c_void,
        ptr::{null, null_mut},
    };
    type H = *mut c_void;
    type W = *const u16;
    #[link(name = "winhttp")]
    unsafe extern "system" {
        fn WinHttpOpen(agent: W, mode: u32, proxy: W, bypass: W, flags: u32) -> H;
        fn WinHttpConnect(session: H, host: W, port: u16, reserved: u32) -> H;
        fn WinHttpOpenRequest(
            connection: H,
            verb: W,
            path: W,
            version: W,
            referer: W,
            accept: *const W,
            flags: u32,
        ) -> H;
        fn WinHttpCloseHandle(handle: H) -> i32;
        fn WinHttpSetTimeouts(
            session: H,
            resolve: i32,
            connect: i32,
            send: i32,
            receive: i32,
        ) -> i32;
        fn WinHttpSetOption(request: H, option: u32, ptr: H, length: u32) -> i32;
        fn WinHttpSendRequest(
            request: H,
            headers: W,
            len: u32,
            bytes: H,
            n: u32,
            total: u32,
            context: usize,
        ) -> i32;
        fn WinHttpReceiveResponse(request: H, reserved: H) -> i32;
        fn WinHttpQueryHeaders(
            request: H,
            what: u32,
            name: W,
            data: H,
            len: *mut u32,
            index: *mut u32,
        ) -> i32;
        fn WinHttpQueryAuthSchemes(
            request: H,
            offers: *mut u32,
            preferred: *mut u32,
            target: *mut u32,
        ) -> i32;
        fn WinHttpSetCredentials(
            request: H,
            target: u32,
            scheme: u32,
            user: W,
            password: W,
            params: H,
        ) -> i32;
        fn WinHttpReadData(request: H, buffer: H, length: u32, read: *mut u32) -> i32;
    }
    struct Handle(H);
    impl Drop for Handle {
        fn drop(&mut self) {
            unsafe {
                WinHttpCloseHandle(self.0);
            }
        }
    }
    fn open(h: H) -> io::Result<Handle> {
        if h.is_null() {
            Err(io::Error::last_os_error())
        } else {
            Ok(Handle(h))
        }
    }
    fn check(value: i32) -> io::Result<()> {
        if value == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
    fn wide(value: &str) -> Vec<u16> {
        value.encode_utf16().chain([0]).collect()
    }
    pub fn fetch(proxy: &str, host: &str, path: &str, offset: u64) -> io::Result<()> {
        let mut headers = String::from("Cache-Control: no-cache\r\nAccept-Encoding: identity\r\n");
        if host == "api.github.com" {
            headers.push_str("Accept: application/vnd.github+json\r\n")
        }
        if offset != 0 {
            headers += &format!("Range: bytes={offset}-\r\n")
        }
        let headers = wide(&headers);
        // SAFETY: blocking requests only. All input strings are terminated and live
        // through each call. WinHTTP takes buffer sizes in bytes, including UTF-16.
        unsafe {
            let session = open(WinHttpOpen(
                wide("Jaro").as_ptr(),
                3,
                wide(proxy).as_ptr(),
                null(),
                0,
            ))?;
            check(WinHttpSetTimeouts(session.0, 5000, 10000, 10000, 15000))?;
            let connection = open(WinHttpConnect(session.0, wide(host).as_ptr(), 443, 0))?;
            let request = open(WinHttpOpenRequest(
                connection.0,
                wide("GET").as_ptr(),
                wide(path).as_ptr(),
                null(),
                null(),
                null(),
                0x00800000,
            ))?;
            let h = request.0;
            // Disable cookies and redirects. HIGH blocks automatic credential use.
            for (option, mut value) in [(63, 3u32), (77, 2)] {
                check(WinHttpSetOption(h, option, (&raw mut value).cast(), 4))?;
            }
            for attempt in 0..=1 {
                let header = if attempt == 0 {
                    headers.as_ptr()
                } else {
                    null()
                };
                check(WinHttpSendRequest(
                    h,
                    header,
                    if attempt == 0 {
                        headers.len() as u32 - 1
                    } else {
                        0
                    },
                    null_mut(),
                    0,
                    0,
                    0,
                ))?;
                check(WinHttpReceiveResponse(h, null_mut()))?;
                let mut status = 0u32;
                check(WinHttpQueryHeaders(
                    h,
                    19 | 0x20000000,
                    null(),
                    (&raw mut status).cast(),
                    &mut 4,
                    null_mut(),
                ))?;
                if status != 407 || attempt != 0 {
                    break;
                }
                let (mut offers, mut preferred, mut target) = (0, 0, 0);
                check(WinHttpQueryAuthSchemes(
                    h,
                    &mut offers,
                    &mut preferred,
                    &mut target,
                ))?;
                let scheme =
                    challenge(status, target, offers).ok_or(io::ErrorKind::PermissionDenied)?;
                // Now permit the Windows default intranet policy for a challenged
                // proxy. Never lower it to LOW or answer an origin challenge.
                let mut intranet = 0u32;
                check(WinHttpSetOption(h, 77, (&raw mut intranet).cast(), 4))?;
                // Explicitly select the proxy target and current Windows identity.
                check(WinHttpSetCredentials(
                    h,
                    PROXY,
                    scheme,
                    null(),
                    null(),
                    null_mut(),
                ))?;
            }
            let mut raw = vec![0u16; 32768];
            let mut size = raw.len() as u32 * 2;
            check(WinHttpQueryHeaders(
                h,
                22,
                null(),
                raw.as_mut_ptr().cast(),
                &mut size,
                null_mut(),
            ))?;
            let response = String::from_utf16_lossy(&raw[..size as usize / 2]);
            let mut out = io::stdout().lock();
            let mut lines = response.trim_end_matches('\0').lines();
            writeln!(out, "{}", lines.next().ok_or(io::ErrorKind::InvalidData)?)?;
            for line in lines {
                if let Some((name, _)) = line.split_once(':')
                    && matches!(
                        name.to_ascii_lowercase().as_str(),
                        "location"
                            | "retry-after"
                            | "x-ratelimit-remaining"
                            | "x-ratelimit-reset"
                            | "content-range"
                            | "content-encoding"
                            | "content-length"
                    )
                {
                    writeln!(out, "{line}")?;
                }
            }
            writeln!(out)?;
            out.flush()?;
            let mut block = vec![0u8; 65536];
            loop {
                let mut read = 0;
                check(WinHttpReadData(
                    h,
                    block.as_mut_ptr().cast(),
                    block.len() as u32,
                    &mut read,
                ))?;
                if read == 0 {
                    return Ok(());
                }
                out.write_all(&block[..read as usize])?;
            }
        }
    }
}

#[cfg(windows)]
fn main() -> io::Result<()> {
    // Signed asset URLs and proxy details stay out of the process command line.
    let mut input = String::new();
    io::stdin().take(18001).read_to_string(&mut input)?;
    let fields: Vec<_> = input.lines().collect();
    let model = fields.first() == Some(&"model");
    let [proxy, host, path, offset] = &fields[usize::from(model)..] else {
        return Err(io::ErrorKind::InvalidInput.into());
    };
    if input.len() > 18000 || !allowed(host, path, proxy, model) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    windows::fetch(
        proxy,
        host,
        path,
        offset.parse().map_err(|_| io::ErrorKind::InvalidInput)?,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn proxy_only_after_407() {
        assert_eq!(challenge(407, PROXY, NTLM | NEGOTIATE), Some(NEGOTIATE));
        assert_eq!(challenge(407, PROXY, NTLM), Some(NTLM));
        for args in [
            (407, PROXY, 1),
            (401, 0, NTLM),
            (407, 0, NEGOTIATE),
            (401, PROXY, NEGOTIATE),
        ] {
            assert_eq!(challenge(args.0, args.1, args.2), None);
        }
    }
    #[test]
    fn separate_model_and_update_destinations() {
        let proxy = "office.example:3128";
        for (host, path) in [
            (
                "huggingface.co",
                "/Reson8/Rumble-2-Flash/resolve/rev/config.json",
            ),
            (
                "huggingface.co",
                "/api/resolve-cache/models/nvidia/Nemotron-3-Diarization/rev/file",
            ),
            (
                "cas-bridge.xethub.hf.co",
                "/xet-bridge-us/key?signature=abc",
            ),
            ("github.com", "/anomalyco/hex/releases/download/v1/test.zip"),
        ] {
            assert!(allowed(host, path, proxy, true));
            assert!(!allowed(host, path, proxy, false));
        }
        assert!(!allowed(
            "huggingface.co",
            "/other/model/resolve/x/file",
            proxy,
            true
        ));
        assert!(!allowed(
            "huggingface.co.example",
            "/cisco-ai/stupase/file",
            proxy,
            true
        ));
        assert!(!allowed(
            "api.github.com",
            "/repos/AdamGera/Jaro/releases",
            proxy,
            true
        ));
    }
    #[test]
    fn single_proxy_and_fixed_release_hosts() {
        let host = "release-assets.githubusercontent.com";
        assert!(allowed(
            host,
            "/asset?signature=ok",
            "office.example:3128",
            false
        ));
        for proxy in [
            "me@proxy:80",
            "a:80;other:90",
            "h:0",
            "https://h:90",
            "p:80\r\n",
        ] {
            assert!(!allowed(host, "/asset", proxy, false))
        }
        for path in ["//host", "/ok\r\nInjected: header", "/\\other"] {
            assert!(!allowed(host, path, "a:80", false))
        }
        assert!(!allowed("elsewhere.example", "/", "a:80", false));
    }
}
