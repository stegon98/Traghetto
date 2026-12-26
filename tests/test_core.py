"""Test senza rete né interfaccia: `python3 -m unittest discover tests`."""

import glob
import os
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from traghetto import config, edit, sshcmd, winscp_import
from traghetto.history import History
from traghetto.sftp import Cancelled, SftpClient, SftpError

SFTP_SERVER = next(iter(
    glob.glob("/usr/lib/openssh/sftp-server")
    + glob.glob("/usr/libexec/sftp-server") + glob.glob("/usr/libexec/openssh/sftp-server")
    + glob.glob("/usr/lib/ssh/sftp-server")
    + sorted(glob.glob("/snap/core*/current/usr/lib/openssh/sftp-server"), reverse=True)), None)


def winscp_encrypt(password, key):
    """Come EncryptPassword di WinSCP (senza il riempimento casuale)."""
    plain = (key + password).encode()
    data = [0xFF, 0x00, len(plain), 3, 9, 9, 9, *plain, 1, 2, 3]
    return "".join(f"{(~b ^ 0xA3) & 0xFF:02X}" for b in data)


class ImportTest(unittest.TestCase):
    def test_sites_folders_and_passwords(self):
        ini = "\n".join([
            "[Sessions\\Default%20Settings]", "HostName=",
            "[Sessions\\Clienti/Sito%20uno]", "HostName=example.com",
            "UserName=mario", "PortNumber=2222",
            f"Password={winscp_encrypt('s3greta!', 'marioexample.com')}",
            "RemoteDirectory=/var/www",
            "[Sessions\\ftp]", "HostName=ftp.example.com", "FSProtocol=5",
        ])
        found, warnings = winscp_import.parse_ini(ini)
        self.assertEqual(len(found), 1)
        site, password = found[0]
        self.assertEqual((site.folder, site.name, site.port, site.remote_dir),
                         ("Clienti", "Sito uno", 2222, "/var/www"))
        self.assertEqual(password, "s3greta!")
        self.assertTrue(site.save_password)
        self.assertEqual(len(warnings), 1)

    def test_wrong_key_or_garbage(self):
        self.assertIsNone(winscp_import.decrypt_password(winscp_encrypt("a", "x"), "y"))
        self.assertIsNone(winscp_import.decrypt_password("zz", "y"))
        self.assertIsNone(winscp_import.decrypt_password("A35C", "y"))


class PromptTest(unittest.TestCase):
    def test_only_this_server_gets_the_password(self):
        hosts = {"web"}
        self.assertTrue(sshcmd.is_password_prompt_for("mario@web's password: ", "mario", hosts))
        self.assertTrue(sshcmd.is_password_prompt_for("(mario@web) Password: ", "mario", hosts))
        for prompt in ("mario@ponte's password: ", "(mario@web) Verification code: ",
                       "Enter passphrase for key '/x': ", "(ponte@p) Password:"):
            self.assertFalse(sshcmd.is_password_prompt_for(prompt, "mario", hosts), prompt)

    def test_terminal_askpass_uses_saved_password_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "TRAGHETTO_CONFIG_DIR": tmp, "XDG_RUNTIME_DIR": tmp,
                "TRAGHETTO_ASKPASS": "tty", "TRAGHETTO_RUN": "r1"}):
            site = config.Site(host="192.0.2.1", user="mario", save_password=True)
            config.SiteStore().put(site)
            os.environ["TRAGHETTO_SITE"] = site.id
            with mock.patch.object(config, "load_password", return_value="pw"), \
                    mock.patch.object(sshcmd, "_ask_tty", return_value="a mano") as tty, \
                    mock.patch("builtins.print") as printed:
                sshcmd.askpass_main("mario@192.0.2.1's password: ")
                sshcmd.askpass_main("mario@192.0.2.1's password: ")
            self.assertEqual([c.args[0] for c in printed.call_args_list], ["pw", "a mano"])
            tty.assert_called_once()

    def test_password_never_on_command_line(self):
        site = config.Site(host="h", user="u")
        self.assertEqual(sshcmd.shell_argv(site)[-2:], ["--", "h"])
        self.assertIn("-t", sshcmd.shell_argv(site, "/a b"))
        self.assertIn("'/a b'", sshcmd.shell_argv(site, "/a b")[-1])


