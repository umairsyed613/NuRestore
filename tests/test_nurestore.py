import os
import tempfile
import textwrap
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import customtkinter as ctk

import nurestore as nm


class VersionGtTests(unittest.TestCase):
    def test_basic_ordering(self):
        self.assertTrue(nm._version_gt("1.0.1", "1.0.0"))
        self.assertTrue(nm._version_gt("2.0.0", "1.9.9"))
        self.assertFalse(nm._version_gt("1.0.0", "1.0.0"))
        self.assertFalse(nm._version_gt("1.0.0", "1.0.1"))

    def test_build_metadata_ignored(self):
        # Build metadata (after "+") shouldn't change the comparison result.
        self.assertFalse(nm._version_gt("1.0.0+build", "1.0.0"))
        self.assertFalse(nm._version_gt("1.0.0", "1.0.0+build"))


class OperationOutcomeTests(unittest.TestCase):
    def test_operation_outcome_success(self):
        self.assertEqual(nm._operation_outcome(5, 0), "success")

    def test_operation_outcome_partial(self):
        self.assertEqual(nm._operation_outcome(5, 2), "partial")

    def test_operation_outcome_failure(self):
        self.assertEqual(nm._operation_outcome(5, 5), "failure")
        self.assertEqual(nm._operation_outcome(0, 0), "failure")


class ResolveTargetVersionTests(unittest.TestCase):
    UPD = {"id": "Microsoft.EntityFrameworkCore", "latest": "11.0.0",
           "versions": ["10.0.14", "10.0.15", "11.0.0"]}

    def test_defaults_to_latest(self):
        self.assertEqual(nm._resolve_target_version(self.UPD, {}), "11.0.0")

    def test_uses_chosen_version_not_latest(self):
        chosen = {"Microsoft.EntityFrameworkCore": "10.0.15"}
        self.assertEqual(nm._resolve_target_version(self.UPD, chosen), "10.0.15")

    def test_ignores_stale_choice(self):
        chosen = {"Microsoft.EntityFrameworkCore": "9.9.9"}
        self.assertEqual(nm._resolve_target_version(self.UPD, chosen), "11.0.0")


