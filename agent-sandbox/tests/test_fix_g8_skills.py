"""G8-skills: fixes in the personal-slides and research-latex skill scripts and skill texts."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile

os.environ.setdefault("AGENTRUN_BACKEND", "slurm")  # these tests describe the Slurm backend (agentrun backend)

from test_personal_slides import FIXTURES, SLIDES, UV  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "common/skills"
LATEX_CLI = SKILLS / "research-latex/scripts/research_latex.py"

spec = importlib.util.spec_from_file_location("research_latex_g8", LATEX_CLI)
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

    def test_failed_plan_keeps_the_previous_build_and_leaves_no_clones(self):
        library = self.work / "lib"
        deck = next(iter(self.ingest(library)["decks"]))
        out = self.work / "out" / "talk.pptx"
        good = self.work / "good.json"
        good.write_text(json.dumps({"slides": [{"from": f"{deck}:2", "fill": {"ph:0": "新しい主張"}}]},
                                   ensure_ascii=False))
        self.slides("build", "--library", library, "--plan", good, "--out", out, "--no-render")
        before = digest(out)
        bad = self.work / "bad.json"
        bad.write_text(json.dumps({"slides": [{"from": f"{deck}:2", "fill": {"ph:0": "x", "ph:99": "y"}}]}))
        result = self.slides("build", "--library", library, "--plan", bad, "--out", out, "--no-render",
                             check=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("slide 1:", result.stderr)
        self.assertEqual(digest(out), before)  # the previous good build is still there
        self.assertEqual(sorted(p.name for p in out.parent.iterdir()), ["talk-report.md", "talk.pptx"])
        # A first build that fails leaves nothing at OUT: no deck of unfilled past slides.
        fresh = self.work / "fresh" / "new.pptx"
        result = self.slides("build", "--library", library, "--plan", bad, "--out", fresh, "--no-render",
                             check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(list(fresh.parent.iterdir()), [])

    def test_build_output_gets_the_mode_a_plain_write_would_give(self):
        library = self.work / "lib"
        deck = next(iter(self.ingest(library)["decks"]))
        plan = self.work / "plan.json"
        plan.write_text(json.dumps({"slides": [{"from": f"{deck}:2"}]}))
        out = self.work / "shared" / "talk.pptx"
        mask = os.umask(0o022)
        try:
            self.slides("build", "--library", library, "--plan", plan, "--out", out, "--no-render")
        finally:
            os.umask(mask)
        self.assertEqual(out.stat().st_mode & 0o777, 0o644)  # 0666 less the umask, not mkstemp's 0600
        out.chmod(0o664)  # a rebuild keeps the mode the previous OUT had
        self.slides("build", "--library", library, "--plan", plan, "--out", out, "--no-render")
        self.assertEqual(out.stat().st_mode & 0o777, 0o664)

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
        # Libraries that stored a .potx unchanged before this fix still open.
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

    def test_raw_reads_binary_parts_and_files_without_a_library(self):
        deck = self.root / "decks" / "talk 2025.pptx"
        with zipfile.ZipFile(deck) as archive:
            image = next(n for n in archive.namelist() if n.startswith("ppt/media/"))
            size = archive.getinfo(image).file_size
        result = self.slides("raw", "--file", deck, "--number", 2, "--part", image)
        self.assertIn("===== ppt/slides/slide2.xml", result.stdout)
        self.assertIn(f"===== {image}\n<binary part, {size} bytes>", result.stdout)
        result = self.slides("raw", "DECK:1", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("needs --library", result.stderr)

    def test_folder_ingest_skips_the_library_and_built_decks(self):
        source = self.work / "slides"
        (source / "past").mkdir(parents=True)
        shutil.copyfile(self.root / "decks" / "talk 2025.pptx", source / "past" / "talk.pptx")
        library = source / "lib"
        deck = next(iter(self.ingest(library, source / "past")["decks"]))
        plan = self.work / "plan.json"
        plan.write_text(json.dumps({"slides": [{"from": f"{deck}:2", "fill": {"ph:0": "生成した表紙"}}]},
                                   ensure_ascii=False))
        built = source / "new" / "made.pptx"
        self.slides("build", "--library", library, "--plan", plan, "--out", built, "--no-render")
        result = self.slides("ingest", "--library", library, source, "--no-render")
        meta = json.loads((library / "library.json").read_text())
        self.assertEqual(list(meta["decks"]), [deck], result.stdout)
        self.assertIn(f"[skip] {built}: built by this skill", result.stdout)
        self.assertIn(f"[skip] {library / 'template.pptx'}: inside the library itself", result.stdout)
        # Naming a built deck explicitly still ingests it.
        self.slides("ingest", "--library", library, built, "--no-render")
        self.assertEqual(len(json.loads((library / "library.json").read_text())["decks"]), 2)

    def test_find_filters_by_every_kind_it_reports(self):
        library = self.work / "lib"
        deck = next(iter(self.ingest(library)["decks"]))
        found = json.loads(self.slides("find", "--library", library, "--has", "equation").stdout)
        self.assertEqual([item["slide"] for item in found], [f"{deck}:2"])
        self.assertIn("equation", found[0]["contains"])
        for kind in ("smartart", "connector"):
            self.assertEqual(json.loads(self.slides("find", "--library", library, "--has", kind).stdout), [])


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

    def crosscheck(self, *args):
        lines = ["PWD " + str(self.project), "INPUT ./main.tex", "INPUT ./results.tex"]
        (self.project / "build/main.fls").write_text("\n".join(lines) + "\n")
        result = subprocess.run([sys.executable, str(LATEX_CLI), "crosscheck", *args, "--project",
                                 str(self.project)], capture_output=True, text=True, timeout=120, check=False)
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

    def test_abstract_on_one_line_or_closed_at_a_line_end(self):
        self.write("results.tex", r"""
            \section{Results}
            精度は 0.95 であった。
            """)
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
            \begin{abstract} 精度は 0.95、件数は 12 であった。\end{abstract}
            \input{results.tex}
            \end{document}
            """)
        out = self.crosscheck()
        self.assertIn("main.tex:3-3: 2 number(s), 1 not found elsewhere", out)
        self.assertIn("main.tex:3: 12\n", out)
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
              \begin{abstract}
            精度は 0.95 であった。
            件数は 12 であった。\end{abstract}
            % \end{abstract} in a comment does not count
            \input{results.tex}
            \end{document}
            """)
        out = self.crosscheck()
        self.assertIn("main.tex:3-5: 2 number(s), 1 not found elsewhere", out)
        # A commented-out abstract is not the summary; the markers still work.
        self.write("main.tex", r"""
            \documentclass{article}
            \begin{document}
            % \begin{abstract} old
            % research-latex: summary-begin
            件数は 12 であった。
            % research-latex: summary-end
            \input{results.tex}
            \end{document}
            """)
        out = self.crosscheck()
        self.assertIn("main.tex:4-6: 1 number(s), 1 not found elsewhere", out)


class SkillTextTests(unittest.TestCase):
    def test_uv_skill_recommends_only_uv_pip_commands_the_hook_allows(self):
        hook_path = ROOT / "common/hooks/check_pip_forbidden.py"
        hook_spec = importlib.util.spec_from_file_location("check_pip_forbidden_g8", hook_path)
        hook = importlib.util.module_from_spec(hook_spec)
        sys.path.insert(0, str(hook_path.parent))  # the hook imports its sibling shell_words.py
        try:
            hook_spec.loader.exec_module(hook)
        finally:
            sys.path.remove(str(hook_path.parent))
        text = (SKILLS / "uv/SKILL.md").read_text()
        commands = []
        for block in re.findall(r"```bash\n(.*?)```", text, re.S):
            for line in block.splitlines():
                command = line.split("#")[0].split("→")[-1].strip()
                if command:
                    commands.append(command)
        offered = [c for c in commands if c.startswith("uv pip")]
        self.assertTrue(offered)
        for command in offered:
            self.assertFalse(hook._is_forbidden(command), command)
        self.assertIn("uv add -r", text)
        self.assertIn("--with-requirements", text)

    def test_pytest_skill_appends_to_an_artifact_instead_of_live_logs(self):
        text = (SKILLS / "pytest/SKILL.md").read_text()
        self.assertNotIn("/runs/live/", text)
        self.assertNotRegex(text, r"tee (?!-a)")
        contract = (SKILLS / "agentrun-contract/SKILL.md").read_text()
        self.assertNotIn("| `live/stdout.log`, `live/stderr.log` | agentrun | |", contract)

    def test_ruff_skill_states_the_real_default_rules(self):
        text = (SKILLS / "ruff/SKILL.md").read_text()
        self.assertIn("`E4`, `E7`, `E9` and `F`", text)
        self.assertNotIn("ruff format handles this automatically", text)


if __name__ == "__main__":
    unittest.main()
