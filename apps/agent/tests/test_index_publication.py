import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rag

class Index:
    def __init__(self):
        self.data = {}
        self.fail = False
    def fetch(self, ids, namespace):
        return SimpleNamespace(vectors={i: self.data[namespace][i] for i in ids if i in self.data.get(namespace, {})})
    def upsert(self, vectors, namespace):
        if self.fail and namespace != '__index_catalog':
            raise RuntimeError('upload failed')
        for v in vectors:
            self.data.setdefault(namespace, {})[v['id']] = SimpleNamespace(**v)

class PublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_deletion_and_failed_publication(self):
        idx = Index()
        client = SimpleNamespace(Index=lambda _: idx)
        with tempfile.TemporaryDirectory() as root, patch.object(rag, 'get_pinecone', return_value=client), patch.object(rag, 'embed_text', new_callable=AsyncMock, return_value=[1.0]*384) as embed:
            a = Path(root)/'a.py'; a.write_text('def a():\n    return 1\n')
            b = Path(root)/'b.py'; b.write_text('def b():\n    return 2\n')
            first = await rag.index_repository(root, 'example__repo')
            self.assertEqual(first['embedded'], 2)
            b.unlink()
            second = await rag.index_repository(root, 'example__repo')
            self.assertEqual(second['embedded'], 0)
            self.assertEqual(second['reused'], 1)
            self.assertEqual(list(idx.data[second['generation']]), ['a.py:0'])
            self.assertEqual(embed.await_count, 2)
            a.write_text('def a():\n    return 3\n'); idx.fail = True
            with self.assertRaises(RuntimeError):
                await rag.index_repository(root, 'example__repo')
            self.assertEqual(rag.active_namespace(idx, 'example__repo'), second['generation'])
