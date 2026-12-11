import csv
import os
import tempfile
import time
import unittest

from benchmark import bias, detectors, generator, metrics, multifield, run, tune
from benchmark.generator import TrueEvent

SIGMA = generator.SIGMA


class GeneratorTests(unittest.TestCase):
    def test_schedule_has_12_and_12_events_that_never_overlap(self):
        import random
        for seed in range(30):
            plan = generator.schedule(random.Random(seed))
            self.assertEqual(sum(c == "syntactic" for _, c in plan), 12)
            self.assertEqual(sum(c == "semantic" for _, c in plan), 12)
            steps = [s for s, _ in plan]
            self.assertEqual(steps, sorted(set(steps)))
            self.assertTrue(all(b - a > 2 * metrics.TOLERANCE for a, b in zip(steps, steps[1:])))
            self.assertGreaterEqual(steps[0], generator.FIRST_EVENT_STEP)
            self.assertLessEqual(steps[-1], generator.N_EVENTS - generator.LAST_MARGIN)

    def test_same_seed_same_stream_different_seed_different_stream(self):
        a, b, c = generator.generate_stream(5), generator.generate_stream(5), generator.generate_stream(6)
        self.assertEqual(a.events, b.events)
        self.assertEqual(a.truth, b.truth)
        self.assertNotEqual(a.events, c.events)

    def test_stream_shape(self):
        s = generator.generate_stream(1)
        self.assertEqual(len(s.events), 3000)
        self.assertEqual(len(s.truth), 24)
        self.assertEqual(sorted(s.events[0]), ["amount", "ts", "user_id"])
        self.assertEqual([e["ts"] for e in s.events[:3]], [1, 2, 3])

    def test_syntactic_event_renames_the_id_field_and_it_stays_renamed(self):
        s = generator.generate_stream(3)
        syn = [t.step for t in s.truth if t.cls == "syntactic"]
        first = syn[0]
        self.assertIn("user_id", s.events[first - 2])
        self.assertNotIn("user_id", s.events[first - 1])
        self.assertIn("user_id_v1", s.events[first - 1])
        self.assertIn(f"user_id_v{len(syn)}", s.events[-1])
        self.assertTrue(all("amount" in e for e in s.events))   # the numeric field is never renamed

    def test_semantic_shift_is_2_5_to_4_sigma_and_levels_stay_bounded(self):
        for seed in range(10):
            s = generator.generate_stream(seed)
            for t in (t for t in s.truth if t.cls == "semantic"):
                jump = abs(s.levels[t.step - 1] - s.levels[t.step - 2]) / SIGMA
                self.assertTrue(2.5 - 1e-9 <= jump <= 4.0 + 1e-9, jump)
            self.assertTrue(all(abs(l - generator.MU0) <= 6 * SIGMA + 1e-9 for l in s.levels))

    def test_semantic_event_leaves_names_and_types_untouched(self):
        s = generator.generate_stream(2)
        t = next(t for t in s.truth if t.cls == "semantic")
        self.assertEqual(set(s.events[t.step - 1]), set(s.events[t.step - 2]))

    def test_adversarial_sequence_is_a_fixed_ramp_after_a_clean_warmup(self):
        events = generator.generate_adversarial(1)
        self.assertEqual(len(events), generator.ADVERSARIAL_WARMUP + generator.ADVERSARIAL_STEPS)
        warm = [e["amount"] for e in events[:generator.ADVERSARIAL_WARMUP]]
        ramp = [e["amount"] for e in events[generator.ADVERSARIAL_WARMUP:]]
        self.assertLess(abs(sum(warm) / len(warm) - generator.MU0), 2 * SIGMA)
        self.assertGreater(ramp[-1], generator.MU0 + 15 * SIGMA)

    def test_zero_events_is_allowed(self):
        s = generator.generate_stream(1, n_syn=0, n_sem=0)
        self.assertEqual(s.truth, [])


