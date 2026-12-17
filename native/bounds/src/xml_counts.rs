//! Native port of the intake resource guard's XML counts (#2154).
//!
//! The Python oracle is `print_handy.core.intake_resources._stream_counts`
//! (Expat with `namespace_separator='}'`), which stays forever as the
//! fallback. This counter streams one `.model` member and answers only one
//! of two things:
//!
//! * a pass: the exact running totals the Python handlers reach for the
//!   member (elements, vertices, triangles, estimated geometry bytes,
//!   non-geometry payload bytes and geometry attribute bytes), added to the
//!   totals the earlier members left; or
//! * a decline: the Python path then reads the member and decides it
//!   (its refusal, its `ParseError`, or its own pass).
//!
//! It never refuses by itself. Whenever the Python path would refuse (any
//! limit crossed, a document type declaration) or the input is outside the
//! subset this counter reproduces exactly, it declines. The subset:
//!
//! * UTF-8 only: an optional UTF-8 byte order mark, an optional XML
//!   declaration with version 1.0, encoding UTF-8 (any case) and standalone
//!   yes/no. Every byte is a valid XML character: no C0 control other than
//!   tab, LF and CR, no DEL, valid UTF-8 without U+FFFE/U+FFFF.
//! * Names are ASCII QNames (`[A-Za-z_][A-Za-z0-9._-]*`, at most one colon
//!   between two such parts). A non-ASCII name declines.
//! * Namespaces as Expat reports them with the `}` separator: an element is
//!   `uri}local` under its prefix or the default namespace, an unprefixed
//!   attribute is just its local name, `xml:` is the XML namespace, and
//!   `xmlns`/`xmlns:p` declarations are not reported. A declaration whose
//!   URI holds a reference, a tab/CR/LF, `}`, `<` or a non-ASCII byte, an
//!   empty prefixed URI, a reserved prefix or URI, an unbound prefix, and a
//!   duplicate attribute (raw or expanded) decline.
//! * Text is counted after newline normalization (CRLF and a lone CR are one
//!   LF), with the five predefined entities and valid character references
//!   decoded; attribute values are normalized as XML requires (a literal
//!   tab, CR, LF or CRLF is one space; a character reference keeps its
//!   character). Byte counts are UTF-8 lengths.
//! * Comments, processing instructions and CDATA sections are read exactly
//!   (CDATA text counts like other text). A document type declaration,
//!   `]]>` in text, an undefined entity, text outside the root element and
//!   any other malformed construct decline.
//! * The token guard: Python refuses when Expat's unfinished token passes
//!   `MAX_XML_TOKEN_BYTES`. The Python side passes a bound no larger than
//!   that limit and a quarter of its read chunk; every markup construct
//!   (tag, comment, processing instruction, CDATA section, reference, XML
//!   declaration) longer than the bound declines, so Expat's unfinished
//!   token can never reach the limit on an input this counter passes.
//! * Nesting deeper than `MAX_DEPTH` and more than `MAX_ATTRIBUTES`
//!   attributes on one element decline.
//!
//! The counter is incremental: `feed` takes the member in pieces of any
//! size and keeps only an unfinished construct (at most the token bound)
//! between calls, so memory stays bounded whatever the member size.

/// Version handshake with the Python dispatcher. Bump on any semantic change.
pub const XML_COUNTS_VERSION: u32 = 1;

const CORE_NS: &[u8] = b"http://schemas.microsoft.com/3dmanufacturing/core/2015/02";
const XML_NS: &[u8] = b"http://www.w3.org/XML/1998/namespace";
const XMLNS_NS: &[u8] = b"http://www.w3.org/2000/xmlns/";
const BOM: &[u8] = b"\xEF\xBB\xBF";
/// Deeper nesting declines (Python decides it).
pub const MAX_DEPTH: usize = 1024;
/// More attributes on one element decline (Python decides it).
pub const MAX_ATTRIBUTES: usize = 256;
/// A reference (`&...;`) longer than this declines.
const MAX_REFERENCE: usize = 32;
/// Primitive allocation estimate, as in the Python guard.
const BYTES_PER_PRIMITIVE: u64 = 160;

/// The running totals, named as in the Python `counts` dict.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Counts {
    pub triangle: u64,
    pub vertex: u64,
    pub elements: u64,
    pub estimated_bytes: u64,
    pub payload_bytes: u64,
    pub geometry_attribute_bytes: u64,
}

/// The limits in force (the Python module globals, read per call) and the
/// token bound the Python side derived for this read.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub elements: u64,
    pub vertices: u64,
    pub triangles: u64,
    pub estimated_bytes: u64,
    pub attribute_bytes: u64,
    pub payload_bytes: u64,
    pub geometry_attribute_bytes: u64,
    pub token_bytes: u64,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Phase {
    Start,
    Prolog,
    Content,
    Epilog,
}

