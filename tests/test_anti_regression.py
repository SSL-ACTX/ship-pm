"""Anti-regression test suite for ship package manager."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ship.api import (
    PackagePatch,
    PatchContext,
    PatchReport,
)
from ship.install import remove_package
from ship.link import clean_package_links
from ship.patches import get_package_patch
from ship.runtime import PATCHERS
from ship.runtime.qemu import QemuRunnerPatcher
from ship.runtime.termux import TermuxPatcher


class TestPatcherOrderRegression(unittest.TestCase):
    """Ensure emulation runners take precedence over native host wrappers on foreign binaries."""

    def test_patcher_order_qemu_before_termux(self):
        """Regression test: QemuRunnerPatcher must precede TermuxPatcher.

        Otherwise, foreign ELFs (e.g. x86_64 on aarch64) get replaced by a Termux shell
        launcher first, preventing QEMU emulation from wrapping the real binary and causing
        'cannot execute binary file: Exec format error'.
        """
        patcher_types = [type(p) for p in PATCHERS]
        self.assertIn(QemuRunnerPatcher, patcher_types)
        self.assertIn(TermuxPatcher, patcher_types)
        qemu_idx = patcher_types.index(QemuRunnerPatcher)
        termux_idx = patcher_types.index(TermuxPatcher)
        self.assertLess(
            qemu_idx,
            termux_idx,
            "QemuRunnerPatcher must be evaluated before TermuxPatcher in PATCHERS",
        )


class TestFStarSolverPatchRegression(unittest.TestCase):
    """Ensure F* package patch locates and patches bundled SMT solvers."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.install_dir = Path(self.test_dir.name)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_fstar_patch_definition(self):
        fstar_patch = get_package_patch("fstar")
        self.assertIsNotNone(fstar_patch, "fstar PackagePatch must be registered")
        self.assertTrue(len(fstar_patch.pre_link) > 0, "fstar must have pre_link hooks")
        self.assertEqual(
            fstar_patch.export_policy.only,
            ("fstar", "fstar.exe", "krml"),
            "fstar export policy should only expose fstar, fstar.exe, krml",
        )

    @patch("ship.patches.fstar.apply_patchers")
    def test_fstar_patches_bundled_z3_solvers(self, mock_apply_patchers):
        """Regression test: bundled z3 under lib/fstar/z3-*/bin/z3 must receive apply_patchers."""
        z3_dir = self.install_dir / "lib" / "fstar" / "z3-5.3.0" / "bin"
        z3_dir.mkdir(parents=True, exist_ok=True)
        fake_z3 = z3_dir / "z3"

        elf_header = bytearray(64)
        elf_header[0:4] = b"\x7fELF"
        elf_header[4] = 2  # ELFCLASS64
        elf_header[5] = 1  # ELFDATA2LSB
        elf_header[16:18] = (2).to_bytes(2, "little")  # ET_EXEC
        elf_header[18:20] = (183).to_bytes(2, "little")  # EM_AARCH64
        fake_z3.write_bytes(bytes(elf_header))

        fstar_patch = get_package_patch("fstar")
        report = PatchReport("fstar")
        context = PatchContext(
            package_name="fstar",
            stage="pre_link",
            install_dir=self.install_dir,
            target_key="aarch64-linux-gnu",
            report=report,
        )

        for hook in fstar_patch.pre_link:
            hook.handler(context)

        self.assertTrue(
            mock_apply_patchers.called,
            "apply_patchers must be invoked on bundled z3 solver",
        )
        called_path = mock_apply_patchers.call_args[0][0]
        self.assertEqual(called_path, fake_z3)


