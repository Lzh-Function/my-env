"""v1.0.1 G8-skills: fixes in the personal-slides and research-latex skill scripts.

- personal-slides: a failed re-read during `ingest` no longer deletes decks already in the library.
- personal-slides: a .potx template works for `layouts` and `build`, and a broken template is refused at ingest.
- research-latex: numbers followed by in/mm/cm/pt in prose are claims for crosscheck and verify.
"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile

from test_personal_slides import FIXTURES, SLIDES, UV

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "common/skills"
LATEX_CLI = SKILLS / "research-latex/scripts/research_latex.py"

spec = importlib.util.spec_from_file_location("research_latex_v101_g8", LATEX_CLI)
research_latex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(research_latex)

TEMPLATE_MAIN = b"application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
PRESENTATION_MAIN = b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def as_potx(source, target):
    """Save a .pptx as PowerPoint saves a template: only the main part's content type differs."""
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "[Content_Types].xml":
                assert PRESENTATION_MAIN in data
                data = data.replace(PRESENTATION_MAIN, TEMPLATE_MAIN)
            dst.writestr(item, data)


@unittest.skipUnless(shutil.which("uv"), "Requires uv to provide python-pptx")
class PersonalSlidesFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        try:
            subprocess.run([*UV, "-c", FIXTURES, str(cls.root)], check=True, capture_output=True, timeout=300)
        except subprocess.SubprocessError as error:
            raise unittest.SkipTest(f"python-pptx is unavailable: {error}") from error

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.root))

    def slides(self, *args, check=True):
        env = {k: v for k, v in os.environ.items() if k != "PERSONAL_SLIDES_LIBRARY"}
        result = subprocess.run([str(SLIDES), *map(str, args)], capture_output=True, text=True, timeout=300,
                                env=env)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def ingest(self, library, *decks, template=None):
        template = template or self.root / "template.pptx"
        self.slides("ingest", "--library", library, "--template", template,
                    *(decks or [self.root / "decks"]), "--no-render")
        return json.loads((library / "library.json").read_text())

    def test_failed_reread_keeps_decks_already_in_the_library(self):
        library = self.work / "lib"
        deck = next(iter(self.ingest(library)["decks"]))
        copy = library / "decks" / f"{deck}.pptx"
        model = library / "model" / f"{deck}.json"
        model_before = model.read_text()
        copy.write_bytes(b"not a zip: a passing I/O error or a reader bug")
        broken = self.work / "broken.pptx"
        broken.write_bytes(b"not a zip either")
        result = self.slides("ingest", "--library", library, "--reextract", broken, "--no-render")
        meta = json.loads((library / "library.json").read_text())
        self.assertIn(deck, meta["decks"], result.stdout)
        self.assertTrue(copy.exists())
        self.assertEqual(model.read_text(), model_before)
        self.assertIn(f"[warn] {deck}: reading it again failed", result.stdout)
        # A deck added by this run that cannot be read is still taken out again.
        self.assertRegex(result.stdout, r"\[fail\] broken-")
        self.assertEqual(list(meta["decks"]), [deck])
        self.assertEqual([p.name for p in (library / "decks").iterdir()], [f"{deck}.pptx"])

    def test_reader_upgrade_that_fails_on_a_deck_keeps_it(self):
        # The review's scenario: a newer MODEL_VERSION makes a plain `ingest` re-read every deck, and the
        # re-read fails on one of them.
        library = self.work / "lib"
        meta = self.ingest(library)
        deck = next(iter(meta["decks"]))
        entry = meta["decks"][deck]
        copy = library / "decks" / f"{deck}.pptx"
        good = copy.read_bytes()
        model = library / "model" / f"{deck}.json"
        old = json.loads(model.read_text())
        old["model_version"] = -1
        model.write_text(json.dumps(old))
        copy.write_bytes(b"unreadable for now")
        result = self.slides("ingest", "--library", library, "--no-render")
        self.assertIn(f"[warn] {deck}", result.stdout)
        self.assertNotIn("[fail]", result.stdout)
        self.assertEqual(json.loads((library / "library.json").read_text())["decks"][deck], entry)
        self.assertTrue(copy.exists())
        # Once the deck reads again, the next ingest brings its model up to date.
        copy.write_bytes(good)
        result = self.slides("ingest", "--library", library, "--no-render")
        self.assertIn(f"[reread] {deck}", result.stdout)
        self.assertNotEqual(json.loads(model.read_text())["model_version"], -1)

    def test_potx_template_works_for_layouts_and_build(self):
        potx = self.work / "lab.potx"
        as_potx(self.root / "template.pptx", potx)
        library = self.work / "lib"
        deck = next(iter(self.ingest(library, template=potx)["decks"]))
        with zipfile.ZipFile(library / "template.pptx") as stored:
            self.assertIn(PRESENTATION_MAIN, stored.read("[Content_Types].xml"))
        self.assertIn("Title and Content: ph:0=title", self.slides("layouts", "--library", library).stdout)
        plan = self.work / "plan.json"
        plan.write_text(json.dumps({"slides": [{"layout": "Title Only", "fill": {"ph:0": "まとめ"}},
                                               {"from": f"{deck}:2"}]}, ensure_ascii=False))
        out = self.work / "potx.pptx"
        self.slides("build", "--library", library, "--plan", plan, "--out", out, "--no-render")
        self.assertTrue(out.is_file())
        # Libraries that stored a .potx unchanged with v1.0.0 still open.
        shutil.copyfile(potx, library / "template.pptx")
        self.assertIn("Title Only", self.slides("layouts", "--library", library).stdout)
        self.slides("build", "--library", library, "--plan", plan, "--out", out, "--no-render")
        # A file that is not a PowerPoint package is refused at ingest and the old template stays.
        before = digest(library / "template.pptx")
        junk = self.work / "junk.potx"
        junk.write_bytes(b"junk")
        result = self.slides("ingest", "--library", library, "--template", junk, "--no-render", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot be opened as a PowerPoint file", result.stderr)
        self.assertEqual(digest(library / "template.pptx"), before)
        self.assertFalse((library / "template.pptx.tmp").exists())


class ResearchLatexFixTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="research latex ")
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "report"
        (self.project / "build").mkdir(parents=True)
        (self.project / "preamble.tex").write_text("% stub\n")

    def write(self, name, text):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")

    def run_cli(self, *args):
        lines = ["PWD " + str(self.project), "INPUT ./main.tex", "INPUT ./results.tex"]
        (self.project / "build/main.fls").write_text("\n".join(lines) + "\n")
        return subprocess.run([sys.executable, str(LATEX_CLI), *args, "--project", str(self.project)],
                              capture_output=True, text=True, timeout=120, check=False)

    def crosscheck(self, *args):
        result = self.run_cli("crosscheck", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_numbers_followed_by_unit_words_are_claims_in_prose(self):
        numbers = research_latex.numbers_in
        self.assertEqual(numbers("accuracy rose to 95 in the held-out set"), ["95"])
        self.assertEqual(numbers("a 5 mm crystal and a 2 cm gap"), ["5", "2"])
        self.assertEqual(numbers("crystals of 3 mm, 5 mm, and 7 mm"), ["3", "5", "7"])
        self.assertEqual(numbers("the margin was 12 pt wider"), ["12"])
        # Lengths where TeX takes them are layout, not claims.
        for layout in (r"\vspace{2mm}", r"\includegraphics[width=5cm]{a.png}", r"\rule{1pt}{2cm}",
                       r"\begin{tabular}{p{3cm}p{2cm}}", r"\kern2pt", r"\vskip 1em", r"\makebox[2cm]{}",
                       r"\\[2pt]", r"\begin{itemize}[leftmargin=2em, itemsep=1pt]", r"0.8\textwidth",
                       r"\setlength{\parindent}{0pt}", r"\hspace*{-3mm}"):
            self.assertEqual(numbers(layout), [], layout)
        self.assertEqual(numbers(r"\parbox{5cm}{the score was 7}"), ["7"])

    def test_numbers_after_equals_sign_followed_by_unit_words_are_claims(self):
        numbers = research_latex.numbers_in
        # A spaced unit after "=" that runs on into prose is a claim, not a key value.
        self.assertEqual(numbers("accuracy = 95 in the held-out set"), ["95"])
        self.assertEqual(numbers("p = 0.05 in all cases"), ["0.05"])
        self.assertEqual(numbers("n=5 in each group"), ["5"])
        self.assertEqual(numbers("a thickness d = 5 mm crystal"), ["5"])
        # Key values stay layout, with or without a space before the unit.
        for layout in (r"\geometry{margin = 2 cm}", r"\begin{itemize}[leftmargin = 2 em, itemsep=1pt]",
                       r"\setkeys{x}{skip = 6 pt plus 2 pt}", r"\hsize=5in", "width = 5 cm",
                       r"\abovedisplayskip = 6pt plus 2pt minus 1pt"):
            self.assertEqual(numbers(layout), [], layout)

    def test_tikz_coordinates_register_assignments_and_glue_are_layout(self):
        numbers = research_latex.numbers_in
        for layout in (r"\node at (2cm,1cm) {A};", r"\draw (2cm, 1cm) -- (30:1cm) -- ++(1cm,0) -- (1cm,2cm,3cm);",
                       r"\parskip 2pt", r"\parskip2pt", r"\topmargin -1in", r"\textwidth 16cm",
                       r"\abovedisplayskip=6pt plus 2pt", r"\belowdisplayskip=6pt plus 2pt minus 1pt",
                       r"\hskip 0pt plus 1fil", r"\itemsep=1pt plus 1pt"):
            self.assertEqual(numbers(layout), [], layout)
        # Numbers without units, and lengths in prose, still count.
        self.assertEqual(numbers(r"\draw (0,0) -- (1,2);"), ["0", "0", "1", "2"])
        self.assertEqual(numbers("sizes (5 mm, 7 mm), 5 mm plus 2 mm"), ["5", "7", "5", "2"])
        self.assertEqual(numbers(r"about $\approx 5$ mm and a gap (3mm) wide"), ["5", "3"])

    def test_crosscheck_does_not_take_layout_lengths_as_body_values(self):
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
            \begin{abstract}
            The crystal grew by 2 mm and the spot was 1 cm wide.
            \end{abstract}
            \input{results.tex}
            \end{document}
            """)
        self.write("results.tex", r"""
            \section{Results}
            \abovedisplayskip=6pt plus 2pt
            \tikz \node at (2cm,1cm) {A};
            The crystal grew by 3 mm and the spot was 4 cm wide.
            """)
        out = self.crosscheck()
        # The glue's "plus 2pt" and the coordinate (2cm,1cm) are layout and do not hide the stale 2 and 1.
        self.assertIn("main.tex:3-5: 2 number(s), 2 not found elsewhere", out)
        self.assertIn("main.tex:4: 2\n", out)
        self.assertIn("main.tex:4: 1\n", out)

    def test_crosscheck_sees_a_stale_value_written_with_in(self):
        # The review's scenario: the body was corrected to 93 / 4 mm, the abstract still says 95 / 5 mm.
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
            \begin{abstract}
            Accuracy rose to 95 in the held-out set with a 5 mm crystal.
            \end{abstract}
            \input{results.tex}
            \end{document}
            """)
        self.write("results.tex", r"""
            \section{Results}
            Accuracy rose to 93 in the held-out set with a 4 mm crystal.
            \vspace{5mm}
            """)
        out = self.crosscheck()
        # Both stale values are reported; the 5 of \vspace{5mm} is layout and does not hide the 5 mm.
        self.assertIn("main.tex:3-5: 2 number(s), 2 not found elsewhere", out)
        self.assertIn("main.tex:4: 95\n", out)
        self.assertIn("main.tex:4: 5\n", out)

    def test_verify_lists_unsourced_numbers_written_with_units(self):
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
            \input{results.tex}
            \end{document}
            """)
        self.write("results.tex", r"""
            \section{Results}
            Accuracy rose to 95 in the held-out set with a 5 mm crystal.
            \vspace{5mm}
            """)
        result = self.run_cli("verify")
        out = result.stdout + result.stderr
        self.assertIn("results.tex:2", out)
        self.assertIn("95", out)
        self.assertNotIn("results.tex:3", out)


if __name__ == "__main__":
    unittest.main()
