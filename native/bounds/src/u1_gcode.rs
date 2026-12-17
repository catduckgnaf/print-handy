//! Native port of the U1 native-start G-code reading (#2154).
//!
//! The Python oracle is `print_handy.printers.snapmaker.startup._parse_commands_python`
//! (with `_spaced`), which stays forever as the fallback. Its contract, for
//! pure-ASCII text (the dispatcher never sends anything else here, and this
//! port refuses anything else):
//!
//! * Lines are `str.splitlines()` lines, numbered from 1: split on `\n`,
//!   `\r`, `\r\n` (one break), `\x0b`, `\x0c`, `\x1c`, `\x1d` and `\x1e`;
//!   a break at the very end adds no empty line.
//! * An empty line is skipped. A line whose first character is `;` is a
//!   comment: it ends the reading when it matches
//!   `^; (?:EXECUTABLE_BLOCK_END|CONFIG_BLOCK_START)\b` (word characters
//!   are `[A-Za-z0-9_]`), and is skipped otherwise.
//! * Any other line is cut at its first `;` and `str.strip()`ped (Python
//!   whitespace: tab, `\n`, `\x0b`, `\x0c`, `\r`, `\x1c`-`\x1f`, space);
//!   an empty result is skipped, the rest is read by `_spaced`:
//!   - a line that fully matches
//!     `[GMT][-+]?[0-9][!-@\[-`{-~]*(?: [A-Z][!-@\[-`{-~]*)*` is kept as is;
//!   - a line that does not start with `[GMTgmt][-+]?[0-9]`, or starts
//!     with `[Mm]11[78]\b`, has the part before its first space upper-cased
//!     (ASCII) and the rest kept after one space (nothing when empty);
//!   - any other line is the words `[A-Za-z][^A-Za-z\s]*` it holds, each
//!     with its first letter upper-cased, joined by one space.
//!
//! The check view (`check_view = true`) is the same commands with the moves
//! the startup checks can never read left out. Between the first
//! `PRINT_START\b` command and the first `PRINT_END\b` command, a G0-G3
//! move (`G[0-3]\b`) is kept only when it extrudes
//! (`G[0-3]\b.*\bE([-+]?(?:\d+\.?\d*|\.\d+))` with a positive value, the
//! greedy `.*` taking the last such `E` word) and no extruding move has been
//! kept since the last kept command that is not one. Every other command is
//! kept. `startup.py` explains why the checks give the same answers on it.
//!
//! The guard scan (`guard_scan`) is the line-start searches of
//! `print_handy.printers.snapmaker.guard` in one pass: for each marker,
//! whether `^[ \t]*MARKER\b` matches (`re.M | re.I`), and for each heater
//! command, every target `(?<![A-Za-z_])[SRsr]([-+]?(?:\d+\.?\d*|\.\d+))`
//! in the words `([^;\n]*)` after `^[ \t]*COMMAND(?![0-9.])`, in file order.
//! Under `re.M` a line starts at the start of the text and after each `\n`
//! only. Markers and commands are words (`[A-Za-z0-9_]+`), matched without
//! regard to ASCII case.
//!
//! Float conversion is correctly rounded in both languages.

use std::borrow::Cow;

/// Version handshake with the Python dispatcher. Bump on any semantic change.
pub const U1_GCODE_VERSION: u32 = 1;

fn is_line_break(b: u8) -> bool {
    matches!(b, b'\n' | b'\r' | 0x0b | 0x0c | 0x1c | 0x1d | 0x1e)
}

/// Python `\s` and `str.isspace()` on an ASCII character.
fn is_space(b: u8) -> bool {
    matches!(b, b'\t' | b'\n' | 0x0b | 0x0c | b'\r' | 0x1c..=0x1f | b' ')
}

