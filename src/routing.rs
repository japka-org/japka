pub(crate) mod config;
use super::*;
use serde::Deserialize;

#[derive(Deserialize, serde::Serialize, schemars::JsonSchema)]
#[schemars(rename = "Route")]
#[serde(deny_unknown_fields)]
pub struct Definition {
    #[schemars(
        description = "Case-insensitive exact hostname or leading wildcard such as *.example.test. Omit to match any host."
    )]
    #[serde(default)]
    pub(crate) host: Option<String>,
    /// Path prefix including its leading and trailing slash.
    #[schemars(regex(pattern = "^/(?:[^?#]*/)?$"))]
    pub(crate) prefix: String,
    /// Ordered HTTP or HTTPS backend authorities.
    #[schemars(length(min = 1))]
    upstreams: Vec<String>,
    /// Retry eligible reads on another peer after a connection failure.
    #[serde(default)]
    failover: bool,
    /// Send the validated incoming authority as Host, falling back to the selected upstream's
    /// authority when the request has none.
    #[serde(default)]
    preserve_host: bool,
}

pub struct Route {
    host: Option<String>,
    prefix: String,
    pool: Arc<Pool>,
    probes: Vec<tokio::task::AbortHandle>,
}

impl Route {
    pub(crate) fn definition(&self) -> Definition {
        Definition {
            host: self.host.clone(),
            prefix: self.prefix.clone(),
            upstreams: self
                .pool
                .servers
                .iter()
                .map(|s| format!("{}://{}", s.scheme, s.authority))
                .collect(),
            failover: self.pool.failover,
            preserve_host: self.pool.preserve_host,
        }
    }
}

impl Drop for Route {
    fn drop(&mut self) {
        for task in &self.probes {
            task.abort();
        }
    }
}

pub fn from_env() -> io::Result<Vec<Definition>> {
    let mut definitions: Vec<Definition> = match env::var("JAPKA_ROUTES") {
        Ok(json) => crate::settings::parse_json(json.as_bytes())
            .map_err(|e| crate::settings::context(e, "JAPKA_ROUTES"))?,
        Err(env::VarError::NotPresent) => vec![],
        Err(e) => return Err(io::Error::other(format!("JAPKA_ROUTES: {e}"))),
    };
    match env::var("UPSTREAMS") {
        Ok(list) if list.trim().is_empty() => {}
        Ok(list) => {
            let upstreams: Vec<String> = list.split(',').map(|s| s.trim().to_owned()).collect();
            if upstreams.iter().any(String::is_empty) {
                return Err(io::Error::other("UPSTREAMS contains an empty address"));
            }
            definitions.push(Definition {
                host: None,
                prefix: "/api/".into(),
                failover: false,
                preserve_host: false,
                upstreams,
            });
        }
        Err(env::VarError::NotPresent) => {}
        Err(e) => return Err(io::Error::other(format!("UPSTREAMS: {e}"))),
    }
    Ok(definitions)
}

// Keep the original authority for forwarding, including its explicit port.
pub fn hostname_key(host: &str) -> &str {
    host.strip_suffix('.').unwrap_or(host)
}

fn valid_hostname(host: &str) -> bool {
    if let Some(literal) = host.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
        return literal.parse::<std::net::Ipv6Addr>().is_ok();
    }
    hostname_key(host).split('.').all(|label| {
        !label.is_empty()
            && label
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    })
}

pub fn validate_hostname(raw: &str, context: &str) -> io::Result<String> {
    let host = raw.parse::<Authority>().map_err(|_| {
        io::Error::other(format!("{context} needs an exact hostname without a port"))
    })?;
    if host.host() != raw || !valid_hostname(raw) {
        return Err(io::Error::other(format!(
            "{context} needs an exact hostname without a port"
        )));
    }
    Ok(hostname_key(raw).to_ascii_lowercase())
}

pub fn validate_host_pattern(raw: &str, context: &str) -> io::Result<String> {
    if let Some(suffix) = raw.strip_prefix("*.") {
        let suffix = validate_hostname(suffix, context)?;
        if suffix.split('.').all(|label| {
            !label.is_empty()
                && label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        }) {
            return Ok(format!("*.{suffix}"));
        }
        return Err(io::Error::other(format!(
            "{context} needs a valid wildcard suffix"
        )));
    }
    validate_hostname(raw, context)
}

