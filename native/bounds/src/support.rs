//! Native support clearance kernel (#2154): the 3MF mesh reader behind
//! `support_clearance.leaves` and the ray raster of `_raster`.
//!
//! The Python oracles are `print_handy.core.support_clearance._leaves_python`
//! (ElementTree) and `_raster_python` (numpy); both stay forever as the
//! fallback. The dispatcher is `print_handy/core/support_native.py`.
//!
//! # Model reader (`read_model`)
//!
//! One pass over a `.model` member that cuts every mesh body (the bytes
//! between `<mesh>` and `</mesh>`) out of the document and returns the rest
//! (the "structure", which Python parses with ElementTree) plus, per cut
//! mesh in document order, its vertex coordinates and triangle indices.
//! ElementTree then sees exactly the document it would have seen, minus
//! mesh children, so every structural answer (objects, components, build
//! items, transforms, errors) stays the oracle's own. The reader answers
//! only when it can prove the cut changes nothing else, and declines
//! (`None`) otherwise; Python then reads the member another way:
//!
//! * the prologue is an optional UTF-8 BOM and an optional
//!   `<?xml ...?>` declaration whose encoding, if named, is UTF-8 (any
//!   other byte order mark declines);
//! * the document holds no other `<?` and no `<!` (comments, CDATA and a
//!   doctype decline), so every `<` starts a tag;
//! * a start tag whose local name is `mesh` has no attributes and is not
//!   an empty-element tag (`<mesh>`, optional whitespace before `>`);
//! * a mesh body is whitespace and these elements only: `<vertices>` and
//!   `<triangles>` (no attributes, not empty-element tags) holding
//!   self-closing `<vertex .../>` and `<triangle .../>` tags; any other
//!   content, text or markup declines; elements match on their local name,
//!   as the oracle's do, and each end tag repeats its start tag's name;
//! * a prefixed element or attribute name (`ns0:vertex`, `slic3rpe:...`)
//!   needs its prefix declared on the root start tag (or, for an
//!   attribute only, the predeclared `xml`), and is accepted only when no
//!   `xmlns` appears anywhere after the root start tag, so the root's
//!   declarations are the ones in scope;
//! * every attribute in a body is `name="value"` or `name='value'` with
//!   XML whitespace between attributes, ASCII names of the form
//!   `[A-Za-z_][A-Za-z0-9_.-]*` with at most one `prefix:`, values in
//!   printable ASCII plus tab, CR and LF with no `<` or `&`; `xmlns`
//!   attributes decline; two attributes with the same expanded name
//!   decline (Expat refuses those);
//! * `x`, `y`, `z` each appear once on a vertex and are plain decimals,
//!   `[+-]?(digits[.digits*]|.digits)([eE][+-]?digits)?`, read with
//!   correct rounding exactly like Python's `float()`; `v1`, `v2`, `v3`
//!   each appear once on a triangle and are ASCII digits whose value fits
//!   an `i64`, read like Python's `int()`. Anything else declines.
//!
//! Index range checks are left to the caller: numpy indexing raises for an
//! out-of-range index just as the oracle's does, and the dispatcher then
//! runs the oracle.
//!
//! # Raster (`raster`)
//!
//! The inner loop of `_raster_python`. Python computes, with the oracle's
//! own numpy expressions, each triangle's first cell (`i0`, `j0`), cell
//! counts (`sx`, `sy`), its offset grid side `s` and the visit order (by
//! size bucket, then triangle index). This loop then emits, for each
//! triangle in that order and each offset in row-major order inside both
//! the triangle's cell box and the `s` by `s` grid, the hits the oracle
//! emits: the same float operations in the same order (no fused
//! multiply-add), the same integer wrapping, the same comparisons (a NaN
//! compares false in both).

/// Version handshake with the Python dispatcher. Bump on any semantic change.
pub const SUPPORT_KERNEL_VERSION: u32 = 1;

