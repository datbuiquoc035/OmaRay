import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import zlib


ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = ROOT / "bin" / "omaray-helper"
SPEC = importlib.util.spec_from_file_location("omaray_helper", HELPER_PATH)
if SPEC is None:
    from importlib.machinery import SourceFileLoader

    SPEC = importlib.util.spec_from_loader(
        "omaray_helper", SourceFileLoader("omaray_helper", str(HELPER_PATH))
    )
HELPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HELPER)


def _make_png(width, height):
    raw = b"".join(b"\x00" + b"\xff\x00\x00\xff" * width for _ in range(height))
    def chunk(tag, data):
        return (len(data).to_bytes(4, "big") + tag + data
                + (zlib.crc32(tag + data) & 0xffffffff).to_bytes(4, "big"))
    ihdr = (width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + b"\x08\x06\x00\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class HelperTests(unittest.TestCase):
    def test_settings_are_private_by_default_and_bounded(self):
        defaults = HELPER.normalize_settings({})
        self.assertFalse(defaults["webSuggestions"])

        settings = HELPER.normalize_settings({
            "webSuggestions": "yes",
            "maxApps": 999,
            "maxSuggestions": -5,
            "searchEngine": "invalid-value",
        })
        self.assertFalse(settings["webSuggestions"])
        self.assertEqual(settings["maxApps"], 24)
        self.assertEqual(settings["maxSuggestions"], 0)
        self.assertEqual(settings["searchEngine"], "g")

    def test_file_reader_rejects_symlinks_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "target").write_bytes(b"secret")
            (base / "link").symlink_to("target")
            (base / "large").write_bytes(b"x" * 9)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(HELPER.Denied):
                    HELPER.read_file(fd, "link", 64)
                with self.assertRaises(HELPER.Denied):
                    HELPER.read_file(fd, "large", 8)
            finally:
                os.close(fd)

    def test_deadline_reaps_the_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = (
                "import os,subprocess,sys,time; "
                "child=subprocess.Popen(['sleep','60']); "
                "open(sys.argv[1],'w').write(str(child.pid)); "
                "print('ready',flush=True); time.sleep(60)"
            )
            output, truncated = HELPER.run_bounded(
                [sys.executable, "-c", code, str(pid_file)], 1024, 0.2
            )
            self.assertTrue(truncated)
            self.assertIn(b"ready", output)
            child_pid = int(pid_file.read_text())
            for _ in range(50):
                if not Path("/proc") .joinpath(str(child_pid)).exists():
                    break
                time.sleep(0.02)
            self.assertFalse(Path("/proc").joinpath(str(child_pid)).exists())


    def test_write_settings_round_trip_through_a_scratch_home(self):
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".config" / "omarchy"
            config.mkdir(parents=True)
            env = dict(os.environ, HOME=home)
            written = subprocess.run(
                [str(HELPER_PATH), "write-settings"],
                input=b'{"maxApps": 999, "webSuggestions": true, "searchEngine": "yt"}',
                capture_output=True, env=env, timeout=30)
            self.assertEqual(written.returncode, 0, written.stderr)
            reply = json.loads(written.stdout.decode())
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["settings"]["maxApps"], 24)
            self.assertTrue(reply["settings"]["webSuggestions"])
            self.assertEqual(reply["settings"]["searchEngine"], "yt")

            stored = config / "omaray.json"
            self.assertTrue(stored.exists())
            self.assertEqual(stored.stat().st_mode & 0o777, 0o600)

            read = subprocess.run(
                [str(HELPER_PATH), "read-settings"],
                capture_output=True, env=env, timeout=30)
            reread = json.loads(read.stdout.decode())
            self.assertEqual(reread["settings"], reply["settings"])

    def test_write_settings_rejects_non_json(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".config" / "omarchy").mkdir(parents=True)
            env = dict(os.environ, HOME=home)
            bad = subprocess.run(
                [str(HELPER_PATH), "write-settings"],
                input=b"not json", capture_output=True, env=env, timeout=30)
            self.assertEqual(bad.returncode, 0)
            self.assertFalse(json.loads(bad.stdout.decode())["ok"])

    def test_emoji_normalizer_keeps_only_well_formed_entries(self):
        out = HELPER.normalize_emojis([
            {"e": "😀", "k": "grinning face"},
            {"e": "", "k": "empty glyph"},
            {"e": "😂"},
            "nope",
            {"e": "❤", "k": "  red   heart  "},
        ])
        self.assertEqual(out, [
            {"e": "😀", "k": "grinning face"},
            {"e": "❤", "k": "red heart"},
        ])
        self.assertEqual(HELPER.normalize_emojis({"e": "x"}), [])

    def test_usage_keys_cover_windows_emoji_and_hotkeys(self):
        now = int(time.time() * 1000)
        entry = {"count": 2, "last": now}
        usage = HELPER.normalize_usage({
            "win:term:bash": dict(entry),
            "emoji:3": dict(entry),
            "hotkey:close-window": dict(entry),
            "app:X": dict(entry),
            "evil:__proto__": dict(entry),
            "__proto__": dict(entry),
        })
        for key in ("win:term:bash", "emoji:3", "hotkey:close-window", "app:X"):
            self.assertIn(key, usage)
        self.assertNotIn("evil:__proto__", usage)
        self.assertNotIn("__proto__", usage)

    def test_script_resolver_refuses_missing_and_user_owned_files(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "script"
            owned.write_text("#!/bin/sh\n")
            env_home = os.environ.get("OMARCHY_PATH")
            try:
                os.environ["OMARCHY_PATH"] = directory
                with self.assertRaises(HELPER.Denied):
                    HELPER.omarchy_script("script")
                with self.assertRaises(HELPER.Denied):
                    HELPER.omarchy_script("no-such-file")
            finally:
                if env_home is None:
                    del os.environ["OMARCHY_PATH"]
                else:
                    os.environ["OMARCHY_PATH"] = env_home


    def test_dmenu_finish_writes_selection_and_signals_done(self):
        with tempfile.TemporaryDirectory() as directory:
            sel = str(Path(directory) / "selection")
            done = str(Path(directory) / "done")
            Path(sel).write_text("")
            picked = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", sel, done],
                input="Docs\t/home/pics".encode(),
                capture_output=True, timeout=30)
            self.assertEqual(picked.returncode, 0, picked.stderr)
            self.assertTrue(json.loads(picked.stdout.decode())["wrote"])
            self.assertEqual(Path(sel).read_text(), "Docs\t/home/pics\n")
            self.assertTrue(Path(done).exists())
            self.assertEqual(Path(done).read_bytes(), b"")

    def test_dmenu_finish_cancel_leaves_selection_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            sel = str(Path(directory) / "selection")
            done = str(Path(directory) / "done")
            Path(sel).write_text("")
            cancelled = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", sel, done],
                input=b"", capture_output=True, timeout=30)
            self.assertEqual(cancelled.returncode, 0)
            self.assertFalse(json.loads(cancelled.stdout.decode())["wrote"])
            self.assertEqual(Path(sel).read_text(), "")
            self.assertTrue(Path(done).exists())

    def test_dmenu_finish_refuses_symlinks_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "target").write_text("x")
            (base / "link").symlink_to("target")
            done = str(base / "done")
            refused = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", str(base / "link"), done],
                input=b"y", capture_output=True, timeout=30)
            self.assertFalse(json.loads(refused.stdout.decode())["ok"])
            self.assertFalse(Path(done).exists())
            relative = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", "relative", done],
                input=b"y", capture_output=True, timeout=30,
                cwd=directory)
            self.assertFalse(json.loads(relative.stdout.decode())["ok"])

    def test_dmenu_finish_confines_to_private_temp_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            # Non-private (0755) directory is rejected.
            os.chmod(base, 0o755)
            sel = base / "selection"
            done = base / "done"
            sel.write_text("keep")
            res = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", str(sel), str(done)],
                input=b"overwrite", capture_output=True, timeout=30)
            self.assertFalse(json.loads(res.stdout.decode())["ok"])
            self.assertEqual(sel.read_text(), "keep")
            self.assertFalse(done.exists())
            os.chmod(base, 0o700)

        # Different directories are rejected.
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            res = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish",
                 str(Path(d1) / "selection"), str(Path(d2) / "done")],
                input=b"y", capture_output=True, timeout=30)
            self.assertFalse(json.loads(res.stdout.decode())["ok"])
            self.assertFalse((Path(d2) / "done").exists())

        # Symlinked parent directory is rejected.
        with tempfile.TemporaryDirectory() as d1:
            link_dir = Path(str(d1) + "-link")
            link_dir.symlink_to(d1)
            try:
                res = subprocess.run(
                    [str(HELPER_PATH), "dmenu-finish",
                     str(link_dir / "selection"), str(link_dir / "done")],
                    input=b"y", capture_output=True, timeout=30)
                self.assertFalse(json.loads(res.stdout.decode())["ok"])
            finally:
                link_dir.unlink()

        # Directory outside temp root (e.g. home) is rejected without touching files.
        with tempfile.TemporaryDirectory(dir=Path.home()) as home_dir:
            sel = Path(home_dir) / "selection"
            done = Path(home_dir) / "done"
            sel.write_text("important")
            res = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", str(sel), str(done)],
                input=b"", capture_output=True, timeout=30)
            self.assertFalse(json.loads(res.stdout.decode())["ok"])
            self.assertEqual(sel.read_text(), "important")
            self.assertFalse(done.exists())

    def test_dmenu_finish_refuses_hardlinks_and_fifos(self):
        with tempfile.TemporaryDirectory() as ext_dir, tempfile.TemporaryDirectory() as picker_dir:
            ext_file = Path(ext_dir) / "secret"
            ext_file.write_text("keep-me")
            sel = Path(picker_dir) / "selection"
            done = Path(picker_dir) / "done"
            os.link(ext_file, sel)
            res = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", str(sel), str(done)],
                input=b"overwrite", capture_output=True, timeout=5)
            self.assertFalse(json.loads(res.stdout.decode())["ok"])
            self.assertEqual(ext_file.read_text(), "keep-me")
            self.assertFalse(done.exists())

        with tempfile.TemporaryDirectory() as picker_dir:
            sel = Path(picker_dir) / "selection"
            done = Path(picker_dir) / "done"
            os.mkfifo(sel)
            res = subprocess.run(
                [str(HELPER_PATH), "dmenu-finish", str(sel), str(done)],
                input=b"y", capture_output=True, timeout=5)
            self.assertFalse(json.loads(res.stdout.decode())["ok"])
            self.assertFalse(done.exists())


    def test_menu_normalizer_keeps_well_formed_rows(self):
        rows = HELPER.normalize_menu({
            "install": {"label": "Install", "icon": "x"},
            "install.vim": {"label": "Vim", "action": "omarchy-install-app Vim vim",
                            "when": "omarchy-pkg-missing vim"},
            "bad id!": {"label": "Bad"},
            "ok_id-1.2": "not a dict",
        })
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["install"]["parent"], "root")
        self.assertEqual(by_id["install"]["kind"], "menu")
        self.assertEqual(by_id["install.vim"]["parent"], "install")
        self.assertEqual(by_id["install.vim"]["kind"], "action")
        self.assertNotIn("bad id!", by_id)
        self.assertNotIn("ok_id-1.2", by_id)
        self.assertEqual(HELPER.normalize_menu([]), [])

    def test_menu_guards_answer_true_false_and_drop_garbage(self):
        proc = subprocess.run(
            [str(HELPER_PATH), "menu-guards"],
            input=b'{"a.b": "true", "c.d": "false", "evil!id": "true", "e.f": "", "g.h": {"when": "true", "checked": "true", "disabled": "false"}}',
            capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.decode())
        guards = payload["guards"]
        self.assertTrue(guards["a.b"])
        self.assertFalse(guards["c.d"])
        self.assertTrue(guards["g.h"])
        self.assertTrue(payload["checked"]["g.h"])
        self.assertFalse(payload["disabled"]["g.h"])
        self.assertNotIn("evil!id", guards)
        self.assertNotIn("e.f", guards)

    def test_menu_guards_reject_non_json(self):
        proc = subprocess.run(
            [str(HELPER_PATH), "menu-guards"],
            input=b"nope", capture_output=True, timeout=30)
        self.assertFalse(json.loads(proc.stdout.decode())["ok"])

    def test_user_menu_extensions_read_from_scratch_home(self):
        with tempfile.TemporaryDirectory() as home:
            ext = Path(home) / ".config" / "omarchy" / "extensions"
            ext.mkdir(parents=True)
            (ext / "omarchy-menu.jsonc").write_text(
                '// comment\n{"my.tool": {"label": "Mine", "action": "run-it",},}')
            real_home = os.environ.get("HOME")
            os.environ["HOME"] = home
            try:
                rows = HELPER._read_menu_jsonc(False)
            finally:
                if real_home is None:
                    del os.environ["HOME"]
                else:
                    os.environ["HOME"] = real_home
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], "my.tool")
            self.assertEqual(rows[0]["parent"], "my")


    def test_clipboard_reads_omarchy_history_not_omaray_state(self):
        with tempfile.TemporaryDirectory() as home:
            owned = Path(home) / ".local" / "state" / "omarchy"
            owned.mkdir(parents=True)
            (owned / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": "hello clipboard"}]))
            # A decoy in the plugin's own state dir must never be consulted.
            decoy = Path(home) / ".local" / "state" / "omaray"
            decoy.mkdir(parents=True)
            (decoy / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": "wrong file"}]))
            env = dict(os.environ, HOME=home)
            proc = subprocess.run(
                [str(HELPER_PATH), "read-clipboard"],
                capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"])
            self.assertEqual(len(reply["items"]), 1)
            self.assertEqual(reply["items"][0]["title"], "hello clipboard")

    def test_clipboard_read_is_empty_without_history(self):
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".local", "state").mkdir(parents=True)
            env = dict(os.environ, HOME=home)
            proc = subprocess.run(
                [str(HELPER_PATH), "read-clipboard"],
                capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["items"], [])

    def _wl_copy_stub(self, directory):
        """A wl-copy that records what it was handed and what was visible in argv.

        Returning a path with `wl-copy` in it makes the helper spawn this
        instead of the real one. The stub runs while the helper is still alive
        and blocked on it, which is the one moment where /proc/<pid>/cmdline
        for the helper is on screen to any other local user.
        """
        bin_dir = Path(directory) / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        stub = bin_dir / "wl-copy"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "def cmdline(pid):\n"
            "    raw = open('/proc/%s/cmdline' % pid, 'rb').read()\n"
            "    return [a.decode('utf-8', 'replace') for a in raw.split(b'\\x00')[:-1]]\n"
            "stdin = sys.stdin.buffer.read()\n"
            "record = {\n"
            "    'argv': sys.argv[1:],\n"
            "    'self_cmdline': cmdline('self'),\n"
            "    'parent_cmdline': cmdline(os.getppid()),\n"
            "    'stdin': stdin.decode('utf-8', 'replace'),\n"
            "    'saw_in_any_cmdline': False,\n"
            "}\n"
            "for entry in os.listdir('/proc'):\n"
            "    if not entry.isdigit():\n"
            "        continue\n"
            "    try:\n"
            "        raw = open('/proc/%s/cmdline' % entry, 'rb').read()\n"
            "    except OSError:\n"
            "        continue\n"
            "    if stdin and stdin in raw:\n"
            "        record['saw_in_any_cmdline'] = True\n"
            "open(os.environ['WL_COPY_RECORD'], 'w').write(json.dumps(record))\n")
        stub.chmod(0o755)
        return bin_dir

    def _run_copy(self, home, argv, stdin, record):
        """Run a helper command with a stubbed wl-copy; return its reply.

        Returns (reply, record). `stdin` is what the caller sends on the pipe,
        which for both commands is the text that must never reach argv.
        """
        with tempfile.TemporaryDirectory() as sandbox:
            bin_dir = self._wl_copy_stub(sandbox)
            env = dict(os.environ, HOME=home, PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
                       WL_COPY_RECORD=record)
            proc = subprocess.run(
                [str(HELPER_PATH)] + argv, input=stdin.encode("utf-8"),
                capture_output=True, env=env, timeout=30)
            reply = json.loads(proc.stdout.decode())
        path = Path(record)
        return reply, (json.loads(path.read_text()) if path.stat().st_size else None)

    def test_clipboard_copy_takes_the_title_on_stdin_not_argv(self):
        # The reported leak: `title` is the first CLIP_TITLE_CHARS of the real
        # clipboard text, so for an entry this short it is the secret verbatim.
        # argv is world-readable through /proc/<pid>/cmdline wherever /proc is
        # mounted without hidepid, which is the default almost everywhere.
        secret = "pw-4f2a-9c"
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / ".local" / "state" / "omarchy"
            state.mkdir(parents=True)
            (state / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": secret}]))
            with tempfile.NamedTemporaryFile(suffix=".json") as record:
                reply, seen = self._run_copy(
                    home, ["clipboard-copy", "0"], secret, record.name)
                self.assertTrue(reply["ok"], reply)

            # The secret reached wl-copy, so the copy did happen...
            self.assertEqual(seen["stdin"], secret)
            # ...entirely over the pipe, and nowhere in any process arguments.
            self.assertFalse(seen["saw_in_any_cmdline"],
                             "clipboard text leaked into a /proc cmdline")
            self.assertNotIn(secret, " ".join(seen["parent_cmdline"]))
            # argv[0] is however the shebang resolved the interpreter, so the
            # assertion is on the operands: the index, and nothing else.
            self.assertTrue(seen["parent_cmdline"][0].endswith("python3"))
            self.assertEqual(seen["parent_cmdline"][1:],
                             [str(HELPER_PATH), "clipboard-copy", "0"])
            # wl-copy itself is handed the text on stdin, never as an operand. Its own
            # argv is the interpreter plus the script and nothing else.
            self.assertEqual(seen["argv"], [])
            self.assertEqual(len(seen["self_cmdline"]), 2)
            self.assertTrue(seen["self_cmdline"][1].endswith("/wl-copy"))

    def test_clipboard_copy_still_rejects_a_title_that_no_longer_matches(self):
        # Re-identification is the whole reason the title exists at all: the
        # history can shift between the row being drawn and Enter.
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / ".local" / "state" / "omarchy"
            state.mkdir(parents=True)
            (state / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": "current entry"}]))
            with tempfile.NamedTemporaryFile(suffix=".json") as record:
                reply, _ = self._run_copy(home, ["clipboard-copy", "0"],
                                          "stale entry", record.name)
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["error"], "clipboard entry changed")

    def test_clipboard_copy_rejects_an_oversized_title(self):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / ".local" / "state" / "omarchy"
            state.mkdir(parents=True)
            (state / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": "x" * 4000}]))
            with tempfile.NamedTemporaryFile(suffix=".json") as record:
                reply, _ = self._run_copy(home, ["clipboard-copy", "0"],
                                          "x" * 4000, record.name)
            self.assertFalse(reply["ok"])
            self.assertIn("stdin exceeded", reply["error"])

    def test_copy_text_takes_the_text_on_stdin_not_argv(self):
        # Calculator, unit, date, colour and emoji rows all land here. The
        # values are derived rather than raw copied secrets, but they are still
        # user data crossing a channel any local user can read off /proc.
        # An emoji is one of the real payloads and cannot collide with an
        # unrelated process during the /proc sweep.
        text = "\U0001d11e"
        with tempfile.TemporaryDirectory() as home:
            with tempfile.NamedTemporaryFile(suffix=".json") as record:
                reply, seen = self._run_copy(home, ["copy-text"], text, record.name)
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(reply["copied"], len(text.encode("utf-8")))
            self.assertEqual(seen["stdin"], text)
            self.assertFalse(seen["saw_in_any_cmdline"],
                             "copy text leaked into a /proc cmdline")
            self.assertTrue(seen["parent_cmdline"][0].endswith("python3"))
            self.assertEqual(seen["parent_cmdline"][1:],
                             [str(HELPER_PATH), "copy-text"])

    def test_copy_text_refuses_empty_and_nul(self):
        with tempfile.TemporaryDirectory() as home:
            with tempfile.NamedTemporaryFile(suffix=".json") as record:
                reply, _ = self._run_copy(home, ["copy-text"], "", record.name)
                self.assertFalse(reply["ok"])
                reply, _ = self._run_copy(home, ["copy-text"], "a\x00b", record.name)
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"], "text contains NUL")

    def test_clip_title_flattens_caps_and_truncates(self):
        self.assertEqual(HELPER._clip_title("  a\tb\n c  "), "a b c")
        self.assertEqual(HELPER._clip_title("   "), "")
        long = "x" * (HELPER.CLIP_TITLE_CHARS + 50)
        self.assertEqual(HELPER._clip_title(long), "x" * HELPER.CLIP_TITLE_CHARS + "…")
        # A capped title always fits the stdin allowance, at worst 4 bytes/char.
        self.assertLessEqual(len(HELPER._clip_title(long).encode("utf-8")),
                             HELPER.CLIP_TITLE_BYTES)

    def test_file_preview_text_dir_image_and_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            text_file = base / "notes.txt"
            text_file.write_text("hello preview\nsecond line\n")
            sub = base / "sub"
            sub.mkdir()
            (sub / "a").write_text("x")
            img = base / "pic.png"
            img.write_bytes(_make_png(64, 64))
            binary = base / "blob.bin"
            binary.write_bytes(b"\x00\x01\x02abc")

            def preview(path):
                proc = subprocess.run(
                    [str(HELPER_PATH), "file-preview", str(path)],
                    capture_output=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                reply = json.loads(proc.stdout.decode())
                self.assertTrue(reply["ok"])
                return reply["preview"]

            text = preview(text_file)
            self.assertFalse(text["isDir"])
            self.assertEqual(text["kind"], "text")
            self.assertIn("hello preview", text["snippet"])
            self.assertFalse(text["truncated"])

            folder = preview(sub)
            self.assertTrue(folder["isDir"])
            self.assertEqual(folder["childCount"], 1)

            image = preview(img)
            self.assertTrue(image["isImage"])
            self.assertEqual(image["kind"], "image")
            self.assertEqual(image["snippet"], "")
            self.assertTrue(image["thumbData"].startswith("data:image/png;base64,"))

            blob = preview(binary)
            self.assertEqual(blob["kind"], "binary")
            self.assertTrue(blob["binary"])

            missing = preview(base / "nope.txt")
            self.assertTrue(missing.get("unavailable"))

    def test_file_preview_rejects_relative_paths(self):
        proc = subprocess.run(
            [str(HELPER_PATH), "file-preview", "relative/path"],
            capture_output=True, timeout=30)
        self.assertFalse(json.loads(proc.stdout.decode())["ok"])

    def test_file_preview_rejects_spoofed_oversized_and_bomb_images(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)

            def preview(path):
                proc = subprocess.run(
                    [str(HELPER_PATH), "file-preview", str(path)],
                    capture_output=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                reply = json.loads(proc.stdout.decode())
                self.assertTrue(reply["ok"])
                return reply["preview"]

            # Non-image bytes with a .png extension must not be flagged as an image.
            spoofed = base / "fake.png"
            spoofed.write_bytes(b"not really a png file")
            r_spoof = preview(spoofed)
            self.assertFalse(r_spoof["isImage"])
            self.assertNotEqual(r_spoof["kind"], "image")

            # Decompression bomb PNG (20000x20000 in IHDR) must not be flagged as an image.
            ihdr_data = (20000).to_bytes(4, "big") + (20000).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"
            bomb = base / "bomb.png"
            bomb.write_bytes(b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00")
            r_bomb = preview(bomb)
            self.assertFalse(r_bomb["isImage"])
            self.assertNotEqual(r_bomb["kind"], "image")

            # Valid decodable PNG (512x512) is flagged as an image and returns a bounded PNG thumbnail.
            good = base / "good.png"
            good.write_bytes(_make_png(512, 512))
            r_good = preview(good)
            self.assertTrue(r_good["isImage"])
            self.assertEqual(r_good["kind"], "image")
            self.assertTrue(r_good["thumbData"].startswith("data:image/png;base64,"))
            thumb_bytes = base64.b64decode(r_good["thumbData"].split(",", 1)[1])
            self.assertEqual(thumb_bytes[:8], b"\x89PNG\r\n\x1a\n")
            tw = int.from_bytes(thumb_bytes[16:20], "big")
            th = int.from_bytes(thumb_bytes[20:24], "big")
            self.assertLessEqual(tw, HELPER.PREVIEW_THUMB_MAX_PX)
            self.assertLessEqual(th, HELPER.PREVIEW_THUMB_MAX_PX)

            # Header-only / corrupt PNG that cannot be decoded into a thumbnail falls back to generic preview.
            small_ihdr = (128).to_bytes(4, "big") + (128).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"
            corrupt = base / "corrupt.png"
            corrupt.write_bytes(b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + small_ihdr + b"\x00\x00\x00\x00")
            r_corrupt = preview(corrupt)
            self.assertFalse(r_corrupt["isImage"])
            self.assertNotIn("thumbData", r_corrupt)

            # Oversized sparse PNG (> PREVIEW_IMAGE_MAX_BYTES) is not flagged as an image.
            huge = base / "huge.png"
            with open(huge, "wb") as f:
                f.write(_make_png(64, 64))
                f.truncate(HELPER.PREVIEW_IMAGE_MAX_BYTES + 1024)
            r_huge = preview(huge)
            self.assertFalse(r_huge["isImage"])
            self.assertNotEqual(r_huge["kind"], "image")

            # Missing/unavailable dimensions (PNG without IHDR, ICO/AVIF without dims,
            # SVG without pixel/viewBox dims, JPEG without SOF) must fall back to generic file preview.
            no_ihdr = base / "no_ihdr.png"
            no_ihdr.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 40)
            self.assertFalse(preview(no_ihdr)["isImage"])

            no_sof_jpg = base / "no_sof.jpg"
            no_sof_jpg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 20 + b"\xff\xd9")
            self.assertFalse(preview(no_sof_jpg)["isImage"])

            no_dims_ico = base / "no_dims.ico"
            no_dims_ico.write_bytes(b"\x00\x00\x01\x00\x01\x00" + b"\x00" * 4)
            self.assertFalse(preview(no_dims_ico)["isImage"])

            no_ispe_avif = base / "no_ispe.avif"
            no_ispe_avif.write_bytes(b"\x00\x00\x00\x14ftypavif\x00\x00\x00\x00avif")
            self.assertFalse(preview(no_ispe_avif)["isImage"])

            pct_svg = base / "pct.svg"
            pct_svg.write_text('<svg width="100%" height="100%"></svg>')
            self.assertFalse(preview(pct_svg)["isImage"])

            huge_svg = base / "huge.svg"
            huge_svg.write_text('<svg width="20000" height="20000"></svg>')
            self.assertFalse(preview(huge_svg)["isImage"])

            good_svg = base / "good.svg"
            good_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="24"/></svg>')
            r_svg = preview(good_svg)
            self.assertTrue(r_svg["isImage"])
            self.assertEqual(r_svg["imageWidth"], 64)
            self.assertEqual(r_svg["imageHeight"], 64)
            self.assertTrue(r_svg["thumbData"].startswith("data:image/png;base64,"))

            # When thumbnail decoding hits its deadline, cmd_file_preview falls back to file metadata.
            orig_deadline = HELPER.PREVIEW_THUMB_DEADLINE
            orig_code = HELPER._THUMB_WORKER_CODE
            try:
                HELPER.PREVIEW_THUMB_DEADLINE = 0.05
                HELPER._THUMB_WORKER_CODE = "import time\ntime.sleep(5)\n"
                stalled_png = base / "stalled.png"
                stalled_png.write_bytes(_make_png(64, 64))
                buf = io.StringIO()
                old_stdout = sys.stdout
                sys.stdout = buf
                try:
                    t0 = time.monotonic()
                    HELPER.cmd_file_preview([str(stalled_png)])
                    elapsed = time.monotonic() - t0
                finally:
                    sys.stdout = old_stdout
                self.assertLess(elapsed, 1.5)
                reply = json.loads(buf.getvalue())
                self.assertTrue(reply["ok"])
                meta = reply["preview"]
                self.assertFalse(meta["isImage"])
                self.assertEqual(meta["ext"], "png")
                self.assertGreater(meta["size"], 0)
                self.assertNotIn("thumbData", meta)
            finally:
                HELPER.PREVIEW_THUMB_DEADLINE = orig_deadline
                HELPER._THUMB_WORKER_CODE = orig_code

            # run_bounded must not block on large stdin (> pipe buffer) when the child ignores stdin.
            t0 = time.monotonic()
            out, trunc = HELPER.run_bounded(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                1024, 0.1, stdin_bytes=b"x" * (512 * 1024),
            )
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertTrue(trunc)
            self.assertEqual(out, b"")

    def test_dmenu_onchange_runs_command_and_returns_applied(self):
        proc = subprocess.run(
            [str(HELPER_PATH), "dmenu-onchange"],
            input=json.dumps({
                "command": [sys.executable, "-c", "import sys; print(sys.argv[1])"],
                "selected": ["US", "Vietnamese"],
            }).encode("utf-8"),
            capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reply = json.loads(proc.stdout.decode())
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["applied"], ["US", "Vietnamese"])

    def test_dock_pinned_reads_user_shell_json(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".config" / "omarchy"
            cfg.mkdir(parents=True)
            (cfg / "shell.json").write_text(json.dumps({
                "version": 1,
                "dock": {"pinned": ["org.gnome.Nautilus.desktop", "chromium", "bad id!"]},
            }))
            env = dict(os.environ, HOME=home)
            proc = subprocess.run(
                [str(HELPER_PATH), "dock-pinned"],
                capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["pinned"], ["org.gnome.Nautilus", "chromium"])

    def test_read_icons_prefers_highest_resolution_over_16x16(self):
        with tempfile.TemporaryDirectory() as home:
            low = Path(home) / ".local" / "share" / "icons" / "hicolor" / "16x16" / "apps"
            high = Path(home) / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps"
            low.mkdir(parents=True)
            high.mkdir(parents=True)
            (low / "steam.png").write_bytes(b"low")
            (high / "steam.png").write_bytes(b"high")
            env = dict(os.environ, HOME=home, XDG_DATA_DIRS="/nonexistent")
            proc = subprocess.run(
                [str(HELPER_PATH), "read-icons"],
                capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["icons"]["steam"], str(high / "steam.png"))

    def test_apply_menu_translations_preserves_english_in_aliases(self):
        items = HELPER.normalize_menu({
            "appearance": {"label": "Appearance", "aliases": ["style"]},
            "appearance.theme": {"label": "Theme", "action": "run"},
        })
        catalog = {
            "appearance": {"label": "Giao diện"},
            "appearance.theme": {"label": "Chủ đề"},
        }
        translated = HELPER._apply_menu_translations(items, catalog)
        by_id = {r["id"]: r for r in translated}
        self.assertEqual(by_id["appearance"]["label"], "Giao diện")
        self.assertIn("Appearance", by_id["appearance"]["aliases"])
        self.assertIn("style", by_id["appearance"]["aliases"])
        self.assertEqual(by_id["appearance.theme"]["label"], "Chủ đề")
        self.assertIn("Theme", by_id["appearance.theme"]["aliases"])

    def _clipboard_provider(self, directory, mode="normal", text="hello\nworld"):
        """Spawn a separate clipboard provider process advertising text over a socket.

        The provider runs as an independent process listening on `provider.sock`
        and advertising the current clipboard offer in `offer.json`. `wl-paste`
        connects to `provider.sock` only when a consumer actually requests the
        clipboard payload, and the provider records every payload request in
        `requests.json`.
        """
        base = Path(directory)
        bin_dir = base / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        sock_path = base / "provider.sock"
        offer_file = base / "advertised_offer.json"
        requests_file = base / "payload_requests.json"
        offer_file.write_text(json.dumps({
            "mode": mode,
            "text": text,
            "generation": 1,
        }))
        requests_file.write_text(json.dumps([]))

        server_code = (
            "import json, os, socket, sys, time\n"
            "sock_path, offer_path, req_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "srv.bind(sock_path)\n"
            "srv.listen(8)\n"
            "srv.settimeout(0.2)\n"
            "while os.path.exists(sock_path):\n"
            "    try:\n"
            "        conn, _ = srv.accept()\n"
            "    except socket.timeout:\n"
            "        continue\n"
            "    except OSError:\n"
            "        break\n"
            "    try:\n"
            "        meta = json.loads(conn.recv(1024).decode('utf-8', 'replace') or '{}')\n"
            "        offer = json.loads(open(offer_path).read())\n"
            "        reqs = json.loads(open(req_path).read())\n"
            "        entry = {\n"
            "            'argv': meta.get('argv', []),\n"
            "            'client_pid': meta.get('pid'),\n"
            "            'child_pid': meta.get('child_pid'),\n"
            "            'generation': offer.get('generation', 1),\n"
            "            'bytes_sent': 0,\n"
            "        }\n"
            "        reqs.append(entry)\n"
            "        open(req_path, 'w').write(json.dumps(reqs))\n"
            "        mode = offer.get('mode', 'normal')\n"
            "        if mode == 'normal':\n"
            "            data = offer.get('text', '').encode('utf-8')\n"
            "            conn.sendall(data)\n"
            "            entry['bytes_sent'] = len(data)\n"
            "            open(req_path, 'w').write(json.dumps(reqs))\n"
            "        elif mode == 'oversized':\n"
            "            chunk = b'A' * 1024\n"
            "            for _ in range(1024):\n"
            "                conn.sendall(chunk)\n"
            "                entry['bytes_sent'] += len(chunk)\n"
            "                open(req_path, 'w').write(json.dumps(reqs))\n"
            "        elif mode == 'trickle':\n"
            "            for i in range(100):\n"
            "                piece = ('chunk-%d ' % i).encode('utf-8')\n"
            "                conn.sendall(piece)\n"
            "                entry['bytes_sent'] += len(piece)\n"
            "                open(req_path, 'w').write(json.dumps(reqs))\n"
            "                time.sleep(0.15)\n"
            "    except OSError:\n"
            "        pass\n"
            "    finally:\n"
            "        try:\n"
            "            conn.close()\n"
            "        except OSError:\n"
            "            pass\n"
        )
        provider_proc = subprocess.Popen(
            [sys.executable, "-c", server_code, str(sock_path), str(offer_file), str(requests_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (provider_proc.terminate(), provider_proc.wait(timeout=5)))
        for _ in range(50):
            if sock_path.exists():
                break
            time.sleep(0.02)

        stub = bin_dir / "wl-paste"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, socket, subprocess, sys\n"
            "child = subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "sock.connect(os.environ['CLIP_PROVIDER_SOCK'])\n"
            "sock.sendall(json.dumps({'argv': sys.argv[1:], 'pid': os.getpid(), 'child_pid': child.pid}).encode('utf-8'))\n"
            "try:\n"
            "    while True:\n"
            "        data = sock.recv(4096)\n"
            "        if not data:\n"
            "            break\n"
            "        sys.stdout.buffer.write(data)\n"
            "        sys.stdout.buffer.flush()\n"
            "except BrokenPipeError:\n"
            "    pass\n"
            "finally:\n"
            "    child.terminate()\n"
            "    sock.close()\n"
        )
        stub.chmod(0o755)
        env = dict(
            os.environ,
            HOME=directory,
            PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
            CLIP_PROVIDER_SOCK=str(sock_path),
            CLIP_OFFER_FILE=str(offer_file),
            CLIP_REQUESTS_FILE=str(requests_file),
        )
        return env, offer_file, requests_file

    def test_clipboard_change_alone_does_not_request_foreign_payload(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".config" / "omarchy").mkdir(parents=True)
            state = Path(home) / ".local" / "state" / "omarchy"
            state.mkdir(parents=True)
            (state / "clipboard-history.json").write_text(
                json.dumps([{"type": "text", "text": "saved history item"}]))
            env, offer_file, requests_file = self._clipboard_provider(
                home, mode="oversized", text="x" * 100000)

            # Advertise multiple clipboard changes from the foreign provider
            # while the shell/helper performs open and clipboard-history reads.
            for gen in (1, 2, 3):
                offer_file.write_text(json.dumps({
                    "mode": "oversized",
                    "text": "foreign-offer-%d" % gen,
                    "generation": gen,
                }))
                for cmd in ("read-settings", "read-usage", "read-clipboard"):
                    proc = subprocess.run(
                        [str(HELPER_PATH), cmd],
                        capture_output=True, env=env, timeout=10)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertTrue(json.loads(proc.stdout.decode())["ok"])

            # Neither advertising text nor reading clipboard history may ever
            # pull the live offer's payload from the provider.
            requests = json.loads(requests_file.read_text())
            self.assertEqual(requests, [])

            # Static guarantee on the QML side: OmaRay must not instantiate
            # Qt's native TextInput/TextEdit/TextField, whose QQuickTextInput
            # constructor wires QClipboard::dataChanged -> q_canPasteChanged()
            # -> mimeData->text() automatically on Qt 6.12.0.
            qml_source = (ROOT / "OmaRay.qml").read_text(encoding="utf-8")
            self.assertIsNone(
                HELPER.re.search(r"\b(?:TextInput|TextEdit|TextField)\s*\{", qml_source))

    def test_paste_text_reads_and_normalizes_from_clipboard_provider(self):
        with tempfile.TemporaryDirectory() as home:
            env, _, requests_file = self._clipboard_provider(
                home, mode="normal", text="hello\nworld\tfrom\x07clipboard")
            proc = subprocess.run(
                [str(HELPER_PATH), "paste-text"],
                capture_output=True, env=env, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["text"], "hello world from clipboard")
            self.assertFalse(reply["truncated"])

            requests = json.loads(requests_file.read_text())
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["argv"], ["--type", "text", "--no-newline"])

    def test_paste_text_stops_at_byte_limit_and_reaps_provider(self):
        with tempfile.TemporaryDirectory() as home:
            env, _, requests_file = self._clipboard_provider(home, mode="oversized")
            started = time.monotonic()
            proc = subprocess.run(
                [str(HELPER_PATH), "paste-text"],
                capture_output=True, env=env, timeout=10)
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"], reply)
            self.assertTrue(reply["truncated"])
            self.assertEqual(len(reply["text"]), HELPER.PASTE_CHARS)
            self.assertEqual(reply["text"], "A" * HELPER.PASTE_CHARS)
            # Stops immediately on reaching PASTE_BYTES without waiting for the
            # provider's 60s sleep.
            self.assertLess(elapsed, 3.0)

            requests = json.loads(requests_file.read_text())
            self.assertEqual(len(requests), 1)
            child_pid = requests[0]["child_pid"]
            for _ in range(50):
                if not Path("/proc", str(child_pid)).exists():
                    break
                time.sleep(0.02)
            self.assertFalse(Path("/proc", str(child_pid)).exists())

    def test_paste_text_stops_at_total_deadline_when_provider_trickles_chunks(self):
        with tempfile.TemporaryDirectory() as home:
            env, _, requests_file = self._clipboard_provider(home, mode="trickle")
            started = time.monotonic()
            proc = subprocess.run(
                [str(HELPER_PATH), "paste-text"],
                capture_output=True, env=env, timeout=10)
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reply = json.loads(proc.stdout.decode())
            self.assertTrue(reply["ok"], reply)
            self.assertTrue(reply["truncated"])
            self.assertTrue(reply["text"].startswith("chunk-0 "))
            # Total wall-clock deadline cuts off a chunk trickle that would
            # keep a per-iteration 1s wait alive for 15 seconds.
            self.assertLess(elapsed, HELPER.PASTE_DEADLINE + 2.5)

            requests = json.loads(requests_file.read_text())
            self.assertEqual(len(requests), 1)
            child_pid = requests[0]["child_pid"]
            for _ in range(50):
                if not Path("/proc", str(child_pid)).exists():
                    break
                time.sleep(0.02)
            self.assertFalse(Path("/proc", str(child_pid)).exists())


if __name__ == "__main__":
    unittest.main()