pub fn host_matches(pattern: &str, host: &str) -> bool {
    if let Some(suffix) = pattern.strip_prefix('*') {
        host.len()
            .checked_sub(suffix.len())
            .is_some_and(|boundary| {
                boundary > 0
                    && host
                        .get(boundary..)
                        .is_some_and(|tail| tail.eq_ignore_ascii_case(suffix))
            })
    } else {
        pattern.eq_ignore_ascii_case(host)
    }
}

pub fn host_priority(host: Option<&str>) -> (u8, usize) {
    match host {
        Some(value) if value.starts_with("*.") => (1, value.len()),
        Some(_) => (2, 0),
        None => (0, 0),
    }
}

pub fn normalize_path(path: &str) -> std::borrow::Cow<'_, str> {
    if path.starts_with('/')
        && !path.contains("//")
        && !path.split('/').any(|s| matches!(s, "." | ".."))
    {
        return path.into();
    }
    let mut segments: Vec<&str> = Vec::new();
    let trailing_slash = path.ends_with('/') || path.ends_with("/.") || path.ends_with("/..");
    for segment in path.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                segments.pop();
            }
            other => segments.push(other),
        }
    }
    let mut out = String::with_capacity(path.len().max(1));
    out.push('/');
    for (index, segment) in segments.iter().enumerate() {
        if index > 0 {
            out.push('/');
        }
        out.push_str(segment);
    }
    if trailing_slash && !out.ends_with('/') {
        out.push('/');
    }
    out.into()
}

fn has_traversal_segment(path: &str) -> bool {
    path.split('/').any(|s| s == "..")
}

fn percent_octet(bytes: &[u8]) -> Option<u8> {
    let high = (*bytes.first()? as char).to_digit(16)? as u8;
    let low = (*bytes.get(1)? as char).to_digit(16)? as u8;
    Some((high << 4) | low)
}

fn decode_routing_path(path: &str, separators: bool) -> std::borrow::Cow<'_, str> {
    if !(path.contains('%') || separators && path.contains('\\')) {
        return path.into();
    }
    let bytes = path.as_bytes();
    let mut output = Vec::new();
    let mut start = 0;
    let mut index = 0;
    while index < bytes.len() {
        let replacement = match bytes[index] {
            b'%' => match percent_octet(&bytes[index + 1..]) {
                Some(value) if value.is_ascii_alphanumeric() || b"-._~".contains(&value) => {
                    Some((value, 3))
                }
                Some(b'/' | b'\\') if separators => Some((b'/', 3)),
                _ => None,
            },
            b'\\' if separators => Some((b'/', 1)),
            _ => None,
        };
        if let Some((byte, length)) = replacement {
            output.extend_from_slice(&bytes[start..index]);
            output.push(byte);
            index += length;
            start = index;
        } else {
            index += 1;
        }
    }
    if start == 0 {
        return path.into();
    }
    output.extend_from_slice(&bytes[start..]);
    String::from_utf8(output)
        .expect("routing replaces only ASCII path bytes")
        .into()
}

// Writes also invalidate aliases used by origins that decode path separators.
pub fn cache_invalidation_path(path: &str) -> String {
    let decoded = decode_routing_path(path, true);
    match normalize_path(&decoded) {
        std::borrow::Cow::Borrowed(_) => decoded.into_owned(),
        std::borrow::Cow::Owned(normalized) => normalized,
    }
}