/// One cut mesh: `x y z` per vertex and `v1 v2 v3` per triangle, in order.
#[derive(Debug, Default, PartialEq)]
pub struct MeshTable {
    pub vertices: Vec<f64>,
    pub triangles: Vec<i64>,
}

/// The document without mesh bodies, and the cut meshes in document order.
#[derive(Debug, PartialEq)]
pub struct ModelRead {
    pub structure: Vec<u8>,
    pub meshes: Vec<MeshTable>,
}

fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

fn skip_ws(s: &[u8], mut i: usize) -> usize {
    while i < s.len() && is_ws(s[i]) {
        i += 1;
    }
    i
}

fn find_byte(s: &[u8], b: u8, from: usize) -> Option<usize> {
    s.get(from..)?.iter().position(|&c| c == b).map(|p| p + from)
}

fn find_seq(s: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if from > s.len() || s.len() - from < needle.len() {
        return None;
    }
    s[from..].windows(needle.len()).position(|w| w == needle).map(|p| p + from)
}

/// The end of a tag name starting at `i`: the first whitespace, `/` or `>`.
fn name_end(s: &[u8], mut i: usize) -> usize {
    while i < s.len() && !is_ws(s[i]) && s[i] != b'/' && s[i] != b'>' {
        i += 1;
    }
    i
}

fn local_name(name: &[u8]) -> &[u8] {
    match name.iter().rposition(|&c| c == b':') {
        Some(p) => &name[p + 1..],
        None => name,
    }
}

fn attr_name_ok(name: &[u8]) -> bool {
    let first_ok = |c: u8| c.is_ascii_alphabetic() || c == b'_';
    let rest_ok = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-');
    let part_ok = |p: &[u8]| !p.is_empty() && first_ok(p[0]) && p[1..].iter().all(|&c| rest_ok(c));
    match name.iter().position(|&c| c == b':') {
        None => part_ok(name),
        Some(p) => part_ok(&name[..p]) && part_ok(&name[p + 1..]),
    }
}

fn value_byte_ok(c: u8) -> bool {
    (0x20..0x7f).contains(&c) && c != b'<' && c != b'&' || matches!(c, b'\t' | b'\n' | b'\r')
}

/// One parsed tag's attributes as (name, value) byte ranges.
struct Tag<'a> {
    attrs: Vec<(&'a [u8], &'a [u8])>,
    end: usize,
    empty: bool,
}

/// Attributes of a start tag whose name ends at `i`, strictly; None declines.
fn parse_attrs(s: &[u8], mut i: usize) -> Option<Tag<'_>> {
    let mut attrs = Vec::new();
    loop {
        let after = skip_ws(s, i);
        let spaced = after > i;
        i = after;
        match *s.get(i)? {
            b'>' => return Some(Tag { attrs, end: i + 1, empty: false }),
            b'/' => {
                if *s.get(i + 1)? != b'>' {
                    return None;
                }
                return Some(Tag { attrs, end: i + 2, empty: true });
            }
            _ => {}
        }
        if !spaced {
            return None;
        }
        let start = i;
        while i < s.len() && !is_ws(s[i]) && !matches!(s[i], b'=' | b'/' | b'>') {
            i += 1;
        }
        let name = &s[start..i];
        if !attr_name_ok(name) {
            return None;
        }
        i = skip_ws(s, i);
        if *s.get(i)? != b'=' {
            return None;
        }
        i = skip_ws(s, i + 1);
        let quote = *s.get(i)?;
        if quote != b'"' && quote != b'\'' {
            return None;
        }
        let close = find_byte(s, quote, i + 1)?;
        let value = &s[i + 1..close];
        if !value.iter().all(|&c| value_byte_ok(c)) {
            return None;
        }
        attrs.push((name, value));
        i = close + 1;
    }
}

/// Namespace context for prefixed attributes in mesh bodies.
struct Prefixes<'a> {
    /// prefix -> URI from the root start tag (`xml` is predeclared).
    declared: Vec<(&'a [u8], &'a [u8])>,
    /// Whether `xmlns` appears anywhere after the root start tag.
    inner: Option<bool>,
    after_root: usize,
}