struct Binding {
    /// Empty for the default namespace.
    prefix: Vec<u8>,
    /// Empty only for an undeclared default namespace (`xmlns=""`).
    uri: Vec<u8>,
}

struct Open {
    /// Where this element's raw name starts in `Counter::names`.
    name_start: usize,
    /// `Counter::bindings` length before this element's declarations.
    bindings: usize,
}

/// One attribute of a start tag, as offsets into the buffer.
#[derive(Clone, Copy)]
struct Attr {
    name: (usize, usize),
    colon: Option<usize>,
    value: (usize, usize),
}

/// A construct parse: complete (its end), or more input needed.
type Step = Result<Option<usize>, String>;

fn decline<T>(why: &str) -> Result<T, String> {
    Err(why.to_string())
}

fn is_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

fn is_name_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn is_name_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-')
}

fn find(hay: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if from > hay.len() || hay.len() - from < needle.len() {
        return None;
    }
    hay[from..].windows(needle.len()).position(|w| w == needle).map(|p| p + from)
}

fn find_byte(hay: &[u8], byte: u8, from: usize) -> Option<usize> {
    hay[from..].iter().position(|&b| b == byte).map(|p| p + from)
}

fn skip_spaces(buf: &[u8], mut i: usize) -> usize {
    while i < buf.len() && is_space(buf[i]) {
        i += 1;
    }
    i
}

/// Number of CR LF pairs in `seg` (each is one LF after normalization).
fn crlf_pairs(seg: &[u8]) -> u64 {
    seg.windows(2).filter(|w| w == b"\r\n").count() as u64
}

fn utf8_len(cp: u32) -> u64 {
    match cp {
        0..=0x7F => 1,
        0x80..=0x7FF => 2,
        0x800..=0xFFFF => 3,
        _ => 4,
    }
}

fn is_xml_char(cp: u32) -> bool {
    matches!(cp, 0x9 | 0xA | 0xD | 0x20..=0xD7FF | 0xE000..=0xFFFD | 0x10000..=0x10FFFF)
}

/// Scan a name from `i`: its end and the position of its colon, or None
/// when the buffer ends inside it. Declines anything but an ASCII QName.
fn scan_qname(buf: &[u8], i: usize) -> Result<Option<(usize, Option<usize>)>, String> {
    let mut end = i;
    let mut colon = None;
    while end < buf.len() && (is_name_char(buf[end]) || buf[end] == b':') {
        if buf[end] == b':' {
            if colon.is_some() {
                return decline("name with more than one colon");
            }
            colon = Some(end);
        }
        end += 1;
    }
    if end == buf.len() {
        return Ok(None);
    }
    if end == i || !is_name_start(buf[i]) {
        return decline("invalid name");
    }
    if let Some(c) = colon {
        if c + 1 == end || !is_name_start(buf[c + 1]) {
            return decline("invalid prefixed name");
        }
    }
    Ok(Some((end, colon)))
}

/// Parse the reference starting at `buf[i] == b'&'`: its end and the UTF-8
/// length of what it stands for, or None when the buffer may end inside it.
fn reference(buf: &[u8], i: usize, last: bool) -> Result<Option<(usize, u64)>, String> {
    let limit = buf.len().min(i + MAX_REFERENCE);
    let semi = match find_byte(&buf[..limit], b';', i + 1) {
        Some(s) => s,
        None if limit == buf.len() && !last => return Ok(None),
        None => return decline("unterminated or overlong reference"),
    };
    let body = &buf[i + 1..semi];
    let bytes = if let Some(hex) = body.strip_prefix(b"#x") {
        if hex.is_empty() || hex.len() > 8 || !hex.iter().all(u8::is_ascii_hexdigit) {
            return decline("invalid hexadecimal character reference");
        }
        let cp = u32::from_str_radix(std::str::from_utf8(hex).map_err(|_| "reference".to_string())?, 16)
            .map_err(|_| "reference".to_string())?;
        if !is_xml_char(cp) {
            return decline("reference to an invalid character");
        }
        utf8_len(cp)
    } else if let Some(dec) = body.strip_prefix(b"#") {
        if dec.is_empty() || dec.len() > 9 || !dec.iter().all(u8::is_ascii_digit) {
            return decline("invalid decimal character reference");
        }
        let cp: u32 = std::str::from_utf8(dec)
            .map_err(|_| "reference".to_string())?
            .parse()
            .map_err(|_| "reference".to_string())?;
        if !is_xml_char(cp) {
            return decline("reference to an invalid character");
        }
        utf8_len(cp)
    } else {
        match body {
            b"amp" | b"lt" | b"gt" | b"apos" | b"quot" => 1,
            _ => return decline("undefined entity"),
        }
    };
    Ok(Some((semi + 1, bytes)))
}

