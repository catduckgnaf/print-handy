//! Native reader for 3MF mesh members, built for painted ones (#2168).
//!
//! The Python oracle is `print_handy.core.mesh_fast._parse_member` (the
//! per-tag Expat reader), which stays forever as the fallback. A painted
//! triangle carries `paint_color`, so the plain byte-split reader declined
//! the member and every vertex and triangle cost one Expat callback into
//! Python. This reader streams the member once and answers only one of two
//! things:
//!
//! * a pass: the member's bytes outside its meshes (each mesh body replaced
//!   by `<mesh/>`), for each mesh in document order its vertex coordinates
//!   (`f64`, three per vertex) and triangle indices (`i32`, three per
//!   triangle), exactly the values the Expat handlers collect, and whether
//!   any vertex or triangle carries an attribute beyond its three (the
//!   paint); or
//! * a decline: the Python readers then read the member and decide it.
//!
//! It never refuses by itself. The Python side parses the bytes outside the
//! meshes with the same XML parser as before and applies the reader's
//! structural rules, so this module only has to be exact about the mesh
//! bodies. For a member without paint the Python side still runs the plain
//! reader's own grammar pass (it decides whether the member is the plain
//! form and records its layout) and takes only the values from here. The
//! subset this reader takes:
//!
//! * No byte order mark, no NUL byte. At most one XML declaration, at the
//!   very start. Any other `<?` and any `<!` (comment, CDATA section,
//!   document type declaration) decline.
//! * A mesh starts at the exact bytes `<mesh>`. `<mesh` followed by white
//!   space or `/` declines; followed by a name character it is some other
//!   element and stays outside.
//! * A mesh body is `<vertices>`, one or more `<vertex .../>`,
//!   `</vertices>`, `<triangles>`, one or more `<triangle .../>`,
//!   `</triangles>`, `</mesh>`, with only spaces, tabs, CR and LF between
//!   them. Anything else declines: an entity, a comment, text, a nested
//!   element, an element with a separate end tag, a second vertex block.
//! * A vertex or triangle element is at most `MAX_TOKEN` bytes long.
//! * An attribute is an unprefixed ASCII name (`[A-Za-z_][A-Za-z0-9_.-]*`,
//!   not starting with `xml` in any case), `=`, and a value in double or
//!   single quotes holding only printable ASCII without `<` or `&`. A
//!   duplicate name and more than `MAX_ATTRIBUTES` attributes decline.
//! * A vertex has `x`, `y` and `z`, each made only of `0-9 . - + e E` and
//!   accepted by the float parser. On that alphabet Rust's parser and
//!   Python's `float` accept the same strings and both round correctly, so
//!   the values are bit-identical.
//! * A triangle has `v1`, `v2` and `v3`, each one or more ASCII digits with
//!   a value of at most 2147483647, and every index is below the mesh's
//!   vertex count.
//! * The Python ceilings (vertices, triangles, estimated source bytes) are
//!   passed in; a member that would cross one declines, and the Python
//!   reader raises its own error.
//!
//! The reader is incremental: `feed` takes the member in pieces of any size
//! and keeps only an unfinished construct (at most `MAX_TOKEN` bytes)
//! between calls. The bytes outside the meshes are kept up to
//! `MAX_SKELETON`; a larger structure declines.

/// Version handshake with the Python dispatcher. Bump on any semantic change.
pub const MESH_MEMBER_VERSION: u32 = 1;

/// The bytes outside the meshes that are kept; more declines.
pub const MAX_SKELETON: usize = 4 * 1024 * 1024;
/// One element, or one unfinished construct between two `feed` calls.
pub const MAX_TOKEN: usize = 1024 * 1024;
/// More attributes on one vertex or triangle decline.
pub const MAX_ATTRIBUTES: usize = 16;
/// An XML declaration longer than this declines.
const MAX_DECLARATION: usize = 4096;

const MESH_OPEN: &[u8] = b"<mesh";
const MESH_EMPTY: &[u8] = b"<mesh/>";

