import ast
import asyncio
import json
import uuid
import fcntl
import tempfile
import time
import hashlib
import os
import re
import httpx
import subprocess
from pathlib import Path

try:
    from rank_bm25 import BM25Okapi
except ImportError:
    BM25Okapi = None


try:
    from dotenv import load_dotenv
    env_path = Path(__file__).resolve().parents[2] / ".env"
    load_dotenv(dotenv_path=env_path)
except Exception:
    pass

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next", "dist", "build"}
TEXT_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".py", ".go", ".java", ".rb", ".php", ".rs", ".sql", ".md", ".json", ".yml", ".yaml"}


import structlog
logger = structlog.get_logger()

JS_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "constructor", "function", "class", 
    "const", "let", "var", "import", "export", "default", "return", "await", 
    "typeof", "instanceof", "yield"
}

QUERY_STOPWORDS = JS_KEYWORDS | {
    "def", "from", "self", "none", "true", "false", "async", "with", "try",
    "except", "else", "elif", "pass", "raise", "and", "not", "null",
    "undefined", "this", "new", "throw", "then", "void", "public", "private",
    "static", "final", "int", "str", "bool", "float", "list", "dict",
}


def build_retrieval_query(file: dict, focus_terms: str = "", max_snippet_chars: int = 500) -> str:
    path = (file or {}).get("path", "") or ""
    patch = (file or {}).get("patch", "") or ""
    changed_lines = []
    identifiers = []
    seen_ids = set()

    for line in patch.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            clean = line[1:].strip()
            if not clean:
                continue
            changed_lines.append(clean)
            for ident in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", clean):
                if ident.lower() in QUERY_STOPWORDS or ident in seen_ids:
                    continue
                seen_ids.add(ident)
                identifiers.append(ident)
                if len(identifiers) >= 20:
                    break

    snippet = "\n".join(changed_lines)[:max_snippet_chars].strip()
    parts = [part for part in (path, " ".join(identifiers), focus_terms.strip(), snippet) if part]
    return "\n".join(parts)


def get_file_language(path: str) -> str | None:
    ext = Path(path).suffix.lower()
    if ext in {".py"}:
        return "python"
    elif ext in {".js", ".jsx", ".ts", ".tsx"}:
        return "javascript/typescript"
    return None


def extract_symbol_name(line: str, lang: str) -> str | None:
    if lang == "python":
        m_def = re.match(r"\s*(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)", line)
        if m_def:
            return m_def.group(1)
        m_cls = re.match(r"\s*class\s+([a-zA-Z_][a-zA-Z0-9_]*)", line)
        if m_cls:
            return m_cls.group(1)
    elif lang == "javascript/typescript":
        m_func = re.match(r"\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([a-zA-Z_][a-zA-Z0-9_]*)", line)
        if m_func:
            return m_func.group(1)
        m_cls = re.match(r"\s*(?:export\s+)?(?:default\s+)?class\s+([a-zA-Z_][a-zA-Z0-9_]*)", line)
        if m_cls:
            return m_cls.group(1)
        m_arrow = re.match(r"\s*(?:export\s+)?(?:const|let|var)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(?:async\s*)?\(", line)
        if m_arrow:
            return m_arrow.group(1)
        m_type = re.match(r"\s*(?:export\s+)?(?:type|interface)\s+([a-zA-Z_][a-zA-Z0-9_]*)", line)
        if m_type:
            return m_type.group(1)
        m_method = re.match(r"\s*(?:async\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", line)
        if m_method:
            name = m_method.group(1)
            if name not in JS_KEYWORDS:
                return name
    return None


def _module_name(rel_path: str) -> str:
    p = Path(rel_path)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "index" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts)


