#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""read_supervisor 的单元测试（标准库 unittest，无需额外依赖）。"""

import unittest

import read_supervisor as rs

TARGET = "paper.txt"
LINES = [
    "This is the title",
    "foo appears here first",
    "methodology section",
    "experiments and results",
    "another section",
    "baseline numbers here",
    "foo appears again",
    "conclusion remarks",
    "future work",
    "references list",
]
L = len(LINES)


def parse(raw):
    return rs.parse_one(raw, TARGET, L, LINES)


class TestParsing(unittest.TestCase):
    def test_cat_full(self):
        pc = parse("cat paper.txt")
        self.assertEqual(pc.method, "cat")
        self.assertEqual(pc.ranges, [(1, L)])

    def test_head(self):
        pc = parse("head -3 paper.txt")
        self.assertEqual(pc.ranges, [(1, 3)])
        pc = parse("head -n 5 paper.txt")
        self.assertEqual(pc.ranges, [(1, 5)])

    def test_tail(self):
        pc = parse("tail -3 paper.txt")
        self.assertEqual(pc.ranges, [(8, 10)])
        pc = parse("tail -n +8 paper.txt")
        self.assertEqual(pc.ranges, [(8, 10)])

    def test_sed_range(self):
        pc = parse("sed -n '4,6p' paper.txt")
        self.assertEqual(pc.ranges, [(4, 6)])

    def test_sed_delete(self):
        pc = parse("sed '1,3d' paper.txt")
        self.assertEqual(pc.ranges, [(4, 10)])

    def test_awk_range(self):
        pc = parse("awk 'NR>=5 && NR<=8' paper.txt")
        self.assertEqual(pc.ranges, [(5, 8)])

    def test_grep_hits(self):
        pc = parse("grep -n foo paper.txt")
        self.assertEqual(pc.ranges, [(2, 2), (7, 7)])

    def test_grep_context(self):
        pc = parse("grep -C 1 foo paper.txt")
        self.assertEqual(pc.ranges, [(1, 3), (6, 8)])

    def test_grep_count_is_meta(self):
        pc = parse("grep -c foo paper.txt")
        self.assertEqual(pc.method, "meta")

    def test_grep_list_is_meta(self):
        pc = parse("grep -l foo paper.txt")
        self.assertEqual(pc.method, "meta")

    def test_wc_is_meta(self):
        pc = parse("wc -l paper.txt")
        self.assertEqual(pc.method, "meta")

    def test_pipeline_head(self):
        pc = parse("cat paper.txt | head -5")
        self.assertEqual(pc.ranges, [(1, 5)])

    def test_pipeline_tail(self):
        pc = parse("cat paper.txt | tail -2")
        self.assertEqual(pc.ranges, [(9, 10)])

    def test_pipeline_wc_downgrades_to_meta(self):
        pc = parse("cat paper.txt | wc -l")
        self.assertEqual(pc.method, "meta")

    def test_pipeline_grep(self):
        pc = parse("cat paper.txt | grep foo")
        self.assertEqual(pc.ranges, [(2, 2), (7, 7)])

    def test_python_slice(self):
        pc = parse("python3 -c \"print(open('paper.txt').readlines()[3:6])\"")
        self.assertTrue(pc.uncertain)
        self.assertEqual(pc.ranges, [(4, 6)])

    def test_python_char_slice_uncertain(self):
        pc = parse("python3 -c \"print(open('paper.txt').read()[:200])\"")
        self.assertTrue(pc.uncertain)
        self.assertEqual(pc.ranges, [])

    def test_less_uncertain(self):
        pc = parse("less paper.txt")
        self.assertTrue(pc.uncertain)
        self.assertEqual(pc.ranges, [])

    def test_not_mentioning_target(self):
        pc = parse("echo hello")
        self.assertEqual(pc.method, "none")

    def test_zsh_history_prefix(self):
        pc = parse(": 1700000000:0;cat paper.txt")
        self.assertEqual(pc.method, "cat")

    def test_absolute_path(self):
        pc = parse("cat /workspace/example/paper.txt")
        self.assertEqual(pc.method, "cat")
        self.assertEqual(pc.ranges, [(1, L)])

    def test_absolute_path_grep(self):
        pc = parse("grep -n foo /workspace/example/paper.txt")
        self.assertEqual(pc.ranges, [(2, 2), (7, 7)])

    def test_relative_path(self):
        pc = parse("head -5 ./paper.txt")
        self.assertEqual(pc.ranges, [(1, 5)])


class TestCoverage(unittest.TestCase):
    def test_coverage_stats(self):
        cmds = [
            "head -3 paper.txt",
            "tail -2 paper.txt",
            "grep -n foo paper.txt",
        ]
        parsed = []
        for i, c in enumerate(cmds, 1):
            pc = parse(c)
            pc.idx = i
            parsed.append(pc)
        read_count, first_source, stats = rs.build_coverage(parsed, L)
        # 1-3, 9-10, 2, 7 -> {1,2,3,7,9,10} = 6 行
        self.assertEqual(stats["read"], 6)
        self.assertAlmostEqual(stats["coverage"], 6 / L)
        # 片段：1-3, 7, 9-10
        self.assertEqual(stats["segments"], [(1, 3), (7, 7), (9, 10)])

    def test_meta_does_not_count_as_read(self):
        cmds = ["cat paper.txt", "wc -l paper.txt"]
        parsed = []
        for i, c in enumerate(cmds, 1):
            pc = parse(c)
            pc.idx = i
            parsed.append(pc)
        _, _, stats = rs.build_coverage(parsed, L)
        self.assertEqual(stats["read"], L)
        self.assertEqual(stats["n_meta"], 1)


class TestHelpers(unittest.TestCase):
    def test_merge_intervals(self):
        self.assertEqual(rs.merge_intervals([(1, 2), (3, 4)]), [(1, 4)])
        self.assertEqual(rs.merge_intervals([(3, 4), (1, 2)]), [(1, 4)])
        self.assertEqual(rs.merge_intervals([(1, 1), (3, 3), (2, 2)]), [(1, 3)])

    def test_complement(self):
        self.assertEqual(rs._complement([(2, 3)], 5), [(1, 1), (4, 5)])

    def test_load_text_txt(self):
        import tempfile, os
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("a\nb\nc\n")
            path = f.name
        try:
            lines, n, desc = rs.load_text(path)
            self.assertEqual(n, 3)
            self.assertEqual(lines, ["a", "b", "c"])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