class TestShipRemoveAuditRegression(unittest.TestCase):
    """Ensure ship rm properly audits and unlinks all symlinks and cleans store."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.bin_dir = self.root / "bin"
        self.internal_dir = self.root / "internal"
        self.store_dir = self.root / "store" / "pkg@1.0.0"

        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.internal_dir.mkdir(parents=True, exist_ok=True)
        self.store_dir.mkdir(parents=True, exist_ok=True)

        (self.store_dir / "mybin").write_text("bin")

        self.symlink1 = self.bin_dir / "mybin"
        self.symlink1.symlink_to(self.store_dir / "mybin")

        self.symlink2 = self.internal_dir / "mybin"
        self.symlink2.symlink_to(self.store_dir / "mybin")

    def tearDown(self):
        self.test_dir.cleanup()

    def test_clean_package_links_returns_unlinked_paths(self):
        fake_state = {
            "installed": {
                "pkg": {
                    "symlinks": [str(self.symlink1)],
                }
            }
        }
        fake_settings = SimpleNamespace(
            ship_bin_dir=self.bin_dir,
            ship_internal_bin=self.internal_dir,
        )
        with (
            patch("ship.link.linker.load_state", return_value=fake_state),
            patch("ship.link.linker.settings", fake_settings),
        ):
            unlinked = clean_package_links("pkg", verbose=True)
            self.assertIn(self.symlink1, unlinked)
            self.assertIn(self.symlink2, unlinked)
            self.assertFalse(self.symlink1.exists())
            self.assertFalse(self.symlink2.exists())

    def test_remove_package_cleans_and_audits(self):
        fake_state = {
            "installed": {
                "pkg": {
                    "version": "1.0.0",
                    "install_dir": str(self.store_dir),
                    "symlinks": [str(self.symlink1)],
                }
            },
            "history": {"pkg": []},
        }
        fake_settings = SimpleNamespace(
            ship_bin_dir=self.bin_dir,
            ship_internal_bin=self.internal_dir,
        )

        with (
            patch("ship.install.lifecycle.load_state", return_value=fake_state),
            patch("ship.install.lifecycle.save_state") as mock_save,
            patch("ship.link.linker.settings", fake_settings),
            patch("ship.install.lifecycle.status") as mock_status,
        ):
            remove_package("pkg")

            self.assertNotIn("pkg", fake_state["installed"])
            self.assertFalse(self.store_dir.exists(), "Store dir should be cleaned")
            self.assertTrue(mock_save.called, "State should be saved")

            status_actions = [call[0][0] for call in mock_status.call_args_list]
            self.assertIn("Cleaned", status_actions)
            self.assertIn("Removed", status_actions)


class TestPublicApiSurface(unittest.TestCase):
    """Ensure the public authoring API lives under ship.api only."""

    def test_import_from_ship_api(self):
        from ship.api import PackagePatch as PP
        from ship.api import inspect_elf

        self.assertTrue(callable(inspect_elf))
        self.assertTrue(issubclass(PP, object))
        self.assertIs(PP, PackagePatch)


class TestProfileDefaults(unittest.TestCase):
    """Ensure platform profiles centralize Termux vs desktop defaults."""

    def test_explicit_linux_profile(self):
        from ship.core.profile import build_profile, set_active_profile

        profile = build_profile("linux", home=Path("/tmp/ship-home-test"))
        set_active_profile(profile)
        self.assertEqual(profile.id, "linux")
        self.assertFalse(profile.is_termux)
        self.assertEqual(profile.bin_dir, Path("/tmp/ship-home-test/.local/bin"))
        self.assertNotIn("termux", "".join(profile.target_priority))
        set_active_profile(None)

    def test_termux_profile_forbids_prefix_bin(self):
        from ship.core.profile import build_profile

        profile = build_profile(
            "termux",
            home=Path("/tmp/ship-home-test"),
            environ={"PREFIX": "/data/data/com.termux/files/usr"},
        )
        self.assertTrue(profile.is_termux)
        self.assertEqual(
            profile.paths.glibc_lib,
            Path("/data/data/com.termux/files/usr/glibc/lib"),
        )
        self.assertIn(
            Path("/data/data/com.termux/files/usr/bin"), profile.forbid_bin_dirs
        )
        self.assertEqual(profile.bin_dir, Path("/tmp/ship-home-test/bin"))


class TestInstallStoreCleanup(unittest.TestCase):
    """Only clean a tracked previous install from the same source."""

    def test_cleanup_removes_previous_same_source_version(self):
        from ship.install.pipeline import _cleanup_previous_store_dirs

        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            store = root / "store"
            install_dir = store / "tool@channel" / "rolling" / "new"
            active_binary = install_dir / "tool"
            active_binary.parent.mkdir(parents=True)
            active_binary.write_text("active")
            previous_dir = store / "tool@channel" / "rolling" / "old"
            previous_dir.mkdir(parents=True)

            fake_settings = SimpleNamespace(ship_store_dir=store)
            with (
                patch("ship.install.pipeline.settings", fake_settings),
                patch("ship.install.pipeline.status"),
            ):
                _cleanup_previous_store_dirs(
                    install_dir,
                    {
                        "install_dir": str(previous_dir),
                        "source": "github:vendor/tool",
                    },
                    "github:vendor/tool",
                )

            self.assertTrue(active_binary.is_file())
            self.assertFalse(previous_dir.exists())

    def test_cleanup_preserves_previous_install_on_source_change(self):
        from ship.install.pipeline import _cleanup_previous_store_dirs

        with tempfile.TemporaryDirectory() as temporary_dir:
            store = Path(temporary_dir) / "store"
            install_dir = store / "tool@2.0.0"
            install_dir.mkdir(parents=True)
            previous_dir = store / "tool@channel" / "rolling" / "version"
            previous_dir.mkdir(parents=True)
            old_binary = previous_dir / "tool"
            old_binary.write_text("previous source")

            fake_settings = SimpleNamespace(ship_store_dir=store)
            with (
                patch("ship.install.pipeline.settings", fake_settings),
                patch("ship.install.pipeline.status"),
            ):
                _cleanup_previous_store_dirs(
                    install_dir,
                    {
                        "install_dir": str(previous_dir),
                        "source": "github:vendor/tool",
                    },
                    "registry",
                )

            self.assertTrue(old_binary.is_file())


class TestTermuxGlibcShimRegression(unittest.TestCase):
    """Ensure Termux glibc shim avoids re-entrant dlopen and rebuilds on source updates."""

    def test_shim_uses_rtld_next_without_dlopen(self):
        """Regression test: calling dlopen inside open/access recurses with mimalloc."""
        c_source = (
            Path(__file__).resolve().parent.parent
            / "ship"
            / "runtime"
            / "c"
            / "termux-glibc-shim.c"
        )
        source_text = c_source.read_text(encoding="utf-8")
        self.assertIn("RTLD_NEXT", source_text)
        self.assertNotIn("dlopen(", source_text)

    def test_compiled_artifact_freshness_check(self):
        import os

        from ship.runtime.termux import _is_compiled_artifact_fresh

        with tempfile.TemporaryDirectory() as temporary_dir:
            tmp = Path(temporary_dir)
            src = tmp / "shim.c"
            bin_path = tmp / "shim.so"
            src.write_text("// v1", encoding="utf-8")
            self.assertFalse(_is_compiled_artifact_fresh(bin_path, src))

            bin_path.write_bytes(b"elf")
            os.utime(src, (1000, 1000))
            os.utime(bin_path, (2000, 2000))
            self.assertTrue(_is_compiled_artifact_fresh(bin_path, src))

            os.utime(src, (3000, 3000))
            self.assertFalse(_is_compiled_artifact_fresh(bin_path, src))


if __name__ == "__main__":
    unittest.main()