/// The Python ceilings in force (module globals, read per call).
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub vertices: u64,
    pub triangles: u64,
    pub source_bytes: u64,
}

/// One mesh: `x y z` per vertex and `v1 v2 v3` per triangle.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct MeshData {
    pub vertices: Vec<f64>,
    pub triangles: Vec<i32>,
}

/// A pass: the structure bytes, the meshes in document order, and whether
/// any vertex or triangle carries an attribute beyond its three.
#[derive(Clone, Debug, PartialEq)]
pub struct Output {
    pub skeleton: Vec<u8>,
    pub meshes: Vec<MeshData>,
    pub painted: bool,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum State {
    Start,
    Seek,
    Head,
    Vertices,
    Between,
    Triangles,
    After,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Vertex,
    Triangle,
}

/// A construct parse: complete (its end), or more input needed.
type Step = Result<Option<usize>, String>;

fn decline<T>(why: &str) -> Result<T, String> {
    Err(why.to_string())
}

#[inline]
fn is_ws(c: u8) -> bool {
    matches!(c, b' ' | b'\t' | b'\n' | b'\r')
}

#[inline]
fn skip_ws(buf: &[u8], mut pos: usize) -> usize {
    while pos < buf.len() && is_ws(buf[pos]) {
        pos += 1;
    }
    pos
}

#[inline]
fn is_name_start(c: u8) -> bool {
    c.is_ascii_alphabetic() || c == b'_'
}

#[inline]
fn is_name_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-')
}

/// Match `lit` at `pos`: its end, None when the buffer ends inside it.
fn literal(buf: &[u8], pos: usize, lit: &[u8]) -> Step {
    let have = &buf[pos..];
    if have.len() >= lit.len() {
        if &have[..lit.len()] == lit {
            return Ok(Some(pos + lit.len()));
        }
        return decline("unexpected markup in a mesh");
    }
    if lit.starts_with(have) {
        return Ok(None);
    }
    decline("unexpected markup in a mesh")
}

/// A coordinate: only `0-9 . - + e E`, and a string the float parser takes.
fn coordinate(value: &[u8]) -> Result<f64, String> {
    if value.is_empty() || !value.iter().all(|c| c.is_ascii_digit() || matches!(c, b'.' | b'-' | b'+' | b'e' | b'E')) {
        return decline("coordinate outside the plain decimal alphabet");
    }
    // The alphabet is ASCII, so the bytes are valid UTF-8.
    let text = std::str::from_utf8(value).map_err(|_| "coordinate is not text".to_string())?;
    text.parse::<f64>().map_err(|_| "coordinate is not a number".to_string())
}

/// A vertex index: ASCII digits, at most 2147483647.
fn index(value: &[u8]) -> Result<i32, String> {
    if value.is_empty() {
        return decline("empty vertex index");
    }
    // `total` is at most `i32::MAX` when a digit is added (the check below runs
    // after every digit), so `total * 10 + 9` is far inside `u64`: an index of
    // any length declines at its first digit past the bound and cannot wrap.
    let mut total: u64 = 0;
    for &c in value {
        if !c.is_ascii_digit() {
            return decline("vertex index is not plain digits");
        }
        total = total * 10 + u64::from(c - b'0');
        if total > i32::MAX as u64 {
            return decline("vertex index beyond int32");
        }
    }
    Ok(total as i32)
}

/// The incremental reader for one member.
pub struct Reader {
    limits: Limits,
    state: State,
    tail: Vec<u8>,
    skeleton: Vec<u8>,
    meshes: Vec<MeshData>,
    current: MeshData,
    highest: i32,
    vertex_total: u64,
    face_total: u64,
    painted: bool,
    declined: Option<String>,
    finished: bool,
}

