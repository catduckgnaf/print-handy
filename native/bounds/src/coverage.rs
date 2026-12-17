//! Native port of the support coverage G-code scan (#2171).
//!
//! The Python oracle is `print_handy.core.support_clearance._GcodeScan`,
//! which stays forever as the fallback. `scan` walks the text once and
//! returns the model bounds, the model height, the support segments and,
//! for every distinct start-marker line in first-appearance order, the
//! bounds of the moves made under that line. The naming of object
//! instances (`_instance_key`: URL unquoting, the name normalization, the
//! Orca id/copy suffix) never leaves Python: the dispatcher maps each line
//! to its instance and merges the lines of one instance. Each bound comes
//! with the number of the move that set it, so the merge keeps the value
//! the oracle keeps: among equal values (the two zeros) the first seen.
//!
//! The contract, for pure-ASCII text (the dispatcher never sends anything
//! else here):
//!
//! * Lines are `str.splitlines()` lines: split on `\n`, `\r`, `\x0b`,
//!   `\x0c`, `\x1c`, `\x1d` and `\x1e` (`\r\n` is one break; splitting it
//!   as two only adds an empty line, which matches nothing). Each line is
//!   stripped of Python whitespace, which inside a line is space, tab or
//!   `\x1f`.
//! * A line starting with `;TYPE:` (case-sensitive) sets the feature type
//!   to the rest of the line, stripped and lowercased, and is nothing
//!   else: never a marker, never a move. A type holding `support` is
//!   support; one holding `interface` marks its segments as interface.
//! * A start marker is `EXCLUDE_OBJECT_START|;\s*printing object` found
//!   anywhere in the line, case-insensitively; an end marker is
//!   `EXCLUDE_OBJECT_END|;\s*stop printing object`, looked for only on a
//!   line that is not a start marker.
//! * "The text has objects" is the start pattern searched over the whole
//!   text, where `\s*` may also cross line breaks and a `;TYPE:` line
//!   counts. It can be true with no start-marker line at all.
//! * A move line matches `^\s*G0?1(?=\s|$)([^;]*)` case-insensitively.
//!   In its words, `([XYZE])\s*(-?\d+(?:\.\d+)?|-?\.\d+)` is found left
//!   to right without overlap, case-insensitively, with no word boundary:
//!   `X1E5` reads X=1 and then an E word. An E word means the move
//!   extrudes; X, Y and Z set that axis (the last one wins).
//! * Four position trackers run side by side, exactly as the four legacy
//!   functions the oracle folds together:
//!   - segments: every move updates X, Y and Z (Z starts at 0); an
//!     extruding move under a support type with X and Y known records
//!     (start x, start y, start z, x, y, z, interface), where an unknown
//!     start X or Y is the end value;
//!   - model bounds and height: skipped on a marker line when the text
//!     has objects; otherwise the move updates X, Y and Z (Z starts at
//!     0), and an extruding, non-support move inside an object (or
//!     anywhere, when the text has no objects) grows the bounds when X
//!     and Y are known and raises the height;
//!   - object bounds: skipped on every marker line; inside an object
//!     block the move updates one X and Y shared by all blocks, and an
//!     extruding, non-support move with X and Y known grows the bounds
//!     kept for the block's start line.
//! * Bounds grow by strict `<` and `>`, so the first value seen wins among
//!   equals (the sign of a zero included), and the height rises by `>`.
//!
//! Float conversion is correctly rounded in both languages.

use std::collections::HashMap;

/// Version handshake with the Python dispatcher. Bump on any semantic change.
pub const COVERAGE_SCAN_VERSION: u32 = 1;

/// Bytes of one packed segment: six little-endian f64 and one bool byte
/// (Python `struct` format `<6d?`).
pub const SEGMENT_BYTES: usize = 49;

pub type Bounds = (f64, f64, f64, f64);

/// The bounds of the moves made under one start-marker line, and the
/// number of the move that set each of the four (low x, low y, high x,
/// high y). Move numbers rise through the file.
#[derive(Debug, PartialEq, Clone, Copy)]
pub struct Marked {
    pub bounds: Bounds,
    pub set_at: [u64; 4],
}