class EditorTest(unittest.TestCase):
    def test_command_placeholder(self):
        self.assertEqual(edit.editor_argv("sh -c {file}", "/a b"), ["sh", "-c", "/a b"])
        self.assertEqual(edit.editor_argv("sh", "/a"), ["sh", "/a"])
        with self.assertRaises(FileNotFoundError):
            edit.editor_argv("editor-che-non-esiste", "/a")

    def test_save_is_detected_when_stable(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
            item = edit.EditedFile("s", "/etc/x.conf")
            with open(item.local, "w") as handle:
                handle.write("a")
            item.mark_synced(edit.signature(item.local), mock.Mock(mtime=1, size=1))
            self.assertIsNone(item.poll())
            with open(item.local, "w") as handle:
                handle.write("ab")
            self.assertIsNone(item.poll())          # appena cambiato: aspetta
            self.assertIsNotNone(item.poll())       # stabile: carica
            item.failed = edit.signature(item.local)
            self.assertIsNone(item.poll())          # non ritentare in ciclo
            self.assertTrue(item.dirty)


class HistoryTest(unittest.TestCase):
    def test_back_forward_and_new_branch(self):
        history = History()
        for path in ("/a", "/b", "/b", "/c"):
            history.shown(path)
        self.assertEqual(history.paths, ["/a", "/b", "/c"])
        self.assertEqual((history.move(-1), history.move(-1)), ("/b", "/a"))  # due clic rapidi
        history.shown("/a")
        self.assertTrue(history.can_forward and not history.can_back)
        self.assertEqual(history.move(1), "/b")
        history.shown("/b")
        history.shown("/d")  # nuova strada: l'avanti si perde
        self.assertEqual(history.paths, ["/a", "/b", "/d"])

    def test_vanished_folder_is_skipped(self):
        history = History()
        for path in ("/a", "/sparita", "/c"):
            history.shown(path)
        history.move(-1)
        history.failed()
        self.assertEqual(history.move(-1), "/a")


class TempFolderTest(unittest.TestCase):
    def test_chosen_folder_is_used_and_left_as_it_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o755)
            item = edit.EditedFile("s", "/etc/x.conf", tmp)
            self.assertTrue(item.local.startswith(tmp + "/traghetto-"))
            self.assertEqual(stat.S_IMODE(os.stat(tmp).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(item.local)).st_mode), 0o700)
            for wrong in (tmp + "/manca", "relativa"):
                with self.assertRaises(NotADirectoryError):
                    edit.EditedFile("s", "/x", wrong)


@unittest.skipUnless(SFTP_SERVER, "sftp-server non disponibile")
class SftpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.client = SftpClient([SFTP_SERVER])

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def test_large_round_trip_keeps_permissions(self):
        data = os.urandom(5_000_000)
        with open(self.path("src"), "wb") as handle:
            handle.write(data)
        with open(self.path("dst"), "w") as handle:
            handle.write("vecchio contenuto")
        os.chmod(self.path("dst"), 0o754)
        sent = []
        self.client.upload(self.path("src"), self.path("dst"), sent.append)
        self.assertEqual(sum(sent), len(data))
        self.assertEqual(stat.S_IMODE(os.stat(self.path("dst")).st_mode), 0o754)
        self.client.download(self.path("dst"), self.path("back"))
        with open(self.path("back"), "rb") as handle:
            self.assertEqual(handle.read(), data)

    def test_operations_trees_and_links(self):
        os.makedirs(self.path("a", "sub"))
        with open(self.path("a", "sub", "è con spazio.txt"), "w") as handle:
            handle.write("ciao")
        open(self.path("a", "vuoto"), "w").close()
        os.symlink(self.path("a"), self.path("a", "sub", "ciclo"))
        skipped = []
        self.client.download_tree(self.path("a"), self.path("b"), skipped=skipped)
        self.assertEqual(len(skipped), 1)
        with open(self.path("b", "sub", "è con spazio.txt")) as handle:
            self.assertEqual(handle.read(), "ciao")
        self.client.upload_tree(self.path("b"), self.path("c"))
        names = {e.name for e in self.client.listdir(self.path("c", "sub"))}
        self.assertEqual(names, {"è con spazio.txt"})
        self.client.rename(self.path("c"), self.path("d"))
        self.client.chmod(self.path("d", "vuoto"), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.path("d", "vuoto")).st_mode), 0o600)
        os.symlink(self.path("a"), self.path("d", "link"))
        self.client.remove_tree(self.path("d"))
        self.assertFalse(os.path.exists(self.path("d")))
        self.assertTrue(os.path.exists(self.path("a", "vuoto")))  # link non seguito

    def test_symlinks(self):
        with open(self.path("vero"), "w") as handle:
            handle.write("x")
        self.client.symlink("vero", self.path("relativo"))
        self.assertEqual(os.readlink(self.path("relativo")), "vero")
        self.client.symlink(self.path("manca"), self.path("rotto"))
        self.assertEqual(os.readlink(self.path("rotto")), self.path("manca"))
        with self.assertRaises(SftpError):
            self.client.symlink("vero", self.path("relativo"))

    def test_symlink_with_unexpected_argument_order_leaves_nothing(self):
        self.client.extensions.clear()  # ordine dello standard contro un server OpenSSH
        with self.assertRaises(SftpError):
            self.client.symlink(self.path("bersaglio"), self.path("nuovo"))
        self.assertEqual(os.listdir(self.root), [])

    def test_errors_and_cancel(self):
        with self.assertRaises(SftpError):
            self.client.download(self.path("manca"), self.path("x"))
        self.assertFalse(os.path.exists(self.path("x")))
        with open(self.path("big"), "wb") as handle:
            handle.write(b"x" * 4_000_000)
        with self.assertRaises(Cancelled):
            self.client.download(self.path("big"), self.path("y"), cancelled=lambda: True)
        self.assertEqual(sorted(os.listdir(self.root)), ["big"])
        self.assertTrue(self.client.exists(self.path("big")))  # la connessione regge


if __name__ == "__main__":
    unittest.main()
