//! Windows command lines: quoting by the `CommandLineToArgvW` / MSVCRT rules.

/// One argument quoted so that `CommandLineToArgvW` returns it unchanged.
pub fn quote_arg(a: &str) -> String {
    if !a.is_empty() && !a.contains([' ', '\t', '\n', '\x0b', '"']) {
        return a.to_string();
    }
    let mut out = String::from("\"");
    let mut backslashes = 0;
    for c in a.chars() {
        match c {
            '\\' => backslashes += 1,
            '"' => {
                // Backslashes before a quote double, the quote itself is escaped.
                out.extend(std::iter::repeat_n('\\', backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            c => {
                out.extend(std::iter::repeat_n('\\', backslashes));
                out.push(c);
                backslashes = 0;
            }
        }
    }
    // Backslashes before the closing quote double.
    out.extend(std::iter::repeat_n('\\', backslashes * 2));
    out.push('"');
    out
}

/// `"exe" arg arg ...`; the executable path is always quoted.
pub fn command_line(exe: &str, args: &[String]) -> String {
    let mut s = format!("\"{exe}\"");
    for a in args {
        s.push(' ');
        s.push_str(&quote_arg(a));
    }
    s
}

/// Arguments of a packaged app as the single string `ActivateApplication` takes.
pub fn joined(args: &[String]) -> String {
    args.iter()
        .map(|a| quote_arg(a))
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_args_stay_bare() {
        assert_eq!(quote_arg("/7"), "/7");
        assert_eq!(
            quote_arg("shell:MyComputerFolder"),
            "shell:MyComputerFolder"
        );
    }

    #[test]
    fn special_args_are_quoted() {
        assert_eq!(quote_arg(""), "\"\"");
        assert_eq!(quote_arg("a b"), "\"a b\"");
        assert_eq!(quote_arg(r#"say "hi""#), r#""say \"hi\"""#);
        assert_eq!(quote_arg(r"C:\dir with\"), r#""C:\dir with\\""#);
        assert_eq!(quote_arg(r#"a\"b"#), r#""a\\\"b""#);
        assert_eq!(quote_arg(r"a\b c"), r#""a\b c""#);
    }

    #[test]
    fn builds_lines() {
        let args = vec![
            "/name".to_string(),
            "Microsoft.Administrative Tools".to_string(),
        ];
        assert_eq!(
            command_line(r"C:\Windows\control.exe", &args),
            r#""C:\Windows\control.exe" /name "Microsoft.Administrative Tools""#
        );
        assert_eq!(command_line("x.exe", &[]), "\"x.exe\"");
        assert_eq!(joined(&args), r#"/name "Microsoft.Administrative Tools""#);
    }
}
