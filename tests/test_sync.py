"""Test della sincronizzazione contro un vero sftp-server locale."""

import os
import shutil
import tempfile
import unittest

from test_core import SFTP_SERVER
from traghetto import sync
from traghetto.sftp import Cancelled, SftpClient, SftpError

OLD, NEW = 1_600_000_000, 1_700_000_000


@unittest.skipUnless(SFTP_SERVER, "sftp-server non disponibile")
class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.here = os.path.join(self.tmp.name, "locale")
        self.there = os.path.join(self.tmp.name, "server")
        os.mkdir(self.here)
        os.mkdir(self.there)
        self.client = SftpClient([SFTP_SERVER])

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def write(self, root, path, text="x", mtime=OLD):
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as handle:
            handle.write(text)
        os.utime(full, (mtime, mtime))
        return full

    def read(self, root, path):
        with open(os.path.join(root, path)) as handle:
            return handle.read()

    def plan(self, **options):
        return sync.plan(self.client, self.here, self.there, sync.Options(**options))

    def run_plan(self, actions, **extra):
        return sync.execute(self.client, self.here, self.there, actions,
                            trash=os.unlink, **extra)

    def summary(self, actions):
        return {(a.op, a.path, a.checked) for a in actions}

    def test_upload_mirror_then_nothing_left(self):
        self.write(self.here, "nuovo/a.txt", "ciao")
        self.write(self.here, "cambiato", "versione nuova", NEW)
        self.write(self.there, "cambiato", "vecchia")
        self.write(self.here, "uguale", "abc")
        self.write(self.there, "uguale", "abc", NEW)
        self.write(self.there, "extra/b.txt")
        os.mkdir(os.path.join(self.here, "vuota"))
        os.chmod(os.path.join(self.there, "cambiato"), 0o751)
        actions = self.plan(delete=True)
        self.assertEqual(self.summary(actions), {
            ("upload", "nuovo/a.txt", True), ("upload", "cambiato", True),
            ("mkdir_remote", "vuota", True), ("delete_remote", "extra/b.txt", True),
            ("rmdir_remote", "extra", True)})
        self.assertEqual(self.run_plan(actions), [])
        self.assertEqual(self.read(self.there, "cambiato"), "versione nuova")
        self.assertEqual(os.stat(os.path.join(self.there, "cambiato")).st_mode & 0o777, 0o751)
        self.assertEqual(int(os.stat(os.path.join(self.there, "nuovo/a.txt")).st_mtime), OLD)
        self.assertEqual(sorted(os.listdir(self.there)),
                         ["cambiato", "nuovo", "uguale", "vuota"])
        self.assertEqual(self.plan(delete=True), [])

    def test_download_keeps_newer_target_unless_chosen(self):
        self.write(self.there, "a", "server")
        self.write(self.here, "a", "lavoro locale più recente", NEW)
        self.write(self.there, "b/c", "nuovo")
        actions = self.plan(direction=sync.DOWNLOAD)
        self.assertEqual(self.summary(actions),
                         {("download", "a", False), ("download", "b/c", True)})
        self.run_plan(actions)
        self.assertEqual(self.read(self.here, "a"), "lavoro locale più recente")
        self.assertEqual(self.read(self.here, "b/c"), "nuovo")

    def test_both_directions_newest_wins_and_never_deletes(self):
        self.write(self.here, "a", "locale nuovo", NEW)
        self.write(self.there, "a", "vecchio")
        self.write(self.here, "b", "vecchio")
        self.write(self.there, "b", "server nuovo!", NEW)
        self.write(self.here, "solo-qui")
        self.write(self.there, "solo-li")
        self.write(self.here, "dubbio", "1")
        self.write(self.there, "dubbio", "22")
        actions = self.plan(direction=sync.BOTH, delete=True)
        self.assertFalse([a for a in actions if a.op in sync.DELETIONS])
        self.assertIn(("conflict", "dubbio", False), self.summary(actions))
        self.assertEqual(self.run_plan(actions), [])
        for root in (self.here, self.there):
            self.assertEqual(self.read(root, "a"), "locale nuovo")
            self.assertEqual(self.read(root, "b"), "server nuovo!")
            self.assertTrue(os.path.exists(os.path.join(root, "solo-qui")))
            self.assertTrue(os.path.exists(os.path.join(root, "solo-li")))
        self.assertEqual([a.path for a in self.plan(direction=sync.BOTH)], ["dubbio"])

    def test_exclusions_and_links_protect_both_sides(self):
        self.write(self.there, ".git/config")
        self.write(self.there, "dati/x.log")
        self.write(self.there, "collegato/importante")
        os.symlink(self.tmp.name, os.path.join(self.here, "collegato"))
        actions = self.plan(delete=True, exclude=".git/; *.log")
        # né .git, né il log, né la cartella che li contiene, né il bersaglio del link
        self.assertEqual(actions, [])
        hidden = self.plan(delete=True, hidden=False, exclude="")
        self.assertNotIn(".git", " ".join(a.path for a in hidden))

    def test_file_against_folder_is_a_conflict(self):
        self.write(self.here, "x", "file")
        self.write(self.there, "x/dentro")
        self.assertEqual(self.summary(self.plan(delete=True)), {("conflict", "x", False)})

    def test_unreadable_source_aborts_instead_of_deleting(self):
        self.write(self.there, "prezioso")
        with self.assertRaises(NotADirectoryError):
            sync.plan(self.client, self.here + "-manca", self.there,
                      sync.Options(delete=True))
        locked = os.path.join(self.here, "chiusa")
        os.mkdir(locked, 0)
        try:
            if not os.access(locked, os.R_OK):
                with self.assertRaises(PermissionError):
                    self.plan(delete=True)
        finally:
            os.chmod(locked, 0o700)
        with self.assertRaises(SftpError):
            sync.plan(self.client, self.here, self.there + "-manca", sync.Options())

    def test_changes_after_comparison_are_not_overwritten_or_deleted(self):
        self.write(self.here, "a", "mio", NEW)
        self.write(self.there, "a", "base")
        self.write(self.there, "b", "da eliminare")
        actions = self.plan(delete=True)
        self.write(self.there, "a", "modificato da un collega", NEW + 50)
        self.write(self.here, "b", "ricomparso")
        self.assertEqual(len(self.run_plan(actions)), 2)
        self.assertEqual(self.read(self.there, "a"), "modificato da un collega")
        self.assertEqual(self.read(self.there, "b"), "da eliminare")

    def test_interrupted_upload_leaves_the_old_file(self):
        self.write(self.here, "grande", "n" * 4_000_000, NEW)
        self.write(self.there, "grande", "originale")
        actions = self.plan()
        sent = []
        with self.assertRaises(Cancelled):
            self.run_plan(actions, progress=sent.append, cancelled=lambda: bool(sent))
        self.assertEqual(self.read(self.there, "grande"), "originale")
        self.assertEqual(os.listdir(self.there), ["grande"])

    def test_without_posix_rename_partial_file_is_marked_old(self):
        self.client.extensions.clear()
        self.write(self.here, "grande", "n" * 4_000_000, NEW)
        self.write(self.there, "grande", "originale", NEW - 100)
        actions = self.plan()
        sent = []
        with self.assertRaises(Cancelled):
            self.run_plan(actions, progress=sent.append, cancelled=lambda: bool(sent))
        self.assertEqual(int(os.stat(os.path.join(self.there, "grande")).st_mtime), 0)
        retry = self.plan(direction=sync.BOTH)
        self.assertEqual([a.op for a in retry], ["upload"])

    def test_download_does_not_touch_users_part_file(self):
        self.write(self.there, "doc", "dal server")
        self.write(self.here, "doc.part", "mio")
        self.write(self.here, "script", "a")
        os.chmod(os.path.join(self.here, "script"), 0o755)
        self.write(self.there, "script", "bb", NEW)
        self.run_plan(self.plan(direction=sync.DOWNLOAD))
        self.assertEqual(self.read(self.here, "doc.part"), "mio")
        self.assertEqual(os.stat(os.path.join(self.here, "script")).st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()
