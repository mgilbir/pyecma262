//! The native matcher of pyecma262.
//!
//! A port of `src/pyecma262/_vm.py`, instruction for instruction: the same
//! program, the same backtracking order, the same step charges and budget
//! checks, and the same failure memo switched on at the same moment. The two
//! must agree on every result and on every step count; the test suite runs
//! everything on both and compares them directly.
//!
//! Programs come from pyecma262's own compiler through `_bridge.py`. They are
//! validated on construction (every program counter, register, matcher and
//! table index in range), so that matching never indexes out of bounds.

#![forbid(unsafe_code)]

use memchr::memmem;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBytes, PyList, PyString};
use std::collections::{HashMap, HashSet};

const TICK: i64 = 4096;

/// Inputs at least this long are matched with the GIL released.
const DETACH_AT: usize = 1 << 14;

// Opcodes, numbered as in _compiler.py.
const MATCH: i64 = 0;
const CHAR: i64 = 1;
const CHAR_B: i64 = 2;
const SET: i64 = 3;
const SET_B: i64 = 4;
const NSET: i64 = 5;
const NSET_B: i64 = 6;
const RANGES: i64 = 7;
const RANGES_B: i64 = 8;
const ANY: i64 = 9;
const ANY_B: i64 = 10;
const SPLIT: i64 = 11;
const JMP: i64 = 12;
const SAVE: i64 = 13;
const STAR: i64 = 14;
const LOOP: i64 = 15;
const LOOP_ITER: i64 = 16;
const LOOP_END: i64 = 17;
const LOOP_INIT: i64 = 18;
const BOL: i64 = 19;
const MBOL: i64 = 20;
const EOL: i64 = 21;
const MEOL: i64 = 22;
const WORDB: i64 = 23;
const NWORDB: i64 = 24;
const LOOK: i64 = 25;
const LOOK_END: i64 = 26;
const BACKREF: i64 = 27;
const BACKREF_B: i64 = 28;
const STRINGS: i64 = 29;
const STRINGS_B: i64 = 30;
const RESET: i64 = 31;

fn is_line_terminator(c: u32) -> bool {
    c == 0x0A || c == 0x0D || c == 0x2028 || c == 0x2029
}

// ------------------------------------------------------------------ matchers

/// A set of characters: an ASCII table and sorted, disjoint inclusive ranges.
struct Matcher {
    ascii: [bool; 128],
    ranges: Vec<(u32, u32)>,
}

impl Matcher {
    fn new(mut ranges: Vec<(u32, u32)>) -> PyResult<Self> {
        ranges.sort_unstable();
        for w in ranges.windows(2) {
            if w[0].1 >= w[1].0 {
                return Err(PyValueError::new_err("matcher ranges overlap"));
            }
        }
        if ranges.iter().any(|&(lo, hi)| lo > hi) {
            return Err(PyValueError::new_err("matcher range out of order"));
        }
        let mut ascii = [false; 128];
        for &(lo, hi) in &ranges {
            if lo < 128 {
                for c in lo..=hi.min(127) {
                    ascii[c as usize] = true;
                }
            }
        }
        Ok(Matcher { ascii, ranges })
    }

    #[inline(always)]
    fn test(&self, c: u32) -> bool {
        if c < 128 {
            return self.ascii[c as usize];
        }
        let i = self.ranges.partition_point(|&(lo, _)| lo <= c);
        i > 0 && c <= self.ranges[i - 1].1
    }
}

// ------------------------------------------------------------------ tries

struct TrieNode {
    children: HashMap<u32, usize>,
    end: bool,
}

/// The strings of a `v`-mode class, as the trie the Python VM walks.
struct Trie {
    nodes: Vec<TrieNode>,
}

impl Trie {
    fn new(strings: Vec<Vec<u32>>) -> Self {
        let mut nodes = vec![TrieNode {
            children: HashMap::new(),
            end: false,
        }];
        for s in strings {
            let mut at = 0;
            for c in s {
                let next = match nodes[at].children.get(&c) {
                    Some(&n) => n,
                    None => {
                        nodes.push(TrieNode {
                            children: HashMap::new(),
                            end: false,
                        });
                        let n = nodes.len() - 1;
                        nodes[at].children.insert(c, n);
                        n
                    }
                };
                at = next;
            }
            nodes[at].end = true;
        }
        Trie { nodes }
    }
}

// ------------------------------------------------------------------ program

enum Op {
    Match,
    Char(u32),
    CharB(u32),
    Set(usize),
    SetB(usize),
    Any,
    AnyB,
    Split(usize, usize),
    Jmp(usize),
    Save(usize),
    Star {
        m: usize,
        lo: i64,
        hi: i64,
        greedy: bool,
        backward: bool,
    },
    Loop {
        r: usize,
        lo: i64,
        hi: i64,
        greedy: bool,
        exit: usize,
    },
    LoopIter {
        mark: usize,
        s0: i64,
        s1: i64,
    },
    LoopEnd {
        r: usize,
        mark: usize,
        lo: i64,
        head: usize,
    },
    LoopInit(usize),
    Bol,
    Mbol,
    Eol,
    Meol,
    WordB(usize, bool),
    Look {
        negated: bool,
        end: usize,
    },
    LookEnd,
    Backref {
        groups: Vec<usize>,
        table: Option<usize>,
        backward: bool,
    },
    Strings {
        trie: usize,
        m: usize,
        has_empty: bool,
        fold: Option<usize>,
        backward: bool,
    },
    Reset(i64, i64),
}

/// The enclosing loops of a choice point: (counter, min, bounded, mark or -1).
type MemoInfo = Vec<(usize, i64, bool, i64)>;

#[pyclass(frozen, module = "pyecma262._native")]
struct Program {
    ops: Vec<Op>,
    matchers: Vec<Matcher>,
    tables: Vec<HashMap<u32, u32>>,
    tries: Vec<Trie>,
    memo_info: Vec<Option<MemoInfo>>,
    first: Option<usize>,
    min_length: i64,
    nregs: usize,
    ncap: usize,
    has_backrefs: bool,
    /// The characters every match begins with (see `literal_prefix`).
    prefix: Vec<u32>,
    /// The prefix as a byte searcher, for byte input; None when a prefix
    /// character is not a byte (no byte input can then contain it). Boxed:
    /// a Finder needs 32-byte alignment (it holds AVX2 vectors), and a
    /// pyclass lives in memory Python allocated, aligned to 16 only.
    prefix_finder: Option<Box<memmem::Finder<'static>>>,
    /// The bytes the first matcher accepts, when there are at most three:
    /// byte input is then searched with memchr.
    first_bytes: Option<Vec<u8>>,
}

/// The characters every match begins with: the CHAR instructions that start
/// the program, past any SAVEs (as `_compiler._literal_prefix` finds them).
fn literal_prefix(ops: &[Op]) -> Vec<u32> {
    ops.iter()
        .skip_while(|op| matches!(op, Op::Save(_)))
        .map_while(|op| match op {
            Op::Char(c) => Some(*c),
            _ => None,
        })
        .collect()
}