def _strip_js_comments_and_strings(text: str) -> str:
    """Replace JS/TS comments and string literals with spaces while preserving line numbers."""
    out = []
    i = 0
    n = len(text)
    in_line_comment = False
    in_block_comment = False
    quote_char = None

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                out.append("\n")
            else:
                out.append(" ")
            i += 1
        elif in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                out.extend([" ", " "])
                i += 2
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
        elif quote_char is not None:
            if ch == "\\" and i + 1 < n:
                out.extend([" ", "\n" if nxt == "\n" else " "])
                i += 2
            elif ch == quote_char:
                quote_char = None
                out.append(" ")
                i += 1
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
        else:
            if ch == "/" and nxt == "/":
                in_line_comment = True
                out.extend([" ", " "])
                i += 2
            elif ch == "/" and nxt == "*":
                in_block_comment = True
                out.extend([" ", " "])
                i += 2
            elif ch in ("'", '"', "`"):
                quote_char = ch
                out.append(" ")
                i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _parse_python_symbols(rel_path: str, text: str) -> dict:
    """Parse Python AST for qualified definitions, structured imports/aliases, and call sites."""
    definitions = []
    imported_symbols = []
    imports = []
    reexports = []
    calls = []
    module_name = _module_name(rel_path)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {
            "definitions": definitions,
            "imported_symbols": imported_symbols,
            "imports": imports,
            "reexports": reexports,
            "calls": calls,
        }

    lines = text.splitlines()

    def _visit(node, enclosing=""):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = getattr(node, "end_lineno", start)
            sig = lines[start - 1].strip() if 1 <= start <= len(lines) else f"def {node.name}(...)"
            scope = enclosing or module_name
            qname = f"{module_name}.{enclosing}.{node.name}" if enclosing else f"{module_name}.{node.name}"
            definitions.append({
                "name": node.name,
                "qualified_name": qname,
                "signature": sig,
                "file": rel_path,
                "enclosing": scope,
                "start_line": start,
                "end_line": end,
            })
            next_enclosing = f"{enclosing}.{node.name}" if enclosing else node.name
            for child in ast.iter_child_nodes(node):
                _visit(child, next_enclosing)
            return
        if isinstance(node, ast.ClassDef):
            start = node.lineno
            end = getattr(node, "end_lineno", start)
            sig = lines[start - 1].strip() if 1 <= start <= len(lines) else f"class {node.name}"
            scope = enclosing or module_name
            qname = f"{module_name}.{enclosing}.{node.name}" if enclosing else f"{module_name}.{node.name}"
            definitions.append({
                "name": node.name,
                "qualified_name": qname,
                "signature": sig,
                "file": rel_path,
                "enclosing": scope,
                "start_line": start,
                "end_line": end,
            })
            next_enclosing = f"{enclosing}.{node.name}" if enclosing else node.name
            for child in ast.iter_child_nodes(node):
                _visit(child, next_enclosing)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                imported_symbols.append(local_name)
                imports.append({
                    "local_name": local_name,
                    "imported_name": alias.name.split(".")[-1],
                    "source_module": alias.name,
                    "line": node.lineno,
                })
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                imported_symbols.append(mod.split(".")[-1])
            for alias in node.names:
                if alias.name == "*":
                    imports.append({
                        "local_name": "*",
                        "imported_name": "*",
                        "source_module": mod,
                        "line": node.lineno,
                    })
                else:
                    local_name = alias.asname or alias.name
                    imported_symbols.append(local_name)
                    imports.append({
                        "local_name": local_name,
                        "imported_name": alias.name,
                        "source_module": mod,
                        "line": node.lineno,
                    })
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.append({"line": node.lineno, "name": node.func.id, "receiver": None})
            elif isinstance(node.func, ast.Attribute):
                receiver = node.func.value.id if isinstance(node.func.value, ast.Name) else None
                calls.append({"line": node.lineno, "name": node.func.attr, "receiver": receiver})
        for child in ast.iter_child_nodes(node):
            _visit(child, enclosing)

    _visit(tree)
    return {
        "definitions": definitions,
        "imported_symbols": list(dict.fromkeys(imported_symbols)),
        "imports": imports,
        "reexports": reexports,
        "calls": calls,
    }


def _parse_js_ts_symbols(rel_path: str, text: str) -> dict:
    """Extract JS/TS qualified definitions, imports/re-exports, and comment/string-safe call sites."""
    definitions = []
    imported_symbols = []
    imports = []
    reexports = []
    calls = []
    raw_lines = text.splitlines()
    sanitized_lines = _strip_js_comments_and_strings(text).splitlines()
    module_name = _module_name(rel_path)
    brace_depth = 0
    class_stack: list[tuple[str, int]] = []

    for line_no, raw_line in enumerate(raw_lines, start=1):
        stripped_raw = raw_line.strip()
        clean_line = sanitized_lines[line_no - 1] if line_no - 1 < len(sanitized_lines) else ""
        stripped_clean = clean_line.strip()

        # Parse import / re-export statements from raw line (since module path is a string literal).
        m_imp = re.match(
            r"import\s+(?:\{([^}]+)\}|([a-zA-Z_][a-zA-Z0-9_]*)|\*\s+as\s+([a-zA-Z_][a-zA-Z0-9_]*))\s+from\s+['\"]([^'\"]+)['\"]",
            stripped_raw,
        )
        if m_imp:
            mod_spec = m_imp.group(4)
            if m_imp.group(1):
                for part in m_imp.group(1).split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if " as " in part:
                        orig, alias = [p.strip() for p in part.split(" as ", 1)]
                    else:
                        orig, alias = part, part
                    imported_symbols.append(alias)
                    imports.append({"local_name": alias, "imported_name": orig, "source_module": mod_spec, "line": line_no})
            if m_imp.group(2):
                local_name = m_imp.group(2)
                imported_symbols.append(local_name)
                imports.append({"local_name": local_name, "imported_name": local_name, "source_module": mod_spec, "line": line_no})
            if m_imp.group(3):
                ns_name = m_imp.group(3)
                imported_symbols.append(ns_name)
                imports.append({"local_name": ns_name, "imported_name": "*", "source_module": mod_spec, "line": line_no})
            imported_symbols.append(Path(mod_spec).stem)

        m_reexp = re.match(r"export\s+(?:\{([^}]+)\}|(\*))\s+from\s+['\"]([^'\"]+)['\"]", stripped_raw)
        if m_reexp:
            mod_spec = m_reexp.group(3)
            if m_reexp.group(1):
                for part in m_reexp.group(1).split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if " as " in part:
                        orig, alias = [p.strip() for p in part.split(" as ", 1)]
                    else:
                        orig, alias = part, part
                    reexports.append({"exported_name": alias, "imported_name": orig, "source_module": mod_spec, "line": line_no})
            elif m_reexp.group(2):
                reexports.append({"exported_name": "*", "imported_name": "*", "source_module": mod_spec, "line": line_no})

        if not stripped_clean:
            continue

        m_cls = re.match(r"\s*(?:export\s+)?(?:default\s+)?class\s+([a-zA-Z_][a-zA-Z0-9_]*)", clean_line)
        sym = extract_symbol_name(clean_line, "javascript/typescript")
        if sym:
            enclosing = class_stack[-1][0] if class_stack else module_name
            qname = f"{module_name}.{class_stack[-1][0]}.{sym}" if class_stack and not m_cls else f"{module_name}.{sym}"
            definitions.append({
                "name": sym,
                "qualified_name": qname,
                "signature": stripped_raw,
                "file": rel_path,
                "enclosing": enclosing,
                "start_line": line_no,
                "end_line": min(len(raw_lines), line_no + 25),
            })

        if m_cls and "{" in clean_line:
            class_stack.append((m_cls.group(1), brace_depth))

        for m_call in re.finditer(r"(?:([a-zA-Z_][a-zA-Z0-9_]*)\s*\.\s*)?\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", clean_line):
            receiver = m_call.group(1)
            callee = m_call.group(2)
            if callee not in JS_KEYWORDS and callee != sym:
                calls.append({"line": line_no, "name": callee, "receiver": receiver})

        brace_depth += clean_line.count("{") - clean_line.count("}")
        while class_stack and brace_depth <= class_stack[-1][1]:
            class_stack.pop()

    return {
        "definitions": definitions,
        "imported_symbols": list(dict.fromkeys(imported_symbols)),
        "imports": imports,
        "reexports": reexports,
        "calls": calls,
    }


