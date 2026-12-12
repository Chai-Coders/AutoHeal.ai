"""Guards that keep the documentation honest: numbers, links, configuration and attribution."""
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def tables(markdown: str) -> dict:
    """ {n: table text} for every '## Table n.' section of a generated results file. """
    found = {}
    for match in re.finditer(r"## Table (\d+)\..*?\n\n(\|.*?)(?:\n\n|\Z)", markdown, re.S):
        found[int(match.group(1))] = match.group(2).strip()
    return found


class ReadmeNumbersTests(unittest.TestCase):
    def test_every_quoted_benchmark_table_matches_the_generated_results(self):
        readme, results = read("README.md"), tables(read("docs", "results.md"))
        self.assertEqual(sorted(results), [3, 4, 5, 6, 7])
        for number, table in results.items():
            for line in table.splitlines():
                self.assertIn(line, readme, f"Table {number} row is stale in README.md: {line}")

    def test_the_live_table_matches_the_generated_live_results(self):
        readme, live = read("README.md"), tables(read("docs", "live-results.md"))
        self.assertEqual(sorted(live), [8, 10, 11])
        for number, table in live.items():
            for line in table.splitlines():
                self.assertIn(line, readme, f"Table {number} row is stale in README.md: {line}")

    def test_the_results_file_records_how_to_regenerate_it(self):
        text = read("docs", "results.md")
        self.assertIn("python -m benchmark.run --seed 42 --seeds 20 --report docs/results.md", text)
        self.assertIn("Reporting seed: 42", text)

    def test_headline_figures_quoted_in_the_prose_come_from_the_tables(self):
        readme, t4, t5 = read("README.md"), tables(read("docs", "results.md"))[4], tables(read("docs", "results.md"))[5]
        self.assertIn("| Projected compute cost (op-units) | 780 | 2220 | 1080 | 3420 |", t4)
        self.assertIn("3420 against 1080 op-units", readme)
        self.assertIn("0.87 ± 0.06 over 20 seeds", readme)
        self.assertIn("| Mean detection F1 (2 classes) | 0.87 +/- 0.06 | 0.76 | 0.96 |", t5)
        self.assertIn("**0.34 to 0.86 across seeds**", readme)
        self.assertIn("| Semantic precision | 0.60 +/- 0.16 | 0.34 | 0.86 |", t5)
        self.assertIn("12 of the 20 seeds", readme)
        self.assertIn("| Seeds where B2 flags the adversarial ramp | 12 of 20 |  |  |", t5)


class ReadmeStructureTests(unittest.TestCase):
    def test_links_and_images_resolve(self):
        readme = read("README.md")
        for target in set(re.findall(r"\]\((?!http|#|mailto)([^)\s]+)\)", readme)):
            self.assertTrue(os.path.exists(os.path.join(ROOT, target.lstrip("/"))), f"broken link: {target}")

    def test_internal_anchors_point_at_real_headings(self):
        readme = read("README.md")
        slugs = set()
        for heading in re.findall(r"^#{2,3} (.+)$", readme, re.M):
            slug = re.sub(r"[^\w\s-]", "", heading.lower()).strip().replace(" ", "-")
            slugs.add(slug)
        for anchor in re.findall(r"\]\(#([^)]+)\)", readme):
            self.assertIn(anchor, slugs, f"anchor #{anchor} has no heading")

    def test_the_sections_follow_the_paper_style_order(self):
        headings = re.findall(r"^## (\d+)\. ", read("README.md"), re.M)
        self.assertEqual(headings, [str(n) for n in range(1, 16)])

    def test_one_architecture_diagram(self):
        self.assertEqual(read("README.md").count("```mermaid"), 1)

    def test_no_unsupported_headline_claims(self):
        text = read("README.md").lower()
        for claim in ("zero downtime", "zero latency", "98.9%", "zero-latency"):
            self.assertNotIn(claim, text)

    def test_the_security_caveats_are_stated_plainly(self):
        readme = read("README.md")
        self.assertIn("is **not** an OS-level sandbox", readme)
        self.assertIn("This is scoping, not authentication", readme)
        self.assertIn("semantic fixes are never applied automatically", readme)


class ConfigurationDocsTests(unittest.TestCase):
    def test_every_environment_variable_the_code_reads_is_documented(self):
        pattern = re.compile(r'(?:os\.environ\.get|os\.getenv|os\.environ\[)\(?"([A-Z0-9_]+)"')
        used = set()
        for folder in ("backend", "benchmark", "harness"):
            for name in os.listdir(os.path.join(ROOT, folder)):
                if name.endswith(".py"):
                    used |= set(pattern.findall(read(folder, name)))
        readme = read("README.md")
        self.assertGreater(len(used), 10)
        for variable in sorted(used):
            self.assertIn(f"`{variable}`", readme, f"{variable} is read by the code but not documented")

    def test_env_example_lists_the_main_switches(self):
        example = read("backend", ".env.example")
        for variable in ("GEMINI_API_KEY", "GITHUB_TOKEN", "AUTOHEAL_AUTO_MERGE", "AUTOHEAL_DEMO_FALLBACK",
                         "AUTOHEAL_ROLLBACK_WINDOW_S", "TIER1_K", "TIER1_H", "TIER1_MU0", "TIER1_FIELDS"):
            self.assertIn(variable, example)


class AttributionTests(unittest.TestCase):
    def test_no_tool_attribution_in_tracked_text_files(self):
        banned = re.compile(r"co-authored-by|generated with \[?claude|anthropic\.com|claude\.com|\bclaude code\b", re.I)
        skipped = {".git", "node_modules", "venv", "__pycache__", "images", "runs", "results"}
        hits = []
        for folder, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in skipped]
            for name in files:
                if name.endswith((".png", ".jpg", ".db", ".pyc", ".lock", ".svg", ".ico")) or name == "test_docs.py":
                    continue
                path = os.path.join(folder, name)
                try:
                    text = open(path, encoding="utf-8").read()
                except (UnicodeDecodeError, OSError):
                    continue
                if banned.search(text):
                    hits.append(os.path.relpath(path, ROOT))
        self.assertEqual(hits, [])
        self.assertFalse(os.path.exists(os.path.join(ROOT, "CLAUDE.md")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, ".claude")))


if __name__ == "__main__":
    unittest.main()