const XML_URI: &[u8] = b"http://www.w3.org/XML/1998/namespace";

impl<'a> Prefixes<'a> {
    fn uri(&mut self, doc: &[u8], prefix: &[u8]) -> Option<&'a [u8]> {
        let inner = *self.inner.get_or_insert_with(|| find_seq(doc, b"xmlns", self.after_root).is_some());
        if inner {
            return None;
        }
        if prefix == b"xml" {
            return Some(XML_URI);
        }
        self.declared.iter().find(|(p, _)| *p == prefix).map(|(_, u)| *u)
    }
}

/// Check a body tag's attribute names: no xmlns, declared prefixes, and no
/// two attributes with one expanded name. Returns None to decline.
fn check_names(doc: &[u8], attrs: &[(&[u8], &[u8])], ns: &mut Prefixes<'_>) -> Option<()> {
    let mut expanded: Vec<(Option<&[u8]>, &[u8])> = Vec::with_capacity(attrs.len());
    for (name, _) in attrs {
        let key = match name.iter().position(|&c| c == b':') {
            None => {
                if *name == b"xmlns" {
                    return None;
                }
                (None, *name)
            }
            Some(p) => {
                let prefix = &name[..p];
                if prefix == b"xmlns" {
                    return None;
                }
                (Some(ns.uri(doc, prefix)?), &name[p + 1..])
            }
        };
        if expanded.contains(&key) {
            return None;
        }
        expanded.push(key);
    }
    Some(())
}

/// Python `float()` of a plain decimal token, or None outside the grammar.
pub fn parse_decimal(token: &[u8]) -> Option<f64> {
    let mut i = 0;
    if matches!(token.first(), Some(b'+') | Some(b'-')) {
        i = 1;
    }
    let int_start = i;
    while i < token.len() && token[i].is_ascii_digit() {
        i += 1;
    }
    let int_digits = i - int_start;
    let mut frac_digits = 0;
    let mut dot = None;
    if i < token.len() && token[i] == b'.' {
        dot = Some(i);
        i += 1;
        let frac_start = i;
        while i < token.len() && token[i].is_ascii_digit() {
            i += 1;
        }
        frac_digits = i - frac_start;
    }
    if int_digits == 0 && frac_digits == 0 {
        return None;
    }
    let mant_end = i;
    if i < token.len() && (token[i] == b'e' || token[i] == b'E') {
        i += 1;
        if matches!(token.get(i), Some(b'+') | Some(b'-')) {
            i += 1;
        }
        let exp_start = i;
        while i < token.len() && token[i].is_ascii_digit() {
            i += 1;
        }
        if i == exp_start {
            return None;
        }
    }
    if i != token.len() {
        return None;
    }
    // Rust's parser is correctly rounded like Python's; it only rejects a
    // dot with no digits after it, which `0` restores without changing the value.
    let text = std::str::from_utf8(token).ok()?;
    let parsed = if dot.is_some() && frac_digits == 0 {
        let mut fixed = String::with_capacity(text.len() + 1);
        fixed.push_str(&text[..mant_end]);
        fixed.push('0');
        fixed.push_str(&text[mant_end..]);
        fixed.parse::<f64>()
    } else {
        text.parse::<f64>()
    };
    parsed.ok()
}

/// Python `int()` of an all-digit token that fits an i64, else None.
fn parse_index(token: &[u8]) -> Option<i64> {
    if token.is_empty() || !token.iter().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let mut value: i64 = 0;
    for &c in token {
        value = value.checked_mul(10)?.checked_add(i64::from(c - b'0'))?;
    }
    Some(value)
}

