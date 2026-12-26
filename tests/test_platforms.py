"""Comportamenti di macOS, simulati: nessuno di questi sostituisce una prova su un Mac."""

import ctypes
import os
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from test_core import SFTP_SERVER
from traghetto import config, edit, sshcmd, sync, system
from traghetto.keychain import NOT_FOUND, Keychain, KeychainError
from traghetto.sftp import SftpClient


def on_mac():
    return mock.patch.object(system, "MACOS", True)


class TerminalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp.name,
                                               "TRAGHETTO_CONFIG_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_command_file_keeps_arguments_intact_and_removes_itself(self):
        script = sshcmd.command_file(["printf", "%s|", "a b", "$HOME", "l'ora"])
        self.assertEqual(stat.S_IMODE(os.stat(script).st_mode), 0o700)
        output = subprocess.run([script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(output, "a b|$HOME|l'ora|")
        self.assertFalse(os.path.exists(script))

    def test_mac_terminals(self):
        site = config.Site(host="h")
        with on_mac(), mock.patch.object(sshcmd.subprocess, "Popen") as popen:
            sshcmd.open_terminal(site, "/var/www")
            sshcmd.open_terminal(site, "", "open -a iTerm")
            sshcmd.open_terminal(site, "", "kitty")
        default, iterm, kitty = [c.args[0] for c in popen.call_args_list]
        self.assertEqual(default[:3], ["open", "-a", "Terminal"])
        self.assertTrue(default[3].endswith(".command"))
        self.assertEqual(iterm[:3], ["open", "-a", "iTerm"])
        self.assertEqual(kitty[0], "kitty")
        with open(default[3]) as handle:
            content = handle.read()
        self.assertIn(f"ssh {site.id} --cwd /var/www", content)


class FrozenAppTest(unittest.TestCase):
    def test_packaged_app_relaunches_its_own_executable(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}), \
                mock.patch.object(sshcmd.sys, "frozen", True, create=True), \
                mock.patch.object(sshcmd.sys, "executable", "/App Prova/Traghetto"):
            self.assertEqual(sshcmd.self_argv(), ["/App Prova/Traghetto"])
            with open(sshcmd.askpass_script()) as handle:
                script = handle.read()
        self.assertIn("PYINSTALLER_RESET_ENVIRONMENT=1", script)
        self.assertIn("exec '/App Prova/Traghetto' \"$@\"", script)


class ProgramsTest(unittest.TestCase):
    def test_editor_inside_an_application_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            subl = os.path.join(tmp, "subl-di-prova")
            with open(subl, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(subl, 0o755)
            with on_mac(), mock.patch.object(system, "MAC_BIN_DIRS", [tmp]):
                self.assertEqual(edit.editor_argv("subl-di-prova", "/f"), [subl, "/f"])

    def test_application_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("Zed.app", "anteprima.app", "non-app"):
                os.mkdir(os.path.join(tmp, name))
            found = system.mac_applications([tmp, tmp + "/manca"])
        self.assertEqual([name for name, _ in found], ["anteprima", "Zed"])

    def test_trash_fallback_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            trash = os.path.join(tmp, "Trash")
            os.mkdir(trash)
            for text in ("uno", "due"):
                path = os.path.join(tmp, "a.txt")
                with open(path, "w") as handle:
                    handle.write(text)
                system.into_folder(path, trash)
            self.assertEqual(sorted(os.listdir(trash)), ["a 2.txt", "a.txt"])

    def test_long_runtime_path_falls_back_to_a_short_one(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp + "/" + "x" * 80}):
            path = config.runtime_dir()
        self.assertEqual(str(path), f"/tmp/traghetto-{os.getuid()}")


class FakeSecurity:
    """Imita le funzioni di Security.framework usate da Keychain."""

    def __init__(self):
        self.items, self.calls, self.failure = {}, [], 0

    def SecKeychainFindGenericPassword(self, _chain, _n, _service, length, account,
                                       size, data, item):
        key = account[:length]
        if self.failure:
            return self.failure
        if key not in self.items:
            return NOT_FOUND
        self.buffer = ctypes.create_string_buffer(self.items[key])
        size._obj.value = len(self.items[key])
        data._obj.value = ctypes.addressof(self.buffer)
        item._obj.value = 1
        self.found = key
        return 0

    def SecKeychainAddGenericPassword(self, _chain, _n, _service, length, account,
                                      size, data, _item):
        self.calls.append("add")
        self.items[account[:length]] = data[:size]
        return 0

    def SecKeychainItemModifyAttributesAndData(self, _item, _attributes, size, data):
        self.calls.append("modify")
        self.items[self.found] = data[:size]
        return 0

    def SecKeychainItemDelete(self, _item):
        del self.items[self.found]
        return 0

    def SecKeychainItemFreeContent(self, _attributes, _data):
        return 0


class KeychainTest(unittest.TestCase):
    def test_store_update_load_delete(self):
        security = FakeSecurity()
        keychain = Keychain(security, mock.Mock())
        self.assertIsNone(keychain.load("sito"))
        keychain.store("sito", "perché")
        keychain.store("sito", "nuova")
        self.assertEqual(security.calls, ["add", "modify"])
        self.assertEqual(keychain.load("sito"), "nuova")
        keychain.delete("sito")
        keychain.delete("sito")  # già tolta: nessun errore
        self.assertIsNone(keychain.load("sito"))
        security.failure = -128
        with self.assertRaises(KeychainError):
            keychain.load("sito")


class CaseInsensitiveDiskTest(unittest.TestCase):
    def test_names_differing_only_by_case_are_left_alone(self):
        file, folder = sync.Node(False, 1, 100), sync.Node(True)
        local = {"Leggimi": file, "Dir": folder, "Dir/a": file}
        remote = {"LEGGIMI": file, "dir": folder, "dir/a": file, "dir/b": file}
        options = sync.Options(direction=sync.DOWNLOAD, delete=True, fold_case=True)
        actions = sync.compare(local, remote, options)
        self.assertEqual({a.op for a in actions}, {"conflict"})
        self.assertEqual(sorted(a.path for a in actions), ["Dir", "LEGGIMI"])
        apart = sync.compare(local, remote, sync.Options(
            direction=sync.DOWNLOAD, delete=True, fold_case=False))
        self.assertIn("delete_local", {a.op for a in apart})

    @unittest.skipUnless(SFTP_SERVER, "sftp-server non disponibile")
    def test_folder_download_does_not_overwrite_the_twin(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(tmp + "/src")
            for name in ("A.txt", "a.txt"):
                with open(f"{tmp}/src/{name}", "w") as handle:
                    handle.write(name)
            if len(os.listdir(tmp + "/src")) < 2:
                self.skipTest("il disco di prova non distingue le maiuscole")
            client = SftpClient([SFTP_SERVER])
            client.fold_case = True
            skipped = []
            try:
                client.download_tree(tmp + "/src", tmp + "/dst", skipped=skipped)
            finally:
                client.close()
            self.assertEqual((len(os.listdir(tmp + "/dst")), len(skipped)), (1, 1))


if __name__ == "__main__":
    unittest.main()
