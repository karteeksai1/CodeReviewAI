import ast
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


def _parse_python_symbols(rel_path: str, text: str) -> dict:
    """Parse Python AST for function/class definitions, imports, and call sites."""
    definitions = []
    imported_symbols = []
    calls = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"definitions": definitions, "imported_symbols": imported_symbols, "calls": calls}

    lines = text.splitlines()

    def _visit(node, enclosing=""):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = getattr(node, "end_lineno", start)
            sig = lines[start - 1].strip() if 1 <= start <= len(lines) else f"def {node.name}(...)"
            definitions.append({
                "name": node.name,
                "signature": sig,
                "file": rel_path,
                "enclosing": enclosing or Path(rel_path).stem,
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
            definitions.append({
                "name": node.name,
                "signature": sig,
                "file": rel_path,
                "enclosing": enclosing or Path(rel_path).stem,
                "start_line": start,
                "end_line": end,
            })
            next_enclosing = f"{enclosing}.{node.name}" if enclosing else node.name
            for child in ast.iter_child_nodes(node):
                _visit(child, next_enclosing)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_symbols.append(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_symbols.append(node.module.split(".")[-1])
            for alias in node.names:
                if alias.name != "*":
                    imported_symbols.append(alias.asname or alias.name)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.append((node.lineno, node.func.id))
            elif isinstance(node.func, ast.Attribute):
                calls.append((node.lineno, node.func.attr))
        for child in ast.iter_child_nodes(node):
            _visit(child, enclosing)

    _visit(tree)
    return {
        "definitions": definitions,
        "imported_symbols": list(dict.fromkeys(imported_symbols)),
        "calls": calls,
    }


def _parse_js_ts_symbols(rel_path: str, text: str) -> dict:
    """Extract JS/TS definitions, imports, and call sites with line ranges."""
    definitions = []
    imported_symbols = []
    calls = []
    lines = text.splitlines()
    module_stem = Path(rel_path).stem

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        m_imp = re.match(r"import\s+(?:\{([^}]+)\}|([a-zA-Z_][a-zA-Z0-9_]*)|\*\s+as\s+([a-zA-Z_][a-zA-Z0-9_]*))\s+from\s+['\"]([^'\"]+)['\"]", stripped)
        if m_imp:
            if m_imp.group(1):
                for part in m_imp.group(1).split(","):
                    sym = part.strip().split(" as ")[-1].strip()
                    if sym:
                        imported_symbols.append(sym)
            if m_imp.group(2):
                imported_symbols.append(m_imp.group(2))
            if m_imp.group(3):
                imported_symbols.append(m_imp.group(3))
            imported_symbols.append(Path(m_imp.group(4)).stem)

        sym = extract_symbol_name(raw_line, "javascript/typescript")
        if sym:
            definitions.append({
                "name": sym,
                "signature": stripped,
                "file": rel_path,
                "enclosing": module_stem,
                "start_line": line_no,
                "end_line": min(len(lines), line_no + 25),
            })

        for m_call in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", raw_line):
            callee = m_call.group(1)
            if callee not in JS_KEYWORDS and callee != sym:
                calls.append((line_no, callee))

    return {
        "definitions": definitions,
        "imported_symbols": list(dict.fromkeys(imported_symbols)),
        "calls": calls,
    }


def parse_file_symbols_and_refs(rel_path: str, text: str) -> dict:
    lang = get_file_language(rel_path)
    if lang == "python":
        return _parse_python_symbols(rel_path, text)
    if lang == "javascript/typescript":
        return _parse_js_ts_symbols(rel_path, text)
    return {"definitions": [], "imported_symbols": [], "calls": []}


def parse_changed_symbols(path: str, patch: str) -> list[dict]:
    """Parse a diff patch to identify changed/removed symbols and their new signatures."""
    lang = get_file_language(path)
    if not lang or not patch:
        return []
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
    seen = set()
    for symbol, old_def in removed_defs.items():
        if symbol in added_defs:
            if old_def != added_defs[symbol]:
                changed.append({
                    "name": symbol,
                    "old_signature": old_def,
                    "new_signature": added_defs[symbol],
                    "change_type": "modified",
                })
                seen.add(symbol)
        else:
            changed.append({
                "name": symbol,
                "old_signature": old_def,
                "new_signature": None,
                "change_type": "removed",
            })
            seen.add(symbol)

    for symbol in hunk_symbols:
        if symbol not in seen:
            changed.append({
                "name": symbol,
                "old_signature": None,
                "new_signature": added_defs.get(symbol),
                "change_type": "body_modified",
            })
            seen.add(symbol)

    return changed


def detect_signature_changes(path: str, patch: str) -> list[str]:
    return [item["name"] for item in parse_changed_symbols(path, patch)]


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in re.findall(r"[a-zA-Z0-9_]+", text)]



def embedding_dimensions() -> int:
    return int(os.getenv("EMBEDDING_DIMENSIONS", "384"))


async def embed_text(text: str) -> list[float]:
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


async def index_repository(repo_path, namespace):
    namespace = normalize_namespace(namespace)
    local_path = repo_path
    if "/" in repo_path and not os.path.isabs(repo_path) and not repo_path.startswith("."):
        local_path = os.path.join(os.path.dirname(__file__), "repos", repo_path)
        if not os.path.exists(local_path):
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            subprocess.run(["git", "clone", f"https://github.com/{repo_path}.git", local_path], check=True)
        else:
            try:
                subprocess.run(["git", "-C", local_path, "pull"], check=False)
            except Exception:
                pass
    vectors = []
    for source_file in iter_source_files(local_path):
        rel_path = str(Path(source_file).relative_to(local_path))
        text = source_file.read_text(encoding="utf8", errors="ignore")
        ext = Path(source_file).suffix.lower()
        parsed = parse_file_symbols_and_refs(rel_path, text)
        imported_symbols = parsed["imported_symbols"][:50]
        for index, (chunk, start_line, end_line) in enumerate(chunk_text_with_lines(text)):
            chunk_with_path = f"File: {rel_path}\n{chunk}"
            overlapping_defs = [
                d for d in parsed["definitions"]
                if d["start_line"] <= end_line and d["end_line"] >= start_line
            ]
            defined_symbols = list(dict.fromkeys(d["name"] for d in overlapping_defs))[:30]
            symbol_signatures = [f"{d['name']}: {d['signature']}" for d in overlapping_defs[:10]]
            enclosing_symbols = list(dict.fromkeys(d["enclosing"] for d in overlapping_defs if d.get("enclosing")))[:15]
            called_symbols = list(dict.fromkeys(
                callee for line_no, callee in parsed["calls"]
                if start_line <= line_no <= end_line
            ))[:60]
            vectors.append({
                "id": f"{rel_path}:{index}".replace("/", "__"),
                "values": await embed_text(chunk_with_path),
                "metadata": {
                    "path": rel_path,
                    "chunk_index": index,
                    "start_line": start_line,
                    "end_line": end_line,
                    "defined_symbols": defined_symbols,
                    "symbol_signatures": symbol_signatures,
                    "enclosing_symbols": enclosing_symbols,
                    "imported_symbols": imported_symbols,
                    "called_symbols": called_symbols,
                    "bm25_terms": tokenize(chunk_with_path)[:300],
                    "text": chunk_with_path[:3500],
                    "extension": ext,
                },
            })
    client = get_pinecone()
    if client and vectors:
        idx = client.Index(os.getenv("PINECONE_INDEX"))
        try:
            idx.delete(delete_all=True, namespace=namespace)
        except Exception:
            pass
        for i in range(0, len(vectors), 100):
            batch = vectors[i:i+100]
            try:
                idx.upsert(vectors=batch, namespace=namespace)
            except Exception:
                pass
    return {"namespace": namespace, "chunks": len(vectors), "pinecone": bool(client)}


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
        "symbol_signatures": meta.get("symbol_signatures") or [],
        "imported_symbols": meta.get("imported_symbols") or [],
        "called_symbols": meta.get("called_symbols") or [],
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


def _is_confirmed_caller(match_dict: dict, symbol: str, source_stem: str) -> bool:
    text = match_dict.get("text", "")
    # Require an exact word-boundary call or import of the symbol (never substring matches like calculateTotalWithTax).
    if re.search(rf"\b{re.escape(symbol)}\s*\(", text):
        return True
    imported = match_dict.get("imported_symbols") or []
    if symbol in imported or (source_stem and source_stem in imported):
        return bool(re.search(rf"\b{re.escape(symbol)}\b", text))
    return False


async def retrieve_symbol_references(namespace, symbol_info: dict, extension=None, source_path=None, limit=3) -> dict:
    """Retrieve exact symbol definitions and confirmed callers first; keep vector search as optional supporting context."""
    symbol = symbol_info.get("name", "")
    new_signature = symbol_info.get("new_signature")
    namespace = normalize_namespace(namespace)
    empty = {
        "symbol": symbol,
        "new_signature": new_signature,
        "exact_definitions": [],
        "confirmed_callers": [],
        "semantic_candidates": [],
    }
    client = get_pinecone()
    if not client or not symbol:
        return empty

    await increment_rag_calls()
    success = False
    try:
        idx = client.Index(os.getenv("PINECONE_INDEX"))
        query_text = f"{symbol} {new_signature or ''}".strip()
        query_vector = await embed_text(query_text)
        source_stem = Path(source_path).stem if source_path else ""

        def_filter = {"defined_symbols": {"$in": [symbol]}}
        call_filter = {"called_symbols": {"$in": [symbol]}}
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
            if symbol in ((m.metadata or {}).get("defined_symbols") or [])
        ][:limit]

        raw_callers = [
            _format_match(m, float(getattr(m, "score", 0.0) or 0.0))
            for m in call_res.matches
        ]
        confirmed_callers = [
            c for c in raw_callers
            if _is_confirmed_caller(c, symbol, source_stem)
            and not (c.get("path") == source_path and symbol in (c.get("defined_symbols") or []))
        ]
        # Rank callers that explicitly import the symbol or source module first.
        confirmed_callers.sort(
            key=lambda c: (
                1 if (symbol in (c.get("imported_symbols") or []) or (source_stem and source_stem in (c.get("imported_symbols") or []))) else 0,
                c.get("score", 0.0),
            ),
            reverse=True,
        )
        confirmed_callers = confirmed_callers[:limit]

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
            "new_signature": new_signature,
            "exact_definitions": exact_definitions,
            "confirmed_callers": confirmed_callers,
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
        changed_syms = parse_changed_symbols(path, file.get("patch", ""))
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