/// The bytes a matcher accepts, if there are at most three.
fn few_bytes(m: &Matcher) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    for &(lo, hi) in &m.ranges {
        if lo > 0xFF {
            break;
        }
        for c in lo..=hi.min(0xFF) {
            if out.len() == 3 {
                return None;
            }
            out.push(u8::try_from(c).ok()?);
        }
    }
    Some(out)
}

// Python allocates a pyclass's memory and aligns it to 16 bytes only; a
// field that needs more (a SIMD vector, say) must be boxed, or reading it
// can fault.
const _: () = assert!(std::mem::align_of::<Program>() <= 16);
const _: () = assert!(std::mem::align_of::<Input>() <= 16);

fn bad(what: &str) -> PyErr {
    PyValueError::new_err(format!("invalid native program: {what}"))
}

fn arg(op: &[i64], i: usize) -> PyResult<i64> {
    op.get(i).copied().ok_or_else(|| bad("missing operand"))
}

fn index(op: &[i64], i: usize, below: usize, what: &str) -> PyResult<usize> {
    let v = arg(op, i)?;
    if v < 0 || v as usize >= below {
        return Err(bad(what));
    }
    Ok(v as usize)
}

fn optional_index(op: &[i64], i: usize, below: usize, what: &str) -> PyResult<Option<usize>> {
    if arg(op, i)? < 0 {
        Ok(None)
    } else {
        index(op, i, below, what).map(Some)
    }
}

fn flag(op: &[i64], i: usize) -> PyResult<bool> {
    match arg(op, i)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(bad("boolean operand")),
    }
}

/// Repetition bounds `(lo, hi)`: `0 <= lo`, and `hi` is -1 (unbounded) or at
/// least `lo`.
fn bounds(op: &[i64], i: usize) -> PyResult<(i64, i64)> {
    let (lo, hi) = (arg(op, i)?, arg(op, i + 1)?);
    if lo < 0 || (hi != -1 && hi < lo) {
        return Err(bad("repetition bounds"));
    }
    Ok((lo, hi))
}

fn slot_range(s0: i64, s1: i64, nregs: usize) -> PyResult<()> {
    if s0 <= s1 && (s0 < 0 || s1 as usize >= nregs) {
        return Err(bad("register range"));
    }
    Ok(())
}

#[pymethods]
impl Program {
    #[new]
    #[allow(clippy::too_many_arguments)]
    fn new(
        ops: Vec<Vec<i64>>,
        matchers: Vec<Vec<(u32, u32)>>,
        tables: Vec<Vec<(u32, u32)>>,
        tries: Vec<Vec<Vec<u32>>>,
        memo_info: Vec<Option<MemoInfo>>,
        first: Option<usize>,
        min_length: i64,
        nregs: usize,
        ncap: usize,
        has_backrefs: bool,
    ) -> PyResult<Self> {
        let plen = ops.len();
        let nm = matchers.len();
        let nt = tables.len();
        let ntr = tries.len();
        if plen == 0 || memo_info.len() != plen || ncap > nregs || ncap < 2 || min_length < 0 {
            return Err(bad("sizes"));
        }
        if first.is_some_and(|m| m >= nm) {
            return Err(bad("first matcher"));
        }
        for info in memo_info.iter().flatten() {
            for &(counter, _, _, mark) in info {
                if counter >= nregs || mark >= nregs as i64 || mark < -1 {
                    return Err(bad("memo register"));
                }
            }
        }
        let mut out = Vec::with_capacity(plen);
        for op in &ops {
            let code = arg(op, 0)?;
            let reg = |i: usize| index(op, i, nregs, "register");
            let pc = |i: usize| index(op, i, plen, "program counter");
            out.push(match code {
                MATCH => Op::Match,
                CHAR => Op::Char(u32::try_from(arg(op, 1)?).map_err(|_| bad("char"))?),
                CHAR_B => Op::CharB(u32::try_from(arg(op, 1)?).map_err(|_| bad("char"))?),
                SET | NSET | RANGES => Op::Set(index(op, 1, nm, "matcher")?),
                SET_B | NSET_B | RANGES_B => Op::SetB(index(op, 1, nm, "matcher")?),
                ANY => Op::Any,
                ANY_B => Op::AnyB,
                SPLIT => Op::Split(pc(1)?, pc(2)?),
                JMP => Op::Jmp(pc(1)?),
                SAVE => Op::Save(reg(1)?),
                STAR => {
                    let (lo, hi) = bounds(op, 2)?;
                    Op::Star {
                        m: index(op, 1, nm, "matcher")?,
                        lo,
                        hi,
                        greedy: flag(op, 4)?,
                        backward: flag(op, 5)?,
                    }
                }
                LOOP => {
                    let (lo, hi) = bounds(op, 2)?;
                    Op::Loop {
                        r: reg(1)?,
                        lo,
                        hi,
                        greedy: flag(op, 4)?,
                        exit: pc(5)?,
                    }
                }
                LOOP_ITER => {
                    let (s0, s1) = (arg(op, 2)?, arg(op, 3)?);
                    slot_range(s0, s1, nregs)?;
                    Op::LoopIter { mark: reg(1)?, s0, s1 }
                }
                LOOP_END => {
                    let lo = arg(op, 3)?;
                    if lo < 0 {
                        return Err(bad("repetition bounds"));
                    }
                    Op::LoopEnd {
                        r: reg(1)?,
                        mark: reg(2)?,
                        lo,
                        head: pc(4)?,
                    }
                }
                LOOP_INIT => Op::LoopInit(reg(1)?),
                BOL => Op::Bol,
                MBOL => Op::Mbol,
                EOL => Op::Eol,
                MEOL => Op::Meol,
                WORDB => Op::WordB(index(op, 1, nm, "matcher")?, true),
                NWORDB => Op::WordB(index(op, 1, nm, "matcher")?, false),
                LOOK => Op::Look {
                    negated: flag(op, 1)?,
                    end: pc(2)?,
                },
                LOOK_END => Op::LookEnd,
                BACKREF | BACKREF_B => {
                    let mut groups = Vec::new();
                    for i in 2..op.len() {
                        let g = index(op, i, ncap / 2, "group")?;
                        groups.push(g);
                    }
                    Op::Backref {
                        groups,
                        table: optional_index(op, 1, nt, "table")?,
                        backward: code == BACKREF_B,
                    }
                }
                STRINGS | STRINGS_B => Op::Strings {
                    trie: index(op, 1, ntr, "trie")?,
                    m: index(op, 2, nm, "matcher")?,
                    has_empty: flag(op, 3)?,
                    fold: optional_index(op, 4, nt, "fold table")?,
                    backward: code == STRINGS_B,
                },
                RESET => {
                    let (s0, s1) = (arg(op, 1)?, arg(op, 2)?);
                    slot_range(s0, s1, nregs)?;
                    Op::Reset(s0, s1)
                }
                _ => return Err(bad("opcode")),
            });
        }
        // Every instruction but MATCH, JMP and the loop jumps falls through to
        // the next one, which must exist.
        for (i, op) in out.iter().enumerate() {
            let falls_through = !matches!(op, Op::Match | Op::Jmp(_));
            if falls_through && i + 1 >= plen {
                return Err(bad("program ends without MATCH"));
            }
        }
        // A LOOK's end must be just after a LOOK_END.
        for op in &out {
            if let Op::Look { end, .. } = op {
                if *end == 0 || !matches!(out[*end - 1], Op::LookEnd) {
                    return Err(bad("lookaround end"));
                }
            }
        }
        let matchers: Vec<Matcher> = matchers.into_iter().map(Matcher::new).collect::<PyResult<_>>()?;
        let prefix = literal_prefix(&out);
        let prefix_finder = prefix
            .iter()
            .map(|&c| u8::try_from(c).ok())
            .collect::<Option<Vec<u8>>>()
            .map(|b| Box::new(memmem::Finder::new(&b).into_owned()));
        let first_bytes = first.and_then(|f| few_bytes(&matchers[f]));
        Ok(Program {
            ops: out,
            matchers,
            tables: tables.into_iter().map(|t| t.into_iter().collect()).collect(),
            tries: tries.into_iter().map(Trie::new).collect(),
            memo_info,
            first,
            min_length,
            nregs,
            ncap,
            has_backrefs,
            prefix,
            prefix_finder,
            first_bytes,
        })
    }
}

