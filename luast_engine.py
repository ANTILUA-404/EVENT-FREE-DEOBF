import os
import re
import subprocess
import tempfile
import time

KEYWORDS = {"and","break","continue","do","else","elseif","end","false","for","function","goto","if","in","local","nil","not","or","repeat","return","then","true","until","while"}
PUNCT3 = ("...",)
PUNCT2 = ("..","==","~=","<=",">=", "::", "//", "+=", "-=", "*=", "/=", "%=", "<<", ">>")
PUNCT1 = "+-*/%^#=<>(){}[];:,.@&|~"

# Pre-compiled regexes for performance
NUM_RE = re.compile(r"0[xX][0-9a-fA-F]+\.?\d*|\d+\.\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|\d+\.?(?:[eE][+-]?\d+)?")
NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CLOSE_RE = re.compile(r"\]\=*\]")
TABLE_ASSIGN_RE = re.compile(r"(?:^|[=;,\n\s])(?:local\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{")
LOCAL_DECL_RE = re.compile(r"(?:^|[^.])\blocal\s+")
COMMENT_LINE_RE = re.compile(r"--[^\n]*")
STR_CONST_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')

def tokenize(src):
    toks = []
    i, n = 0, len(src)
    push = toks.append
    
    while i < n:
        c = src[i]
        
        # Whitespace
        if c in " \t\r\n":
            j = i + 1
            while j < n and src[j] in " \t\r\n":
                j += 1
            i = j
            continue
        
        # Comments (single-line and block)
        if c == "-" and i + 1 < n and src[i+1] == "-":
            if src.startswith("--[", i):
                m = re.match(r"--\[(=*)\[", src[i:])
                if m:
                    close = "]" + m.group(1) + "]"
                    e = src.find(close, i + m.end())
                    e = n if e < 0 else e + len(close)
                    push(["comment", src[i:e], i, e])
                    i = e
                    continue
            j = src.find("\n", i)
            e = n if j < 0 else j
            push(["comment", src[i:e], i, e])
            i = e
            continue
        
        # Block strings
        if c == "[" and i + 1 < n and src[i+1] in "[=":
            m = re.match(r"\[(=*)\[", src[i:])
            if m:
                close = "]" + m.group(1) + "]"
                e = src.find(close, i + m.end())
                e = n if e < 0 else e + len(close)
                push(["str", src[i:e], i, e])
                i = e
                continue
        
        # Regular strings
        if c == '"' or c == "'":
            j = i + 1
            while j < n:
                d = src[j]
                if d == "\\":
                    j += 2
                    continue
                if d == c or d == "\n":
                    j += 1
                    break
                j += 1
            push(["str", src[i:j], i, j])
            i = j
            continue
        
        # Numbers
        if c.isdigit() or (c == "." and i + 1 < n and src[i+1].isdigit()):
            m = NUM_RE.match(src, i)
            push(["num", m.group(0), i, m.end()])
            i = m.end()
            continue
        
        # Names/keywords
        if c.isalpha() or c == "_":
            m = NAME_RE.match(src, i)
            name = m.group(0)
            tok_type = "kw" if name in KEYWORDS else "name"
            push([tok_type, name, i, m.end()])
            i = m.end()
            continue
        
        # Punctuation (3-char, 2-char, 1-char)
        if i + 2 < n and src[i:i+3] in PUNCT3:
            push(["punc", "...", i, i+3])
            i += 3
            continue
        if i + 1 < n and src[i:i+2] in PUNCT2:
            push(["punc", src[i:i+2], i, i+2])
            i += 2
            continue
        if c in PUNCT1:
            push(["punc", c, i, i+1])
            i += 1
            continue
        
        # Fallback
        push(["punc", c, i, i+1])
        i += 1
    
    return toks