def parse_file_symbols_and_refs(rel_path: str, text: str) -> dict:
    lang = get_file_language(rel_path)
    if lang == "python":
        return _parse_python_symbols(rel_path, text)
    if lang == "javascript/typescript":
        return _parse_js_ts_symbols(rel_path, text)
    return {"definitions": [], "imported_symbols": [], "imports": [], "reexports": [], "calls": []}


def _resolve_module_path(caller_file: str, module_spec: str, known_files: set[str]) -> str | None:
    """Resolve a relative JS/TS or Python module specifier to a repository file path."""
    if not module_spec:
        return None
    caller_dir = Path(caller_file).parent
    candidates = []
    if module_spec.startswith("."):
        rel_base = os.path.normpath(str(caller_dir / module_spec))
        candidates.extend([
            rel_base,
            f"{rel_base}.py", f"{rel_base}.js", f"{rel_base}.jsx", f"{rel_base}.ts", f"{rel_base}.tsx",
            f"{rel_base}/index.js", f"{rel_base}/index.ts", f"{rel_base}/__init__.py",
        ])
    else:
        dotted = module_spec.replace(".", "/")
        candidates.extend([
            dotted,
            f"{dotted}.py", f"{dotted}.js", f"{dotted}.ts",
            f"{dotted}/__init__.py", f"{dotted}/index.js", f"{dotted}/index.ts",
        ])
    for cand in candidates:
        norm = cand.lstrip("./")
        if norm in known_files:
            return norm
    # Suffix fallback for Python package roots (e.g. "app.services.cart" -> "apps/agent/services/cart.py")
    suffix_py = f"{module_spec.replace('.', '/')}.py"
    for kf in known_files:
        if kf == suffix_py or kf.endswith(f"/{suffix_py}"):
            return kf
    return None


def _resolve_exported_symbol(
    target_file: str,
    symbol_name: str,
    parsed_files: dict[str, dict],
    known_files: set[str],
    depth: int = 0,
) -> tuple[str | None, str | None]:
    """Follow definitions and re-exports (with aliases) up to depth 4."""
    if not target_file or target_file not in parsed_files or depth > 4:
        return None, None
    parsed = parsed_files[target_file]
    module_name = _module_name(target_file)
    defs = [d for d in parsed.get("definitions", []) if d["name"] == symbol_name]
    if defs:
        # Prefer top-level module export over nested class methods of the same name.
        top_level = next((d for d in defs if d.get("enclosing") == module_name), None)
        chosen = top_level or defs[0]
        return target_file, chosen.get("qualified_name") or f"{module_name}.{symbol_name}"
    for reexp in parsed.get("reexports", []):
        if reexp["exported_name"] == symbol_name or reexp["exported_name"] == "*":
            next_file = _resolve_module_path(target_file, reexp["source_module"], known_files)
            next_sym = symbol_name if reexp["imported_name"] == "*" else reexp["imported_name"]
            res_file, res_qname = _resolve_exported_symbol(next_file, next_sym, parsed_files, known_files, depth + 1)
            if res_qname:
                return res_file, res_qname
    return None, None


