use http_kit_tls::KernelTls;

#[cfg(not(target_os = "linux"))]
pub(super) async fn probe(_: bool) -> Option<KernelTls> {
    None
}

#[cfg(target_os = "linux")]
pub(super) async fn probe(file_regions: bool) -> Option<KernelTls> {
    if !file_regions {
        return None;
    }

    tokio::task::spawn_blocking(|| {
        // http-kit-tls can install TLS 1.3 keys on kernels that cannot
        // replace RX keys when a peer requests a KeyUpdate.
        let release = std::fs::read_to_string("/proc/sys/kernel/osrelease").ok()?;
        if !supports_rx_rekey(&release) {
            return None;
        }

        match KernelTls::probe() {
            Ok(kernel) if kernel.is_available() => {
                // The loopback probe triggers lazy registration of the AEADs.
                let crypto = std::fs::read_to_string("/proc/crypto").ok()?;
                accelerated_aes_gcm(&crypto).then_some(kernel)
            }
            Ok(_) => None,
            Err(error) => {
                eprintln!("HTTPS kernel TLS probe: {error}");
                None
            }
        }
    })
    .await
    .ok()
    .flatten()
}

#[cfg(target_os = "linux")]
fn supports_rx_rekey(release: &str) -> bool {
    let mut version = release.trim().split(['.', '-']);
    let major = version.next().and_then(|part| part.parse::<u32>().ok());
    let minor = version.next().and_then(|part| part.parse::<u32>().ok());
    matches!((major, minor), (Some(major), Some(minor)) if (major, minor) >= (6, 13))
}

#[cfg(target_os = "linux")]
fn accelerated_aes_gcm(crypto: &str) -> bool {
    // kTLS requests gcm(aes) for both AES key sizes and both TLS versions.
    // Use the startup registry to infer its choice among public, tested AEADs.
    let mut best = None;
    for entry in crypto.split("\n\n") {
        let field = |name| {
            entry.lines().find_map(|line| {
                let (key, value) = line.split_once(':')?;
                (key.trim() == name).then(|| value.trim())
            })
        };
        if field("type") != Some("aead")
            || field("internal") != Some("no")
            || field("selftest") != Some("passed")
        {
            continue;
        }
        let driver = field("driver");
        if driver == Some("gcm(aes)") {
            // Exact driver-name matches take precedence over algorithm names.
            return false;
        }
        if field("name") != Some("gcm(aes)") {
            continue;
        }
        let Some(priority) = field("priority").and_then(|value| value.parse::<i32>().ok()) else {
            return false;
        };
        let accelerated = field("fips") != Some("no")
            && matches!(
                driver,
                Some(
                    "gcm-aes-ce"
                        | "generic-gcm-aesni"
                        | "generic-gcm-aesni-avx"
                        | "generic-gcm-vaes-avx2"
                        | "generic-gcm-vaes-avx512"
                        | "generic-gcm-vaes-avx10_256"
                        | "generic-gcm-vaes-avx10_512"
                )
            );
        best = match best {
            Some((top, _)) if top > priority => best,
            Some((top, _)) if top == priority => Some((top, false)),
            _ => Some((priority, accelerated)),
        };
    }
    best.is_some_and(|(_, accelerated)| accelerated)
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;

    fn entry(name: &str, driver: &str, priority: &str) -> String {
        format!(
            "name         : {name}\ndriver       : {driver}\npriority     : {priority}\n\
             selftest     : passed\ninternal     : no\ntype         : aead\n\n"
        )
    }

    #[test]
    fn requires_kernel_rx_key_replacement() {
        for release in ["6.12.25", "5.15.0", "6", "6.x", ""] {
            assert!(!supports_rx_rekey(release), "{release}");
        }
        for release in ["6.13.0", "6.18.56-generic\n", "7.0.0"] {
            assert!(supports_rx_rekey(release), "{release}");
        }
    }

    #[test]
    fn requires_a_known_accelerated_winner() {
        let generic = entry("gcm(aes)", "gcm_base(ctr(aes-ce),ghash-generic)", "175");
        assert!(!accelerated_aes_gcm(""));
        assert!(!accelerated_aes_gcm(&generic));
        for driver in [
            "gcm-aes-ce",
            "generic-gcm-aesni",
            "generic-gcm-aesni-avx",
            "generic-gcm-vaes-avx2",
            "generic-gcm-vaes-avx512",
            "generic-gcm-vaes-avx10_256",
            "generic-gcm-vaes-avx10_512",
        ] {
            let accelerated = entry("gcm(aes)", driver, "300");
            assert!(accelerated_aes_gcm(&format!("{generic}{accelerated}")));
            assert!(accelerated_aes_gcm(&format!("{accelerated}{generic}")));
            for priority in ["300", "400", "bad"] {
                let competing = entry("gcm(aes)", "unrecognized", priority);
                assert!(!accelerated_aes_gcm(&format!("{competing}{accelerated}")));
            }
        }
    }

    #[test]
    fn ignores_registrations_ktls_cannot_allocate() {
        let accelerated = entry("gcm(aes)", "gcm-aes-ce", "300");
        let competing = entry("gcm(aes)", "other-driver", "400");
        for ineligible in [
            entry("rfc4106(gcm(aes))", "other-driver", "400"),
            competing.replace("internal     : no", "internal     : yes"),
            competing.replace("selftest     : passed", "selftest     : unknown"),
            competing.replace("type         : aead", "type         : larval"),
        ] {
            assert!(accelerated_aes_gcm(&format!("{ineligible}{accelerated}")));
        }
        let exact = entry("other-aead", "gcm(aes)", "100");
        assert!(!accelerated_aes_gcm(&format!("{accelerated}{exact}")));
        let fips_disallowed = accelerated.replace("type", "fips         : no\ntype");
        assert!(!accelerated_aes_gcm(&fips_disallowed));
    }
}