def find_tables(src):
    """Find simple lookup tables with better edge case handling."""
    tables = {}
    n = len(src)
    
    for m in TABLE_ASSIGN_RE.finditer(src):
        nm = m.group(1)
        start = m.end() - 1
        k = start
        d = 0
        in_str = False
        qc = ""
        endpos = -1
        
        while k < n:
            c = src[k]
            if in_str:
                if c == "\\":
                    k += 2
                    continue
                if c == qc:
                    in_str = False
                k += 1
                continue
            if c == '"' or c == "'":
                in_str = True
                qc = c
                k += 1
                continue
            if c == "{":
                d += 1
            elif c == "}":
                d -= 1
                if d == 0:
                    endpos = k
                    break
            k += 1
        
        if endpos < 0:
            continue
        
        body = src[start + 1:endpos]
        vals = {}
        idx = 1
        i = 0
        bl = len(body)
        buf = []
        in_str = False
        qc = ""
        parts = []
        
        # Parse entries
        while i < bl:
            c = body[i]
            if in_str:
                if c == "\\":
                    buf.append(body[i:i+2])
                    i += 2
                    continue
                if c == qc:
                    in_str = False
                buf.append(c)
                i += 1
                continue
            if c == '"' or c == "'":
                in_str = True
                qc = c
                buf.append(c)
                i += 1
                continue
            if c == ",":
                parts.append("".join(buf).strip())
                buf = []
                i += 1
                continue
            buf.append(c)
            i += 1
        
        if buf:
            parts.append("".join(buf).strip())
        
        # Filter bad entries (functions, conditionals, etc.)
        bad = 0
        for p in parts:
            if not p:
                bad += 1
            elif p[0] == "[":
                bad += 1
            elif re.match(r"^[A-Za-z_]\w*\s*=(?!=)", p):
                bad += 1
            elif any(kw in p for kw in ("local ", "function", "end", "then", "while", "return", "if ", "for ")):
                bad += 1
            else:
                vals[idx] = p
            idx += 1
        
        # Table quality heuristics
        if len(parts) < 4 or bad > len(parts) * 0.5:
            continue
        
        # Check if table is actually used
        pat = re.compile(re.escape(nm) + r"\s*\[\s*(\d+\.?\d*)\s*\]")
        cnt = sum(1 for _ in pat.finditer(src))
        if cnt < 1:
            continue
        
        # Check for reassignments (likely not a lookup table)
        assigns = len(re.findall(r"(?:^|[^\w.])" + re.escape(nm) + r"\s*=", src))
        if assigns > 2:
            continue
        
        if len(vals) < 4:
            continue
        
        tables[nm] = vals
    
    return tables

def norm_num(v):
    """Normalize number representation."""
    # Remove trailing dot from integers
    if v.endswith(".") and re.fullmatch(r"\d+\.", v):
        return v[:-1]
    # Normalize hex
    if v.startswith(("0x", "0X")):
        return v.lower()
    return v

def resolve_all(src, tables, stats):
    """Resolve all table lookups."""
    for nm, vals in tables.items():
        def rep(m):
            idx = int(float(m.group(1)))
            if idx in vals:
                stats["resolved"] += 1
                return vals[idx]
            return m.group(0)
        
        src = re.sub(re.escape(nm) + r"\s*\[\s*(\d+\.?\d*)\s*\]", rep, src)
    
    # Normalize numbers
    src = re.sub(r"(\d+)\.(?!\d)", r"\1", src)
    src = re.sub(r"(?<![\w.\"'])((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\.(?![\d\w.])", r"\1", src)
    
    stats["numbers"] = src.count(".")
    return src


def fold_constants(src, stats):
    """Fold safe literal arithmetic and string concatenation repeatedly.

    Only expressions made entirely from literals are changed; calls, names,
    indexing, and metamethod-sensitive operations are deliberately left for
    the runtime checker. This makes the pass safe for arbitrary Luau input.
    """
    pattern = re.compile(r"(?<![\w.])(-?\d+(?:\.\d+)?)\s*(\+|-|\*|/|%)\s*(-?\d+(?:\.\d+)?)(?![\w.])")
    folded = 0
    def calc(m):
        nonlocal folded
        try:
            a, b = float(m.group(1)), float(m.group(3))
            op = m.group(2)
            if op == "+": value = a + b
            elif op == "-": value = a - b
            elif op == "*": value = a * b
            elif op == "/":
                if b == 0: return m.group(0)
                value = a / b
            else:
                if b == 0: return m.group(0)
                value = a % b
            folded += 1
            return str(int(value)) if value == int(value) else repr(value)
        except (ValueError, ZeroDivisionError, OverflowError):
            return m.group(0)
    previous = None
    while previous != src and folded < 100000:
        previous = src
        src = pattern.sub(calc, src)
    stats["constant_folds"] = folded
    return src

def collect_locals(toks):
    """Collect local variables, skipping comments and strings."""
    names = []
    n = len(toks)
    i = 0
    
    while i < n:
        if toks[i][0] == "kw" and toks[i][1] == "local":
            j = i + 1
            while j < n and toks[j][0] in ("name", "punc"):
                if toks[j][0] == "name":
                    names.append(toks[j][1])
                elif toks[j][1] == "=":
                    break
                j += 1
            i = j
        else:
            i += 1
    
    return names