/// What `scan` returns.
#[derive(Debug, PartialEq)]
pub struct Scan<'a> {
    /// Whether the start pattern matches anywhere in the text.
    pub has_objects: bool,
    pub model_bounds: Option<Bounds>,
    pub model_height: Option<f64>,
    /// Every distinct start-marker line (stripped), in first-appearance
    /// order, with the bounds extruded under it (None when nothing was).
    pub markers: Vec<(&'a [u8], Option<Marked>)>,
    /// `SEGMENT_BYTES` per support segment, in file order.
    pub segments: Vec<u8>,
}

fn is_line_break(b: u8) -> bool {
    matches!(b, b'\n' | b'\r' | 0x0b | 0x0c | 0x1c | 0x1d | 0x1e)
}

fn is_inline_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | 0x1f)
}

/// Python `str.strip()` of one `splitlines()` line of ASCII text.
fn strip(mut line: &[u8]) -> &[u8] {
    while let Some((&first, rest)) = line.split_first() {
        if !is_inline_space(first) {
            break;
        }
        line = rest;
    }
    while let Some((&last, rest)) = line.split_last() {
        if !is_inline_space(last) {
            break;
        }
        line = rest;
    }
    line
}

fn starts_with_ci(s: &[u8], word: &[u8]) -> bool {
    s.len() >= word.len() && s[..word.len()].eq_ignore_ascii_case(word)
}

fn contains(haystack: &[u8], needle: &[u8]) -> bool {
    haystack.windows(needle.len()).any(|w| w == needle)
}

const EXCLUDE_START: &[u8] = b"EXCLUDE_OBJECT_START";
const EXCLUDE_END: &[u8] = b"EXCLUDE_OBJECT_END";
const PRINTING: &[u8] = b"printing object";
const STOP_PRINTING: &[u8] = b"stop printing object";

#[derive(Clone, Copy, PartialEq)]
enum Marker {
    None,
    Start,
    End,
}

/// False when the line cannot hold a marker: every marker pattern has a `;`
/// or an `_`. Most lines of a G-code are moves with neither, and this
/// test runs over them sixteen bytes at a time.
fn may_mark(line: &[u8]) -> bool {
    let mut chunks = line.chunks_exact(16);
    for chunk in &mut chunks {
        let mut hit = false;
        for &b in chunk {
            hit |= b == b';' || b == b'_';
        }
        if hit {
            return true;
        }
    }
    chunks.remainder().iter().any(|&b| b == b';' || b == b'_')
}

/// The marker a stripped line is: a start marker anywhere in it wins,
/// else an end marker anywhere in it.
fn marker(line: &[u8]) -> Marker {
    if !may_mark(line) {
        return Marker::None;
    }
    let mut end = false;
    for (i, &b) in line.iter().enumerate() {
        match b {
            b'E' | b'e' => {
                let rest = &line[i..];
                if starts_with_ci(rest, EXCLUDE_START) {
                    return Marker::Start;
                }
                if !end && starts_with_ci(rest, EXCLUDE_END) {
                    end = true;
                }
            }
            b';' => {
                let mut j = i + 1;
                while j < line.len() && is_inline_space(line[j]) {
                    j += 1;
                }
                let rest = &line[j..];
                if starts_with_ci(rest, PRINTING) {
                    return Marker::Start;
                }
                if !end && starts_with_ci(rest, STOP_PRINTING) {
                    end = true;
                }
            }
            _ => {}
        }
    }
    if end {
        Marker::End
    } else {
        Marker::None
    }
}