pub fn load(
    definitions: Vec<Definition>,
    policy: &policy::Policies,
    settings: &config::PoolSettings,
    start_probes: bool,
    mut tls: Option<http_kit_tls::rustls::ClientConfig>,
) -> io::Result<Vec<Route>> {
    let health = settings.health();
    let mut routes = Vec::new();
    for (index, d) in definitions.into_iter().enumerate() {
        if !d.prefix.starts_with('/') || !d.prefix.ends_with('/') || d.prefix.contains(['?', '#']) {
            return Err(crate::settings::field_error(
                format!("routes[{index}].prefix"),
                "expected a /prefix/ without a query or fragment",
            ));
        }
        let prefix = decode_routing_path(&d.prefix, false);
        if normalize_path(&prefix) != prefix || decode_routing_path(&d.prefix, true) != prefix {
            return Err(crate::settings::field_error(
                format!("routes[{index}].prefix"),
                "expected a normalized path prefix without repeated slashes, dot segments, or ambiguous separators",
            ));
        }
        if d.upstreams.is_empty() {
            return Err(crate::settings::field_error(
                format!("routes[{index}].upstreams"),
                "each route needs at least one upstream",
            ));
        }
        let host = d
            .host
            .as_deref()
            .map(|s| {
                validate_host_pattern(s, "route host")
                    .map_err(|e| crate::settings::field_error(format!("routes[{index}].host"), e))
            })
            .transpose()?;
        if routes
            .iter()
            .any(|r: &Route| r.prefix == prefix && r.host == host)
        {
            return Err(io::Error::other(format!(
                "duplicate virtual host and prefix: host={} prefix={}",
                host.as_deref().unwrap_or("*"),
                d.prefix
            )));
        }
        let servers = d
            .upstreams
            .iter()
            .enumerate()
            .map(|(peer, s)| {
                upstream::Endpoint::parse(s).map_err(|e| {
                    crate::settings::field_error(format!("routes[{index}].upstreams[{peer}]"), e)
                })
            })
            .collect::<io::Result<Vec<_>>>()?;
        let client = upstream::Transport::new(&servers, &mut tls)?;
        let healthy = if health.is_some() {
            (0..servers.len()).map(|_| true.into()).collect()
        } else {
            vec![]
        };
        let active = settings
            .least_connections()
            .then(|| std::sync::Mutex::new(vec![0; servers.len()]));
        routes.push(Route {
            host,
            probes: Vec::new(),
            prefix: prefix.into_owned(),
            pool: Arc::new(Pool {
                servers,
                failover: d.failover,
                preserve_host: d.preserve_host,
                active,
                policy: policy.clone(),
                next: AtomicUsize::new(0),
                client,
                healthy,
            }),
        });
    }
    if start_probes && let Some(health) = health {
        for route in &mut routes {
            route.probes = health.start(&route.pool);
        }
    }
    routes.sort_by_key(|r| {
        (
            std::cmp::Reverse(host_priority(r.host.as_deref())),
            std::cmp::Reverse(r.prefix.len()),
        )
    });
    Ok(routes)
}

pub fn pick(
    routes: &[Route],
    path: &str,
    host: Option<&str>,
) -> Result<Option<Arc<Pool>>, StatusCode> {
    if routes.is_empty() {
        return Ok(None);
    }
    let canonical = decode_routing_path(path, false);
    let selected = pick_route(routes, &canonical, host);
    let with_separators = decode_routing_path(path, true);
    if with_separators != canonical {
        let alternate = pick_route(routes, &with_separators, host);
        if alternate.map(std::ptr::from_ref) != selected.map(std::ptr::from_ref)
            || (alternate.is_some() && has_traversal_segment(&with_separators))
        {
            return Err(StatusCode::BAD_REQUEST);
        }
    }
    if selected.is_some() && has_traversal_segment(&canonical) {
        return Err(StatusCode::BAD_REQUEST);
    }
    Ok(selected.map(|route| route.pool.clone()))
}

fn pick_route<'a>(routes: &'a [Route], path: &str, host: Option<&str>) -> Option<&'a Route> {
    let path = normalize_path(path);
    routes.iter().find(|route| {
        path.starts_with(&route.prefix)
            && route
                .host
                .as_ref()
                .is_none_or(|expected| host.is_some_and(|h| host_matches(expected, h)))
    })
}

fn parse_clean_authority(raw: &str) -> Option<Authority> {
    if raw.is_empty() || raw.contains('@') {
        return None;
    }
    let authority: Authority = raw.parse().ok()?;
    let host = authority.host();
    if !valid_hostname(host) {
        return None;
    }
    let suffix = &raw[host.len()..];
    if !suffix.is_empty() {
        let port = suffix.strip_prefix(':')?;
        if !port.bytes().all(|b| b.is_ascii_digit()) || port.parse::<u16>().is_err() {
            return None;
        }
    }
    Some(authority)
}

pub fn validate_host(req: &Request) -> Result<Option<Authority>, StatusCode> {
    let uri_authority = match req.uri().authority() {
        Some(authority) => {
            Some(parse_clean_authority(authority.as_str()).ok_or(StatusCode::BAD_REQUEST)?)
        }
        None => None,
    };
    let mut host_values = req.headers().get_all(header::HOST).iter();
    let host_authority = match host_values.next() {
        Some(first) => {
            if host_values.next().is_some() {
                return Err(StatusCode::BAD_REQUEST);
            }
            let raw = first.to_str().map_err(|_| StatusCode::BAD_REQUEST)?;
            Some(parse_clean_authority(raw).ok_or(StatusCode::BAD_REQUEST)?)
        }
        None => None,
    };
    if let (Some(uri_auth), Some(host_auth)) = (&uri_authority, &host_authority)
        && (!hostname_key(uri_auth.host()).eq_ignore_ascii_case(hostname_key(host_auth.host()))
            || uri_auth.port_u16() != host_auth.port_u16())
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    Ok(uri_authority.or(host_authority))
}