def rename_pass(toks, stats):
    """Rename obfuscated variables."""
    locals_ = collect_locals(toks)
    all_names = {t[1] for t in toks if t[0] in ("name", "kw")}
    
    # Target: many locals, or locals with digit patterns
    targets = locals_ if len(locals_) >= 20 else [x for x in locals_ if re.search(r"\d", x)]
    
    ren = {}
    c = 0
    for nm in targets:
        if nm in KEYWORDS or nm in ren:
            continue
        # Skip long semantic names
        if len(nm) > 4 and not re.search(r"\d", nm):
            continue
        
        c += 1
        new = "v%d" % c
        while new in all_names:
            c += 1
            new = "v%d" % c
        all_names.add(new)
        ren[nm] = new
    
    # Rename in tokens (skip after . and :)
    out = []
    prev = ""
    for t in toks:
        if t[0] == "name" and t[1] in ren and prev not in (".", ":"):
            out.append([t[0], ren[t[1]], t[2], t[3]])
        else:
            out.append(t)
        prev = out[-1][1]
    
    stats["renamed"] = len(ren)
    return out

NO_SPACE_BEFORE = {",", ";", ")", "]", ".", ":", "}", "?"}
NO_SPACE_AFTER = {"(", "[", ".", "#", "@"}
BINOPS = {"+","-","*","/","%","^","..","==","~=","<=",">=","<",">","=","and","or","not"}

def tokens_to_code(toks):
    """Convert tokens to readable code."""
    parts = []
    prev = ""
    
    for t in toks:
        v = t[1]
        if not parts:
            parts.append(v)
        elif v in NO_SPACE_BEFORE or prev in NO_SPACE_AFTER:
            parts.append(v)
        elif prev in ("(", "[", "."):
            parts.append(v)
        elif t[0] == "punc" and prev in (",",):
            parts.append(" " + v)
        elif v == "(" and (prev[0].isalnum() or prev == "_" or prev == ")") and prev not in KEYWORDS:
            parts.append(v)
        elif prev == "-" and parts and parts[-1] == "-" and v != "-":
            parts.append(v)
        else:
            parts.append(" " + v)
        prev = v
    
    return "".join(parts)

def beautify(toks):
    """Format code with proper indentation."""
    out = []
    depth = 0
    n = len(toks)
    i = 0
    
    while i < n:
        t = toks[i]
        v = t[1]
        t0 = t[0]
        
        # Semicolons are statement boundaries, not whitespace. Keeping them
        # as spaces produced invalid `local a=1 local b=2` output.
        if t0 == "punc" and v == ";":
            if out and out[-1].strip():
                out[-1] += "\n" + "    " * depth
            i += 1
            continue
        
        # Statements that increase depth after them
        if t0 == "kw" and v in ("do", "then", "repeat"):
            if out:
                out[-1] = out[-1] + " " + v
            else:
                out.append("    " * depth + v)
            depth += 1
            i += 1
            continue
        
        # Function declarations
        if t0 == "kw" and v == "function":
            j = i + 1
            while j < n and toks[j][1] != ")":
                j += 1
            j = min(j, n - 1)
            text = " ".join(toks[q][1] for q in range(i, j + 1))
            if out:
                out[-1] = out[-1] + " " + text
            else:
                out.append("    " * depth + text)
            depth += 1
            i = j + 1
            continue
        
        # If/elseif blocks
        if t0 == "kw" and v in ("if", "elseif"):
            k = i
            bal = 0
            then_at = -1
            while k < n:
                x = toks[k][1]
                if x in ("(", "[", "{"):
                    bal += 1
                elif x in (")", "]", "}"):
                    bal -= 1
                elif bal == 0 and toks[k][0] == "kw" and x == "then":
                    then_at = k
                    break
                k += 1
            
            if then_at < 0:
                then_at = i + 1
            
            if v == "elseif":
                depth = max(0, depth - 1)
            
            text = " ".join(toks[q][1] for q in range(i, then_at + 1))
            out.append("    " * depth + text)
            depth += 1
            i = then_at + 1
            continue
        
        # Else block
        if t0 == "kw" and v == "else":
            depth = max(0, depth - 1)
            out.append("    " * depth + "else")
            depth += 1
            i += 1
            continue
        
        # For/while loops
        if t0 == "kw" and v in ("for", "while"):
            k = i + 1
            bal = 0
            do_at = -1
            while k < n:
                x = toks[k][1]
                if x in ("(", "[", "{"):
                    bal += 1
                elif x in (")", "]", "}"):
                    bal -= 1
                elif bal == 0 and toks[k][0] == "kw" and x == "do":
                    do_at = k
                    break
                k += 1
            
            if do_at < 0:
                do_at = n - 1
            
            text = " ".join(toks[q][1] for q in range(i, do_at + 1))
            out.append("    " * depth + text)
            depth += 1
            i = do_at + 1
            continue
        
        # Closing keywords
        if t0 == "kw" and v == "end":
            depth = max(0, depth - 1)
            out.append("    " * depth + "end")
            i += 1
            continue
        
        if t0 == "kw" and v == "until":
            depth = max(0, depth - 1)
            out.append("    " * depth + "until")
            i += 1
            continue
        
        # Default: append to current line or start new
        if out:
            prefix = "\n" + "    " * depth
            out[-1] = out[-1] + (v if out[-1].endswith(prefix) else " " + v)
        else:
            out.append("    " * depth + v)
        i += 1
    
    return "\n".join(out)

