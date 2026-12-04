"""DocsScanner against docs_repo: documents, labels, citations and replacements; and the CLI around it."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from croqui import cli
from croqui.adapters import ADAPTERS, DOCS_STACK, detect_stacks
from croqui.adapters.docs_md import DocsScanner, label_key
from croqui.context import build, render, render_node
from croqui.model import Graph
from croqui.tables import build_registry

FIXTURES = Path(__file__).parent / "fixtures"
DOCS = FIXTURES / "docs_repo"


def scan(root: Path) -> tuple[dict, DocsScanner]:
    graph = Graph({"name": root.name})
    scanner = DocsScanner(root, graph, build_registry(root))
    scanner.scan()
    return graph.to_dict(), scanner


def edges(graph: dict, kind: str | None = None) -> set[tuple[str, str]]:
    return {(e["from"], e["to"]) for e in graph["edges"] if kind is None or e["kind"] == kind}


class DetectTest(unittest.TestCase):
    def test_markdown_repository_is_docs(self) -> None:
        self.assertTrue(DocsScanner.detect(DOCS))
        self.assertEqual(detect_stacks(DOCS), [])  # never listed with the API stacks

    def test_code_project_is_not(self) -> None:
        self.assertFalse(DocsScanner.detect(FIXTURES / "py_cli"))

    def test_label_key_ignores_zero_padding(self) -> None:
        self.assertEqual(label_key("D-05"), label_key("D-5"))


class ScanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.graph, cls.scanner = scan(DOCS)
        cls.nodes = {n["id"]: n for n in cls.graph["nodes"]}

    def test_documents_by_folder_without_the_symlink(self) -> None:
        docs = {n["meta"]["path"]: n for n in self.graph["nodes"] if n["kind"] == "doc"}
        self.assertEqual(sorted(docs), [
            "README.md", "archive/velho.md", "decisoes/registro.md",
            "pareceres/parecer.md", "planos/README.md", "planos/plano.md",
        ])
        self.assertEqual(docs["planos/plano.md"]["group"], "planos")
        self.assertEqual(docs["README.md"]["group"], "(raiz)")
        self.assertEqual(docs["decisoes/registro.md"]["label"], "Livro de decisões")
        self.assertEqual(docs["planos/plano.md"]["meta"]["sections"], ["Passos"])

    def test_a_document_nobody_links_is_still_on_the_map(self) -> None:
        self.assertIn("doc:archive/velho.md", self.nodes)

    def test_labels_come_from_the_document_that_defines_the_series(self) -> None:
        labels = sorted(n["label"] for n in self.graph["nodes"] if n["kind"] == "label")
        self.assertEqual(labels, ["D-01", "D-02", "D-03", "P-1", "P-2"])
        d2 = self.nodes["label:D-02"]["meta"]
        # The review quotes D-02 in a table of its own; the log, which defines three, owns it.
        self.assertEqual(d2["source"], "decisoes/registro.md:17")
        self.assertEqual((d2["date"], d2["who"]), ("2026-01-02", "Ana"))
        self.assertEqual(d2["summary"], "Fila única")
        self.assertEqual(d2["section"], "2. Decisões")
        self.assertIn(("doc:pareceres/parecer.md", "label:D-02"), edges(self.graph, "cita"))

    def test_citations_normalise_numbers_and_skip_code_fences(self) -> None:
        cites = edges(self.graph, "cita")
        self.assertIn(("doc:planos/plano.md", "label:D-03"), cites)        # written "D-3"
        self.assertNotIn(("doc:planos/plano.md", "label:D-02"), cites)     # only inside a fence
        self.assertIn(("label:D-02", "label:D-01"), cites)                 # a row cites as its label

    def test_full_and_partial_replacement(self) -> None:
        self.assertIn(("label:D-03", "label:D-01"), edges(self.graph, "substitui"))
        d1 = self.nodes["label:D-01"]["meta"]
        self.assertTrue(d1["superseded"])
        self.assertEqual(d1["superseded_by"], ["D-03"])
        p2 = self.nodes["label:P-2"]["meta"]
        self.assertNotIn("superseded", p2)  # only the bucket was replaced
        self.assertEqual(p2["partly_replaced_by"], ["D-02"])

    def test_links_and_path_mentions(self) -> None:
        links = edges(self.graph, "link")
        self.assertIn(("doc:README.md", "doc:decisoes/registro.md"), links)
        self.assertIn(("doc:README.md", "doc:planos/plano.md"), links)       # with an #anchor
        self.assertIn(("doc:README.md", "doc:planos/README.md"), links)      # a folder: its README
        self.assertIn(("doc:planos/plano.md", "doc:decisoes/registro.md"), links)  # `path` in prose
        self.assertNotIn(("doc:planos/plano.md", "doc:README.md"), links)    # a bare `README.md`

    def test_undefined_label_of_a_known_series_is_reported(self) -> None:
        self.assertEqual(len(self.scanner.warnings), 1)
        self.assertEqual(self.scanner.warnings[0], "1 rótulo citado e não definido: D-99 (planos/plano.md:7)")


class ContextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.graph, _ = scan(DOCS)

    def test_digest_lists_documents_and_labels(self) -> None:
        text = render(build(DOCS, self.graph))
        self.assertIn("- `planos/plano.md` — Plano de execução", text)
        self.assertIn("**D-01** (2026-01-01 · Ana)", text)
        self.assertIn("**substituído por D-03**", text)
        self.assertIn("em parte por D-02", text)
        self.assertNotIn("como escrever aqui", text)

    def test_node_says_it_was_replaced_before_anything_else(self) -> None:
        text = render_node(self.graph, DOCS, "D-01")
        self.assertIn("**Substituído por D-03: não vale mais.**", text.split("definido em")[0])
        self.assertIn("## citado por", text)
        self.assertIn("- D-03 (substitui)", text)

    def test_node_by_path(self) -> None:
        text = render_node(self.graph, DOCS, "planos/plano.md")
        self.assertTrue(text.startswith("# Plano de execução\ndocumento"))
        self.assertIn("arquivo `planos/plano.md`", text)


class CliTest(unittest.TestCase):
    def test_scan_detects_docs_and_writes_nothing_else(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "docs_repo"
            shutil.copytree(DOCS, root, symlinks=True)
            args = argparse.Namespace(path=str(root), stack=None, openapi=None, no_docs=False, no_migrate=True)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = cli.cmd_scan(args)
            graph = json.loads((root / ".croqui" / "graph.json").read_text(encoding="utf-8"))
            created = sorted(p.name for p in root.iterdir())
        self.assertEqual(code, 0)
        self.assertEqual(graph["project"]["stack"], DOCS_STACK)
        self.assertIn("6 documentos · 5 rótulos", err.getvalue())
        self.assertEqual({n["kind"] for n in graph["nodes"]}, {"doc", "label"})  # no module for build.py
        self.assertNotIn("modeling", graph)
        # A documentation repository is not seeded with croqui's own prd/ and uml/.
        self.assertEqual(created, [".croqui", "AGENTS.md", "README.md", "archive", "build.py",
                                   "decisoes", "pareceres", "planos"])

    def test_registered(self) -> None:
        self.assertIs(ADAPTERS[DOCS_STACK], DocsScanner)


if __name__ == "__main__":
    unittest.main()