def build_repo_symbol_graph(parsed_files: dict[str, dict]) -> dict:
    """Resolve cross-file imports, aliases, re-exports, and calls into structured reference records."""
    known_files = set(parsed_files.keys())
    resolved_imports_by_file: dict[str, dict[str, dict]] = {}
    references_by_file: dict[str, list[dict]] = {}

    for caller_file, parsed in parsed_files.items():
        local_bindings: dict[str, dict] = {}
        for d in parsed.get("definitions", []):
            local_bindings[d["name"]] = {
                "target_file": caller_file,
                "target_symbol": d.get("qualified_name"),
                "target_name": d["name"],
                "via_import": None,
            }

        for imp in parsed.get("imports", []):
            target_file = _resolve_module_path(caller_file, imp.get("source_module", ""), known_files)
            local_name = imp.get("local_name")
            imported_name = imp.get("imported_name")
            if not target_file or not local_name:
                continue
            if imported_name == "*":
                local_bindings[local_name] = {
                    "target_file": target_file,
                    "target_symbol": _module_name(target_file),
                    "target_name": "*",
                    "via_import": local_name,
                }
            else:
                res_file, res_qname = _resolve_exported_symbol(target_file, imported_name, parsed_files, known_files)
                local_bindings[local_name] = {
                    "target_file": res_file or target_file,
                    "target_symbol": res_qname or f"{_module_name(target_file)}.{imported_name}",
                    "target_name": imported_name,
                    "via_import": local_name,
                }

        resolved_imports_by_file[caller_file] = local_bindings
        file_refs = []
        for call in parsed.get("calls", []):
            call_name = call["name"]
            receiver = call.get("receiver")
            line = call["line"]
            binding = None
            target_symbol = None
            target_file = None

            if receiver and receiver in local_bindings:
                binding = local_bindings[receiver]
                target_file = binding["target_file"]
                # Check if target_file defines `receiver.call_name` or `call_name`
                res_file, res_qname = _resolve_exported_symbol(target_file, call_name, parsed_files, known_files)
                target_file = res_file or target_file
                target_symbol = res_qname or f"{_module_name(target_file)}.{receiver}.{call_name}"
            elif not receiver and call_name in local_bindings:
                binding = local_bindings[call_name]
                target_file = binding["target_file"]
                target_symbol = binding["target_symbol"]

            if binding and target_symbol:
                file_refs.append({
                    "caller_file": caller_file,
                    "target_file": target_file,
                    "target_symbol": target_symbol,
                    "call_name": call_name,
                    "line": line,
                    "via_import": binding.get("via_import"),
                    "status": "resolved",
                })
            else:
                file_refs.append({
                    "caller_file": caller_file,
                    "target_file": None,
                    "target_symbol": None,
                    "call_name": call_name,
                    "line": line,
                    "via_import": None,
                    "status": "unresolved",
                })
        references_by_file[caller_file] = file_refs

    return {
        "imports_by_file": resolved_imports_by_file,
        "references_by_file": references_by_file,
    }


def _extract_changed_head_lines(patch: str) -> set[int]:
    changed_lines = set()
    cur = 0
    for line in (patch or "").splitlines():
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            cur = (int(m.group(1)) - 1) if m else cur
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            cur += 1
            changed_lines.add(cur)
        elif not line.startswith("-"):
            cur += 1
    return changed_lines


def parse_changed_symbols(path: str, patch: str, content: str | None = None) -> list[dict]:
    """Match PR changes to symbols by parsing PR head content (when available) and diff hunks by path, enclosing scope, and name."""
    lang = get_file_language(path)
    if not lang or not patch:
        return []
    module_name = _module_name(path)
    removed_defs = {}
    added_defs = {}
    hunk_symbols = []
    for line in patch.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("@@"):
            m_ctx = re.match(r"^@@[^@]+@@\s*(.+)$", line)
            if m_ctx:
                ctx_sym = extract_symbol_name(m_ctx.group(1), lang)
                if ctx_sym and ctx_sym not in hunk_symbols:
                    hunk_symbols.append(ctx_sym)
            continue
        if line.startswith("-"):
            line_content = line[1:]
            symbol = extract_symbol_name(line_content, lang)
            if symbol:
                removed_defs[symbol] = line_content.strip()
        elif line.startswith("+"):
            line_content = line[1:]
            symbol = extract_symbol_name(line_content, lang)
            if symbol:
                added_defs[symbol] = line_content.strip()

    changed = []
    seen_keys: set[tuple[str, str, str]] = set()

    if content:
        head_lines = _extract_changed_head_lines(patch)
        head_parsed = parse_file_symbols_and_refs(path, content)
        for d in head_parsed.get("definitions", []):
            if any(d["start_line"] <= ln <= d["end_line"] for ln in head_lines):
                key = (path, d["enclosing"], d["name"])
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                old_sig = removed_defs.get(d["name"])
                changed.append({
                    "name": d["name"],
                    "qualified_name": d.get("qualified_name") or f"{module_name}.{d['name']}",
                    "enclosing": d["enclosing"],
                    "path": path,
                    "old_signature": old_sig,
                    "new_signature": d["signature"],
                    "change_type": "modified" if old_sig and old_sig != d["signature"] else "body_modified",
                })

    seen_names = {c["name"] for c in changed}
    for symbol, old_def in removed_defs.items():
        if symbol in seen_names:
            continue
        if symbol in added_defs:
            if old_def != added_defs[symbol]:
                changed.append({
                    "name": symbol,
                    "qualified_name": f"{module_name}.{symbol}",
                    "enclosing": module_name,
                    "path": path,
                    "old_signature": old_def,
                    "new_signature": added_defs[symbol],
                    "change_type": "modified",
                })
                seen_names.add(symbol)
        else:
            changed.append({
                "name": symbol,
                "qualified_name": f"{module_name}.{symbol}",
                "enclosing": module_name,
                "path": path,
                "old_signature": old_def,
                "new_signature": None,
                "change_type": "removed",
            })
            seen_names.add(symbol)

    for symbol in hunk_symbols:
        if symbol not in seen_names:
            changed.append({
                "name": symbol,
                "qualified_name": f"{module_name}.{symbol}",
                "enclosing": module_name,
                "path": path,
                "old_signature": None,
                "new_signature": added_defs.get(symbol),
                "change_type": "body_modified",
            })
            seen_names.add(symbol)

    return changed


def detect_signature_changes(path: str, patch: str) -> list[str]:
    return [item["name"] for item in parse_changed_symbols(path, patch)]


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in re.findall(r"[a-zA-Z0-9_]+", text)]