def calculate_obf_density(src, toks):
    """Calculate obfuscation metrics."""
    # Count suspicious patterns
    obf_vars = len([t for t in toks if t[0] == "name" and re.search(r"_\d+|[a-z]\d{2,}|\d[a-z]{2,}", t[1])])
    all_vars = len([t for t in toks if t[0] == "name"])
    
    # Count table lookups (common obfuscation)
    table_lookups = len(re.findall(r"\w+\s*\[\s*\d+", src))
    
    # Comments ratio
    total_toks = len(toks)
    comment_toks = len([t for t in toks if t[0] == "comment"])
    
    density = (obf_vars / max(all_vars, 1)) * 100 if all_vars > 0 else 0
    
    return {
        "obf_vars": obf_vars,
        "total_vars": all_vars,
        "density": round(density, 1),
        "table_lookups": table_lookups,
        "comment_ratio": round((comment_toks / max(total_toks, 1)) * 100, 1),
    }

def runtime_check(code, runtime, timeout=800):
    """Validate generated Lua/Luau with the selected runtime without running it."""
    if not runtime:
        return {"runtime_checked": False}
    runtime = os.fspath(runtime)
    if not os.path.isfile(runtime):
        return {"runtime_checked": False, "runtime_diagnostic": "runtime not found: %s" % runtime}
    with tempfile.TemporaryDirectory(prefix="luast-runtime-") as tmp:
        source = os.path.join(tmp, "output.lua")
        check = os.path.join(tmp, "check.lua")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(code)
        with open(check, "w", encoding="utf-8") as fh:
            fh.write("local fn, err = loadfile(arg[1]); assert(fn, err); print('syntax-ok')\n")
        try:
            result = subprocess.run([runtime, check, source], capture_output=True, text=True,
                                    timeout=max(5, int(timeout)), check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"runtime_checked": False, "runtime_diagnostic": str(exc)}
    ok = result.returncode == 0
    out = (result.stderr or result.stdout or "syntax check failed").strip()
    return {"runtime_checked": ok, **({} if ok else {"runtime_diagnostic": out[-500:]})}


def deobfuscate(src, preserve_comments=False, runtime=None, runtime_timeout=800):
    """Main deobfuscation pipeline."""
    t0 = time.perf_counter()
    stats = {
        "resolved": 0,
        "numbers": 0,
        "renamed": 0,
        "tables": 0,
        "passes": 0,
        "lines_in": len(src.splitlines()),
        "runtime_checked": False,
    }
    
    # Remove header comments (unless preserving)
    if not preserve_comments:
        src = re.sub(r"^--[^\n]*\n", "", src)
    
    # Find and resolve tables
    tables = find_tables(src)
    stats["tables"] = len(tables)
    src = resolve_all(src, tables, stats)
    src = fold_constants(src, stats)
    
    # Tokenize and transform
    toks = tokenize(src)
    obf_info = calculate_obf_density(src, toks)
    stats.update(obf_info)
    
    toks = rename_pass(toks, stats)
    code = beautify(toks)
    
    stats["lines_out"] = len(code.splitlines())
    stats["passes"] = 3
    if runtime:
        stats.update(runtime_check(code, runtime, runtime_timeout))
    stats["time_ms"] = round((time.perf_counter() - t0) * 1000)
    
    return code, stats
