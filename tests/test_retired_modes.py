"""Dec 24 2026: a finished one-time re-voice mode never comes back when its marker is gone.

The R2 bucket deletes every object after 14 days, the _retext/<tag>.json markers included. The old code
read a missing marker as the first pass of the mode, so r6, r7, r8 and r9 (Sep and Oct 2026) ran again.

Run from the repo root:  python -m pytest tests -q
"""
import datetime
import unittest
from unittest import mock

import test_throttle as tt

bake = tt.bake
TAGS = (bake.RETEXT_TAG, bake.RETEXT_TARGETED_TAG, bake.RETEXT_PRIORITY_TAG, bake.RETEXT_R1007_TAG)


def markers(w):
    return sorted(k for k in w.s3.objs if k.startswith("_retext/"))


class RetiredModes(unittest.TestCase):
    def test_a_missing_marker_starts_nothing(self):
        # Five stories with old MP3s, no marker in R2: the state after the bucket has cleaned up.
        w = tt.World(["zza_en"], fresh=0, old=5)
        tts = tt.FakeTTS(ok=10 ** 6)
        rc, _, _ = w.run(tts, revoice_apps={"zza"}, last_day=bake.RETEXT_LAST_DAY)
        self.assertEqual((0, [], []), (rc, tts.calls, markers(w)))
        # Control: without the last day (the old behavior) the same pass sets markers and re-voices.
        w2 = tt.World(["zza_en"], fresh=0, old=5)
        tts2 = tt.FakeTTS(ok=10 ** 6)
        w2.run(tts2, revoice_apps={"zza"}, last_day=tt.MODES_ON)
        self.assertEqual(5, len(tts2.calls))
        self.assertIn(f"_retext/{bake.RETEXT_TAG}.json", markers(w2))

    def test_a_marker_of_last_week_starts_nothing_either(self):
        # The markers in R2 on Dec 24 2026 are a few days old: inside the 7 days of the mode.
        with mock.patch.object(bake, "s3") as s3:
            bake._retext_cut.clear()
            for tag in TAGS:
                self.assertIsNone(bake.retext_cutover_ms(tag), tag)
            s3.get_object.assert_not_called()
            s3.put_object.assert_not_called()
        bake._retext_cut.clear()

    def test_every_mode_in_the_code_has_a_last_day_near_its_start(self):
        for tag in TAGS:
            start = datetime.date.fromisoformat(tag.split("-", 1)[1])
            last = datetime.date.fromisoformat(bake.RETEXT_LAST_DAY[tag])
            self.assertTrue(0 < (last - start).days < 14, tag)   # shorter than the life of its marker

    def test_a_tag_without_a_last_day_never_starts(self):
        self.assertTrue(bake.retext_is_over("r99-2027-01-01"))
        today = datetime.datetime.now(datetime.timezone.utc).date()
        for days, over in ((-1, True), (0, False), (1, False)):
            day = (today + datetime.timedelta(days=days)).isoformat()
            with mock.patch.object(bake, "RETEXT_LAST_DAY", {"r99": day}):
                self.assertEqual(over, bake.retext_is_over("r99"), days)


if __name__ == "__main__":
    unittest.main()