/// UTF-8 length of an attribute value after reference decoding and
/// attribute-value normalization.
fn attribute_value_len(value: &[u8]) -> Result<u64, String> {
    let mut len = 0u64;
    let mut i = 0;
    while i < value.len() {
        match value[i] {
            b'&' => match reference(value, i, true)? {
                Some((end, bytes)) => {
                    len += bytes;
                    i = end;
                }
                None => return decline("unterminated reference in an attribute value"),
            },
            b'<' => return decline("'<' in an attribute value"),
            b'\r' => {
                len += 1;
                i += if value.get(i + 1) == Some(&b'\n') { 2 } else { 1 };
            }
            _ => {
                len += 1;
                i += 1;
            }
        }
    }
    Ok(len)
}

/// Every consumed byte must be a character Expat accepts in UTF-8.
fn validate(bytes: &[u8]) -> Result<(), String> {
    let mut ascii = true;
    for &b in bytes {
        if b < 0x20 {
            if !matches!(b, b'\t' | b'\n' | b'\r') {
                return decline("control character");
            }
        } else if b == 0x7F {
            return decline("DEL character");
        } else if b >= 0x80 {
            ascii = false;
        }
    }
    if !ascii {
        let text = std::str::from_utf8(bytes).map_err(|_| "invalid UTF-8".to_string())?;
        if text.contains(['\u{FFFE}', '\u{FFFF}']) {
            return decline("non-character U+FFFE/U+FFFF");
        }
    }
    Ok(())
}

/// Where text that runs to the end of a non-final buffer may be cut: before
/// an incomplete UTF-8 sequence, a trailing CR (it may start a CR LF pair)
/// or up to two trailing `]` (they may start `]]>`).
fn text_cut(buf: &[u8], start: usize) -> usize {
    let n = buf.len();
    let mut k = n;
    while k > start && n - k < 3 && buf[k - 1] & 0xC0 == 0x80 {
        k -= 1;
    }
    if k > start && buf[k - 1] >= 0xC0 {
        let lead = buf[k - 1];
        let need = if lead >= 0xF0 { 4 } else if lead >= 0xE0 { 3 } else { 2 };
        if n - (k - 1) < need {
            return k - 1;
        }
    }
    let mut cut = n;
    if cut > start && buf[cut - 1] == b'\r' {
        return cut - 1;
    }
    let mut brackets = 0;
    while cut > start && brackets < 2 && buf[cut - 1] == b']' {
        cut -= 1;
        brackets += 1;
    }
    cut
}

/// The incremental counter for one member.
pub struct Counter {
    limits: Limits,
    counts: Counts,
    phase: Phase,
    tail: Vec<u8>,
    stack: Vec<Open>,
    names: Vec<u8>,
    bindings: Vec<Binding>,
    declined: Option<String>,
    finished: bool,
}

impl Counter {
    /// A counter continuing from the totals the earlier members left.
    pub fn new(counts: Counts, limits: Limits) -> Counter {
        Counter {
            limits,
            counts,
            phase: Phase::Start,
            tail: Vec::new(),
            stack: Vec::new(),
            names: Vec::new(),
            bindings: Vec::new(),
            declined: None,
            finished: false,
        }
    }

    /// Count the next piece of the member; Err is a decline (sticky).
    pub fn feed(&mut self, data: &[u8]) -> Result<(), String> {
        self.run(data, false)
    }

    /// End of the member: the totals on a pass, Err on a decline.
    pub fn finish(&mut self) -> Result<Counts, String> {
        self.run(&[], true)?;
        if self.phase != Phase::Epilog || !self.stack.is_empty() {
            return self.fail("no complete root element");
        }
        Ok(self.counts)
    }

    fn fail<T>(&mut self, why: &str) -> Result<T, String> {
        self.declined = Some(why.to_string());
        Err(why.to_string())
    }

    fn run(&mut self, data: &[u8], last: bool) -> Result<(), String> {
        if let Some(why) = &self.declined {
            return Err(why.clone());
        }
        if self.finished {
            return self.fail("member already finished");
        }
        if last {
            self.finished = true;
        }
        let tail = std::mem::take(&mut self.tail);
        let joined;
        let buf: &[u8] = if tail.is_empty() {
            data
        } else {
            joined = [tail.as_slice(), data].concat();
            &joined
        };
        let outcome = self.scan(buf, last).and_then(|consumed| {
            validate(&buf[..consumed])?;
            let rest = &buf[consumed..];
            if last && !rest.is_empty() {
                return decline("member ends inside a construct");
            }
            if rest.len() as u64 > self.limits.token_bytes {
                return decline("construct longer than the token bound");
            }
            Ok(rest.to_vec())
        });
        match outcome {
            Ok(rest) => {
                self.tail = rest;
                Ok(())
            }
            Err(why) => self.fail(&why),
        }
    }