def embedding_dimensions() -> int:
    return int(os.getenv("EMBEDDING_DIMENSIONS", "384"))


async def embed_text(text: str, strict=False) -> list[float]:
    api_key = os.getenv("HUGGINGFACE_API_KEY") or os.getenv("HF_TOKEN")
    model = os.getenv("HUGGINGFACE_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    if not api_key or api_key == "replace-me":
        return stable_hash_embedding(text)

    url = f"https://api-inference.huggingface.co/pipeline/feature-extraction/{model}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(float(os.getenv("HUGGINGFACE_TIMEOUT_SECONDS", "45")))) as client:
            response = await client.post(
                url,
                headers={"authorization": f"Bearer {api_key}"},
                json={"inputs": text, "options": {"wait_for_model": True}},
            )
            response.raise_for_status()
        return _pool_embedding(response.json())
    except Exception:
        if strict:
            raise
        return stable_hash_embedding(text)


def stable_hash_embedding(text: str, dims: int | None = None) -> list[float]:
    dims = dims or embedding_dimensions()
    values = [0.0] * dims
    for token in tokenize(text):
        digest = hashlib.sha256(token.encode("utf8")).digest()
        values[int.from_bytes(digest[:2], "big") % dims] += 1.0
    norm = sum(value * value for value in values) ** 0.5 or 1.0
    return [value / norm for value in values]


def _pool_embedding(payload) -> list[float]:
    if isinstance(payload, list) and payload and all(isinstance(value, (int, float)) for value in payload):
        vector = [float(value) for value in payload]
    elif isinstance(payload, list) and payload and isinstance(payload[0], list):
        rows = payload[0] if payload and payload and isinstance(payload[0][0], list) else payload
        dims = len(rows[0]) if rows else embedding_dimensions()
        vector = [sum(float(row[i]) for row in rows) / len(rows) for i in range(dims)]
    else:
        vector = stable_hash_embedding(str(payload))

    norm = sum(value * value for value in vector) ** 0.5 or 1.0
    return [value / norm for value in vector]


def chunk_text_with_lines(text, max_chars=1800, overlap=250):
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        start_line = text[:start].count("\n") + 1
        end_line = start_line + text[start:end].count("\n")
        yield text[start:end], start_line, end_line
        if end == len(text):
            break
        start = max(0, end - overlap)


def chunk_text(text, max_chars=1800, overlap=250):
    for chunk, _, _ in chunk_text_with_lines(text, max_chars=max_chars, overlap=overlap):
        yield chunk


def iter_source_files(repo_path):
    root = Path(repo_path)
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file() and path.suffix.lower() in TEXT_EXTENSIONS:
            yield path


def normalize_namespace(namespace: str) -> str:
    return (namespace or "").replace("/", "__")


_index_locks = {}


def active_namespace(idx, namespace):
    # Keep the published pointer in Pinecone so readers survive agent restarts.
    result = idx.fetch(ids=[namespace], namespace="__index_catalog")
    record = result.vectors.get(namespace)
    return record.metadata["active_namespace"] if record else namespace


async def index_repository(repo_path, namespace):
    namespace = normalize_namespace(namespace)
    lock = _index_locks.setdefault(namespace, asyncio.Lock())
    async with lock:
        lock_path = Path(tempfile.gettempdir()) / ("codereview-index-" + hashlib.sha256(namespace.encode()).hexdigest())
        with lock_path.open("a") as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.2)
            try:
                return await _index_repository(repo_path, namespace)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