class MetricsTests(unittest.TestCase):
    def flags(self, *items):
        return [detectors.Flag(step, cls) for step, cls in items]

    def truth(self, *items):
        return [TrueEvent(step, cls) for step, cls in items]

    def test_flag_inside_the_window_matches_with_its_delay(self):
        sc = metrics.score(self.flags((103, "semantic")), self.truth((100, "semantic")), "semantic")
        self.assertEqual((sc.tp, sc.fp, sc.fn, sc.delays), (1, 0, 0, [3]))

    def test_window_edges(self):
        t = self.truth((100, "semantic"))
        self.assertEqual(metrics.score(self.flags((105, "semantic")), t, "semantic").tp, 1)
        self.assertEqual(metrics.score(self.flags((106, "semantic")), t, "semantic").tp, 0)
        self.assertEqual(metrics.score(self.flags((99, "semantic")), t, "semantic").tp, 0)

    def test_matching_is_one_to_one_and_extra_flags_are_false_positives(self):
        sc = metrics.score(self.flags((101, "semantic"), (102, "semantic")), self.truth((100, "semantic")), "semantic")
        self.assertEqual((sc.tp, sc.fp, sc.fn), (1, 1, 0))
        self.assertAlmostEqual(sc.precision, 0.5)

    def test_classes_are_scored_separately(self):
        flags = self.flags((100, "syntactic"))
        truth = self.truth((100, "semantic"))
        self.assertEqual(metrics.score(flags, truth, "semantic").tp, 0)
        self.assertEqual(metrics.score(flags, truth, "syntactic").fp, 1)

    def test_f1_and_mean_f1(self):
        flags = self.flags((100, "syntactic"))
        truth = self.truth((100, "syntactic"), (200, "semantic"))
        self.assertEqual(metrics.mean_f1(flags, truth), 0.5)
        self.assertEqual(metrics.score([], truth, "semantic").f1, 0.0)

    def test_cost_model_matches_the_documented_op_unit_arithmetic(self):
        self.assertAlmostEqual(metrics.cost("B1", 3000, 12), 600 + 12 * 15)          # 780
        self.assertAlmostEqual(metrics.cost("B2", 3000, 12), 600 + 1500 + 12 * 10)   # 2220
        self.assertAlmostEqual(metrics.cost("Base", 3000, 12), 600 + 12 * 40)        # 1080
        self.assertAlmostEqual(metrics.cost("Full", 3000, 31), 600 + 1500 + 31 * 40)  # 3340
        with self.assertRaises(ValueError):
            metrics.cost("nope", 1, 1)


class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.stream = generator.generate_stream(42)

    def test_b1_flags_exactly_the_syntactic_events_with_no_delay(self):
        flags = detectors.run_b1(self.stream.events)
        sc = metrics.score(flags, self.stream.truth, "syntactic")
        self.assertEqual((sc.tp, sc.fp, sc.fn), (12, 0, 0))
        self.assertEqual(sc.delays, [0] * 12)
        self.assertEqual(metrics.score(flags, self.stream.truth, "semantic").tp, 0)

    def test_base_shares_b1_detection_surface(self):
        self.assertEqual(detectors.run_base(self.stream.events), detectors.run_b1(self.stream.events))

    def test_b2_and_base_never_detect_semantic_drift_here(self):
        for flags in (detectors.run_b2(self.stream.events), detectors.run_base(self.stream.events)):
            self.assertEqual(metrics.score(flags, self.stream.truth, "semantic").tp, 0)

    def test_full_detects_every_syntactic_and_semantic_event(self):
        flags = detectors.run_full(self.stream.events, self.stream.levels)
        self.assertEqual(metrics.score(flags, self.stream.truth, "syntactic").recall, 1.0)
        self.assertEqual(metrics.score(flags, self.stream.truth, "semantic").recall, 1.0)

    def test_full_uses_the_real_monitor_parameters(self):
        mon = detectors.make_monitor()
        self.assertEqual((mon.k, mon.h, mon.mu0, mon.budget), (detectors.K_SIGMA * SIGMA, detectors.H_SIGMA * SIGMA,
                                                                generator.MU0, detectors.H_SIGMA * SIGMA))

    def test_full_flags_the_ramp_at_the_closed_form_step(self):
        from tier1_monitor import closed_form_detection_step
        k, h = detectors.K_SIGMA * SIGMA, detectors.H_SIGMA * SIGMA
        expected = closed_form_detection_step(generator.ADVERSARIAL_DELTA_SIGMA * SIGMA, k, h)
        self.assertEqual(expected, 2)
        # noise can move the exact step by one; the ramp is always caught within 3 requests
        for seed in range(10):
            step = detectors.relative_step(detectors.run_full(generator.generate_adversarial(seed)))
            self.assertIn(step, (expected, expected + 1))

    def test_relative_step(self):
        flags = [detectors.Flag(10, "semantic"), detectors.Flag(33, "semantic")]
        self.assertEqual(detectors.relative_step(flags, warmup=30), 3)
        self.assertIsNone(detectors.relative_step(flags[:1], warmup=30))