    fn check_token(&self, start: usize, end: usize) -> Result<(), String> {
        if (end - start) as u64 > self.limits.token_bytes {
            return decline("construct longer than the token bound");
        }
        Ok(())
    }

    fn add_payload(&mut self, bytes: u64) -> Result<(), String> {
        self.counts.payload_bytes += bytes;
        if self.counts.payload_bytes > self.limits.payload_bytes {
            return decline("payload limit crossed");
        }
        Ok(())
    }

    /// Consume complete constructs from `buf`; the number of bytes consumed.
    fn scan(&mut self, buf: &[u8], last: bool) -> Result<usize, String> {
        let n = buf.len();
        let mut pos = 0;
        // More input is needed at `at`: keep it unless this is the end.
        macro_rules! more {
            ($at:expr) => {
                return if last { decline("member ends inside a construct") } else { Ok($at) }
            };
        }
        macro_rules! step {
            ($result:expr) => {
                match $result? {
                    Some(end) => pos = end,
                    None => more!(pos),
                }
            };
        }
        if self.phase == Phase::Start {
            if n < BOM.len() && BOM.starts_with(buf) && !last {
                return Ok(0);
            }
            if buf.starts_with(BOM) {
                pos = BOM.len();
            }
            let rest = &buf[pos..];
            if rest.len() < 6 && b"<?xml".starts_with(&rest[..rest.len().min(5)]) && !last {
                return Ok(0);
            }
            if rest.starts_with(b"<?xml") && rest.len() > 5 {
                if is_space(rest[5]) {
                    match self.xml_declaration(buf, pos)? {
                        Some(end) => pos = end,
                        None if last => return decline("unterminated XML declaration"),
                        None => return Ok(0),
                    }
                } else if rest[5] == b'?' {
                    return decline("empty XML declaration");
                }
            }
            self.phase = Phase::Prolog;
        }
        loop {
            if pos >= n {
                return Ok(pos);
            }
            match self.phase {
                Phase::Prolog | Phase::Epilog => {
                    let b = buf[pos];
                    if is_space(b) {
                        pos = skip_spaces(buf, pos);
                        continue;
                    }
                    if b != b'<' {
                        return decline("text outside the root element");
                    }
                    if pos + 1 >= n {
                        more!(pos);
                    }
                    match buf[pos + 1] {
                        b'?' => step!(self.processing_instruction(buf, pos)),
                        b'!' => step!(self.comment(buf, pos)),
                        c if is_name_start(c) && self.phase == Phase::Prolog => step!(self.start_tag(buf, pos)),
                        _ => return decline("markup outside the root element"),
                    }
                }
                Phase::Content => {
                    let b = buf[pos];
                    if b == b'<' {
                        if pos + 1 >= n {
                            more!(pos);
                        }
                        match buf[pos + 1] {
                            b'/' => step!(self.end_tag(buf, pos)),
                            b'?' => step!(self.processing_instruction(buf, pos)),
                            b'!' => {
                                let cdata = b"<![CDATA[";
                                let have = (n - pos).min(cdata.len());
                                if buf[pos..pos + have] == cdata[..have] {
                                    if have < cdata.len() {
                                        more!(pos);
                                    }
                                    step!(self.cdata(buf, pos));
                                } else {
                                    step!(self.comment(buf, pos));
                                }
                            }
                            c if is_name_start(c) => step!(self.start_tag(buf, pos)),
                            _ => return decline("invalid markup"),
                        }
                    } else if b == b'&' {
                        match reference(buf, pos, last)? {
                            Some((end, bytes)) => {
                                self.add_payload(bytes)?;
                                pos = end;
                            }
                            None => more!(pos),
                        }
                    } else {
                        let end = buf[pos..]
                            .iter()
                            .position(|&c| c == b'<' || c == b'&')
                            .map_or(n, |p| p + pos);
                        let cut = if end == n && !last { text_cut(buf, pos) } else { end };
                        let seg = &buf[pos..cut];
                        if find(seg, b"]]>", 0).is_some() {
                            return decline("']]>' in text");
                        }
                        self.add_payload(seg.len() as u64 - crlf_pairs(seg))?;
                        if cut == pos {
                            more!(pos);
                        }
                        pos = cut;
                    }
                }
                Phase::Start => unreachable!("the start phase ends above"),
            }
        }
    }

