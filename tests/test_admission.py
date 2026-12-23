import threading
import unittest

from ai_team.admission import AdmissionGate, scopes_overlap


class AdmissionGateTests(unittest.TestCase):
    def test_overlapping_scopes_wait_for_release(self):
        gate = AdmissionGate(max_workers=2)
        self.assertTrue(gate.try_acquire("a", ["src/app.py"]))
        self.assertFalse(gate.try_acquire("b", ["src/app.py", "src/lib.py"]))
        self.assertTrue(gate.try_acquire("b", ["src/other.py"]))
        gate.release("a")
        gate.release("b")
        self.assertTrue(gate.try_acquire("b", ["src/app.py"]))
        gate.release("b")

    def test_worker_limit_is_enforced(self):
        gate = AdmissionGate(max_workers=1)
        self.assertTrue(gate.try_acquire("a", ["src/a.py"]))
        self.assertFalse(gate.try_acquire("b", ["src/b.py"]))
        self.assertEqual(1, gate.active_count())
        gate.release("a")
        self.assertTrue(gate.try_acquire("b", ["src/b.py"]))

    def test_concurrent_acquisitions_never_exceed_limit(self):
        gate = AdmissionGate(max_workers=3)
        acquired: list[str] = []
        state_lock = threading.Lock()
        active = 0
        max_active = 0
        start = threading.Barrier(9)

        def worker(index: int) -> None:
            nonlocal active, max_active
            start.wait()
            if gate.try_acquire(f"task-{index}", [f"src/task-{index}.py"]):
                with state_lock:
                    acquired.append(f"task-{index}")
                    active += 1
                    max_active = max(max_active, active)
                gate.release(f"task-{index}")
                with state_lock:
                    active -= 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(9)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(9, len(acquired))
        self.assertLessEqual(max_active, 3)

    def test_scope_overlap_is_path_aware(self):
        self.assertTrue(scopes_overlap(["src/app.py"], ["src/app.py", "src/lib.py"]))
        self.assertTrue(scopes_overlap(["src"], ["src/app.py"]))
        self.assertFalse(scopes_overlap(["src/app.py"], ["src/lib.py"]))
        self.assertFalse(scopes_overlap([], ["src/app.py"]))


if __name__ == "__main__":
    unittest.main()