class RunTests(unittest.TestCase):
    def test_tables_are_deterministic_for_a_seed(self):
        a, b = run.build_tables(7), run.build_tables(7)
        self.assertEqual(a["table3"], b["table3"])
        self.assertEqual(a["table4"], b["table4"])

    def test_table4_has_the_documented_rows(self):
        rows = run.build_tables(1)["table4"]
        self.assertEqual(rows[0], ["Metric", "B1", "B2", "Base", "Full"])
        self.assertEqual([r[0] for r in rows[1:]], [
            "Mean detection delay (events)", "Projected compute cost (op-units)", "Agent invocations",
            "Mean detection F1 (2 classes)", "Adversarial sequence: step flagged / 20",
            "Auto-merge eligible / detected (syntactic)"])
        cost = {c: row for c, row in zip(rows[0][1:], rows[2][1:])}
        self.assertEqual(cost["B1"], "780")
        self.assertEqual(cost["B2"], "2220")
        self.assertEqual(cost["Base"], "1080")

    def test_full_cost_follows_from_the_agent_invocation_count(self):
        rows = run.build_tables(3)["table4"]
        invocations = int(rows[3][4])
        self.assertEqual(float(rows[2][4]), 600 + 1500 + 40 * invocations)

    def test_auto_merge_goes_through_the_real_gate(self):
        s = generator.generate_stream(1)
        flags = detectors.run_full(s.events, s.levels)
        eligible, detected = run.auto_merge_eligibility(1, flags, s.truth)
        self.assertEqual(detected, 12)
        self.assertTrue(0 < eligible <= 12)
        # a flag raised while the budget is exceeded can never be eligible
        blocked = [detectors.Flag(f.step, f.cls, f.source, True) for f in flags]
        self.assertEqual(run.auto_merge_eligibility(1, blocked, s.truth)[0], 0)

    def test_main_writes_markdown_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            run.main(["--seed", "1", "--out", tmp, "--seeds", "2"])
            names = sorted(os.listdir(tmp))
            for stem in ("table3", "table4", "sensitivity", "multifield", "multiseed"):
                self.assertIn(f"{stem}.md", names)
                self.assertIn(f"{stem}.csv", names)
            with open(os.path.join(tmp, "table4.csv"), newline="") as f:
                self.assertEqual(next(csv.reader(f)), ["Metric", "B1", "B2", "Base", "Full"])

    def test_report_has_every_table_with_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = os.path.join(tmp, "docs", "results.md")
            run.main(["--seed", "3", "--out", tmp, "--seeds", "2", "--report", report])
            text = open(report, encoding="utf-8").read()
        for caption in ("Table 3.", "Table 4.", "Table 5.", "Table 6.", "Table 7."):
            self.assertIn(caption, text)
        self.assertIn("python -m benchmark.run --seed 3 --seeds 2 --report docs/results.md", text)
        self.assertIn("Reporting seed: 3", text)
        self.assertIn("Python " + __import__("platform").python_version(), text)

    def test_multiseed_summary(self):
        rows = run.multiseed(range(1, 4))
        self.assertEqual(rows[0][0], "Full system, 3 seeds")
        self.assertTrue(any(r[0] == "Semantic precision" for r in rows))