    /// `<?xml version="1.0" [encoding="UTF-8"] [standalone="yes|no"] ?>` at `pos`.
    fn xml_declaration(&self, buf: &[u8], pos: usize) -> Step {
        let close = match find(buf, b"?>", pos + 5) {
            Some(c) => c,
            None => return Ok(None),
        };
        self.check_token(pos, close + 2)?;
        let body = &buf[pos + 5..close];
        // One `name = "value"` pair at `p` (after required whitespace).
        fn pair<'a>(body: &'a [u8], p: usize, name: &[u8]) -> Option<(usize, &'a [u8])> {
            let rest = body.get(p..)?;
            if !rest.starts_with(name) {
                return None;
            }
            let mut i = skip_spaces(body, p + name.len());
            if body.get(i) != Some(&b'=') {
                return None;
            }
            i = skip_spaces(body, i + 1);
            let quote = *body.get(i)?;
            if quote != b'"' && quote != b'\'' {
                return None;
            }
            let end = find_byte(body, quote, i + 1)?;
            Some((end + 1, &body[i + 1..end]))
        }
        let mut p = skip_spaces(body, 0);
        let (after, version) = pair(body, p, b"version").ok_or("XML declaration without a version")?;
        if version != b"1.0" {
            return decline("XML version other than 1.0");
        }
        p = after;
        let mut next = skip_spaces(body, p);
        if next < body.len() && next > p {
            if let Some((after, encoding)) = pair(body, next, b"encoding") {
                if !encoding.eq_ignore_ascii_case(b"utf-8") {
                    return decline("encoding other than UTF-8");
                }
                p = after;
                next = skip_spaces(body, p);
            }
        }
        if next < body.len() && next > p {
            if let Some((after, standalone)) = pair(body, next, b"standalone") {
                if standalone != b"yes" && standalone != b"no" {
                    return decline("invalid standalone value");
                }
                next = skip_spaces(body, after);
            }
        }
        if next != body.len() {
            return decline("unexpected content in the XML declaration");
        }
        Ok(Some(close + 2))
    }

    /// `<?target ...?>` at `pos` (never `xml`).
    fn processing_instruction(&self, buf: &[u8], pos: usize) -> Step {
        let (end, colon) = match scan_qname(buf, pos + 2)? {
            Some(found) => found,
            None => return Ok(None),
        };
        if colon.is_some() || buf[pos + 2..end].eq_ignore_ascii_case(b"xml") {
            return decline("reserved or prefixed processing instruction target");
        }
        let close = if buf[end] == b'?' {
            if end + 1 >= buf.len() {
                return Ok(None);
            }
            if buf[end + 1] != b'>' {
                return decline("invalid processing instruction");
            }
            end
        } else if is_space(buf[end]) {
            match find(buf, b"?>", end) {
                Some(c) => c,
                None => return Ok(None),
            }
        } else {
            return decline("invalid processing instruction target");
        };
        self.check_token(pos, close + 2)?;
        Ok(Some(close + 2))
    }

    /// `<!--...-->` at `pos` (a `<!` that is not a comment declines).
    fn comment(&self, buf: &[u8], pos: usize) -> Step {
        let open = b"<!--";
        let have = (buf.len() - pos).min(open.len());
        if buf[pos..pos + have] != open[..have] {
            return decline("document type or other declaration");
        }
        if have < open.len() {
            return Ok(None);
        }
        let dashes = match find(buf, b"--", pos + 4) {
            Some(d) => d,
            None => return Ok(None),
        };
        if dashes + 2 >= buf.len() {
            return Ok(None);
        }
        if buf[dashes + 2] != b'>' {
            return decline("'--' inside a comment");
        }
        self.check_token(pos, dashes + 3)?;
        Ok(Some(dashes + 3))
    }

    /// `<![CDATA[...]]>` at `pos`; its text counts like other text.
    fn cdata(&mut self, buf: &[u8], pos: usize) -> Step {
        let close = match find(buf, b"]]>", pos + 9) {
            Some(c) => c,
            None => return Ok(None),
        };
        self.check_token(pos, close + 3)?;
        let text = &buf[pos + 9..close];
        self.add_payload(text.len() as u64 - crlf_pairs(text))?;
        Ok(Some(close + 3))
    }

    /// `</name S?>` at `pos`, matching the open element.
    fn end_tag(&mut self, buf: &[u8], pos: usize) -> Step {
        let (end, _) = match scan_qname(buf, pos + 2)? {
            Some(found) => found,
            None => return Ok(None),
        };
        let close = skip_spaces(buf, end);
        if close >= buf.len() {
            return Ok(None);
        }
        if buf[close] != b'>' {
            return decline("invalid end tag");
        }
        self.check_token(pos, close + 1)?;
        let open = match self.stack.last() {
            Some(open) => open,
            None => return decline("end tag without an open element"),
        };
        if self.names[open.name_start..] != buf[pos + 2..end] {
            return decline("mismatched end tag");
        }
        self.close_element();
        Ok(Some(close + 1))
    }

    fn close_element(&mut self) {
        if let Some(open) = self.stack.pop() {
            self.names.truncate(open.name_start);
            self.bindings.truncate(open.bindings);
        }
        if self.stack.is_empty() {
            self.phase = Phase::Epilog;
        }
    }

    /// `<name attrs S? /?>` at `pos`: parse, count and open (or open and close).
    fn start_tag(&mut self, buf: &[u8], pos: usize) -> Step {
        let n = buf.len();
        let (name_end, name_colon) = match scan_qname(buf, pos + 1)? {
            Some(found) => found,
            None => return Ok(None),
        };
        let mut attrs: Vec<Attr> = Vec::new();
        let mut i = name_end;
        let empty;
        loop {
            let spaced = skip_spaces(buf, i);
            if spaced >= n {
                return Ok(None);
            }
            let had_space = spaced > i;
            i = spaced;
            match buf[i] {
                b'>' => {
                    i += 1;
                    empty = false;
                    break;
                }
                b'/' => {
                    if i + 1 >= n {
                        return Ok(None);
                    }
                    if buf[i + 1] != b'>' {
                        return decline("invalid empty-element tag");
                    }
                    i += 2;
                    empty = true;
                    break;
                }
                c if is_name_start(c) && had_space => {
                    let (attr_end, colon) = match scan_qname(buf, i)? {
                        Some(found) => found,
                        None => return Ok(None),
                    };
                    let mut j = skip_spaces(buf, attr_end);
                    if j >= n {
                        return Ok(None);
                    }
                    if buf[j] != b'=' {
                        return decline("attribute without a value");
                    }
                    j = skip_spaces(buf, j + 1);
                    if j >= n {
                        return Ok(None);
                    }
                    let quote = buf[j];
                    if quote != b'"' && quote != b'\'' {
                        return decline("unquoted attribute value");
                    }
                    let value_end = match find_byte(buf, quote, j + 1) {
                        Some(e) => e,
                        None => return Ok(None),
                    };
                    attrs.push(Attr { name: (i, attr_end), colon, value: (j + 1, value_end) });
                    if attrs.len() > MAX_ATTRIBUTES {
                        return decline("too many attributes");
                    }
                    i = value_end + 1;
                }
                _ => return decline("invalid start tag"),
            }
        }
        self.check_token(pos, i)?;
        self.open_element(buf, (pos + 1, name_end), name_colon, &attrs)?;
        if empty {
            self.close_element();
        }
        Ok(Some(i))
    }

    fn lookup(&self, prefix: &[u8]) -> Option<&[u8]> {
        self.bindings
            .iter()
            .rev()
            .find(|binding| binding.prefix == prefix)
            .map(|binding| binding.uri.as_slice())
    }

    /// An attribute's expanded name as Expat reports it (namespace URI or
    /// none, local name); None for a namespace declaration (not reported).
    #[allow(clippy::type_complexity)]
    fn resolve_attribute<'a>(&'a self, buf: &'a [u8], a: &Attr) -> Result<Option<(Option<&'a [u8]>, &'a [u8])>, String> {
        let qname = &buf[a.name.0..a.name.1];
        if qname == b"xmlns" || qname.starts_with(b"xmlns:") {
            return Ok(None);
        }
        Ok(Some(match a.colon {
            Some(c) => {
                let prefix = &buf[a.name.0..c];
                let uri = if prefix == b"xml" {
                    XML_NS
                } else {
                    match self.lookup(prefix) {
                        Some(uri) => uri,
                        None => return decline("unbound attribute prefix"),
                    }
                };
                (Some(uri), &buf[c + 1..a.name.1])
            }
            None => (None, qname),
        }))
    }

    fn open_element(
        &mut self,
        buf: &[u8],
        name: (usize, usize),
        name_colon: Option<usize>,
        attrs: &[Attr],
    ) -> Result<(), String> {
        if self.stack.len() >= MAX_DEPTH {
            return decline("nesting deeper than the native bound");
        }
        let raw = |a: &Attr| &buf[a.name.0..a.name.1];
        for (k, a) in attrs.iter().enumerate() {
            if attrs[..k].iter().any(|b| raw(b) == raw(a)) {
                return decline("duplicate attribute");
            }
        }
        let bindings_before = self.bindings.len();
        // Declarations first: they apply to this element and its attributes.
        for a in attrs {
            let qname = raw(a);
            let value = &buf[a.value.0..a.value.1];
            let prefix = if qname == b"xmlns" {
                Vec::new()
            } else if let Some(local) = qname.strip_prefix(b"xmlns:") {
                if local == b"xml" || local == b"xmlns" || value.is_empty() {
                    return decline("reserved or empty prefix declaration");
                }
                local.to_vec()
            } else {
                continue;
            };
            if value.iter().any(|&b| matches!(b, b'&' | b'<' | b'\t' | b'\n' | b'\r' | b'}') || b >= 0x80)
                || value == XML_NS
                || value == XMLNS_NS
            {
                return decline("namespace URI outside the native subset");
            }
            self.bindings.push(Binding { prefix, uri: value.to_vec() });
        }
        let qname = &buf[name.0..name.1];
        // The element's namespace URI length (None: no namespace) and
        // whether it is the 3MF core namespace.
        let (uri_len, core, local) = match name_colon {
            Some(c) => {
                let prefix = &buf[name.0..c];
                if prefix == b"xml" || prefix == b"xmlns" {
                    return decline("reserved element prefix");
                }
                match self.lookup(prefix) {
                    Some(uri) => (Some(uri.len() as u64), uri == CORE_NS, &buf[c + 1..name.1]),
                    None => return decline("unbound prefix"),
                }
            }
            None => {
                if qname == b"xmlns" {
                    return decline("element named xmlns");
                }
                match self.lookup(b"") {
                    Some(uri) if !uri.is_empty() => (Some(uri.len() as u64), uri == CORE_NS, qname),
                    _ => (None, false, qname),
                }
            }
        };
        let geometry: &[&[u8]] = match local {
            b"vertex" => &[b"x", b"y", b"z"],
            b"triangle" => &[b"v1", b"v2", b"v3"],
            _ => &[],
        };
        let name_bytes = uri_len.map_or(0, |len| len + 1) + local.len() as u64;
        // Python: `name in (local, _CORE_NS + local)`.
        let plain = uri_len.is_none() || core;
        let mut payload = if !geometry.is_empty() && plain { 0 } else { name_bytes };
        let mut geometry_payload = 0u64;
        for (k, a) in attrs.iter().enumerate() {
            let Some((uri, attr_local)) = self.resolve_attribute(buf, a)? else {
                continue;
            };
            for b in &attrs[..k] {
                if self.resolve_attribute(buf, b)? == Some((uri, attr_local)) {
                    return decline("duplicate expanded attribute");
                }
            }
            let value_bytes = attribute_value_len(&buf[a.value.0..a.value.1])?;
            if value_bytes > self.limits.attribute_bytes {
                return decline("attribute value limit crossed");
            }
            let key_bytes = uri.map_or(0, |u| u.len() as u64 + 1) + attr_local.len() as u64;
            if uri.is_none() && geometry.contains(&attr_local) {
                geometry_payload += key_bytes + value_bytes;
            } else {
                payload += key_bytes + value_bytes;
            }
        }
        let is_triangle = local == b"triangle";
        let is_vertex = local == b"vertex";
        self.add_payload(payload)?;
        let limits = self.limits;
        let counts = &mut self.counts;
        counts.geometry_attribute_bytes += geometry_payload;
        if counts.geometry_attribute_bytes > limits.geometry_attribute_bytes {
            return decline("geometry attribute limit crossed");
        }
        counts.elements += 1;
        if counts.elements > limits.elements {
            return decline("element limit crossed");
        }
        if is_triangle || is_vertex {
            if is_triangle {
                counts.triangle += 1;
                if counts.triangle > limits.triangles {
                    return decline("triangle limit crossed");
                }
            } else {
                counts.vertex += 1;
                if counts.vertex > limits.vertices {
                    return decline("vertex limit crossed");
                }
            }
            counts.estimated_bytes += BYTES_PER_PRIMITIVE;
            if counts.estimated_bytes > limits.estimated_bytes {
                return decline("estimated geometry limit crossed");
            }
        }
        let name_start = self.names.len();
        self.names.extend_from_slice(qname);
        self.stack.push(Open { name_start, bindings: bindings_before });
        self.phase = Phase::Content;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const OPEN: Limits = Limits {
        elements: u64::MAX,
        vertices: u64::MAX,
        triangles: u64::MAX,
        estimated_bytes: u64::MAX,
        attribute_bytes: u64::MAX,
        payload_bytes: u64::MAX,
        geometry_attribute_bytes: u64::MAX,
        token_bytes: 16 * 1024,
    };

    fn count(doc: &[u8]) -> Result<Counts, String> {
        let mut counter = Counter::new(Counts::default(), OPEN);
        counter.feed(doc)?;
        counter.finish()
    }

    /// The same document fed one byte at a time must give the same answer.
    fn count_bytewise(doc: &[u8]) -> Result<Counts, String> {
        let mut counter = Counter::new(Counts::default(), OPEN);
        for b in doc {
            counter.feed(std::slice::from_ref(b))?;
        }
        counter.finish()
    }

    fn both(doc: &[u8]) -> Result<Counts, String> {
        let whole = count(doc);
        let split = count_bytewise(doc);
        assert_eq!(whole.is_ok(), split.is_ok(), "{:?}", String::from_utf8_lossy(doc));
        if let (Ok(a), Ok(b)) = (&whole, &split) {
            assert_eq!(a, b);
        }
        whole
    }

    #[test]
    fn counts_geometry_and_payload() {
        let doc = b"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\r\n<model xmlns=\"http://schemas.microsoft.com/3dmanufacturing/core/2015/02\" xml:lang=\"en\">\r\n<vertex x=\"1\" y=\"2\" z=\"3\"/><triangle v1=\"0\" v2=\"1\" v3=\"2\" paint_color=\"4\"/></model>";
        let c = both(doc).unwrap();
        assert_eq!(c.elements, 3);
        assert_eq!(c.vertex, 1);
        assert_eq!(c.triangle, 1);
        assert_eq!(c.estimated_bytes, 320);
        // x1 y2 z3 v10 v21 v32
        assert_eq!(c.geometry_attribute_bytes, 2 + 2 + 2 + 3 + 3 + 3);
        let model = CORE_NS.len() as u64 + 1 + 5;
        let lang = XML_NS.len() as u64 + 1 + 4 + 2;
        // "\n" after the root start tag (CRLF -> LF) and "paint_color" + "4".
        assert_eq!(c.payload_bytes, model + lang + 1 + 11 + 1);
    }

    #[test]
    fn text_normalization_and_references() {
        let c = both(b"<a>x\r\ny\rz&amp;&#10;&#x1F600;&#233;<![CDATA[q\r\n]]></a>").unwrap();
        // x \n y \n z & \n (4 bytes) (2 bytes) q \n
        assert_eq!(c.payload_bytes, 1 + 1 + 1 + 1 + 1 + 1 + 1 + 4 + 2 + 1 + 1 + 1);
    }

    #[test]
    fn attribute_normalization() {
        let c = both(b"<a b=\"x\ty\r\nz\rw\nq&#10;\"/>").unwrap();
        assert_eq!(c.payload_bytes, 1 + 1 + 10);
    }

    #[test]
    fn declines() {
        for doc in [
            &b"<!DOCTYPE a><a/>"[..],
            b"<a>&nbsp;</a>",
            b"<p:a/>",
            b"<a>]]></a>",
            b"<a></b>",
            b"<a b='1' b='2'/>",
            b"<a xmlns:p='u' xmlns:q='u' p:x='1' q:x='2'/>",
            b"<a/><b/>",
            b"x<a/>",
            b"<a>\x01</a>",
            b"<a>\xEF\xBF\xBE</a>",
            b"<a>\xFF</a>",
            b"<a\xC3\xA9/>",
            b" <?xml version='1.0'?><a/>",
            b"<?xml version='1.1'?><a/>",
            b"<?xml version='1.0' encoding='latin1'?><a/>",
            b"<a><!-- a -- b --></a>",
            b"<a>&#xFFFE;</a>",
            b"<a>&#X41;</a>",
            b"<a",
            b"",
            b"<a xmlns:p='u}v'/>",
        ] {
            assert!(count(doc).is_err(), "{:?}", String::from_utf8_lossy(doc));
            assert!(count_bytewise(doc).is_err(), "{:?}", String::from_utf8_lossy(doc));
        }
    }

    #[test]
    fn limits_decline() {
        let mut limits = OPEN;
        limits.triangles = 1;
        let mut counter = Counter::new(Counts::default(), limits);
        assert!(counter.feed(b"<m><triangle/><triangle/></m>").is_err());
        assert!(counter.finish().is_err(), "a decline is sticky");
        let mut limits = OPEN;
        limits.token_bytes = 8;
        let mut counter = Counter::new(Counts::default(), limits);
        assert!(counter.feed(b"<m><abcdefgh/></m>").and_then(|_| counter.finish()).is_err());
    }

    #[test]
    fn namespaces_scope() {
        let c = both(b"<a xmlns='u'><b xmlns=''/><p:c xmlns:p='w' p:d='1'/></a>").unwrap();
        // u}a (3) + b (1) + w}c (3) + w}d (3) + 1
        assert_eq!(c.payload_bytes, 3 + 1 + 3 + 3 + 1);
    }
}