pub fn authority(req: &Request) -> Option<Authority> {
    req.uri()
        .authority()
        .and_then(|a| parse_clean_authority(a.as_str()))
        .or_else(|| parse_clean_authority(req.headers().get(header::HOST)?.to_str().ok()?))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hostname_validation_rejects_ports_wildcards_and_userinfo() {
        assert_eq!(
            validate_hostname("Docs.Example.", "route").unwrap(),
            "docs.example"
        );
        for bad in [
            "",
            "docs.example:8080",
            "*.example",
            "user@docs.example",
            "http://a.test",
            "app..example",
            "docs%2eexample",
        ] {
            assert!(validate_hostname(bad, "route").is_err(), "{bad}");
        }
    }

    #[test]
    fn path_normalization_and_traversal_detection() {
        assert_eq!(normalize_path("/api/./users"), "/api/users");
        assert_eq!(normalize_path("/x/../api/users"), "/api/users");
        assert_eq!(normalize_path("//api//users/"), "/api/users/");
        assert!(has_traversal_segment("/api/../secret"));
        assert!(!has_traversal_segment("/api/..hidden"));
    }

    #[test]
    fn path_encodings_keep_route_selection_consistent() {
        let settings = serde_json::from_str::<config::ProxyConfig>(
            r#"{"balance":"round_robin","health_interval_secs":0,"health_path":null}"#,
        )
        .unwrap()
        .resolve()
        .unwrap();
        let definitions = serde_json::from_str(
            r#"[
                {"prefix":"/api/","upstreams":["127.0.0.1:9001"]},
                {"prefix":"/api/docs/","upstreams":["127.0.0.1:9002"]}
            ]"#,
        )
        .unwrap();
        let routes = load(
            definitions,
            &policy::Policies::from_env().unwrap(),
            &settings,
            false,
            None,
        )
        .unwrap();

        let docs = pick(&routes, "/api/docs/book", None).unwrap().unwrap();
        for path in [
            "/api/%64ocs/book",
            "/api/docs/part%2Fnotes%20today",
            "/api/docs/chapter%2etxt",
        ] {
            assert!(Arc::ptr_eq(
                &docs,
                &pick(&routes, path, None).unwrap().unwrap()
            ));
        }
        for path in [
            "/api/docs%2Fbook",
            "/api/docs%5cbook",
            "/api/docs/current/%2e%2e/book",
        ] {
            assert!(matches!(
                pick(&routes, path, None),
                Err(StatusCode::BAD_REQUEST)
            ));
        }
    }

    #[test]
    fn validate_host_rejects_duplicate_userinfo_and_mismatch() {
        let ok = Request::builder()
            .uri("/index.html")
            .header(header::HOST, "app.example:8080")
            .body(Body::empty())
            .unwrap();
        assert_eq!(validate_host(&ok).unwrap().unwrap().host(), "app.example");

        let dup = Request::builder()
            .uri("/")
            .header(header::HOST, "a.example")
            .header(header::HOST, "b.example")
            .body(Body::empty())
            .unwrap();
        assert_eq!(validate_host(&dup), Err(StatusCode::BAD_REQUEST));

        let userinfo = Request::builder()
            .uri("/")
            .header(header::HOST, "user@a.example")
            .body(Body::empty())
            .unwrap();
        assert_eq!(validate_host(&userinfo), Err(StatusCode::BAD_REQUEST));

        let mismatch = Request::builder()
            .uri("http://a.example/")
            .header(header::HOST, "b.example")
            .body(Body::empty())
            .unwrap();
        assert_eq!(validate_host(&mismatch), Err(StatusCode::BAD_REQUEST));
    }

    #[test]
    fn request_authority_preserves_valid_ports_and_rejects_malformed_ones() {
        for value in [
            "public.example:8443",
            "Public.Example.:8443",
            "[::1]",
            "[::1]:8080",
        ] {
            assert_eq!(parse_clean_authority(value).unwrap().as_str(), value);
        }
        for value in [
            "host:",
            "host:port",
            "host:+80",
            "host:65536",
            "[::1]:bad",
            "host..example",
            "host%2eexample",
            "host,alias",
        ] {
            assert!(parse_clean_authority(value).is_none(), "{value}");
        }
    }
}