/// The start pattern over the whole text: `\s*` may cross line breaks. The
/// scan finds the same answer line by line; this is the reference the
/// tests hold it to.
#[cfg(test)]
fn text_has_start(text: &[u8]) -> bool {
    for (i, &b) in text.iter().enumerate() {
        match b {
            b'E' | b'e' => {
                if starts_with_ci(&text[i..], EXCLUDE_START) {
                    return true;
                }
            }
            b';' => {
                let mut j = i + 1;
                while j < text.len() && (is_inline_space(text[j]) || is_line_break(text[j])) {
                    j += 1;
                }
                if starts_with_ci(&text[j..], PRINTING) {
                    return true;
                }
            }
            _ => {}
        }
    }
    false
}

/// The words of a move line (after `G1` or `G01`, up to the first `;`), or None.
fn move_words(line: &[u8]) -> Option<&[u8]> {
    let mut i = 0;
    while i < line.len() && is_inline_space(line[i]) {
        i += 1;
    }
    if i >= line.len() || !matches!(line[i], b'G' | b'g') {
        return None;
    }
    i += 1;
    if line.get(i) == Some(&b'0') && line.get(i + 1) == Some(&b'1') {
        i += 2;
    } else if line.get(i) == Some(&b'1') {
        i += 1;
    } else {
        return None;
    }
    let rest = &line[i..];
    if let Some(&next) = rest.first() {
        if !is_inline_space(next) {
            return None;
        }
    }
    let end = rest.iter().position(|&b| b == b';').unwrap_or(rest.len());
    Some(&rest[..end])
}

const POW10: [f64; 16] = [1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15];

/// `-?\d+(?:\.\d+)?|-?\.\d+` at the start of `s`: its length (0 when it
/// does not match) and, when `want` is set, its value as Python's
/// `float()` reads it.
///
/// A number of at most 15 digits is an integer below 2^53 over a power of
/// ten of at most 10^15. Both are exact doubles, and one IEEE division of
/// exact operands is correctly rounded, so the quotient is the double
/// nearest the decimal: the same one `float()` and `str::parse` return.
/// Longer numbers go to `str::parse`, which is correctly rounded as well.
fn number(s: &[u8], want: bool) -> Result<(usize, f64), String> {
    let mut i = 0;
    let negative = s.first() == Some(&b'-');
    if negative {
        i = 1;
    }
    let digits_start = i;
    let mut mantissa = 0u64;
    let mut digits = 0usize;
    while i < s.len() && s[i].is_ascii_digit() {
        mantissa = mantissa.wrapping_mul(10).wrapping_add(u64::from(s[i] - b'0'));
        i += 1;
    }
    digits += i - digits_start;
    let mut scale = 0usize;
    if i + 1 < s.len() && s[i] == b'.' && s[i + 1].is_ascii_digit() {
        i += 1;
        let fraction_start = i;
        while i < s.len() && s[i].is_ascii_digit() {
            mantissa = mantissa.wrapping_mul(10).wrapping_add(u64::from(s[i] - b'0'));
            i += 1;
        }
        scale = i - fraction_start;
        digits += scale;
    }
    if digits == 0 {
        return Ok((0, 0.0));
    }
    if !want {
        return Ok((i, 0.0));
    }
    if digits <= 15 {
        let value = mantissa as f64 / POW10[scale];
        return Ok((i, if negative { -value } else { value }));
    }
    let text = std::str::from_utf8(&s[..i]).map_err(|e| e.to_string())?;
    let value: f64 = text.parse().map_err(|e| format!("bad number {text:?}: {e}"))?;
    Ok((i, value))
}

#[derive(Default)]
struct Words {
    extrudes: bool,
    x: Option<f64>,
    y: Option<f64>,
    z: Option<f64>,
}

fn read_words(words: &[u8]) -> Result<Words, String> {
    let mut out = Words::default();
    let mut i = 0;
    while i < words.len() {
        let axis = words[i].to_ascii_uppercase();
        if matches!(axis, b'X' | b'Y' | b'Z' | b'E') {
            let mut j = i + 1;
            while j < words.len() && is_inline_space(words[j]) {
                j += 1;
            }
            let (len, value) = number(&words[j..], axis != b'E')?;
            if len > 0 {
                match axis {
                    b'E' => out.extrudes = true,
                    b'X' => out.x = Some(value),
                    b'Y' => out.y = Some(value),
                    _ => out.z = Some(value),
                }
                i = j + len;
                continue;
            }
        }
        i += 1;
    }
    Ok(out)
}