async def _index_repository(repo_path, namespace):
    namespace = normalize_namespace(namespace)
    local_path = repo_path
    if "/" in repo_path and not os.path.isabs(repo_path) and not repo_path.startswith("."):
        local_path = os.path.join(os.path.dirname(__file__), "repos", repo_path)
        if not os.path.exists(local_path):
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            subprocess.run(["git", "clone", f"https://github.com/{repo_path}.git", local_path], check=True)
        else:
            subprocess.run(["git", "-C", local_path, "pull", "--ff-only"], check=True)
    client = get_pinecone()
    if not client:
        raise RuntimeError("Pinecone is required to publish a repository index")
    idx = client.Index(os.getenv("PINECONE_INDEX"))
    previous_namespace = active_namespace(idx, namespace)
    generation = f"{namespace}__{uuid.uuid4().hex}"
    vectors = []
    embedded = 0
    reused = 0
    file_entries = []
    parsed_files = {}
    for source_file in iter_source_files(local_path):
        rel_path = str(Path(source_file).relative_to(local_path))
        text = source_file.read_text(encoding="utf8", errors="ignore")
        ext = Path(source_file).suffix.lower()
        parsed = parse_file_symbols_and_refs(rel_path, text)
        parsed_files[rel_path] = parsed
        file_entries.append((rel_path, text, ext, parsed))

    symbol_graph = build_repo_symbol_graph(parsed_files)

    for rel_path, text, ext, parsed in file_entries:
        imported_symbols = parsed["imported_symbols"][:50]
        file_refs = symbol_graph["references_by_file"].get(rel_path, [])
        for index, (chunk, start_line, end_line) in enumerate(chunk_text_with_lines(text)):
            chunk_with_path = f"File: {rel_path}\n{chunk}"
            overlapping_defs = [
                d for d in parsed["definitions"]
                if d["start_line"] <= end_line and d["end_line"] >= start_line
            ]
            defined_symbols = list(dict.fromkeys(d["name"] for d in overlapping_defs))[:30]
            qualified_symbols = list(dict.fromkeys(d["qualified_name"] for d in overlapping_defs if d.get("qualified_name")))[:30]
            symbol_signatures = [f"{d['name']}: {d['signature']}" for d in overlapping_defs[:10]]
            enclosing_symbols = list(dict.fromkeys(d["enclosing"] for d in overlapping_defs if d.get("enclosing")))[:15]
            chunk_refs = [ref for ref in file_refs if start_line <= ref["line"] <= end_line]
            called_symbols = list(dict.fromkeys(ref["call_name"] for ref in chunk_refs))[:60]
            resolved_calls = list(dict.fromkeys(
                ref["target_symbol"] for ref in chunk_refs
                if ref["status"] == "resolved" and ref.get("target_symbol")
            ))[:60]
            resolved_call_records = [
                f"{rel_path} -> imports {ref['via_import'] or ref['call_name']} -> calls {ref['target_symbol']} at line {ref['line']}"
                for ref in chunk_refs
                if ref["status"] == "resolved" and ref.get("target_symbol")
            ][:20]
            # Reuse only identical text with the same embedding configuration.
            profile = (os.getenv("HUGGINGFACE_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
                       embedding_dimensions(), bool(os.getenv("HUGGINGFACE_API_KEY") or os.getenv("HF_TOKEN")))
            digest = hashlib.sha256((json.dumps(profile) + chunk_with_path).encode()).hexdigest()
            vector_id = f"{rel_path}:{index}".replace("/", "__")
            existing = idx.fetch(ids=[vector_id], namespace=previous_namespace).vectors.get(vector_id)
            if existing and existing.metadata.get("content_hash") == digest:
                values = existing.values
                reused += 1
            else:
                values = await embed_text(chunk_with_path, strict=True)
                embedded += 1
            vectors.append({
                "id": f"{rel_path}:{index}".replace("/", "__"),
                "values": values,
                "metadata": {
                    "path": rel_path,
                    "chunk_index": index,
                    "content_hash": digest,
                    "start_line": start_line,
                    "end_line": end_line,
                    "defined_symbols": defined_symbols,
                    "qualified_symbols": qualified_symbols,
                    "symbol_signatures": symbol_signatures,
                    "enclosing_symbols": enclosing_symbols,
                    "imported_symbols": imported_symbols,
                    "called_symbols": called_symbols,
                    "resolved_calls": resolved_calls,
                    "resolved_call_records": resolved_call_records,
                    "bm25_terms": tokenize(chunk_with_path)[:300],
                    "text": chunk_with_path[:3500],
                    "extension": ext,
                },
            })
    # Publish a complete immutable generation. Removed/renamed chunks are absent.
    for i in range(0, len(vectors), 100):
        idx.upsert(vectors=vectors[i:i + 100], namespace=generation)
    # Pinecone writes are eventually consistent: wait for every record to be readable.
    deadline = time.monotonic() + 120
    for i in range(0, len(vectors), 100):
        ids = [v["id"] for v in vectors[i:i + 100]]
        while len(idx.fetch(ids=ids, namespace=generation).vectors) != len(ids):
            if time.monotonic() >= deadline:
                raise TimeoutError("Staged index did not become readable; previous index retained")
            await asyncio.sleep(1)
    idx.upsert(vectors=[{
        "id": namespace,
        "values": [1.0] + [0.0] * (embedding_dimensions() - 1),
        "metadata": {"active_namespace": generation, "previous_namespace": previous_namespace,
                     "chunks": len(vectors), "published_at": time.time()},
    }], namespace="__index_catalog")
    return {"namespace": namespace, "generation": generation, "chunks": len(vectors),
            "embedded": embedded, "reused": reused, "pinecone": True}


def get_pinecone():
    if not os.getenv("PINECONE_API_KEY") or not os.getenv("PINECONE_INDEX"):
        return None
    try:
        from pinecone import Pinecone
        return Pinecone(api_key=os.getenv("PINECONE_API_KEY"))
    except Exception:
        return None


async def report_status(service: str, status: str):
    try:
        import os
        api_url = os.getenv("PUBLIC_API_URL", "http://localhost:3001")
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{api_url}/health/status",
                json={"service": service, "status": status},
                timeout=1.0
            )
    except Exception:
        pass


in_flight_rag_calls = 0
rag_lock = None


async def increment_rag_calls():
    global in_flight_rag_calls, rag_lock
    import asyncio
    if rag_lock is None:
        rag_lock = asyncio.Lock()
    async with rag_lock:
        in_flight_rag_calls += 1
        if in_flight_rag_calls == 1:
            await report_status("rag", "checking")


async def decrement_rag_calls(success=True):
    global in_flight_rag_calls, rag_lock
    import asyncio
    if rag_lock is None:
        rag_lock = asyncio.Lock()
    async with rag_lock:
        if in_flight_rag_calls > 0:
            in_flight_rag_calls -= 1
            if in_flight_rag_calls == 0:
                await report_status("rag", "ok" if success else "down")


def _normalize_scores(scores: list[float]) -> list[float]:
    if not scores:
        return []
    min_s = min(scores)
    max_s = max(scores)
    if max_s == min_s:
        return [1.0 if max_s > 0 else 0.0 for _ in scores]
    span = max_s - min_s
    return [(s - min_s) / span for s in scores]