fn is_word(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// `!-@`, `[-`` ` and `{-~`: a printable ASCII character that is neither a space nor a letter.
fn is_plain(b: u8) -> bool {
    matches!(b, 0x21..=0x40 | 0x5b..=0x60 | 0x7b..=0x7e)
}

/// `word` at the start of `s`, followed by the end or a non-word character (`word\b`).
fn starts_with_word(s: &[u8], word: &[u8]) -> bool {
    s.starts_with(word) && s.get(word.len()).is_none_or(|&b| !is_word(b))
}

/// The `str.splitlines()` lines of `text` with their numbers (from 1).
fn lines(text: &str) -> impl Iterator<Item = (usize, &str)> {
    let bytes = text.as_bytes();
    let mut pos = 0;
    let mut number = 0;
    std::iter::from_fn(move || {
        if pos >= bytes.len() {
            return None;
        }
        let start = pos;
        let end = bytes[start..].iter().position(|&b| is_line_break(b)).map_or(bytes.len(), |i| start + i);
        pos = if end < bytes.len() && bytes[end] == b'\r' && bytes.get(end + 1) == Some(&b'\n') {
            end + 2
        } else {
            end + 1
        };
        number += 1;
        Some((number, &text[start..end]))
    })
}

fn strip(s: &str) -> &str {
    let b = s.as_bytes();
    let start = b.iter().position(|&c| !is_space(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|&c| !is_space(c)).map_or(start, |i| i + 1);
    &s[start..end]
}

/// `[GMT][-+]?[0-9][!-@\[-`{-~]*(?: [A-Z][!-@\[-`{-~]*)*`, fully matched.
fn already_spaced(s: &[u8]) -> bool {
    if !matches!(s.first(), Some(b'G' | b'M' | b'T')) {
        return false;
    }
    let mut i = 1;
    if matches!(s.get(i), Some(b'-' | b'+')) {
        i += 1;
    }
    if !s.get(i).is_some_and(u8::is_ascii_digit) {
        return false;
    }
    i += 1;
    loop {
        while i < s.len() && is_plain(s[i]) {
            i += 1;
        }
        if i == s.len() {
            return true;
        }
        if s[i] != b' ' || !s.get(i + 1).is_some_and(u8::is_ascii_uppercase) {
            return false;
        }
        i += 2;
    }
}

/// `[GMTgmt][-+]?\d` at the start.
fn classic(s: &[u8]) -> bool {
    if !matches!(s.first(), Some(b'G' | b'M' | b'T' | b'g' | b'm' | b't')) {
        return false;
    }
    let digit_at = if matches!(s.get(1), Some(b'-' | b'+')) { 2 } else { 1 };
    s.get(digit_at).is_some_and(u8::is_ascii_digit)
}

/// `[Mm]11[78]\b` at the start: M117/M118 carry text.
fn text_command(s: &[u8]) -> bool {
    matches!(s.first(), Some(b'M' | b'm'))
        && s.get(1..3) == Some(b"11".as_slice())
        && matches!(s.get(3), Some(b'7' | b'8'))
        && s.get(4).is_none_or(|&b| !is_word(b))
}

/// `startup._spaced`: a command in Klipper's reading (see the module contract).
fn spaced(line: &str) -> Cow<'_, str> {
    let s = line.as_bytes();
    if already_spaced(s) {
        return Cow::Borrowed(line);
    }
    if !classic(s) || text_command(s) {
        return match line.find(' ') {
            Some(i) if i + 1 < line.len() => {
                Cow::Owned(format!("{} {}", line[..i].to_ascii_uppercase(), &line[i + 1..]))
            }
            Some(i) => Cow::Owned(line[..i].to_ascii_uppercase()),
            None => Cow::Owned(line.to_ascii_uppercase()),
        };
    }
    let mut out = String::with_capacity(line.len());
    let mut i = 0;
    while i < s.len() {
        if !s[i].is_ascii_alphabetic() {
            i += 1;
            continue;
        }
        let mut j = i + 1;
        while j < s.len() && !s[j].is_ascii_alphabetic() && !is_space(s[j]) {
            j += 1;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        out.push(s[i].to_ascii_uppercase() as char);
        out.push_str(&line[i + 1..j]);
        i = j;
    }
    Cow::Owned(out)
}

/// `G[0-3]\b` at the start of a command.
fn is_move(s: &[u8]) -> bool {
    s.len() >= 2 && s[0] == b'G' && (b'0'..=b'3').contains(&s[1]) && s.get(2).is_none_or(|&b| !is_word(b))
}

/// Length of `[-+]?(?:\d+\.?\d*|\.\d+)` at the start of `s`, or 0.
fn number_len(s: &[u8]) -> usize {
    let sign = usize::from(matches!(s.first(), Some(b'-' | b'+')));
    let mut i = sign;
    let digits = s[i..].iter().take_while(|b| b.is_ascii_digit()).count();
    if digits > 0 {
        i += digits;
        if s.get(i) == Some(&b'.') {
            i += 1;
            i += s[i..].iter().take_while(|b| b.is_ascii_digit()).count();
        }
        return i;
    }
    if s.get(i) == Some(&b'.') {
        let decimals = s[i + 1..].iter().take_while(|b| b.is_ascii_digit()).count();
        if decimals > 0 {
            return i + 1 + decimals;
        }
    }
    0
}

/// Python `float()` of a `number_len` token. Rust's parser rejects a trailing
/// dot (`"1."`), so it gets a `0` after it first: the value is unchanged.
fn parse_number(token: &str) -> Result<f64, String> {
    let parsed = if token.ends_with('.') { format!("{token}0").parse() } else { token.parse() };
    parsed.map_err(|e| format!("bad number {token:?}: {e}"))
}

/// `startup._extrudes`: a G0-G3 move whose last `\bE<number>` word is positive.
fn extrudes(s: &[u8]) -> Result<bool, String> {
    if !is_move(s) {
        return Ok(false);
    }
    for p in (2..s.len()).rev() {
        if s[p] != b'E' || is_word(s[p - 1]) {
            continue;
        }
        let len = number_len(&s[p + 1..]);
        if len > 0 {
            // ASCII text: every byte index is a char boundary.
            let token = std::str::from_utf8(&s[p + 1..p + 1 + len]).map_err(|e| e.to_string())?;
            return Ok(parse_number(token)? > 0.0);
        }
    }
    Ok(false)
}

/// `^; (?:EXECUTABLE_BLOCK_END|CONFIG_BLOCK_START)\b`.
fn block_end(raw: &[u8]) -> bool {
    raw.strip_prefix(b"; ".as_slice())
        .is_some_and(|rest| starts_with_word(rest, b"EXECUTABLE_BLOCK_END") || starts_with_word(rest, b"CONFIG_BLOCK_START"))
}

/// The commands of `text` as `(line number, command in Klipper's reading)`, or
/// only the check view of them (see the module contract).
pub fn read_commands(text: &str, check_view: bool) -> Result<Vec<(usize, Cow<'_, str>)>, String> {
    if !text.is_ascii() {
        return Err("the native U1 G-code reader takes ASCII text only".to_string());
    }
    let mut out = Vec::new();
    let (mut started, mut ended, mut armed) = (false, false, true);
    for (number, raw) in lines(text) {
        let bytes = raw.as_bytes();
        let Some(&first) = bytes.first() else { continue };
        if first == b';' {
            if block_end(bytes) {
                break;
            }
            continue;
        }
        let cut = raw.find(';').map_or(raw, |i| &raw[..i]);
        let stripped = strip(cut);
        if stripped.is_empty() {
            continue;
        }
        let line = spaced(stripped);
        if line.is_empty() {
            continue;
        }
        let s = line.as_bytes();
        if check_view {
            if started && !ended && is_move(s) {
                if !(armed && extrudes(s)?) {
                    continue;
                }
                armed = false;
            } else {
                armed = true;
            }
            started |= starts_with_word(s, b"PRINT_START");
            ended |= starts_with_word(s, b"PRINT_END");
        }
        out.push((number, line));
    }
    Ok(out)
}

/// `name` at the start of `s`, without regard to ASCII case.
fn starts_with_ignore_case(s: &[u8], name: &[u8]) -> bool {
    s.len() >= name.len() && s[..name.len()].eq_ignore_ascii_case(name)
}

/// The values of `(?<![A-Za-z_])[SRsr](NUMBER)` found left to right in `words`.
fn targets(words: &[u8], out: &mut Vec<f64>) -> Result<(), String> {
    let mut i = 0;
    while i < words.len() {
        let after_name = i > 0 && (words[i - 1].is_ascii_alphabetic() || words[i - 1] == b'_');
        if matches!(words[i], b'S' | b'R' | b's' | b'r') && !after_name {
            let len = number_len(&words[i + 1..]);
            if len > 0 {
                let token = std::str::from_utf8(&words[i + 1..i + 1 + len]).map_err(|e| e.to_string())?;
                out.push(parse_number(token)?);
                i += 1 + len;
                continue;
            }
        }
        i += 1;
    }
    Ok(())
}

/// The guard's line-start searches in one pass (see the module contract): whether each marker
/// starts a line, and every S/R target of each heater command.
pub fn guard_scan(text: &str, markers: &[String], commands: &[String]) -> Result<(Vec<bool>, Vec<Vec<f64>>), String> {
    if !text.is_ascii() {
        return Err("the native U1 guard scan takes ASCII text only".to_string());
    }
    for name in markers.iter().chain(commands) {
        if name.is_empty() || !name.bytes().all(is_word) {
            return Err(format!("the native U1 guard scan takes word names only, not {name:?}"));
        }
    }
    let mut found = vec![false; markers.len()];
    let mut values = vec![Vec::new(); commands.len()];
    for line in text.as_bytes().split(|&b| b == b'\n') {
        let start = line.iter().position(|&b| b != b' ' && b != b'\t').unwrap_or(line.len());
        let rest = &line[start..];
        // Every marker and command starts with a word character, so a blank or comment line holds none.
        if !rest.first().is_some_and(|&b| is_word(b)) {
            continue;
        }
        for (hit, marker) in found.iter_mut().zip(markers) {
            let m = marker.as_bytes();
            if !*hit && starts_with_ignore_case(rest, m) && rest.get(m.len()).is_none_or(|&b| !is_word(b)) {
                *hit = true;
            }
        }
        for (out, command) in values.iter_mut().zip(commands) {
            let c = command.as_bytes();
            if starts_with_ignore_case(rest, c) && rest.get(c.len()).is_none_or(|&b| !(b.is_ascii_digit() || b == b'.')) {
                let words = &rest[c.len()..];
                targets(&words[..words.iter().position(|&b| b == b';').unwrap_or(words.len())], out)?;
            }
        }
    }
    Ok((found, values))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(text: &str, view: bool) -> Vec<(usize, String)> {
        read_commands(text, view).unwrap().into_iter().map(|(n, l)| (n, l.into_owned())).collect()
    }

    fn pairs(items: &[(usize, &str)]) -> Vec<(usize, String)> {
        items.iter().map(|&(n, l)| (n, l.to_string())).collect()
    }

    #[test]
    fn klipper_reading_of_a_line() {
        for (line, want) in [
            ("G1X10Y10E1", "G1 X10 Y10 E1"),
            ("G1X10Y10E.5", "G1 X10 Y10 E.5"),
            ("g1 x20 y20 e1", "G1 X20 Y20 E1"),
            ("G1  X10\tY10", "G1 X10 Y10"),
            ("G1 X10 Y10 E1", "G1 X10 Y10 E1"),
            ("m104 t2 s220", "M104 T2 S220"),
            ("M104T2S300", "M104 T2 S300"),
            ("T1", "T1"),
            ("t1", "T1"),
            ("M117 hello world", "M117 hello world"),
            ("m117 Hello  World", "M117 Hello  World"),
            ("M118 x y", "M118 x y"),
            ("print_start", "PRINT_START"),
            ("sm_print_auto_feed extruder=1", "SM_PRINT_AUTO_FEED extruder=1"),
            ("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200"),
            ("G1 10 x5", "G1 X5"),
            ("M1170", "M1170"),
            ("m1170 a", "M1170 A"),
            ("foo\tbar baz", "FOO\tBAR baz"),
            ("G1\x1fX1", "G1 X1"),
        ] {
            assert_eq!(spaced(line), want, "{line:?}");
        }
    }

    #[test]
    fn lines_split_like_python_splitlines() {
        let got: Vec<_> = lines("a\r\nb\rc\x0bd\x0ce\x1cf\x1dg\x1eh\x1fi\n\nj\n").collect();
        assert_eq!(got, vec![(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e"), (6, "f"), (7, "g"), (8, "h\x1fi"),
                             (9, ""), (10, "j")]);
        assert_eq!(lines("\n").collect::<Vec<_>>(), vec![(1, "")]);
        assert_eq!(lines("").count(), 0);
        assert_eq!(lines("a\n\r").collect::<Vec<_>>(), vec![(1, "a"), (2, "")]);
    }

    #[test]
    fn comments_and_the_config_block_cut_off() {
        let text = "; a comment\n\n   ; an indented comment\n;G1 X1 E1\nG1 X1 ; E5\nG1;\nm104 s200 ; hot\n";
        assert_eq!(read(text, false), pairs(&[(5, "G1 X1"), (6, "G1"), (7, "M104 S200")]));
        for (marker, cut) in [("; CONFIG_BLOCK_START", true), ("; EXECUTABLE_BLOCK_END", true),
                              ("; CONFIG_BLOCK_START extra", true), (";CONFIG_BLOCK_START", false),
                              ("  ; CONFIG_BLOCK_START", false), ("; CONFIG_BLOCK_STARTS", false),
                              ("; CONFIG_BLOCK_START-1", true)] {
            let text = format!("PRINT_START\nT1\n{marker}\nT3\n");
            assert_eq!(read(&text, false).len(), if cut { 2 } else { 3 }, "{marker:?}");
        }
    }

    #[test]
    fn non_ascii_text_is_refused() {
        assert!(read_commands("G1 X1 ; café\n", false).is_err());
    }

    #[test]
    fn extrusion_reads_the_last_e_word() {
        for (line, want) in [("G1 X1 E1", true), ("G1 X1 E-1", false), ("G1 E1 E-1", false), ("G1 E-1 E1", true),
                             ("G1 X1 E0", false), ("G1 X1 E.5", true), ("G1 X1 E5.", true), ("G1 X1 E+1", true),
                             ("G10 E1", false), ("G1 XE1", false), ("G1 X1 E1 E", true), ("G1.5 E1", true),
                             ("M104 E1", false), ("G1 X1", false), ("G1 E-.", false), ("G1 E1-", true)] {
            assert_eq!(extrudes(line.as_bytes()), Ok(want), "{line:?}");
        }
        let tiny = format!("G1 E0.{}1", "0".repeat(400));
        assert_eq!(extrudes(tiny.as_bytes()), Ok(false), "underflows to 0.0 as in Python");
    }

    #[test]
    fn the_check_view_leaves_out_only_moves_inside_the_print() {
        let text = "M73 P0\nG1 X1 E1\nG1 X1\nPRINT_START\nT0\nG1 X1\nG1 X2 E1\nG1 X3 E1\nM104 S200\nG1 X4 E.5\n\
                    G1 X5 E1\nG0 X6\nPRINT_END\nG1 X6 E1\nG1 X7\n";
        assert_eq!(read(text, true), pairs(&[(1, "M73 P0"), (2, "G1 X1 E1"), (3, "G1 X1"), (4, "PRINT_START"),
                                            (5, "T0"), (7, "G1 X2 E1"), (9, "M104 S200"), (10, "G1 X4 E.5"),
                                            (13, "PRINT_END"), (14, "G1 X6 E1"), (15, "G1 X7")]));
        // Without a PRINT_START nothing is left out; an end before the start ends nothing.
        assert_eq!(read("G1 X1 E1\nG1 X2 E1\n", true).len(), 2);
        assert_eq!(read("PRINT_END\nPRINT_START\nG1 X1 E1\nG1 X2 E1\n", true).len(), 4);
    }

    fn scan(text: &str) -> (Vec<bool>, Vec<Vec<f64>>) {
        let markers = ["START_PRINT", "project_file"].map(String::from);
        let commands = ["M104", "M140"].map(String::from);
        guard_scan(text, &markers, &commands).unwrap()
    }

    #[test]
    fn the_guard_scan_reads_line_starts_without_regard_to_case() {
        assert_eq!(scan(" \tstart_print X\nPROJECT_FILEX\n"), (vec![true, false], vec![vec![], vec![]]));
        assert_eq!(scan(";START_PRINT\n\x0bSTART_PRINT\nM117 START_PRINT\n").0, vec![false, false]);
        assert_eq!(scan("a\rSTART_PRINT\nproject_file\n").0, vec![false, true], "only a newline starts a line");
    }

    #[test]
    fn the_guard_scan_reads_every_heater_target() {
        let (_, values) = scan("M104 S200 R.5 ; S999\nm104s210\nM1040 S1\nM104.1 S1\n M104 T1 S-5 XS9 _S7 S+3.\n\
                                M104 S1\rM104 S2\nM140 S60 S\nM104 SS5 s4\n");
        assert_eq!(values, vec![vec![200.0, 0.5, 210.0, -5.0, 3.0, 1.0, 2.0, 4.0], vec![60.0]]);
    }

    #[test]
    fn the_guard_scan_refuses_what_it_does_not_implement() {
        assert!(guard_scan("M104 S1 ; é\n", &[], &["M104".to_string()]).is_err());
        assert!(guard_scan("M104 S1\n", &["A.B".to_string()], &[]).is_err());
        assert!(guard_scan("M104 S1\n", &[], &[String::new()]).is_err());
    }
}