impl Reader {
    pub fn new(limits: Limits) -> Reader {
        Reader {
            limits,
            state: State::Start,
            tail: Vec::new(),
            skeleton: Vec::new(),
            meshes: Vec::new(),
            current: MeshData::default(),
            highest: -1,
            vertex_total: 0,
            face_total: 0,
            painted: false,
            declined: None,
            finished: false,
        }
    }

    /// Read the next piece of the member; Err is a decline (sticky).
    pub fn feed(&mut self, data: &[u8]) -> Result<(), String> {
        self.run(data, false)
    }

    /// End of the member: the pass, or Err on a decline.
    pub fn finish(&mut self) -> Result<Output, String> {
        self.run(&[], true)?;
        if self.state != State::Seek {
            return self.fail("member ends inside a mesh");
        }
        if self.meshes.is_empty() {
            return self.fail("no mesh");
        }
        Ok(Output {
            skeleton: std::mem::take(&mut self.skeleton),
            meshes: std::mem::take(&mut self.meshes),
            painted: self.painted,
        })
    }

    fn fail<T>(&mut self, why: &str) -> Result<T, String> {
        self.declined = Some(why.to_string());
        // A declined member's arrays are of no use: free them now.
        self.meshes = Vec::new();
        self.current = MeshData::default();
        self.skeleton = Vec::new();
        self.tail = Vec::new();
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
            let rest = &buf[consumed..];
            if last && !rest.is_empty() {
                return decline("member ends inside a construct");
            }
            if rest.len() > MAX_TOKEN {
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

    fn keep(&mut self, bytes: &[u8]) -> Result<(), String> {
        if bytes.contains(&0) {
            return decline("NUL byte");
        }
        if self.skeleton.len() + bytes.len() > MAX_SKELETON {
            return decline("structure outside the meshes is too large");
        }
        self.skeleton.extend_from_slice(bytes);
        Ok(())
    }

    /// Consume as much of `buf` as is complete; the count consumed.
    fn scan(&mut self, buf: &[u8], last: bool) -> Result<usize, String> {
        let mut pos = 0;
        loop {
            let step = match self.state {
                State::Start => self.start(buf, last)?,
                State::Seek => self.seek(buf, pos, last)?,
                _ => self.body(buf, pos)?,
            };
            match step {
                Some(next) => pos = next,
                None => return Ok(pos),
            }
            if self.state == State::Seek && pos == buf.len() {
                return Ok(pos);
            }
        }
    }

    /// The first bytes: no byte order mark, at most one XML declaration.
    fn start(&mut self, buf: &[u8], last: bool) -> Step {
        if buf.len() < 8 && !last {
            return Ok(None);
        }
        if buf.starts_with(b"\xEF\xBB\xBF") || buf.starts_with(b"\xFF\xFE") || buf.starts_with(b"\xFE\xFF") {
            return decline("byte order mark");
        }
        self.state = State::Seek;
        if buf.len() > 5 && buf.starts_with(b"<?xml") && is_ws(buf[5]) {
            let Some(found) = buf.windows(2).take(MAX_DECLARATION).position(|pair| pair == b"?>") else {
                if last || buf.len() > MAX_DECLARATION {
                    return decline("unfinished XML declaration");
                }
                self.state = State::Start;
                return Ok(None);
            };
            self.keep(&buf[..found + 2])?;
            return Ok(Some(found + 2));
        }
        Ok(Some(0))
    }

    /// Outside the meshes: keep the bytes, stop at the next `<mesh>`.
    fn seek(&mut self, buf: &[u8], pos: usize, last: bool) -> Step {
        let mut at = pos;
        loop {
            let Some(offset) = buf[at..].iter().position(|&c| c == b'<') else {
                self.keep(&buf[pos..])?;
                return Ok(Some(buf.len()));
            };
            let lt = at + offset;
            let rest = &buf[lt..];
            if rest.len() <= MESH_OPEN.len() && !last {
                // Not enough bytes to tell what this tag is: wait for more.
                self.keep(&buf[pos..lt])?;
                return if lt == pos { Ok(None) } else { Ok(Some(lt)) };
            }
            if rest.len() > 1 && (rest[1] == b'!' || rest[1] == b'?') {
                return decline("comment, CDATA, document type or processing instruction");
            }
            if rest.len() > MESH_OPEN.len() && rest.starts_with(MESH_OPEN) {
                let after = rest[MESH_OPEN.len()];
                if after == b'>' {
                    self.keep(&buf[pos..lt])?;
                    self.keep(MESH_EMPTY)?;
                    self.current = MeshData::default();
                    self.highest = -1;
                    self.state = State::Head;
                    return Ok(Some(lt + MESH_OPEN.len() + 1));
                }
                if !(is_name_char(after) || after == b':' || after >= 0x80) {
                    return decline("mesh start tag is not the bare form");
                }
            }
            at = lt + 1;
        }
    }

    /// Inside a mesh: one construct per call.
    fn body(&mut self, buf: &[u8], pos: usize) -> Step {
        let at = skip_ws(buf, pos);
        if at == buf.len() {
            // Only white space left: drop it and wait.
            return if at == pos { Ok(None) } else { Ok(Some(at)) };
        }
        if at != pos {
            // Consume the white space first so an unfinished construct
            // kept for the next call starts at its `<`.
            return Ok(Some(at));
        }
        if buf[at] != b'<' {
            return decline("text in a mesh");
        }
        match self.state {
            State::Head => {
                let step = literal(buf, at, b"<vertices>")?;
                if step.is_some() {
                    self.state = State::Vertices;
                }
                Ok(step)
            }
            State::Between => {
                let step = literal(buf, at, b"<triangles>")?;
                if step.is_some() {
                    self.state = State::Triangles;
                }
                Ok(step)
            }
            State::After => {
                let step = literal(buf, at, b"</mesh>")?;
                if step.is_some() {
                    if i64::from(self.highest) >= (self.current.vertices.len() / 3) as i64 {
                        return decline("triangle index beyond the vertices");
                    }
                    self.meshes.push(std::mem::take(&mut self.current));
                    self.state = State::Seek;
                }
                Ok(step)
            }
            State::Vertices => self.primitive(buf, at, Kind::Vertex),
            State::Triangles => self.primitive(buf, at, Kind::Triangle),
            State::Start | State::Seek => decline("reader state"),
        }
    }

    /// A vertex or triangle element, or the end tag of its block.
    fn primitive(&mut self, buf: &[u8], at: usize, kind: Kind) -> Step {
        let (open, close): (&[u8], &[u8]) = match kind {
            Kind::Vertex => (b"<vertex", b"</vertices>"),
            Kind::Triangle => (b"<triangle", b"</triangles>"),
        };
        if buf.len() > at + 1 && buf[at + 1] == b'/' {
            let step = literal(buf, at, close)?;
            if step.is_some() {
                match kind {
                    Kind::Vertex => {
                        if self.current.vertices.is_empty() {
                            return decline("mesh without vertices");
                        }
                        self.state = State::Between;
                    }
                    Kind::Triangle => {
                        if self.current.triangles.is_empty() {
                            return decline("mesh without triangles");
                        }
                        self.state = State::After;
                    }
                }
            }
            return Ok(step);
        }
        let Some(named) = literal(buf, at, open)? else {
            return Ok(None);
        };
        if named == buf.len() {
            return Ok(None);
        }
        if !is_ws(buf[named]) {
            return decline("unexpected element in a mesh");
        }
        self.element(buf, named, open.len(), kind)
    }

    /// The attributes of one vertex or triangle through its `/>`.
    fn element(&mut self, buf: &[u8], start: usize, open_len: usize, kind: Kind) -> Step {
        let wanted: [&[u8]; 3] = match kind {
            Kind::Vertex => [b"x", b"y", b"z"],
            Kind::Triangle => [b"v1", b"v2", b"v3"],
        };
        let mut names: [(usize, usize); MAX_ATTRIBUTES] = [(0, 0); MAX_ATTRIBUTES];
        let mut count = 0;
        let mut found: [Option<(usize, usize)>; 3] = [None; 3];
        let mut extra = false;
        let mut pos = start;
        let end = loop {
            let before = pos;
            pos = skip_ws(buf, pos);
            if pos >= buf.len() {
                return Ok(None);
            }
            if buf[pos] == b'/' {
                if pos + 1 >= buf.len() {
                    return Ok(None);
                }
                if buf[pos + 1] != b'>' {
                    return decline("malformed element end");
                }
                break pos + 2;
            }
            if pos == before {
                return decline("attribute without white space before it");
            }
            let name_start = pos;
            if !is_name_start(buf[pos]) {
                return decline("element is not self-closing or its attribute name is not plain");
            }
            while pos < buf.len() && is_name_char(buf[pos]) {
                pos += 1;
            }
            let name_end = pos;
            pos = skip_ws(buf, pos);
            if pos >= buf.len() {
                return Ok(None);
            }
            if buf[pos] != b'=' {
                return decline("attribute name is not plain");
            }
            pos = skip_ws(buf, pos + 1);
            if pos >= buf.len() {
                return Ok(None);
            }
            let quote = buf[pos];
            if quote != b'"' && quote != b'\'' {
                return decline("attribute value is not quoted");
            }
            let value_start = pos + 1;
            pos = value_start;
            loop {
                if pos >= buf.len() {
                    return Ok(None);
                }
                let c = buf[pos];
                if c == quote {
                    break;
                }
                if !(0x20..=0x7E).contains(&c) || c == b'<' || c == b'&' {
                    return decline("attribute value outside plain printable ASCII");
                }
                pos += 1;
            }
            let value = (value_start, pos);
            pos += 1;
            let name = &buf[name_start..name_end];
            if name.len() >= 3 && name[..3].eq_ignore_ascii_case(b"xml") {
                return decline("reserved attribute name");
            }
            if names[..count].iter().any(|&(a, b)| &buf[a..b] == name) {
                return decline("duplicate attribute");
            }
            if count == MAX_ATTRIBUTES {
                return decline("too many attributes");
            }
            names[count] = (name_start, name_end);
            count += 1;
            match wanted.iter().position(|want| *want == name) {
                Some(slot) => found[slot] = Some(value),
                None => extra = true,
            }
        };
        let (Some(a), Some(b), Some(c)) = (found[0], found[1], found[2]) else {
            return decline("primitive without its three required attributes");
        };
        match kind {
            Kind::Vertex => {
                let x = coordinate(&buf[a.0..a.1])?;
                let y = coordinate(&buf[b.0..b.1])?;
                let z = coordinate(&buf[c.0..c.1])?;
                self.vertex_total += 1;
                self.check_limits()?;
                self.current.vertices.extend_from_slice(&[x, y, z]);
            }
            Kind::Triangle => {
                let v1 = index(&buf[a.0..a.1])?;
                let v2 = index(&buf[b.0..b.1])?;
                let v3 = index(&buf[c.0..c.1])?;
                self.face_total += 1;
                self.check_limits()?;
                self.highest = self.highest.max(v1).max(v2).max(v3);
                self.current.triangles.extend_from_slice(&[v1, v2, v3]);
            }
        }
        // The same answer however the member is split: an unfinished element
        // this long is declined by the token bound, so a finished one is too.
        if end - (start - open_len) > MAX_TOKEN {
            return decline("construct longer than the token bound");
        }
        self.painted |= extra;
        Ok(Some(end))
    }

    fn check_limits(&self) -> Result<(), String> {
        if self.vertex_total > self.limits.vertices
            || self.face_total > self.limits.triangles
            || (self.vertex_total + self.face_total).saturating_mul(32) > self.limits.source_bytes
        {
            return decline("a Python ceiling would be crossed");
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const OPEN: &str = "<model xmlns=\"http://schemas.microsoft.com/3dmanufacturing/core/2015/02\"><resources><object id=\"1\">";
    const CLOSE: &str = "</object></resources></model>";
    const WIDE: Limits = Limits { vertices: 1_000_000, triangles: 1_000_000, source_bytes: u64::MAX };

    fn read_in(doc: &[u8], piece: usize, limits: Limits) -> Result<Output, String> {
        let mut reader = Reader::new(limits);
        for chunk in doc.chunks(piece.max(1)) {
            reader.feed(chunk)?;
        }
        reader.finish()
    }

    fn read(doc: &str) -> Result<Output, String> {
        // The answer must not depend on how the member is split (a decline's
        // wording may).
        let whole = read_in(doc.as_bytes(), doc.len(), WIDE);
        for piece in [1, 2, 3, 5, 7, 16, 61] {
            assert_eq!(read_in(doc.as_bytes(), piece, WIDE).ok(), whole.clone().ok(), "piece size {piece} of {doc:?}");
        }
        whole
    }

    fn painted(body: &str) -> String {
        format!("{OPEN}<mesh>{body}</mesh>{CLOSE}")
    }

    const BODY: &str = "<vertices><vertex x=\"0\" y=\"1.5\" z=\"-2e-3\"/><vertex x=\"1\" y=\"0\" z=\"0\"/>\
        <vertex x=\"0\" y=\"1\" z=\"0\"/></vertices><triangles><triangle v1=\"0\" v2=\"1\" v3=\"2\" paint_color=\"4\"/>\
        <triangle v1=\"2\" v2=\"1\" v3=\"0\"/></triangles>";

    #[test]
    fn a_painted_member_passes_with_its_values_and_structure() {
        let out = read(&painted(BODY)).unwrap();
        assert_eq!(out.skeleton, format!("{OPEN}<mesh/>{CLOSE}").into_bytes());
        assert_eq!(out.meshes.len(), 1);
        assert_eq!(out.meshes[0].vertices, vec![0.0, 1.5, -2e-3, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0]);
        assert_eq!(out.meshes[0].triangles, vec![0, 1, 2, 2, 1, 0]);
        assert!(out.painted);
    }

    #[test]
    fn white_space_line_ends_quotes_and_attribute_order_are_read() {
        let body = "\r\n <vertices>\n\t<vertex z='3' x = \"1\"\r\n y=\"2\" />\r\n<vertex x=\"+.5\" y=\"5.\" z=\"1E2\"/>\n</vertices>\r\n\
            <triangles>\n <triangle paint_color='0C' v3=\"1\" v1=\"0\" v2=\"007\"\t/>\n</triangles>\r\n";
        // Index 7 is beyond the two vertices: the whole member declines.
        assert!(read(&painted(body)).is_err());
        let body = body.replace("007", "001");
        let out = read(&painted(&body)).unwrap();
        assert_eq!(out.meshes[0].vertices, vec![1.0, 2.0, 3.0, 0.5, 5.0, 100.0]);
        assert_eq!(out.meshes[0].triangles, vec![0, 1, 1]);
    }

    #[test]
    fn a_declaration_and_two_meshes_keep_document_order() {
        let doc = format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n{OPEN}<mesh>{BODY}</mesh></object><object id=\"2\"><mesh>{BODY}</mesh>{CLOSE}\n"
        );
        let out = read(&doc).unwrap();
        assert_eq!(out.meshes.len(), 2);
        assert_eq!(out.meshes[0], out.meshes[1]);
        assert_eq!(
            out.skeleton,
            format!("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n{OPEN}<mesh/></object><object id=\"2\"><mesh/>{CLOSE}\n").into_bytes()
        );
    }

    #[test]
    fn an_element_whose_name_starts_with_mesh_stays_outside() {
        let doc = format!("{OPEN}<meshes a=\"1\"/><mesh>{BODY}</mesh>{CLOSE}");
        let out = read(&doc).unwrap();
        assert_eq!(out.skeleton, format!("{OPEN}<meshes a=\"1\"/><mesh/>{CLOSE}").into_bytes());
    }

    #[test]
    fn a_member_without_paint_passes_as_not_painted() {
        let plain = BODY.replace(" paint_color=\"4\"", "");
        let out = read(&painted(&plain)).unwrap();
        assert!(!out.painted);
        assert_eq!(out.meshes, read(&painted(BODY)).unwrap().meshes);
        // Any attribute beyond the three counts, on a vertex too.
        let marked = plain.replace("x=\"1\"", "x=\"1\" note=\"a b\"");
        assert!(read(&painted(&marked)).unwrap().painted);
    }

    #[test]
    fn everything_outside_the_subset_declines() {
        let cases: Vec<String> = vec![
            painted(&BODY.replace("x=\"0\"", "x=\"&#48;\"")),
            painted(&BODY.replace("x=\"0\"", "x=\" 0\"")),
            painted(&BODY.replace("x=\"0\"", "x=\"nan\"")),
            painted(&BODY.replace("x=\"0\"", "x=\"1_0\"")),
            painted(&BODY.replace("x=\"0\"", "x=\"\"")),
            painted(&BODY.replace("x=\"0\"", "x=\"1e\"")),
            painted(&BODY.replace("x=\"0\"", "q=\"0\"")),
            painted(&BODY.replace("x=\"0\"", "x=\"0\" x=\"0\"")),
            painted(&BODY.replace("v1=\"0\"", "v1=\"-0\"")),
            painted(&BODY.replace("v1=\"0\"", "v1=\"2147483648\"")),
            // 2^64 and longer: an index that would wrap a `u64` if it were summed whole.
            painted(&BODY.replace("v1=\"0\"", "v1=\"18446744073709551616\"")),
            painted(&BODY.replace("v1=\"0\"", "v1=\"36893488147419103232\"")),
            painted(&BODY.replace("v1=\"0\"", "v1=\"100000000000000000000000000000000000000000\"")),
            painted(&BODY.replace("v1=\"0\"", "v1=\"3\"")),
            painted(&BODY.replace("paint_color=\"4\"", "paint_color=\"4\" paint_color=\"8\"")),
            painted(&BODY.replace("paint_color=\"4\"", "p:paint=\"4\"")),
            painted(&BODY.replace("paint_color=\"4\"", "xmlns=\"urn:x\"")),
            painted(&BODY.replace("paint_color=\"4\"", "XML_thing=\"4\"")),
            painted(&BODY.replace("paint_color=\"4\"", "paint_color=\"a\tb\"")),
            painted(&BODY.replace("paint_color=\"4\"", "paint_color=\"caf\u{e9}\"")),
            painted(&BODY.replace("paint_color=\"4\"/>", "paint_color=\"4\"></triangle>")),
            painted(&BODY.replace("v3=\"2\" paint", "v3=\"2\"paint")),
            painted(&BODY.replace("<triangles>", "<triangles><!-- note -->")),
            painted(&BODY.replace("<triangles>", "<triangles>text")),
            painted(&BODY.replace("<triangles>", "<triangles><triangle v1=\"0\" v2=\"1\"/>")),
            painted(&BODY.replace("<triangles>", "<triangles count=\"2\">")),
            painted(&BODY.replace("</vertices>", "</vertices><vertices><vertex x=\"0\" y=\"0\" z=\"0\"/></vertices>")),
            painted(&BODY.replace("</vertices>", "<object id=\"9\"/></vertices>")),
            painted("<vertices></vertices><triangles><triangle v1=\"0\" v2=\"0\" v3=\"0\" paint_color=\"4\"/></triangles>"),
            painted("<vertices><vertex x=\"0\" y=\"0\" z=\"0\" paint=\"1\"/></vertices><triangles></triangles>"),
            format!("{OPEN}<mesh >{BODY}</mesh>{CLOSE}"),
            format!("{OPEN}<mesh/>{CLOSE}"),
            format!("{OPEN}<mesh>{BODY}{CLOSE}"),
            format!("<!-- c -->{}", painted(BODY)),
            format!("<?pi x?>{}", painted(BODY)),
            format!("{}<?pi x?>", painted(BODY)),
            format!("<!DOCTYPE model>{}", painted(BODY)),
            format!("\u{feff}{}", painted(BODY)),
            format!("{OPEN}<mesh>{BODY}</mesh><![CDATA[x]]>{CLOSE}"),
            format!("{OPEN}<mesh>{BODY}</mesh>\0{CLOSE}"),
            format!("{OPEN}{CLOSE}"),
            String::new(),
        ];
        for doc in cases {
            assert!(read(&doc).is_err(), "should decline: {doc:?}");
        }
    }

    #[test]
    fn a_ceiling_that_would_be_crossed_declines() {
        let doc = painted(BODY);
        for limits in [
            Limits { vertices: 2, ..WIDE },
            Limits { triangles: 1, ..WIDE },
            Limits { source_bytes: 32 * 4, ..WIDE },
        ] {
            assert!(read_in(doc.as_bytes(), 64, limits).unwrap_err().contains("ceiling"));
        }
        assert!(read_in(doc.as_bytes(), 64, Limits { vertices: 3, triangles: 2, source_bytes: 32 * 5 }).is_ok());
    }

    #[test]
    fn a_decline_is_sticky_and_a_finished_reader_is_done() {
        let mut reader = Reader::new(WIDE);
        assert!(reader.feed(b"<!-- c --><model/>").is_err());
        assert!(reader.feed(b"<model/>").is_err());
        assert!(reader.finish().is_err());
        let mut reader = Reader::new(WIDE);
        reader.feed(painted(BODY).as_bytes()).unwrap();
        assert!(reader.finish().is_ok());
        assert!(reader.feed(b" ").is_err());
    }

    #[test]
    fn an_unfinished_construct_longer_than_the_bound_declines() {
        let long = "4".repeat(MAX_TOKEN + 16);
        let doc = painted(&BODY.replace("paint_color=\"4\"", &format!("paint_color=\"{long}\"")));
        assert!(read_in(doc.as_bytes(), 4096, WIDE).unwrap_err().contains("token bound"));
        assert!(read_in(doc.as_bytes(), doc.len(), WIDE).unwrap_err().contains("token bound"));
        let fits = "4".repeat(MAX_TOKEN - 64);
        let doc = painted(&BODY.replace("paint_color=\"4\"", &format!("paint_color=\"{fits}\"")));
        assert!(read_in(doc.as_bytes(), 1 << 16, WIDE).is_ok());
        assert!(read_in(doc.as_bytes(), doc.len(), WIDE).is_ok());
    }

    #[test]
    fn a_structure_beyond_the_kept_size_declines() {
        let pad = " ".repeat(MAX_SKELETON);
        let doc = format!("{OPEN}<mesh>{BODY}</mesh>{pad}{CLOSE}");
        assert!(read_in(doc.as_bytes(), 1 << 16, WIDE).unwrap_err().contains("too large"));
    }

    #[test]
    fn coordinates_round_like_the_reference() {
        // Halfway and subnormal cases the two correctly rounding parsers agree on.
        for (text, bits) in [
            ("0.1", 0x3FB999999999999Au64),
            ("-0", 0x8000000000000000),
            ("1e999", 0x7FF0000000000000),
            ("-1e-999", 0x8000000000000000),
            ("4.9e-324", 0x0000000000000001),
            ("9007199254740993", 0x4340000000000000),
            ("1.7976931348623157e308", 0x7FEFFFFFFFFFFFFF),
        ] {
            assert_eq!(coordinate(text.as_bytes()).unwrap().to_bits(), bits, "{text}");
        }
        for bad in ["", ".", "e5", "+", "--1", "1.2.3", "1e+", "inf", "0x10", "1 "] {
            assert!(coordinate(bad.as_bytes()).is_err(), "{bad:?}");
        }
    }
}