/// The three named values of a vertex or triangle tag, each exactly once.
fn three<'a>(attrs: &[(&'a [u8], &'a [u8])], names: [&[u8]; 3]) -> Option<[&'a [u8]; 3]> {
    let mut found: [Option<&[u8]>; 3] = [None; 3];
    for (name, value) in attrs {
        for (k, want) in names.iter().enumerate() {
            if name == want {
                if found[k].is_some() {
                    return None;
                }
                found[k] = Some(value);
            }
        }
    }
    Some([found[0]?, found[1]?, found[2]?])
}

#[derive(PartialEq)]
enum Section {
    Top,
    Vertices,
    Triangles,
}

/// A qualified element name's local part, once its prefix (if any) is
/// declared on the root start tag; None declines.
fn element_local<'a>(doc: &[u8], name: &'a [u8], ns: &mut Prefixes<'_>) -> Option<&'a [u8]> {
    let local = local_name(name);
    if name.len() != local.len() {
        let prefix = &name[..name.len() - local.len() - 1];
        if prefix == b"xml" || prefix == b"xmlns" {
            return None;
        }
        ns.uri(doc, prefix)?;
    }
    Some(local)
}

/// Read one mesh body starting at `i` (just after the `<mesh>` start tag
/// named `mesh_name`): the table and the offset of its end tag. None declines.
fn read_body(doc: &[u8], mut i: usize, mesh_name: &[u8], ns: &mut Prefixes<'_>) -> Option<(MeshTable, usize)> {
    let mut table = MeshTable::default();
    let mut section = Section::Top;
    let mut open: &[u8] = b"";
    loop {
        i = skip_ws(doc, i);
        if *doc.get(i)? != b'<' {
            return None;
        }
        if *doc.get(i + 1)? == b'/' {
            // An end tag must repeat its start tag's qualified name exactly.
            let n_end = name_end(doc, i + 2);
            let name = &doc[i + 2..n_end];
            let close = skip_ws(doc, n_end);
            if *doc.get(close)? != b'>' {
                return None;
            }
            match section {
                Section::Vertices | Section::Triangles if name == open => section = Section::Top,
                Section::Top if name == mesh_name => return Some((table, i)),
                _ => return None,
            }
            i = close + 1;
            continue;
        }
        let n_end = name_end(doc, i + 1);
        let name = &doc[i + 1..n_end];
        let local = element_local(doc, name, ns)?;
        let tag = parse_attrs(doc, n_end)?;
        match (&section, local) {
            (Section::Top, b"vertices") | (Section::Top, b"triangles") => {
                if tag.empty || !tag.attrs.is_empty() {
                    return None;
                }
                section = if local == b"vertices" { Section::Vertices } else { Section::Triangles };
                open = name;
            }
            (Section::Vertices, b"vertex") => {
                if !tag.empty {
                    return None;
                }
                check_names(doc, &tag.attrs, ns)?;
                for value in three(&tag.attrs, [b"x", b"y", b"z"])? {
                    table.vertices.push(parse_decimal(value)?);
                }
            }
            (Section::Triangles, b"triangle") => {
                if !tag.empty {
                    return None;
                }
                check_names(doc, &tag.attrs, ns)?;
                for value in three(&tag.attrs, [b"v1", b"v2", b"v3"])? {
                    table.triangles.push(parse_index(value)?);
                }
            }
            _ => return None,
        }
        i = tag.end;
    }
}

/// The offset after an allowed prologue (BOM and XML declaration), or None.
fn prologue(doc: &[u8]) -> Option<usize> {
    if doc.starts_with(b"\xff\xfe") || doc.starts_with(b"\xfe\xff") {
        return None;
    }
    let mut i = if doc.starts_with(b"\xef\xbb\xbf") { 3 } else { 0 };
    if doc[i..].starts_with(b"<?") {
        if !doc[i..].starts_with(b"<?xml") || !doc.get(i + 5).is_some_and(|&c| is_ws(c)) {
            return None;
        }
        let end = find_seq(doc, b"?>", i)?;
        let decl = &doc[i..end];
        if let Some(at) = find_seq(decl, b"encoding", 0) {
            let mut j = skip_ws(decl, at + 8);
            if decl.get(j) != Some(&b'=') {
                return None;
            }
            j = skip_ws(decl, j + 1);
            let quote = *decl.get(j)?;
            if quote != b'"' && quote != b'\'' {
                return None;
            }
            let close = find_byte(decl, quote, j + 1)?;
            if !decl[j + 1..close].eq_ignore_ascii_case(b"utf-8") {
                return None;
            }
        }
        i = end + 2;
    }
    Some(i)
}