def _format_match(match, score: float) -> dict:
    meta = match.metadata or {}
    return {
        "path": meta.get("path"),
        "text": (meta.get("text", "") or "")[:600],
        "score": score,
        "start_line": meta.get("start_line"),
        "end_line": meta.get("end_line"),
        "defined_symbols": meta.get("defined_symbols") or [],
        "qualified_symbols": meta.get("qualified_symbols") or [],
        "symbol_signatures": meta.get("symbol_signatures") or [],
        "imported_symbols": meta.get("imported_symbols") or [],
        "called_symbols": meta.get("called_symbols") or [],
        "resolved_calls": meta.get("resolved_calls") or [],
        "resolved_call_records": meta.get("resolved_call_records") or [],
    }


def _rerank_with_bm25(matches, query: str, limit: int, target_path: str | None = None) -> list[dict]:
    if not matches:
        return []
    query_tokens = tokenize(query)
    dense_scores = [float(getattr(m, "score", 0.0) or 0.0) for m in matches]

    if BM25Okapi is not None and query_tokens:
        tokenized_corpus = [tokenize((m.metadata or {}).get("text", "")) or ["__empty__"] for m in matches]
        bm25 = BM25Okapi(tokenized_corpus)
        bm25_scores = [float(s) for s in bm25.get_scores(query_tokens)]
        norm_bm25 = _normalize_scores(bm25_scores)
        combined_scores = [0.6 * max(0.0, min(1.0, d)) + 0.4 * b for d, b in zip(dense_scores, norm_bm25)]
    else:
        combined_scores = dense_scores

    if target_path:
        combined_scores = [
            score + (0.35 if (m.metadata or {}).get("path") == target_path else 0.0)
            for m, score in zip(matches, combined_scores)
        ]

    ranked = sorted(zip(matches, combined_scores), key=lambda pair: pair[1], reverse=True)[:limit]
    return [_format_match(match, score) for match, score in ranked]


async def retrieve_context(namespace, query, limit=3, extension=None, target_path=None):
    namespace = normalize_namespace(namespace)
    client = get_pinecone()
    if not client:
        return []
    await increment_rag_calls()
    success = False
    try:
        idx = client.Index(os.getenv("PINECONE_INDEX"))
        namespace = active_namespace(idx, namespace)
        query_vector = await embed_text(query)

        prioritized = []
        if target_path:
            target_result = idx.query(
                namespace=namespace,
                vector=query_vector,
                top_k=max(limit * 3, 10),
                include_metadata=True,
                filter={"path": {"$eq": target_path}},
            )
            prioritized = _rerank_with_bm25(target_result.matches, query, limit, target_path=target_path)

        query_kwargs = {
            "namespace": namespace,
            "vector": query_vector,
            "top_k": max(limit * 5, 20),
            "include_metadata": True,
        }
        if extension:
            query_kwargs["filter"] = {"extension": {"$eq": extension}}
        result = idx.query(**query_kwargs)
        repo_matches = _rerank_with_bm25(result.matches, query, limit, target_path=target_path)

        seen = {(item.get("path"), item.get("text")) for item in prioritized}
        combined = list(prioritized)
        for item in repo_matches:
            key = (item.get("path"), item.get("text"))
            if key not in seen:
                seen.add(key)
                combined.append(item)

        success = True
        return combined[:limit]
    except Exception:
        return []
    finally:
        await decrement_rag_calls(success)


def _is_confirmed_caller(match_dict: dict, symbol: str, source_path: str | None = None, qualified_name: str | None = None) -> bool:
    """Fail-closed caller verification: require resolved symbol graph or parsed import+call proof, never bare regex."""
    resolved_calls = match_dict.get("resolved_calls") or []
    if qualified_name and qualified_name in resolved_calls:
        return True

    called_symbols = match_dict.get("called_symbols") or []
    if source_path and match_dict.get("path") == source_path and symbol in called_symbols:
        return True

    imported = match_dict.get("imported_symbols") or []
    source_stem = Path(source_path).stem if source_path else ""
    if symbol in called_symbols and (symbol in imported or (source_stem and source_stem in imported)):
        return True

    return False