class ApplyPackageUpdatesTests(unittest.TestCase):
    PROJECTS = {
        "C:/r/A/A.csproj": [("Pkg.One", "10.0.15"), ("Pkg.Two", "10.0.15")],
        "C:/r/B/B.csproj": [("Pkg.One", "10.0.15")],
        "C:/r/C/C.csproj": [("Pkg.Two", "10.0.15")],
    }

    def _run(self, fake):
        with mock.patch.object(nm.subprocess, "run", side_effect=fake):
            return nm._apply_package_updates(
                {k: list(v) for k, v in self.PROJECTS.items()}, None)

    def test_all_edits_finish_before_any_restore_and_restores_never_overlap(self):
        lock = threading.Lock()
        calls: list[str] = []
        active = {"restores": 0, "max_restores": 0}

        def fake(cmd, **_kw):
            kind = cmd[1]
            with lock:
                calls.append(kind)
                if kind == "restore":
                    active["restores"] += 1
                    active["max_restores"] = max(
                        active["max_restores"], active["restores"])
            if kind == "restore":
                threading.Event().wait(0.02)
                with lock:
                    active["restores"] -= 1
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.assertEqual(self._run(fake), [])
        self.assertEqual(calls.count("add"), 4)
        self.assertEqual(calls.count("restore"), 3)
        first_restore = calls.index("restore")
        self.assertNotIn("add", calls[first_restore:])
        self.assertEqual(active["max_restores"], 1)

    def test_exact_version_is_passed_to_dotnet_add(self):
        seen = []

        def fake(cmd, **_kw):
            if cmd[1] == "add":
                seen.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self._run(fake)
        for cmd in seen:
            self.assertEqual(cmd[cmd.index("--version") + 1], "10.0.15")
            self.assertIn("--no-restore", cmd)

    def test_failed_add_skips_restore_for_that_project_only(self):
        restored = []

        def fake(cmd, **_kw):
            if cmd[1] == "add" and cmd[2].endswith("B.csproj"):
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            if cmd[1] == "restore":
                restored.append(cmd[2])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        errors = self._run(fake)
        self.assertEqual(len(errors), 1)
        self.assertIn("B.csproj / Pkg.One: boom", errors[0])
        self.assertEqual(sorted(restored),
                         ["C:/r/A/A.csproj", "C:/r/C/C.csproj"])

    def test_transient_restore_error_is_retried_once(self):
        attempts = {"n": 0}

        def fake(cmd, **_kw):
            if cmd[1] == "restore" and cmd[2].endswith("A.csproj"):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    return SimpleNamespace(
                        returncode=1, stdout="",
                        stderr="error : Cannot create a file when that file "
                               "already exists.")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.assertEqual(self._run(fake), [])
        self.assertEqual(attempts["n"], 2)

    def test_real_restore_error_is_reported_without_retry(self):
        attempts = {"n": 0}

        def fake(cmd, **_kw):
            if cmd[1] == "restore" and cmd[2].endswith("A.csproj"):
                attempts["n"] += 1
                return SimpleNamespace(returncode=1, stdout="",
                                       stderr="error NU1202: incompatible")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        errors = self._run(fake)
        self.assertEqual(attempts["n"], 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("NU1202", errors[0])


class UpdateSelectionTests(unittest.TestCase):
    def setUp(self):
        self.app = object.__new__(nm.NuGetManagerApp)
        self.app.update_target_versions = {}
        self.upd_ef = {"id": "Microsoft.EntityFrameworkCore", "installed": "10.0.10",
                       "latest": "11.0.0",
                       "versions": ["10.0.14", "10.0.15", "11.0.0"],
                       "in_projects": ["C:/r/A/A.csproj", "C:/r/B/B.csproj"]}
        self.upd_http = {"id": "Microsoft.Extensions.Http", "installed": "10.0.10",
                         "latest": "11.0.0", "versions": ["10.0.15", "11.0.0"],
                         "in_projects": ["C:/r/A/A.csproj"]}

    def test_update_selected_uses_dropdown_version_not_latest(self):
        self.app.update_target_versions = {
            "Microsoft.EntityFrameworkCore": "10.0.15",
            "Microsoft.Extensions.Http": "10.0.15"}
        tasks = self.app._collect_update_tasks([self.upd_ef, self.upd_http])
        self.assertEqual(
            {(pkg, ver) for _proj, pkg, ver in tasks},
            {("Microsoft.EntityFrameworkCore", "10.0.15"),
             ("Microsoft.Extensions.Http", "10.0.15")})
        self.assertEqual(len(tasks), 3)

    def test_unpicked_package_still_defaults_to_latest(self):
        self.app.update_target_versions = {"Microsoft.Extensions.Http": "10.0.15"}
        tasks = self.app._collect_update_tasks([self.upd_ef, self.upd_http])
        versions = {pkg: ver for _p, pkg, ver in tasks}
        self.assertEqual(versions["Microsoft.EntityFrameworkCore"], "11.0.0")
        self.assertEqual(versions["Microsoft.Extensions.Http"], "10.0.15")

    def _app_with_marks(self, marked: set):
        self.app.updates_data = [self.upd_ef, self.upd_http]
        self.app._get_projects = lambda: ["a", "b"]
        self.app._is_solution = lambda: False
        badges = {}
        self.app.updates_list = SimpleNamespace(
            get_marked_ids=lambda: marked,
            set_badge=lambda pid, text: badges.__setitem__(pid, text))
        return badges

    def test_pick_on_ticked_package_applies_to_all_ticked(self):
        upd_other = {"id": "Other.Pkg", "installed": "1.0.0", "latest": "11.0.0",
                     "versions": ["11.0.0"], "in_projects": ["C:/r/A/A.csproj"]}
        self.app.updates_data = [self.upd_ef, self.upd_http, upd_other]
        self.app._get_projects = lambda: ["a", "b"]
        self.app._is_solution = lambda: False
        marked = {self.upd_ef["id"], self.upd_http["id"], "Other.Pkg"}
        badges = {}
        self.app.updates_list = SimpleNamespace(
            get_marked_ids=lambda: marked,
            set_badge=lambda pid, text: badges.__setitem__(pid, text))
        self.app._on_target_version_chosen(self.upd_ef["id"], "10.0.15")
        # Both packages offering 10.0.15 move; the one without it is untouched.
        self.assertEqual(self.app.update_target_versions,
                         {self.upd_ef["id"]: "10.0.15",
                          self.upd_http["id"]: "10.0.15"})
        self.assertEqual(set(badges), {self.upd_ef["id"], self.upd_http["id"]})

    def test_pick_on_unticked_package_only_changes_that_package(self):
        badges = self._app_with_marks({self.upd_http["id"]})
        self.app._on_target_version_chosen(self.upd_ef["id"], "10.0.15")
        self.assertEqual(self.app.update_target_versions,
                         {self.upd_ef["id"]: "10.0.15"})
        self.assertEqual(set(badges), {self.upd_ef["id"]})

    def test_badge_reflects_picked_version(self):
        self.app.update_target_versions = {"Microsoft.Extensions.Http": "10.0.15"}
        self.assertEqual(self.app._update_badge(self.upd_http, 1, False), "→ 10.0.15")


class VersionTests(unittest.TestCase):
    def test_version_is_semver(self):
        self.assertRegex(nm.__version__, r"^\d+\.\d+\.\d+$")

    def test_pyproject_reads_version_from_module(self):
        path = os.path.join(os.path.dirname(__file__), "..", "pyproject.toml")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn('dynamic = ["version"]', text)
        self.assertIn('attr = "nurestore.__version__"', text)

    def test_install_script_reads_same_version_pattern(self):
        path = os.path.join(os.path.dirname(__file__), "..", "scripts", "install_cli.ps1")
        with open(path, encoding="utf-8") as f:
            self.assertIn("__version__", f.read())


class NuGetSourceTests(unittest.TestCase):
    def test_copy_is_independent(self):
        s = nm.NuGetSource("k", "https://x/v3", True, "u", "p", "User", True)
        c = s.copy()
        c.url = "https://y"
        self.assertEqual(s.url, "https://x/v3")
        self.assertEqual(c.username, "u")


class ParseConfigTests(unittest.TestCase):
    def test_parses_sources_and_disabled_and_creds(self):
        xml = textwrap.dedent("""\
            <?xml version="1.0" encoding="utf-8"?>
            <configuration>
              <packageSources>
                <add key="nuget.org" value="https://api.nuget.org/v3/index.json" />
                <add key="my.feed"   value="https://feed.example/index.json" />
              </packageSources>
              <disabledPackageSources>
                <add key="my.feed" value="true" />
              </disabledPackageSources>
              <packageSourceCredentials>
                <my_x002E_feed>
                  <add key="Username" value="alice" />
                  <add key="ClearTextPassword" value="secret" />
                </my_x002E_feed>
              </packageSourceCredentials>
            </configuration>
            """)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "NuGet.Config")
            with open(path, "w", encoding="utf-8") as f:
                f.write(xml)
            sources, clear_all = nm._parse_config(path, "User", True)

        self.assertFalse(clear_all)
        keys = {s.key: s for s in sources}
        self.assertIn("nuget.org", keys)
        self.assertIn("my.feed", keys)
        self.assertTrue(keys["nuget.org"].enabled)
        self.assertFalse(keys["my.feed"].enabled)
        self.assertEqual(keys["my.feed"].username, "alice")
        self.assertEqual(keys["my.feed"].password, "secret")

    def test_machine_config_paths_returns_list(self):
        # Smoke: function should return a list, never raise.
        result = nm._machine_config_paths()
        self.assertIsInstance(result, list)

    def test_load_all_sources_includes_explicit_config_file(self):
        xml = textwrap.dedent("""\
            <?xml version="1.0" encoding="utf-8"?>
            <configuration>
              <packageSources>
                <add key="extra.feed" value="https://feed.example/index.json" />
              </packageSources>
            </configuration>
            """)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "custom.config")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(xml)

            sources = nm._load_all_sources(tmp, [cfg])

        loaded = next((s for s in sources if s.key == "extra.feed"), None)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.origin.startswith("Loaded Config"))
        self.assertFalse(loaded.user_managed)