/// Bounds that grow by strict comparison: the first value seen wins among
/// equals. `set_at` is the move number that set each bound.
#[derive(Clone, Copy)]
struct Grow {
    set: bool,
    lo: (f64, f64),
    hi: (f64, f64),
    set_at: [u64; 4],
}

impl Grow {
    const EMPTY: Grow = Grow { set: false, lo: (0.0, 0.0), hi: (0.0, 0.0), set_at: [0; 4] };

    #[inline]
    fn add(&mut self, x: f64, y: f64, at: u64) {
        if !self.set {
            *self = Grow { set: true, lo: (x, y), hi: (x, y), set_at: [at; 4] };
            return;
        }
        if x < self.lo.0 {
            self.lo.0 = x;
            self.set_at[0] = at;
        }
        if x > self.hi.0 {
            self.hi.0 = x;
            self.set_at[2] = at;
        }
        if y < self.lo.1 {
            self.lo.1 = y;
            self.set_at[1] = at;
        }
        if y > self.hi.1 {
            self.hi.1 = y;
            self.set_at[3] = at;
        }
    }

    fn bounds(&self) -> Option<Bounds> {
        self.set.then_some((self.lo.0, self.lo.1, self.hi.0, self.hi.1))
    }

    fn marked(&self) -> Option<Marked> {
        self.bounds().map(|bounds| Marked { bounds, set_at: self.set_at })
    }
}

/// The pass found a start pattern in a text it was walking as one with no
/// objects: walk it again as one that has them.
struct HasObjects;

/// One pass over `text`.
pub fn scan(text: &[u8]) -> Result<Scan<'_>, String> {
    // Whether the text has objects decides how the model scan reads every
    // line, the ones before the first marker included. The pass starts as
    // if it had none and starts over at the first sign that it has, which
    // in a slicer's output is within the first object of the first layer.
    match walk(text, false)? {
        Ok(found) => Ok(found),
        Err(HasObjects) => match walk(text, true)? {
            Ok(found) => Ok(found),
            Err(HasObjects) => Err("the coverage scan restarted twice".to_string()),
        },
    }
}