/// Cut the mesh bodies out of a `.model` member (see the module docs).
pub fn read_model(doc: &[u8]) -> Option<ModelRead> {
    let mut i = prologue(doc)?;
    let mut structure = Vec::with_capacity(doc.len().min(1 << 20));
    let mut meshes = Vec::new();
    let mut copied = 0;
    let mut ns: Option<Prefixes<'_>> = None;
    while let Some(lt) = find_byte(doc, b'<', i) {
        let next = *doc.get(lt + 1)?;
        if next == b'!' || next == b'?' {
            return None;
        }
        if next == b'/' {
            i = lt + 2;
            continue;
        }
        let n_end = name_end(doc, lt + 1);
        let name = &doc[lt + 1..n_end];
        if ns.is_none() {
            // The root start tag: its prefix declarations serve the bodies.
            let tag = parse_attrs(doc, n_end)?;
            let mut declared = Vec::new();
            for (attr, value) in &tag.attrs {
                if let Some(prefix) = attr.strip_prefix(b"xmlns:") {
                    declared.push((prefix, *value));
                }
            }
            ns = Some(Prefixes { declared, inner: None, after_root: tag.end });
        }
        if local_name(name) == b"mesh" {
            let ns = ns.as_mut()?;
            element_local(doc, name, ns)?;
            let open = skip_ws(doc, n_end);
            if doc.get(open) != Some(&b'>') {
                return None;
            }
            let body = open + 1;
            let (table, close) = read_body(doc, body, name, ns)?;
            structure.extend_from_slice(&doc[copied..body]);
            copied = close;
            meshes.push(table);
            i = close + 2;
            continue;
        }
        i = n_end;
    }
    structure.extend_from_slice(&doc[copied..]);
    Some(ModelRead { structure, meshes })
}

/// Hits of `_raster_python`, in its order: (cell index, z, triangle index).
pub struct Hits {
    pub cells: Vec<i64>,
    pub zs: Vec<f64>,
    pub ids: Vec<i64>,
}

/// Inputs of the raster loop (see the module docs).
pub struct RasterInput<'a> {
    /// Nine float64 values per triangle: x y z of its three corners.
    pub tris: &'a [f64],
    pub i0: &'a [i64],
    pub j0: &'a [i64],
    pub sx: &'a [i64],
    pub sy: &'a [i64],
    pub side: &'a [i64],
    pub order: &'a [i64],
    pub lo: [f64; 2],
    pub cell: f64,
    pub w: i64,
    pub h: i64,
}