async def retrieve_symbol_references(namespace, symbol_info: dict, extension=None, source_path=None, limit=3) -> dict:
    """Retrieve exact symbol definitions and resolved callers first; fail closed on uncertain matches and separate semantic context."""
    symbol = symbol_info.get("name", "")
    qualified_name = symbol_info.get("qualified_name")
    new_signature = symbol_info.get("new_signature")
    namespace = normalize_namespace(namespace)
    empty = {
        "symbol": symbol,
        "qualified_name": qualified_name,
        "new_signature": new_signature,
        "exact_definitions": [],
        "confirmed_callers": [],
        "unresolved_references": [],
        "semantic_candidates": [],
    }
    client = get_pinecone()
    if not client or not symbol:
        return empty

    await increment_rag_calls()
    success = False
    try:
        idx = client.Index(os.getenv("PINECONE_INDEX"))
        namespace = active_namespace(idx, namespace)
        query_text = f"{qualified_name or symbol} {new_signature or ''}".strip()
        query_vector = await embed_text(query_text)
        source_stem = Path(source_path).stem if source_path else ""

        def_filter = {"qualified_symbols": {"$in": [qualified_name]}} if qualified_name else {"defined_symbols": {"$in": [symbol]}}
        call_filter = {"resolved_calls": {"$in": [qualified_name]}} if qualified_name else {"called_symbols": {"$in": [symbol]}}
        if extension:
            def_filter["extension"] = {"$eq": extension}
            call_filter["extension"] = {"$eq": extension}

        def_res = idx.query(
            namespace=namespace,
            vector=query_vector,
            top_k=limit,
            include_metadata=True,
            filter=def_filter,
        )
        call_res = idx.query(
            namespace=namespace,
            vector=query_vector,
            top_k=max(limit * 4, 12),
            include_metadata=True,
            filter=call_filter,
        )

        exact_definitions = [
            _format_match(m, float(getattr(m, "score", 0.0) or 0.0))
            for m in def_res.matches
            if (qualified_name and qualified_name in ((m.metadata or {}).get("qualified_symbols") or []))
            or (not qualified_name and symbol in ((m.metadata or {}).get("defined_symbols") or []))
        ][:limit]

        raw_callers = [
            _format_match(m, float(getattr(m, "score", 0.0) or 0.0))
            for m in call_res.matches
        ]
        confirmed_callers = []
        unresolved_references = []
        for c in raw_callers:
            if c.get("path") == source_path and symbol in (c.get("defined_symbols") or []) and qualified_name not in (c.get("resolved_calls") or []):
                continue
            if _is_confirmed_caller(c, symbol, source_path=source_path, qualified_name=qualified_name):
                confirmed_callers.append(c)
            else:
                unresolved_references.append(c)

        confirmed_callers.sort(
            key=lambda c: (
                1 if (qualified_name and qualified_name in (c.get("resolved_calls") or [])) else 0,
                1 if (symbol in (c.get("imported_symbols") or []) or (source_stem and source_stem in (c.get("imported_symbols") or []))) else 0,
                c.get("score", 0.0),
            ),
            reverse=True,
        )
        confirmed_callers = confirmed_callers[:limit]
        unresolved_references = unresolved_references[:limit]

        confirmed_keys = {(item.get("path"), item.get("text")) for item in exact_definitions + confirmed_callers}
        semantic_candidates = []
        if exact_definitions or confirmed_callers:
            # Supporting context only; never treated as confirmed callers.
            sem_res = idx.query(
                namespace=namespace,
                vector=query_vector,
                top_k=max(limit * 3, 10),
                include_metadata=True,
                **({"filter": {"extension": {"$eq": extension}}} if extension else {}),
            )
            for item in _rerank_with_bm25(sem_res.matches, query_text, limit):
                if (item.get("path"), item.get("text")) not in confirmed_keys:
                    semantic_candidates.append(item)

        success = True
        return {
            "symbol": symbol,
            "qualified_name": qualified_name,
            "new_signature": new_signature,
            "exact_definitions": exact_definitions,
            "confirmed_callers": confirmed_callers,
            "unresolved_references": unresolved_references,
            "semantic_candidates": semantic_candidates[:limit],
        }
    except Exception:
        return empty
    finally:
        await decrement_rag_calls(success)


async def collect_dependency_contexts(namespace: str, files: list[dict], max_queries: int = 15) -> tuple[list[str], int]:
    """Collect structured exact-symbol and caller context for changed functions across PR files."""
    import asyncio

    tasks = []
    meta = []
    for file in files:
        path = file.get("path")
        if not path or file.get("status") == "removed":
            continue
        if not get_file_language(path):
            logger.info("Dependency retrieval skipped", path=path, reason="unsupported language")
            continue
        changed_syms = parse_changed_symbols(path, file.get("patch", ""), content=file.get("content"))
        ext = Path(path).suffix.lower()
        for sym_info in changed_syms[:5]:
            if len(tasks) >= max_queries:
                break
            meta.append((sym_info, ext, path))
            tasks.append(retrieve_symbol_references(namespace, sym_info, extension=ext, source_path=path))
        if len(tasks) >= max_queries:
            break

    if not tasks:
        return [], 0

    results = await asyncio.gather(*tasks)
    dep_contexts = []
    for (sym_info, ext, _path), res in zip(meta, results):
        sym = res["symbol"]
        sections = []
        if res["exact_definitions"]:
            defs_str = "\n---\n".join(
                f"File: {m.get('path')} (lines {m.get('start_line')}-{m.get('end_line')})\nSnippet:\n{m.get('text')}"
                for m in res["exact_definitions"]
            )
            sections.append(f"Exact definition(s) of '{sym}':\n{defs_str}")
        if res["confirmed_callers"]:
            callers_str = "\n---\n".join(
                f"File: {m.get('path')} (lines {m.get('start_line')}-{m.get('end_line')})\nSnippet:\n{m.get('text')}"
                for m in res["confirmed_callers"]
            )
            sections.append(f"Confirmed caller(s)/importer(s) of '{sym}':\n{callers_str}")
        if res["semantic_candidates"]:
            sem_str = "\n---\n".join(
                f"File: {m.get('path')}\nSnippet:\n{m.get('text')}"
                for m in res["semantic_candidates"]
            )
            sections.append(f"Possible semantic matches (supporting context only, NOT confirmed callers):\n{sem_str}")

        if sections:
            sig_note = f" (new signature: {res['new_signature']})" if res.get("new_signature") else ""
            dep_contexts.append(f"Symbol '{sym}'{sig_note} in {ext} files:\n" + "\n\n".join(sections))
        else:
            dep_contexts.append(f"Symbol '{sym}' in {ext} files: no confirmed definition or caller references found in the indexed codebase")

    return dep_contexts, len(tasks)