class MultiFieldBenchmarkTests(unittest.TestCase):
    def test_event_mix_and_spacing(self):
        _, truth, _ = multifield.generate(3)
        kinds = [t.kind for t in truth]
        self.assertEqual({k: kinds.count(k) for k in set(kinds)},
                         {"single": 6, "multi": 4, "mixed": 3, "mixed_large": 3})
        steps = [t.step for t in truth]
        self.assertTrue(all(b - a > 2 * metrics.TOLERANCE for a, b in zip(steps, steps[1:])))
        self.assertTrue(all(len(t.fields) == (2 if t.kind == "multi" else 1) for t in truth))

    def test_payload_has_mixed_types_and_a_persistent_rename(self):
        events, truth, _ = multifield.generate(3)
        e = events[0]
        self.assertEqual((e["status"], e["paid"], e["note"]), ("ok", True, None))
        self.assertTrue(all(isinstance(e[f], float) for f in multifield.FIELDS))
        self.assertIn("user_id", e)
        renames = sum(t.kind in ("mixed", "mixed_large") for t in truth)
        self.assertIn(f"user_id_v{renames}", events[-1])

    def test_deterministic(self):
        self.assertEqual(multifield.generate(5)[0], multifield.generate(5)[0])
        self.assertNotEqual(multifield.generate(5)[0], multifield.generate(6)[0])

    def test_a_drifting_field_moves_by_the_documented_amount(self):
        _, truth, levels = multifield.generate(2)
        for t in truth:
            for field in t.fields:
                _, sd = multifield.FIELDS[field]
                jump = abs(levels[t.step - 1][field] - levels[t.step - 2][field]) / sd
                lo, hi = (10.0, 14.0) if t.kind == "mixed_large" else (2.5, 4.0)
                self.assertTrue(lo - 1e-9 <= jump <= hi + 1e-9, (t.kind, jump))

    def test_multi_field_monitor_finds_drift_the_single_field_monitor_cannot_see(self):
        for seed in range(1, 6):
            r = multifield.compare(seed)
            self.assertGreaterEqual(r["multi"]["recall_all"], 0.9, seed)
            self.assertGreater(r["multi"]["recall_all"], r["single"]["recall_all"])
            self.assertGreater(r["multi"]["recall_single"], r["single"]["recall_single"])

    def test_the_price_is_more_false_flags(self):
        r = multifield.compare(1)
        self.assertGreater(r["multi"]["false_positives"], r["single"]["false_positives"])

    def test_a_large_jump_with_a_rename_is_one_combined_incident(self):
        for seed in range(1, 6):
            r = multifield.compare(seed)
            self.assertEqual(r["multi"]["mixed_large_as_one_incident"], 1.0, seed)
            self.assertEqual(r["single"]["mixed_large_as_one_incident"], 0.0, seed)

    def test_a_subtle_shift_with_a_rename_is_two_incidents_but_still_found(self):
        r = multifield.compare(1)
        self.assertEqual(r["multi"]["mixed_as_one_incident"], 0.0)
        self.assertEqual(r["multi"]["recall_mixed"], 1.0)

    def test_the_table_has_a_row_per_metric_and_an_optional_spread(self):
        plain = multifield.table(1)
        self.assertEqual(len(plain), 1 + len(multifield.ROWS))
        self.assertEqual(plain[0], ["Metric", "Single-field", "Multi-field"])
        spread = multifield.table(1, spread_seeds=range(1, 3))
        self.assertEqual(len(spread[0]), 5)

    def test_flags_report_the_drifting_fields(self):
        events, truth, levels = multifield.generate(1)
        flags = multifield.run(multifield.multi_field_monitor(), events, levels)
        multi = next(t for t in truth if t.kind == "multi")
        hit = next(f for f in flags if multi.step <= f.step <= multi.step + 5 and f.cls == "semantic")
        self.assertTrue(hit.fields and set(hit.fields) <= set(multi.fields))


class BiasTests(unittest.TestCase):
    def test_resetting_the_reference_to_the_alarming_sample_inflates_false_alarms(self):
        seeds = range(8)
        literal = sum(bias.stationary_alarms(0.5, 5.0, False, s) for s in seeds) / 8
        held = sum(bias.stationary_alarms(0.5, 5.0, True, s) for s in seeds) / 8
        self.assertGreater(literal, 2 * held)
        self.assertLess(held, 15)               # two-sided CUSUM, theory about 6.4 per 3000 events

    def test_the_tuned_parameters_raise_no_false_alarm_on_stationary_noise(self):
        self.assertEqual(sum(bias.stationary_alarms(1.0, 6.0, False, s) for s in range(8)), 0)

    def test_table_shape(self):
        rows = bias.compare(2)
        self.assertEqual(len(rows), 1 + len(bias.PARAMS))
        self.assertEqual(rows[1][:2], ["0.5", "5"])


class TuningTests(unittest.TestCase):
    def test_select_prefers_high_recall_then_best_f1(self):
        rows = [
            {"k": 1, "h": 1, "recall": 1.0, "f1": 0.6},
            {"k": 2, "h": 2, "recall": 0.99, "f1": 0.7},
            {"k": 3, "h": 3, "recall": 0.5, "f1": 0.9},   # best F1 but misses too much
        ]
        self.assertEqual(tune.select(rows)["k"], 2)

    def test_select_falls_back_when_nothing_meets_the_recall_floor(self):
        rows = [{"k": 1, "h": 1, "recall": 0.5, "f1": 0.4}, {"k": 2, "h": 2, "recall": 0.6, "f1": 0.8}]
        self.assertEqual(tune.select(rows)["k"], 2)

    def test_the_benchmark_parameters_are_what_the_tuning_rule_selects(self):
        best = tune.select(tune.grid())
        self.assertEqual((best["k"], best["h"]), (detectors.K_SIGMA, detectors.H_SIGMA))

    def test_tuning_seeds_exclude_the_default_reporting_seed(self):
        self.assertNotIn(42, tune.TUNING_SEEDS)


if __name__ == "__main__":
    unittest.main()