// ------------------------------------------------------------------ input

enum Chars {
    /// An ASCII str, read in place: CPython's UTF-8 view of an ASCII string
    /// is the string's own storage, so nothing is copied.
    Ascii(PyBackedStr),
    U8(Vec<u8>),
    U16(Vec<u16>),
    U32(Vec<u32>),
}

/// The characters a string is matched as: Latin-1 bytes, UTF-16 code units
/// or code points, in little-endian bytes of width 1, 2 or 4.
#[pyclass(frozen, module = "pyecma262._native")]
struct Input {
    chars: Chars,
}

#[pymethods]
impl Input {
    #[new]
    fn new(data: &Bound<'_, PyBytes>, width: usize) -> PyResult<Self> {
        let b = data.as_bytes();
        if width == 0 || b.len() % width != 0 {
            return Err(PyValueError::new_err("input length is not a multiple of the width"));
        }
        let chars = match width {
            1 => Chars::U8(b.to_vec()),
            2 => Chars::U16(b.as_chunks::<2>().0.iter().map(|&c| u16::from_le_bytes(c)).collect()),
            4 => {
                let v: Vec<u32> = b.as_chunks::<4>().0.iter().map(|&c| u32::from_le_bytes(c)).collect();
                if v.iter().any(|&c| c > 0x10FFFF) {
                    return Err(PyValueError::new_err("input character out of range"));
                }
                Chars::U32(v)
            }
            _ => return Err(PyValueError::new_err("width must be 1, 2 or 4")),
        };
        Ok(Input { chars })
    }

    /// The characters of an ASCII str, which the Input reads in place
    /// (holding a reference to it) rather than copying.
    #[staticmethod]
    fn ascii(s: &Bound<'_, PyString>) -> PyResult<Self> {
        let chars: usize = s.len()?;
        let text: PyBackedStr = s.extract()?;
        // UTF-8 takes one byte per character exactly when every character
        // is ASCII.
        if text.len() != chars {
            return Err(PyValueError::new_err("Input.ascii takes an ASCII string"));
        }
        Ok(Input {
            chars: Chars::Ascii(text),
        })
    }

    fn __len__(&self) -> usize {
        match &self.chars {
            Chars::Ascii(s) => s.len(),
            Chars::U8(v) => v.len(),
            Chars::U16(v) => v.len(),
            Chars::U32(v) => v.len(),
        }
    }
}

// ------------------------------------------------------------------ the VM

trait Ch: Copy + Send + Sync {
    fn cp(self) -> u32;
    /// The input as bytes, when it is byte input (for memchr).
    fn bytes(_inp: &[Self]) -> Option<&[u8]> {
        None
    }
}
impl Ch for u8 {
    #[inline(always)]
    fn cp(self) -> u32 {
        self as u32
    }
    fn bytes(inp: &[Self]) -> Option<&[u8]> {
        Some(inp)
    }
}
impl Ch for u16 {
    #[inline(always)]
    fn cp(self) -> u32 {
        self as u32
    }
}
impl Ch for u32 {
    #[inline(always)]
    fn cp(self) -> u32 {
        self
    }
}

enum Frame {
    Alt {
        pc: usize,
        pos: i64,
        ul: usize,
    },
    Back {
        next_pc: usize,
        stop: i64,
        cur: i64,
        step: i64,
        ul: usize,
    },
    Lazy {
        star_pc: usize,
        limit: i64,
        cur: i64,
        ul: usize,
    },
    Look {
        look_pc: usize,
        pos: i64,
        ul: usize,
    },
}

impl Frame {
    fn ul(&self) -> usize {
        match *self {
            Frame::Alt { ul, .. } | Frame::Back { ul, .. } | Frame::Lazy { ul, .. } | Frame::Look { ul, .. } => ul,
        }
    }
}

/// The failure memo: states known to have been explored. Keys of choice
/// points outside any loop are a single integer, as in the Python VM.
#[derive(Default)]
struct Memo {
    simple: HashSet<u64>,
    full: HashSet<Vec<i64>>,
}

impl Memo {
    fn len(&self) -> usize {
        self.simple.len() + self.full.len()
    }
    fn clear(&mut self) {
        self.simple.clear();
        self.full.clear();
    }
}

enum Key {
    Simple(u64),
    Full(Vec<i64>),
}

#[inline]
fn memo_key(info: &MemoInfo, regs: &[i64], pc: usize, pos: i64, plen: usize) -> Key {
    if info.is_empty() {
        return Key::Simple(pos as u64 * plen as u64 + pc as u64);
    }
    let mut parts = Vec::with_capacity(2 + 2 * info.len());
    parts.push(pc as i64);
    parts.push(pos);
    for &(counter, lo, bounded, mark) in info {
        let count = regs[counter];
        parts.push(if bounded || count < lo { count } else { lo });
        if mark >= 0 {
            parts.push((regs[mark as usize] == pos) as i64);
        }
    }
    Key::Full(parts)
}

impl Memo {
    fn contains(&self, key: &Key) -> bool {
        match key {
            Key::Simple(k) => self.simple.contains(k),
            Key::Full(k) => self.full.contains(k),
        }
    }
    fn insert(&mut self, key: Key) {
        match key {
            Key::Simple(k) => {
                self.simple.insert(k);
            }
            Key::Full(k) => {
                self.full.insert(k);
            }
        }
    }
    /// Records the state; true if it was seen before.
    fn hit(&mut self, info: &Option<MemoInfo>, regs: &[i64], pc: usize, pos: i64, plen: usize) -> bool {
        let Some(info) = info else { return false };
        let key = memo_key(info, regs, pc, pos, plen);
        if self.contains(&key) {
            return true;
        }
        self.insert(key);
        false
    }
}

