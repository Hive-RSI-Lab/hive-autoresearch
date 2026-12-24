import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import loop  # noqa: E402  (the root loop.py, the one runs/* ran from)

# The fake metric prints the number in value.txt and fails (the tests failed) when broken.txt exists.
METRIC = "test ! -e broken.txt && cat value.txt"


class FakeTarget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "target")
        self.dir = os.path.join(self.tmp.name, "runs", "fake")
        os.makedirs(self.repo)
        os.makedirs(self.dir)
        for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True)
        self.write("value.txt", "100\n")
        self.write("other.txt", "x\n")
        subprocess.run(["git", "-C", self.repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-qm", "base"], check=True)
        self.cfg = self.config()
        self.run_cmd("baseline", runs=2, idea=None)

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **over):
        c = dict(target=self.repo, branch="loop", editable=["value.txt", "new/*"], metric=METRIC,
                 budget_s=30, baseline_runs=2, max_runs=3, max_experiments=20)
        c.update(over)
        path = os.path.join(self.dir, "config.json")
        with open(path, "w") as f:
            json.dump(c, f)
        return loop.load(path)

    def run_cmd(self, cmd, **a):
        with contextlib.redirect_stdout(io.StringIO()):
            getattr(loop, "cmd_" + cmd)(self.cfg, argparse.Namespace(**a))

    def attempt(self, idea):
        self.run_cmd("try", idea=idea)
        return loop.rows(self.cfg)[-1]

    def write(self, name, text):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.repo, name)) as f:
            return f.read()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, text=True,
                              capture_output=True).stdout.strip()

    def test_baseline_makes_the_branch_and_the_first_row(self):
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "loop")
        rows = loop.rows(self.cfg)
        self.assertEqual([(r["n"], r["kept"], r["metric"], r["runs"]) for r in rows], [("0", "baseline", "100", "100,100")])
        self.assertEqual(loop.state(self.cfg)["best"], 100)

    def test_baseline_wants_a_clean_target(self):
        self.write("value.txt", "90\n")
        with self.assertRaises(SystemExit):
            self.run_cmd("baseline", runs=1, idea=None)

    def test_a_better_change_is_kept_as_a_commit(self):
        self.write("value.txt", "80\n")
        before = self.git("rev-parse", "HEAD")
        row = self.attempt("cut it")
        self.assertEqual(row["kept"], "yes")
        self.assertEqual(row["metric"], "80")
        self.assertEqual(self.read("value.txt"), "80\n")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "cut it")
        self.assertEqual(loop.state(self.cfg)["best"], 80)

    def test_a_worse_change_is_reverted_after_one_run(self):
        self.write("value.txt", "120\n")
        row = self.attempt("make it worse")
        self.assertEqual((row["kept"], row["runs"], row["commit"]), ("no", "120", "-"))
        self.assertEqual(self.read("value.txt"), "100\n")

    def test_a_gain_inside_the_margin_is_reverted(self):
        self.write("value.txt", "99.5\n")  # 0.5% better, min_gain is 1%
        self.assertEqual(self.attempt("too small")["kept"], "no")
        self.assertEqual(self.read("value.txt"), "100\n")

    def test_failing_tests_are_a_crash_and_revert_even_a_gain(self):
        self.write("value.txt", "10\n")
        self.write("new/broken.txt", "")
        self.cfg = self.config(metric="test ! -e new/broken.txt && cat value.txt")
        row = self.attempt("cheat")
        self.assertEqual(row["kept"], "crash")
        self.assertEqual(self.read("value.txt"), "100\n")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "new", "broken.txt")))

    def test_a_failing_prepare_is_a_crash(self):
        self.cfg = self.config(prepare="false")
        self.write("value.txt", "80\n")
        self.assertEqual(self.attempt("won't build")["kept"], "crash")
        self.assertEqual(self.read("value.txt"), "100\n")

    def test_a_metric_over_the_budget_is_a_crash(self):
        self.cfg = self.config(metric="sleep 5; cat value.txt", budget_s=0.2)
        self.write("value.txt", "80\n")
        self.assertEqual(self.attempt("slow")["kept"], "crash")

    def test_a_change_outside_the_editable_files_is_refused(self):
        self.write("value.txt", "80\n")
        self.write("other.txt", "y\n")
        with self.assertRaises(SystemExit):
            self.run_cmd("try", idea="sneaky")
        self.assertEqual(len(loop.rows(self.cfg)), 1)
        self.assertEqual(self.read("other.txt"), "y\n")  # left for the agent to revert

    def test_nothing_changed_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cmd("try", idea="nothing")

    def test_a_later_try_is_judged_against_the_best_kept(self):
        self.write("value.txt", "80\n")
        self.assertEqual(self.attempt("first")["kept"], "yes")
        self.write("value.txt", "90\n")  # better than the baseline, worse than the best
        self.assertEqual(self.attempt("second")["kept"], "no")
        self.assertEqual(self.read("value.txt"), "80\n")

    def test_every_try_is_logged_with_its_patch(self):
        self.write("value.txt", "80\n")
        self.attempt("good idea")
        self.write("value.txt", "95\n")
        self.attempt("bad\tidea\nover lines")
        rows = loop.rows(self.cfg)
        self.assertEqual([r["kept"] for r in rows], ["baseline", "yes", "no"])
        self.assertEqual([r["n"] for r in rows], ["0", "1", "2"])
        self.assertEqual(rows[2]["idea"], "bad idea over lines")
        with open(loop.tsv(self.cfg)) as f:
            self.assertEqual(f.readline().rstrip("\n").split("\t"), loop.COLUMNS)
        with open(os.path.join(self.dir, "patches", "002.patch")) as f:
            self.assertIn("+95", f.read())

    def test_a_new_untracked_file_is_tried_and_removed_on_revert(self):
        self.write("new/x.txt", "x\n")
        self.write("value.txt", "120\n")
        self.attempt("add a file")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "new", "x.txt")))

    def test_the_cap_stops_the_loop(self):
        self.cfg = self.config(max_experiments=1)
        self.write("value.txt", "120\n")
        self.attempt("one")
        self.write("value.txt", "120\n")
        with self.assertRaises(SystemExit):
            self.run_cmd("try", idea="two")

    def test_key_value_lines_are_logged_as_extras(self):
        self.cfg = self.config(metric="echo syscw=7; cat value.txt")
        self.write("value.txt", "80\n")
        self.assertEqual(self.attempt("extras")["extra"], "syscw=7")

    def test_max_direction(self):
        self.cfg = self.config(direction="max")
        self.write("value.txt", "80\n")
        self.assertEqual(self.attempt("lower is worse now")["kept"], "no")
        self.write("value.txt", "120\n")
        self.assertEqual(self.attempt("higher")["kept"], "yes")

    def loaded(self, load, runs=2, **over):
        """The metric is value.txt times the machine's load, a number beside the config; baseline at `load`."""
        self.set_load(load)
        self.cfg = self.config(metric='echo $(($(cat value.txt) * $(cat "$LOOP_DIR/load")))', **over)
        self.run_cmd("baseline", runs=runs, idea=None)

    def set_load(self, load):
        with open(os.path.join(self.dir, "load"), "w") as f:
            f.write(str(load))

    def refused(self, cmd="try", **a):
        """The command exits with a reason and logs nothing; returns the reason."""
        before = len(loop.rows(self.cfg))
        with self.assertRaises(SystemExit) as e:
            self.run_cmd(cmd, **(a or dict(idea="refused")))
        self.assertEqual(len(loop.rows(self.cfg)), before)
        return str(e.exception)

    def commit_file(self, name, text):
        """Add a file to the untouched target and take the baseline again."""
        self.write(name, text)
        self.git("add", "--", name)
        self.git("commit", "-qm", "add " + name)
        self.run_cmd("baseline", runs=2, idea=None)

    def assert_crash(self, row):
        self.assertEqual((row["kept"], row["commit"]), ("crash", "-"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.read("value.txt"), "100\n")

    def assert_gone(self, pid):
        """The process ends (it may stay a zombie until its new parent collects it)."""
        for _ in range(100):
            try:
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                        return
            except (FileNotFoundError, ProcessLookupError):
                return
            time.sleep(0.05)
        os.kill(pid, 9)
        self.fail("the command's own child is still running")

    def test_a_star_does_not_reach_into_folders(self):
        self.cfg = self.config(editable=["*.txt"])
        self.write("value.txt", "80\n")
        self.write("tests/check.txt", "gutted\n")
        self.assertIn("tests/check.txt", self.refused())

    def test_moving_a_file_into_the_editable_files_is_refused(self):
        os.makedirs(os.path.join(self.repo, "new"))
        self.git("mv", "other.txt", "new/other.txt")
        self.assertIn(" other.txt", self.refused())

    def test_a_commit_of_ones_own_is_refused(self):
        self.write("value.txt", "1\n")
        self.git("commit", "-qam", "not through the loop")
        self.write("new/x.txt", "x\n")
        self.assertIn("git reset --soft", self.refused())

    def test_staged_moved_and_deleted_files_are_in_the_patch_and_the_commit(self):
        self.commit_file("new/a.txt", "a\n")
        self.commit_file("new/b.txt", "b\n")
        for value, kept in (("120", "no"), ("80", "yes")):
            self.git("mv", "new/a.txt", "new/c.txt")
            os.remove(os.path.join(self.repo, "new", "b.txt"))
            self.write("value.txt", value + "\n")
            self.git("add", "value.txt")
            row = self.attempt("move one, delete one")
            self.assertEqual(row["kept"], kept)
            self.assertEqual(self.git("status", "--porcelain"), "")
            with open(os.path.join(self.dir, "patches", f"{int(row['n']):03d}.patch")) as f:
                patch = f.read()
            for line in ("+" + value, "rename from new/a.txt", "rename to new/c.txt", "--- a/new/b.txt"):
                self.assertIn(line, patch)
            self.assertEqual(sorted(os.listdir(os.path.join(self.repo, "new"))),
                             ["a.txt", "b.txt"] if kept == "no" else ["c.txt"])

    def test_a_load_that_went_away_is_not_a_gain(self):
        self.loaded(3)  # 300
        self.set_load(1)
        self.write("new/comment.txt", "changes nothing\n")
        head = self.git("rev-parse", "HEAD")
        row = self.attempt("only looks faster")
        self.assertEqual((row["kept"], row["commit"], row["metric"], row["extra"]), ("no", "-", "100", "best_again=100"))
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, ""))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "new", "comment.txt")))
        self.assertEqual(loop.state(self.cfg)["best"], 300)

    def test_a_real_gain_is_kept_when_the_load_went_away_too(self):
        self.loaded(3)
        self.set_load(1)
        self.write("value.txt", "80\n")
        row = self.attempt("faster, on a quieter machine")
        self.assertEqual((row["kept"], row["metric"], row["extra"]), ("yes", "80", "best_again=100"))
        self.assertEqual(self.git("rev-parse", "--short", "HEAD"), row["commit"])
        self.assertEqual(self.read("value.txt"), "80\n")

    def test_the_best_failing_when_measured_again_is_a_crash(self):
        self.cfg = self.config(check="grep -q 80 value.txt")
        self.write("value.txt", "80\n")
        self.assert_crash(self.attempt("the check passes only with the change"))

    def test_baseline_again_measures_the_noise_again(self):
        self.cfg = self.config(metric='echo x >> "$LOOP_DIR/n"; echo $((100 + $(wc -l < "$LOOP_DIR/n") % 2 * 10))')
        self.run_cmd("baseline", runs=2, idea=None)
        self.assertGreater(loop.state(self.cfg)["noise"], 0.09)
        self.cfg = self.config()
        self.run_cmd("baseline", runs=2, idea=None)
        self.assertEqual(loop.state(self.cfg)["noise"], 0)

    def test_a_noise_no_gain_can_beat_is_refused(self):
        before = loop.state(self.cfg)
        self.cfg = self.config(metric='echo x >> "$LOOP_DIR/n"; echo $((100 + $(wc -l < "$LOOP_DIR/n") % 2 * 50))')
        self.assertIn("steadier", self.refused("baseline", runs=2, idea=None))
        self.assertEqual(loop.state(self.cfg), before)
        loop.save_state(self.cfg, dict(before, noise=0.4))  # kept tries can raise the noise too
        self.write("value.txt", "1\n")
        self.assertIn("run baseline again", self.refused())
        self.assertEqual(self.read("value.txt"), "1\n")

    def test_seconds_keep_their_decimals(self):
        self.write("value.txt", "0.21\n")
        self.git("commit", "-qam", "seconds")
        self.run_cmd("baseline", runs=2, idea=None)
        self.write("value.txt", "0.1034\n")
        self.attempt("faster")
        self.assertEqual([(r["metric"], r["runs"]) for r in loop.rows(self.cfg)[1:]],
                         [("0.21", "0.21,0.21"), ("0.1034", "0.1034,0.1034")])

    def test_a_hanging_check_is_a_crash(self):
        self.cfg = self.config(check="sleep 5", budget_s=0.2)
        self.write("value.txt", "80\n")
        self.assert_crash(self.attempt("hangs"))

    def test_a_metric_that_is_not_a_number_is_a_crash(self):
        for last in ("PASS", "nan", "inf"):
            self.cfg = self.config(metric="echo " + last)
            self.write("value.txt", "80\n")
            self.assert_crash(self.attempt(last))
            self.assertIn("not a number", self.refused("baseline", runs=2, idea=None))

    def test_a_best_of_zero_can_be_beaten(self):
        self.write("value.txt", "0\n")
        self.git("commit", "-qam", "none yet")
        self.cfg = self.config(direction="max")
        self.run_cmd("baseline", runs=2, idea=None)
        self.write("value.txt", "5\n")
        self.assertEqual(self.attempt("the first five")["kept"], "yes")

    def test_a_command_over_the_budget_takes_its_children_along(self):
        self.cfg = self.config(metric='sleep 60 & echo $! > "$LOOP_DIR/pid"; wait', budget_s=0.5)
        self.write("value.txt", "80\n")
        self.assert_crash(self.attempt("hangs"))
        with open(os.path.join(self.dir, "pid")) as f:
            self.assert_gone(int(f.read()))

    def test_stopping_the_loop_stops_its_command(self):
        self.config(metric='sleep 60 & echo $! > "$LOOP_DIR/pid.new"; mv "$LOOP_DIR/pid.new" "$LOOP_DIR/pid"; wait')
        self.write("value.txt", "80\n")
        pid = os.path.join(self.dir, "pid")
        with subprocess.Popen([sys.executable, loop.__file__, "-c", os.path.join(self.dir, "config.json"), "try",
                               "--idea", "stopped"], stdout=subprocess.DEVNULL) as p:
            while not os.path.exists(pid) and p.poll() is None:
                time.sleep(0.02)
            p.terminate()
            self.assertEqual(p.wait(10), 143)
        with open(pid) as f:
            self.assert_gone(int(f.read()))

    def test_status_and_plot(self):
        self.write("value.txt", "80\n")
        self.attempt("good")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop.cmd_status(self.cfg, None)
        st = json.loads(out.getvalue())
        self.assertEqual((st["best"], st["experiments"], st["kept"]), (80, 1, 1))
        self.run_cmd("plot")
        with open(os.path.join(self.dir, "curve.svg")) as f:
            self.assertIn("<svg", f.read())


