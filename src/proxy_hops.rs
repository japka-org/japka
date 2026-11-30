//! HTTP intermediary controls applied before forwarding a proxy request.
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode, Version, header};
use std::{
    hash::{BuildHasher, RandomState},
    sync::LazyLock,
};

struct Via {
    name: String,
    fields: [HeaderValue; 5],
}

static VIA: LazyLock<Via> = LazyLock::new(|| {
    // A process-local pseudonym distinguishes Japka instances without exposing hostnames.
    let name = format!("japka-{:016x}", RandomState::new().hash_one("Via"));
    let fields =
        ["0.9", "1.0", "1.1", "2", "3"].map(|version| format!("{version} {name}").parse().unwrap());
    Via { name, fields }
});

pub(super) fn check_via(headers: &HeaderMap) -> Result<(), StatusCode> {
    for field in headers.get_all(header::VIA) {
        // A Via comment can contain commas, nested comments and quoted pairs.
        let mut depth = 0;
        let mut escaped = false;
        let seen = field
            .as_bytes()
            .split(|&byte| {
                if escaped {
                    escaped = false;
                } else {
                    match byte {
                        b'(' => depth += 1,
                        b')' if depth > 0 => depth -= 1,
                        b'\\' if depth > 0 => escaped = true,
                        b',' if depth == 0 => return true,
                        _ => {}
                    }
                }
                false
            })
            .any(|entry| {
                entry
                    .split(|b| *b == b' ' || *b == b'\t')
                    .filter(|word| !word.is_empty())
                    .nth(1)
                    .is_some_and(|name| name.eq_ignore_ascii_case(VIA.name.as_bytes()))
            });
        if seen {
            return Err(StatusCode::LOOP_DETECTED);
        }
        if depth != 0 {
            return Err(StatusCode::BAD_REQUEST);
        }
    }
    Ok(())
}

pub(super) fn append_via(headers: &mut HeaderMap, version: Version) {
    let index = match version {
        Version::HTTP_09 => 0,
        Version::HTTP_10 => 1,
        Version::HTTP_2 => 3,
        Version::HTTP_3 => 4,
        _ => 2,
    };
    headers.append(header::VIA, VIA.fields[index].clone());
}

// A status means this hop is the final recipient.
pub(super) fn next_max_forwards(
    method: &Method,
    headers: &HeaderMap,
) -> Result<Option<HeaderValue>, StatusCode> {
    if !matches!(*method, Method::TRACE | Method::OPTIONS) {
        return Ok(None);
    }
    let mut values = headers.get_all(header::MAX_FORWARDS).iter();
    let Some(value) = values.next() else {
        return Ok(None);
    };
    let digits = value.as_bytes();
    if values.next().is_some() || digits.is_empty() || !digits.iter().all(u8::is_ascii_digit) {
        return Err(StatusCode::BAD_REQUEST);
    }
    let count = value.to_str().unwrap().parse::<u64>().unwrap_or(u64::MAX);
    if count == 0 {
        return Err(if *method == Method::OPTIONS {
            StatusCode::NO_CONTENT
        } else {
            StatusCode::NOT_IMPLEMENTED
        });
    }
    Ok(Some(HeaderValue::from((count - 1).min(255))))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn via_recognizes_our_entry_in_separate_and_combined_fields() {
        let mut headers = HeaderMap::new();
        let name = &VIA.name;
        headers.insert(
            header::VIA,
            format!("1.1 edge (note, 2 {name} (nested))")
                .parse()
                .unwrap(),
        );
        assert_eq!(check_via(&headers), Ok(()));
        append_via(&mut headers, Version::HTTP_2);
        assert_eq!(check_via(&headers), Err(StatusCode::LOOP_DETECTED));
        assert_eq!(
            headers.get_all(header::VIA).iter().nth(1).unwrap(),
            &VIA.fields[3]
        );
        headers.insert(
            header::VIA,
            format!("1.1 edge, 2 {name} (gateway)").parse().unwrap(),
        );
        assert_eq!(check_via(&headers), Err(StatusCode::LOOP_DETECTED));
    }
}