pub fn raster(r: &RasterInput<'_>) -> Result<Hits, String> {
    let n = r.i0.len();
    if r.tris.len() != n * 9 || [r.j0.len(), r.sx.len(), r.sy.len(), r.side.len()].iter().any(|&k| k != n) {
        return Err("raster input lengths disagree".to_string());
    }
    let mut hits = Hits { cells: Vec::new(), zs: Vec::new(), ids: Vec::new() };
    for &t in r.order {
        let k = usize::try_from(t).ok().filter(|&k| k < n).ok_or("raster order out of range")?;
        let p = &r.tris[k * 9..k * 9 + 9];
        let (ax, ay, az, bx, by, bz, cx, cy, cz) = (p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8]);
        let d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy);
        if d.abs() < 1e-12 || d.is_nan() {
            // `np.abs(d) >= 1e-12` is false for every ray of this triangle.
            continue;
        }
        let nx = r.sx[k].min(r.side[k]);
        let ny = r.sy[k].min(r.side[k]);
        for oy in 0..ny.max(0) {
            let iy = r.j0[k].wrapping_add(oy);
            if iy < 0 || iy >= r.h {
                continue;
            }
            let py = r.lo[1] + (iy as f64 + 0.5) * r.cell;
            for ox in 0..nx.max(0) {
                let ix = r.i0[k].wrapping_add(ox);
                if ix < 0 || ix >= r.w {
                    continue;
                }
                let px = r.lo[0] + (ix as f64 + 0.5) * r.cell;
                let l1 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / d;
                let l2 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / d;
                let l3 = 1.0 - l1 - l2;
                if l1 >= -1e-9 && l2 >= -1e-9 && l3 >= -1e-9 {
                    hits.cells.push(iy.wrapping_mul(r.w).wrapping_add(ix));
                    hits.zs.push(l1 * az + l2 * bz + l3 * cz);
                    hits.ids.push(t);
                }
            }
        }
    }
    Ok(hits)
}

// ---------------------------------------------------------------------------
// Python bindings (registered by lib.rs's #[pymodule])
// ---------------------------------------------------------------------------

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList};

fn le_bytes<'py, T: Copy>(py: Python<'py>, values: &[T], to: impl Fn(T) -> [u8; 8]) -> Bound<'py, PyBytes> {
    let mut out = Vec::with_capacity(values.len() * 8);
    for &v in values {
        out.extend_from_slice(&to(v));
    }
    PyBytes::new(py, &out)
}

/// `(structure, [(vertices, triangles), ...])` for a `.model` member, the
/// tables as little-endian float64 and int64 bytes, or None to decline.
/// A panic raises `RuntimeError`, on which the dispatcher disables the kernel.
#[pyfunction]
#[allow(clippy::type_complexity)]
fn support_read_model<'py>(
    py: Python<'py>,
    model: &[u8],
) -> PyResult<Option<(Bound<'py, PyBytes>, Bound<'py, PyList>)>> {
    let outcome = py.detach(|| std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| read_model(model))));
    let read = match outcome {
        Ok(Some(read)) => read,
        Ok(None) => return Ok(None),
        Err(_) => return Err(PyRuntimeError::new_err("native support model reader panicked")),
    };
    let meshes = PyList::empty(py);
    for table in &read.meshes {
        let vertices = le_bytes(py, &table.vertices, f64::to_le_bytes);
        let triangles = le_bytes(py, &table.triangles, i64::to_le_bytes);
        meshes.append((vertices, triangles))?;
    }
    Ok(Some((PyBytes::new(py, &read.structure), meshes)))
}

/// `(cells, zs, ids)` of the raster loop as little-endian int64, float64
/// and int64 bytes. Inconsistent input raises `RuntimeError`.
#[pyfunction]
#[pyo3(signature = (tris, i0, j0, sx, sy, side, order, lo0, lo1, cell, w, h))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
fn support_raster<'py>(
    py: Python<'py>,
    tris: PyBuffer<f64>,
    i0: PyBuffer<i64>,
    j0: PyBuffer<i64>,
    sx: PyBuffer<i64>,
    sy: PyBuffer<i64>,
    side: PyBuffer<i64>,
    order: PyBuffer<i64>,
    lo0: f64,
    lo1: f64,
    cell: f64,
    w: i64,
    h: i64,
) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    let tris = tris.to_vec(py)?;
    let (i0, j0, sx, sy) = (i0.to_vec(py)?, j0.to_vec(py)?, sx.to_vec(py)?, sy.to_vec(py)?);
    let (side, order) = (side.to_vec(py)?, order.to_vec(py)?);
    let outcome = py.detach(|| {
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            raster(&RasterInput {
                tris: &tris,
                i0: &i0,
                j0: &j0,
                sx: &sx,
                sy: &sy,
                side: &side,
                order: &order,
                lo: [lo0, lo1],
                cell,
                w,
                h,
            })
        }))
    });
    let hits = match outcome {
        Ok(result) => result.map_err(PyRuntimeError::new_err)?,
        Err(_) => return Err(PyRuntimeError::new_err("native support raster panicked")),
    };
    Ok((
        le_bytes(py, &hits.cells, i64::to_le_bytes),
        le_bytes(py, &hits.zs, f64::to_le_bytes),
        le_bytes(py, &hits.ids, i64::to_le_bytes),
    ))
}