class Pure(unittest.TestCase):
    def test_spread(self):
        self.assertAlmostEqual(loop.spread([10, 12, 11]), 2 / 11)
        self.assertEqual(loop.spread([5]), 0)

    def test_margin_is_min_gain_or_three_times_the_noise(self):
        cfg = {"min_gain": 0.01}
        self.assertEqual(loop.margin(cfg, {"noise": 0.001}), 0.01)
        self.assertAlmostEqual(loop.margin(cfg, {"noise": 0.02}), 0.06)

    def test_gain_and_direction(self):
        self.assertAlmostEqual(loop.gain({"direction": "min"}, 80, 100), 0.2)
        self.assertAlmostEqual(loop.gain({"direction": "max"}, 120, 100), 0.2)
        self.assertTrue(loop.better({"direction": "min"}, 80, 100))
        self.assertFalse(loop.better({"direction": "max"}, 80, 100))
        self.assertAlmostEqual(loop.gain({"direction": "max"}, -50, -100), 0.5)
        self.assertAlmostEqual(loop.gain({"direction": "min"}, -150, -100), 0.5)
        self.assertEqual(loop.gain({"direction": "max"}, 0, 0), 0)

    def test_globs_go_folder_by_folder(self):
        for path, glob, want in (("a.py", "*.py", True), ("t/a.py", "*.py", False), ("t/a.py", "t/*.py", True),
                                 ("t/u/a.py", "t/*.py", False), ("t/u/a.py", "t/**/*.py", True), ("t/a.py", "t/**/*.py", True),
                                 ("t/u/a.py", "**", True), ("t/u/a.py", "t/**", True), ("s/a.py", "t/**", False)):
            self.assertEqual(loop.editable({"editable": [glob]}, path), want, (path, glob))

    def test_num_keeps_whole_numbers_whole(self):
        self.assertEqual([loop.num(v) for v in (375700000.0, 100.0, 0.21, -3.5)], ["375700000", "100", "0.21", "-3.5"])


class Cli(unittest.TestCase):
    def test_the_script_runs(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        p = subprocess.run([sys.executable, os.path.join(root, "loop.py"), "--help"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        self.assertIn("baseline", p.stdout)


if __name__ == "__main__":
    unittest.main()
