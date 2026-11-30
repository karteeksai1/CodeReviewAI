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


def detect_signature_changes(path: str, patch: str) -> list[str]:
    lang = get_file_language(path)
    if not lang:
        return []
    removed_defs = {}
    added_defs = {}
    lines = patch.splitlines()
    for line in lines:
        if line.startswith("---") or line.startswith("+++"):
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
    for symbol, old_def in removed_defs.items():
        if symbol in added_defs:
            if old_def != added_defs[symbol]:
                changed.append(symbol)
        else:
            changed.append(symbol)
    return changed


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


def chunk_text(text, max_chars=1800, overlap=250):
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        yield text[start:end]
        if end == len(text):
            break
        start = max(0, end - overlap)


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
        for index, chunk in enumerate(chunk_text(text)):
            chunk_with_path = f"File: {rel_path}\n{chunk}"
            vectors.append({
                "id": f"{rel_path}:{index}".replace("/", "__"),
                "values": await embed_text(chunk_with_path),
                "metadata": {"path": rel_path, "chunk_index": index, "bm25_terms": tokenize(chunk_with_path)[:300], "text": chunk_with_path[:3500], "extension": ext},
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


def _rerank_with_bm25(matches, query: str, limit: int) -> list[dict]:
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

    ranked = sorted(zip(matches, combined_scores), key=lambda pair: pair[1], reverse=True)[:limit]
    return [
        {
            "path": (match.metadata or {}).get("path"),
            "text": ((match.metadata or {}).get("text", "") or "")[:600],
            "score": score,
        }
        for match, score in ranked
    ]


async def retrieve_context(namespace, query, limit=3, extension=None):
    namespace = normalize_namespace(namespace)
    client = get_pinecone()
    if not client:
        return []
    await increment_rag_calls()
    success = False
    try:
        query_kwargs = {
            "namespace": namespace,
            "vector": await embed_text(query),
            "top_k": max(limit * 5, 20),
            "include_metadata": True,
        }
        if extension:
            query_kwargs["filter"] = {"extension": {"$eq": extension}}
        result = client.Index(os.getenv("PINECONE_INDEX")).query(**query_kwargs)
        success = True
        return _rerank_with_bm25(result.matches, query, limit)
    except Exception:
        return []
    finally:
        await decrement_rag_calls(success)