fn walk(text: &[u8], has_objects: bool) -> Result<Result<Scan<'_>, HasObjects>, String> {
    let mut ids: HashMap<&[u8], usize> = HashMap::new();
    let mut lines: Vec<&[u8]> = Vec::new();
    let mut objects: Vec<Grow> = Vec::new();

    let mut support = false;
    let mut interface = false;
    // A line ended in `;` (and only blank lines followed): `printing object`
    // at the start of the next line completes the start pattern across them.
    let mut open_comment = false;
    // model bounds and height, gated by in_object
    let mut in_object = !has_objects;
    let (mut mb_x, mut mb_y): (Option<f64>, Option<f64>) = (None, None);
    let mut model = Grow::EMPTY;
    let mut h_z = 0.0_f64;
    let mut h_top: Option<f64> = None;
    // object bounds, gated by the current instance block
    let mut current: Option<usize> = None;
    let (mut ob_x, mut ob_y): (Option<f64>, Option<f64>) = (None, None);
    // support segments: every move
    let (mut v_x, mut v_y): (Option<f64>, Option<f64>) = (None, None);
    let mut v_z = 0.0_f64;
    let mut segments: Vec<u8> = Vec::new();
    let mut moves = 0u64;

    for raw in text.split(|&b| is_line_break(b)) {
        let line = strip(raw);
        if line.is_empty() {
            continue;
        }
        if !has_objects && open_comment && starts_with_ci(line, PRINTING) {
            return Ok(Err(HasObjects));
        }
        open_comment = line[line.len() - 1] == b';';
        if line.starts_with(b";TYPE:") {
            if !has_objects && marker(line) == Marker::Start {
                return Ok(Err(HasObjects));
            }
            let kind = strip(&line[6..]).to_ascii_lowercase();
            support = contains(&kind, b"support");
            interface = contains(&kind, b"interface");
            continue;
        }
        let mark = marker(line);
        match mark {
            Marker::Start => {
                if !has_objects {
                    return Ok(Err(HasObjects));
                }
                let id = *ids.entry(line).or_insert_with(|| {
                    lines.push(line);
                    objects.push(Grow::EMPTY);
                    lines.len() - 1
                });
                current = Some(id);
                in_object = true;
            }
            Marker::End => {
                current = None;
                if has_objects {
                    in_object = false;
                }
            }
            Marker::None => {}
        }
        let Some(words) = move_words(line) else { continue };
        let w = read_words(words)?;
        moves += 1;

        let (start_x, start_y, start_z) = (v_x, v_y, v_z);
        if w.x.is_some() {
            v_x = w.x;
        }
        if w.y.is_some() {
            v_y = w.y;
        }
        if let Some(z) = w.z {
            v_z = z;
        }
        if w.extrudes && support {
            if let (Some(x), Some(y)) = (v_x, v_y) {
                let mut record = [0u8; SEGMENT_BYTES];
                for (k, value) in [start_x.unwrap_or(x), start_y.unwrap_or(y), start_z, x, y, v_z].into_iter().enumerate() {
                    record[k * 8..k * 8 + 8].copy_from_slice(&value.to_le_bytes());
                }
                record[48] = u8::from(interface);
                segments.extend_from_slice(&record);
            }
        }
        if mark != Marker::None && has_objects {
            continue;
        }

        if w.x.is_some() {
            mb_x = w.x;
        }
        if w.y.is_some() {
            mb_y = w.y;
        }
        if let Some(z) = w.z {
            h_z = z;
        }
        if w.extrudes && in_object && !support {
            if let (Some(x), Some(y)) = (mb_x, mb_y) {
                model.add(x, y, moves);
            }
            if h_top.map_or(true, |top| h_z > top) {
                h_top = Some(h_z);
            }
        }
        if mark != Marker::None {
            continue;
        }

        if let Some(id) = current {
            if w.x.is_some() {
                ob_x = w.x;
            }
            if w.y.is_some() {
                ob_y = w.y;
            }
            if w.extrudes && !support {
                if let (Some(x), Some(y)) = (ob_x, ob_y) {
                    objects[id].add(x, y, moves);
                }
            }
        }
    }
    Ok(Ok(Scan {
        has_objects,
        model_bounds: model.bounds(),
        model_height: h_top,
        markers: lines.into_iter().zip(objects.iter().map(Grow::marked)).collect(),
        segments,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    type Segment = (f64, f64, f64, f64, f64, f64, bool);

    fn unpack(bytes: &[u8]) -> Vec<Segment> {
        assert_eq!(bytes.len() % SEGMENT_BYTES, 0);
        bytes
            .chunks(SEGMENT_BYTES)
            .map(|c| {
                let f = |k: usize| f64::from_le_bytes(c[k * 8..k * 8 + 8].try_into().unwrap());
                (f(0), f(1), f(2), f(3), f(4), f(5), c[48] != 0)
            })
            .collect()
    }

    fn run(text: &str) -> Scan<'_> {
        let got = scan(text.as_bytes()).unwrap();
        assert_eq!(got.has_objects, text_has_start(text.as_bytes()), "{text:?}");
        got
    }

    fn boxes(got: &Scan<'_>) -> Vec<Option<Bounds>> {
        got.markers.iter().map(|(_, m)| m.map(|m| m.bounds)).collect()
    }

    #[test]
    fn a_text_without_markers_counts_every_model_move() {
        let got = run(";TYPE:Outer wall\nG1 X10 Y20 E1\nG1 X5 Y30 Z0.4 E1\nG1 X99 Y99\n");
        assert!(!got.has_objects);
        assert_eq!(got.model_bounds, Some((5.0, 20.0, 10.0, 30.0)));
        assert_eq!(got.model_height, Some(0.4));
        assert!(got.markers.is_empty());
        assert!(got.segments.is_empty());
    }

    #[test]
    fn support_moves_become_segments_and_never_model() {
        let got = run("G1 X1 Y2 Z0.2\n;TYPE:Support\nG1 X3 Y4 E1\n;TYPE:Support interface\nG1 X5 E1\n\
                       ;TYPE: Inner Wall \nG1 X7 Y8 E1\n");
        assert_eq!(unpack(&got.segments),
                   vec![(1.0, 2.0, 0.2, 3.0, 4.0, 0.2, false), (3.0, 4.0, 0.2, 5.0, 4.0, 0.2, true)]);
        assert_eq!(got.model_bounds, Some((7.0, 8.0, 7.0, 8.0)));
    }

    #[test]
    fn a_segment_with_no_start_uses_its_end() {
        let got = run(";TYPE:support\nG1 X3 E1\nG1 Y4 E1\n");
        assert_eq!(unpack(&got.segments), vec![(3.0, 4.0, 0.0, 3.0, 4.0, 0.0, false)]);
    }

    #[test]
    fn markers_gate_the_model_and_split_the_start_lines() {
        let text = "G1 X100 Y100 E1\n; printing object a id:0 copy 0\nG1 X1 Y1 E1\nG1 X2 Y3 E1\n\
                    ; stop printing object a id:0 copy 0\nG1 X50 Y50 E1\n\
                    EXCLUDE_OBJECT_START NAME=b\nG1 X9 Y9 E1\nEXCLUDE_OBJECT_END NAME=b\n\
                    ; printing object a id:0 copy 0\nG1 X0 Y2 E1\n";
        let got = run(text);
        assert!(got.has_objects);
        assert_eq!(got.model_bounds, Some((0.0, 1.0, 9.0, 9.0)));
        assert_eq!(got.markers.iter().map(|(l, _)| *l).collect::<Vec<_>>(),
                   vec![b"; printing object a id:0 copy 0".as_slice(), b"EXCLUDE_OBJECT_START NAME=b"]);
        assert_eq!(boxes(&got), vec![Some((0.0, 1.0, 2.0, 3.0)), Some((9.0, 9.0, 9.0, 9.0))]);
        // moves are numbered through the file: the first is the one outside any object
        assert_eq!(got.markers[0].1.unwrap().set_at, [6, 2, 3, 3]);
        assert_eq!(got.markers[1].1.unwrap().set_at, [5, 5, 5, 5]);
    }

    #[test]
    fn a_marker_line_is_never_a_model_or_object_move_but_is_a_segment() {
        let text = ";TYPE:Support\nG1 X1 Y1\nG1 X2 Y2 E1 ; printing object a\n;TYPE:Wall\n\
                    G1 X3 Y3 E1 ; stop printing object a\nG1 X4 Y4 E1\n";
        let got = run(text);
        assert_eq!(unpack(&got.segments), vec![(1.0, 1.0, 0.0, 2.0, 2.0, 0.0, false)]);
        // the end-marker move is skipped by the model scan, and the block is closed after it
        assert_eq!(got.model_bounds, None);
        assert_eq!(boxes(&got), vec![None]);
    }

    #[test]
    fn end_markers_alone_still_skip_the_object_scan_only() {
        let got = run("G1 X1 Y1 E1 ; stop printing object a\nG1 X2 Y2 E1\n");
        assert!(!got.has_objects);
        assert_eq!(got.model_bounds, Some((1.0, 1.0, 2.0, 2.0)));
    }

    #[test]
    fn moves_before_the_first_marker_are_read_as_in_a_text_with_objects() {
        // The pass starts over at the first start marker: the end-marker move
        // before it must not have moved the model scan's position.
        let got = run("G1 Y7 ; stop printing object a\nG1 X5\n; printing object a\nG1 X6 E1\nG1 Y8 E1\n");
        assert_eq!(got.model_bounds, Some((6.0, 8.0, 6.0, 8.0)));
        assert_eq!(boxes(&got), vec![Some((6.0, 8.0, 6.0, 8.0))]);
    }

    #[test]
    fn a_start_across_lines_or_in_a_type_line_has_objects_but_no_marker_line() {
        for text in [";\n \nprinting object a\nG1 X1 Y1 E1\n", ";TYPE:; printing object\nG1 X1 Y1 E1\n",
                     "G1 X1 Y1 E1\nM117 ;\x1f\r\n\t\n  PRINTING OBJECT\n", ";TYPE:a;\nprinting object\nG1 X1 Y1 E1\n",
                     ";TYPE:exclude_object_start\nG1 X1 Y1 E1\n"] {
            let got = run(text);
            assert!(got.has_objects && got.markers.is_empty(), "{text:?}");
            assert_eq!(got.model_bounds, None, "{text:?}");
        }
        for text in [";\nG1 X1 Y1 E1\nprinting object a\n", "; a\nprinting object a\nG1 X1 Y1 E1\n",
                     ";\nstop printing object\nG1 X1 Y1 E1\n"] {
            let got = run(text);
            assert!(!got.has_objects, "{text:?}");
            assert_eq!(got.model_bounds, Some((1.0, 1.0, 1.0, 1.0)), "{text:?}");
        }
    }

    #[test]
    fn marker_spellings_read_like_the_patterns() {
        assert!(marker(b"exclude_object_start name=a") == Marker::Start);
        assert!(marker(b";\t\x1fPRINTING OBJECT a") == Marker::Start);
        assert!(marker(b"x ; stop printing object a ; printing object b") == Marker::Start);
        assert!(marker(b"EXCLUDE_OBJECT_END NAME=a") == Marker::End);
        assert!(marker(b";stop  printing object") == Marker::None);
        assert!(marker(b"; printing  object") == Marker::None);
        assert!(marker(b"printing object a") == Marker::None);
    }

    #[test]
    fn move_lines_are_g1_or_g01_followed_by_space_or_the_end() {
        for line in ["G1 X1", "g01\tX1", "G1", "G01\x1fX1", "  G1 X1"] {
            assert!(move_words(line.as_bytes()).is_some(), "{line:?}");
        }
        for line in ["G0 X1", "G10 X1", "G001 X1", "G1X1", "G1;X1", "G11", "M1 X1", "; G1 X1", "G"] {
            assert!(move_words(line.as_bytes()).is_none(), "{line:?}");
        }
    }

    #[test]
    fn words_read_like_the_pattern() {
        let w = read_words(b" X1E5 Y-.5 Z 2.").unwrap();
        assert_eq!((w.x, w.y, w.z, w.extrudes), (Some(1.0), Some(-0.5), Some(2.0), true));
        let w = read_words(b" X- Y. E Z-").unwrap();
        assert_eq!((w.x, w.y, w.z, w.extrudes), (None, None, None, false));
        let w = read_words(b" X1 X2 x3.5.7 E.").unwrap();
        assert_eq!((w.x, w.extrudes), (Some(3.5), false));
        let w = read_words(b" FX7 EX1 ey2").unwrap();
        assert_eq!((w.x, w.y, w.extrudes), (Some(1.0), Some(2.0), false));
    }

    #[test]
    fn the_first_of_equal_bounds_keeps_its_zero_sign() {
        let got = run("G1 X-0 Y0 E1\nG1 X0 Y-0 E1\n");
        let (x0, y0, x1, y1) = got.model_bounds.unwrap();
        assert!(x0.is_sign_negative() && x1.is_sign_negative());
        assert!(y0.is_sign_positive() && y1.is_sign_positive());
    }

    #[test]
    fn every_python_line_break_splits_and_inline_space_does_not() {
        let got = run("M117 a\rG1 X1 Y1 E1\x0bG1 X2 Y2 E1\x1cG1 X3 Y3 E1\x1f\n");
        assert_eq!(got.model_bounds, Some((1.0, 1.0, 3.0, 3.0)));
    }
}