class SolutionParsingTests(unittest.TestCase):
    def test_parse_slnx_discovers_project_paths(self):
        xml = textwrap.dedent("""\
            <?xml version="1.0" encoding="utf-8"?>
            <Solution>
              <Folder Name="src">
                <Project Path="src/App/App.csproj" />
                <Project Path="src/Lib/Lib.fsproj" />
                <Project Path="src/Tools/Tools.vbproj" />
              </Folder>
            </Solution>
            """)
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "App"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "Lib"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "Tools"), exist_ok=True)

            app = os.path.join(tmp, "src", "App", "App.csproj")
            lib = os.path.join(tmp, "src", "Lib", "Lib.fsproj")
            tools = os.path.join(tmp, "src", "Tools", "Tools.vbproj")
            for path in (app, lib, tools):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("<Project />")

            slnx = os.path.join(tmp, "Sample.slnx")
            with open(slnx, "w", encoding="utf-8") as f:
                f.write(xml)

            found = nm._parse_slnx(slnx)

        self.assertEqual(found, [app, lib, tools])

    def test_parse_sln_still_works(self):
        sln = textwrap.dedent("""\
            Microsoft Visual Studio Solution File, Format Version 12.00
            Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "App", "src\\App\\App.csproj", "{GUID}"
            EndProject
            """)
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "App"), exist_ok=True)
            app = os.path.join(tmp, "src", "App", "App.csproj")
            with open(app, "w", encoding="utf-8") as f:
                f.write("<Project />")

            sln_path = os.path.join(tmp, "Sample.sln")
            with open(sln_path, "w", encoding="utf-8") as f:
                f.write(sln)

            found = nm._parse_sln(sln_path)

        self.assertEqual(found, [app])