/// Add the support clearance kernel to the extension module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("SUPPORT_KERNEL_VERSION", SUPPORT_KERNEL_VERSION)?;
    m.add_function(wrap_pyfunction!(support_read_model, m)?)?;
    m.add_function(wrap_pyfunction!(support_raster, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const DOC: &[u8] = b"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<model unit=\"millimeter\" \
        xmlns=\"http://schemas.microsoft.com/3dmanufacturing/core/2015/02\" xmlns:s=\"urn:s\">\n\
        <resources><object id=\"1\" type=\"model\"><mesh>\n<vertices>\n\
        <vertex x=\"0\" y=\"1.5\" z=\"-2e1\"/>\n<vertex x=\".5\" y=\"1.\" z=\"+3\" extra='a>b'/>\n\
        </vertices>\n<triangles>\n<triangle v1=\"0\" v2=\"1\" v3=\"007\" paint_color=\"4\" s:seg=\"8\"/>\n\
        </triangles>\n</mesh></object></resources><build><item objectid=\"1\"/></build></model>\n";

    #[test]
    fn cuts_the_body_and_reads_the_tables() {
        let read = read_model(DOC).expect("canonical model reads");
        assert_eq!(read.meshes.len(), 1);
        assert_eq!(read.meshes[0].vertices, vec![0.0, 1.5, -20.0, 0.5, 1.0, 3.0]);
        assert_eq!(read.meshes[0].triangles, vec![0, 1, 7]);
        let text = String::from_utf8(read.structure).unwrap();
        assert!(text.contains("<mesh></mesh>"));
        assert!(!text.contains("vertex"));
        assert!(text.ends_with("</build></model>\n"));
    }

    fn declines(doc: &str) {
        assert!(read_model(doc.as_bytes()).is_none(), "should decline: {doc}");
    }

    fn body(inner: &str) -> String {
        format!(
            "<model xmlns=\"http://schemas.microsoft.com/3dmanufacturing/core/2015/02\" xmlns:s=\"urn:s\" \
             xmlns:t=\"urn:s\"><resources><object id=\"1\"><mesh>{inner}</mesh></object></resources></model>"
        )
    }

    #[test]
    fn declines_everything_outside_the_contract() {
        declines(&body("<vertices><vertex x=\"1\" y=\"2\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\" x=\"4\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1\"y=\"2\" z=\"3\"/></vertices>"));
        declines(&body("<vertices><vertex x=\" 1\" y=\"2\" z=\"3\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1_0\" y=\"2\" z=\"3\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"inf\" y=\"2\" z=\"3\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"&#49;\" y=\"2\" z=\"3\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\"></vertex></vertices>"));
        declines(&body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\" q:a=\"1\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\" s:a=\"1\" t:a=\"2\"/></vertices>"));
        declines(&body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\" xmlns:q=\"u\"/></vertices>"));
        declines(&body("<triangles><triangle v1=\"-1\" v2=\"2\" v3=\"3\"/></triangles>"));
        declines(&body("<triangles><triangle v1=\"+1\" v2=\"2\" v3=\"3\"/></triangles>"));
        declines(&body("<triangles><triangle v1=\"99999999999999999999\" v2=\"2\" v3=\"3\"/></triangles>"));
        declines(&body("<vertices>text</vertices>"));
        declines(&body("<vertices/>"));
        declines(&body("<!-- c --><vertices></vertices>"));
        declines(&body("<beamlattice/>"));
        declines(&body("<s:vertices></vertices>"));
        declines(&body("<q:vertices></q:vertices>"));
        declines(&body("<xml:vertices></xml:vertices>"));
        declines("<model><resources><object id=\"1\"><mesh/></object></resources></model>");
        declines("<model><resources><object id=\"1\"><mesh a=\"1\"></mesh></object></resources></model>");
        declines("<model><resources><object id=\"1\"><p:mesh></p:mesh></object></resources></model>");
        declines("<?xml version=\"1.0\" encoding=\"latin-1\"?><model/>");
        declines("<!DOCTYPE model><model/>");
        declines("<model><?pi x?></model>");
        assert!(read_model(b"\xff\xfe<\x00m\x00/\x00>\x00").is_none());
        let prefixed = "<model xmlns:c=\"urn:core\"><resources><object id=\"1\"><c:mesh><c:vertices>\
            <c:vertex x=\"1\" y=\"2\" z=\"3\"/></c:vertices></c:mesh></object></resources></model>";
        let read = read_model(prefixed.as_bytes()).expect("declared prefixes read");
        assert_eq!(read.meshes[0].vertices, vec![1.0, 2.0, 3.0]);
        assert!(String::from_utf8(read.structure).unwrap().contains("<c:mesh></c:mesh>"));
        declines(&prefixed.replace("</c:vertices></c:mesh>", "</c:vertices></mesh>"));
        let mut s = body("<vertices><vertex x=\"1\" y=\"2\" z=\"3\" s:a=\"1\"/></vertices>");
        assert!(read_model(s.as_bytes()).is_some());
        s.push_str("<x xmlns:s=\"urn:t\"/>");
        declines(&s);
    }

    #[test]
    fn decimals_read_like_python_float() {
        for (token, want) in [
            ("1", 1.0),
            ("-0", -0.0),
            ("1.", 1.0),
            ("1.e2", 100.0),
            (".25", 0.25),
            ("1E-2", 0.01),
            ("0.1", 0.1),
            ("1e400", f64::INFINITY),
            ("-1e400", f64::NEG_INFINITY),
            ("1e-400", 0.0),
            ("123456789012345678901234567890", 1.2345678901234568e29),
            ("2.2250738585072011e-308", 2.225073858507201e-308),
        ] {
            let got = parse_decimal(token.as_bytes()).unwrap();
            assert_eq!(got.to_bits(), want.to_bits(), "{token}");
        }
        assert_eq!(parse_decimal(b"1e99999999999999999999").unwrap(), f64::INFINITY);
        assert_eq!(parse_decimal(b"1e-99999999999999999999").unwrap(), 0.0);
        for bad in ["", ".", "e1", "1e", "1e+", "+", "1.2.3", "1x", "0x1", "nan", "1 "] {
            assert!(parse_decimal(bad.as_bytes()).is_none(), "{bad}");
        }
    }

    #[test]
    fn raster_matches_a_hand_count() {
        // One right triangle over a 4x4 grid of unit cells at the origin.
        let tris = [0.0, 0.0, 1.0, 4.0, 0.0, 1.0, 0.0, 4.0, 3.0];
        let input = RasterInput {
            tris: &tris,
            i0: &[0],
            j0: &[0],
            sx: &[4],
            sy: &[4],
            side: &[4],
            order: &[0],
            lo: [0.0, 0.0],
            cell: 1.0,
            w: 4,
            h: 4,
        };
        let hits = raster(&input).unwrap();
        // Cell centers (x + 0.5, y + 0.5) inside x + y <= 4.
        assert_eq!(hits.cells, vec![0, 1, 2, 3, 4, 5, 6, 8, 9, 12]);
        assert_eq!(hits.ids, vec![0; 10]);
        assert_eq!(hits.zs[0], 1.25);
        let bad = RasterInput { order: &[1], ..input };
        assert!(raster(&bad).is_err());
    }
}