#[inline]
fn scan_forward<T: Ch>(m: &Matcher, inp: &[T], mut p: i64, limit: i64) -> i64 {
    while p < limit && m.test(inp[p as usize].cp()) {
        p += 1;
    }
    p
}

#[inline]
fn scan_backward<T: Ch>(m: &Matcher, inp: &[T], mut p: i64, limit: i64) -> i64 {
    while p > limit && m.test(inp[(p - 1) as usize].cp()) {
        p -= 1;
    }
    p
}

#[inline]
fn find_first<T: Ch>(m: &Matcher, inp: &[T], start: i64) -> i64 {
    let s = start as usize;
    match inp[s..].iter().position(|&c| m.test(c.cp())) {
        Some(i) => (s + i) as i64,
        None => inp.len() as i64,
    }
}

/// The first index at or after `start` where a match could begin, by the
/// literal prefix or the first matcher, or the input length if there is
/// none; `start` itself when the program has neither. Costs no steps, as in
/// `_vm.find_start`.
fn find_start<T: Ch>(prog: &Program, inp: &[T], start: i64) -> i64 {
    let n = inp.len();
    let s = start as usize;
    let found = |r: Option<usize>| r.map_or(n as i64, |i| (s + i) as i64);
    if !prog.prefix.is_empty() {
        if let Some(b) = T::bytes(inp) {
            return found(prog.prefix_finder.as_ref().and_then(|f| f.find(&b[s..])));
        }
        let (c0, k) = (prog.prefix[0], prog.prefix.len());
        let mut from = s;
        loop {
            let Some(i) = inp[from..].iter().position(|c| c.cp() == c0) else {
                return n as i64;
            };
            let i = from + i;
            if i + k <= n && inp[i..i + k].iter().zip(&prog.prefix).all(|(a, &b)| a.cp() == b) {
                return i as i64;
            }
            from = i + 1;
        }
    }
    let Some(f) = prog.first else { return start };
    if let (Some(b), Some(fb)) = (T::bytes(inp), &prog.first_bytes) {
        let h = &b[s..];
        return found(match fb[..] {
            [] => None,
            [a] => memchr::memchr(a, h),
            [a, b] => memchr::memchr2(a, b, h),
            [a, b, c] => memchr::memchr3(a, b, c, h),
            _ => unreachable!("few_bytes returns at most three"),
        });
    }
    find_first(&prog.matchers[f], inp, start)
}

#[allow(clippy::too_many_arguments)]
fn star_memo_scan<T: Ch>(
    memo: &mut Memo,
    info: &MemoInfo,
    regs: &[i64],
    pc: usize,
    pos: i64,
    plen: usize,
    m: &Matcher,
    inp: &[T],
    limit: i64,
    lo: i64,
) -> (i64, i64) {
    let mut x = pos;
    while x < limit && m.test(inp[x as usize].cp()) {
        x += 1;
        let key = memo_key(info, regs, pc, x, plen);
        if memo.contains(&key) {
            if lo == 0 {
                return (x, x - 1);
            }
            return (x, scan_forward(m, inp, x, limit.min(x + lo - 1)));
        }
        memo.insert(key);
    }
    (x, x)
}

/// The buffers one match uses, kept across the matches of one call so that
/// each match does not allocate them anew. `execute` clears them first.
#[derive(Default)]
struct Scratch {
    regs: Vec<i64>,
    undo: Vec<(usize, i64)>,
    stack: Vec<Frame>,
    barriers: Vec<usize>,
    memo: Memo,
}