class SettingsTests(unittest.TestCase):
    def test_save_and_load_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            original = nm._settings_path
            try:
                nm._settings_path = lambda: path
                data = {
                    "last_base_dir": r"D:\Repos\ams-auth-service",
                    "loaded_config_path": r"D:\Repos\ams-auth-service\NuGet.Config",
                }
                nm._save_settings(data)
                self.assertEqual(nm._load_settings(), data)
            finally:
                nm._settings_path = original


class ProjectBadgeTests(unittest.TestCase):
    def test_project_scope_badge_for_solution(self):
        self.assertEqual(
            nm._project_scope_badge(2, 5, True),
            "· 2 of 5 projects")

    def test_project_scope_badge_hidden_for_single_project(self):
        self.assertEqual(nm._project_scope_badge(1, 1, False), "")


class PackageListLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ctk.CTk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        self.lst = nm.PackageList(self.root, on_select=lambda _: None)
        self.lst.pack()

    def tearDown(self):
        self.lst.destroy()

    def test_compact_row_has_no_author_or_meta(self):
        self.lst.add_item("Foo.Bar", version="1.2.3", version_inline=True)
        meta = self.lst._items["Foo.Bar"]
        self.assertTrue(meta["compact"])
        self.assertFalse(meta["has_author"])
        self.assertFalse(meta["has_meta"])

    def test_browse_row_has_author_and_meta(self):
        self.lst.add_item("Foo.Bar", author="Alice", version="1.2.3",
                          downloads="1,234")
        meta = self.lst._items["Foo.Bar"]
        self.assertFalse(meta["compact"])
        self.assertTrue(meta["has_author"])
        self.assertTrue(meta["has_meta"])

    def test_compact_row_uses_fewer_widgets_than_full_row(self):
        # Compact mode should skip the author label AND the meta_row frame,
        # so the row's TK child count is strictly smaller than a full row.
        self.lst.add_item("Compact.Pkg", version="1.0.0", version_inline=True)
        self.lst.add_item("Full.Pkg",    version="1.0.0",
                          author="Alice", downloads="42")
        self.root.update_idletasks()

        compact_row = self.lst._items["Compact.Pkg"]["row"]
        full_row    = self.lst._items["Full.Pkg"]["row"]

        compact_kids = len(compact_row.winfo_children())
        full_kids    = len(full_row.winfo_children())
        self.assertLess(compact_kids, full_kids,
                        f"compact row has {compact_kids} children, "
                        f"full row has {full_kids}")

    def test_compact_row_uses_only_one_grid_row(self):
        # All compact-row widgets must live in grid row 0.
        self.lst.add_item("Compact.Pkg", version="1.0.0", version_inline=True)
        row = self.lst._items["Compact.Pkg"]["row"]
        rows_used = {
            child.grid_info().get("row")
            for child in row.winfo_children()
            if child.grid_info()
        }
        self.assertEqual(rows_used, {0},
                         f"compact row should only use grid row 0, "
                         f"got {rows_used}")

    def test_compact_row_requested_height_stays_small(self):
        self.lst.add_item("Compact.Pkg", version="1.0.0", version_inline=True)
        self.root.update_idletasks()

        row = self.lst._items["Compact.Pkg"]["row"]
        req_height = row.winfo_reqheight()

        self.assertLessEqual(
            req_height, 40,
            f"compact row requested height should stay compact, got {req_height}")

    def test_message_shows_placeholder(self):
        self.lst.message("nothing here")
        self.root.update_idletasks()
        labels = [w for w in self.lst.winfo_children()
                  if isinstance(w, ctk.CTkLabel)]
        # message() clears items, so _items must be empty.
        self.assertEqual(self.lst._items, {})
        self.assertTrue(any("nothing" in lbl.cget("text") for lbl in labels))


if __name__ == "__main__":
    unittest.main()
