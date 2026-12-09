//! CreateProcess environment block: the agent's own environment extended by per-launch vars.
use std::collections::{BTreeMap, HashMap};

/// Returns the block (sorted, NUL-separated, double-NUL ended; Windows keys are case-insensitive,
/// so extras replace same-named base vars) and the rejected extra keys (empty, `=` or NUL would
/// corrupt the block).
pub fn build(
    base: impl IntoIterator<Item = (String, String)>,
    extra: HashMap<String, String>,
) -> (Vec<u16>, Vec<String>) {
    let mut all: BTreeMap<String, String> = base
        .into_iter()
        .map(|(k, v)| (k.to_uppercase(), format!("{k}={v}")))
        .collect();
    let mut rejected = Vec::new();
    for (k, v) in extra {
        if k.is_empty() || k.contains(['=', '\0']) || v.contains('\0') {
            rejected.push(k);
        } else {
            all.insert(k.to_uppercase(), format!("{k}={v}"));
        }
    }
    let mut b: Vec<u16> = all
        .values()
        .flat_map(|s| s.encode_utf16().chain([0]))
        .collect();
    b.push(0);
    (b, rejected)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(b: &[u16]) -> Vec<String> {
        b.split(|&c| c == 0)
            .filter(|p| !p.is_empty())
            .map(String::from_utf16_lossy)
            .collect()
    }

    #[test]
    fn extras_override_case_insensitively_and_bad_keys_are_rejected() {
        let base = vec![
            ("Path".to_string(), "C:\\w".to_string()),
            ("B".into(), "1".into()),
        ];
        let extra = HashMap::from([
            ("PATH".to_string(), "X".to_string()),
            ("A=B".to_string(), "v".to_string()),
            ("N\0".to_string(), "v".to_string()),
        ]);
        let (b, rej) = build(base, extra);
        assert_eq!(s(&b), ["B=1", "PATH=X"]);
        assert_eq!(rej.len(), 2);
        assert_eq!(&b[b.len() - 2..], [0, 0]);
    }
}