/// Why a match stopped without an answer.
enum Stop {
    /// The step or entry budget ran out.
    Budget,
    /// The program broke an invariant that validation cannot check (a
    /// LOOK_END reached outside its lookaround, say). pyecma262's compiler
    /// never produces such a program.
    Broken(&'static str),
}

/// The outcome of one match: whether it matched (the capture registers are
/// then the first `ncap` of the scratch registers).
type Outcome = Result<bool, Stop>;

struct Limits {
    steps: i64,
    max_entries: i64,
    memo_after: i64,
}

#[allow(clippy::cognitive_complexity)]
fn execute<T: Ch>(
    prog: &Program,
    inp: &[T],
    mut start: i64,
    sticky: bool,
    lim: &mut Limits,
    sc: &mut Scratch,
) -> Outcome {
    let ops = &prog.ops;
    let plen = ops.len();
    let n = inp.len() as i64;
    let memo_allowed = !prog.has_backrefs;
    let max_entries = lim.max_entries;
    let memo_after = lim.memo_after;
    let mut used: i64 = 0;
    let mut memo_on = memo_allowed && used >= memo_after;

    let Scratch {
        regs,
        undo,
        stack,
        barriers,
        memo,
    } = sc;
    regs.clear();
    regs.resize(prog.nregs, -1);
    undo.clear();
    stack.clear();
    barriers.clear();
    if memo.len() > 0 {
        memo.clear();
    }

    let last_start = n - prog.min_length;
    if start > last_start {
        return Ok(false);
    }
    let seek = !prog.prefix.is_empty() || prog.first.is_some();
    if seek && !sticky {
        start = find_start(prog, inp, start);
        if start > last_start {
            return Ok(false);
        }
    }
    let mut pc: usize = 0;
    let mut pos: i64 = start;
    let mut tick: i64 = TICK;

    macro_rules! entries {
        () => {
            (stack.len() + 2 * undo.len()) as i64
        };
    }
    macro_rules! charge_and_check {
        () => {{
            lim.steps -= used + (TICK - tick);
            if lim.steps < 0 {
                return Err(Stop::Budget);
            }
        }};
    }

    'run: loop {
        if tick <= 0 {
            used += TICK - tick;
            tick = TICK;
            if used > lim.steps {
                lim.steps = -1;
                return Err(Stop::Budget);
            }
            if entries!() + memo.len() as i64 > max_entries {
                if memo_on {
                    memo_on = false;
                    memo.clear();
                }
                if entries!() > max_entries {
                    lim.steps = -1;
                    return Err(Stop::Budget);
                }
            }
            if memo_allowed && !memo_on && used >= memo_after {
                memo_on = true;
            }
        }
        tick -= 1;

        // Each arm either continues the loop (success) or falls out to the
        // failure handling below.
        match &ops[pc] {
            Op::Char(c) => {
                if pos < n && inp[pos as usize].cp() == *c {
                    pos += 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Set(m) => {
                if pos < n && prog.matchers[*m].test(inp[pos as usize].cp()) {
                    pos += 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Split(a, b) => {
                if !(memo_on && memo.hit(&prog.memo_info[pc], regs, pc, pos, plen)) {
                    stack.push(Frame::Alt {
                        pc: *b,
                        pos,
                        ul: undo.len(),
                    });
                    pc = *a;
                    continue 'run;
                }
            }
            Op::Jmp(a) => {
                pc = *a;
                continue 'run;
            }
            Op::Save(s) => {
                undo.push((*s, regs[*s]));
                regs[*s] = pos;
                pc += 1;
                continue 'run;
            }
            Op::Star {
                m,
                lo,
                hi,
                greedy,
                backward,
            } => {
                if !(memo_on && memo.hit(&prog.memo_info[pc], regs, pc, pos, plen)) {
                    let (lo, hi) = (*lo, *hi);
                    let mt = &prog.matchers[*m];
                    if !*backward {
                        if *greedy {
                            let limit = if hi < 0 { n } else { n.min(pos + hi) };
                            let p;
                            match (&prog.memo_info[pc], memo_on && hi < 0) {
                                (Some(info), true) => {
                                    let (scanned, top) =
                                        star_memo_scan(memo, info, regs, pc, pos, plen, mt, inp, limit, lo);
                                    tick -= scanned - pos;
                                    p = top;
                                }
                                _ => {
                                    p = scan_forward(mt, inp, pos, limit);
                                    tick -= p - pos;
                                }
                            }
                            let stop = pos + lo;
                            if p >= stop {
                                if p > stop {
                                    stack.push(Frame::Back {
                                        next_pc: pc + 1,
                                        stop,
                                        cur: p,
                                        step: -1,
                                        ul: undo.len(),
                                    });
                                }
                                pos = p;
                                pc += 1;
                                continue 'run;
                            }
                        } else {
                            let p = scan_forward(mt, inp, pos, n.min(pos + lo));
                            tick -= p - pos;
                            if p - pos == lo {
                                let limit = if hi < 0 { n } else { n.min(pos + hi) };
                                if p < limit {
                                    stack.push(Frame::Lazy {
                                        star_pc: pc,
                                        limit,
                                        cur: p,
                                        ul: undo.len(),
                                    });
                                }
                                pos = p;
                                pc += 1;
                                continue 'run;
                            }
                        }
                    } else if *greedy {
                        let limit = if hi < 0 { 0 } else { 0.max(pos - hi) };
                        let p = scan_backward(mt, inp, pos, limit);
                        tick -= pos - p;
                        let stop = pos - lo;
                        if p <= stop {
                            if p < stop {
                                stack.push(Frame::Back {
                                    next_pc: pc + 1,
                                    stop,
                                    cur: p,
                                    step: 1,
                                    ul: undo.len(),
                                });
                            }
                            pos = p;
                            pc += 1;
                            continue 'run;
                        }
                    } else {
                        let p = scan_backward(mt, inp, pos, 0.max(pos - lo));
                        tick -= pos - p;
                        if pos - p == lo {
                            let limit = if hi < 0 { 0 } else { 0.max(pos - hi) };
                            if p > limit {
                                stack.push(Frame::Lazy {
                                    star_pc: pc,
                                    limit,
                                    cur: p,
                                    ul: undo.len(),
                                });
                            }
                            pos = p;
                            pc += 1;
                            continue 'run;
                        }
                    }
                }
            }
            Op::Any => {
                if pos < n {
                    pos += 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Match => {
                charge_and_check!();
                regs[0] = start;
                regs[1] = pos;
                return Ok(true);
            }
            Op::LoopInit(r) => {
                undo.push((*r, regs[*r]));
                regs[*r] = 0;
                pc += 1;
                continue 'run;
            }
            Op::Loop {
                r,
                lo,
                hi,
                greedy,
                exit,
            } => {
                if !(memo_on && memo.hit(&prog.memo_info[pc], regs, pc, pos, plen)) {
                    let count = regs[*r];
                    if count == *hi {
                        pc = *exit;
                    } else if count < *lo {
                        pc += 1;
                    } else if *greedy {
                        stack.push(Frame::Alt {
                            pc: *exit,
                            pos,
                            ul: undo.len(),
                        });
                        pc += 1;
                    } else {
                        stack.push(Frame::Alt {
                            pc: pc + 1,
                            pos,
                            ul: undo.len(),
                        });
                        pc = *exit;
                    }
                    continue 'run;
                }
            }
            Op::LoopIter { mark, s0, s1 } => {
                undo.push((*mark, regs[*mark]));
                regs[*mark] = pos;
                let mut s = *s0;
                while s <= *s1 {
                    let si = s as usize;
                    if regs[si] != -1 {
                        undo.push((si, regs[si]));
                        regs[si] = -1;
                    }
                    s += 1;
                }
                pc += 1;
                continue 'run;
            }
            Op::LoopEnd { r, mark, lo, head } => {
                let count = regs[*r];
                if count < *lo || pos != regs[*mark] {
                    undo.push((*r, count));
                    regs[*r] = count + 1;
                    pc = *head;
                    continue 'run;
                }
            }
            Op::Reset(s0, s1) => {
                let mut s = *s0;
                while s <= *s1 {
                    let si = s as usize;
                    if regs[si] != -1 {
                        undo.push((si, regs[si]));
                        regs[si] = -1;
                    }
                    s += 1;
                }
                pc += 1;
                continue 'run;
            }
            Op::CharB(c) => {
                if pos > 0 && inp[(pos - 1) as usize].cp() == *c {
                    pos -= 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::SetB(m) => {
                if pos > 0 && prog.matchers[*m].test(inp[(pos - 1) as usize].cp()) {
                    pos -= 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::AnyB => {
                if pos > 0 {
                    pos -= 1;
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Bol => {
                if pos == 0 {
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Eol => {
                if pos == n {
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Mbol => {
                if pos == 0 || is_line_terminator(inp[(pos - 1) as usize].cp()) {
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Meol => {
                if pos == n || is_line_terminator(inp[pos as usize].cp()) {
                    pc += 1;
                    continue 'run;
                }
            }
            Op::WordB(m, want_boundary) => {
                let word = &prog.matchers[*m];
                let before = pos > 0 && word.test(inp[(pos - 1) as usize].cp());
                let after = pos < n && word.test(inp[pos as usize].cp());
                if (before != after) == *want_boundary {
                    pc += 1;
                    continue 'run;
                }
            }
            Op::Look { .. } => {
                barriers.push(stack.len());
                stack.push(Frame::Look {
                    look_pc: pc,
                    pos,
                    ul: undo.len(),
                });
                pc += 1;
                continue 'run;
            }
            Op::LookEnd => {
                let Some(b) = barriers.pop() else {
                    return Err(Stop::Broken("LOOK_END outside a lookaround"));
                };
                let (look_pc, look_pos) = match stack.get(b) {
                    Some(Frame::Look { look_pc, pos, .. }) => (*look_pc, *pos),
                    _ => return Err(Stop::Broken("lookaround barrier lost")),
                };
                stack.truncate(b);
                let negated = matches!(ops[look_pc], Op::Look { negated: true, .. });
                if !negated {
                    pos = look_pos;
                    pc += 1;
                    continue 'run;
                }
                // A negative lookaround whose body matched: fail.
            }
            Op::Backref {
                groups,
                table,
                backward,
            } => {
                let mut s: i64 = -1;
                let mut e: i64 = -1;
                for &g in groups {
                    if regs[2 * g] >= 0 && regs[2 * g + 1] >= 0 {
                        s = regs[2 * g];
                        e = regs[2 * g + 1];
                        break;
                    }
                }
                if s < 0 {
                    pc += 1;
                    continue 'run;
                }
                let length = e - s;
                if length < 0 {
                    return Err(Stop::Broken("capture ends before it starts"));
                }
                tick -= length;
                let (from, ok_bound) = if *backward {
                    (pos - length, pos - length >= 0)
                } else {
                    (pos, pos + length <= n)
                };
                if ok_bound {
                    let (a, b, l) = (s as usize, from as usize, length as usize);
                    let ok = match table {
                        None => (0..l).all(|i| inp[a + i].cp() == inp[b + i].cp()),
                        Some(t) => {
                            let t = &prog.tables[*t];
                            (0..l).all(|i| {
                                let x = inp[a + i].cp();
                                let y = inp[b + i].cp();
                                x == y || t.get(&x).copied().unwrap_or(x) == t.get(&y).copied().unwrap_or(y)
                            })
                        }
                    };
                    if ok {
                        pos = if *backward { pos - length } else { pos + length };
                        pc += 1;
                        continue 'run;
                    }
                }
            }
            Op::Strings {
                trie,
                m,
                has_empty,
                fold,
                backward,
            } => {
                let trie = &prog.tries[*trie];
                let fold = fold.map(|f| &prog.tables[f]);
                let mt = &prog.matchers[*m];
                let mut ends: Vec<i64> = Vec::new();
                let mut node = 0usize;
                let mut p = pos;
                if !*backward {
                    while p < n {
                        let mut c = inp[p as usize].cp();
                        if let Some(f) = fold {
                            c = f.get(&c).copied().unwrap_or(c);
                        }
                        match trie.nodes[node].children.get(&c) {
                            None => break,
                            Some(&next) => node = next,
                        }
                        p += 1;
                        if trie.nodes[node].end {
                            ends.push(p);
                        }
                    }
                    ends.reverse();
                    if pos < n && mt.test(inp[pos as usize].cp()) {
                        ends.push(pos + 1);
                    }
                } else {
                    while p > 0 {
                        let mut c = inp[(p - 1) as usize].cp();
                        if let Some(f) = fold {
                            c = f.get(&c).copied().unwrap_or(c);
                        }
                        match trie.nodes[node].children.get(&c) {
                            None => break,
                            Some(&next) => node = next,
                        }
                        p -= 1;
                        if trie.nodes[node].end {
                            ends.push(p);
                        }
                    }
                    ends.reverse();
                    if pos > 0 && mt.test(inp[(pos - 1) as usize].cp()) {
                        ends.push(pos - 1);
                    }
                }
                tick -= ends.len() as i64;
                if *has_empty {
                    ends.push(pos);
                }
                if !ends.is_empty() {
                    let ul = undo.len();
                    for i in (1..ends.len()).rev() {
                        stack.push(Frame::Alt {
                            pc: pc + 1,
                            pos: ends[i],
                            ul,
                        });
                    }
                    pos = ends[0];
                    pc += 1;
                    continue 'run;
                }
            }
        }

        // ---- failure: resume the most recent alternative
        loop {
            if let Some(frame) = stack.pop() {
                let ul = frame.ul();
                while undo.len() > ul {
                    let (s, v) = undo.pop().expect("undo log shorter than recorded");
                    regs[s] = v;
                }
                match frame {
                    Frame::Alt { pc: k, pos: p, .. } => {
                        pc = k;
                        pos = p;
                        continue 'run;
                    }
                    Frame::Back {
                        next_pc,
                        stop,
                        mut cur,
                        step,
                        ul,
                    } => {
                        cur += step;
                        if cur != stop {
                            stack.push(Frame::Back {
                                next_pc,
                                stop,
                                cur,
                                step,
                                ul,
                            });
                        }
                        pc = next_pc;
                        pos = cur;
                        continue 'run;
                    }
                    Frame::Lazy {
                        star_pc,
                        limit,
                        mut cur,
                        ul,
                    } => {
                        let (m, backward) = match &ops[star_pc] {
                            Op::Star { m, backward, .. } => (*m, *backward),
                            _ => unreachable!("lazy frame of a non-STAR instruction"),
                        };
                        let mt = &prog.matchers[m];
                        tick -= 1;
                        if backward {
                            if cur > limit && mt.test(inp[(cur - 1) as usize].cp()) {
                                cur -= 1;
                                if cur > limit {
                                    stack.push(Frame::Lazy {
                                        star_pc,
                                        limit,
                                        cur,
                                        ul,
                                    });
                                }
                                pc = star_pc + 1;
                                pos = cur;
                                continue 'run;
                            }
                        } else if cur < limit && mt.test(inp[cur as usize].cp()) {
                            cur += 1;
                            if cur < limit {
                                stack.push(Frame::Lazy {
                                    star_pc,
                                    limit,
                                    cur,
                                    ul,
                                });
                            }
                            pc = star_pc + 1;
                            pos = cur;
                            continue 'run;
                        }
                        continue;
                    }
                    Frame::Look { look_pc, pos: p, .. } => {
                        // A lookaround body failed.
                        barriers.pop();
                        if let Op::Look { negated: true, end } = ops[look_pc] {
                            pos = p;
                            pc = end;
                            continue 'run;
                        }
                        continue;
                    }
                }
            }
            // No alternatives left: try the next start position.
            for &(s, v) in undo.iter().rev() {
                regs[s] = v;
            }
            undo.clear();
            if sticky || start >= last_start {
                charge_and_check!();
                return Ok(false);
            }
            start += 1;
            if seek {
                start = find_start(prog, inp, start);
                if start > last_start {
                    charge_and_check!();
                    return Ok(false);
                }
            }
            pc = 0;
            pos = start;
            continue 'run;
        }
    }
}

// ------------------------------------------------------------------ entry points

/// A matcher over one input, monomorphized for its character width.
enum Exec<'a> {
    U8(&'a [u8]),
    U16(&'a [u16]),
    U32(&'a [u32]),
}

fn dispatch<R>(input: &Input, f: impl FnOnce(Exec<'_>) -> R) -> R {
    match &input.chars {
        Chars::Ascii(s) => f(Exec::U8(s.as_bytes())),
        Chars::U8(v) => f(Exec::U8(v)),
        Chars::U16(v) => f(Exec::U16(v)),
        Chars::U32(v) => f(Exec::U32(v)),
    }
}

macro_rules! on_chars {
    ($exec:expr, $inp:ident => $body:expr) => {
        match $exec {
            Exec::U8($inp) => $body,
            Exec::U16($inp) => $body,
            Exec::U32($inp) => $body,
        }
    };
}

fn broken(what: &str) -> PyErr {
    PyRuntimeError::new_err(format!("pyecma262 internal error: malformed native program ({what})"))
}

fn run_detached<R: Send>(py: Python<'_>, n: usize, f: impl FnOnce() -> R + Send) -> R {
    if n >= DETACH_AT {
        py.detach(f)
    } else {
        f()
    }
}

/// The matches of a global search from `start` (as String.prototype.match
/// and replace with `g` find them), at most `max` of them: their registers
/// one after another, and why the search stopped early, if it did.
fn search_all<T: Ch>(
    prog: &Program,
    inp: &[T],
    start: i64,
    sticky: bool,
    lim: &mut Limits,
    max: usize,
) -> (Vec<i64>, Option<Stop>) {
    let n = inp.len() as i64;
    let mut out = Vec::new();
    let mut last = start;
    let mut found = 0;
    let mut sc = Scratch::default();
    while found < max && last <= n {
        match execute(prog, inp, last, sticky, lim, &mut sc) {
            Err(stop) => return (out, Some(stop)),
            Ok(false) => break,
            Ok(true) => {
                let regs = &sc.regs[..prog.ncap];
                last = if regs[0] == regs[1] { regs[1] + 1 } else { regs[1] };
                out.extend_from_slice(regs);
                found += 1;
            }
        }
    }
    (out, None)
}

/// The matching half of RegExp.prototype[Symbol.split] over a non-empty
/// input: the position and registers of every match that splits, stopping
/// once `limit` pieces are certain.
fn split_points<T: Ch>(prog: &Program, inp: &[T], limit: i64, lim: &mut Limits) -> Result<(Vec<i64>, Vec<i64>), Stop> {
    let size = inp.len() as i64;
    let per_match = (prog.ncap / 2) as i64;
    let mut qs = Vec::new();
    let mut regs_out = Vec::new();
    let (mut p, mut q) = (0i64, 0i64);
    let mut pieces = 0i64;
    let mut sc = Scratch::default();
    while q < size {
        if !execute(prog, inp, q, true, lim, &mut sc)? {
            q += 1;
            continue;
        }
        let regs = &sc.regs[..prog.ncap];
        let e = regs[1].min(size);
        if e == p {
            q += 1;
            continue;
        }
        qs.push(q);
        regs_out.extend_from_slice(regs);
        pieces += per_match;
        if pieces >= limit {
            break;
        }
        p = e;
        q = p;
    }
    Ok((qs, regs_out))
}

/// Steps left for Python: the count, or -1 when the budget ran out.
fn left(lim: &Limits, stop: Option<Stop>) -> PyResult<i64> {
    match stop {
        None => Ok(lim.steps),
        Some(Stop::Budget) => Ok(-1),
        Some(Stop::Broken(what)) => Err(broken(what)),
    }
}

/// A Python string of code points (lone surrogates included).
fn code_points_to_str<'py>(py: Python<'py>, cps: &[u32]) -> PyResult<Bound<'py, PyString>> {
    if let Some(s) = cps.iter().map(|&c| char::from_u32(c)).collect::<Option<String>>() {
        return Ok(PyString::new(py, &s));
    }
    let bytes: Vec<u8> = cps.iter().flat_map(|c| c.to_le_bytes()).collect();
    PyString::from_encoded_object(&PyBytes::new(py, &bytes), Some(c"utf-32-le"), Some(c"surrogatepass"))
}

/// A Python string of input characters, which must be the string's own
/// characters (input built from a string whose index spaces coincide).
fn chars_to_str<'py, T: Ch>(py: Python<'py>, chars: &[T]) -> PyResult<Bound<'py, PyString>> {
    if let Some(b) = T::bytes(chars) {
        if b.is_ascii() {
            if let Ok(s) = std::str::from_utf8(b) {
                return Ok(PyString::new(py, s));
            }
        }
    }
    let cps: Vec<u32> = chars.iter().map(|c| c.cp()).collect();
    code_points_to_str(py, &cps)
}

/// `inp[a..b]`, or the internal error a malformed program's registers
/// (a capture that ends before it starts, say) call for.
fn slice<T: Ch>(inp: &[T], a: i64, b: i64) -> PyResult<&[T]> {
    match (usize::try_from(a), usize::try_from(b)) {
        (Ok(a), Ok(b)) if a <= b && b <= inp.len() => Ok(&inp[a..b]),
        _ => Err(broken("registers out of order")),
    }
}

/// One match from `start`: `(registers or None, steps left)`.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn exec(
    py: Python<'_>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    start: i64,
    sticky: bool,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Option<Vec<i64>>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    let n = input.__len__();
    run_detached(py, n, || {
        let mut lim = Limits {
            steps,
            max_entries,
            memo_after,
        };
        if start > n as i64 {
            return Ok((None, lim.steps));
        }
        let out = dispatch(input, |e| {
            on_chars!(e, inp => {
                let mut sc = Scratch::default();
                execute(prog, inp, start, sticky, &mut lim, &mut sc).map(|m| m.then(|| sc.regs[..prog.ncap].to_vec()))
            })
        });
        match out {
            Ok(r) => Ok((r, lim.steps)),
            Err(stop) => Ok((None, left(&lim, Some(stop))?)),
        }
    })
}

/// `exec` on an ASCII Python string, matched in place: CPython keeps an ASCII
/// string's characters as bytes, which PyO3 lends without copying. For short
/// strings only (below the size at which matching releases the GIL), so the
/// borrow lasts no longer than the call. A string that is not ASCII is a
/// ValueError; pyecma262 checks before calling.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn exec_ascii(
    prog: &Bound<'_, Program>,
    s: &Bound<'_, PyString>,
    start: i64,
    sticky: bool,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Option<Vec<i64>>, i64)> {
    let prog = prog.get();
    let text = s.to_str()?;
    let inp = text.as_bytes();
    if !inp.is_ascii() || inp.len() >= DETACH_AT {
        return Err(PyValueError::new_err("exec_ascii takes a short ASCII string"));
    }
    let mut lim = Limits {
        steps,
        max_entries,
        memo_after,
    };
    if start > inp.len() as i64 {
        return Ok((None, lim.steps));
    }
    let mut sc = Scratch::default();
    match execute(prog, inp, start, sticky, &mut lim, &mut sc) {
        Ok(m) => Ok((m.then(|| sc.regs[..prog.ncap].to_vec()), lim.steps)),
        Err(stop) => Ok((None, left(&lim, Some(stop))?)),
    }
}

/// Up to `max_matches` matches of a global search from `start`: `(flat registers,
/// steps left)`. When the budget runs out the matches found before it are
/// still returned, with -1 steps left.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn exec_all(
    py: Python<'_>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    start: i64,
    sticky: bool,
    max_matches: usize,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Vec<i64>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    run_detached(py, input.__len__(), || {
        let mut lim = Limits {
            steps,
            max_entries,
            memo_after,
        };
        let (flat, stop) = dispatch(
            input,
            |e| on_chars!(e, inp => search_all(prog, inp, start, sticky, &mut lim, max_matches)),
        );
        Ok((flat, left(&lim, stop)?))
    })
}

/// String.prototype.match with `g`: the matched strings (None when the
/// budget ran out) and the steps left. The input must be one whose
/// characters are the string's own.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn match_strs<'py>(
    py: Python<'py>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    sticky: bool,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Option<Bound<'py, PyList>>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    let mut lim = Limits {
        steps,
        max_entries,
        memo_after,
    };
    let (flat, stop) = run_detached(py, input.__len__(), || {
        dispatch(
            input,
            |e| on_chars!(e, inp => search_all(prog, inp, 0, sticky, &mut lim, usize::MAX)),
        )
    });
    let steps_left = left(&lim, stop)?;
    if steps_left < 0 {
        return Ok((None, -1));
    }
    let k = prog.ncap;
    let list = dispatch(input, |e| {
        on_chars!(e, inp => {
            let strs = flat.chunks_exact(k).map(|r| chars_to_str(py, slice(inp, r[0], r[1])?));
            strs.collect::<PyResult<Vec<_>>>()
        })
    })?;
    Ok((Some(PyList::new(py, list)?), steps_left))
}

/// One part of a replacement template (see `_regexp._parse_template`).
enum Part {
    Text(Vec<u32>),
    Group(usize),
    Named(Vec<usize>),
    Prefix,
    Suffix,
}

fn parts(tokens: Vec<(i64, Vec<u32>)>, ngroups: usize) -> PyResult<Vec<Part>> {
    let group = |g: i64| match usize::try_from(g) {
        Ok(g) if g <= ngroups => Ok(g),
        _ => Err(PyValueError::new_err("template group out of range")),
    };
    tokens
        .into_iter()
        .map(|(code, data)| match code {
            -1 => Ok(Part::Prefix),
            -2 => Ok(Part::Suffix),
            -3 => Ok(Part::Text(data)),
            -4 => Ok(Part::Named(
                data.into_iter().map(|g| group(g.into())).collect::<PyResult<_>>()?,
            )),
            g => Ok(Part::Group(group(g)?)),
        })
        .collect()
}

/// RegExp.prototype[Symbol.replace] with `g` and a template: the new string
/// (None when nothing matched or the budget ran out) and the steps left. The
/// input must be one whose characters are the string's own.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn replace_strs<'py>(
    py: Python<'py>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    tokens: Vec<(i64, Vec<u32>)>,
    sticky: bool,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Option<Bound<'py, PyString>>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    let parts = parts(tokens, prog.ncap / 2 - 1)?;
    let mut lim = Limits {
        steps,
        max_entries,
        memo_after,
    };
    let (flat, stop) = run_detached(py, input.__len__(), || {
        dispatch(
            input,
            |e| on_chars!(e, inp => search_all(prog, inp, 0, sticky, &mut lim, usize::MAX)),
        )
    });
    let steps_left = left(&lim, stop)?;
    if steps_left < 0 || flat.is_empty() {
        return Ok((None, steps_left));
    }
    let k = prog.ncap;
    let out = dispatch(input, |e| {
        on_chars!(e, inp => {
            let n = inp.len() as i64;
            let mut out: Vec<u32> = Vec::with_capacity(inp.len());
            let push = |a: i64, b: i64, out: &mut Vec<u32>| -> PyResult<()> {
                out.extend(slice(inp, a, b)?.iter().map(|c| c.cp()));
                Ok(())
            };
            let mut nxt = 0;
            for r in flat.chunks_exact(k) {
                push(nxt, r[0], &mut out)?;
                for part in &parts {
                    match part {
                        Part::Text(t) => out.extend_from_slice(t),
                        Part::Group(g) => {
                            if r[2 * g] >= 0 {
                                push(r[2 * g], r[2 * g + 1], &mut out)?;
                            }
                        }
                        Part::Named(gs) => {
                            if let Some(&g) = gs.iter().rev().find(|&&g| r[2 * g] >= 0) {
                                push(r[2 * g], r[2 * g + 1], &mut out)?;
                            }
                        }
                        Part::Prefix => push(0, r[0], &mut out)?,
                        Part::Suffix => push(r[1], n, &mut out)?,
                    }
                }
                nxt = r[1];
            }
            push(nxt, n, &mut out)?;
            Ok::<_, PyErr>(out)
        })
    })?;
    Ok((Some(code_points_to_str(py, &out)?), steps_left))
}

/// The matching half of RegExp.prototype[Symbol.split] over a non-empty
/// input: `(positions, flat registers, steps left)` (see `split_points`).
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn split(
    py: Python<'_>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    limit: i64,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Vec<i64>, Vec<i64>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    run_detached(py, input.__len__(), || {
        let mut lim = Limits {
            steps,
            max_entries,
            memo_after,
        };
        match dispatch(input, |e| on_chars!(e, inp => split_points(prog, inp, limit, &mut lim))) {
            Ok((qs, flat)) => Ok((qs, flat, lim.steps)),
            Err(stop) => Ok((Vec::new(), Vec::new(), left(&lim, Some(stop))?)),
        }
    })
}

/// RegExp.prototype[Symbol.split] over a non-empty input, whole: the pieces
/// (None for captures that did not participate; the list is None when the
/// budget ran out) and the steps left. The input must be one whose
/// characters are the string's own.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn split_strs<'py>(
    py: Python<'py>,
    prog: &Bound<'_, Program>,
    subject: &Bound<'_, Input>,
    limit: i64,
    steps: i64,
    max_entries: i64,
    memo_after: i64,
) -> PyResult<(Option<Bound<'py, PyList>>, i64)> {
    let prog = prog.get();
    let input = subject.get();
    let mut lim = Limits {
        steps,
        max_entries,
        memo_after,
    };
    let found = run_detached(py, input.__len__(), || {
        dispatch(input, |e| on_chars!(e, inp => split_points(prog, inp, limit, &mut lim)))
    });
    let (qs, flat) = match found {
        Ok(x) => x,
        Err(stop) => return Ok((None, left(&lim, Some(stop))?)),
    };
    let k = prog.ncap;
    let limit = usize::try_from(limit).unwrap_or(usize::MAX);
    let pieces = dispatch(input, |e| {
        on_chars!(e, inp => {
            let size = inp.len() as i64;
            let mut out: Vec<Option<Bound<'py, PyString>>> = Vec::new();
            let mut p = 0;
            for (q, r) in qs.iter().zip(flat.chunks_exact(k)) {
                out.push(Some(chars_to_str(py, slice(inp, p, *q)?)?));
                p = r[1].min(size);
                for g in 1..k / 2 {
                    let s = r[2 * g];
                    out.push(if s < 0 { None } else { Some(chars_to_str(py, slice(inp, s, r[2 * g + 1])?)?) });
                }
                if out.len() >= limit {
                    break;
                }
            }
            if out.len() < limit {
                out.push(Some(chars_to_str(py, slice(inp, p, size)?)?));
            }
            out.truncate(limit);
            Ok::<_, PyErr>(out)
        })
    })?;
    Ok((Some(PyList::new(py, pieces)?), lim.steps))
}

#[pymodule(gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Program>()?;
    m.add_class::<Input>()?;
    m.add_function(wrap_pyfunction!(exec, m)?)?;
    m.add_function(wrap_pyfunction!(exec_ascii, m)?)?;
    m.add_function(wrap_pyfunction!(exec_all, m)?)?;
    m.add_function(wrap_pyfunction!(split, m)?)?;
    m.add_function(wrap_pyfunction!(match_strs, m)?)?;
    m.add_function(wrap_pyfunction!(replace_strs, m)?)?;
    m.add_function(wrap_pyfunction!(split_strs, m)?)?;
    Ok(())
}
